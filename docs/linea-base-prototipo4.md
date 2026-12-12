# Línea base del Prototipo 4 (tabla "antes" común)

Medición de `develop` con el **escenario 4 cerrado** (ADR 0030 aceptado). Es la referencia "antes" contra la que se compara cada escenario del Prototipo 4. Mismo banco y mismo método que el P3 ([evolucion-prototipo3.md](evolucion-prototipo3.md), [pruebas-seguridad.md](pruebas-seguridad.md), [pruebas-rendimiento-lab6.md](pruebas-rendimiento-lab6.md)).

| Campo | Valor |
| :--- | :--- |
| Commit medido | `ca9963a` (develop tras #200–#214: S1–S5, nginx en el borde, 2 réplicas de identity-api, ticket por servicio sin audiencia legada) |
| Fecha | 2026-12-06 |
| Máquina | Una sola máquina (portátil Linux, 4 núcleos, 13 GB de RAM, Docker 29.9.2); el stack y el generador de carga comparten CPU |
| Generador | k6 v2.4.0 (imagen `grafana/k6:2.4.0`, red del host), `bench/run.py --local` |
| Imágenes | Construidas de ese commit con `bench/run.py --local --image-tag p4 prepare --commit ca9963a`, secretos aleatorios (`bench_secrets()`) |
| Datos crudos | `bench/results/p4/` (no se versionan) |

## 1. Tabla "antes" común

Mediana de 3 corridas (mín–máx) salvo donde se indica.

| Escenario | Métrica | Antes (P4) | Cómo se mide |
| :--- | :--- | :--- | :--- |
| S1 Canal seguro | Versiones de TLS ofrecidas | TLS 1.2 y 1.3 (ninguna legada) | `bench/run.py security` (`openssl s_client`) |
| S1 Canal seguro | HSTS | Presente | ídem |
| S2 Límites y cabeceras | Cabecera `Server` expuesta | **Sí** (hallazgo abierto) | ídem |
| S2 Límites y cabeceras | Ráfaga: respuestas 2xx / 429 | 197 / 4288 (4280–4300) | `measure`, fase de ráfaga |
| S2 Límites y cabeceras | Ráfaga: p95 | 13,96 ms (11,19–16,87) | ídem |
| S3 Redes por capa | Rutas internas (`/api/v1/internal/*`) sin token / con token de host | 404 / 404 | `security` |
| S3 Redes por capa | Puertos de bases de datos alcanzables | PostgreSQL, Redis, MongoDB y MinIO en `127.0.0.1` (modo desarrollo, ADR 0027; en producción no se publican) | `security` |
| S4 Mínimo privilegio | Tokens cruzados rechazados (AC1) | **20/20 (100 %)**; propios aceptados 5/5 | `bench/s4_matrix.py` |
| S4 Mínimo privilegio | Token `tint:room` legado (AC5) | Rechazado en los 5 servicios (401) | ídem |
| S4 Mínimo privilegio | Invitado pide ticket `analytics` (AC3) | 403 | ídem |
| S4 Mínimo privilegio | `sync-ticket` / `analytics-ticket` | 404 (retirados) | ídem |
| S4 Mínimo privilegio | p50 / p95 / p99 de emitir un ticket (AC6) | 9,01 / 12,6 / 14,1 ms (n = 200) | ídem |
| S4 Mínimo privilegio | `env-check` con un secreto de ejemplo | Aborta el arranque (exit 1, "valor de ejemplo") | `docker compose run env-check`; `gateway/tests/test_secret_quality.py` |
| S5 Auditoría | Acciones registradas vs. hechas | No medido en esta corrida | `bench/audit_run.py` |
| Rendimiento | API a 60 req/s: p50 / p95 / p99 | 8,14 / 12,22 / 15,09 ms; 0 % de fallos | `measure`, fase de latencia |
| Rendimiento | Canal Sync: p99 broadcast / p99 drift / p95 `ws_connecting` | 43 ms (41–56) / 0 ms / 285 ms (283–328) | `measure`, fase Sync |
| Rendimiento | CPU media de identity-api a 60 req/s (por réplica) | 14,6 % / 14,2 % | `measure`, `docker stats` |
| Rendimiento | Knee del Lab 6 por endpoint | Ver §2 | `bench/run.py lab6` |

## 2. Laboratorio 6 (curva por VUs)

Niveles 1, 50, 200, 500, 1000 y 2000 VUs, meseta de 30 s, 3 corridas por endpoint (opcionales `rooms` y `ssr`: 1 corrida). Stack reducido (nginx, Caddy, web, identity-api ×2, PostgreSQL, Redis, MinIO y el emulador).

![Lab 6, línea base del P4](img/linea-base-p4-lab6.png)

| Endpoint | p95 a 1 VU | Knee | Primer nivel degradado | Qué lo degrada |
| :--- | ---: | ---: | :--- | :--- |
| `gateway/caddy` (`/healthz`) | 0,75 ms | 1000 | 2000 (p95 112 ms) | CPU de la máquina |
| `gateway/proxy` (`/api/v1/healthz`) | 3,11 ms | 50 | 200 (14 % de 429) | Límite por IP de nginx |
| `gateway/auth` (playback por `forward_auth`) | 13,02 ms | 1 | 50 (80 % de 429) | Límite por usuario de Caddy |
| `playback` (invitado) | 12,73 ms | 1 | 50 (80 % de 429) | Límite por usuario de Caddy |
| `sync-ticket` (`POST /tickets/sync`, host) | 36,28 ms | 1 | 50 (80 % de 429) | Límite por usuario; desde 1000 VUs, además, 5xx/timeouts (2327 a 2000 VUs) |
| `claim` (público) | 27,53 ms | 50 | 200 (70 % de 429) | Límite por IP de nginx |
| `ssr` (`/invite/:code`) | 29,74 ms | 200 | 500 (24 % de fallos) | CPU de la web y de la máquina |
| `rooms` | — | — | — | **No medido**: el sembrado de 300 salas choca con el límite por usuario (igual que en el P3) |

**Cómo leerlo.** Con S2 activo, los `429` cuentan como fallo y marcan el knee mucho antes de que el sistema se sature: toda la carga sale de una IP y de pocos usuarios sintéticos. Por eso la latencia "baja" entre 50 y 1000 VUs en la gráfica: los `429` se responden rápido. La capacidad real solo se ve en lo que no limita S2 (`gateway/caddy`, `ssr`) y en los 5xx de `sync-ticket` desde 1000 VUs. Una comparación justa con el P4 necesita la misma máquina, los mismos límites y, si se quiere medir capacidad, usuarios e IPs suficientes para no chocar con S2.

## 3. Limitaciones

- **Una sola máquina.** El portátil llegó al 100 % de CPU en los niveles altos (posible límite del generador). Los 5xx de `sync-ticket` y la degradación de `caddy` y `ssr` a 2000 VUs pueden ser del generador y no del sistema.
- **No es comparable con la línea base del P3 en el servidor.** El p95 de `ws_connecting` (285 ms) no se puede contrastar con los 135 ms de [evidencia-linea-base.md](evidencia-linea-base.md) (AC6 de ADR 0030): aquellos se midieron en un servidor de 12 CPU con el generador en otro equipo por LAN y sin nginx delante. Esta tabla es la nueva referencia **en esta máquina**; cada escenario del P4 debe medirse igual.
- **Tokens de host del emulador** (`alg: none`): no pagan la verificación RS256 de producción.
- **S5 (auditoría)** (`bench/failover.py`) no se midió en esta corrida. La **conmutación por error de Redis** sí se midió después por el Canal Sync: ~7 s de promoción de Sentinel y, con el cliente go-redis afinado, un hueco de servicio de ~2 s (antes ~63 s), ver [ADR 0037](adr/0037-alta-disponibilidad-de-redis-con-sentinel.md) y [arquitectura §4.4](arquitectura.md#44-reliability--escenario-3-conmutación-por-error-de-redis).

## 4. Cómo repetirlo

```bash
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintp4 --services all prepare --commit <sha>
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintp4 --services all up
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintp4 --services all security --label p4/antes
python3 bench/s4_matrix.py --port 8443 --env-file bench/results/_src/p4/.env --out bench/results/p4/antes/s4-matrix.json
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintp4 --services all measure --label p4/antes --rate 60
(cd bench/results/_src/p4 && docker compose -p tintp4 down -v --remove-orphans)
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintlab6 lab6 --label p4/lab6-antes
python3 bench/run.py --local --ip 127.0.0.1 --image-tag p4 --project tintlab6 lab6 --label p4/lab6-antes --runs 1 --targets rooms,ssr
python3 bench/summarize.py bench/results/p4/antes
python3 bench/summarize.py --lab6 bench/results/p4/lab6-antes
```
