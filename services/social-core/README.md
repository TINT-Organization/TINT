# social-core: Canal Social de TINT

Servicio en Go que lleva la interacción de la audiencia por WebSocket (`/ws/social`): chat con moderación y spoilers, reacciones, puntero láser del host, encuestas, trivias con ranking y el resumen (recap) de la sesión. Este README explica cómo funciona por dentro, pensado para alguien que llega nuevo al código.

> Para el detalle completo del protocolo (todos los mensajes, códigos de error, autenticación) y las reglas del dominio, consulta [`AGENTS.md`](AGENTS.md). La vista general del sistema está en [`docs/arquitectura.md`](../../docs/arquitectura.md).

## Índice
1. [Propósito y límites](#1-propósito-y-límites)
2. [Arquitectura interna](#2-arquitectura-interna)
3. [Cómo funciona, paso a paso](#3-cómo-funciona-paso-a-paso)
4. [Estado y datos en Redis](#4-estado-y-datos-en-redis)
5. [Concurrencia y réplicas](#5-concurrencia-y-réplicas)
6. [Configuración](#6-configuración)
7. [Ejecutar y probar](#7-ejecutar-y-probar)
8. [Observabilidad](#8-observabilidad)
9. [Decisiones de arquitectura](#9-decisiones-de-arquitectura)
10. [Enlaces](#10-enlaces)

## 1. Propósito y límites

**Responsabilidades** (todas implementadas en el código actual)
- Chat en vivo con historial corto (50 mensajes por WebSocket; Redis guarda 100 para la ruta REST), límite de 5 msg/s, spoilers, modo lento y silencio.
- Reacciones con límite de 5/s, conteo por ventanas de 5 s y métricas para el recap.
- Puntero láser del host/cohost (efímero, 30/s).
- Encuestas en vivo: una activa por sala, voto cambiable, cierre por tiempo o manual.
- Trivias programadas en posiciones del vídeo, con puntaje por velocidad y rankings en Sorted Sets.
- Recap de la sesión: quién reaccionó más, el momento más pausado, el pico de reacciones y los totales.
- Avisos de presencia ("entró"/"salió del chat") con ventana de gracia.
- Cierre con `4001` de las conexiones cuyo token revoca identity-api y con `4010` de todas las de una sala que identity-api deshabilita (`ROOM_CLOSED`, ADR 0019).
- Historial del chat por REST para el host (`GET /api/v1/social/rooms/{id}/chat`), también con la sala deshabilitada.
- Trivia por minuto del stream en salas `live` (`room:{id}:stream`) y `trivia_launch_now`.
- Publicación de metadatos (sin texto ni nick) en `analytics:events`.

**Lo que NO hace** (ver [Límites de Dominio](AGENTS.md#límites-de-dominio))
- No emite ni modifica comandos de reproducción: solo **lee** `room:{id}:sync` (lo escribe sync-core) para el recap y las trivias.
- No extrae colores de vídeo (eso es media-worker). La retransmisión de Ambilight y el evento de heatmap en vivo figuran en `AGENTS.md` como responsabilidades del dominio, pero **todavía no hay código** que las implemente: hoy solo existe el conteo en memoria `reactions.Buckets`, base del futuro heatmap.
- No persiste el texto del chat en analítica.
- No emite tokens: solo verifica los tickets HS256 `tint:social` de identity-api. Los ID tokens de Firebase los verifica solo identity-api (ADR 0030).

## 2. Arquitectura interna

`main.go` solo llama a `server.Run(os.LookupEnv)`, que falla rápido con un `JWT_SECRET` inseguro o una `JWT_AUDIENCE` vacía. `server.DefaultDeps` decide el modo: **con `REDIS_URL`** cablea los stores de Redis, el Pub/Sub entre réplicas, la revocación y la analítica; **sin `REDIS_URL`** queda en modo memoria (una réplica, sin moderación, encuestas, recap, trivias ni revocación).

```mermaid
flowchart LR
    subgraph proc["social-core (una réplica)"]
        MAIN["main.go"] --> SERVER["server<br/>handler /ws/social, Deps,<br/>relay, timers"]
        SERVER --> AUTH["auth<br/>tickets HS256 tint:social"]
        SERVER --> CHAT["chat<br/>Hub local, historial,<br/>Pub/Sub, revocación"]
        SERVER --> REACT["reactions<br/>limitadores y Buckets 5 s"]
        SERVER --> MOD["moderation<br/>modo lento y silencio"]
        SERVER --> POLLS["polls<br/>encuestas en Lua"]
        SERVER --> RECAP["recap<br/>métricas y ancla de reproducción"]
        SERVER --> TRIVIA["trivia<br/>preguntas, Score, rankings"]
        SERVER --> AN["analytics<br/>cola no bloqueante"]
        SERVER --> EV["socialevent<br/>contrato y validación"]
        CHAT --> EV
        RECAP --> EV
    end
    WEB["apps/web"] -- "WebSocket /ws/social" --> SERVER
    CHAT --> REDIS[("Redis")]
    MOD --> REDIS
    POLLS --> REDIS
    RECAP --> REDIS
    TRIVIA --> REDIS
    AN -- "XADD analytics:events" --> REDIS
    SYNC["sync-core / identity-api"] -- "PUBLISH room:{id}:sync" --> REDIS
```

| Paquete | Responsabilidad | Archivo principal |
| :--- | :--- | :--- |
| `internal/server` | Arranque y cableado (`DefaultDeps`), handshake y bucle de lectura de `/ws/social`, despacho por `type`, presencia, relay por sala, revocación, ping, y los handlers de reacciones, láser, moderación, encuestas, recap y trivias. | [`server.go`](internal/server/server.go), [`social.go`](internal/server/social.go), [`relay.go`](internal/server/relay.go) |
| `internal/server` (features) | Un archivo por feature: [`moderation.go`](internal/server/moderation.go), [`laser.go`](internal/server/laser.go), [`polls.go`](internal/server/polls.go), [`recap.go`](internal/server/recap.go), [`trivia.go`](internal/server/trivia.go), [`revocation.go`](internal/server/revocation.go), [`liveness.go`](internal/server/liveness.go). | — |
| `internal/auth` | Verifica tickets HS256 de identity-api (header `alg: HS256`, firma, `iss`, `aud` de un solo valor, propia o legada —una lista de varias se rechaza—, `exp`, `sub`, `jti`, `role` host/cohost/participant, `room_id`); cualquier otro `alg` (RS256 de Firebase incluido) es inválido. | [`auth.go`](internal/auth/auth.go) |
| `internal/chat` | `Hub` de difusión local por sala (no bloqueante); historial en LIST de Redis o en memoria; `Publish*`/`Subscribe` sobre `room:{id}:social`, `room:{id}:sync` y `room:{id}:stream`; `IsRevoked`, `IsRoomClosed`, `IsLive`, `StreamStartedAt`. | [`hub.go`](internal/chat/hub.go), [`redis.go`](internal/chat/redis.go), [`store.go`](internal/chat/store.go) |
| `internal/reactions` | Limitadores de ventana deslizante por usuario e IP, con duración de reintento, y `Buckets` (conteo en memoria por sala, ventana de 5 s y emoji, con poda de salas inactivas). | [`limiter.go`](internal/reactions/limiter.go), [`buckets.go`](internal/reactions/buckets.go) |
| `internal/moderation` | Ajustes del chat y script `admit` (silencio + modo lento en una ida y vuelta). | [`store.go`](internal/moderation/store.go) |
| `internal/polls` | Encuestas en Redis con scripts Lua `create`, `vote` y `close`; marca de flush coalescido. | [`store.go`](internal/polls/store.go) |
| `internal/recap` | Contadores del recap, script `sync` (dedup + clasificación + ancla `last_pos`), `Position` (proyección con el reloj propio) y `Build`. | [`store.go`](internal/recap/store.go) |
| `internal/trivia` | `Score` (puntaje por velocidad) y el store con los scripts `schedule`, `delete`, `launch`, `answer` y `close`; rankings. | [`score.go`](internal/trivia/score.go), [`store.go`](internal/trivia/store.go) |
| `internal/socialevent` | Tipos de mensaje, validación, límites (`MaxTextRunes = 280`, `HistoryLimit = 50`, `TriviaTopN = 10`) y `ClampOccurred`. | [`event.go`](internal/socialevent/event.go) y un archivo por feature |
| `internal/analytics` | Emisor de `chat_message`, `presence`, `reaction` y `trivia_answer`: canal con buffer (4096) y una goroutine que hace `XADD`. | [`analytics.go`](internal/analytics/analytics.go) |

## 3. Cómo funciona, paso a paso

### 3.1 Conexión y la instantánea al entrar

El token llega en `Authorization: Bearer …` o en `?token=`. Al entrar, el cliente recibe en este orden: `history`, `chat_settings`, `poll_state`, `trivia_leaderboard` (si ya hay puntos), `trivia_schedule_state` (solo host/cohost) y el `trivia_question` abierto. Cada envío se omite si no aplica (por ejemplo, sin Redis no hay `chat_settings`).

```mermaid
sequenceDiagram
    autonumber
    actor C as Cliente web
    participant S as server (handleSocial)
    participant A as auth
    participant R as Redis
    participant H as chat.Hub

    C->>S: GET /ws/social?room_id&token
    alt falta room_id
        S-->>C: 400
    end
    S->>A: authenticate (solo HS256)
    alt token inválido o alg distinto de HS256
        S-->>C: 401
    else de otra sala (aunque esté caducado)
        S-->>C: 403
    else bien firmado y de la sala, pero caducado
        S-->>C: upgrade + cierre 4003
    end
    S->>R: EXISTS token:revoked:{jti}
    alt Redis falla
        S-->>C: 503 (falla cerrado)
    else revocado
        S-->>C: upgrade + cierre 4001
    end
    S->>R: EXISTS room:{id}:closed
    alt Redis falla
        S-->>C: 503 (falla cerrado)
    else sala deshabilitada (ADR 0019)
        S-->>C: upgrade + cierre 4010 (sin history)
    end
    S->>S: websocket.Accept (Origin en ALLOWED_ORIGINS), límite 8 KB
    S->>S: trackConn (para revocar por jti y personalizar trivia_result)
    S->>H: Join(room, conn)
    S->>S: acquireRelay (una suscripción por sala y réplica)
    S->>R: LRANGE room:{id}:chat:history
    S-->>C: history
    S-->>C: chat_settings
    S-->>C: poll_state con my_vote (cierra la encuesta si venció)
    S-->>C: trivia_schedule_state (solo host/cohost)
    S-->>C: trivia_question abierto (cierra las vencidas y rearma el disparo)
    S->>S: presenceJoin
    S-->>H: aviso "entró al chat" (salvo multipestaña o reingreso en la gracia de 5 s)
    Note over S: arrancan la escritora (cola de 64), el ping (20 s) y el bucle de lectura
```

> Como sync-core ([ADR 0014](../../docs/adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md)), los estados terminales hacen upgrade y cierran con un código `4xxx` (el origen se comprueba antes, en el upgrade): `4001` revocado, `4003` caducado, `4010` sala deshabilitada. Firma inválida o sin token sigue siendo `401` y otra sala `403`, sin upgrade. Un `ROOM_CLOSED` en `room:{id}:sync` cierra con `4010` las conexiones ya abiertas (ver 3.9).

**Host/cohost** (moderador) = ticket HS256 `tint:social` de identity-api con `room_id` de la sala y `role` `host` o `cohost` (`isModerator` en `laser.go`). Un ID token de Firebase ni siquiera autentica: `401`.

### 3.2 Chat: validación, modo lento, silencio y spoiler

```mermaid
sequenceDiagram
    autonumber
    actor U as Participante
    participant S as server
    participant M as moderation
    participant R as Redis
    participant H as chat.Hub
    participant AN as analytics

    U->>S: chat_send{event_id, text, spoiler?, occurred_at}
    S->>S: Validate (texto de 1 a 280 runas, sala)
    alt inválido o demasiado largo
        S-->>U: error INVALID_PAYLOAD o TEXT_TOO_LONG
    end
    S->>S: límite 5/s por sub
    alt excedido
        S-->>U: error RATE_LIMITED con retry_after_ms
    end
    S->>M: Admit (se omite para host/cohost y sin Redis)
    M->>R: EVAL admit (SISMEMBER muted, HGET slow_mode_s, SET last NX PX)
    alt Redis caído
        S-->>U: error UNAVAILABLE (falla cerrado)
    else silenciado
        S-->>U: error MUTED
    else modo lento activo
        S-->>U: error SLOW_MODE con retry_after_ms
    end
    S->>S: chat_message con event_id nuevo, occurred_at = min(occurred_at, received_at)
    S->>R: LPUSH + LTRIM 50 + EXPIRE 12 h (historial)
    S->>R: PUBLISH room:{id}:social
    S->>AN: TrackChat (message_length, sin texto)
    S->>H: broadcastOnce (dedup por event_id)
```

- El orden importa: el freno de moderación se evalúa al final, así un mensaje inválido o limitado no consume la ventana del modo lento.
- `spoiler` solo se transporta y se guarda; difuminar el texto es cosa de la web.
- `occurred_at` del cliente nunca sirve para rechazar: si viene del futuro se recorta a `received_at` (`ClampOccurred`).
- `chat_slow_mode` (0, 5, 10, 30 o 60 s) y `chat_mute` son solo para moderadores: escriben en Redis y emiten `chat_settings` a la sala y a las demás réplicas.

### 3.2.1 Metadatos del chat en MongoDB (ADR 0025)

Cada intento de envío aceptado, o rechazado por `MUTED` o `SLOW_MODE`, deja un documento de metadatos en MongoDB (`social.chat_message_meta`). **Nunca** se guardan el texto, el apodo, el `sub` en claro ni el `User-Agent` completo; el texto sigue solo en `room:{id}:chat:history`.

1. Tras difundir el mensaje (o responder el rechazo), `recordChat` entrega un `chatmeta.Input` al `Recorder`, que solo encola en memoria (4096; si se llena, descarta y cuenta).
2. La goroutine del `Recorder` lee el contexto de la sala en ese instante (`room:{id}:kind`, posición del vídeo con `recap.Store.Position`, minuto del directo con `room:{id}:stream:started_at` y el modo lento), calcula el documento (`chatmeta.Build`) y hace `XADD chat:meta:outbox MAXLEN ~ 100000`.
3. El `Writer` de cada réplica (grupo `chat-meta-writer`) lee la cola en lotes de 100, hace `insertMany` desordenado y solo entonces `XACK` + `XDEL`. Un `_id` repetido cuenta como escrito. Si MongoDB falla, el lote queda pendiente y se reintenta con espera de 1 s a 30 s; los pendientes de una réplica caída se reclaman con `XAUTOCLAIM` pasado 1 min.
4. Al arrancar, el `Writer` crea la colección, el validador (`$jsonSchema`, admite campos extra) y los índices `room_id_received_at` y `received_at_ttl` (retención `CHAT_META_RETENTION_DAYS`). Si MongoDB no responde, reintenta: el chat no espera.

**El chat no depende de MongoDB:** con MongoDB caído los mensajes se entregan igual, los metadatos esperan en la cola y `/healthz` informa `chat_meta.status: degraded` con el tamaño de la cola. No se registran `RATE_LIMITED`, `INVALID_PAYLOAD` ni `TEXT_TOO_LONG` (ocurren antes del límite de 5/s).

| Campo | Contenido |
| :--- | :--- |
| `_id`, `room_id` | `event_id` del mensaje (o uno nuevo si se rechazó) y sala |
| `author` | `HMAC-SHA256(CHAT_META_PEPPER, room_id + ":" + sub)`: seudónimo distinto en cada sala |
| `role`, `is_guest` | `host`, `cohost` o `participant`; si es un invitado |
| `status`, `reject_reason` | `accepted` o `rejected` (`MUTED`, `SLOW_MODE`) |
| `length`, `words`, `emojis`, `has_link`, `spoiler` | Calculados del texto, que se descarta |
| `sent_at`, `received_at`, `latency_ms` | Hora del navegador (acotada), del servidor (referencia) y diferencia |
| `room_kind`, `position_ms`, `stream_offset_ms`, `slow_mode_s` | Contexto de la sala |
| `client` | `{platform, browser, os}` en familias amplias, del `User-Agent` del handshake |

### 3.3 Reacciones y heatmap

```mermaid
sequenceDiagram
    autonumber
    actor U as Usuario
    participant S as server
    participant B as reactions.Buckets
    participant RC as recap
    participant R as Redis
    participant H as chat.Hub

    U->>S: reaction_send{emoji, position_ms}
    S->>S: Validate (emoji) y límite 5/s
    S->>B: Add(room, position_ms / 5000, emoji) en memoria
    S->>RC: RecordReaction (timeout 500 ms)
    RC->>R: MULTI: HINCRBY emojis_by_user, reactions y totals, HSET nicks, laughs si es 😂
    S->>R: PUBLISH room:{id}:social
    S->>S: TrackReaction (analytics)
    S->>H: broadcastRawOnce
```

El "heatmap" que existe hoy en Redis son los buckets de 5 s del recap (`room:{id}:recap:reactions` y `:laughs`). `reactions.Buckets` lleva el mismo conteo por emoji pero solo en memoria y por réplica; todavía no se emite un evento de heatmap en vivo ni existe la clave `room:{id}:heatmap`.

### 3.4 Puntero láser

`laser_point{x, y, end?}` (coordenadas en [0, 1]) solo de host/cohost y como mucho 30/s. Se convierte en `laser{user_id, nick, x, y, end}` y se emite con `emitRoom`: `PUBLISH` a `room:{id}:social` + difusión local deduplicada. No se persiste nada.

### 3.5 Encuestas (Lua y timers)

```mermaid
sequenceDiagram
    autonumber
    actor Host
    actor V as Votante
    participant S as server (réplica A)
    participant P as polls
    participant R as Redis
    participant SB as server (réplica B)

    Host->>S: poll_create{question, options, duration_s}
    S->>P: Create
    P->>R: EVAL create (solo si no hay otra abierta y vigente)
    alt hay una abierta
        S-->>Host: error POLL_ACTIVE
    end
    S->>S: observePoll: timer de cierre a closes_at_ms
    S->>R: PUBLISH poll_state
    R-->>SB: poll_state por el relay
    SB->>SB: observePoll: su propio timer de cierre
    V->>S: poll_vote{poll_id, option}
    S->>P: Vote
    P->>R: EVAL vote (existe, abierta, opción válida, HSET votes)
    S-->>V: poll_state con my_vote (solo al votante)
    S->>R: SET poll:flush NX PX 2000
    Note over S: si ganó la marca, broadcast coalescido a los 250 ms
    loop al vencer closes_at_ms (en cada réplica)
        S->>P: Close
        P->>R: EVAL close (HSETNX closed)
        Note over S,SB: solo quien gana el HSETNX emite el poll_state final
    end
```

- "Ahora" lo pasa siempre el servidor (`nowMS`), nunca el reloj de Redis. Votar después de `closes_at_ms` ya da `POLL_CLOSED` aunque el cierre no se haya emitido.
- El flush suelta la marca **antes** de leer los conteos: un voto que llegue después vuelve a agendar otro broadcast, así ninguno queda sin emitir.
- Si todas las réplicas se reiniciaron con una encuesta vencida sin cerrar, se cierra cuando alguien entra (`sendPollOnJoin`).
- Crear una encuesta suma `polls` en los totales del recap (`OnPollCreated`).

### 3.6 Trivias

Las trivias se programan por **posición del vídeo** (`at_ms`) y se disparan cuando la posición proyectada llega a la marca. Esa posición sale del ancla del recap (`room:{id}:recap:last_pos`), que se mueve con los comandos de reproducción que sync-core publica en `room:{id}:sync`.

En una sala `live` (`room:{id}:kind == "live"`) no hay vídeo: la posición es el minuto del stream, `now − started_at_ms` con el reloj del servidor. `started_at_ms` llega en `STREAM_STARTED` por `room:{id}:stream` (uno repetido con el mismo valor no reprograma) y, tras un reinicio, se lee de `room:{id}:stream:started_at`; `STREAM_ENDED` cancela lo pendiente. Sin inicio, lo programado queda pendiente. `trivia_launch_now` abre una pregunta en el acto con el mismo `Launch` (HSETNX), así que no compite con el timer ni entre réplicas.

**Programación** (`trivia_schedule`, `trivia_update`, `trivia_delete`, `trivia_list`, solo moderadores): el script `schedule` guarda la pregunta en `room:{id}:trivia:questions` (máximo 50 por sala) y responde `trivia_schedule_state` solo a quien la programó. Editar (`trivia_update`, script `update`) reemplaza la pregunta conservando su `trivia_id`, así que se dispara la nueva versión; editar o borrar una que ya salió da `TRIVIA_CLOSED` y una inexistente, `TRIVIA_NOT_FOUND`. Cada cambio rearma el disparo.

**Disparo:**

```mermaid
sequenceDiagram
    autonumber
    participant SC as sync-core
    participant R as Redis
    participant S as server (cada réplica con clientes)
    participant RC as recap
    participant T as trivia
    actor P as Participantes

    SC->>R: PUBLISH room:{id}:sync PLAY / SEEK / RATE...
    R-->>S: evento de sync por el relay
    S->>RC: RecordSyncAt(evento, ahora)
    RC->>R: EVAL sync (dedup SET NX, ancla last_pos con seen_at_ms = ahora)
    S->>S: armTrivia
    S->>RC: Position(ahora) = pos + (ahora − seen_at_ms) × rate
    alt en pausa o sin ancla
        Note over S: no hay timer
    else reproduciendo
        S->>T: List (ordenada por at_ms)
        S->>S: timer a (at_ms − posición) / rate hacia la próxima pendiente con at_ms ≥ posición
    end
    Note over S: el timer vence
    S->>RC: Position(ahora)
    alt posición más de 1 s por debajo de at_ms
        S->>S: no lanza, se rearma
    else llegó a la marca
        S->>T: Launch(ahora)
        T->>R: EVAL launch (HSETNX launched, opens_at_ms, closes_at_ms)
        Note over S: solo la réplica que gana emite
        S->>R: PUBLISH trivia_question (sin correct)
        S-->>P: trivia_question{opens_at_ms, closes_at_ms}
        S->>S: observeTriviaClose a closes_at_ms y rearma hacia la siguiente
    end
```

- **Relojes:** la proyección usa `seen_at_ms`, el reloj de social-core al procesar el evento, y nunca `updated_at_ms` (reloj de sync-core). Así no se comparan relojes de máquinas distintas.
- Un `SEEK` que salta por encima de la marca no la dispara: la pregunta sigue pendiente y saldrá si se vuelve atrás.
- Las preguntas son de la sala, no del vídeo: tras un `LOAD` de otro vídeo siguen programadas por posición.

**Respuesta, puntaje y resultado:**

```mermaid
sequenceDiagram
    autonumber
    actor U as Participante
    participant S as server
    participant T as trivia
    participant R as Redis
    participant AN as analytics

    U->>S: trivia_answer{trivia_id, option}
    S->>S: límite 10/s (compartido con votos y recap)
    S->>T: Answer(ahora del servidor)
    T->>T: elapsed = ahora − opens_at_ms, Score(correcta, elapsed)
    T->>R: EVAL answer (abierta, HSETNX answers, ZADD por pregunta, ZINCRBY acumulado, HSET nicks)
    alt no abierta, cerrada o repetida
        S-->>U: error TRIVIA_NOT_FOUND, TRIVIA_CLOSED o ALREADY_ANSWERED
    end
    S->>AN: TrackTrivia (correct, response_ms)
    S-->>U: trivia_ack{option, score}
    Note over S: al vencer closes_at_ms en cada réplica
    S->>T: Close
    T->>R: EVAL close (HSETNX closed)
    S->>T: Top 10 de la pregunta y Top 10 acumulado
    S->>R: PUBLISH trivia_result (sin my_score ni my_rank)
    S-->>U: trivia_result con my_score, my_total y my_rank de cada conexión local
```

- `trivia.Score(correcta, elapsed)`: 0 si falla; si acierta, 1000 puntos base + un bono lineal de hasta 1000 que llega a 0 a los 10 s.
- En el ZSET por pregunta el puntaje lleva una fracción menor que 1 que favorece a quien respondió antes (desempate). El ranking acumulado guarda puntos enteros y desempata con `room:{id}:trivia:elapsed` (suma de ms de sus respuestas correctas: gana quien acertó antes; si todo empata, el id). `Store.TotalTop` y `Store.Ranks` ordenan así.
- **Ranking persistente:** vive en Redis, no en la memoria de la réplica, así que un reinicio no lo borra. Al entrar, cada cliente recibe `trivia_leaderboard` (Top 10 + `my_rank`/`my_total`) y se actualiza con cada `trivia_result`. No se emite por respuesta para no revelar quién acertó antes del cierre.
- Cada réplica personaliza el `trivia_result` remoto para sus conexiones (`deliverRemoteResult`); si no puede leer los puntajes lo envía sin `my_score` (nunca un 0 inventado).

**Ciclo de vida de una trivia** (`triviaStatus` en `trivia.go`):

```mermaid
stateDiagram-v2
    [*] --> pending: "trivia_schedule"
    pending --> pending: "trivia_update (nueva versión)"
    pending --> [*]: "trivia_delete"
    pending --> open: "Launch (HSETNX launched) al llegar a at_ms"
    open --> closed: "closes_at_ms (Close, HSETNX closed)"
    closed --> [*]
```

`open` pasa a `closed` también si `ahora ≥ closes_at_ms` aunque nadie haya ejecutado `Close` aún; una pregunta vencida que nadie cerró se cierra cuando alguien entra.

### 3.7 Recap

Las métricas se acumulan en Redis mientras la sala vive:
- **Reacciones:** `RecordReaction` (ver 3.3).
- **Pausas y rebobinados:** el script `sync` del recap procesa cada comando de `room:{id}:sync` una sola vez entre réplicas (`SET recap:seen:{event_id} NX EX 3600`). Un `PAUSE` suma una pausa; un `SEEK` que cae más de 1 s por debajo de la posición proyectada del ancla previa suma un rebobinado (en el bucket de destino). Un evento con `version` menor que el ancla llegó tarde y no la mueve.
- **Encuestas:** `RecordPoll`.

`recap_request` (10/s, compartido) responde `recap` **solo** a quien lo pide, armado por `Build`: `top_emoji_user`, `most_paused`, `peak_reactions` (con risas) y `totals`. Empates: el bucket más temprano y el `user_id` menor. Solo se cuentan los eventos de sync que ve alguna réplica con clientes en la sala, porque la suscripción existe mientras haya conexiones.

### 3.8 Fan-out entre réplicas (relay)

```mermaid
sequenceDiagram
    autonumber
    participant SA as server (réplica A)
    participant R as Redis
    participant RL as relay de la sala (réplica B)
    participant HB as chat.Hub (réplica B)

    SA->>SA: markSeen(event_id) y difusión local
    SA->>R: PUBLISH room:{id}:social
    R-->>RL: payload
    RL->>RL: decodeInbound: re-serializa por tipo (descarta campos inyectados)
    RL->>RL: seen(event_id): descarta ecos y redeliveries
    alt poll_state o trivia_question
        RL->>RL: agenda el timer de cierre local
    else trivia_result
        RL->>HB: personaliza my_score por conexión
    end
    RL->>HB: Broadcast a las conexiones locales
```

Cada réplica abre **una sola** suscripción por sala (a `room:{id}:social`, `room:{id}:sync` y `room:{id}:stream`), compartida por todas sus conexiones con conteo de referencias; la abre el primero que entra y la cierra el último que sale (que además cancela el timer de disparo de trivias). Sin ese relay compartido cada mensaje se entregaba 1 + N veces.

### 3.9 Revocación

```mermaid
sequenceDiagram
    autonumber
    participant ID as identity-api
    participant R as Redis
    participant RL as relay (cada réplica)
    actor I as Invitado

    ID->>R: SET token:revoked:{jti} EXAT exp
    ID->>R: PUBLISH room:{id}:sync REVOKED{jti}
    R-->>RL: REVOKED (nunca llega a los clientes)
    RL->>RL: revokeLocal: conexiones locales con ese jti
    RL-->>I: cierre 4001 "token revocado"
    I->>RL: reconecta con el mismo token
    Note over RL: el handshake ve la clave y responde 401
```

`Subscribe` nunca descarta un `REVOKED`, aunque el buffer del relay esté lleno (los demás mensajes sí se descartan si se llena). Sin `REDIS_URL` no hay fuente de revocación.

## 4. Estado y datos en Redis

Todas las claves con TTL usan el periodo de gracia de la sala (`chat.HistoryTTL` = 12 h); los rankings de trivia, 12 h + 1 h. Nombres definidos en cada store.

| Clave | Tipo | TTL | Quién escribe | Contenido |
| :--- | :--- | :--- | :--- | :--- |
| `room:{id}:chat:history` | List | 12 h | `chat.RedisStore.Push` | Últimos 50 `chat_message` (más nuevo primero) |
| `chat:meta:outbox` | Stream (`MAXLEN ~ 100000`, grupo `chat-meta-writer`) | — (se borra al escribir) | `chatmeta.Recorder` | Metadatos del chat pendientes de escribir en MongoDB (§3.2.1) |
| `room:{id}:chat:settings` | Hash | 12 h | `moderation.SetSlowMode` | `slow_mode_s` |
| `room:{id}:chat:muted` | Set | 12 h | `moderation.SetMuted` | `user_id` silenciados |
| `room:{id}:chat:last:{sub}` | String | PX = modo lento | script `admit` | Último mensaje aceptado de ese `sub` |
| `room:{id}:poll` | Hash | 12 h | scripts `create` y `close` | `id`, `question`, `options`, `n_options`, `closes_at_ms`, `closed` |
| `room:{id}:poll:{pid}:votes` | Hash | 12 h | script `vote` | `user_id` → opción |
| `room:{id}:poll:flush` | String | PX 2 s | `polls.TryFlush` | Marca de broadcast coalescido |
| `room:{id}:recap:emojis_by_user`, `:nicks`, `:reactions`, `:laughs` | Hash | 12 h | `recap.RecordReaction` | Conteos por usuario y por bucket de 5 s |
| `room:{id}:recap:pauses` | Hash | 12 h | script `sync` del recap | bucket → pausas + rebobinados |
| `room:{id}:recap:totals` | Hash | 12 h | `RecordReaction`, `RecordPoll`, script `sync` | `reactions`, `pauses`, `rewinds`, `polls` |
| `room:{id}:recap:last_pos` | Hash | 12 h | script `sync` del recap | Ancla: `pos`, `status`, `rate`, `updated_at_ms`, `version`, `seen_at_ms` |
| `room:{id}:recap:seen:{event_id}` | String | 1 h | script `sync` del recap | Dedup de eventos de sync entre réplicas |
| `room:{id}:trivia:questions` | Hash | 12 h | scripts `schedule` y `delete` | `trivia_id` → JSON de la pregunta (incluye `correct`) |
| `room:{id}:trivia:{tid}:state` | Hash | 12 h | scripts `launch` y `close` | `launched`, `opens_at_ms`, `closes_at_ms`, `closed` |
| `room:{id}:trivia:{tid}:answers` | Hash | 12 h | script `answer` | `user_id` → opción |
| `room:{id}:trivia:{tid}:leaderboard` | ZSET | 12 h + 1 h | script `answer` | `user_id` → puntos + fracción de desempate |
| `room:{id}:trivia:leaderboard` | ZSET | 12 h + 1 h | script `answer` | Ranking acumulado de la sala |
| `room:{id}:trivia:elapsed` | Hash | 12 h + 1 h | script `answer` | `user_id` → ms acumulados en respuestas correctas (desempate) |
| `room:{id}:trivia:nicks` | Hash | 12 h + 1 h | script `answer` | `user_id` → último nick |
| `room:{id}:social` | Pub/Sub | — | social-core | `chat_message`, `reaction`, `laser`, `poll_state`, `chat_settings`, `trivia_question`, `trivia_result` |
| `room:{id}:sync` | Pub/Sub (solo lectura) | — | sync-core (comandos), identity-api (`REVOKED`) | Lee `PLAY`/`PAUSE`/`SEEK`/`RATE`/`LOAD` y `REVOKED` |
| `token:revoked:{jti}` | String (solo lectura) | `EXAT` del token | identity-api | Revocación |
| `analytics:events` | Stream | `MAXLEN ~100000` | `internal/analytics` | Eventos sin texto ni nick |

## 5. Concurrencia y réplicas

| Ámbito | Qué hay | Protección |
| :--- | :--- | :--- |
| Por conexión | Goroutine lectora (bucle de `handleSocial`), escritora (drena la cola de 64 con plazo de 5 s por escritura) y `keepAlive` (ping cada 20 s, pong en 10 s) | Un fallo de escritura o de ping corta el socket y termina la lectura |
| Por conexión | Limitadores de chat (5/s), reacciones (5/s), láser (30/s) y acciones (10/s: votos, recap y respuestas de trivia) | Uno por conexión salvo que se inyecten en `Deps` |
| Por réplica | `chat.Hub` (conexiones por sala) | `sync.Mutex`; `Broadcast` copia los canales y envía sin bloquear (si la cola está llena, el mensaje se descarta para esa conexión) |
| Por réplica | Relays, `seen` (últimos 512 `event_id`), conexiones vivas, presencia, timers de encuestas y trivias | `Deps.mu` |
| Por réplica | `reactions.Buckets` y presencia (`connected_users`) | Solo locales: no se comparten entre réplicas |
| Compartido | Historial, moderación, encuestas, recap, trivias, revocación | Redis; cada decisión de "una sola vez" es un script Lua o un `HSETNX`/`SET NX` |

- **Deduplicación por `event_id`:** lo emitido localmente se marca en `seen` antes de difundir; el eco que vuelve por Pub/Sub se descarta. Los eventos de sync se deduplican en Redis (`recap:seen:{event_id}`), porque varias réplicas los procesan.
- **Una sola réplica gana:** cierre de encuestas (`HSETNX closed`), lanzamiento (`HSETNX launched`) y cierre de trivias, y el flush coalescido (`SET NX`). Las demás réplicas solo agendan sus timers por si la ganadora muere.
- **Reloj inyectado:** `Deps.Now`, `Deps.NewID` y `Deps.AfterFunc` (timers de encuestas y trivias) se reemplazan en las pruebas; nunca `time.Sleep`. El "ahora" de las decisiones lo pasa el servidor a los scripts, nunca el reloj de Redis ni el del cliente.

## 6. Configuración

Fuente: [`internal/server/server.go`](internal/server/server.go), [`docker-compose.yml`](../../docker-compose.yml) y [`.env.example`](../../.env.example).

| Variable | Por defecto | Descripción |
| :--- | :--- | :--- |
| `SOCIAL_CORE_ADDR` | `:8082` | Dirección de escucha. |
| `JWT_SECRET` | — (obligatoria) | Secreto HS256 compartido con identity-api. No arranca si, recortado, está vacío, mide menos de 32 bytes o contiene `change-in-prod`, `change-me` o `changeme` (sin distinguir mayúsculas); el log dice el motivo, nunca el valor. |
| `JWT_ISSUER` | `tint-identity` | `iss` esperado en HS256. |
| `JWT_AUDIENCE` | `tint:social` | Audiencia propia en HS256 (ADR 0030). Definida pero vacía, no arranca. |
| `JWT_LEGACY_AUDIENCE` | vacía | Audiencia legada aceptada durante la transición (`tint:room`); vacía = desactivada. |
| `ALLOWED_ORIGINS` | `localhost:5173,127.0.0.1:5173` | Orígenes permitidos en el handshake. En docker compose se toma de `SOCIAL_ALLOWED_ORIGINS`. |
| `REDIS_URL` | vacía (modo memoria, una réplica) | Historial, Pub/Sub, revocación, moderación, encuestas, recap, trivias, analítica y la cola de metadatos del chat. |
| `MONGO_URI` | vacía (sin metadatos) | MongoDB de los metadatos del chat (§3.2.1). En docker compose, el usuario de aplicación `MONGO_APP_USER` sobre la base `social`. Requiere también `REDIS_URL` y `CHAT_META_PEPPER`. |
| `CHAT_META_PEPPER` | vacía | Secreto de los seudónimos de `author`. Sin él no se guardan metadatos (nunca se seudonimiza con una clave vacía). |
| `CHAT_META_RETENTION_DAYS` | `90` | Días que MongoDB conserva cada documento (índice TTL). |

**Puerto:** `8082` (también en docker compose, `8082:8082`). Rutas: `/ws/social` y `/healthz`.

## 7. Ejecutar y probar

```bash
# Con docker compose (desde la raíz del monorepo)
cp .env.example .env
docker compose up -d redis social-core     # ws://localhost:8082/ws/social

# En local con go run
docker compose up -d redis
cd services/social-core
JWT_SECRET=$(openssl rand -hex 32) REDIS_URL=redis://localhost:6379 go run .
curl localhost:8082/healthz
```

**Gate del dominio** (el CI bloquea el merge si falla):

```bash
cd services/social-core
gofmt -l .                                   # debe salir vacío
go vet ./...
go test -race -coverprofile=coverage.out ./...
../../scripts/check-go-coverage.sh coverage.out 85
```

Las pruebas usan `miniredis` para los stores y timers inyectados para encuestas y trivias. social-core no tiene prueba de carga propia.

## 8. Observabilidad

- **Salud:** `/healthz` responde siempre `200`. Con metadatos del chat activos añade `chat_meta: {status: ok|degraded, backlog}`; `degraded` si el último intento de escribir en MongoDB falló, y `backlog: -1` si no se pudo leer la cola.
- **Métricas:** social-core no expone `/metrics`. El emisor de analítica cuenta los eventos descartados (`Dropped`) y los `XADD` fallidos (`Failed`), pero hoy esos contadores no se publican por HTTP.
- **Logs:** el arranque (`social-core escuchando en …`) y cada `XADD` fallido (`analytics: XADD falló`).
- **Eventos de analítica** (`analytics:events`, `source=social-core`, con `user_id` = `sub` y nunca `text` ni `nick`). Contrato en [`docs/contrato-eventos-analitica.md`](../../docs/contrato-eventos-analitica.md).

| `type` | Cuándo | Campos propios |
| :--- | :--- | :--- |
| `chat_message` | Mensaje aceptado | `message_length` |
| `presence` | Aviso `joined`/`left` emitido (el `left` tras la gracia de 5 s) | `kind`, `connected_users` (de esta réplica) |
| `reaction` | Reacción aceptada | `emoji`, `position_ms` |
| `trivia_answer` | Respuesta aceptada y evaluada | `question_id`, `correct`, `response_ms` |

## 9. Decisiones de arquitectura

- [ADR 0003 — Redis Pub/Sub para el fan-out entre réplicas](../../docs/adr/0003-redis-pubsub-para-fanout-entre-replicas.md)
- [ADR 0004 — Scripts Lua en lugar de WATCH/MULTI](../../docs/adr/0004-scripts-lua-en-lugar-de-watch-multi.md)
- [ADR 0005 — Canales WebSocket separados Sync y Social](../../docs/adr/0005-canales-websocket-separados-sync-y-social.md)
- [ADR 0006 — Tickets JWT HS256 emitidos por identity-api](../../docs/adr/0006-tickets-jwt-hs256-emitidos-por-identity-api.md)
- [ADR 0007 — Revocación por clave Redis y cierre 4001](../../docs/adr/0007-revocacion-por-clave-redis-y-cierre-4001.md)
- [ADR 0010 — Eventos de analítica sin PII](../../docs/adr/0010-eventos-de-analitica-sin-pii.md)
- [ADR 0012 — Trivia con reloj del servidor y ancla del recap](../../docs/adr/0012-trivia-con-reloj-del-servidor-y-ancla-del-recap.md)
- [ADR 0014 — Upgrade y cierre 4xxx para estados terminales](../../docs/adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md) (aplicado en sync-core; el handshake de social-core aún responde 401 ante un token revocado o expirado)

## 10. Enlaces

- [`AGENTS.md`](AGENTS.md): protocolo del Canal Social, autenticación, analítica, variables y reglas (referencia detallada).
- [`docs/arquitectura.md`](../../docs/arquitectura.md): [vista de componentes y conectores (C&C)](../../docs/arquitectura.md#vista-de-componentes-y-conectores), contratos compartidos y puertos.
- [`docs/dominio-reproduccion.md`](../../docs/dominio-reproduccion.md): Canal Sync, de donde salen los comandos que lee el recap.
- [`docs/contrato-eventos-analitica.md`](../../docs/contrato-eventos-analitica.md): contrato de `analytics:events`.
- [`docs/usuarios-e-identidad.md`](../../docs/usuarios-e-identidad.md#4-esquemas-de-tokens): esquema de los tokens.
