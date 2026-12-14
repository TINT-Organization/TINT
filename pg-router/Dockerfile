# pg-router (ADR 0035): HAProxy en modo TCP delante de los dos nodos de PostgreSQL.
FROM haproxy:3.2.28-alpine

COPY haproxy.cfg /usr/local/etc/haproxy/haproxy.cfg
COPY --chmod=755 role-check.sh /usr/local/bin/role-check.sh

# 5432: PostgreSQL (TCP). 8404: /healthz. Ninguno se publica en producción.
EXPOSE 5432 8404

HEALTHCHECK --interval=5s --timeout=3s --start-period=10s \
  CMD wget -q -O /dev/null http://127.0.0.1:8404/healthz || exit 1
