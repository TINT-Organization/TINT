# 🧭 Decisiones de arquitectura (ADRs)

Un **ADR** (*Architecture Decision Record*) registra una decisión de arquitectura importante: el problema, lo que se decidió, qué otras opciones había y qué consecuencias trae. Sirve para que quien llegue después entienda **por qué** el sistema es como es antes de cambiarlo.

Cada ADR de esta carpeta se escribió a partir de evidencia del repositorio (código, `docs/`, la sección "Lecciones aprendidas" del [AGENTS raíz](../../AGENTS.md), el [bug hunting de 2026-10](../bug-hunting-2026-10.md) y `git log`). La fecha es la del commit que implementó la decisión.

## Índice

| # | Decisión | Estado | Fecha | Dominios |
| :--- | :--- | :--- | :--- | :--- |
| [0001](0001-monorepo-multilenguaje-por-dominio.md) | Monorepo multilenguaje organizado por dominio | Aceptada | 2026-10-08 | Todos |
| [0002](0002-reloj-maestro-autoritativo-en-sync-core.md) | Reloj Maestro autoritativo en sync-core | Aceptada | 2026-10-10 | sync-core, web |
| [0003](0003-redis-pubsub-para-fanout-entre-replicas.md) | Redis Pub/Sub para el fan-out entre réplicas | Aceptada | 2026-10-10 | sync-core, social-core |
| [0004](0004-scripts-lua-en-lugar-de-watch-multi.md) | Scripts Lua en lugar de `WATCH/MULTI` | Aceptada | 2026-10-10 | sync-core, social-core |
| [0005](0005-canales-websocket-separados-sync-y-social.md) | Canales WebSocket separados para sync y social | Aceptada | 2026-10-10 | sync-core, social-core, web |
| [0006](0006-tickets-jwt-hs256-emitidos-por-identity-api.md) | Tickets JWT HS256 emitidos por identity-api | Aceptada | 2026-10-10 | identity-api, sync-core, social-core, analytics, web |
| [0007](0007-revocacion-por-clave-redis-y-cierre-4001.md) | Revocación por clave Redis y cierre `4001` | Aceptada | 2026-10-10 | identity-api, sync-core, social-core, analytics, web |
| [0008](0008-subida-directa-a-minio-con-url-firmada.md) | Subida directa a MinIO con URL firmada | Aceptada | 2026-10-11 | identity-api, web, media-worker, infra |
| [0009](0009-procesamiento-asincrono-con-redis-streams.md) | Procesamiento asíncrono con Redis Streams | Aceptada | 2026-10-10 | identity-api, media-worker, analytics, sync-core, social-core |
| [0010](0010-eventos-de-analitica-sin-pii.md) | Eventos de analítica sin PII | Aceptada | 2026-10-08 | analytics y todos los productores |
| [0011](0011-ambilight-precalculado-por-media-worker.md) | Ambilight precalculado por media-worker | Aceptada | 2026-10-10 | media-worker, identity-api, web |
| [0012](0012-trivia-con-reloj-del-servidor-y-ancla-del-recap.md) | Trivia con el reloj del servidor y el ancla del recap | Aceptada | 2026-10-11 | social-core, web |
| [0013](0013-bloqueo-de-invitados-por-dispositivo.md) | Bloqueo de invitados por dispositivo | Aceptada | 2026-10-11 | identity-api, web |
| [0014](0014-upgrade-y-cierre-4xxx-para-estados-terminales.md) | Upgrade y cierre `4xxx` para estados terminales en el Canal Sync | Aceptada | 2026-10-11 | sync-core, web, social-core |
| [0015](0015-voice-core-en-cpp-con-webrtc-p2p.md) | Canal de Voz en un servicio C++ con WebRTC P2P | Aceptada | 2026-10-30 | voice-core, infra, web |
| [0016](0016-ranking-de-trivia-persistente-y-desempate.md) | Ranking de trivia persistente y desempate por tiempo acumulado | Aceptada | 2026-10-31 | social-core, web |
| [0017](0017-despliegue-orientado-a-contenedores.md) | Despliegue orientado a contenedores y aprovisionamiento de MongoDB | Aceptada | 2026-11-01 | Infraestructura, identity-api |
| [0018](0018-stream-core-sfu-cpp-con-libdatachannel.md) | Transmisión en vivo con un SFU propio en C++ sobre libdatachannel | Aceptada | 2026-11-01 | stream-core, infra, web |
| [0019](0019-salas-live-y-cierre-room-closed.md) | Salas `live` y cierre de sala `ROOM_CLOSED` en todos los servicios | Aceptada | 2026-11-01 | identity-api, stream-core, sync-core, social-core, voice-core, web |
| [0020](0020-entrada-unica-https-y-topologia-produccion.md) | Entrada única HTTPS y topología de producción Compose | Aceptada | 2026-11-02 | Infraestructura, web |
| [0021](0021-observabilidad-salud-y-logs.md) | Salud y logs uniformes para operar los contenedores | Aceptada | 2026-11-02 | Todos los servicios, web, infraestructura |
| [0022](0022-secretos-por-variables-de-entorno.md) | Secretos exclusivamente por variables de entorno | Aceptada | 2026-11-02 | Infraestructura, CI/CD, todos |
| [0023](0023-instrucciones-de-ejecucion-del-prototipo.md) | Instrucciones de ejecución del prototipo y guía de revisión (OPS-06) | Aceptada | 2026-11-02 | Infraestructura, CI/CD, README |
| [0024](0024-login-local-con-firebase-auth-emulator.md) | Login local del host con el Firebase Auth Emulator | Aceptada | 2026-11-02 | Infraestructura, identity-api, web |
| [0025](0025-metadatos-del-chat-en-mongodb.md) | Metadatos del chat en MongoDB, sin el texto (SOC-07, DAT-02) | Aceptada | 2026-11-02 | social-core, Infraestructura |
| [0026](0026-app-android-nativa-kotlin.md) | App Android nativa en Kotlin | Aceptada | 2026-10-31 | android (nuevo), infra |
| [0027](0027-segmentacion-de-red-por-capas.md) | Segmentación de red: una red de Compose por capa | Aceptada | 2026-11-23 | Infraestructura |
| [0028](0028-limites-y-cabeceras-de-seguridad-en-el-gateway.md) | Límites de tasa y de tamaño y cabeceras de seguridad en el gateway (Prototipo 3, escenario 2) | Aceptada | 2026-11-23 | Infraestructura |
| [0029](0029-hsts-y-canal-seguro-en-el-gateway.md) | HSTS en el gateway para cerrar el canal seguro (Escenario 1) | Aceptada | 2026-11-23 | Infraestructura, CI |
| [0030](0030-tickets-por-servicio-minimo-privilegio.md) | Un ticket por servicio: audiencia propia y mínimo privilegio (Escenario 4) | Aceptada | 2026-11-23 | identity-api, sync, social, voice, stream, analytics, web, Android, infra |
| [0031](0031-nginx-en-el-borde-y-caddy-como-router.md) | nginx en el borde y Caddy como router interno | Aceptada | 2026-11-23 | Infraestructura, CI |
| [0032](0032-resiliencia-replicas-y-salud.md) | Resiliencia: réplicas de identity-api, salud y conmutación por error | Aceptada | 2026-11-23 | Infraestructura |
| [0033](0033-load-balancer-identity-api-y-sync-core.md) | Load Balancer sobre réplicas de identity-api y sync-core (Prototipo 4, Performance · Scenario 1) | Aceptada | 2026-12-10 | Infraestructura, sync-core |
| [0034](0034-competing-consumers-en-media-worker.md) | Competing Consumers en media-worker: 2 réplicas y un evento por lectura | Aceptada | 2026-12-09 | media-worker, infra |
| [0035](0035-hot-spare-de-postgresql.md) | Hot Spare de PostgreSQL: standby síncrono, centinela y router (escenario R1) | Propuesta | 2026-12-10 | Infraestructura, pg-sentinel (nuevo) |
| [0036](0036-service-discovery-con-consul.md) | Descubrimiento de servicios con Consul (R2) | Propuesta | 2026-12-09 | Infraestructura, CI |
| [0037](0037-alta-disponibilidad-de-redis-con-sentinel.md) | Alta disponibilidad de Redis con Sentinel (patrón Cluster, R3 escenario 3) | Aceptada | 2026-12-12 | Infraestructura, sync-core, identity-api, audit-log, analytics, media-worker |
| [0038](0038-cortacircuitos-y-cierre-ordenado-de-identity-api.md) | Cortacircuitos en las dependencias de identity-api y cierre ordenado (Escenario R4) | Propuesta | 2026-12-09 | identity-api, infra |
| [0039](0039-interoperabilidad-whip-externo-con-adaptador.md) | Interoperabilidad: publicar desde OBS con un adaptador WHIP y una capa sin simulcast | Propuesta | 2026-12-09 | stream-core, infraestructura |

```mermaid
flowchart LR
    A1["0001 monorepo"] --> A2["0002 Reloj Maestro"]
    A2 --> A3["0003 Pub/Sub entre réplicas"]
    A3 --> A4["0004 Lua en vez de WATCH/MULTI"]
    A2 --> A5["0005 canales separados"]
    A6["0006 tickets HS256"] --> A7["0007 revocación y 4001"]
    A7 --> A14["0014 upgrade y cierre 4xxx"]
    A7 --> A13["0013 bloqueo por dispositivo"]
    A7 --> A15["0015 voz C++ y WebRTC P2P"]
    A14 --> A15
    A8["0008 subida directa"] --> A9["0009 Redis Streams"]
    A9 --> A11["0011 Ambilight precalculado"]
    A9 --> A10["0010 analítica sin PII"]
    A3 --> A12["0012 trivia y reloj del servidor"]
    A12 --> A16["0016 ranking persistente y desempate"]
    A1 --> A17["0017 despliegue contenerizado y MongoDB"]
    A15 --> A18["0018 SFU C++ libdatachannel"]
    A7 --> A19["0019 salas live y ROOM_CLOSED"]
    A14 --> A19
    A18 --> A19
    A17 --> A20["0020 entrada única HTTPS y topología prod"]
    A5 --> A20
    A17 --> A21["0021 salud y logs uniformes"]
    A17 --> A22["0022 secretos por variables de entorno"]
    A17 --> A23["0023 instrucciones de ejecución del prototipo"]
    A23 --> A24["0024 login local con Firebase Auth Emulator"]
    A22 --> A24
    A17 --> A25["0025 metadatos del chat en MongoDB"]
    A12 --> A26["0026 app Android nativa en Kotlin"]
    A20 --> A27["0027 segmentación de red por capas"]
    A20 --> A28["0028 límites y cabeceras en el gateway"]
    A20 --> A29["0029 HSTS y canal seguro (Escenario 1)"]
    A6 --> A30["0030 un ticket por servicio (Escenario 4)"]
    A29 --> A31["0031 nginx en el borde, Caddy router"]
    A31 --> A32["0032 réplicas, salud y failover"]
    A32 --> A36["0036 descubrimiento con Consul (R2)"]
    A27 --> A36
    A32 --> A33["0033 load balancer identity-api y sync-core"]
    A32 --> A34["0034 Competing Consumers en media-worker"]
    A32 --> A35["0035 Hot Spare de PostgreSQL (R1)"]
    A27 --> A35
    A32 --> A37["0037 Redis con Sentinel (R3)"]
    A32 --> A38["0038 cortacircuitos y cierre ordenado (R4)"]
    A30 --> A38
    A18 --> A39["0039 WHIP externo con adaptador (interoperabilidad)"]
```

## Números reservados

Los números **0033–0039** quedan reservados para las decisiones del Prototipo 4. No se usan para otra cosa: quien tome uno lo anota aquí (número, tema y rama) antes de abrir el PR, así dos PRs en paralelo no chocan con el mismo número.

| Número | Tema | Rama |
| :--- | :--- | :--- |
| 0033 | Load Balancer sobre réplicas de identity-api y sync-core (P1) | `feat/p1-load-balancer` |
| 0034 | Competing Consumers en media-worker (P2) | `dev-juan` |
| 0035 | Confiabilidad R1: Hot Spare de PostgreSQL | `feat/r1-replication-hot-spare` |
| 0036 | Service Discovery con Consul (R2) | `feat/infra-service-discovery-consul` |
| 0037 | Alta disponibilidad de Redis con Sentinel (R3) | `feat/sync-core-redis-sentinel` |
| 0038 | Cortacircuitos y cierre ordenado de identity-api (R4) | `feat/identity-api-circuit-breaker` |
| 0039 | Interoperabilidad: WHIP externo (OBS) con adaptador | `feat/interop-whip-obs` |

## Formato

Copia [`0000-plantilla.md`](0000-plantilla.md) con el siguiente número libre y un nombre en *kebab-case* en español.

- **Encabezado:** Estado (`Propuesta`, `Aceptada`, `Reemplazada por NNNN` u `Obsoleta`), Fecha y Dominios afectados.
- **Contexto:** el problema y las fuerzas en juego (requisitos, mediciones, incidentes).
- **Decisión:** qué se hace, en presente y con nombres reales de archivos, claves y rutas.
- **Alternativas consideradas:** qué más se evaluó y por qué no se eligió.
- **Consecuencias:** positivas, negativas y riesgos.
- **Referencias:** código, documentos y commits.

Reglas:
1. Un ADR aceptado **no se reescribe**: si la decisión cambia, se crea uno nuevo y el viejo pasa a `Reemplazada por NNNN`. Sí se pueden corregir erratas y enlaces.
2. Un ADR nuevo va en el mismo PR que implementa la decisión, como el resto de `docs/`.
3. Si un detalle está previsto y no implementado, se marca así.
4. Los diagramas son Mermaid y deben compilar.
