# 🤖 AGENT Guidelines — Dominio: Centinela del Hot Spare (`services/pg-sentinel`)

## Contexto & Responsabilidad
Mantienes a TINT escribiendo cuando se pierde el nodo primario de PostgreSQL (escenario R1 de confiabilidad, [ADR 0035](../../docs/adr/0035-hot-spare-de-postgresql.md)). Cada segundo observas los dos nodos (`postgres`, `postgres-replica`) y decides quién es el primario:

- **Promoción:** el primario falla `SENTINEL_FAIL_THRESHOLD` chequeos seguidos y el standby estaba sincronizado → `pg_promote()`. Una sola vez.
- **Replicación síncrona:** `synchronous_standby_names = '*'` solo si hay un standby transmitiendo; si no, `''` (si no, cada `COMMIT` esperaría para siempre).
- **Fencing:** otro nodo que acepte escrituras (el primario viejo que volvió) queda de solo lectura, sin conexiones y sin tráfico de pg-router.

No estás en el camino de las consultas: `pg-router` (HAProxy) reenvía el TCP y te pregunta el rol de cada nodo en `GET /role/{nodo}`.

Cómo funciona por dentro y cómo correr las pruebas: [README.md](README.md).

## Stack Técnico
| Pieza | Versión | Por qué |
| :--- | :--- | :--- |
| Python | 3.11 | Igual que analytics, audit-log y media-worker. |
| `psycopg[binary]` | `==3.2.13` | La misma versión que analytics y audit-log. Una conexión nueva por chequeo y en autocommit (`ALTER SYSTEM` no corre en una transacción). |
| HTTP | stdlib (`http.server`) | Solo `/healthz` y `/role/{nodo}`. |
| Pruebas | pytest 8.3.3, pytest-cov 5.0.0, ruff 0.6.9 | Dobles de psycopg en `tests/fakes.py`; la integración real la cubre `scripts/replication_smoke.py`. |

## Estructura
| Módulo | Qué hace |
| :--- | :--- |
| `state.py` | Máquina de estados pura: `NodeStatus` → `Promote` / `SetSync` / `Fence`. Toda decisión vive aquí y se prueba sin E/S. |
| `nodes.py` | E/S con cada nodo: `OBSERVE_SQL`, `pg_promote`, `ALTER SYSTEM`, `pg_terminate_backend`. Tope duro por chequeo (el DNS de Docker se cuelga con un contenedor matado). |
| `loop.py` | Un ciclo: observar ambos nodos en paralelo, decidir, ejecutar y registrar. Una acción fallida se reintenta en el ciclo siguiente. |
| `http.py`, `config.py`, `logging_config.py`, `__main__.py` | HTTP interno, variables de entorno, logs JSON y arranque. |

## Contrato con pg-router
`GET /role/{nodo}` responde en texto plano `primary`, `standby`, `fenced` o `unknown`. `pg-router/role-check.sh` marca sano a un servidor solo con `primary` (y si el nodo acepta TCP). Cambiar las palabras o la ruta exige cambiar el script y `gateway/tests/test_replication.py` en el mismo PR.

## Límites de Dominio
- ❌ Nunca promuevas sin historial: si arrancas con el primario caído, esperas (no sabes si el standby estaba al día).
- ❌ Nunca promuevas un standby que no estaba sincronizado mientras `SENTINEL_REQUIRE_SYNC=true` (RPO = 0).
- ❌ No guardes estado en disco: el estado se reconstruye de lo que digan los nodos.
- ❌ Sin puerto publicado ni ruta en el gateway: solo la red `data`.
- ❌ No vuelvas a unir nodos por tu cuenta: `pg_rewind` reescribe datos; lo hace un operador con `make db-rejoin`.

## Variables de entorno
| Variable | Defecto | Notas |
| :--- | :--- | :--- |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | — (**obligatorias**) | Superusuario: `pg_promote` y `ALTER SYSTEM` lo exigen. |
| `SENTINEL_NODES` | `postgres,postgres-replica` | Orden = desempate al elegir con dos primarios de la misma línea de tiempo. |
| `SENTINEL_INTERVAL_S` | `1` | Segundos entre chequeos; también el tope de cada chequeo. |
| `SENTINEL_FAIL_THRESHOLD` | `3` | Chequeos fallidos seguidos antes de promover. |
| `SENTINEL_CONNECT_TIMEOUT_S` | `1` | Tope duro por nodo y chequeo. |
| `SENTINEL_REQUIRE_SYNC` | `true` | `false` permite promover un standby asíncrono (RPO > 0 posible). |
| `SENTINEL_PORT` | `8090` | `/healthz` y `/role/{nodo}`. |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warn`, `error`. |

## Gate
`ruff check . && ruff format --check . && pytest --cov=src --cov-fail-under=85` · integración: `make smoke-replication` (job `replication-failover-smoke`).
