# 🏛️ Arquitectura del sistema

> Vista general de TINT: servicios, componentes y conectores, almacenes de datos, contratos compartidos, despliegue y estado de implementación.
> Los detalles de cada feature están en sus propios documentos (ver [índice](README.md)) y las decisiones de arquitectura, en los [ADRs](adr/README.md).

## Índice
1. [Contexto](#1-contexto)
2. [Contenedores](#2-contenedores)
3. [Servicios y estado](#3-servicios-y-estado)
4. [Vista de componentes y conectores (C&C)](#4-vista-de-componentes-y-conectores-cc)
5. [Contratos compartidos entre dominios](#5-contratos-compartidos-entre-dominios)
6. [Almacenes de datos](#6-almacenes-de-datos)
7. [Vista de despliegue](#7-vista-de-despliegue)
8. [Puertos locales](#8-puertos-locales)
9. [Calidad, CI y CD](#9-calidad-ci-y-cd)
10. [Decisiones de arquitectura (ADRs)](#10-decisiones-de-arquitectura-adrs)
11. [Documentación por servicio](#11-documentación-por-servicio)

## 1. Contexto

```mermaid
flowchart LR
    HOST(["Host<br/>cuenta Google"])
    GUEST(["Invitado<br/>anónimo"])
    TINT["TINT<br/>Watch Party"]
    FIREBASE["Firebase Auth<br/>Google"]

    HOST -- "crea salas, invita, controla, modera" --> TINT
    GUEST -- "entra con un link y mira" --> TINT
    HOST -- "inicia sesión" --> FIREBASE
    TINT -- "verifica ID tokens" --> FIREBASE
```

## 2. Contenedores

```mermaid
flowchart TB
    subgraph cliente["Navegador"]
        WEB["apps/web<br/>React + Vite :5173"]
    end

    subgraph servicios["Servicios"]
        RP["reverse-proxy<br/>nginx :80/:443"]
        GW["gateway<br/>Caddy :8080 (interno)"]
        ID["identity-api<br/>TypeScript/Express :8081"]
        SYNC["sync-core<br/>Go :8083 · N réplicas"]
        SOCIAL["social-core<br/>Go :8082 · N réplicas"]
        MEDIA["media-worker<br/>Python + FFmpeg"]
        AN["analytics<br/>Python :8084"]
        VOICE["voice-core<br/>C++ :8085"]
        REG["registrar<br/>Go · registro de terceros"]
        CONSUL["consul<br/>registro de servicios :8500"]
    end

    subgraph datos["Infraestructura - docker compose"]
        PG["pg-router :5432<br/>HAProxy TCP (ADR 0035)"]
        PG1[("postgres<br/>primario")]
        PG2[("postgres-replica<br/>Hot Spare")]
        SEN["pg-sentinel<br/>Python"]
        RD[("Redis :6379")]
        MI[("MinIO :9000 / :9001")]
        MDB[("MongoDB :27017")]
        TURN["coturn :3478<br/>STUN/TURN"]
    end

    FB["Firebase Auth"]

    WEB -- "login con Google" --> FB
    WEB -- "HTTPS/WSS público" --> RP
    RP -- "HTTP :8080" --> GW
    RP -- "/tint-media/* (S3 firmado)" --> MI
    GW -- "token check + HTTP /api/v1" --> ID
    GW -- "token check + WebSocket /ws/sync" --> SYNC
    GW -- "token check + WebSocket /ws/social" --> SOCIAL
    GW -- "token check + HTTP KPIs" --> AN
    GW -- "token check + WebSocket /ws/voice" --> VOICE
    GW -- "instancias sanas (consultas bloqueantes, ADR 0036)" --> CONSUL
    REG -- "registra y da de baja réplicas" --> CONSUL
    CONSUL -. "chequeo HTTP /healthz" .-> ID
    WEB -. "audio WebRTC P2P entre navegadores, STUN/TURN" .-> TURN
    VOICE -- "revocación, PSUBSCRIBE REVOKED" --> RD
    WEB -- "PUT y GET de vídeo y ambilight.json, URLs firmadas" --> MI
    ID -- "JWKS" --> FB
    ID --> PG
    ID -- "revocación · XADD media:uploads · XADD analytics:events" --> RD
    ID -. "firma URLs PUT y GET · HEAD al confirmar · DELETE si supera el tamaño" .-> MI
    SYNC -- "sync_state, Pub/Sub, presencia, XADD analytics:events" --> RD
    SOCIAL -- "chat, moderación, encuestas, recap, trivias, Pub/Sub, XADD analytics:events" --> RD
    SOCIAL -- "historial de chat (SOC-07)" --> MDB
    RD -- "XREADGROUP media:uploads" --> MEDIA
    MEDIA -- "XADD analytics:events" --> RD
    MEDIA -- "source, 720p, 360p, ambilight.json" --> MI
    MEDIA -- "UPDATE videos" --> PG
    AN -- "XREADGROUP analytics:events · revocación" --> RD
    AN -- "telemetry_events, room_kpis,<br/>room_heatmap, daily_active_users" --> PG
    PG -- "solo al primario" --> PG1
    PG1 == "WAL síncrono, slot" ==> PG2
    SEN -- "chequeo 1 s · pg_promote · fencing" --> PG1
    SEN -- "chequeo 1 s · pg_promote · fencing" --> PG2
    PG -- "GET /role/{nodo}" --> SEN
```

## 3. Servicios y estado

| Servicio | Responsabilidad | Estado | Guía |
| :--- | :--- | :--- | :--- |
| `apps/web` | UI: login, dashboard, gestión de salas, invitación, biblioteca y subida de vídeo, reproductor sincronizado con barra del host (volumen, calidad, velocidad), puntero láser, Ambilight, chat con moderación y spoilers, encuestas, trivia, recap, bloqueo de invitados y analítica de la sala | ✅ Implementado (UI nueva con `framer-motion`, logo SVG, Ambilight y láser) | [README](../apps/web/README.md) · [AGENTS](../apps/web/AGENTS.md) |
| `apps/android` | App nativa en Kotlin (Jetpack Compose) que consume los mismos contratos que la web: REST `/api/v1`, Canal Sync v2 y Canal Social ([ADR 0026](adr/0026-app-android-nativa-kotlin.md)) | 🟡 Implementado: cliente REST y APK de debug (AND-08, AND-09), login con Google (AND-01), unirse por link o código (AND-02), reproducción sincronizada con Media3 (AND-03) y chat, reacciones, trivia, encuestas (ver y votar) y puntero láser (ver) del Canal Social (AND-04, AND-05). transmisión en vivo como espectador por WHEP (AND-06). y voz P2P con permiso de micrófono (AND-07). Con esto la app cubre los siete tickets AND | [README](../apps/android/README.md) · [AGENTS](../apps/android/AGENTS.md) |
| `services/identity-api` | Usuarios, salas (renombrar, borrado lógico), invitaciones, tokens (guest token `tint:api` y un ticket por servicio con `POST /rooms/:id/tickets/:service`, [ADR 0030](adr/0030-tickets-por-servicio-minimo-privilegio.md)), subida y reproducción de vídeo, biblioteca `GET /videos`, invitados (retirar y bloquear por dispositivo con `room_bans`) | ✅ Implementado | [README](../services/identity-api/README.md) · [AGENTS](../services/identity-api/AGENTS.md) |
| `services/sync-core` | Reloj Maestro, Canal Sync v2 (`PLAY`/`PAUSE`/`SEEK`/`RATE`/`LOAD`/`VOLUME`/`QUALITY`), drift, presencia, delegación, revocación, métricas | ✅ Implementado (v2) | [README](../services/sync-core/README.md) · [AGENTS](../services/sync-core/AGENTS.md) |
| `services/social-core` | Chat en vivo (`/ws/social`) con moderación (modo lento y silencio) y spoilers, reacciones, puntero láser, encuestas, recap y trivias con rankings | 🟢 Chat, moderación, spoilers, reacciones, láser, encuestas, recap y trivias implementados. Heatmap: solo los buckets de 5 s en memoria (`internal/reactions/buckets.go`); las claves `room:{id}:heatmap` y `video:{id}:heatmap:history` y el evento de heatmap en vivo cada 1 s están **previstos**. La retransmisión de Ambilight en vivo también está **prevista** (hoy la web descarga `ambilight.json` por HTTP) | [README](../services/social-core/README.md) · [AGENTS](../services/social-core/AGENTS.md) |
| `services/media-worker` | Consume `media:uploads`: valida con `ffprobe`, normaliza a MP4 H.264 + AAC, extrae el Ambilight, publica el vídeo, las calidades 720p/360p y `ambilight.json`; estado de `videos`; publica `media_processed` | ✅ Implementado (servicio de docker compose, verificado de punta a punta) | [README](../services/media-worker/README.md) · [AGENTS](../services/media-worker/AGENTS.md) |
| `services/voice-core` | Canal de voz (`/ws/voice`): salas de voz, membresía con cupo, autorización con JWT y revocación, señalización WebRTC P2P, silencio propio y del host (WS y REST) | 🟢 Fases 1 a 4 (unirse, señalización, salida, revocación en vivo, silencios persistidos, TURN efímero y tarjeta "Voz" en `WatchRoom`). Fase 5: carga k6 en CI y E2E con dos navegadores (`make e2e-voice`, local) ([dominio-voz §7](dominio-voz.md#7-plan-por-fases)) | [README](../services/voice-core/README.md) · [AGENTS](../services/voice-core/AGENTS.md) |
| `services/analytics` | Ingesta de `analytics:events`, sanitización, KPIs por sala, retención de 90 días y API de solo lectura de KPIs, heatmap de reacciones y línea de tiempo para el host | ✅ Implementado (consumidor, migraciones y API; servicio de docker compose) | [README](../services/analytics/README.md) · [AGENTS](../services/analytics/AGENTS.md) · [contrato de eventos](contrato-eventos-analitica.md) |

<a id="vista-de-componentes-y-conectores"></a>

## 4. Vista de componentes y conectores (C&C)

Muestra los componentes **en tiempo de ejecución** y los conectores por los que interactúan. Cada conector está rotulado con su tipo y protocolo. Ancla estable para enlazar esta vista: `arquitectura.md#vista-de-componentes-y-conectores`.

> social-core **no** tiene heatmap en vivo ni retransmisión de Ambilight (solo `reactions.Buckets` en memoria y los buckets de 5 s del recap en Redis), y no expone `/metrics`: solo sync-core lo hace.

```mermaid
flowchart LR
    subgraph presentation["Presentación"]
        WEB["web SPA<br/>useSyncSocket · useSocialSocket<br/>apiFetch · useAmbilight"]
    end

    subgraph gateway["Gateway"]
        GW["nginx :80/:443 → Caddy :8080<br/>(ADR 0031)"]
    end

    subgraph discovery["Descubrimiento (ADR 0036)"]
        CONSUL["Consul<br/>registro de servicios"]
        REG["registrar"]
    end

    subgraph logic["Lógica de aplicación"]
        ID["identity-api"]
        SYNC["sync-core<br/>réplicas 1..N"]
        SOCIAL["social-core<br/>réplicas 1..N"]
        MW["media-worker"]
        AN["analytics"]
        VC["voice-core<br/>1 réplica"]
    end

    subgraph external["Dependencias externas"]
        FB["Firebase Auth<br/>externo"]
        TURN["coturn<br/>STUN/TURN"]
    end

    subgraph data["Datos"]
        PG[("PostgreSQL")]
        RD[("Redis")]
        MI[("MinIO<br/>bucket tint-media")]
        MDB[("MongoDB<br/>social.chat_message_meta")]
    end

    WEB -- "C1 · Firebase JS SDK · ID token RS256" --> FB
    WEB -- "C2 · REST/HTTP /api/v1 · Bearer Firebase o guest token" --> GW
    GW -- "C0 · forward_auth + headers X-User-*" --> ID
    GW == "C3 · WebSocket Canal Sync v2 · JSON o MessagePack" ==> SYNC
    GW == "C4 · WebSocket Canal Social · JSON" ==> SOCIAL
    GW -- "C5 · REST/HTTP KPIs · Bearer ticket analytics" --> AN
    WEB -- "C6 · S3 HTTP con URL firmada · PUT y GET" --> MI
    ID -- "C7 · HTTPS JWKS · verifica ID token" --> FB
    ID -- "C9 · SQL" --> PG
    MW -- "C9 · SQL" --> PG
    AN -- "C9 · SQL" --> PG
    ID -- "C10 · S3 API · HEAD y DELETE" --> MI
    MW -- "C10 · S3 API · GET y PUT" --> MI
    SOCIAL -- "C20 · MongoDB · metadatos de chat" --> MDB
    ID -. "C11 · clave token:revoked:jti + PUBLISH REVOKED" .-> RD
    SYNC <-. "C12 · Pub/Sub room:id:sync · claves sync_state y presencia" .-> RD
    SOCIAL <-. "C13 · Pub/Sub room:id:social · lee room:id:sync · claves room:id:chat, poll, recap, trivia" .-> RD
    ID -. "C14 · Stream XADD media:uploads" .-> RD
    RD -. "C14 · Stream XREADGROUP media-workers" .-> MW
    ID & SYNC & SOCIAL & MW -. "C15 · Stream XADD analytics:events" .-> RD
    RD -. "C15 · Stream XREADGROUP analytics-workers" .-> AN
    SYNC & SOCIAL & AN & VC -. "C11 · EXISTS token:revoked:jti" .-> RD
    WEB == "C16 · WebSocket Canal de Voz · JSON · señalización y silencios" ==> VC
    WEB -- "C18 · REST silencios del host · Bearer ticket voice" --> VC
    VC -- "C18 · SISMEMBER/SADD room:id:voice:muted" --> RD
    WEB -. "C17 · WebRTC P2P entre navegadores · STUN/TURN" .-> TURN
    RD -. "C11 · PSUBSCRIBE room:*:sync · REVOKED" .-> VC
    ID -- "C19 · HTTP interno start/stop · deadline 5 s" --> SYNC
    ID -- "C19 · HTTP interno start/stop · deadline 5 s" --> SOCIAL
    ID -- "C19 · HTTP interno start/stop · deadline 5 s" --> AN
    REG -- "C21 · HTTP agent API · registro y baja de instancias" --> CONSUL
    GW -- "C22 · HTTP consultas bloqueantes · instancias sanas" --> CONSUL
    CONSUL -. "C23 · chequeo HTTP /healthz cada 1 s" .-> ID & SYNC & SOCIAL & AN & VC
```

**Leyenda**

| Trazo | Significado |
| :--- | :--- |
| `──▶` línea continua | Petición/respuesta **síncrona** (HTTP, SQL, S3) |
| `══▶` línea gruesa | Conexión **WebSocket** persistente y bidireccional |
| `- -▶` línea punteada | Interacción **asíncrona** o por estado compartido a través de Redis (Pub/Sub, Streams, claves) |
| `( )` cilindro | Almacén de datos |
| `Cn` | Identificador del conector en la tabla de abajo |

### 4.1 Estilos y patrones arquitectónicos

| Estilo o patrón | Aplicación en TINT | Justificación |
| :--- | :--- | :--- |
| Arquitectura orientada a servicios por dominio | `identity-api`, `sync-core`, `social-core`, `media-worker`, `analytics` y `voice-core` separan identidad, reproducción, interacción social, procesamiento multimedia, analítica y voz | Cada dominio conserva sus reglas y almacenes; los contratos compartidos se documentan explícitamente y coordinan cambios entre dominios ([§5](#5-contratos-compartidos-entre-dominios)). |
| Entrada única: reverse proxy + gateway | nginx recibe el tráfico público (TLS, HSTS, límite por IP, `/tint-media/*`) y Caddy, ya interno, ejecuta `forward_auth` y enruta REST y WebSocket hacia los servicios ([ADR 0031](adr/0031-nginx-en-el-borde-y-caddy-como-router.md)) | Centraliza autenticación, CORS, orígenes y terminación de entrada sin exponer los servicios internos directamente ([ADR 0020](adr/0020-entrada-unica-https-y-topologia-produccion.md)). |
| Comunicación síncrona solicitud/respuesta | REST/HTTP entre la web, el gateway y las APIs; SQL y S3 para operaciones que requieren respuesta inmediata | Es adecuada para login, tickets, playback, moderación y URLs firmadas, donde el consumidor necesita el resultado antes de continuar. |
| Mensajería asíncrona y fan-out | Redis Pub/Sub distribuye estado en tiempo real; Redis Streams desacopla `media:uploads` y `analytics:events` con grupos y acuses | Pub/Sub reduce la latencia de réplicas y Streams aporta persistencia temporal, reintentos y `XACK` para trabajos que no deben bloquear los caminos interactivos ([ADR 0003](adr/0003-redis-pubsub-para-fanout-entre-replicas.md), [ADR 0009](adr/0009-procesamiento-asincrono-con-redis-streams.md)). |
| Separación de almacenes por responsabilidad | PostgreSQL conserva datos relacionales, Redis estado efímero y coordinación, MinIO objetos multimedia y MongoDB metadatos de chat | Cada almacén se usa según sus propiedades y el ownership queda delimitado por servicio; los contenidos y responsabilidades están enumerados en [§6](#6-almacenes-de-datos). |
| Descubrimiento de servicios: registro, registro de terceros y descubrimiento del lado del servidor | Consul guarda las instancias de cada servicio con su chequeo de salud; el registrador las registra a partir del DNS de Docker y el gateway enruta solo a las sanas ([ADR 0036](adr/0036-service-discovery-con-consul.md)) | Una réplica nueva recibe tráfico solo cuando pasa su chequeo y una caída o colgada sale en segundos, sin recargar Caddy ni tocar el código de los servicios; si Consul cae, el gateway vuelve al DNS de Docker. |
| WebSocket persistente para tiempo real | Canales Sync, Social y Voz mantienen conexiones bidireccionales, mientras WebRTC transporta el audio entre navegadores | Evita sondeos para eventos interactivos y permite cierres terminales con códigos de dominio (`4001`, `4003`, `4008`, `4010`) cuando el estado debe llegar al cliente ([ADR 0014](adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md)). |
| Disponibilidad: redundancia activa y conmutación por error del estado compartido (patrón Cluster) | Redis en alta disponibilidad con Sentinel: una réplica y 3 Sentinels (quórum 2) promueven la réplica si cae el primario; el cliente de sync-core, identity-api, audit-log, analytics y media-worker descubre el primario por los Sentinels (overlay opt-in) | Tolera la caída del almacén de estado caliente (Reloj Maestro, presencia, revocación, streams). Táctica *Recover from faults* (active redundancy + failover). Medido en el escenario 3 ([ADR 0037](adr/0037-alta-disponibilidad-de-redis-con-sentinel.md), [§4.4](#44-reliability--escenario-3-conmutación-por-error-de-redis)). |

Estos estilos se combinan: el gateway y REST resuelven la entrada y las operaciones síncronas; los WebSocket y Redis cubren coordinación en tiempo real; y los Streams aíslan procesamiento que puede ser eventual. La vista distingue el **tipo de conector** de la **capa del componente**, para que un enlace HTTP no se confunda con un bus asíncrono o un almacén.

### 4.2 Tabla de conectores

| Id | Tipo | Origen → destino | Protocolo | Sincronía | Contrato o fuente de verdad |
| :--- | :--- | :--- | :--- | :--- | :--- |
| C0 | Autenticación central | gateway → identity-api | Caddy `forward_auth` a `GET /api/v1/internal/auth/check`; copia `X-User-Id`, `X-User-Sub`, `X-User-Role`, `X-User-Room-Id`, `X-User-Nick` solo tras validar el Bearer. En `/ws/*` el navegador no puede mandar `Authorization`: el token va en `?token=` y se lee de `X-Forwarded-Uri`; la ruta se normaliza (decodifica `%xx`, minúsculas, `//`, `..`) y sin `X-Forwarded-Uri` responde `401`; la audiencia esperada sale de la ruta (`/ws/sync` → `tint:sync`, `/ws/social` y `/api/v1/social/` → `tint:social`, `/ws/voice` y `/api/v1/voice/` → `tint:voice`, `/api/v1/stream/` → `tint:stream`, KPIs → `tint:analytics`, resto de `/api/` → `tint:api`; [ADR 0030](adr/0030-tickets-por-servicio-minimo-privilegio.md)). Ahí se exigen firma HS256, `iss`, `aud` y presencia de `exp`, pero la caducidad y la revocación las rechaza cada servicio tras el upgrade (`4003`/`4001`), para que el navegador reciba el código y no un `1006` | Síncrono (caché JWKS) | AC1–AC3 de GW-02; tokens inválidos (firma, emisor o audiencia) se rechazan con 401 antes del upstream |
| C1 | Autenticación externa | web → Firebase Auth | Firebase JS SDK (`signInWithPopup`), ID token RS256 | Síncrono | [usuarios-e-identidad §4](usuarios-e-identidad.md#4-esquemas-de-tokens) |
| C2 | REST | web → identity-api | HTTP/JSON `/api/v1`, `Authorization: Bearer` (ID token de Firebase o guest token) | Síncrono | [identity-api/AGENTS.md § API](../services/identity-api/AGENTS.md#api) |
| C3 | WebSocket Canal Sync v2 | web ↔ sync-core | `GET /ws/sync?room_id&token`; JSON o MessagePack (`tint.sync.msgpack`); cierres terminales `4001`/`4003` | Asíncrono bidireccional (latido 1 s) | [sync-core/AGENTS.md § Protocolo](../services/sync-core/AGENTS.md#protocolo-del-canal-sync) · [dominio-reproduccion](dominio-reproduccion.md) |
| C4 | WebSocket Canal Social | web ↔ social-core | `GET /ws/social?room_id&token` (o `Authorization`); JSON; ping cada 20 s | Asíncrono bidireccional | [social-core/AGENTS.md § Protocolo](../services/social-core/AGENTS.md#protocolo-del-canal-social) |
| C5 | REST de solo lectura | web → analytics | HTTP/JSON `GET /api/v1/rooms/{id}/kpis`, `/reactions/heatmap`, `/timeline`; Bearer ticket `analytics` (`aud tint:analytics`); CORS | Síncrono | [analytics/AGENTS.md § API](../services/analytics/AGENTS.md#api-solo-lectura-puerto-analytics_port-por-defecto-8084) |
| C6 | S3 con URL firmada | web → MinIO | HTTP `PUT` (subida a `incoming/{id}/original.*`) y `GET` (vídeo, calidades, `ambilight.json`) con firma SigV4 calculada por identity-api | Síncrono | [dominio-reproduccion §6.7](dominio-reproduccion.md#67-subida-y-cambio-de-vídeo) |
| C7 | Verificación de token | identity-api → Google | HTTPS JWKS `securetoken@system.gserviceaccount.com` (`jwks-rsa`, en caché) | Síncrono (con caché) | [usuarios-e-identidad §4](usuarios-e-identidad.md#4-esquemas-de-tokens) |
| C8 | *(retirado)* | — | social-core ya no verifica ID tokens de Firebase: solo acepta su ticket `social` HS256 ([ADR 0030](adr/0030-tickets-por-servicio-minimo-privilegio.md)) | — | — |
| C9 | SQL | identity-api, media-worker, analytics → PostgreSQL | Drizzle ORM (identity-api), `psycopg` 3 (Python) | Síncrono | [usuarios-e-identidad §3](usuarios-e-identidad.md#3-esquema-de-datos-postgresql) · [analytics/AGENTS.md](../services/analytics/AGENTS.md#modelo-de-datos-involucrado) |
| C10 | S3 API | identity-api, media-worker → MinIO | HTTP/S3 con `@aws-sdk/client-s3` (HEAD, DELETE) · `boto3` (GET, PUT) | Síncrono | [media-worker/AGENTS.md](../services/media-worker/AGENTS.md#modelo-de-datos-involucrado) |
| C11 | Clave Redis + Pub/Sub | identity-api → sync-core, social-core, analytics, voice-core | `SET token:revoked:{jti} 1 EXAT exp` + `PUBLISH room:{id}:sync REVOKED{jti}`; los consumidores hacen `EXISTS` en el handshake o en cada petición | Asíncrono (aviso) + consulta síncrona | [dominio-reproduccion §6.6](dominio-reproduccion.md#66-retirar-a-un-invitado-f5) · [ADR 0007](adr/0007-revocacion-por-clave-redis-y-cierre-4001.md) |
| C12 | Redis Pub/Sub + claves | sync-core ↔ sync-core (réplicas) | `room:{id}:sync` (JSON), CAS Lua sobre `room:{id}:sync_state`, ZSET de presencia | Asíncrono (fan-out) | [dominio-reproduccion §7](dominio-reproduccion.md#7-modelo-de-datos-en-redis) · [ADR 0003](adr/0003-redis-pubsub-para-fanout-entre-replicas.md) |
| C13 | Redis Pub/Sub + claves | social-core ↔ social-core; sync-core → social-core (solo lectura) | `room:{id}:social` (dedup por `event_id`); suscripción de solo lectura a `room:{id}:sync` (comandos para recap y trivias, `REVOKED`) | Asíncrono | [social-core/AGENTS.md § Modelo de datos](../services/social-core/AGENTS.md#modelo-de-datos-involucrado) |
| C14 | Redis Stream | identity-api → media-worker | `XADD media:uploads MAXLEN ~ 10000 * video_id <id>` → `XREADGROUP` grupo `media-workers` + `XACK` | Asíncrono (cola) | [dominio-reproduccion §6.7](dominio-reproduccion.md#67-subida-y-cambio-de-vídeo) · [ADR 0009](adr/0009-procesamiento-asincrono-con-redis-streams.md) |
| C16 | WebSocket Canal de Voz | web ↔ voice-core | `GET /ws/voice?room_id&token`; JSON (`voice_state`, `peer_joined`/`peer_left`, `signal`, `self_mute`/`host_mute` → `peer_muted`, `leave`, `error`); cierres `4001`/`4003`/`4008`; keep-alive con ping (20 s) | Asíncrono bidireccional | [voice-core/AGENTS.md § Protocolo](../services/voice-core/AGENTS.md#protocolo-del-canal-de-voz) · [dominio-voz](dominio-voz.md) |
| C18 | REST de moderación de voz | web → voice-core · voice-core → Redis | `PUT`/`DELETE /api/v1/voice/rooms/{id}/mutes/{user_id}` con `Bearer` ticket `voice` de host/cohost (`403` sin rol); CORS; se guarda en `room:{id}:voice:muted` (SET, TTL 24 h) y se anuncia `peer_muted` | Síncrono | [voice-core/AGENTS.md § API REST](../services/voice-core/AGENTS.md#api-rest-de-moderación) |
| C17 | WebRTC P2P + STUN/TURN | web ↔ web (mesh) · web → coturn | Audio Opus por DTLS-SRTP entre navegadores; ICE con STUN y relay TURN (`coturn` `:3478`) | Asíncrono (medios en tiempo real) | [ADR 0015](adr/0015-voice-core-en-cpp-con-webrtc-p2p.md) |
| C19 | Orquestación de arranque | identity-api → sync-core, social-core, analytics | `POST`/`DELETE /internal/events/start/{room_id}`; identidad llama en orden y compensa en orden inverso; deadline de 5 s por dependencia; no se publica por Caddy | Síncrono | Issue #75; `services/identity-api/src/modules/eventStart` |
| C15 | Redis Stream | identity-api, sync-core, social-core, media-worker → analytics | `XADD analytics:events MAXLEN ~ 100000` → `XREADGROUP` grupo `analytics-workers` + `XACK` tras el commit | Asíncrono, best-effort | [contrato-eventos-analitica](contrato-eventos-analitica.md) · [ADR 0010](adr/0010-eventos-de-analitica-sin-pii.md) |
| C21 | Registro de servicios | registrar → Consul | HTTP `PUT /v1/agent/service/register` y `/deregister/{id}` con el token `tint-registrar` (solo escribe los servicios de `x-discovered-services`); una instancia `nombre-ip` por IP del DNS de Docker, con chequeo HTTP | Síncrono, cada 1 s | [ADR 0036](adr/0036-service-discovery-con-consul.md) · `discovery/registrar` |
| C22 | Descubrimiento | gateway → Consul | HTTP `GET /v1/health/service/{servicio}?passing=true` con consultas bloqueantes (espera 10 s) y el token `tint-gateway` (solo lectura); plugin `http.reverse_proxy.upstreams.consul`; si Consul no responde, la última lista sana 30 s (`max_stale`) y luego el DNS de Docker | Asíncrono (larga espera) | [ADR 0036](adr/0036-service-discovery-con-consul.md) · `gateway/consul` |
| C23 | Chequeo de salud | Consul → réplicas de cada servicio descubierto | HTTP `GET /healthz` (identity-api `/api/v1/healthz`) cada 1 s, timeout 1 s, crítica tras 2 fallos; sin pasarlo la instancia no recibe tráfico | Síncrono, periódico | [§8.2](#82-observabilidad-salud-y-logs) · [ADR 0021](adr/0021-observabilidad-salud-y-logs.md) |
| C20 | Almacén documental | social-core → MongoDB | Driver MongoDB; inserta metadatos sin texto en `social.chat_message_meta`, con índice `{room_id, received_at}` y TTL | Síncrono con escritura diferida | [ADR 0025](adr/0025-metadatos-del-chat-en-mongodb.md) |

#### Handshake WebSocket por el gateway (C0)

El navegador no puede mandar `Authorization` al abrir un WebSocket. La web pone el token en `?token=`; Caddy lo reenvía al `forward_auth` en `X-Forwarded-Uri`, e identity-api solo exige firma, `iss` y `aud`. La caducidad y la revocación las decide el servicio **después** del upgrade, para que el navegador reciba un código `4xxx` y no un `1006` ([ADR 0014](adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md)).

```mermaid
sequenceDiagram
    autonumber
    participant B as Navegador
    participant GW as Caddy gateway
    participant ID as identity-api
    participant S as sync-core, social-core o voice-core

    B->>GW: GET /ws/sync?room_id=...&token=JWT (Upgrade, o CONNECT en HTTP/2)
    GW->>ID: GET /api/v1/internal/auth/check con X-Forwarded-Uri
    alt firma, iss o aud inválidos (o alg none)
        ID-->>GW: 401
        GW-->>B: 401 sin upgrade
    else token auténtico, aunque esté caducado o revocado
        ID-->>GW: 204 con X-User-*
        GW->>S: upgrade (Origin https://localhost en ALLOWED_ORIGINS)
        S->>S: verifica de nuevo firma, exp, revocación y sala cerrada
        alt válido
            S-->>B: 101 y mensajes del canal
        else caducado, revocado o sala deshabilitada
            S-->>B: 101 y cierre 4003, 4001 o 4010
        end
    end
```

### 4.2 C&C del flujo de reproducción

```mermaid
flowchart LR
    subgraph nav["Navegador"]
        HOST["Host<br/>SyncedPlayer + HostControlBar"]
        INV["Invitado<br/>SyncedPlayer"]
    end

    subgraph id["identity-api"]
        TK["POST /rooms/:id/tickets/sync"]
        PB["GET /rooms/:id/playback"]
        RV["revoke · bans · DELETE sala"]
    end

    subgraph sa["sync-core réplica A"]
        WSA["ws handshake"] --> HUBA["hub"] --> STA["store CAS Lua"]
        BUSA["bus"] --> HUBA
    end

    subgraph sb["sync-core réplica B"]
        WSB["ws handshake"] --> HUBB["hub"]
        BUSB["bus"] --> HUBB
    end

    subgraph rd["Redis"]
        STATE[("room:id:sync_state")]
        CH{{"Pub/Sub room:id:sync"}}
        REV[("token:revoked:jti")]
        EV[["Stream analytics:events"]]
    end

    MI[("MinIO")]

    HOST & INV -- "REST · ticket sync HS256 (aud tint:sync)" --> TK
    HOST & INV -- "REST · URL firmada" --> PB
    HOST & INV -- "S3 GET firmado" --> MI
    HOST == "WS · PLAY, SEEK, RATE, LOAD, VOLUME, QUALITY" ==> WSA
    INV == "WS · STATE, broadcasts, HEARTBEAT y SYNC_CORRECTION" ==> WSB
    STA -- "EVALSHA cas.lua · HSET + PUBLISH" --> STATE
    STA -.-> CH
    CH -. "fan-out" .-> BUSA
    CH -. "fan-out" .-> BUSB
    RV -. "SET + PUBLISH REVOKED" .-> REV
    RV -.-> CH
    WSA & WSB -- "EXISTS" --> REV
    HUBA & HUBB -. "XADD playback_command, drift_correction, buffering" .-> EV
```

### 4.3 C&C del flujo social

```mermaid
flowchart LR
    subgraph nav["Navegador"]
        H["Host<br/>ticket social (role host)"]
        G["Invitado<br/>ticket social (role participant)"]
    end

    subgraph soc["social-core réplicas 1..N"]
        AUTH["auth HS256 · aud tint:social"]
        HUB["hub por sala"]
        MOD["moderation · Lua admit"]
        POLL["polls · Lua"]
        TRI["trivia · Lua launch, answer, close"]
        RC["recap · ancla last_pos"]
        EM["analytics emitter"]
    end

    subgraph rd["Redis"]
        SOC{{"Pub/Sub room:id:social"}}
        SYN{{"Pub/Sub room:id:sync"}}
        KEYS[("room:id:chat:* · poll* · recap:* · trivia:*")]
        REV[("token:revoked:jti")]
        EV[["Stream analytics:events"]]
    end

    H == "WS · chat, láser, encuestas, moderación, trivias" ==> AUTH
    G == "WS · chat, reacciones, votos, respuestas" ==> AUTH
    AUTH -- "EXISTS" --> REV
    AUTH --> HUB
    HUB --> MOD & POLL & TRI & RC
    MOD & POLL & TRI & RC --> KEYS
    HUB -. "PUBLISH y SUBSCRIBE" .-> SOC
    SYN -. "PLAY, PAUSE, SEEK, RATE, LOAD, REVOKED" .-> HUB
    HUB --> EM -. "XADD chat_message, presence, reaction, trivia_answer" .-> EV
```

### 4.4 Reliability · Escenario 3: conmutación por error de Redis

Redis es el almacén de estado caliente de TINT (Reloj Maestro del Canal Sync, Pub/Sub entre réplicas, presencia, revocación de tokens, streams de analítica y auditoría); una sola instancia es un punto único de fallo. El escenario 3 aplica **redundancia activa con conmutación por error** mediante **Redis Sentinel** (patrón Cluster, [ADR 0037](adr/0037-alta-disponibilidad-de-redis-con-sentinel.md)).

```mermaid
flowchart LR
    subgraph data["red data"]
        P[("redis (primario)")]
        R[("redis-replica")]
        S1["sentinel-1"]
        S2["sentinel-2"]
        S3["sentinel-3"]
        P -. "replica" .-> R
        S1 & S2 & S3 -. "vigilan por IP, quórum 2" .-> P
    end
    SC["sync-core · identity-api · audit-log · analytics · media-worker"] -. "descubren el primario" .-> S1
    SC --> P
```

Overlay opt-in (`docker-compose.sentinel.yml`): el arranque por defecto sigue en una sola instancia, sin cambio de contrato. Los Sentinels vigilan por IP (por hostname entrarían en TILT al no poder re-resolver `redis` tras el kill). voice-core y stream-core (C++, hiredis crudo) siguen directo a `redis` y no conmutan, diferido con motivo.

**Medida antes/después (infra real, misma máquina, 3 corridas, [ADR 0037](adr/0037-alta-disponibilidad-de-redis-con-sentinel.md#verificación-infra-real-misma-máquina-2026-12-12)):**

| | Antes (instancia única) | Después (Sentinel + cliente afinado) |
| :--- | :--- | :--- |
| Caída del primario de Redis | Todas las salas pierden sincronía; los handshakes fallan hasta reponer el contenedor a mano | Sentinel promueve la réplica en ~7 s; las 50 salas reconectan y siguen sincronizadas (50/50) |
| Hueco de servicio tras la caída | Indefinido (hasta intervención manual) | ~2 s |

El hueco con el `FailoverClient` por defecto era de ~63 s (el cliente seguía esperando el timeout de los comandos contra el primario caído en cada reconexión); afinando `FailoverOptions` en modo Sentinel (DialTimeout 500 ms, reintentos acotados) baja a ~2 s, el tiempo en que go-redis procesa `+switch-master`. Reemplaza la marca de "conmutación no medida" de la línea base de P4.

## 5. Contratos compartidos entre dominios

Son los únicos puntos en los que un PR puede necesitar coordinar dos dominios (regla 1 de [AGENTS.md](../AGENTS.md)). Si se cambia uno, hay que actualizar **ambos lados y este documento**.

| Contrato | Productor → consumidor | Definición |
| :--- | :--- | :--- |
| JWT HS256 (guest token `tint:api` y tickets por servicio de `POST /rooms/:id/tickets/:service`) | identity-api → sync-core, social-core, voice-core, stream-core, analytics | [usuarios-e-identidad §4](usuarios-e-identidad.md#4-esquemas-de-tokens) · `JWT_SECRET`/`JWT_ISSUER` iguales en todos; `JWT_AUDIENCE` propia de cada servicio (`tint:sync`, `tint:social`, `tint:voice`, `tint:stream`, `tint:analytics`; identity-api `tint:api`). Cada verificador acepta solo su audiencia (un `aud` en lista de varios elementos se rechaza), comprueba `aud` antes que `exp`, exige `exp`, no arranca con un `JWT_SECRET` débil y registra cada rechazo sin el token ([ADR 0006](adr/0006-tickets-jwt-hs256-emitidos-por-identity-api.md), [ADR 0030](adr/0030-tickets-por-servicio-minimo-privilegio.md)) |
| Protocolo del Canal Sync v2 | sync-core ↔ web | [sync-core/AGENTS.md](../services/sync-core/AGENTS.md#protocolo-del-canal-sync) · comandos `PLAY`/`PAUSE`/`SEEK`/`RATE`/`LOAD`/`VOLUME`/`QUALITY`; `volume` ∈ [0, 1] y `quality` ∈ {`auto`, `source`, `720p`, `360p`} viajan en broadcasts, `STATE` y `SYNC_CORRECTION` ([dominio-reproduccion §6.9](dominio-reproduccion.md#69-volumen-y-calidad-del-host-f8)); `SYNC_CHECK` acepta `version` opcional (última aplicada por el cliente; compatible hacia atrás) y tiene su propio límite de 5/s ([dominio-reproduccion §6.3](dominio-reproduccion.md#63-latido-rtt-y-drift)) |
| Protocolo del Canal Social (`/ws/social`) | social-core ↔ web | [social-core/AGENTS.md](../services/social-core/AGENTS.md#protocolo-del-canal-social) · chat (con `spoiler`), reacciones, `laser_point`/`laser`, `poll_*`/`poll_state`, `recap_request`/`recap`, `chat_slow_mode`/`chat_mute`/`chat_settings`, `trivia_*` (incluido `trivia_launch_now`). Handshake: upgrade y cierre `4001`/`4003`/`4010` ([ADR 0014](adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md)). REST `GET /api/v1/social/rooms/{id}/chat` (historial para el host, también con la sala deshabilitada). Láser, encuestas, moderación del chat y programación de trivias exigen el **ticket `social`** del host (HS256, `aud tint:social`, `role` host/cohost, `room_id` de la sala); social-core ya no acepta ID tokens de Firebase |
| Base de datos por `pg-router:5432` (`DATABASE_URL`) y `GET /role/{nodo}` de pg-sentinel | infra (pg-router, pg-sentinel) → identity-api, identity-migrate, analytics, audit-log, media-worker | [ADR 0035](adr/0035-hot-spare-de-postgresql.md) · [pg-sentinel/AGENTS.md](../services/pg-sentinel/AGENTS.md#contrato-con-pg-router): ningún servicio llama a un nodo directo; solo el primario de turno recibe tráfico |
| Comandos de reproducción en `room:{id}:sync` | sync-core → social-core (solo lectura) | social-core lee `PLAY`, `PAUSE`, `SEEK`, `RATE` y `LOAD` (`event_id`, `position_ms`, `status`, `rate`, `updated_at_ms`, `version`) para contar pausas y rebobinados del recap y para disparar las trivias en su posición (proyecta con su propio reloj, no con `updated_at_ms`); deduplica por `event_id` entre réplicas ([ADR 0012](adr/0012-trivia-con-reloj-del-servidor-y-ancla-del-recap.md)) |
| Revocación (`token:revoked:{jti}` + `REVOKED`) | identity-api → sync-core, social-core, analytics, voice-core, web | [dominio-reproduccion §6.6](dominio-reproduccion.md#66-retirar-a-un-invitado-f5) · sync-core, social-core y voice-core leen `REVOKED` de `room:{id}:sync` y cierran con 4001; analytics consulta la clave en cada petición; retirar, bloquear (`room_bans`) y borrar la sala usan la misma vía ([ADR 0007](adr/0007-revocacion-por-clave-redis-y-cierre-4001.md), [ADR 0013](adr/0013-bloqueo-de-invitados-por-dispositivo.md)) |
| `mediaId` / `media_id` | identity-api → web → sync-core | [dominio-reproduccion §6.7](dominio-reproduccion.md#67-subida-y-cambio-de-vídeo) · con la biblioteca, `mediaId = videos.id` |
| API REST `/api/v1` | identity-api → web | [identity-api/AGENTS.md](../services/identity-api/AGENTS.md#api) (incluye `GET /invitations/:code` para metadatos SSR de invitaciones, `GET /videos`, `PATCH /videos/:id`, `PUT /rooms/:id/media {videoId}` y `/rooms/:id/bans`) |
| `media:uploads` + tabla `videos` | identity-api → media-worker | Evento `{video_id}`; columnas `id`, `storage_key`, `duration_ms`, `status`, `renditions`; original en `incoming/{id}/original.*`, el worker publica `{id}/source.*` y reescribe `storage_key`, y además publica las calidades `{id}/720p.mp4` y `{id}/360p.mp4` y escribe sus alturas en `renditions` (jsonb, p. ej. `[720, 360]`), que identity-api expone como `qualities` en el playback ([dominio-reproduccion §6.7](dominio-reproduccion.md#67-subida-y-cambio-de-vídeo)) |
| `analytics:events` | identity-api, social-core, sync-core, media-worker → analytics | [contrato-eventos-analitica](contrato-eventos-analitica.md) · obligatorios `event_id`, `type`, `source`, `occurred_at`, `received_at`; `room_id` en todo evento de sala; sin texto libre ni PII |
| API de lectura de analytics + ticket `analytics` | identity-api (emite el ticket) → web → analytics | `POST /api/v1/rooms/:id/tickets/analytics` (solo host dueño, también con la sala cerrada; invitado `403`) → `GET /api/v1/rooms/{id}/kpis`, `/reactions/heatmap`, `/timeline` en el puerto 8084 ([analytics/AGENTS.md](../services/analytics/AGENTS.md#api-solo-lectura-puerto-analytics_port-por-defecto-8084)) · mismos `JWT_SECRET`/`JWT_ISSUER`, `JWT_AUDIENCE = tint:analytics`; revocación con falla cerrado |
| Protocolo del Canal de Voz (`/ws/voice`, cierres `4008`/`4009`/`4010`) y REST de silencios y escenario (`/api/v1/voice/rooms/{id}/mutes/{user_id}`, `…/stage/{user_id}`) | voice-core ↔ web | [voice-core/AGENTS.md](../services/voice-core/AGENTS.md#protocolo-del-canal-de-voz) · ver [dominio-voz](dominio-voz.md) |
| Cierre de sala `ROOM_CLOSED` + `room:{id}:closed` + cierre `4010` | identity-api → sync-core, social-core, voice-core, stream-core, web | [ADR 0019](adr/0019-salas-live-y-cierre-room-closed.md) · `rooms.status='disabled'` lo escribe solo identity-api; HTTP `410 {error:"Disabled"}` |
| API WHIP/WHEP `/api/v1/stream/*` + DataChannel `stream-events` | stream-core ↔ web | [dominio-transmision §3–4](dominio-transmision.md#3-api-whipwhep-apiv1stream) |
| `POST/DELETE /internal/events/start/{id}` (salas `live`) y `POST /api/v1/internal/rooms/{id}/disable` (`X-Internal-Token`) | identity-api ↔ stream-core | [dominio-transmision §6](dominio-transmision.md#6-contratos-con-otros-dominios) |
| `room:{id}:stream` `STREAM_STARTED`/`STREAM_ENDED` + `room:{id}:stream:started_at` | stream-core → social-core | Trivia por minuto del stream ([formatos](dominio-transmision.md#61-formatos-estándar)) |
| `room:{id}:kind` (`live`, TTL 24 h) | identity-api → voice-core, social-core | Escenario de voz (`4009`) y trivia por minuto del stream |
| `TURN_SECRET` | voice-core ↔ coturn | Credenciales TURN efímeras (REST API de TURN), `.env.example` raíz |
| `MONGO_URI` + colección `social.chat_message_meta` (índice `{room_id, received_at}` y TTL) | social-core ↔ mongodb | Metadatos del chat sin texto, con escritura diferida por la cola `chat:meta:outbox` (SOC-07/DAT-02, [ADR 0025](adr/0025-metadatos-del-chat-en-mongodb.md)); `.env.example` raíz |
| Puertos locales | infra ↔ web | social-core 8082, sync-core 8083, analytics 8084, voice-core 8085, stream-core 8086 (+ UDP `STREAM_UDP_PORT`), coturn 3478, Firebase Auth Emulator 9099 (solo `127.0.0.1`, desarrollo) (`docker-compose.yml`, `apps/web/.env.example`) |
| Registro de servicios (`x-discovered-services`: nombre, puerto y ruta de salud) | infra ↔ identity-api, sync-core, social-core, analytics, voice-core, stream-core, web | `docker-compose.yml` · Consul chequea esa ruta y el gateway solo enruta a las instancias que la pasan: cambiar el puerto o la ruta de salud de un servicio exige cambiar la lista ([ADR 0036](adr/0036-service-discovery-con-consul.md)) |
| Observabilidad y salud (`/healthz` con `status`/`service`; logs JSON a stdout con `LOG_LEVEL` configurable) | Todos los servicios | [ADR 0021](adr/0021-observabilidad-salud-y-logs.md) · [§8.2](#82-observabilidad-salud-y-logs) |

## 6. Almacenes de datos

| Almacén | Dueño | Contenido principal |
| :--- | :--- | :--- |
| PostgreSQL | identity-api | `users`, `rooms`, `invitations`, `guest_sessions` (con `device_id`), `room_bans`, `videos` (con `renditions` y `title`) ([esquema](usuarios-e-identidad.md#3-esquema-de-datos-postgresql)); media-worker lee y actualiza `videos` (no crea filas) y lee `users.provider_sub` |
| PostgreSQL | analytics | `schema_migrations`, `telemetry_events` (90 días), `room_kpis`, `room_heatmap`, `daily_active_users` ([modelo](../services/analytics/AGENTS.md#modelo-de-datos-involucrado)) |
| Redis | sync-core | `room:{id}:sync_state`, `:evt:{event_id}`, `:hosts_online`, `:members`, `:host_online`, `:hostless_since`, `:delegate` y Pub/Sub `room:{id}:sync` ([modelo](dominio-reproduccion.md#7-modelo-de-datos-en-redis)) |
| Redis | identity-api → sync-core, social-core, analytics, voice-core | `token:revoked:{jti}` (voice-core además lee `REVOKED` de `room:*:sync` y guarda los silencios del host en `room:{id}:voice:muted`; su membresía vive en memoria) |
| Redis | social-core | `room:{id}:chat:history`, `room:{id}:chat:settings`/`:muted`/`:last:{sub}` (moderación), `room:{id}:poll*` (encuestas), `room:{id}:recap:*` (métricas del recap y ancla de reproducción), `room:{id}:trivia:*` (trivias y rankings), Pub/Sub `room:{id}:social` (chat, reacciones, láser, `poll_state`, `chat_settings`, `trivia_question` y `trivia_result` entre réplicas) |
| Redis Stream | identity-api → media-worker | `media:uploads` (grupo `media-workers`) |
| Redis Stream | identity-api, social-core, sync-core, media-worker → analytics | `analytics:events` (grupo `analytics-workers`) |
| MongoDB | social-core | `social.chat_message_meta`: metadatos de cada intento de envío del chat, sin texto (SOC-07, DAT-02, [ADR 0025](adr/0025-metadatos-del-chat-en-mongodb.md)). El texto sigue solo en Redis (`room:{id}:chat:history`, 12 h) |
| Redis Stream | social-core | `chat:meta:outbox` (grupo `chat-meta-writer`): metadatos del chat pendientes de escribir en MongoDB |
| MinIO | web (PUT/GET firmados) · media-worker | Bucket `tint-media`: `incoming/{videoId}/original.*` (staging del navegador, caduca a los 2 días), `{videoId}/source.mp4`, `{videoId}/720p.mp4`, `{videoId}/360p.mp4` y `{videoId}/ambilight.json` (publicados por el worker) |

<a id="vista-de-despliegue"></a>

## 7. Vista de despliegue

Subsecciones: [7.1 Entorno local](#71-entorno-local-el-único-que-existe-hoy) · [7.2 Producción](#72-producción) · [7.3 Pipeline de CI y CD](#73-pipeline-de-ci-y-cd) · [7.4 Secretos](#74-gestión-de-secretos-y-variables-de-entorno-ops-05-adr-0022) · [7.5 Ejecución del prototipo](#75-instrucciones-de-ejecución-del-prototipo-ops-06-adr-0023) · [7.6 Segmentación de red](#76-segmentación-de-red-prototipo-3-escenario-3-adr-0027) · [7.7 Vista objetivo del Prototipo 4](#vista-de-despliegue-objetivo-p4).

### 7.1 Entorno local (el único que existe hoy)

```mermaid
flowchart TB
    subgraph ClientDevice ["«device» User Client Machine"]
        Browser["«execution environment» Web Browser<br/>Client SPA (apps/web)"]
    end

    subgraph ExtCloud ["«environment» External Cloud Services"]
        FirebaseAuth["Firebase Auth / Google Identity"]
        LetsEncrypt["Let's Encrypt ACME CA"]
        GoogleJWKS["Google Public Keys (JWKS)"]
    end

    subgraph ServerNode ["«node» Docker Host"]
        subgraph DockerRuntime ["«execution environment» Docker Engine & Compose"]
            
            subgraph SecurityDMZ ["Public Edge Services"]
                Gateway["«artifact» tint-gateway<br/>(Caddy 2.9.1 + caddy-ratelimit)<br/>Ports: 80/443"]
                Coturn["«artifact» tint-coturn<br/>(STUN/TURN Relay)<br/>Port: 3478 UDP/TCP"]
            end

            subgraph AppSubnet ["Application Services"]
                IdentityAPI["«artifact» tint-identity-api (Node 22)"]
                SocialCore["«artifact» tint-social-core (Go)"]
                SyncCore["«artifact» tint-sync-core (Go)"]
                VoiceCore["«artifact» tint-voice-core (C++)"]
                StreamCore["«artifact» tint-stream-core (C++)"]
                Analytics["«artifact» tint-analytics (Python)"]
                MediaWorker["«artifact» media-worker ×2 réplicas (Python/FFmpeg)"]
                WebSPA["«artifact» tint-web (Nginx / Static Dist)"]
                Consul["«artifact» tint-consul<br/>(Consul 2.1.1, registro de servicios)"]
                Registrar["«artifact» tint-registrar (Go)"]
            end

            subgraph StorageSubnet ["Private Persistence Subnet"]
                PgRouter["«artifact» tint-pg-router<br/>HAProxy 3.2 (TCP)"]
                PostgreSQL[("«artifact» tint-postgres<br/>PostgreSQL 16 (nodo 1)")]
                PostgreSQLReplica[("«artifact» tint-postgres-replica<br/>PostgreSQL 16 (Hot Spare)")]
                PgSentinel["«artifact» tint-pg-sentinel (Python)"]
                Redis[("«artifact» tint-redis<br/>Redis 7 (AOF)")]
                MinIO[("«artifact» tint-minio<br/>MinIO S3 Storage")]
                MongoDB[("«artifact» tint-mongodb<br/>MongoDB 8.0")]
            end

            subgraph TransientJobs ["Initialization & Utility Jobs"]
                EnvCheck["«artifact» tint-env-check<br/>(Validation Job)"]
                MinioInit["«artifact» tint-minio-init<br/>(Bucket Setup)"]
                MongoInit["«artifact» tint-mongo-init<br/>(Role Setup)"]
                ConsulInit["«artifact» tint-consul-init<br/>(ACL Setup)"]
                PostgresInit["«artifact» tint-postgres-init<br/>(Replication Role Setup)"]
                AuthEmulator["«artifact» tint-firebase-auth-emulator<br/>(Dev Only)"]
            end

            subgraph Volumes ["Host Storage Volumes"]
                VolPG[("postgres-data")]
                VolPG2[("postgres-replica-data")]
                VolRD[("redis-data")]
                VolMI[("minio-data")]
                VolMDB[("mongo-data")]
                VolGW1[("gateway-data")]
                VolGW2[("gateway-config")]
                VolCN[("consul-data")]
            end
        end
    end

    %% Communication Paths (Node-to-Node Associations)
    Browser ==>|"Communication Path: WAN / TLS (Ports 80, 443)"| Gateway
    Browser ==>|"Communication Path: WebRTC / STUN-TURN (Port 3478)"| Coturn
    Gateway ==>|"Communication Path: ACME Cert Exchange"| LetsEncrypt
    Browser -.->|"Authentication Redirect"| FirebaseAuth

    %% Allocated-to Storage Volume Bindings
    PostgreSQL --- VolPG
    PostgreSQLReplica --- VolPG2
    PgRouter ==>|"Internal Bridge: TCP solo al primario"| PostgreSQL
    PostgreSQL ==>|"Streaming replication síncrona"| PostgreSQLReplica
    PgSentinel -.->|"Chequeo y promoción"| PostgreSQLReplica
    Redis --- VolRD
    MinIO --- VolMI
    MongoDB --- VolMDB
    Gateway --- VolGW1
    Gateway --- VolGW2
    Consul --- VolCN

    %% Docker Internal Connections
    Gateway ==>|"Internal Bridge: Traffic Routing"| IdentityAPI
    Gateway ==>|"Internal Bridge: Traffic Routing"| WebSPA
    Gateway ==>|"Internal Bridge: Service Discovery (HTTP :8500)"| Consul
    Registrar ==>|"Internal Bridge: Service Registration (HTTP :8500)"| Consul
    ConsulInit -.- Consul
    IdentityAPI -.->|"Outbound HTTPS"| GoogleJWKS
    SocialCore -.->|"Outbound HTTPS"| GoogleJWKS
```

**Leyenda**

| Trazo | Significado |
| :--- | :--- |
| `───` línea continua | Asignación o vinculación a almacenamiento persistente |
| `══▶` línea gruesa | Vía de comunicación principal o flujo de solicitudes enrutadas, como **WAN**, **TLS**, **HTTP**, **WebSocket** o **WebRTC** |
| `- -▶` línea punteada con flecha | Interacción secundaria o **indirecta**; por ejemplo, autenticación, recuperación de certificados o integración destinada exclusivamente al desarrollo. |
| `- -` línea punteada | Relación de inicialización o configuración |

- **Contenedores de aplicación:** `web` construye la SPA y la sirve con nginx en `5173`; `identity-api` compila Node 22, aplica las migraciones y escucha en `8081`; `stream-core` expone WHIP/WHEP en `8086` y su puerto UDP. El gateway usa los nombres internos de todos los upstreams.
- **Servicios externos:** Firebase Auth es el proveedor de identidad en producción; el contenedor `firebase-auth-emulator` solo habilita el login local de desarrollo. Caddy solicita certificados públicos a Let's Encrypt mediante ACME; en local puede usar el certificado autofirmado de Caddy.
- **Orden de arranque** (`depends_on`): `env-check` valida `.env` antes de crear servicios; `consul-init` espera a Consul sano y el registrador a que `consul-init` termine (el gateway no espera a Consul: sin él enruta por el DNS de Docker, [ADR 0036](adr/0036-service-discovery-con-consul.md)); `postgres` → `pg-sentinel` → `pg-router` (sano solo con un primario) → `postgres-init` → `postgres-replica`, y los clientes de la base esperan a `pg-router` sano ([ADR 0035](adr/0035-hot-spare-de-postgresql.md)); `minio-init` espera a que MinIO esté sano; `mongo-init` espera a MongoDB sano; `identity-api` y `media-worker` esperan a PostgreSQL, Redis y el bucket; analytics espera a PostgreSQL y Redis; los canales esperan a Redis.
- **Salud y métricas:** gateway, web, identity-api, analytics, social-core, sync-core, voice-core, stream-core, consul y registrar tienen healthcheck; media-worker se comprueba mediante su endpoint HTTP interno en `:8088`, sin publicarlo al host. Solo sync-core expone `/metrics` (Prometheus). `env-check`, `minio-init`, `mongo-init`, `identity-migrate`, `consul-init` y `postgres-init` son tareas de una sola ejecución y deben terminar correctamente.
- **Réplicas:** compose levanta **una** réplica de cada servicio. El diseño soporta N réplicas de sync-core y social-core (Pub/Sub, CAS y `HSETNX` entre réplicas); voice-core solo admite **una** (membresía en memoria, [dominio-voz §9](dominio-voz.md#9-limitaciones-conocidas)). No hay balanceador ni configuración multirréplica en el repositorio.
- **Patrones documentados:** despliegue un contenedor por servicio, entrada única HTTPS mediante gateway, jobs one-shot de validación/inicialización, persistencia con volúmenes Docker, healthchecks de liveness, servicios externos para identidad y certificados, `network_mode: host` para coturn y réplicas horizontales previstas solo donde Redis permite compartir estado.

| Nodo | Artefacto | Puertos (host → contenedor) | Volúmenes | Variables principales |
| :--- | :--- | :--- | :--- | :--- |
| `tint-env-check` | Imagen `alpine:3.20`, tarea de validación que termina | — | — | Secretos y niveles de log requeridos |
| `tint-reverse-proxy` | Imagen propia (`reverse-proxy/Dockerfile`): nginx 1.27.5; borde TLS, HSTS, cabeceras, límite por IP y `/tint-media/*` → MinIO ([ADR 0031](adr/0031-nginx-en-el-borde-y-caddy-como-router.md)) | 80 → 80 · 443 → 443 | `edge-certs:/etc/nginx/certs` | `GATEWAY_HOST`, `GATEWAY_HTTPS_PORT`, `EDGE_RATE_PER_IP`, `EDGE_BURST_PER_IP` |
| `tint-gateway` | Imagen propia (`gateway/Dockerfile`): Caddy 2.9.1 con `caddy-ratelimit` v0.1.0 ([ADR 0028](adr/0028-limites-y-cabeceras-de-seguridad-en-el-gateway.md)) y el plugin de upstreams `consul` (`gateway/consul`, [ADR 0036](adr/0036-service-discovery-con-consul.md)); router interno HTTP `:8080`, `forward_auth`, límite por usuario | ninguno (interno) | `gateway-data:/data` · `gateway-config:/config` | `CONSUL_HTTP_ADDR`, `CONSUL_HTTP_TOKEN` (de `CONSUL_GATEWAY_TOKEN`), upstreams de respaldo `*_UPSTREAM`, `GATEWAY_LOG_LEVEL` |
| `tint-consul` | Imagen propia (`discovery/consul/Dockerfile`): `hashicorp/consul:2.1.1`, un servidor con ACL en deny, sin DNS ni Connect ([ADR 0036](adr/0036-service-discovery-con-consul.md)) | `127.0.0.1:8500` → 8500 (API y UI, solo desarrollo; producción no publica) | `consul-data:/consul/data` | `CONSUL_MANAGEMENT_TOKEN` (en `CONSUL_LOCAL_CONFIG`), `LOG_LEVEL` |
| `tint-consul-init` | Misma imagen, se ejecuta una vez tras Consul sano: crea o actualiza las políticas y los tokens `tint-registrar` y `tint-gateway` (y borra los anteriores al rotar) | — | — | `CONSUL_MANAGEMENT_TOKEN`, `CONSUL_REGISTRAR_TOKEN`, `CONSUL_GATEWAY_TOKEN`, `DISCOVERED_SERVICES` |
| `tint-registrar` | Imagen propia (`discovery/registrar/Dockerfile`): Go estático sobre `scratch`, usuario 65534; registra cada réplica del DNS de Docker en Consul con su chequeo de salud | — | — | `CONSUL_HTTP_TOKEN` (de `CONSUL_REGISTRAR_TOKEN`), `REGISTRAR_SERVICES`, `LOG_LEVEL` |
| `tint-pg-router` | `build: ./pg-router` (HAProxy 3.2.28 TCP). Única dirección de la base (`pg-router:5432`): solo pasa tráfico al nodo que `pg-sentinel` dice primario ([ADR 0035](adr/0035-hot-spare-de-postgresql.md)) | `127.0.0.1:5432` → 5432 (solo desarrollo) | — | — |
| `tint-postgres` | Imagen `postgres:16-alpine`, nodo 1 del Hot Spare (arranque `postgres/entrypoint.sh`, `PG_BOOTSTRAP=initdb-or-clone`) | ninguno | `postgres-data:/var/lib/postgresql/data` | `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `REPLICATION_PASSWORD`, `PG_NODE_NAME` |
| `tint-postgres-replica` | Imagen `postgres:16-alpine`, nodo 2: standby síncrono clonado con `pg_basebackup` (`PG_BOOTSTRAP=clone`) | ninguno | `postgres-replica-data:/var/lib/postgresql/data` | Las mismas que `tint-postgres` |
| `tint-pg-sentinel` | `build: ./services/pg-sentinel` (`python:3.11-slim`, usuario `sentinel`): promueve el standby y aísla al primario viejo | ninguno (`:8090` interno) | — | `POSTGRES_*`, `SENTINEL_NODES`, `SENTINEL_INTERVAL_S`, `SENTINEL_FAIL_THRESHOLD` |
| `tint-postgres-init` | Imagen `postgres:16-alpine`, se ejecuta una vez tras `pg-router` sano: crea o actualiza el rol `replicator` | — | — | `POSTGRES_*`, `REPLICATION_PASSWORD` |
| `tint-redis` | Imagen `redis:7-alpine` (`--appendonly yes`) | 6379 → 6379 | `redis-data:/data` | — |
| `tint-minio` | Imagen `pgsty/minio` fijada por digest SHA-256 (la oficial no está disponible) | 9000 → 9000 (API) · 9001 → 9001 (consola) | `minio-data:/data` | `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `MINIO_API_CORS_ALLOW_ORIGIN` (de `MINIO_CORS_ALLOW_ORIGIN`) |
| `tint-minio-init` | Imagen `pgsty/mc` fijada por digest SHA-256, se ejecuta una vez | — | — | `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `MINIO_BUCKET` |
| `media-worker` (×`MEDIA_WORKER_REPLICAS`, 2 por defecto; sin `container_name`, [ADR 0034](adr/0034-competing-consumers-en-media-worker.md)) | `build: ./services/media-worker` (`python:3.11-slim` + `ffmpeg`, usuario `worker`, `python -m media_worker`) | — | — | `DATABASE_URL`, `REDIS_URL`, `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `MINIO_BUCKET`, `MEDIA_WORKER_COUNT` |
| `tint-analytics` | `build: ./services/analytics` (`python:3.11-slim`, usuario `worker`, `python -m analytics`) | `ANALYTICS_PORT` (8084) → 8084 | — | `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `JWT_ISSUER`, `JWT_AUDIENCE`, `ANALYTICS_PORT`, `ANALYTICS_ALLOWED_ORIGINS`, `ANALYTICS_CONSUMER` |
| `tint-social-core` | `build: ./services/social-core` (multi-stage `golang:1.22-alpine` → `distroless/static-debian12:nonroot`) | 8082 → 8082 | — | `SOCIAL_CORE_ADDR`, `REDIS_URL`, `JWT_*`, `ALLOWED_ORIGINS` (de `SOCIAL_ALLOWED_ORIGINS`), `SOCIAL_REACTION_LIMIT`, `SOCIAL_REACTION_IP_LIMIT`, `SOCIAL_REACTION_WINDOW_MS`, `MONGO_URI` (usuario de aplicación), `CHAT_META_PEPPER`, `CHAT_META_RETENTION_DAYS`. No depende de `mongodb` para arrancar |
| `tint-voice-core` | `build: ./services/voice-core` (multi-stage `debian:trixie-slim` dev → build → runtime, usuario `voicecore`) | 8085 → 8085 | — | `VOICE_CORE_ADDR`, `REDIS_URL`, `JWT_*`, `ALLOWED_ORIGINS` (de `VOICE_ALLOWED_ORIGINS`), `VOICE_MAX_MEMBERS`, `STUN_URLS`, `TURN_URLS`, `TURN_SECRET`, `TURN_TTL_SECONDS` |
| `tint-mongodb` | Imagen `mongo:8.0` (`restart: unless-stopped`) | 27017 → 27017 | `mongo-data:/data/db` | `MONGO_INITDB_ROOT_USERNAME`, `MONGO_INITDB_ROOT_PASSWORD`, `MONGO_INITDB_DATABASE` |
| `tint-mongo-init` | Imagen `mongo:8.0`, se ejecuta una vez tras `mongodb` sano | — | — | `MONGO_ROOT_USER`, `MONGO_ROOT_PASSWORD`, `MONGO_APP_USER`, `MONGO_APP_PASSWORD`. Crea o actualiza (idempotente) el usuario de aplicación de social-core: `readWrite` y el rol `chat_meta_schema` (solo `collMod`) sobre la base `social` ([ADR 0025](adr/0025-metadatos-del-chat-en-mongodb.md)) |
| `tint-coturn` | Imagen `coturn/coturn:4.6.3`, `network_mode: host` (en Linux el relay debe anunciar direcciones alcanzables; en Docker Desktop no alcanza clientes externos fuera de localhost; limitación de portabilidad documentada) | 3478 (UDP/TCP) · relay 49160–49200 | — | `TURN_SECRET` (`--static-auth-secret`) |
| `tint-firebase-auth-emulator` | `build: ./firebase-auth-emulator` (`node:22-alpine` + `firebase-tools@15.34.0`, usuario `node`). **Solo desarrollo** ([ADR 0024](adr/0024-login-local-con-firebase-auth-emulator.md)): el override de producción no lo arranca | `127.0.0.1:9099` → 9099 | — | `FIREBASE_PROJECT_ID` (`demo-*`) |
| `sync-core` (N réplicas, `SYNC_CORE_REPLICAS`) | `build: ./services/sync-core` (multi-stage `golang:1.22-alpine` → `distroless/static-debian12:nonroot`). Sin `container_name` ni puerto de host: Caddy reparte `/ws/sync` entre las réplicas ([ADR 0033](adr/0033-load-balancer-identity-api-y-sync-core.md)) | ninguno (interno) | — | `SYNC_CORE_ADDR`, `REDIS_URL`, `JWT_*`, `ALLOWED_ORIGINS` (de `SYNC_ALLOWED_ORIGINS`) |
| `tint-identity-api` | `build: ./services/identity-api` (Node 22, migraciones al arrancar) | 8081 → 8081 | — | `DATABASE_URL`, `REDIS_URL`, `FIREBASE_PROJECT_ID`, `FIREBASE_AUTH_EMULATOR_HOST` (solo desarrollo), `NODE_ENV`, `JWT_*`, `MINIO_*`, `SYNC_CORE_URL`, `SOCIAL_CORE_URL`, `ANALYTICS_URL` |
| `tint-web` | `build: ./apps/web` (build Vite + nginx) | 5173 → 80 | — | `VITE_IDENTITY_API_URL`, `VITE_FIREBASE_*`, `VITE_SYNC_WS_URL`, `VITE_SOCIAL_WS_URL`, `VITE_SYNC_ENCODING`, `VITE_ANALYTICS_API_URL` |
| `tint-stream-core` | `build: ./services/stream-core` (C++ + libdatachannel) | 8086 → 8086 · UDP `STREAM_UDP_PORT` | — | `STREAM_CORE_ADDR`, `REDIS_URL`, `JWT_*`, `TURN_*`, `STREAM_UDP_PORT` |
| Firebase Auth | Servicio externo de Google | HTTPS | — | `FIREBASE_PROJECT_ID` (solo identity-api), `VITE_FIREBASE_*` (web) |
| Let's Encrypt | Servicio externo ACME para certificados públicos de Caddy | HTTPS/ACME | — | `GATEWAY_HOST` y configuración ACME de Caddy |

Los valores por defecto de compose salen del [`.env.example` raíz](../.env.example). `JWT_SECRET` y `JWT_ISSUER` deben ser idénticos en identity-api, sync-core, social-core, voice-core, stream-core y analytics; `JWT_AUDIENCE` es distinta en cada uno y Compose la fija como literal ([ADR 0030](adr/0030-tickets-por-servicio-minimo-privilegio.md)).

### 7.2 Producción

**No hay despliegue a producción en el repositorio.** Lo único que existe es el workflow [`cd-deploy.yml`](../.github/workflows/cd-deploy.yml): en cada `push` a `main` (o a mano) construye y publica en GHCR las imágenes `ghcr.io/<owner>/tint-{sync-core,social-core,media-worker,analytics}` con las etiquetas `sha` y `latest`. El propio archivo dice que el despliegue a infraestructura (Kubernetes o VM) "se añadirá en una HU posterior". Las imágenes locales de identity-api y la web aún no se publican. Pendientes que ya están documentados para producción: `/metrics` de sync-core detrás del ingress, hash tags de Redis para un cluster y el índice de `guest_sessions.room_id` ([dominio-reproduccion §16](dominio-reproduccion.md#16-limitaciones-conocidas)).

### 7.3 Pipeline de CI y CD

```mermaid
flowchart LR
    EV1["push o PR a main o develop"] --> GO
    EV1 --> PY
    EV1 --> WEBJ
    EV1 --> IDJ
    EV1 --> CPP

    subgraph ci["ci-pipeline.yml"]
        GO["go · matriz sync-core, social-core<br/>gofmt · go vet · go test -race · cobertura 85"]
        PY["python · matriz media-worker, analytics<br/>ruff check y format · pytest cobertura 85"]
        WEBJ["web · apps/web<br/>npm ci · lint · typecheck · vitest coverage"]
        IDJ["identity-api<br/>npm ci · typecheck · vitest coverage"]
        CPP["cpp · voice-core<br/>clang-format · ASan+UBSan · TSan · gcovr 85<br/>Redis de servicio"]
        K6["sync-load-smoke · needs go<br/>Redis de servicio · sync-core :8083<br/>k6 50 VUs 20 s"]
        K6V["voice-load-smoke · needs cpp<br/>Redis de servicio · voice-core :8085 (imagen)<br/>k6 50 VUs 20 s"]
        GTL["gitleaks<br/>auditoría de secretos Git<br/>fetch-depth 0"]
        GATE{"ci-gate<br/>if always"}
        GO --> K6
        CPP --> K6V
        GO & PY & WEBJ & IDJ & CPP & K6 & K6V & GTL --> GATE
    end

    GATE -- "todos success" --> OK["merge permitido"]
    GATE -- "alguno falla" --> KO["merge bloqueado"]

    EV2["push a main o workflow_dispatch"] --> CD
    subgraph cd["cd-deploy.yml"]
        CD["build-and-push · matriz<br/>sync-core, social-core, media-worker, analytics"]
    end
    CD -- "docker buildx + caché gha" --> GHCR[("GHCR<br/>tint-servicio:sha y latest")]
    GHCR -. "despliegue previsto, no implementado" .-> PROD["infraestructura de producción"]
```


### 7.4 Gestión de secretos y variables de entorno (OPS-05, ADR 0022)

Ningún secreto del sistema se versiona en Git ni se hornea en capas de las imágenes Docker:
- **Almacenamiento y paso**: los secretos (`POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD`, `MONGO_ROOT_PASSWORD`, `MONGO_URI`, `JWT_SECRET`, `TURN_SECRET`, `INTERNAL_API_SECRET`, desde ADR 0025 `MONGO_APP_PASSWORD` y `CHAT_META_PEPPER`, y desde ADR 0036 los tokens de Consul `CONSUL_MANAGEMENT_TOKEN`, `CONSUL_REGISTRAR_TOKEN` y `CONSUL_GATEWAY_TOKEN`, UUID distintos que `env-check` valida) se configuran en `.env` (ignorado en `.gitignore` y excluido en `.dockerignore`). Compose los inyecta al crear o arrancar cada contenedor.
- **Fail-closed en arranque**: el servicio `tint-env-check` comprueba que ninguna variable secreta obligatoria esté vacía. Si falta alguna, el stack no arranca. El mensaje indica ejecutar `make env-sync` (`scripts/env_sync.py`), que crea `.env` o le añade solo las variables que falten de `.env.example`, sin tocar las existentes; `make up` lo ejecuta antes de `docker compose up -d --build`. Es para desarrollo: en producción los secretos se definen a mano.
- **Sin fallbacks inseguros**: `docker-compose.yml` interpola secretos como `${VAR}` sin alternativas `:-dev-...`.
- **Actualización de secretos**: Docker Compose no relee el archivo `.env` del host tras una edición al hacer `docker restart`. La regla operativa para aplicar un secreto actualizado sin reconstruir imágenes es:
  ```bash
  docker compose up -d --no-build
  ```
- **Variables públicas del cliente**: las variables `VITE_*` (por ejemplo `VITE_FIREBASE_*`) son configuraciones públicas consumidas en el navegador e integradas durante el build de `apps/web/Dockerfile`. No son secretos de servidor.
- **Auditoría CI con Gitleaks**: el pipeline ejecuta un escaneo completo de historial con `.gitleaks.toml` permitiendo únicamente marcadores didácticos de `.env.example`.

### 7.5 Instrucciones de ejecución del prototipo (OPS-06, ADR 0023)

El requerimiento R10 y la historia OPS-06 (#91) establecen que el despliegue del software debe ser 100 % orientado a contenedores y reproducible por un evaluador en menos de 15 minutos. Las instrucciones concisas de una página, los pasos de verificación y la matriz de solución de problemas (AC1, AC2, AC3) están centralizados en la sección [Instrucciones de Ejecución del Prototipo](../README.md#-instrucciones-de-ejecución-del-prototipo-ops-06) del `README.md` y formalizados en el [ADR 0023](adr/0023-instrucciones-de-ejecucion-del-prototipo.md).

### 7.6 Segmentación de red (Prototipo 3, escenario 3, ADR 0027)

Cada capa tiene su red de Compose y cada servicio entra solo en las que necesita:

| Red | Capa | Miembros |
| :--- | :--- | :--- |
| `edge` | Presentación y Acceso | gateway, web, emulador de login local |
| `app` | Servicios | gateway, web (salto S1), identity-api, los núcleos y el registro de servicios (consul, consul-init, registrar; [ADR 0036](adr/0036-service-discovery-con-consul.md)) |
| `data` | Datos | PostgreSQL (`postgres`, `postgres-replica`, `pg-router`, `pg-sentinel`, `postgres-init`; ADR 0035), Redis, MongoDB, MinIO y los servicios que los usan; en producción es `internal: true` |
| `media` | Medios | MinIO y gateway (URLs firmadas) |

`web`, `gateway` y el emulador no pertenecen a `data`; `media-worker` y `audit-log` solo a `data`. coturn usa la red del host. En desarrollo las bases publican en `127.0.0.1`; en producción no publican nada (stream-core y whip-ingest conservan su UDP de medios; MinIO ya no publica 9000, ADR 0031). whip-ingest solo pertenece a `app` (ADR 0039). Las reglas las comprueba `gateway/tests/test_network_segmentation.py`.

<a id="vista-de-despliegue-objetivo-p4"></a>

### 7.7 Vista de despliegue objetivo del Prototipo 4 (confiabilidad)

Los escenarios de confiabilidad del Prototipo 4 añaden redundancia y descubrimiento de servicios sobre la topología de [§7.1](#71-entorno-local-el-único-que-existe-hoy). Esta subsección dibuja la **vista objetivo**: cómo queda el despliegue cuando todos esos escenarios estén fusionados. Cada componente nuevo lleva su estado de fusión, porque los entregan tareas distintas que aún no están todas en `develop` (ver la [tabla de estado](#estado-de-fusión-de-los-componentes-del-p4)). La única pieza ya aceptada es la de réplicas de identity-api ([ADR 0032](adr/0032-resiliencia-replicas-y-salud.md)); el resto está **pendiente de fusión** y se marca como tal.

> Ancla estable para enlazar esta vista: `arquitectura.md#vista-de-despliegue-objetivo-p4`.

Cambios respecto de [§7.1](#71-entorno-local-el-único-que-existe-hoy):

| Escenario / tarea | Táctica de disponibilidad | Componentes nuevos | Red | Estado |
| :--- | :--- | :--- | :--- | :--- |
| Réplicas de identity-api (ADR 0032) | Redundancia activa + reintento + salida de rotación | `identity-api` ×N (sin estado), `identity-migrate` (one-shot) | `app`, `data` (migraciones) | ✅ Aceptada en `develop` |
| Réplicas de sync-core (R1) | Redundancia activa (Pub/Sub + CAS entre réplicas, ya soportado) | `sync-core` ×N tras balanceo del gateway | `app` | 🟡 Pendiente de fusión |
| Standby de PostgreSQL (R-datos) | Redundancia pasiva (hot spare, replicación por streaming) | `postgres-standby` (réplica de solo lectura) | `data` (interna) | 🟡 Pendiente de fusión |
| Sentinel de Redis (R-datos) | Detección de fallo + conmutación del primario | `redis-sentinel` ×3 (quórum) sobre `redis` primario + réplica | `data` (interna) | 🟡 Pendiente de fusión |
| Service discovery con Consul (R2, ADR 0036) | Registro de servicios + chequeo de salud + descubrimiento del lado del servidor | `consul`, `consul-init` (one-shot), `registrar` | `app` | 🟡 Pendiente de fusión (rama `feat/infra-service-discovery-consul`, ADR 0036 en Propuesta) |

> Nota de coordinación: el detalle interno de los almacenes de datos redundantes (topología de replicación de PostgreSQL y el conjunto Redis + Sentinel) se documenta en su propio diagrama de servicios de datos, en la tarea que entrega esos componentes. Esta vista los muestra como nodos de despliegue dentro de la red `data` interna y no fija su mecánica interna; cuando esa tarea se fusione, ambos diagramas deben quedar consistentes ([§5](#5-contratos-compartidos-entre-dominios)).

#### 7.7.1 Diagrama de despliegue objetivo

El diagrama reutiliza la notación de [§7.1](#71-entorno-local-el-único-que-existe-hoy) (nodos, artefactos y vías de comunicación) y marca con `(pendiente)` cada artefacto que aún no está en `develop`.

```mermaid
flowchart TB
    subgraph ClientDevice ["«device» Máquina del cliente"]
        Browser["«execution environment» Navegador<br/>SPA (apps/web)"]
    end

    subgraph ExtCloud ["«environment» Servicios externos"]
        FirebaseAuth["Firebase Auth / Google Identity"]
        LetsEncrypt["Let's Encrypt ACME CA"]
    end

    subgraph ServerNode ["«node» Docker Host"]
        subgraph DockerRuntime ["«execution environment» Docker Engine & Compose"]

            subgraph EdgeNet ["Red edge — borde público"]
                ReverseProxy["«artifact» tint-reverse-proxy<br/>(nginx 1.27.5)<br/>Ports: 80/443"]
                Gateway["«artifact» tint-gateway<br/>(Caddy + plugin consul)<br/>descubre por Consul (ADR 0036)"]
                Coturn["«artifact» tint-coturn<br/>(STUN/TURN)<br/>red del host"]
            end

            subgraph AppNet ["Red app — servicios"]
                IdentityAPI["«artifact» tint-identity-api ×N<br/>(Node 22, sin estado, ADR 0032)"]
                SyncCore["«artifact» tint-sync-core ×N<br/>(Go) (pendiente: balanceo)"]
                SocialCore["«artifact» tint-social-core (Go)"]
                VoiceCore["«artifact» tint-voice-core (C++, 1 réplica)"]
                StreamCore["«artifact» tint-stream-core (C++)"]
                Analytics["«artifact» tint-analytics (Python)"]
                MediaWorker["«artifact» tint-media-worker (Python)"]
                WebSPA["«artifact» tint-web (Nginx estático)"]
                Consul["«artifact» tint-consul<br/>(registro de servicios) (pendiente)"]
                Registrar["«artifact» tint-registrar<br/>(registro de terceros) (pendiente)"]
            end

            subgraph DataNet ["Red data — interna en producción (internal: true)"]
                PostgreSQL[("«artifact» tint-postgres<br/>PostgreSQL 16 (primario)")]
                PostgreSQLStandby[("«artifact» tint-postgres-standby<br/>hot spare, solo lectura (pendiente)")]
                Redis[("«artifact» tint-redis<br/>Redis 7 (primario + réplica) (pendiente)")]
                RedisSentinel["«artifact» tint-redis-sentinel ×3<br/>(quórum, conmutación) (pendiente)"]
                MinIO[("«artifact» tint-minio<br/>MinIO S3")]
                MongoDB[("«artifact» tint-mongodb<br/>MongoDB 8.0")]
                IdentityMigrate["«artifact» tint-identity-migrate<br/>(one-shot, migraciones)"]
            end
        end
    end

    %% Vías de comunicación públicas
    Browser ==>|"WAN / TLS (80, 443)"| ReverseProxy
    Browser ==>|"WebRTC / STUN-TURN (3478)"| Coturn
    Browser -.->|"redirección de login"| FirebaseAuth
    ReverseProxy ==>|"ACME"| LetsEncrypt
    ReverseProxy ==>|"HTTP :8080"| Gateway

    %% Enrutado y descubrimiento
    Gateway ==>|"enruta (instancias sanas)"| IdentityAPI
    Gateway ==>|"enruta"| SyncCore
    Gateway ==>|"enruta"| WebSPA
    Gateway -.->|"consultas bloqueantes (ADR 0036)"| Consul
    Registrar -.->|"registra y da de baja"| Consul
    Consul -.->|"chequeo /healthz cada 1 s"| IdentityAPI
    Consul -.->|"chequeo /healthz cada 1 s"| SyncCore

    %% Datos y redundancia
    IdentityAPI -->|"SQL (lectura/escritura)"| PostgreSQL
    PostgreSQL -.->|"replicación por streaming"| PostgreSQLStandby
    IdentityAPI -->|"estado efímero / revocación"| Redis
    RedisSentinel -.->|"vigila y promueve el primario"| Redis
    IdentityMigrate -.->|"migra una sola vez"| PostgreSQL
    IdentityAPI --- MinIO
    SocialCore --- MongoDB
```

**Leyenda:** misma que [§7.1](#71-entorno-local-el-único-que-existe-hoy). `(pendiente)` marca el artefacto o la arista que aún no está fusionada en `develop`. Las bases de datos y sus componentes de redundancia (`postgres-standby`, `redis-sentinel`) quedan en la red **`data`**, que en producción es `internal: true` (ADR 0027): ningún componente nuevo de datos se expone al borde.

#### 7.7.2 Elementos, redes y patrones de despliegue

- **Réplicas sin estado (ADR 0032).** `identity-api` escala con `IDENTITY_API_REPLICAS`; las migraciones corren una sola vez en `identity-migrate` (red `data`) y las réplicas esperan a que termine. `sync-core` admite N réplicas porque el estado de sala vive en Redis (Pub/Sub + CAS Lua + presencia), así que la vista objetivo lo dibuja balanceado por el gateway; el balanceo de `sync-core` está **pendiente de fusión**. `voice-core` sigue en **una** réplica (membresía en memoria, [dominio-voz §9](dominio-voz.md#9-limitaciones-conocidas)).
- **Standby de PostgreSQL (hot spare).** Réplica de solo lectura por replicación de streaming del primario, en la red `data` interna. Es redundancia **pasiva**: no recibe tráfico hasta promoverse. El detalle de promoción y de la cadena de replicación lo fija su propia tarea de datos; aquí es un nodo de despliegue. **Pendiente de fusión.**
- **Sentinel de Redis.** Tres Sentinels (quórum) vigilan el primario de Redis y su réplica, y promueven la réplica si el primario cae. Van en la red `data` interna. El modelo de datos de Redis por servicio no cambia ([§6](#6-almacenes-de-datos)); solo se añade la capa de alta disponibilidad. **Pendiente de fusión.**
- **Consul (service discovery, ADR 0036).** `consul` (registro), `registrar` (registro de terceros desde el DNS de Docker) y `consul-init` (one-shot de ACL) van en la red `app`, no en `data`: el gateway debe alcanzar el registro y el gateway no entra a `data` (ADR 0027). El gateway enruta solo a instancias sanas con consultas bloqueantes; si Consul cae, vuelve al DNS de Docker (respaldo blando). **Pendiente de fusión** (rama `feat/infra-service-discovery-consul`).
- **Redes por capa (ADR 0027).** Se conserva la segmentación de [§7.6](#76-segmentación-de-red-prototipo-3-escenario-3-adr-0027): `edge` (borde), `app` (servicios y descubrimiento), `data` (almacenes y su redundancia, `internal: true` en producción) y `media`. **Todo componente nuevo de datos (standby, Sentinel) entra en `data`; Consul y el registrador entran en `app`.** Cada servicio nuevo declara sus `networks:`.
- **Patrones de despliegue aplicados.** Redundancia activa (réplicas sin estado) con balanceo y reintento en el gateway; redundancia pasiva (hot standby de PostgreSQL); detección de fallo y conmutación (Sentinel); Service Registry + Third-Party Registration + Server-Side Discovery + Health Check API (Consul y el registrador); un contenedor por servicio; jobs one-shot de validación, inicialización y migración; persistencia con volúmenes Docker; healthchecks de liveness; entrada única HTTPS por el borde.

<a id="estado-de-fusión-de-los-componentes-del-p4"></a>

#### 7.7.3 Estado de fusión de los componentes del P4

Mientras las tareas no estén fusionadas en `develop`, la vista objetivo describe el destino, no el estado actual. Esta tabla es la fuente de verdad de qué pieza existe ya:

| Componente | Entrega | ADR | Estado en `develop` |
| :--- | :--- | :--- | :--- |
| Réplicas de `identity-api` + `identity-migrate` | Resiliencia (ADR 0032) | [0032](adr/0032-resiliencia-replicas-y-salud.md) | ✅ Fusionado |
| Balanceo de réplicas de `sync-core` | R1 (réplicas) | — (por abrir) | 🟡 Pendiente de fusión |
| `postgres-standby` (hot spare) | Redundancia de datos | — (por abrir) | 🟡 Pendiente de fusión |
| `redis-sentinel` + réplica de Redis | Redundancia de datos | — (por abrir) | 🟡 Pendiente de fusión |
| `consul` + `registrar` + `consul-init` | R2 (service discovery) | [0036](adr/0036-service-discovery-con-consul.md) | 🟡 Pendiente de fusión (rama `feat/infra-service-discovery-consul`, ADR en Propuesta) |

Al fusionar cada tarea, su autor retira la marca `(pendiente)` de esta vista y confirma que el nodo quedó en la red correcta (`data` para standby y Sentinel; `app` para Consul y el registrador).

## 8. Puertos locales

| Servicio | Puerto | Notas |
| :--- | :--- | :--- |
| web | 5173 | `docker compose` (`nginx`) |
| identity-api | 8081 | `docker compose` (aplica migraciones al arrancar) |
| social-core | 8082 | `docker compose` (`/ws/social`, `/healthz`) |
| sync-core | 8083 → 8080 | `docker compose` (`/ws/sync`, `/healthz`, `/metrics`) |
| analytics | 8084 | `docker compose` (`/healthz`, `/api/v1/rooms/{id}/kpis`, `/reactions/heatmap`, `/timeline`) |
| voice-core | 8085 | `docker compose` (`/ws/voice`, `/api/v1/voice/rooms/{id}/mutes/{user_id}`, `/healthz`) |
| stream-core | 8086 · UDP `STREAM_UDP_PORT` | `docker compose` (`/api/v1/stream/*` WHIP/WHEP, `/healthz`) |
| coturn | 3478 · 49160–49200 | `docker compose` (STUN/TURN, red del host) |
| Firebase Auth Emulator | 9099 (solo `127.0.0.1`) | `docker compose` de desarrollo: login local del host ([ADR 0024](adr/0024-login-local-con-firebase-auth-emulator.md)); no existe en producción |
| PostgreSQL (`pg-router`) | 5432 (solo `127.0.0.1`) | entra por `pg-router` al primario de turno; los nodos `postgres` y `postgres-replica` no publican nada ([ADR 0035](adr/0035-hot-spare-de-postgresql.md)); no se publica en producción |
| Redis | 6379 (solo `127.0.0.1`) | no se publica en producción |
| MinIO | 9000 (API) · 9001 (consola, solo `127.0.0.1`) | en producción ninguno: los vídeos salen por `https://<host>/tint-media/*` ([ADR 0031](adr/0031-nginx-en-el-borde-y-caddy-como-router.md)) |
| Consul | 8500 (solo `127.0.0.1`) | API y UI del registro de servicios con `CONSUL_MANAGEMENT_TOKEN` ([ADR 0036](adr/0036-service-discovery-con-consul.md)); no se publica en producción |
| MongoDB | 27017 (solo `127.0.0.1`) | `docker compose` (metadatos del chat; social-core); no se publica en producción |

El servicio `reverse-proxy` (nginx) publica `80/443` como entrada única: redirige HTTP a
HTTPS, termina TLS y sirve `/tint-media/*` desde MinIO ([ADR 0031](adr/0031-nginx-en-el-borde-y-caddy-como-router.md)).
Todo lo demás pasa a `gateway` (Caddy, HTTP `:8080` interno), que mantiene el contrato público de rutas:

Las instancias de cada servicio salen del registro (Consul, [ADR 0036](adr/0036-service-discovery-con-consul.md)): el
gateway solo enruta a las que pasan su chequeo de salud. La variable de cada fila es el **respaldo**:
el nombre en el DNS de Docker que Caddy usa si Consul no responde por más de 30 s o el servicio no
tiene instancias sanas. La excepción es whip-ingest ([ADR 0039](adr/0039-interoperabilidad-whip-externo-con-adaptador.md)):
va siempre a su upstream fijo, porque es una sola instancia con sesiones WHIP y su `/healthz` está en
el puerto 9000 de su hook, no en el 8889 que enruta el gateway.

| Ruta pública | Servicio | Respaldo configurable |
| :--- | :--- | :--- |
| `/api/*` (excepto analytics y voz) | identity-api | `IDENTITY_API_HOST` + `IDENTITY_API_PORT` (réplicas balanceadas, ADR 0032) |
| `/api/v1/rooms/{id}/kpis`, `/reactions/heatmap`, `/timeline` | analytics | `ANALYTICS_UPSTREAM` |
| `/api/v1/voice/*` | voice-core | `VOICE_CORE_UPSTREAM` |
| `/api/v1/stream/*` (excepto `ingest/`) | stream-core | `STREAM_CORE_UPSTREAM` |
| `/api/v1/stream/ingest/{sala}/whip` | whip-ingest | `WHIP_INGEST_UPSTREAM` (fijo, sin registro) |
| `/api/v1/social/*` | social-core | `SOCIAL_CORE_UPSTREAM` |
| `/ws/sync` | sync-core | `SYNC_CORE_UPSTREAM` |
| `/ws/social` | social-core | `SOCIAL_CORE_UPSTREAM` |
| `/ws/voice` | voice-core | `VOICE_CORE_UPSTREAM` |

Los clientes usan estas rutas públicas; para añadir un servicio se incorpora su
matcher, su upstream de respaldo y `import discovered <servicio>` en `gateway/Caddyfile`, y se
añade a `x-discovered-services` en `docker-compose.yml` (nombre, puerto y ruta de salud) para que el
registrador lo registre. Las rutas no reconocidas responden 404.
La SPA se compila para usar `/api/v1` y las rutas `/ws/*` relativas: en una
página HTTPS construye conexiones `wss://` con el mismo host público, sin
conocer los puertos internos de los servicios. El Compose base conserva puertos
directos para diagnóstico local; el despliegue público combina
`docker-compose.yml` con `docker-compose.production.yml`, que deja web,
identity-api, analytics, sync-core, social-core y voice-core accesibles solo
desde la red Compose. Esta entrada única cubre web/API/WebSocket; las URLs S3
firmadas de MinIO y el relay TURN quedan fuera de ese alcance.
Cada upstream tiene un timeout de conexión y de cabeceras de 5 s; si un
servicio está caído o excede ese límite, el gateway responde 503 con el error
JSON `service_unavailable`, sin conservar un estado de circuito que impida
atenderlo cuando se recupere. Su política `restart: unless-stopped` permite
recuperar automáticamente el punto de entrada después de una caída.

Además, el gateway limita y valida la entrada ([ADR 0028](adr/0028-limites-y-cabeceras-de-seguridad-en-el-gateway.md),
Prototipo 3, escenario 2):

| Medida | Dónde | Respuesta |
| :--- | :--- | :--- |
| Límite por usuario: 100 peticiones cada 10 s, clave `X-User-Id` (después de `forward_auth`) | `/api/*` con sesión | `429` JSON `rate_limited` + `Retry-After` |
| Límite por IP del cliente: 600 peticiones cada 10 s | `/api/v1/invitations/*` | `429` JSON `rate_limited` + `Retry-After` |
| Tamaño máximo del cuerpo: 1 000 000 bytes (`Content-Length` y `request_body`) | `/api/*` | `413` JSON `payload_too_large` |
| Rutas internas ocultas con y sin token (no pasan por `forward_auth`) | `/api/v1/internal/*` | `404` |
| `X-User-*` enviadas por el cliente se borran antes de `forward_auth` | todas | — |
| Sin `Server`; `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` y CSP mínima | todas | — |

`/healthz` y `/ws/*` no tienen límite de tasa. La autenticación y los límites van dentro de un `route`
del Caddyfile porque `route` respeta el orden escrito.

### 8.1 Trazabilidad de solicitudes

El gateway administra el encabezado `X-Correlation-ID`: conserva un valor
entrante seguro o genera un UUID cuando falta, lo reenvía a cada upstream y lo
devuelve al cliente. Caddy registra ese mismo valor en logs JSON mediante el
campo `correlation_id`.

Identity API, analytics, sync-core y social-core mantienen el contrato: cada
request responde con `X-Correlation-ID`, registra una línea JSON con
`correlation_id` y, ante errores HTTP, incluye también `correlation_id` en el
JSON de respuesta. Así el cliente puede entregar el identificador de un fallo
al equipo y las búsquedas de logs pueden seguir el request entre conectores.

La ruta `/` sirve la SPA desde el contenedor `web`; `identity-api` y la web
forman parte del mismo stack Compose, por lo que el upstream de identidad
apunta por defecto a `identity-api:8081`.

### 8.2 Observabilidad: salud y logs (OPS-04, ADR 0021)

Cada contenedor expone una sonda de salud liveness (`/healthz`) y emite registros estructurados en una línea JSON por evento a **stdout** con nivel configurable.

#### Matriz de salud (/healthz)
| Servicio | Endpoint | Respuesta 200 | Sonda en contenedor |
| :--- | :--- | :--- | :--- |
| `gateway` | `GET /healthz` | `{"status":"ok","service":"gateway"}` | `wget --spider` |
| `web` | `GET /healthz` | `{"status":"ok","service":"web"}` | `wget --spider` |
| `identity-api` | `GET /api/v1/healthz` (alias `GET /healthz`) | `{"status":"ok","service":"identity-api"}` | `node -e fetch` |
| `sync-core` | `GET /healthz` | `{"status":"ok","service":"sync-core"}` | `wget --spider` |
| `social-core` | `GET /healthz` | `{"status":"ok","service":"social-core"}` | `wget --spider` |
| `analytics` | `GET /healthz` | `{"status":"ok","service":"analytics"}` | `python urllib` |
| `media-worker` | `GET /healthz` en `:8088` | `{"status":"ok","service":"media-worker"}` | `python urllib` |
| `voice-core` | `GET /healthz` | `{"status":"ok","service":"voice-core"}` | `curl -fs` |
| `stream-core` | `GET /healthz` | `{"status":"ok","service":"stream-core"}` | `curl -fs` |
| `coturn` | — (protocolo STUN) | — | `turnutils_stunclient -p 3478 127.0.0.1` |
| `registrar` | `GET /healthz` en `:8090` | `{"status":"ok","service":"registrar","consul":"ok","instances":N}`; 503 solo si su bucle deja de completar pasadas (`consul` dice si la última pudo escribir) | `/registrar -healthcheck` |
| `consul` | `GET /v1/status/leader` (sin token) | dirección del líder (`…:8300`) | `wget -qO-` + `grep` |

`/healthz` es una sonda de **liveness** (proceso vivo y receptivo a HTTP/red). No consulta bases de datos ni dependencias externas ([ADR 0021](adr/0021-observabilidad-salud-y-logs.md)).

```mermaid
flowchart LR
    DockerDaemon["Docker Daemon / Compose"] -- "Healthcheck periódico" --> Probe["Sonda de contenedor<br/>(wget / curl / python / node)"]
    Probe -- "GET /healthz" --> Service["Servicio en ejecución"]
    Service -- "200 ok" --> Status["Estado: healthy"]
    Service -. "Fallo / timeout" .-> Unhealthy["Estado: unhealthy<br/>(Compose alerta / reinicia)"]
```

#### Esquema de logs
Una línea JSON por evento a stdout:
```json
{"timestamp":"2026-11-02T14:03:11.123Z","level":"info","service":"sync-core","message":"http_request","correlation_id":"a1b2","method":"GET","path":"/healthz"}
```
Campos obligatorios: `timestamp` (ISO UTC con ms), `level` (`debug|info|warn|error`), `service`, `message`. Campos opcionales: `correlation_id`, `method`, `path`, `duration_ms`, `error`.

#### Variables de configuración
- `LOG_LEVEL`: nivel mínimo para los servicios de aplicación (`debug|info|warn|error`, default `info`).
- `GATEWAY_LOG_LEVEL`: nivel de log de Caddy (default `INFO`).
- `NGINX_ERROR_LOG_LEVEL`: nivel de log de errores de Nginx en la web (default `warn`).
- `MEDIA_WORKER_PORT`: puerto del servidor de salud interno de media-worker (default `8088`).
- `MEDIA_WORKER_REPLICAS` / `MEDIA_WORKER_COUNT`: réplicas de media-worker en el grupo `media-workers` (default 2) y eventos por lectura (default 1), [ADR 0034](adr/0034-competing-consumers-en-media-worker.md).
- `MEDIA_WORKER_HEARTBEAT_MAX_AGE_S`: antigüedad máxima del latido del consumidor antes de reportar 503 (default `30`).

## 9. Calidad, CI y CD

- **CI** (`.github/workflows/ci-pipeline.yml`): ver el diagrama de la [§7.3](#73-pipeline-de-ci-y-cd). Cobertura mínima `COVERAGE_MIN = 85` en todos los jobs (en Go con `scripts/check-go-coverage.sh`; en web e identity-api con los umbrales de `vitest.config.ts`). El job `ci-gate` corre siempre y falla si algún job no termina en `success`.
- **Android:** el job `android` (JDK 17, Gradle) corre `testDebugUnitTest`, `koverVerifyDebug` (mínimo 85 %) y `assembleDebug` en `apps/android`.
- **Diferencia con el gate de AGENTS:** el gate de `apps/web` en el [AGENTS raíz](../AGENTS.md#gates-por-dominio) incluye `npm run build`, pero el job `web` del CI no lo ejecuta (solo lint, typecheck y vitest).
- **Carga:** el job `voice-load-smoke` corre 50 VUs de señalización de voz (rotación en salas de 5, umbrales de entrada, reenvío y autorización); el job `sync-load-smoke` corre 50 VUs; la prueba completa de 500 conexiones (SYNC-TEST-01) se corre a mano desde otra máquina ([dominio-reproduccion §14](dominio-reproduccion.md#14-verificación-y-resultados)).
- **Confiabilidad (R1, [ADR 0035](adr/0035-hot-spare-de-postgresql.md)):** el job `replication-failover-smoke` levanta la base en un proyecto aislado, pierde el primario (`docker kill`) y luego tumba su proceso (`pg_ctl stop -m immediate`) y falla si RTO > 10 s o si falta una fila confirmada. Local: `make smoke-replication`; contra el stack: `make failover-db`.
- **Local:** `make test-all` (Go, Python, web, identity-api y C++) y `make up`/`make down`.
- **E2E con navegador real (local, fuera de CI):** `make e2e-system` recorre el sistema completo por `https://localhost` con el login del Firebase Auth Emulator: flujo `watch` (subida, invitada, sincronía, chat, encuesta, trivia y KPIs) y flujo `live` (WHIP/WHEP, encuesta, trivia, voz en escenario y fin del evento). `make e2e-voice` y `make e2e-stream` prueban cada servicio por separado contra sus puertos.

## 10. Decisiones de arquitectura (ADRs)

Índice y formato en [adr/README.md](adr/README.md).

| ADR | Decisión |
| :--- | :--- |
| [0001](adr/0001-monorepo-multilenguaje-por-dominio.md) | Monorepo multilenguaje organizado por dominio |
| [0002](adr/0002-reloj-maestro-autoritativo-en-sync-core.md) | Reloj Maestro autoritativo en sync-core |
| [0003](adr/0003-redis-pubsub-para-fanout-entre-replicas.md) | Redis Pub/Sub para el fan-out entre réplicas |
| [0004](adr/0004-scripts-lua-en-lugar-de-watch-multi.md) | Scripts Lua en lugar de `WATCH/MULTI` |
| [0005](adr/0005-canales-websocket-separados-sync-y-social.md) | Canales WebSocket separados para sync y social |
| [0006](adr/0006-tickets-jwt-hs256-emitidos-por-identity-api.md) | Tickets JWT HS256 emitidos por identity-api |
| [0007](adr/0007-revocacion-por-clave-redis-y-cierre-4001.md) | Revocación por clave Redis y cierre `4001` |
| [0008](adr/0008-subida-directa-a-minio-con-url-firmada.md) | Subida directa a MinIO con URL firmada |
| [0009](adr/0009-procesamiento-asincrono-con-redis-streams.md) | Procesamiento asíncrono con Redis Streams |
| [0010](adr/0010-eventos-de-analitica-sin-pii.md) | Eventos de analítica sin PII |
| [0011](adr/0011-ambilight-precalculado-por-media-worker.md) | Ambilight precalculado por media-worker |
| [0012](adr/0012-trivia-con-reloj-del-servidor-y-ancla-del-recap.md) | Trivia con el reloj del servidor y el ancla del recap |
| [0013](adr/0013-bloqueo-de-invitados-por-dispositivo.md) | Bloqueo de invitados por dispositivo |
| [0014](adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md) | Upgrade y cierre `4xxx` para estados terminales en el Canal Sync |
| [0015](adr/0015-voice-core-en-cpp-con-webrtc-p2p.md) | Canal de Voz en un servicio C++ con WebRTC P2P |
| [0016](adr/0016-ranking-de-trivia-persistente-y-desempate.md) | Ranking de trivia persistente y desempate por tiempo acumulado |
| [0017](adr/0017-despliegue-orientado-a-contenedores.md) | Despliegue orientado a contenedores y aprovisionamiento de MongoDB |
| [0018](adr/0018-stream-core-sfu-cpp-con-libdatachannel.md) | Transmisión en vivo con un SFU propio en C++ sobre libdatachannel (propuesta) |
| [0019](adr/0019-salas-live-y-cierre-room-closed.md) | Salas `live` y cierre de sala `ROOM_CLOSED` en todos los servicios |
| [0020](adr/0020-entrada-unica-https-y-topologia-produccion.md) | Entrada única HTTPS y topología de producción Compose |
| [0021](adr/0021-observabilidad-salud-y-logs.md) | Salud y logs uniformes para operar los contenedores |
| [0022](adr/0022-secretos-por-variables-de-entorno.md) | Secretos exclusivamente por variables de entorno |
| [0023](adr/0023-instrucciones-de-ejecucion-del-prototipo.md) | Instrucciones de ejecución del prototipo y guía de revisión (OPS-06) |
| [0024](adr/0024-login-local-con-firebase-auth-emulator.md) | Login local del host con el Firebase Auth Emulator |
| [0025](adr/0025-metadatos-del-chat-en-mongodb.md) | Metadatos del chat en MongoDB, sin el texto (SOC-07, DAT-02) (propuesta) |
| [0026](adr/0026-app-android-nativa-kotlin.md) | App Android nativa en Kotlin |
| [0027](adr/0027-segmentacion-de-red-por-capas.md) | Segmentación de red: una red de Compose por capa |
| [0028](adr/0028-limites-y-cabeceras-de-seguridad-en-el-gateway.md) | Límites de tasa y de tamaño y cabeceras de seguridad en el gateway (propuesta) |
| [0029](adr/0029-hsts-y-canal-seguro-en-el-gateway.md) | HSTS en el gateway para cerrar el canal seguro (Escenario 1) |
| [0030](adr/0030-tickets-por-servicio-minimo-privilegio.md) | Un ticket por servicio: audiencia propia y mínimo privilegio (Escenario 4) |
| [0031](adr/0031-nginx-en-el-borde-y-caddy-como-router.md) | nginx en el borde y Caddy como router interno |
| [0032](adr/0032-resiliencia-replicas-y-salud.md) | Resiliencia: réplicas de identity-api, salud y conmutación por error |
| [0036](adr/0036-service-discovery-con-consul.md) | Descubrimiento de servicios con Consul (R2) (propuesta) |

## 11. Documentación por servicio

| Servicio | README | AGENTS |
| :--- | :--- | :--- |
| web | [apps/web/README.md](../apps/web/README.md) | [apps/web/AGENTS.md](../apps/web/AGENTS.md) |
| android | [apps/android/README.md](../apps/android/README.md) | [apps/android/AGENTS.md](../apps/android/AGENTS.md) |
| identity-api | [services/identity-api/README.md](../services/identity-api/README.md) | [services/identity-api/AGENTS.md](../services/identity-api/AGENTS.md) |
| sync-core | [services/sync-core/README.md](../services/sync-core/README.md) | [services/sync-core/AGENTS.md](../services/sync-core/AGENTS.md) |
| social-core | [services/social-core/README.md](../services/social-core/README.md) | [services/social-core/AGENTS.md](../services/social-core/AGENTS.md) |
| media-worker | [services/media-worker/README.md](../services/media-worker/README.md) | [services/media-worker/AGENTS.md](../services/media-worker/AGENTS.md) |
| analytics | [services/analytics/README.md](../services/analytics/README.md) | [services/analytics/AGENTS.md](../services/analytics/AGENTS.md) |
| voice-core | [services/voice-core/README.md](../services/voice-core/README.md) | [services/voice-core/AGENTS.md](../services/voice-core/AGENTS.md) |
| pg-sentinel | [services/pg-sentinel/README.md](../services/pg-sentinel/README.md) | [services/pg-sentinel/AGENTS.md](../services/pg-sentinel/AGENTS.md) |
| stream-core | [services/stream-core/README.md](../services/stream-core/README.md) | [services/stream-core/AGENTS.md](../services/stream-core/AGENTS.md) |
