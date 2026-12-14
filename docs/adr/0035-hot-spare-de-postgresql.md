# ADR 0035 — Hot Spare de PostgreSQL: standby síncrono, centinela y router (escenario R1)

| Campo | Valor |
| :--- | :--- |
| **Estado** | Propuesta |
| **Fecha** | 2026-12-10 |
| **Dominios afectados** | Infraestructura (`docker-compose.yml`, `docker-compose.production.yml`, `postgres/`, `pg-router/`, `bench/`, `scripts/`, CI), `services/pg-sentinel` (nuevo) |

## Contexto
PostgreSQL era un solo contenedor (`postgres`, volumen `postgres-data`). De él dependen identity-api (salas, invitaciones, vídeos, bloqueos), analytics, audit-log y media-worker. Con `restart: unless-stopped` Docker lo levanta si el proceso muere, pero si se pierde el **nodo** (contenedor matado, volumen o máquina dañados) no hay a dónde ir: nadie escribe hasta que un operador lo repara o restaura un respaldo (`make restore`, DAT-06).

Medición antes del cambio (`bench/db_failover.py`: una fila numerada cada 20 ms por `127.0.0.1:5432`; estímulo a los 10 s de 30):

| Estímulo | RTO (s sin escrituras confirmadas) | RPO (filas confirmadas perdidas) |
| :--- | :--- | :--- |
| Nodo perdido (`docker kill`, sin reinicio) | **∞**: 20 s sin escrituras hasta el final de la ventana | No medible: las filas quedan en un nodo inalcanzable |
| Caída del proceso con reinicio (`pg_ctl stop -m immediate`) | 0,88 s (3 corridas) | 0 |

## Decisión
**Patrón Hot Spare** (*Replication → Hot spare*, Bass et al.): un segundo nodo de PostgreSQL recibe cada cambio del primario en línea y está listo para tomar las escrituras.

1. **Dos nodos simétricos**, `postgres` y `postgres-replica` (`postgres:16-alpine`, volúmenes `postgres-data` y `postgres-replica-data`), con el mismo arranque (`postgres/entrypoint.sh`):
   - Con datos, arrancan tal cual: primario o standby según tengan `standby.signal`.
   - Con el directorio vacío, `postgres-replica` (`PG_BOOTSTRAP=clone`) espera a un primario y lo clona con `pg_basebackup --create-slot --write-recovery-conf`. `postgres` (`PG_BOOTSTRAP=initdb-or-clone`) clona si ya hay un primario y, si no, hace `initdb`. Un volumen existente se reutiliza: no hay migración de datos.
   - Ajustes por línea de comandos en ambos: `hba_file=/etc/postgresql/pg_hba.conf` (replicación solo para el rol `replicator`, siempre SCRAM por la red), `wal_log_hints=on` (lo exige `pg_rewind`) y `max_slot_wal_keep_size=1GB` (un standby caído no llena el disco del primario).
2. **Replicación síncrona** (`synchronous_standby_names = '*'`, `synchronous_commit = on`): un `COMMIT` vuelve cuando el standby escribió el WAL en disco, así que **RPO = 0**. La activa y la apaga `pg-sentinel` con `ALTER SYSTEM`: si no hay standby transmitiendo, baja a asíncrona; si no, cada `COMMIT` esperaría para siempre.
3. **`pg-sentinel`** (`services/pg-sentinel`, Python 3.11) consulta ambos nodos cada `SENTINEL_INTERVAL_S` (1 s), en paralelo y con un tope duro de 1 s por nodo. Decide así:
   - Si el primario falla `SENTINEL_FAIL_THRESHOLD` (3) chequeos seguidos **y** el standby estaba sincronizado en el último chequeo bueno, lo promueve con `pg_promote(true, 10)` y le pone `synchronous_standby_names = ''`. Promueve **una sola vez**.
   - Si el standby no estaba sincronizado, no promueve (`SENTINEL_REQUIRE_SYNC=true`): prefiere esperar a perder escrituras confirmadas.
   - **Fencing:** si otro nodo acepta escrituras (el primario viejo volvió), lo aísla: no recibe tráfico, queda con `default_transaction_read_only = on` y se cortan sus conexiones.
   - No guarda estado en disco. Si reinicia, elige al nodo que no está en recuperación; con dos, el de la línea de tiempo más nueva. Sin historial nunca promueve un standby.
   - Expone `GET /healthz` y `GET /role/{nodo}` (`primary`, `standby`, `fenced` o `unknown`), solo en la red `data`.
4. **`pg-router`** (HAProxy 3.2.28 en modo TCP) es la **única dirección** de la base: todo `DATABASE_URL` apunta a `pg-router:5432` y los servicios esperan a que esté sano. `balance first` con los dos nodos como servidores, `init-state down` y un chequeo externo por segundo (`role-check.sh`). El chequeo pasa solo si el centinela dice `primary` y el nodo acepta TCP. Si el centinela no responde, usa su última respuesta. `on-marked-down shutdown-sessions` corta las conexiones al nodo que deja de ser primario. `/healthz` da 503 sin primario.
5. **`postgres-init`** (de un solo uso) crea o actualiza el rol `replicator` con `REPLICATION_PASSWORD` en el primario de turno, por `pg-router`. El standby sigue a `pg-router`, no a un nodo fijo.
6. **Volver a unir el primario viejo es manual:** `make db-rejoin NODE=<nodo>` lo detiene, hace su recuperación previa con `wal_log_hints=on`, corre `pg_rewind` contra el primario actual, escribe `standby.signal` y `primary_conninfo` y lo arranca como standby. `CLONE=1` borra sus datos y lo clona si `pg_rewind` no puede.
7. **Redes y puertos:** los cinco componentes nuevos viven solo en `data` (interna en producción, ADR 0027). Ningún nodo publica puertos. `pg-router` publica `127.0.0.1:5432` solo en desarrollo, en el mismo lugar que antes tenía `postgres`.

| Servicio | Tope de memoria |
| :--- | :--- |
| postgres, postgres-replica | 1G |
| pg-sentinel, pg-router | 128M |

### Medida de respuesta
| Medida | Cómo | Objetivo |
| :--- | :--- | :--- |
| RTO | Hueco más largo entre escrituras confirmadas seguidas desde el estímulo | ≤ 10 s |
| RPO | Filas que el cliente vio confirmadas y faltan en el nodo que quedó atendiendo | 0 |
| Costo | Latencia p50/p95 de cada escritura antes del estímulo | Se reporta |

`make failover-db STIMULUS=lost|crash` mide contra el stack arriba. `make smoke-replication` y el job de CI `replication-failover-smoke` corren las dos pruebas en un proyecto aislado y fallan si RTO > 10 s o RPO > 0.

## Verificación (2026-12-10, Docker Desktop en Windows, 3 corridas por caso)
| Estímulo | Antes: RTO / RPO | Después: RTO / RPO |
| :--- | :--- | :--- |
| Nodo perdido | ∞ / no medible | **3,73–4,40 s / 0** (mediana 3,89 s; el standby se promueve) |
| Caída con reinicio | 0,88 s / 0 | 1,05–1,07 s / 0 (Docker reinicia el nodo antes del umbral; no hay conmutación) |
| Latencia de escritura p50 / p95 | 2,93 / 3,38 ms | 4,59–4,78 / 5,28–5,63 ms (espera al standby) |

Hallazgos de la medición:
- La primera corrida dio **RTO = 16,3 s**. El DNS de Docker no contesta por un contenedor matado (timeout, no NXDOMAIN) y el `connect_timeout` de libpq no cubre la resolución: cada chequeo tardaba unos 5 s. Con el tope duro de 1 s por nodo y los chequeos en paralelo, bajó a unos 4 s.
- `pg_rewind` tras un `SIGKILL` falló: su recuperación previa en modo single-user arranca sin `-c wal_log_hints=on`. El entrypoint la hace antes, con el ajuste.
- El fencing actuó en vivo: el primario viejo volvió como primario, quedó de solo lectura y sin tráfico hasta `make db-rejoin`.

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Warm spare (standby que se enciende o se restaura al fallar) | El RTO incluye arrancar y recuperar el nodo; no cumple ≤ 10 s. |
| Cold spare (`make restore` de un respaldo) | RTO de minutos y RPO = todo lo escrito desde el último respaldo. |
| Replicación asíncrona | Escrituras unos 1,7 ms más rápidas, pero RPO > 0 posible al promover. |
| Patroni + etcd | Lo más probado, pero son tres procesos más y unos cientos de MB, y el host de pruebas tiene poca memoria. |
| Que el centinela sea también el proxy TCP | Menos contenedores, pero sería un proxy hecho en casa en el camino de cada consulta. |
| Que cada cliente conozca ambos nodos (`target_session_attrs=read-write`) | Hay que tocar cinco servicios en tres lenguajes, y no evita el split brain. |
| Rejoin automático del primario viejo | `pg_rewind` reescribe datos; se deja manual para que un operador decida. |

## Consecuencias
**Positivas**
- Perder el nodo primario ya no deja a TINT sin base: unos 4 s sin escrituras y ninguna fila confirmada perdida (medido).
- Los servicios no cambian: solo su `DATABASE_URL` en Compose.
- El primario viejo no puede recibir escrituras de los servicios (fencing).

**Negativas**
- Cada escritura espera al standby: p50 de 2,9 a 4,6 ms (medido).
- `pg-sentinel` es un punto único para la conmutación. Si cae, el tráfico sigue al primario elegido, pero no hay promoción hasta que Docker lo reinicie.
- `pg-router` es un salto más y un punto único en el camino de datos. Lo cubre `restart: unless-stopped`.
- Mientras un standby está caído, la replicación es asíncrona y el sistema queda sin repuesto. Si el primario falla en ese momento, el centinela no promueve.
- `make backup` lee de `postgres`. Tras una conmutación, ese nodo es el standby y el respaldo sale del standby.
- Volver a unir el nodo viejo es manual (`make db-rejoin`).
- HAProxy necesita `insecure-fork-wanted` para el chequeo externo.

## Referencias
- Código: `docker-compose.yml`, `postgres/`, `pg-router/`, `services/pg-sentinel/`, `bench/db_failover.py`, `scripts/replication_smoke.py`, `gateway/tests/test_replication.py`.
- ADR 0021, 0022, 0027, 0032.
- L. Bass, P. Clements y R. Kazman, *Software Architecture in Practice*, 4.ª ed., cap. 4: tácticas *Detect faults* (monitor, ping/echo), *Recover from faults* (redundant spare, reconfiguration; reintroducción con state resynchronization) y *Prevent faults* (removal from service); patrón *Redundant spare* en su variante *hot spare*.
- PostgreSQL 16: *High Availability, Load Balancing, and Replication* (streaming replication, `synchronous_standby_names`, `pg_promote`, `pg_rewind`).
- HAProxy 3.2: `external-check`, `init-state`, `on-marked-down shutdown-sessions`.
