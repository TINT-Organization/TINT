#!/bin/sh
# Chequeo externo de pg-router (ADR 0035), uno por servidor y por segundo.
# HAProxy lo llama con: <proxy_addr> <proxy_port> <server_addr> <server_port> y deja el nombre del
# servidor en HAPROXY_SERVER_NAME. Sale con 0 (sano) solo si:
#   1. pg-sentinel dice que ese nodo es el primario (`/role/<nodo>` = primary), y
#   2. el nodo acepta conexiones TCP.
# Si el centinela no responde se usa su última respuesta: sin centinela no hay conmutación, pero el
# tráfico sigue yendo al primario que ya estaba elegido.
name="$HAPROXY_SERVER_NAME"
cache="/tmp/pg-role-$name"

if role=$(wget -q -T 1 -O - "http://pg-sentinel:8090/role/$name" 2>/dev/null); then
  printf '%s' "$role" >"$cache"
else
  role=$(cat "$cache" 2>/dev/null || echo unknown)
fi

[ "$role" = "primary" ] || exit 1
exec nc -z -w 1 "$3" "$4"
