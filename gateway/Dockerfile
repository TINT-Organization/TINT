# Gateway de TINT (ADR 0020, ADR 0028): Caddy oficial compilado con caddy-ratelimit, porque el binario
# estándar no trae límite de tasa. Versiones fijas: caddy-ratelimit v0.1.0 exige Caddy >= 2.8; su rama
# principal exige 2.10 y xcaddy subiría Caddy sin avisar. El Caddyfile se monta desde Compose.
# Descubrimiento de servicios (ADR 0036): se compila también la fuente de upstreams `consul` de
# ./consul (módulo Go de este repositorio), que lee las instancias sanas del registro.
ARG CADDY_VERSION=2.9.1

FROM caddy:${CADDY_VERSION}-builder-alpine AS builder
ARG CADDY_VERSION
COPY consul /src/consul
RUN xcaddy build v${CADDY_VERSION} \
    --with github.com/mholt/caddy-ratelimit@v0.1.0 \
    --with github.com/HanamDavid/tint-monorepo/gateway/consul=/src/consul

FROM caddy:${CADDY_VERSION}-alpine
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
# Falla el build si algún módulo no quedó dentro del binario.
RUN caddy list-modules | grep -qx "http.handlers.rate_limit" \
    && caddy list-modules | grep -qx "http.reverse_proxy.upstreams.consul"
