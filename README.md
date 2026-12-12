<div align="center">

# ✨ TINT — Watch Party Experience
### *Synchronized, Social & Immersive Cinema Platform*

[![CI Pipeline](https://github.com/HanamDavid/tint-monorepo/actions/workflows/ci-pipeline.yml/badge.svg)](https://github.com/HanamDavid/tint-monorepo/actions/workflows/ci-pipeline.yml)
![TINT](https://img.shields.io/badge/TINT-Luxury%20Cinema-66FCF1?style=for-the-badge&logo=react&logoColor=black)
![Go](https://img.shields.io/badge/Golang-1.22-00ADD8?style=for-the-badge&logo=go&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?style=for-the-badge&logo=react&logoColor=black)
![Redis](https://img.shields.io/badge/Redis-Streams%20%26%20PubSub-DC382D?style=for-the-badge&logo=redis&logoColor=white)
![Coverage](https://img.shields.io/badge/Coverage-%E2%89%A585%25-brightgreen?style=for-the-badge)

<p align="center">
  <b>TINT</b> redefine la forma de ver contenido compartido en internet. Combina sincronización de vídeo de sub-segundo, iluminación ambiental <b>Ambilight</b> en vivo, mapas de calor sociales y trivias competitivas en una interfaz oscura, sobria y de lujo.
</p>

</div>

---

## 🌌 Características Principales

* 🎬 **De tu archivo a la sala en minutos:** el Host sube el vídeo **directo al Blob Storage** (MinIO) desde el navegador, y todos lo reproducen desde ahí con URLs firmadas.
* ⏱️ **Core Sync (Golang):** reproducción sincronizada por WebSockets, con Reloj Maestro en Redis y corrección automática del desfase (*drift*) por encima de 500 ms. Ver [Dominio de Reproducción](docs/dominio-reproduccion.md).
* 💬 **Chat en vivo:** canal social aislado (`/ws/social`), con historial corto en Redis y avisos de entrada y salida.
* 🌈 **Ambilight:** el media-worker extrae la paleta de los bordes del vídeo (1 FPS) y la publica junto al archivo.
* 👏 **Gamificación & Heatmaps:** reacciones con *throttling* anti-spam (máx. 5/s), histogramas de emoción y trivias con bonificación por velocidad.
* 📊 **Analítica Privacy-First:** ingesta desacoplada en Redis Streams, conforme a la Ley 1581 (nunca se guarda el texto del chat).
* 🔐 **Identidad sin fricción:** el Host entra con Google (Firebase) y los invitados se unen con un link y un apodo. El Host puede retirar invitados en vivo. Ver [Usuarios, identidad y permisos](docs/usuarios-e-identidad.md).

---

## 🛠️ Arquitectura Monorepo

| Servicio | Dominio | Tecnologías | Puerto local |
| :--- | :--- | :--- | :--- |
| [`apps/web`](apps/web) | UI/UX & Cliente Web | React, TypeScript, Tailwind CSS, Vitest | 5173 |
| [`services/identity-api`](services/identity-api) | Usuarios, salas, invitaciones, tokens y subida de vídeo | TypeScript, Express, PostgreSQL (Drizzle), Firebase Auth, S3 SDK | 8081 |
| [`services/social-core`](services/social-core) | Chat en vivo, reacciones y trivias | Golang, WebSockets, Redis | 8082 |
| [`services/sync-core`](services/sync-core) | Sincronización & Reloj Maestro | Golang, WebSockets (`coder/websocket`), Redis | 8083 |
| [`services/media-worker`](services/media-worker) | Inspección de vídeo & Ambilight | Python 3.11, FFmpeg/ffprobe, MinIO | — (worker) |
| [`services/analytics`](services/analytics) | Telemetría & KPIs diferidos | Python, Redis Streams (`XREADGROUP`), SQL | — (worker) |
| [`services/voice-core`](services/voice-core) | Canal de voz: salas, membresía y señalización WebRTC P2P | C++23, Boost.Beast, hiredis, coturn (STUN/TURN) | 8085 |
| [`services/pg-sentinel`](services/pg-sentinel) | Hot Spare de PostgreSQL: promueve el standby y aísla al primario viejo ([ADR 0035](docs/adr/0035-hot-spare-de-postgresql.md)) | Python 3.11, psycopg | — (interno) |
| [`pg-router`](pg-router) | Única dirección de la base (`pg-router:5432`): solo pasa tráfico al primario | HAProxy 3.2 (TCP) | 5432 (`127.0.0.1`) |

```text
tint-monorepo/
├── .github/workflows/      # ci-pipeline.yml · cd-deploy.yml
├── apps/web/               # Frontend (React + TS + Tailwind)
├── services/
│   ├── identity-api/       # Usuarios, salas, tokens HS256 y subida de vídeo (TypeScript)
│   ├── sync-core/          # Reloj Maestro y Canal Sync (Go)
│   ├── social-core/        # Chat, reacciones y trivias (Go)
│   ├── media-worker/       # ffprobe + Ambilight (Python + FFmpeg)
│   ├── analytics/          # Analítica & insights (Python + SQL)
│   ├── pg-sentinel/        # Centinela del Hot Spare de PostgreSQL (Python)
│   └── voice-core/         # Canal de voz: señalización WebRTC P2P (C++)
├── postgres/               # Arranque y pg_hba de los dos nodos de PostgreSQL (ADR 0035)
├── pg-router/              # HAProxy delante de los nodos de PostgreSQL (ADR 0035)
├── docs/                   # Documentación de features (diagramas Mermaid)
├── scripts/                # Utilidades de CI (gate de cobertura Go)
├── docker-compose.yml      # PostgreSQL (primario + Hot Spare), Redis, MinIO, social-core y sync-core
├── Makefile
└── AGENTS.md               # Guía raíz → cada dominio tiene su propio AGENTS.md
```

---

## 🏛️ Arquitectura C4

### Nivel 1 — Contexto

```mermaid
C4Context
    title TINT — Contexto del sistema
    Person(host, "Host", "Usuario registrado con Google. Crea salas, sube vídeos y controla la reproducción.")
    Person(friend, "Amigo invitado", "Entra con un link y un apodo, sin cuenta.")
    System(tint, "TINT", "Watch Party: vídeo sincronizado, chat en vivo, Ambilight y analítica.")
    System_Ext(firebase, "Firebase Auth", "Inicio de sesión con Google y emisión de ID tokens RS256.")
    Rel(host, tint, "Crea salas, sube vídeo, controla", "HTTPS / WebSocket")
    Rel(friend, tint, "Mira y chatea", "HTTPS / WebSocket")
    Rel(host, firebase, "Inicia sesión", "OAuth")
    Rel(tint, firebase, "Verifica ID tokens", "JWKS")
```

### Nivel 2 — Contenedores

```mermaid
C4Container
    title TINT — Contenedores
    Person(host, "Host")
    Person(friend, "Amigo invitado")
    System_Ext(firebase, "Firebase Auth")

    Container_Boundary(tint, "TINT") {
        Container(web, "Web", "React + Vite", "Login, salas, subida de vídeo, reproductor sincronizado y chat.")
        Container(identity, "identity-api", "Node 22 · Express", "Usuarios, salas, invitaciones, tokens HS256, URLs firmadas de subida y reproducción.")
        Container(sync, "sync-core", "Go · N réplicas", "Canal Sync /ws/sync: Reloj Maestro, drift, presencia, delegación.")
        Container(social, "social-core", "Go", "Canal Social /ws/social: chat con historial.")
        Container(worker, "media-worker", "Python + FFmpeg", "Consume media:uploads; ffprobe y ambilight.json.")
        Container(analytics, "analytics", "Python", "Consume analytics:events; KPIs sin PII.")
        ContainerDb(pg, "PostgreSQL", "16 · primario + Hot Spare síncrono tras pg-router", "users, rooms, invitations, guest_sessions, videos")
        ContainerDb(redis, "Redis", "7", "Estado de salas, Pub/Sub, presencia, revocación y Streams")
        ContainerDb(minio, "MinIO", "S3", "Bucket tint-media: vídeos y ambilight.json")
    }

    Rel(host, web, "Usa", "HTTPS")
    Rel(friend, web, "Usa", "HTTPS")
    Rel(web, identity, "API REST /api/v1", "HTTPS + JWT")
    Rel(web, sync, "Comandos y latidos", "WebSocket")
    Rel(web, social, "Chat", "WebSocket")
    Rel(web, minio, "PUT y GET firmados", "HTTPS")
    Rel(identity, firebase, "JWKS", "HTTPS")
    Rel(identity, pg, "Lee/escribe", "SQL")
    Rel(identity, redis, "XADD media:uploads · revocación", "RESP")
    Rel(identity, minio, "Firma URLs y HEAD", "S3")
    Rel(sync, redis, "Estado, Pub/Sub, presencia", "RESP")
    Rel(social, redis, "Historial, Pub/Sub", "RESP")
    Rel(worker, redis, "XREADGROUP media:uploads", "RESP")
    Rel(worker, minio, "Descarga y publica ambilight.json", "S3")
    Rel(worker, pg, "UPDATE videos", "SQL")
    Rel(analytics, redis, "XREADGROUP analytics:events", "RESP")
    Rel(analytics, pg, "telemetry_events, room_kpis", "SQL")
```

### Nivel 3 — Componentes de sync-core

```mermaid
C4Component
    title sync-core — Componentes
    Container_Ext(web, "Web", "React")
    ContainerDb_Ext(redis, "Redis")
    Container_Boundary(sc, "sync-core") {
        Component(ws, "ws.Handler", "coder/websocket", "Handshake JWT, revocación, JSON o MessagePack, lectora/escritora.")
        Component(auth, "auth.Verifier", "golang-jwt", "HS256: iss, aud, exp, room_id, rol, jti.")
        Component(hub, "hub.Hub", "Go", "Salas locales, comandos, drift, latidos, barrido de presencia y delegación.")
        Component(master, "master", "Go puro", "Ancla del Reloj Maestro: PositionAt y Apply.")
        Component(store, "store", "go-redis + Lua", "Compare-and-set del estado, presencia, revocación.")
        Component(bus, "bus", "Pub/Sub", "Difusión entre réplicas por sala.")
        Component(tel, "telemetry", "Go", "XADD playback_command, drift_correction y buffering sin bloquear.")
        Component(metrics, "metrics", "Go", "GET /metrics (Prometheus).")
    }
    Rel(web, ws, "/ws/sync", "WebSocket")
    Rel(ws, auth, "Verifica")
    Rel(ws, hub, "Connect / Handle")
    Rel(hub, master, "Calcula")
    Rel(hub, store, "Apply / Beat / Presence")
    Rel(hub, tel, "EmitDrift")
    Rel(store, redis, "EVALSHA, HGETALL, ZADD")
    Rel(bus, redis, "SUBSCRIBE room:{id}:sync")
    Rel(tel, redis, "XADD analytics:events")
```

Detalle de servicios, contratos y estado en [docs/arquitectura.md](docs/arquitectura.md).

---

## 🎬 Flujo completo: subir, reproducir y ver en vivo con amigos

```mermaid
sequenceDiagram
    autonumber
    actor H as Host
    actor A as Amigo
    participant W as Web
    participant FB as Firebase
    participant ID as identity-api
    participant PG as PostgreSQL
    participant MI as MinIO (Blob)
    participant R as Redis
    participant MW as media-worker
    participant SC as sync-core
    participant SO as social-core

    rect rgb(30, 41, 59)
    Note over H,PG: 1 · Sesión y sala
    H->>W: Iniciar sesión con Google
    W->>FB: signInWithPopup
    FB-->>W: ID token (RS256)
    W->>ID: POST /auth/verify
    ID->>PG: upsert users
    H->>W: Crear sala "Noche de cine"
    W->>ID: POST /rooms
    ID->>PG: INSERT rooms + invitations
    ID-->>W: room + link /invite/:code
    end

    rect rgb(20, 50, 40)
    Note over H,MW: 2 · Subida directa al Blob Storage
    H->>W: Elige el archivo de vídeo
    W->>ID: POST /rooms/:id/media/uploads {filename, contentType, sizeBytes}
    ID->>PG: INSERT videos (status pending)
    ID-->>W: uploadUrl (PUT firmado) + videoId
    W->>MI: PUT incoming/{videoId}/original.mp4 (staging, con progreso)
    W->>ID: POST /rooms/:id/media/uploads/:videoId/complete
    ID->>MI: HEAD (¿llegó? ¿tamaño correcto?)
    ID->>PG: videos.status pending → processing
    ID->>R: XADD media:uploads video_id
    ID->>PG: rooms.media_id = videoId
    ID-->>W: mediaId
    R-->>MW: XREADGROUP (grupo media-workers)
    MW->>MI: descarga incoming/{videoId}/original.mp4
    MW->>MW: ffprobe + paleta Ambilight
    MW->>MI: PUT {videoId}/source.mp4 + {videoId}/ambilight.json
    MW->>PG: status ready, duration_ms, storage_key publicado
    MW->>R: XACK
    end

    rect rgb(50, 35, 20)
    Note over H,SC: 3 · Sala en vivo
    W->>ID: POST /rooms/:id/tickets/sync
    ID-->>W: ticket HS256 (aud tint:sync, role host)
    W->>SC: WebSocket /ws/sync (ticket)
    SC->>R: Init sync_state · presencia
    SC-->>W: STATE {can_control: true}
    W->>SC: LOAD {media_id}
    SC->>R: CAS Lua + PUBLISH room:{id}:sync
    A->>W: Abre /invite/:code y escribe su apodo
    W->>ID: POST /invitations/claim
    ID->>PG: INSERT guest_sessions
    ID-->>W: guest token (aud tint:api, role participant)
    W->>ID: GET /rooms/:id/playback
    ID-->>W: URL GET firmada + status + ambilightUrl
    W->>MI: GET vídeo (streaming)
    W->>ID: POST /rooms/:id/tickets/sync y /tickets/social (guest token)
    ID-->>W: tickets HS256 (aud tint:sync, tint:social; mismo jti)
    W->>SC: WebSocket /ws/sync (ticket sync)
    SC-->>W: STATE {media_id, posición, can_control: false}
    W->>SO: WebSocket /ws/social (ticket social)
    end

    rect rgb(45, 25, 45)
    Note over H,SO: 4 · Reproducción sincronizada y chat
    H->>W: ▶ Play
    W->>SC: PLAY {position_ms}
    SC->>R: CAS + PUBLISH
    R-->>SC: todas las réplicas
    SC-->>W: PLAY a Host y Amigo (< 100 ms)
    loop cada 1 s
        SC-->>W: HEARTBEAT {rtt_ms, drift_ms}
        W->>SC: SYNC_CHECK {posición}
        SC-->>W: SYNC_CORRECTION si drift > 500 ms
        SC->>R: XADD analytics:events (drift_correction)
    end
    A->>W: "¡Qué escena!"
    W->>SO: mensaje de chat
    SO->>R: LPUSH historial + PUBLISH room:{id}:social
    SO-->>W: chat a todos
    end
```

| Paso | Quién lo hace | Qué guarda o publica |
| :--- | :--- | :--- |
| Sesión del Host | web + Firebase + identity-api | `users` (PostgreSQL) |
| Crear sala e invitación | identity-api | `rooms`, `invitations` |
| Subir vídeo | web → **MinIO directo** (PUT firmado por identity-api) | original en `incoming/{videoId}/original.*` (staging, caduca a los 2 días), fila `videos` (pending) |
| Confirmar subida | identity-api | `videos.status` processing, `XADD media:uploads`, `rooms.media_id` |
| Procesar vídeo | media-worker | Si es válido publica `{videoId}/source.*` y `{videoId}/ambilight.json`; `videos.status` ready/failed, `duration_ms`, `storage_key` |
| Unirse con el link | identity-api | `guest_sessions`, guest token |
| Reproducir | web ← **MinIO** (GET firmado de `videos.storage_key`: el original mientras se procesa, la versión publicada al quedar ready; un vídeo failed no se sirve) | — |
| Sincronizar | sync-core | `room:{id}:sync_state`, Pub/Sub `room:{id}:sync` |
| Chatear | social-core | `room:{id}:chat:history`, Pub/Sub `room:{id}:social` |
| Medir | sync-core / social-core → analytics | Stream `analytics:events` |

> [!NOTE]
> El vídeo se reproduce desde el original en cuanto se confirma la subida. El procesamiento (`processing → ready`) solo agrega duración y Ambilight; la web muestra su estado.

---

## 🧠 Redis en TINT

```mermaid
flowchart LR
    subgraph Redis
        direction TB
        K1[("room:{id}:sync_state · evt · hosts_online<br/>members · host_online · hostless_since · delegate")]
        P1{{"Pub/Sub room:{id}:sync"}}
        P2{{"Pub/Sub room:{id}:social"}}
        K2[("room:{id}:chat:history (lista)")]
        K3[("token:revoked:{jti}")]
        S1[["Stream media:uploads<br/>grupo media-workers"]]
        S2[["Stream analytics:events<br/>grupo analytics-workers"]]
    end
    SC["sync-core"] --> K1 & P1 & S2
    SC -- "¿revocado?" --> K3
    ID["identity-api"] -- "SET EXAT" --> K3
    ID -- "PUBLISH REVOKED" --> P1
    ID -- XADD --> S1
    SO["social-core"] --> K2 & P2 & S2
    S1 -- XREADGROUP --> MW["media-worker"]
    S2 -- XREADGROUP --> AN["analytics"]
```

| Clave / canal | Tipo | Productor → consumidor | Vida |
| :--- | :--- | :--- | :--- |
| `room:{id}:sync_state` | Hash | sync-core (CAS Lua) | 12 h desde la última actividad |
| `room:{id}:evt:{event_id}` | String | sync-core (idempotencia) | 1 min |
| `room:{id}:sync` | Pub/Sub | sync-core ↔ réplicas; identity-api publica `REVOKED` | efímero |
| `room:{id}:hosts_online`, `room:{id}:members` | ZSET | sync-core (barrido, latido = score) | 12 h; cuentan 5 s |
| `room:{id}:host_online`, `room:{id}:hostless_since`, `room:{id}:delegate` | String | sync-core | 12 h |
| `token:revoked:{jti}` | String | identity-api → sync-core e identity-api | hasta la expiración del token |
| `room:{id}:chat:history` | Lista | social-core | historial corto con TTL |
| `room:{id}:social` | Pub/Sub | social-core ↔ réplicas | efímero |
| `media:uploads` | Stream | identity-api → media-worker (`XACK`) | hasta procesarse |
| `analytics:events` | Stream | sync-core, social-core → analytics | `MAXLEN ~100000` |

---

## 👤 Usuarios y Roles

| Rol | Quién es | Cómo se autentica | Qué puede hacer |
| :--- | :--- | :--- | :--- |
| **Host** | Usuario registrado, dueño de la sala | Google vía Firebase (ID token RS256) + un *ticket* HS256 por servicio (`POST /rooms/:id/tickets/:service`, 10 min, audiencia `tint:<servicio>`; [ADR 0030](docs/adr/0030-tickets-por-servicio-minimo-privilegio.md)) | Crear, renombrar y borrar salas; invitar; subir y asignar el vídeo; controlar la reproducción; retirar invitados |
| **Cohost** | Usuario registrado con permiso de control | *Previsto:* sync-core ya acepta `role: cohost`, pero aún no se emite | Controlar la reproducción |
| **Invitado** | Anónimo, con un apodo | *Guest token* HS256 (4 h, `aud tint:api`) al reclamar `/invite/:code`; con él pide sus tickets `sync`, `social`, `voice` y `stream` | Ver la sala sincronizada y chatear |
| **Invitado con control delegado** | Un invitado elegido por sync-core si el Host no vuelve en 5 min | Sus mismos tickets | Controlar la reproducción hasta que vuelva el Host |

Esquemas de tokens, matriz de permisos y flujos de login, invitación y retiro en **[docs/usuarios-e-identidad.md](docs/usuarios-e-identidad.md)**. El modelo de datos completo está en el [ERD al final](#️-modelo-de-datos-erd).

---

## 📚 Documentación

| Documento | Contenido |
| :--- | :--- |
| [docs/arquitectura.md](docs/arquitectura.md) | Servicios, almacenes de datos, contratos entre dominios, puertos y CI |
| [docs/usuarios-e-identidad.md](docs/usuarios-e-identidad.md) | Roles, permisos, esquema de PostgreSQL, tokens y flujos de identidad |
| [docs/dominio-reproduccion.md](docs/dominio-reproduccion.md) | Canal Sync v2: Reloj Maestro, drift, presencia, delegación, subida de vídeo, métricas y pruebas |
| [AGENTS.md](AGENTS.md) | Reglas del monorepo, contratos compartidos, flujo de trabajo y gates por dominio |

> [!TIP]
> Cada dominio incluye un `AGENTS.md` con su stack, responsabilidades, límites, modelo de datos y reglas TDD. Léelo antes de contribuir (humano o agente IA).

---

## 🚀 Instrucciones de Ejecución del Prototipo (OPS-06)

> Guía de **una página** para evaluadores y revisores. Todo el sistema está 100 % orientado a contenedores (**R10**, [ADR 0023](docs/adr/0023-instrucciones-de-ejecucion-del-prototipo.md)), permitiendo clonar, levantar y verificar el prototipo en **menos de 15 minutos**.

### 1. Prerrequisitos
- **Docker Engine** ≥ 24.0 y **Docker Compose** v2 (e.g. Docker Desktop en Windows/macOS o Docker nativo en Linux).
- **Git** y al menos **4 GB de RAM** libre para el motor de contenedores.
- Puertos libres por defecto: `80`, `443` (gateway), `5173` (web dev) y `9099` (Firebase Auth Emulator, solo `127.0.0.1`).

### 2. Comandos de ejecución rápida
Compatible con **Linux**, **macOS** y **Windows** (PowerShell / WSL2):

```bash
# 1. Clonar el repositorio y entrar al directorio
git clone https://github.com/TINTOrganization/TINT.git && cd TINT

# 2. Crear .env desde la plantilla; genera JWT_SECRET, TURN_SECRET e INTERNAL_API_SECRET al azar
#    (la plantilla los trae vacíos y env-check rechaza secretos de ejemplo, ADR 0030)
make env-sync          # Sin make (Windows): python scripts/env_sync.py

# 3. Construir imágenes y arrancar todos los servicios en segundo plano (R10)
docker compose up -d --build
```

**Atajo recomendado:** `make up` hace los pasos 2 y 3: crea o completa `.env` con lo que falte de `.env.example` (sin tocar lo que ya tienes) y reconstruye. Úsalo también después de cada `git pull`. Sin `make` (Windows CMD): `python scripts/env_sync.py` y el paso 3.

### 2 bis. Cliente Android (plantilla para la integración futura)

El prototipo disponible actualmente es web y containerizado; todavía no existe un proyecto `apps/android` en este repositorio. Cuando se incorpore, conservar esta secuencia y sustituir `<paquete>` por el `applicationId` real:

```bash
# Desde la raíz del repositorio, después de añadir el cliente Android
cd apps/android

# Linux/macOS
./gradlew assembleDebug

# Windows PowerShell
.\gradlew.bat assembleDebug

# Dispositivo o emulador conectado por ADB
adb install app/build/outputs/apk/debug/app-debug.apk
adb shell monkey -p <paquete> 1
```

La aplicación Android deberá apuntar al gateway del prototipo (`https://10.0.2.2` desde el emulador Android, o la URL/IP documentada para un dispositivo físico). No se debe ejecutar esta plantilla como parte de la verificación actual hasta que exista el proyecto y su configuración de red.

### 3. Verificación del sistema (AC1)
Una vez finalizado el arranque (típicamente 2–4 minutos):

- **Estado de los contenedores**:
  ```bash
  docker compose ps
  ```
  *Todos los servicios (`tint-gateway`, `tint-web`, `tint-identity-api`, `tint-sync-core`, `tint-social-core`, `tint-analytics`, las 2 réplicas de `media-worker` (`tint-media-worker-1` y `-2`), `tint-voice-core`, `tint-stream-core`, `tint-coturn`, `tint-postgres`, `tint-redis`, `tint-mongodb`, `tint-minio`, `tint-consul`, `tint-registrar`, `tint-firebase-auth-emulator`) deben figurar en estado `Up` y `healthy`.*

- **Sonda de salud HTTP (Liveness)**:
  ```bash
  curl -k https://localhost/healthz
  # Respuesta esperada: {"status":"ok","service":"gateway"}
  ```

- **Acceso visual desde el navegador**:
  - **Entrada Principal HTTPS (Gateway)**: [`https://localhost`](https://localhost) *(aceptar el certificado local de Caddy en desarrollo)*.
  - **Entrada Directa Web (HTTP)**: [`http://localhost:5173`](http://localhost:5173): solo los estáticos de la web, sin API ni login (no enruta `/api` ni `/ws`). Para usar el sistema entra por `https://localhost`.
  - **Rutas clave para el revisor (sin requerir credenciales externas de Firebase)**:
    - [`/test-me`](https://localhost/test-me): Cuestionario interactivo con preguntas sobre la arquitectura, contratos y decisiones del monorepo.
    - [`/arquitectura`](https://localhost/arquitectura): Mapa visual interactivo de componentes y conectores del sistema.
    - [`/analitica`](https://localhost/analitica): Panel de KPIs y telemetría de salas.
  - **Login del host sin Firebase real**: en [`/login`](https://localhost/login), *Continuar con Google* abre el popup del **Firebase Auth Emulator** (`http://localhost:9099`, proyecto `demo-tint`): *Add new account* → *Auto-generate user information* → *Sign in*. Solo desarrollo: sus tokens no llevan firma y producción no lo arranca ([ADR 0024](docs/adr/0024-login-local-con-firebase-auth-emulator.md)).

- **Registro de servicios** (ADR 0036): la UI de Consul ([`127.0.0.1:8500`](http://127.0.0.1:8500), con `CONSUL_MANAGEMENT_TOKEN`) muestra cada réplica y su salud. `make e2e-discovery` (opcional, ~10 min) mide altas y caídas en un stack aislado.

- **Prueba de punta a punta con navegador real** (opcional, unos 6 min): `make e2e-system`. Abre Chromium por `https://localhost`, inicia sesión con el emulador y recorre dos flujos. En la watch party: subida de vídeo, invitada por link, reproducción sincronizada, chat, encuesta, trivia y KPIs. En la transmisión en vivo: pantalla del host, invitada viéndola, chat, encuesta, trivia, voz en escenario y fin del evento. Con `OUT=/ruta make e2e-system` guarda una captura de cada paso.

- **Si ya tenías un `.env`** de una versión anterior: `make env-sync` no modifica valores existentes, salvo `JWT_SECRET`, `TURN_SECRET` e `INTERNAL_API_SECRET` si aún tienen el valor de ejemplo (`*change-in-prod*`): los reemplaza por secretos aleatorios, porque `env-check` y los servicios ya no arrancan con ellos (ADR 0030). También añade los tokens de Consul (`CONSUL_*_TOKEN`, ADR 0036). Añade `,localhost` a `SYNC_ALLOWED_ORIGINS`, `SOCIAL_ALLOWED_ORIGINS` y `VOICE_ALLOWED_ORIGINS`, y define `MINIO_CORS_ALLOW_ORIGIN=https://localhost,http://localhost:5173`. Si falta alguno, por `https://localhost` la voz se queda en "Reconectando…" o la subida de vídeos falla por CORS.

- **Hot Spare de PostgreSQL** (R1, [ADR 0035](docs/adr/0035-hot-spare-de-postgresql.md)): dos nodos (`postgres` y `postgres-replica`, standby síncrono) tras `pg-router` (`127.0.0.1:5432`). Si cae el primario, `pg-sentinel` promueve el standby en ~4 s sin perder filas confirmadas.
  ```bash
  make smoke-replication            # proyecto aislado (RTO ≤ 10 s, RPO = 0)
  make failover-db STIMULUS=lost    # lo mismo contra tu stack
  make db-rejoin NODE=postgres      # reincorpora el nodo viejo como standby
  ```

### 4. Apagado y reinicio
```bash
# Detener los contenedores conservando los datos
docker compose down

# Detener y reiniciar limpiando volúmenes de datos
docker compose down -v && docker compose up -d
```

### 5. Solución de problemas comunes (AC3)
| Error o síntoma | Causa probable | Solución inmediata |
| :--- | :--- | :--- |
| `Missing required variables in .env` | No se creó `.env`, una variable requerida quedó vacía o un `git pull` trajo variables nuevas. | Ejecutar `make env-sync` (añade solo las que faltan y genera los secretos al azar). `env-check` valida los secretos antes de levantar el stack. |
| `Invalid Consul tokens in .env` | Un token de Consul vacío, que no es UUID o repetido en dos roles. | `make env-sync` añade los que falten; en producción, uno distinto por rol con `uuidgen`. |
| `bind: address already in use` (`80`, `443`, `5432`, `6379`, `8500`, `27017`) | Conflicto con un servicio local (Apache, Nginx, PostgreSQL, Redis o MongoDB nativos). | Detener el servicio en conflicto o cambiar puertos en `.env` (ej. `GATEWAY_HTTP_PORT=8080`, `GATEWAY_HTTPS_PORT=8443`). |
| Advertencia de certificado SSL no seguro en `https://localhost` | Caddy genera certificados TLS autofirmados locales para desarrollo. | En el navegador, pulsar **Avanzado** → **Continuar a localhost (no seguro)**, o acceder directamente vía `http://localhost:5173`. |
| Los servicios esperan a `tint-pg-router` o fallan por solo lectura | No hay primario: los dos nodos caídos o queda solo un primario viejo aislado (*fenced*). | `docker compose logs pg-sentinel`; luego `make db-rejoin NODE=<nodo>` (ADR 0035). |
| Docker daemon no responde o falla por memoria | Docker Desktop está detenido o tiene asignado < 4 GB de RAM. | Iniciar Docker Desktop y en *Settings* → *Resources* asignar al menos 4 GB de memoria y 2 CPUs. |
| `tint-identity-api` reinicia con `FIREBASE_AUTH_EMULATOR_HOST no se permite…` o `env-check` pide `demo-*` | Emulador activo con `NODE_ENV=production` o un `FIREBASE_PROJECT_ID` real. | En local deja `FIREBASE_PROJECT_ID=demo-tint`; para Firebase real vacía `FIREBASE_AUTH_EMULATOR_HOST` y `VITE_FIREBASE_AUTH_EMULATOR_URL` y reconstruye la web. |
| Advertencia sobre `coturn` en Windows o macOS | `coturn` utiliza `network_mode: host` diseñado para Linux. | En Docker Desktop opera sobre la VM local (`localhost:3478`). La señalización WebSocket y la interfaz web funcionan sin cambios. |

---

## 💾 Respaldo y restauración (DAT-06)

Los datos viven en volúmenes con nombre (`postgres-data`, `mongo-data`, `redis-data` con AOF, `minio-data`) y sobreviven a `docker compose down`, a recrear los contenedores y a reconstruir las imágenes. Solo `docker compose down -v` los borra: el siguiente arranque empieza limpio.

```bash
make backup                                   # crea backups/<fecha-hora>
make restore BACKUP=backups/20261102-180000   # restaura ese respaldo
```

Sin `make` (Windows CMD): `python scripts/data_backup.py backup` y `python scripts/data_backup.py restore <carpeta>`.

| Almacén | Qué se guarda | Cómo se restaura |
| :--- | :--- | :--- |
| PostgreSQL | `pg_dump` de la base (identity-api y analytics) | `pg_restore --clean` |
| MongoDB | `mongodump` (metadatos del chat) | `mongorestore --drop`; los usuarios los recrea `mongo-init` |
| Redis | Instantánea RDB (estado de 12 h y colas pendientes) | Se carga y se reescribe el AOF |
| MinIO | Copia del bucket (`mc mirror`) | `mc mirror --remove` hacia el bucket |

- **Restaurar reemplaza los datos actuales.** Detiene los servicios que usan los almacenes y los reanuda al terminar.
- Los respaldos contienen datos personales: `backups/` está en `.gitignore`. Guárdalos fuera de la máquina y cifrados.
- Al restaurar en MinIO se pierde `Cache-Control` de los objetos; `Content-Type` se deduce de la extensión.
- `make smoke-persistence` lo comprueba todo en un proyecto aislado, sin tocar tu stack: recrea los contenedores, respalda y restaura, y borra los volúmenes.

## 🌐 Entrada Única y Puertos Locales

Para depuración y arquitectura de red, la siguiente tabla resume los puertos y rutas directas:

| Servicio local | URL |
| :--- | :--- |
| gateway | `https://localhost` (HTTP en `http://localhost` redirige a HTTPS) |
| web | `http://localhost:5173` |
| identity-api | `http://localhost:8081/api/v1` |
| social-core (Canal Social) | `ws://localhost:8082/ws/social` |
| sync-core (Canal Sync) | `ws://localhost:8083/ws/sync` · `/healthz` · `/metrics` (Prometheus) |
| voice-core (Canal de Voz) | `ws://localhost:8085/ws/voice` · `PUT/DELETE /api/v1/voice/rooms/{id}/mutes/{user_id}` · `/healthz` · STUN/TURN en `localhost:3478` |
| PostgreSQL | `localhost:5432` |
| Redis | `localhost:6379` |
| MinIO API / Consola | `localhost:9000` / [`localhost:9001`](http://localhost:9001) |
| Consul (registro de servicios: API y UI) | [`127.0.0.1:8500`](http://127.0.0.1:8500) con `CONSUL_MANAGEMENT_TOKEN` · solo desarrollo |

El gateway es la única entrada pública de la web, APIs y canales: la SPA usa
`/api/v1`, `/ws/sync`, `/ws/social` y `/ws/voice` en el mismo origen. Caddy
termina TLS, conserva certificados en `gateway-data` y renueva los certificados
de dominios públicos automáticamente. Para desplegar, define `GATEWAY_HOST` con
el nombre DNS público, apunta sus registros A/AAAA al host y permite tráfico
entrante a 80 y 443. Usa el override de producción para que web, API y canales
no publiquen puertos fuera de la red Compose:

```bash
docker compose -f docker-compose.yml -f docker-compose.production.yml up -d --build
```

Los puertos directos del Compose base son solo para depuración local. El alcance
de esta entrada única no incluye las URLs firmadas de MinIO ni el relay TURN.

El gateway enruta solo a las réplicas que el registro (Consul, ADR 0036) da por sanas; si Consul
no responde por más de 30 s, vuelve a los nombres del DNS de Docker (`*_UPSTREAM`).
El gateway limita a 5 s la conexión y espera de cabeceras de cada upstream. Si
identity-api, analytics, sync-core o social-core no están disponibles, o no
responden dentro de ese límite, devuelve HTTP 503 con el error JSON
`service_unavailable`; una petición posterior se reintenta normalmente, sin
estado de circuito persistente.

> [!NOTE]
> `JWT_SECRET` (en `.env`) debe ser el mismo para identity-api, sync-core y social-core: identity-api firma los tokens y los canales los verifican. MinIO acepta peticiones del navegador desde `MINIO_CORS_ALLOW_ORIGIN` (por defecto `http://localhost:5173`).

---

## 🧪 Política TDD y Cobertura

> [!IMPORTANT]
> Todo cambio en la plataforma exige metodología TDD (Red → Green → Refactor) y una cobertura de pruebas automatizadas **≥ 85%**. Los Pull Requests sin pruebas suficientes son rechazados automáticamente por el pipeline de CI.

El workflow [`ci-pipeline.yml`](.github/workflows/ci-pipeline.yml) se ejecuta en cada push y PR hacia `main` y `develop`, en paralelo:

| Job | Comando | Gate |
| :--- | :--- | :--- |
| Go (`sync-core`, `social-core`) | `go test -race -coverprofile=coverage.out ./...` | `scripts/check-go-coverage.sh` |
| Python (`media-worker`, `analytics`) | `pytest --cov=src` | `--cov-fail-under=85` |
| Web (`apps/web`) | `vitest run --coverage` | `thresholds` en `vitest.config.ts` |
| Node (`identity-api`) | `npm ci` · `tsc` · `vitest run --coverage` | `thresholds` en `vitest.config.ts` |
| k6 (`sync-core`) | 50 conexiones reales contra sync-core + Redis | p99 de retransmisión < 100 ms, drift y autorización |

El job **`CI Gate`** agrega el resultado de todos los anteriores y es el *status check* requerido por la protección de ramas: si cualquier servicio falla o baja del 85%, el merge queda bloqueado.

---

## 🤝 Contribución

1. Lee el [AGENTS.md](AGENTS.md) raíz y el del dominio.
2. Crea una rama desde `develop`: `feat/<dominio>-<descripcion>`.
3. Escribe la prueba primero (TDD), luego implementa y corre el gate del dominio.
4. Commits con [Conventional Commits](https://www.conventionalcommits.org/es/v1.0.0/): `feat(sync-core): ...`, `fix(identity-api): ...`, `docs(web): ...`, `ci: ...`.
5. Si cambió un flujo o un contrato, actualiza [`docs/`](docs/README.md).
6. Abre un PR hacia `develop` y completa la plantilla.

---

## 🗄️ Modelo de datos (ERD)

Todas las tablas del sistema. `users`, `rooms`, `invitations`, `guest_sessions` y `videos` las crean las migraciones de identity-api (`services/identity-api/migrations`). `videos` la actualiza además media-worker. `telemetry_events` y `room_kpis` son de analytics (definidas en su [AGENTS.md](services/analytics/AGENTS.md), aún sin migración).

```mermaid
erDiagram
    users ||--o{ rooms : "host_id (cascade)"
    users ||--o{ invitations : "created_by"
    users ||--o{ videos : "uploaded_by (set null)"
    rooms ||--o{ invitations : "room_id (cascade)"
    rooms ||--o{ guest_sessions : "room_id (cascade)"
    rooms ||--o{ videos : "room_id (cascade)"
    rooms |o--o| videos : "media_id = vídeo actual"
    rooms ||--o{ telemetry_events : "room_id (lógica)"
    rooms ||--o| room_kpis : "room_id (lógica)"

    users {
        uuid id PK
        text provider "firebase"
        text provider_sub "uid de Firebase"
        text email
        text display_name
        text avatar_url
        timestamptz created_at
        timestamptz updated_at
    }
    rooms {
        uuid id PK
        uuid host_id FK
        varchar title "≤ 150"
        varchar status "active | deleted"
        uuid media_id "vídeo asignado"
        text media_key "clave en MinIO"
        timestamptz created_at
        timestamptz updated_at
    }
    invitations {
        uuid id PK
        varchar code UK "nanoid(12)"
        uuid room_id FK
        uuid created_by FK
        timestamptz expires_at
        boolean revoked
        timestamptz created_at
    }
    guest_sessions {
        uuid jti PK "jti del guest token"
        uuid room_id FK
        text sub "guest:uuid"
        varchar nick "≤ 64"
        timestamptz joined_at
        timestamptz expires_at
        boolean revoked
    }
    videos {
        uuid id PK "= video_id en media:uploads"
        uuid room_id FK
        uuid uploaded_by FK
        text storage_key "incoming/{id}/original.ext → {id}/source.ext"
        varchar content_type
        bigint size_bytes
        integer duration_ms "lo escribe media-worker"
        varchar status "pending | processing | ready | failed"
        timestamptz created_at
        timestamptz updated_at
    }
    telemetry_events {
        text event_id PK
        text type "drift_correction | chat_message | ..."
        uuid room_id
        timestamptz occurred_at
        jsonb payload "sanitizado, retención 90 días"
    }
    room_kpis {
        uuid room_id PK
        int peak_users
        int avg_drift_ms
        numeric trivia_accuracy_pct
        timestamptz closed_at
    }
```

## 📄 Licencia

Distribuido bajo licencia [MIT](LICENSE).
