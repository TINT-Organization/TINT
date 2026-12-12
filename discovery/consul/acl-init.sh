#!/bin/sh
# Inicialización idempotente de las ACL de Consul (ADR 0036). La corre consul-init en cada arranque
# con el token de gestión y deja:
#   - política tint-registrar: service:write solo sobre los servicios descubiertos (el registrador
#     no puede registrar otro nombre: nadie envenena el registro con un identity-api falso);
#   - política tint-gateway: service:read sobre esos servicios y node:read (/v1/health filtra
#     también por nodo);
#   - un token por política con el SecretID de .env (CONSUL_REGISTRAR_TOKEN, CONSUL_GATEWAY_TOKEN),
#     y borra los tokens anteriores con la misma descripción (rotación).
# Ningún secreto va en argv (visible con ps desde el host): el token viaja en un archivo de
# cabeceras 0600 y los cuerpos por stdin.
set -euf

CONSUL_HTTP_ADDR=${CONSUL_HTTP_ADDR:-http://consul:8500}
WAIT_SECONDS=${CONSUL_INIT_WAIT_SECONDS:-60}

# Una línea JSON por evento con las claves del contrato de logs (ADR 0021).
log() {
	printf '{"timestamp":"%s","level":"%s","service":"consul-init","message":"%s"}\n' \
		"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2"
}

for variable in CONSUL_MANAGEMENT_TOKEN CONSUL_REGISTRAR_TOKEN CONSUL_GATEWAY_TOKEN DISCOVERED_SERVICES; do
	if [ -z "$(printenv "$variable" || true)" ]; then
		log error "falta $variable"
		exit 1
	fi
done
for variable in CONSUL_MANAGEMENT_TOKEN CONSUL_REGISTRAR_TOKEN CONSUL_GATEWAY_TOKEN; do
	if ! printenv "$variable" | grep -Eqx '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'; then
		log error "$variable debe ser un UUID (Consul solo acepta SecretID con ese formato)"
		exit 1
	fi
done
# Con un token repetido, el token del registrador (o del gateway) sería el de gestión, y esta
# inicialización le quitaría sus permisos.
if [ "$CONSUL_MANAGEMENT_TOKEN" = "$CONSUL_REGISTRAR_TOKEN" ] || [ "$CONSUL_MANAGEMENT_TOKEN" = "$CONSUL_GATEWAY_TOKEN" ] ||
	[ "$CONSUL_REGISTRAR_TOKEN" = "$CONSUL_GATEWAY_TOKEN" ]; then
	log error "CONSUL_MANAGEMENT_TOKEN, CONSUL_REGISTRAR_TOKEN y CONSUL_GATEWAY_TOKEN deben ser distintos"
	exit 1
fi

umask 077
headers=$(mktemp)
response=$(mktemp)
trap 'rm -f "$headers" "$response"' EXIT

# api TOKEN METHOD PATH [BODY]: deja el cuerpo de la respuesta en $response y el código en $status.
api() {
	printf 'X-Consul-Token: %s\nContent-Type: application/json\n' "$1" >"$headers"
	if [ $# -ge 4 ]; then
		status=$(printf '%s' "$4" | curl -sS -o "$response" -w '%{http_code}' -X "$2" -H @"$headers" \
			--data-binary @- "$CONSUL_HTTP_ADDR$3" 2>/dev/null) || status=000
	else
		status=$(curl -sS -o "$response" -w '%{http_code}' -X "$2" -H @"$headers" "$CONSUL_HTTP_ADDR$3" 2>/dev/null) ||
			status=000
	fi
}

fail() {
	log error "$1: HTTP $status $(head -c 300 "$response" | tr -d '"\\\n')"
	exit 1
}

# Justo después de elegir líder, Consul responde un rato "ACL system must be bootstrapped".
elapsed=0
until api "$CONSUL_MANAGEMENT_TOKEN" GET /v1/acl/token/self && [ "$status" = 200 ]; do
	if [ "$elapsed" -ge "$WAIT_SECONDS" ]; then
		fail "las ACL de Consul no estuvieron listas en ${WAIT_SECONDS} s"
	fi
	sleep 1
	elapsed=$((elapsed + 1))
done

registrar_rules=""
gateway_rules='node_prefix "" { policy = "read" }'
for spec in $(printf '%s' "$DISCOVERED_SERVICES" | tr ',' ' '); do
	name=${spec%%:*}
	if ! printf '%s' "$name" | grep -Eqx '[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'; then
		log error "DISCOVERED_SERVICES: '$name' no es un nombre de servicio válido"
		exit 1
	fi
	registrar_rules="${registrar_rules}service \"$name\" { policy = \"write\" }
"
	gateway_rules="${gateway_rules}
service \"$name\" { policy = \"read\" }"
done

# ensure_policy NAME DESCRIPTION RULES (busca en la lista: leer una que no existe deja un error en
# el log de Consul en cada arranque)
ensure_policy() {
	body=$(jq -nc --arg name "$1" --arg description "$2" --arg rules "$3" \
		'{Name: $name, Description: $description, Rules: $rules}')
	api "$CONSUL_MANAGEMENT_TOKEN" GET /v1/acl/policies
	[ "$status" = 200 ] || fail "listando las políticas"
	id=$(jq -r --arg name "$1" '.[] | select(.Name == $name) | .ID' "$response")
	if [ -n "$id" ]; then
		api "$CONSUL_MANAGEMENT_TOKEN" PUT "/v1/acl/policy/$id" "$body"
		action=actualizada
	else
		api "$CONSUL_MANAGEMENT_TOKEN" PUT /v1/acl/policy "$body"
		action=creada
	fi
	[ "$status" = 200 ] || fail "guardando la política $1"
	log info "política $1 $action"
}

# ensure_token SECRET DESCRIPTION POLICY. El SecretID se compara dentro de jq leyéndolo del
# entorno (env.SECRET), no de argv.
ensure_token() {
	api "$CONSUL_MANAGEMENT_TOKEN" GET /v1/acl/tokens
	[ "$status" = 200 ] || fail "listando los tokens"
	accessor=$(SECRET="$1" jq -r '.[] | select(.SecretID == env.SECRET) | .AccessorID' "$response")
	previous=$(jq -r --arg d "$2" --arg a "$accessor" \
		'.[] | select(.Description == $d and .AccessorID != $a) | .AccessorID' "$response")
	if [ -n "$accessor" ]; then
		api "$CONSUL_MANAGEMENT_TOKEN" PUT "/v1/acl/token/$accessor" \
			"{\"Description\":\"$2\",\"Policies\":[{\"Name\":\"$3\"}]}"
		action=actualizado
	else
		api "$CONSUL_MANAGEMENT_TOKEN" PUT /v1/acl/token \
			"{\"SecretID\":\"$1\",\"Description\":\"$2\",\"Policies\":[{\"Name\":\"$3\"}]}"
		action=creado
	fi
	[ "$status" = 200 ] || fail "guardando el token $2"
	for old in $previous; do
		api "$CONSUL_MANAGEMENT_TOKEN" DELETE "/v1/acl/token/$old"
		[ "$status" = 200 ] || fail "borrando un token anterior de $2"
		log info "token anterior de $2 borrado (rotación)"
	done
	log info "token $2 $action"
}

ensure_policy tint-registrar "Registrador de TINT: registra solo los servicios descubiertos (ADR 0036)" "$registrar_rules"
ensure_policy tint-gateway "Gateway de TINT: lee las instancias sanas de los servicios descubiertos (ADR 0036)" "$gateway_rules"
ensure_token "$CONSUL_REGISTRAR_TOKEN" tint-registrar tint-registrar
ensure_token "$CONSUL_GATEWAY_TOKEN" tint-gateway tint-gateway
log info "ACL de Consul listas"
