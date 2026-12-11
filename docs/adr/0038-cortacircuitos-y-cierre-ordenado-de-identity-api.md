# ADR 0038 — Cortacircuitos en las dependencias de identity-api y cierre ordenado (Escenario R4)

| Campo | Valor |
| :--- | :--- |
| **Estado** | Propuesta |
| **Fecha** | 2026-12-09 (rama `feat/identity-api-circuit-breaker`) |
| **Dominios afectados** | `services/identity-api`, `docker-compose.yml`, `gateway/Caddyfile`, `gateway/tests/test_resilience.py`, `bench/circuit_probe.mjs` |

## Contexto
Este es el escenario 4 de confiabilidad del Prototipo 4, con un patrón que elige el equipo. Todo `/api/*` y `/ws/*` protegido pasa por `forward_auth` hacia identity-api (ADR 0028, ADR 0032), y en cada petición con un token HS256 identity-api consulta en Redis si el token fue revocado (`EXISTS token:revoked:{jti}`, ADR 0007). Por eso identity-api depende de Redis en el camino crítico de todo el sistema. Antes de este cambio:

- **Redis colgado** (`docker pause`, red que no responde): el cliente ioredis no tenía `commandTimeout`, así que cada petición esperaba hasta que Redis volviera. A través del gateway eso se convierte en 502/504 a los 5 s (`response_header_timeout`), y la salud pasiva de Caddy saca de rotación réplicas que en realidad están sanas.
- **Redis caído** (`docker stop`): el error caía en el `catch` de la verificación del token y `forward_auth` respondía **401**. El cliente creía que su sesión era inválida, aunque el token era correcto. `guestAuth` ya respondía 503 en el mismo caso, así que el comportamiento era incoherente.
- Las llamadas a sync-core, social-core, analytics y stream-core en `POST /events/start` y a MinIO en la confirmación de subidas esperaban su timeout completo en cada intento, aunque el destino llevara rato caído.
- El ADR 0032 dejó pendiente el **cierre ordenado**: con SIGTERM, Node moría al instante y las peticiones en curso dependían del reintento de Caddy. Además, la réplica arrancaba con `npm start`, que no garantiza que la señal llegue a Node.

## Decisión

### 1. Un cortacircuitos por dependencia (`src/resilience/`)
`CircuitBreaker` es un módulo propio de unas 200 líneas, sin dependencias nuevas, con tres estados:

- **Cerrado**: las llamadas pasan, cada una con un tiempo máximo propio. Con `CIRCUIT_FAILURE_THRESHOLD` fallos seguidos (5 por defecto) el circuito se abre.
- **Abierto**: durante `CIRCUIT_OPEN_MS` (5 s) se rechaza al instante con `CircuitOpenError` y la llamada ni siquiera sale.
- **Semiabierto**: pasado ese tiempo sale **una** llamada de prueba. Si funciona, el circuito se cierra; si falla, se abre otros 5 s.

Cada cambio de estado deja un log estructurado (`circuit: abierto`, `semiabierto`, `cerrado`, ADR 0021). `breakers.ts` crea un cortacircuitos por dependencia:

| Dependencia | Dónde | Tiempo máximo por llamada | No cuenta como fallo |
| :--- | :--- | :--- | :--- |
| `redis` | `getRedisClient()` envuelve `exists`, `set`, `publish` y `xadd`: revocación, colas, analítica y bitácora | `REDIS_CALL_TIMEOUT_MS` = 1000 ms, que además es el `commandTimeout` de ioredis | `ReplyError` (un Redis vivo que responde con error) |
| `minio` | `getMediaStore()` (`HEAD` y `DELETE` del objeto) | `MINIO_CALL_TIMEOUT_MS` = 3000 ms | Objeto inexistente (`stat` → null) |
| `sync`, `social`, `analytics`, `stream` | `eventStart.clients.ts` | `SERVICE_CALL_TIMEOUT_MS` = 5000 ms | Respuestas 4xx (`DependencyClientError`) |

Se usa un circuito por dependencia y no uno por llamada: si Redis cae, la revocación, las colas y la bitácora dejan de esperarlo a la vez. El JWKS de Firebase queda fuera, porque ya tiene caché, timeout corto y reintentos (PR #195). PostgreSQL también queda fuera, porque su conmutación por error es del escenario R1.

### 2. Una dependencia caída se responde con 503, nunca con 401
- `forward_auth` (`centralAuth.ts`): si no se puede consultar la revocación, responde **503 con `Retry-After`**. La regla es *fail-closed*: nunca se deja pasar un token sin comprobarlo, así que el escenario 4 de seguridad (mínimo privilegio y revocación) sigue cumpliéndose. Este caso no se audita, porque la bitácora usa el mismo Redis.
- `errorHandler`: cualquier `DependencyUnavailableError` (circuito abierto o timeout) que llegue hasta él es 503 con `Retry-After` en lugar de 500. `guestAuth` y `POST /events/start` también añaden `Retry-After`.
- Con el circuito abierto, el rechazo de cada petición se registra en `debug`, porque la apertura ya quedó en `warn`. Así un Redis caído no inunda el log.

### 3. Cierre ordenado ante SIGTERM (`src/lifecycle/shutdown.ts`)
1. `/healthz` y `/api/v1/healthz` pasan a **503 `draining`**, y cada respuesta lleva `Connection: close` para que el proxy no reutilice la conexión.
2. Tras `SHUTDOWN_DRAIN_DELAY_MS` el servidor deja de aceptar conexiones. Por defecto es 0: con el DNS de Docker, Caddy recibe un error de conexión y reintenta en otra réplica, que es un reintento seguro. Si un registro con chequeo de salud (R2) saca réplicas de rotación, este valor se sube al intervalo de su chequeo.
3. Las peticiones en curso terminan, las conexiones ociosas se cierran y luego se cierran PostgreSQL (`pool.end()`) y Redis (`QUIT`).
4. Si algo se cuelga, a los `SHUTDOWN_TIMEOUT_MS` (8 s) se cortan las conexiones y el proceso sale con código 1, antes del SIGKILL de Docker.

En Compose, identity-api arranca con `command: ["node", "dist/server.js"]`, `init: true` (tini como PID 1 entrega la señal) y `stop_grace_period: 15s`, mayor que el retraso más el timeout. `gateway/tests/test_resilience.py` lo comprueba.

`/healthz` informa los circuitos abiertos (`status: degraded`) pero sigue en 200. Con Redis caído todas las réplicas están igual, y si Docker o Caddy las marcaran como no sanas no se arreglaría nada.

### 4. El gateway no saca réplicas de rotación por un 503 de identity-api
En el upstream de identity-api del Caddyfile (`identity_upstream`), la salud pasiva cuenta `unhealthy_status 500 502 504`, sin el 503. identity-api responde 503 (con `Retry-After`) cuando falta una dependencia que comparten todas las réplicas, no cuando la réplica está mal. Contarlo como falla las sacaba a todas de rotación: el cliente esperaba `lb_try_duration` (8 s) y recibía el 503 genérico de Caddy, sin `Retry-After`, incluso en las rutas que no usan Redis (ver la verificación por la entrada real). Una réplica que se apaga se sigue detectando, porque rechaza la conexión, y el reintento en otra réplica no cambia. El resto de upstreams conserva `502 503 504`.

```mermaid
stateDiagram-v2
    [*] --> Cerrado
    Cerrado --> Abierto: 5 fallos seguidos (error de red o timeout)
    Abierto --> Abierto: llamada → CircuitOpenError → 503 + Retry-After
    Abierto --> Semiabierto: pasan 5 s
    Semiabierto --> Cerrado: la llamada de prueba funciona
    Semiabierto --> Abierto: la llamada de prueba falla
```

## Escenario R4

| Parte | Contenido |
| :--- | :--- |
| Fuente | Falla de infraestructura: el almacén Redis (o MinIO, o un servicio de dominio) |
| Estímulo | Redis deja de responder (`docker pause`) o se cae (`docker stop`) con tráfico activo |
| Artefacto | identity-api: `forward_auth`, revocación, colas y bitácora |
| Entorno | Operación normal, una petición protegida cada 50 ms |
| Respuesta | Tras 5 fallos se abre el circuito: se responde 503 con `Retry-After` sin tocar Redis, sin dejar pasar tokens sin verificar y sin responder 401; cada 5 s sale una llamada de prueba y el circuito se cierra solo cuando Redis vuelve |
| Medida de respuesta | p50 de las respuestas durante la falla en milisegundos (no segundos), 0 respuestas 401 por la falla y menos de 1 s hasta el primer 204 tras la recuperación |

## Verificación (2026-12-09, preliminar)
Medición local: una réplica de identity-api (`tsx`, sin gateway) contra `redis:7-alpine` en Docker, con `node bench/circuit_probe.mjs`, una petición a `/api/v1/internal/auth/check` cada 50 ms, falla a los 5 s y recuperación a los 12 s. El "antes" es `develop` en `6a8ae6d`. La medición sobre el stack completo (gateway y 2 réplicas) se repite el 10–11 de diciembre con el método común del P4.

| Caso | Métrica | Antes (develop) | Después (esta rama) |
| :--- | :--- | :--- | :--- |
| Redis colgado (`pause`, 7 s) | Latencia durante la falla p50 / p95 / máx | 3543 / 6670 / 6972 ms | **2 / 1003 / 1004 ms** |
| | Respuestas durante la falla | 137 × 204 tardíos (a través del gateway, > 5 s = 502/504) | 136 × 503 inmediatos + 1 prueba |
| | Primer 204 tras reanudar | 0,07 s | **0,06 s** |
| Redis caído (`stop`, 7 s) | Latencia durante la falla p50 / p95 | 972 / 2060 ms | **2 / 754 ms** |
| | **401 a tokens válidos** | **91 de 121** | **0** (120 × 503) |
| | Primer 204 tras reiniciar | 0,49 s | 0,81 s |

El p95 de unos 1000 ms de la rama corresponde a las peticiones que salieron antes de que el circuito se abriera, cortadas por el timeout de 1 s. En el caso `stop`, la recuperación tarda un poco más que en develop porque espera a la siguiente llamada de prueba (hasta 5 s en el peor caso). Ese es el precio de no martillar a un Redis que está arrancando.

### Por la entrada real (2026-12-11, preliminar)
`bench/circuit_probe.mjs` mide ahora por defecto a través de nginx y Caddy (`--via gateway`). Pide `GET /api/v1/r4-probe`, una ruta de identity-api que no existe: Caddy la protege con `forward_auth` (que consulta la revocación en Redis) y, si deja pasar, identity-api responde 404 sin tocar Redis. Así la respuesta depende solo de la autenticación. Los tickets rotan entre 8 usuarios para no chocar con el límite por usuario. El modo `--via direct` repite la medición de arriba. Entorno: `make up` de esta rama (2 réplicas) en un portátil de 4 núcleos, una petición cada 50 ms, falla a los 5 s y recuperación a los 12 s. La medición formal del P4 se repite en la máquina común.

| Caso | Gateway | Corridas | Latencia durante la falla p50 / p95 | Respuestas durante la falla | 401 | Primer paso tras recuperar |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Redis colgado (`pause`) | `unhealthy_status 5xx` | 1 | 8022 / 8358 ms | 77 × 503 de Caddy y 55 pasos tardíos | 0 | 3,16 s |
| | **sin 503** (decisión 4) | 3, mediana | **6 / 1013 ms** | 133–134 × 503 de identity-api con `Retry-After` | **0** | **0,12 s** |
| Redis caído (`stop`) | `unhealthy_status 5xx` | 1 | 8027 / 8085 ms | 79 × 503 de Caddy y 31 pasos tardíos | 0 | 4,35 s |
| | **sin 503** (decisión 4) | 3, mediana | **6 / 1013 ms** | 116–118 × 503 de identity-api con `Retry-After` | **0** | 6,69 s |

**Hallazgo y corrección.** Con `unhealthy_status 5xx`, el 503 rápido de las réplicas no llegaba al cliente. Caddy contaba esos 503 como fallas de la réplica (`max_fails 3`) y, como todas comparten Redis, las sacaba a todas de rotación durante `fail_duration` (10 s). Cada petición esperaba `lb_try_duration` (8 s) y recibía el 503 genérico de Caddy, sin `Retry-After`, incluso en las rutas que no usan Redis. Los registros de Caddy lo confirman: `Server: Caddy`, 93 bytes, el cuerpo de `handle_errors`. Solo aparece con tráfico concurrente: de una en una, las peticiones tardan 1 s o 15 ms. Sin el 503 en `unhealthy_status` (decisión 4), el cliente recibe en milisegundos el 503 de identity-api.

**Recuperación.** Tras un `stop`, el primer paso llega unos 6,7 s después del `docker start`. No es un fallo: la llamada de prueba del semiabierto salió a los 10 s, con Redis todavía caído, falló tras 1 s y el circuito volvió a abrirse 5 s. El tiempo de recuperación depende del momento de esa prueba, entre casi 0 (`pause`: 0,12 s) y `CIRCUIT_OPEN_MS + REDIS_CALL_TIMEOUT_MS` (unos 6 s). Para acortarlo se baja `IDENTITY_CIRCUIT_OPEN_MS`, a cambio de más llamadas de prueba contra un Redis que arranca.

**Cierre ordenado con la corrección.** `bench/failover.py` (SIGTERM a una réplica a los 3 s, 400 peticiones a `/api/v1/healthz` cada 25 ms por el gateway): 400 de 400 respuestas 200 en 3 de 3 corridas. Sacar el 503 de la salud pasiva no afecta a la conmutación entre réplicas.

Pruebas automatizadas: `tests/circuitBreaker.test.ts` (estados, prueba única en semiabierto, timeout, errores de negocio), `tests/revocation.test.ts` (Redis caído abre el circuito; `ReplyError` no lo abre), `tests/centralAuth.test.ts` (503, no 401, sin auditar), `tests/eventStart.live.test.ts` (5xx abre el circuito, 4xx no, las salas `watch` siguen funcionando con `stream` abierto), `tests/resilience.http.test.ts` y `tests/shutdown.test.ts` (petición en curso que termina, `ECONNREFUSED` a las nuevas, timeout que sale con 1, `/healthz` en `draining`).

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| `opossum` (librería de Circuit Breaker para Node) | Añade una dependencia para unas 200 líneas, y su reloj interno complica las pruebas deterministas. El módulo propio recibe el reloj por inyección. |
| Fail-open: dejar pasar el token si Redis no responde | Un token revocado (invitado expulsado, ADR 0007/0013) volvería a entrar justo cuando falla Redis, y el escenario 4 de seguridad dejaría de cumplirse. |
| Solo `commandTimeout` en ioredis, sin circuito | Acota la espera a 1 s, pero cada petición la sigue pagando y Redis sigue recibiendo intentos mientras está caído. |
| Cortacircuitos en Caddy (salud pasiva) | Ya existe (ADR 0032), pero trata a identity-api como un todo: no distingue qué dependencia falló, y un 503 de una réplica sana la saca de rotación. |
| Mantener `npm start` | `npm` como PID 1 no garantiza reenviar SIGTERM a Node; `node` directo con tini sí lo garantiza. |

## Consecuencias
**Positivas**
- Una dependencia caída o colgada ya no deja peticiones esperando: se responde en milisegundos con un 503 que el cliente sabe reintentar (`Retry-After`).
- Ningún token válido recibe 401 por una falla de Redis, y ningún token sin verificar pasa.
- Se cierra el pendiente del ADR 0032: SIGTERM drena la réplica sin depender del reintento de Caddy.

**Negativas**
- Mientras el circuito está abierto, las peticiones siguen fallando aunque Redis ya haya vuelto, hasta la siguiente llamada de prueba: medido, hasta unos 6,7 s (`CIRCUIT_OPEN_MS` más el timeout de una prueba fallida).
- La salud pasiva del upstream de identity-api ya no reacciona al 503. Si una réplica quedara rota de un modo que solo produce 503 (y no 500, 502, 504 ni errores de conexión), Caddy seguiría enviándole tráfico. Hoy identity-api solo responde 503 por dependencias compartidas o en `draining`, y en ese caso la réplica ya rechaza conexiones nuevas.

**Riesgos**
- El escenario R3 (Redis con Sentinel) cambia cómo se construye el cliente en `getRedisClient()`: debe conservar el envoltorio del circuito y el `commandTimeout`.
- R2 (descubrimiento con Consul, PR #219) reescribe `identity_upstream` en el Caddyfile: al fusionarlo, el upstream debe conservar `unhealthy_status` sin el 503. `gateway/tests/test_resilience.py` lo exige.
- Los umbrales (5 fallos, 5 s, 1 s) se fijaron a mano. Se ajustan con la medición del stack completo.

## Referencias
- Código: `services/identity-api/src/resilience/`, `src/lifecycle/shutdown.ts`, `src/modules/tokens/revocation.ts`, `src/middlewares/centralAuth.ts`, `src/server.ts`, `docker-compose.yml`, `gateway/Caddyfile` (`identity_upstream`)
- Pruebas: `services/identity-api/tests/{circuitBreaker,shutdown,resilience.http}.test.ts`, `gateway/tests/test_resilience.py`
- Banco: `bench/circuit_probe.mjs`
- ADR relacionados: [0007](0007-revocacion-por-clave-redis-y-cierre-4001.md), [0030](0030-tickets-por-servicio-minimo-privilegio.md), [0032](0032-resiliencia-replicas-y-salud.md)
