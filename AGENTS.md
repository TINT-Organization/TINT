# 🤖 AGENT Guidelines — TINT Monorepo (raíz)

Este repositorio es un monorepo multi-lenguaje (Go, TypeScript, Python y C++). **Antes de modificar cualquier archivo, lee el `AGENTS.md` del dominio correspondiente** y respeta sus límites.

## Dominios
| Dominio | Ruta | Stack | Guía |
| :--- | :--- | :--- | :--- |
| Frontend | `apps/web` | React 18, TS, Vite, Tailwind | [apps/web/AGENTS.md](apps/web/AGENTS.md) |
| Android | `apps/android` | Kotlin, Jetpack Compose, OkHttp | [apps/android/AGENTS.md](apps/android/AGENTS.md) |
| Identidad | `services/identity-api` | Node 22, Express 5, Drizzle/PostgreSQL | [services/identity-api/AGENTS.md](services/identity-api/AGENTS.md) |
| Sincronización | `services/sync-core` | Go 1.22, WebSockets, Redis | [services/sync-core/AGENTS.md](services/sync-core/AGENTS.md) |
| Social & Gamificación | `services/social-core` | Go, Redis | [services/social-core/AGENTS.md](services/social-core/AGENTS.md) |
| Media Worker | `services/media-worker` | Python 3.11, FFmpeg, MinIO | [services/media-worker/AGENTS.md](services/media-worker/AGENTS.md) |
| Analítica | `services/analytics` | Python 3.11, Redis Streams, PostgreSQL, API HTTP de solo lectura | [services/analytics/AGENTS.md](services/analytics/AGENTS.md) |
| Centinela del Hot Spare | `services/pg-sentinel` | Python 3.11, psycopg; promueve el standby de PostgreSQL y aísla al primario viejo ([ADR 0035](docs/adr/0035-hot-spare-de-postgresql.md)) | [services/pg-sentinel/AGENTS.md](services/pg-sentinel/AGENTS.md) |
| Bitácora de auditoría | `services/audit-log` | Python 3.11, Redis Streams, PostgreSQL (solo INSERT + cadena de hashes), sin API pública | [services/audit-log/AGENTS.md](services/audit-log/AGENTS.md) |
| Voz | `services/voice-core` | C++23, Boost.Beast, hiredis, WebRTC P2P (solo señalización) | [services/voice-core/AGENTS.md](services/voice-core/AGENTS.md) |
| Transmisión en vivo | `services/stream-core` | C++23, libdatachannel v0.24.6 (SFU, WHIP/WHEP), Boost.Beast, hiredis | [services/stream-core/AGENTS.md](services/stream-core/AGENTS.md) |
| Ingesta WHIP externa (OBS) | `services/whip-ingest` | MediaMTX 1.22.1, GStreamer (H.264 → VP8), hook en Python 3.11 (stdlib) | [services/whip-ingest/README.md](services/whip-ingest/README.md) |
| Infra / CI | raíz, `.github/`, `scripts/`, `gateway/`, `reverse-proxy/`, `discovery/`, `postgres/`, `pg-router/` | Docker Compose, GitHub Actions, PostgreSQL 16 con Hot Spare y HAProxy 3.2.28 como `pg-router` ([ADR 0035](docs/adr/0035-hot-spare-de-postgresql.md)), nginx 1.27.5 en el borde ([ADR 0031](docs/adr/0031-nginx-en-el-borde-y-caddy-como-router.md)), Caddy 2.9.1 compilado con `caddy-ratelimit` v0.1.0 (límite de tasa del gateway, [ADR 0028](docs/adr/0028-limites-y-cabeceras-de-seguridad-en-el-gateway.md)) y el plugin de upstreams `consul` (`gateway/consul`, Go), registro de servicios Consul 2.1.1 con el registrador `discovery/registrar` (Go, sin dependencias; [ADR 0036](docs/adr/0036-service-discovery-con-consul.md)) | este archivo |

## Documentación
La documentación de features vive en [`docs/`](docs/README.md), con diagramas Mermaid:
- [Arquitectura](docs/arquitectura.md): servicios, **contratos entre dominios**, vistas de componentes y conectores y de despliegue, almacenes, puertos y CI/CD.
- [Decisiones de arquitectura (ADRs)](docs/adr/README.md): una decisión por archivo; una decisión nueva va como ADR en el mismo PR.
- [Usuarios, identidad y permisos](docs/usuarios-e-identidad.md): tipos de usuario, permisos, esquema de BD y tokens.
- [Dominio de Reproducción](docs/dominio-reproduccion.md): Canal Sync v2.
- [Dominio de Voz](docs/dominio-voz.md): canal de voz (voice-core).
- [Dominio de Transmisión en vivo](docs/dominio-transmision.md): transmisión del host por SFU (stream-core), salas `live` y cierre `ROOM_CLOSED`.
- [Contrato de eventos de analítica](docs/contrato-eventos-analitica.md): `analytics:events` y la API de KPIs.

**Actualiza el documento en el mismo PR** en el que cambie un flujo, un contrato, una tabla o una variable de entorno.

## Reglas Globales
1. **Un cambio, un dominio:** un PR no toca varios dominios, salvo contratos compartidos acordados (ver abajo). Si una feature cruza dominios, haz un PR por dominio y deja explícito el orden de merge.
2. **TDD obligatorio:** Red → Green → Refactor. Cobertura mínima **85 %** por servicio; el CI (`.github/workflows/ci-pipeline.yml`) bloquea el merge si no se cumple.
3. **Conventional Commits en español:** `tipo(alcance): descripción`, con el dominio como alcance: `feat(sync-core): …`, `fix(identity-api): …`, `docs(web): …`, `perf(sync-core): …`, `ci: …`, `chore: …`. El cuerpo explica el *porqué* y, si hay mediciones, las incluye.
4. **Ramas:** `main` (producción) y `develop` (integración) están protegidas. Trabaja en `feat/*`, `fix/*` o `chore/*` y abre el PR hacia `develop`.
5. **Infraestructura local:** `docker compose up -d` (PostgreSQL con su Hot Spare —`postgres`, `postgres-replica`, `pg-sentinel`, `pg-router`, ADR 0035—, Redis, MinIO, media-worker, analytics, audit-log, social-core, sync-core, voice-core, stream-core, whip-ingest, coturn, el registro de servicios —Consul y el registrador, [ADR 0036](docs/adr/0036-service-discovery-con-consul.md)— y el Firebase Auth Emulator para el login local del host, [ADR 0024](docs/adr/0024-login-local-con-firebase-auth-emulator.md)). **Nunca subas `.env`** ni credenciales; documenta las variables nuevas en el `.env.example` correspondiente. Los secretos se inyectan en tiempo de creación desde `.env` sin fallbacks inseguros en Compose (ADR 0022).
6. **Verificación:** `make test-all` antes de abrir un PR, más los comandos propios del dominio.
7. **Archivos ajenos:** los `.docx` de planeación en la raíz no se versionan. No los agregues a commits.
8. **Dependencias:** no agregues dependencias sin justificarlas en el commit y en el Stack Técnico del `AGENTS.md` del dominio. Fija versiones exactas en Go y prefiere versiones exactas en npm.

## Contratos compartidos
Cambiar uno exige actualizar **ambos lados**, sus pruebas y [docs/arquitectura.md](docs/arquitectura.md#5-contratos-compartidos-entre-dominios).

| Contrato | Lados | Fuente de verdad |
| :--- | :--- | :--- |
| Claims JWT HS256 (`sub`, `room_id`, `role`, `nick`, `jti`, `iss`, `aud`, `exp`); `aud` propia por servicio (`tint:api`, `tint:sync`, `tint:social`, `tint:voice`, `tint:stream`, `tint:analytics`), un solo elemento y comprobada antes que `exp`; tickets de `POST /api/v1/rooms/:id/tickets/:service` ([ADR 0030](docs/adr/0030-tickets-por-servicio-minimo-privilegio.md)) | identity-api ↔ sync-core, social-core, analytics, voice-core, stream-core | [usuarios-e-identidad §4](docs/usuarios-e-identidad.md#4-esquemas-de-tokens) |
| `JWT_SECRET` / `JWT_ISSUER` (iguales en todos; ≥ 32 bytes, `env-check` y cada servicio rechazan secretos débiles) / `JWT_AUDIENCE` (literal propio de cada servicio en Compose) | identity-api ↔ sync-core, social-core, analytics, voice-core, stream-core | `.env.example` raíz · `docker-compose.yml` |
| Protocolo del Canal Sync v2 (incl. `VOLUME`/`QUALITY`) | sync-core ↔ web | [sync-core/AGENTS.md](services/sync-core/AGENTS.md#protocolo-del-canal-sync) |
| Protocolo del Canal Social (chat con spoilers, reacciones, láser, encuestas, trivias, recap; moderación del chat —modo lento y silencio—, láser, encuestas y programación de trivias con el ticket `social` del host; `trivia_launch_now`; cierres `4001`/`4003`/`4010` tras el upgrade) y REST `GET /api/v1/social/rooms/{id}/chat` | social-core ↔ web | [social-core/AGENTS.md](services/social-core/AGENTS.md#protocolo-del-canal-social) |
| Comandos de reproducción en `room:{id}:sync` (solo lectura, para el recap) | sync-core → social-core | [arquitectura §5](docs/arquitectura.md#5-contratos-compartidos-entre-dominios) |
| Revocación `token:revoked:{jti}` + `REVOKED` (cierre `4001`; token caducado `4003`) | identity-api → sync-core, social-core, analytics, voice-core, web | [dominio-reproduccion §6.6](docs/dominio-reproduccion.md#66-retirar-a-un-invitado-f5) |
| Base de datos solo por `pg-router:5432` (`DATABASE_URL`; nunca un nodo directo) y `REPLICATION_PASSWORD` del rol `replicator` | infra ↔ identity-api, identity-migrate, analytics, audit-log, media-worker | [ADR 0035](docs/adr/0035-hot-spare-de-postgresql.md) · `docker-compose.yml` |
| `GET /role/{nodo}` de pg-sentinel (`primary`/`standby`/`fenced`/`unknown`) | pg-sentinel → pg-router (`role-check.sh`) | [pg-sentinel/AGENTS.md](services/pg-sentinel/AGENTS.md#contrato-con-pg-router) |
| Stream `media:uploads` + tabla `videos` (`id`, `storage_key`, `duration_ms`, `status`, `renditions`, `failure_reason`) + staging `incoming/{id}/original.*` (el worker publica `{id}/source.*` y reescribe `storage_key`; también `{id}/720p.mp4`/`{id}/360p.mp4` y sus alturas en `renditions`) | identity-api → media-worker | [dominio-reproduccion §6.7](docs/dominio-reproduccion.md#67-subida-y-cambio-de-vídeo) |
| Protocolo del Canal de Voz (`/ws/voice`: `voice_state`, `peer_joined`/`peer_left`, `signal`, `self_mute`/`host_mute` → `peer_muted`, `leave`, `error`; cierre `4008` con la voz llena, `4009` fuera del escenario y `4010` con la sala deshabilitada) y REST `PUT/DELETE /api/v1/voice/rooms/{id}/mutes/{user_id}` y `…/stage/{user_id}` (403 sin rol host/cohost) | voice-core ↔ web | [voice-core/AGENTS.md](services/voice-core/AGENTS.md#protocolo-del-canal-de-voz) |
| Cierre de sala `ROOM_CLOSED` en `room:{id}:sync` + clave `room:{id}:closed` + cierre `4010` + `410 {error:"Disabled"}` | identity-api → sync-core, social-core, voice-core, stream-core, web | [ADR 0019](docs/adr/0019-salas-live-y-cierre-room-closed.md) |
| API WHIP/WHEP `/api/v1/stream/*` + DataChannel `stream-events`; internos `/internal/events/start/{id}` y `/api/v1/internal/rooms/{id}/disable` | stream-core ↔ web, identity-api | [dominio-transmision §3–6](docs/dominio-transmision.md#3-api-whipwhep-apiv1stream) |
| `TURN_SECRET` (credenciales TURN efímeras) | voice-core, stream-core ↔ coturn | `.env.example` raíz |
| Entrada pública solo por `reverse-proxy` (nginx 80/443; `/tint-media/*` → MinIO con `MINIO_PUBLIC_ENDPOINT=https://<host>`); Caddy interno en `:8080` | infra ↔ web, identity-api | [ADR 0031](docs/adr/0031-nginx-en-el-borde-y-caddy-como-router.md) |
| Puertos locales: pg-router 5432 (`127.0.0.1`; los nodos de PostgreSQL no publican), social-core 8082, sync-core 8083, analytics 8084, voice-core 8085, stream-core 8086 (+ UDP 8087), coturn 3478, Firebase Auth Emulator 9099 (solo desarrollo, `127.0.0.1`) | infra ↔ web | `docker-compose.yml`, `.env.example` de la web |
| Redes de Compose por capa (`edge`, `app`, `data` interna en producción, `media`); bases de datos sin puertos publicados en producción y en `127.0.0.1` en desarrollo; todo servicio nuevo declara `networks:` | infra ↔ todos los servicios | [ADR 0027](docs/adr/0027-segmentacion-de-red-por-capas.md) · [arquitectura §7.6](docs/arquitectura.md#76-segmentacion-de-red-prototipo-3-escenario-3-adr-0027) |
| Registro de servicios: `x-discovered-services` en `docker-compose.yml` (nombre, puerto y ruta de salud de cada servicio que enruta el gateway; Consul chequea esa ruta y solo las instancias que la pasan reciben tráfico); tokens `CONSUL_MANAGEMENT_TOKEN`, `CONSUL_REGISTRAR_TOKEN` y `CONSUL_GATEWAY_TOKEN` (UUID distintos, uno por rol); Consul solo en la red `app` y su API en `127.0.0.1:8500` solo en desarrollo | infra ↔ identity-api, sync-core, social-core, analytics, voice-core, stream-core, web | [ADR 0036](docs/adr/0036-service-discovery-con-consul.md) · [arquitectura §5](docs/arquitectura.md#5-contratos-compartidos-entre-dominios) |
| Observabilidad y salud (`/healthz` con `status`/`service`; logs JSON a stdout con `LOG_LEVEL` configurable) | Todos los servicios (gateway, web, identity, sync, social, media-worker, analytics, audit-log, voice, stream, coturn, registrar) | [ADR 0021](docs/adr/0021-observabilidad-salud-y-logs.md) · [arquitectura §8.2](docs/arquitectura.md#82-observabilidad-salud-y-logs) |
| Inyección de secretos exclusivamente por entorno (`.env`, `env-check` fail-closed, sin fallbacks en Compose, `docker compose up -d --no-build`) | infra ↔ todos los servicios | [ADR 0022](docs/adr/0022-secretos-por-variables-de-entorno.md) · [arquitectura §7.4](docs/arquitectura.md#74-gestion-de-secretos-y-variables-de-entorno-ops-05-adr-0022) |
| API REST `/api/v1` (incl. bloqueo por dispositivo `room_bans` + `deviceId` en el claim, y biblioteca `GET /videos`) | identity-api → web | [identity-api/AGENTS.md](services/identity-api/AGENTS.md#api) |
| Stream `audit:events` (acciones sensibles y accesos negados; sin PII, best-effort) | identity-api → audit-log | [audit-log/AGENTS.md](services/audit-log/AGENTS.md#contrato-del-stream-auditevents) |
| Stream `analytics:events` (sin PII) | identity-api, social-core, sync-core, media-worker → analytics | [docs/contrato-eventos-analitica.md](docs/contrato-eventos-analitica.md) |
| API de lectura de analytics (`/api/v1/rooms/{id}/kpis`, `/reactions/heatmap`, `/timeline`) + ticket `analytics` de `POST /api/v1/rooms/:id/tickets/analytics` (solo el host dueño) | identity-api → web → analytics | [analytics/AGENTS.md](services/analytics/AGENTS.md#api-solo-lectura-puerto-analytics_port-por-defecto-8084) |

## Flujo de trabajo recomendado (humanos y agentes)
1. Lee este archivo, el `AGENTS.md` del dominio y el documento de `docs/` afectado.
2. Crea la rama desde `develop` (`feat/<dominio>-<descripcion>`).
3. Escribe la prueba que falla y comprueba que falla por el motivo correcto.
4. Implementa lo mínimo para que pase y luego refactoriza.
5. Corre el gate del dominio (abajo). En Go, siempre con `-race`.
6. Si cambió un flujo o un contrato, actualiza `docs/` y el `AGENTS.md`.
7. Haz commits pequeños con Conventional Commits y abre un PR por dominio hacia `develop` usando la plantilla.

## Gates por dominio
| Dominio | Comandos |
| :--- | :--- |
| Go (`sync-core`, `social-core`, `gateway/consul`, `discovery/registrar`) | `gofmt -l .` vacío · `go vet ./...` · `go test -race -coverprofile=coverage.out ./...` · `../../scripts/check-go-coverage.sh coverage.out 85` |
| `identity-api` | `npm ci` · `npm run typecheck` · `npx vitest run --coverage` |
| `apps/web` | `npm ci` · `npm run lint` · `npm run typecheck` · `npx vitest run --coverage` · `npm run build` |
| `apps/android` | `./gradlew testDebugUnitTest koverVerifyDebug assembleDebug` (JDK 17) |
| Python (`media-worker`, `analytics`, `audit-log`, `whip-ingest`, `pg-sentinel`) | `ruff check . && ruff format --check .` · `pytest --cov=src --cov-fail-under=85` |
| C++ (`voice-core`) | `clang-format --dry-run --Werror` · `ctest` con `-DVOICE_SANITIZE=address` y `=thread` · `gcovr --fail-under-line 85` (`make test-cpp`; ver su AGENTS.md para correrlo en Docker) |
| Carga del Canal Sync | `k6 run -e VUS=50 -e DURATION=20s services/sync-core/loadtest/sync.js` (CI); 500 VUs desde otra máquina |
| Infra / Secretos / Redes | `make secrets` (contrato estático y sintaxis compose) · `python3 -m unittest discover -s gateway/tests` (incluye la segmentación de red) · escaneo Gitleaks en CI |
| C++ (`stream-core`) | `make test-stream`: en la imagen dev (libdatachannel no está empaquetada) corre `clang-format`, ctest y `gcovr ≥ 85`. CI añade ASan+UBSan (con loopback de libdatachannel), TSan (`-DSTREAM_BUILD_RTC=OFF`), la imagen de runtime, `/healthz` y `scripts/smoke.py` (job `cpp-stream`) |
| Carga de la Transmisión | `make load-stream`: publicador VP8 simulcast y 50 viewers bot (libdatachannel) contra el contenedor; exige TTFF p95 < 2 s, 0 fallos y `409` al viewer 51. CI: `stream-load-smoke` (20 viewers, 15 s) |
| E2E de la transmisión | `make e2e-stream`: Chromium real (host y dos viewers con la web) contra un entorno propio y aislado (local, fuera de CI) |
| E2E del sistema | `make e2e-system` (con `make up`): Chromium real por `https://localhost` (gateway, forward_auth, CORS y orígenes reales) con login del Firebase Auth Emulator; flujos `watch` y `live` de punta a punta (local, fuera de CI). Corre antes de dar por buena una feature que cruce dominios |
| Descubrimiento de servicios | `make e2e-discovery`: stack reducido y aislado (nginx, Caddy, identity-api, Consul y el registrador, sin choques con `make up`); con tráfico constante por la entrada real mide cuánto tarda una réplica nueva en recibir tráfico y una caída (`kill`, `stop`, `pause`) en salir, que una caída de Consul no corte el servicio, y comprueba las ACL (local, fuera de CI) |
| Hot Spare de PostgreSQL (R1) | `make smoke-replication`: proyecto aislado; nodo perdido y caída con reinicio; exige RTO ≤ 10 s y RPO = 0 (CI: `replication-failover-smoke`). Contra tu stack: `make failover-db STIMULUS=lost\|crash` |
| Carga y E2E del Canal de Voz | `k6 run … services/voice-core/loadtest/voice.js` (CI, `voice-load-smoke`; local con `make load-voice`) · `make e2e-voice`: dos Chromium reales contra la web y `docker compose` (local) |

## Lecciones aprendidas (no repetir)
- **Mide con la infraestructura real** antes de afirmar algo sobre rendimiento: con miniredis no se reproducían los conflictos de `WATCH/MULTI` que con Redis real perdían comandos.
- **Orden de mensajes:** el `STATE` inicial debe encolarse antes de cualquier publicación por el bus; los clientes filtran por `version`.
- **Falla cerrado** en todo lo relacionado con autorización (revocación, tokens).
- **No relajes umbrales** para que una prueba pase: documenta el resultado y la causa probable.
- **Nunca confíes en un token sin verificar su firma**, ni como "respaldo": social-core aceptaba ID tokens de Firebase falsificados (bug hunting 2026-10). Única excepción acotada: los tokens `alg: none` del Firebase Auth Emulator en identity-api, solo en desarrollo y fallando cerrado en producción ([ADR 0024](docs/adr/0024-login-local-con-firebase-auth-emulator.md)).
- **No compares relojes distintos** (cliente vs. servidor) para rechazar mensajes: un navegador adelantado perdía el chat en silencio.
- **Rechazar antes del upgrade del WebSocket no le dice nada al navegador** (solo ve `1006` y reintenta): para estados terminales, haz upgrade y cierra con un código `4xxx`.
- **Prueba por la entrada real:** los E2E que iban directo a los puertos de cada servicio no vieron que ningún WebSocket pasaba el `forward_auth` del gateway (el navegador no manda `Authorization` en el handshake), ni que los orígenes y el CORS por defecto no incluían `https://localhost`. `make e2e-system` recorre el sistema por el gateway.
- **Un parón no es una desconexión:** un watchdog que declara perdido al host debe poder deshacerse si el medio vuelve por la misma sesión (stream-core cerraba la sala a los 60 s con el host transmitiendo).
- **Lo que el usuario escribe tarda:** un formulario que propone "este momento" debe tolerar que el momento pase mientras se rellena (trivia "en este momento").
- **Un PR siempre apunta a `develop`:** un PR mergeado sobre una rama de feature que ya se había mergeado nunca llega a `develop` (#192, #193 y #194 hubo que rescatarlos). Antes de mergear, revisa la rama base.
- **Los secretos de prueba deben ser de baja entropía** (`aaaa…`, `test-secret-…`): uno con pinta de aleatorio lo marca Gitleaks en CI aunque sea falso.
- **Un chequeo de salud necesita un tope propio:** el DNS de Docker no contesta por un contenedor matado y `connect_timeout` de libpq no cubre la resolución; el centinela tardaba ~5 s por chequeo (RTO 16 s) hasta acotar cada chequeo a 1 s (ADR 0035).
- Los subagentes trabajan en worktrees aislados: hay que integrar sus commits (`cherry-pick`), volver a correr las pruebas en el árbol principal y borrar los worktrees al terminar.
