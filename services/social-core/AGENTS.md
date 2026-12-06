# 🤖 AGENT Guidelines — Domain: Core Social & Gamificación (`services/social-core`)

## Contexto & Responsabilidad
Gestionas la interactividad de la audiencia en **TINT**: chat, reacciones con control de spam, puntero láser del host, encuestas en vivo, el resumen (recap) de la sesión, moderación del chat (modo lento, silencio), spoilers y motor de Trivias con Leaderboards. *Previsto (sin implementar):* heatmap en vivo y retransmisión de Ambilight.

> Funcionamiento interno (componentes, flujos paso a paso, claves Redis, concurrencia y ejecución): [`README.md`](README.md).

## Stack Técnico
- Go 1.22
- WebSockets (canal social, independiente de `/ws/sync`)
- Redis: Sorted Sets (leaderboards), Hashes/contadores (heatmaps), Pub/Sub
- Imagen Docker `distroless/static` (non-root)
- MongoDB (`go.mongodb.org/mongo-driver/v2` v2.8.2, el driver oficial; la versión más reciente compatible con Go 1.22): metadatos del chat ([ADR 0025](../../docs/adr/0025-metadatos-del-chat-en-mongodb.md)).

## Responsabilidades
- Chat en vivo, reacciones y su rate limiting autoritativo (`internal/reactions`).
- Puntero láser del host/cohost (efímero, 30/s por usuario).
- Encuestas en vivo (`internal/polls`): una activa por sala, voto cambiable, cierre por tiempo o manual.
- Métricas de la sala y mensaje `recap` (`internal/recap`).
- Conteo de reacciones por buckets de 5 s (en memoria con `reactions.Buckets` y en el recap en Redis). *Previsto:* heatmap en vivo.
- *Previsto (sin implementar):* retransmisión de colores Ambilight. Hoy la web interpola `ambilight.json` directamente (ver [ADR 0011](../../docs/adr/0011-ambilight-precalculado-por-media-worker.md)).
- Motor de trivias y puntuación (`internal/trivia`): preguntas programadas por posición del vídeo, respuestas y rankings.
- Moderación del chat (`internal/moderation`): modo lento y silencio; spoilers en los mensajes.
- Metadatos del chat en MongoDB (`internal/chatmeta`, [ADR 0025](../../docs/adr/0025-metadatos-del-chat-en-mongodb.md)): longitud, horas, contexto de la sala y familias de cliente de cada intento de envío, **sin texto**. Escritura diferida: el chat nunca espera a MongoDB.
- Cierre de sala ([ADR 0019](../../docs/adr/0019-salas-live-y-cierre-room-closed.md)): `ROOM_CLOSED` cierra con `4010`; historial del chat por REST para el host; trivia por minuto del stream en salas `live`.

## Límites de Dominio
- ❌ No emitas ni modifiques comandos de reproducción (→ `services/sync-core`).
- ❌ No extraigas paletas de color de vídeo (→ `services/media-worker`); solo consumes `ambilight.json`.
- ❌ No persistas el texto del chat en analítica ni en MongoDB; publica y guarda solo metadatos (→ `services/analytics`, ADR 0025).

## Modelo de Datos Involucrado
| Clave / Entidad | Tipo | Descripción |
| :--- | :--- | :--- |
| `room:{id}:heatmap` | Redis Hash | *Previsto, sin implementar:* `bucket_index → {emoji: count}` (buckets de 5 s) |
| `video:{id}:heatmap:history` | Redis/SQL | *Previsto, sin implementar:* histórico acumulado entre sesiones |
| `room:{id}:chat:history` | Redis List, TTL 12 h | Últimos 100 `chat_message` (más nuevo primero); el WebSocket entrega los 50 más recientes y `GET …/chat` hasta 100 |
| `room:{id}:chat:settings` | Redis Hash, TTL 12 h | `slow_mode_s` (0 = apagado) |
| `room:{id}:chat:muted` | Redis Set, TTL 12 h | `user_id` silenciados |
| `room:{id}:chat:last:{sub}` | Redis String, PX = modo lento | Último mensaje aceptado de ese `sub` (`SET NX PX`; vale entre réplicas y pestañas) |
| `room:{id}:trivia:questions` | Redis Hash, TTL 12 h | `trivia_id → JSON` (`at_ms`, `question`, `options`, `correct`, `answer_window_s`); máx. 50 por sala |
| `room:{id}:trivia:{tid}:state` | Redis Hash, TTL 12 h | `launched`, `opens_at_ms`, `closes_at_ms` (Lua `launch`, `HSETNX`) y `closed` (`HSETNX`) |
| `room:{id}:trivia:{tid}:answers` | Redis Hash, TTL 12 h | `user_id → opción` (`HSETNX`: una respuesta por usuario) |
| `room:{id}:trivia:{tid}:leaderboard` | Redis Sorted Set, TTL 12 h + 1 h | `user_id → puntos + fracción < 1` que desempata a favor de la respuesta más temprana (`trivia.LeaderboardKey`) |
| `room:{id}:trivia:leaderboard` | Redis Sorted Set, TTL 12 h + 1 h | Ranking acumulado de la sala: `user_id → puntos`. Persiste en Redis: sobrevive a reinicios de social-core |
| `room:{id}:trivia:elapsed` | Redis Hash, TTL 12 h + 1 h | `user_id → ms` acumulados en respuestas correctas (`trivia.ElapsedKey`); desempata el acumulado a favor de quien acertó antes ([ADR 0016](../../docs/adr/0016-ranking-de-trivia-persistente-y-desempate.md)) |
| `room:{id}:trivia:nicks` | Redis Hash, TTL 12 h + 1 h | `user_id → último nick` (para el top) |
| `Reaction` | JSON | `user_id`, `emoji`, `position_ms` |
| `room:{id}:social` | Redis Pub/Sub | `chat_message`, `reaction`, `laser`, `poll_state`, `chat_settings`, `trivia_question` y `trivia_result` entre réplicas (dedup por `event_id`; se re-serializan por tipo: un campo inyectado, como `correct` en `trivia_question`, se descarta) |
| `room:{id}:sync` | Redis Pub/Sub (solo lectura) | `REVOKED` y `ROOM_CLOSED` de identity-api y comandos `PLAY`/`PAUSE`/`SEEK`/`RATE`/`LOAD` de sync-core (recap y disparo de trivias) |
| `room:{id}:stream` | Redis Pub/Sub (solo lectura) | `STREAM_STARTED`/`STREAM_ENDED` de stream-core (trivia por minuto del stream) |
| `room:{id}:closed` | Redis String (solo lectura) | Sala deshabilitada (identity-api, sin TTL): el handshake hace upgrade y cierra con `4010` |
| `room:{id}:kind` | Redis String (solo lectura) | `watch` o `live` (identity-api); `live` = trivias por minuto del stream |
| `room:{id}:stream:started_at` | Redis String (solo lectura) | `started_at_ms` del stream (stream-core, `SET NX`); reconstruye la trivia live tras un reinicio |
| `room:{id}:poll` | Redis Hash, TTL 12 h | Encuesta actual: `id`, `question`, `options` (JSON), `n_options`, `closes_at_ms`, `closed` (solo al cerrarse, `HSETNX`) |
| `room:{id}:poll:{pid}:votes` | Redis Hash, TTL 12 h | `user_id → índice de opción` (un voto por usuario, cambiable) |
| `room:{id}:poll:flush` | Redis String, PX 2 s | Marca de broadcast coalescido pendiente (una réplica emite por ventana de 250 ms) |
| `room:{id}:recap:emojis_by_user` | Redis Hash, TTL 12 h | `user_id → reacciones enviadas` |
| `room:{id}:recap:nicks` | Redis Hash, TTL 12 h | `user_id → último nick` |
| `room:{id}:recap:reactions` | Redis Hash, TTL 12 h | `bucket (5 s) → reacciones` |
| `room:{id}:recap:laughs` | Redis Hash, TTL 12 h | `bucket → reacciones 😂` |
| `room:{id}:recap:pauses` | Redis Hash, TTL 12 h | `bucket → pausas + rebobinados` (el rebobinado cuenta en el bucket de destino del `SEEK`) |
| `room:{id}:recap:totals` | Redis Hash, TTL 12 h | `reactions`, `pauses`, `rewinds`, `polls` |
| `room:{id}:recap:last_pos` | Redis Hash, TTL 12 h | Ancla de reproducción conocida: `pos`, `status`, `rate`, `updated_at_ms`, `version` y `seen_at_ms` (reloj de social-core al procesar el evento; base de `recap.Store.Position`) |
| `room:{id}:recap:seen:{event_id}` | Redis String, EX 1 h | Dedup entre réplicas de los eventos del bus de sync (`SET NX`) |
| `token:revoked:{jti}` | Redis String (solo lectura) | Marca de revocación de identity-api |
| `chat:meta:outbox` | Redis Stream (`MAXLEN ~ 100000`, grupo `chat-meta-writer`) | Metadatos del chat pendientes de escribir en MongoDB; el escritor hace `XACK` + `XDEL` tras escribir |
| `social.chat_message_meta` | MongoDB (índices `room_id_received_at` y TTL `received_at_ttl`) | Un documento por intento de envío aceptado o rechazado por `MUTED`/`SLOW_MODE`: seudónimo del autor, rol, estado, `length`, `words`, `emojis`, `has_link`, `spoiler`, horas, contexto de la sala y familias de cliente. Nunca `text`, `nick` ni `sub` |
| `analytics:events` | Redis Stream (solo escritura) | `chat_message`, `presence`, `reaction` y `trivia_answer` para `services/analytics` (ver abajo) |

## Protocolo del Canal Social
JSON sobre `/ws/social`. Todo lo que se emite a la sala viaja también por `room:{id}:social` a las demás réplicas (dedup por `event_id`). Al entrar, el cliente recibe, en este orden: `history`, `chat_settings` (con Redis), el `poll_state` de la encuesta vigente (con `my_vote`), `trivia_leaderboard` (ranking acumulado, si ya hay puntos), `trivia_schedule_state` (solo host/cohost) y el `trivia_question` de la pregunta abierta, si la hay.

| Cliente → servidor | Quién | Respuesta / efecto |
| :--- | :--- | :--- |
| `chat_send{event_id, room_id, text, occurred_at, spoiler?}` | Todos (5/s) | `chat_message` a la sala (con `spoiler: true` si se pidió). `MUTED` si el autor está silenciado; `SLOW_MODE` con `retry_after_ms` si el modo lento lo frena (host y cohost exentos de ambos) |
| `chat_slow_mode{event_id, room_id?, seconds}` (`seconds` ∈ {0, 5, 10, 30, 60}; 0 = apagado) | Host/cohost | `chat_settings` a la sala |
| `chat_mute{event_id, room_id?, user_id, muted}` (`user_id` = `sub`, 1..128) | Host/cohost | `chat_settings` a la sala. El silenciado sigue leyendo, reaccionando, votando y respondiendo trivias |
| `reaction_send{event_id, room_id, emoji, position_ms, occurred_at}` | Todos (5/s) | `reaction` a la sala; suma al heatmap y al recap |
| `laser_point{event_id, room_id?, x, y, end?}` (`x`,`y` ∈ [0,1]) | Host/cohost (30/s) | `laser{event_id, room_id, user_id, nick, x, y, end}` a la sala; efímero |
| `poll_create{event_id, room_id?, question, options, duration_s}` (1..140 / 2..4 de 1..60 / 10..300 s) | Host/cohost | `poll_state` a la sala; `POLL_ACTIVE` si ya hay una abierta |
| `poll_vote{event_id, room_id?, poll_id, option}` (índice) | Todos (10/s, compartido con `recap_request`) | `poll_state` con `my_vote` solo al votante; broadcast coalescido (≤ 1 por 250 ms y sala) |
| `poll_close{event_id, room_id?, poll_id}` | Host/cohost | `poll_state{closed: true}` a la sala |
| `recap_request{event_id, room_id?}` | Todos | `recap` solo al que lo pide |
| `trivia_schedule{event_id, room_id?, at_ms, question, options, correct, answer_window_s?}` (`at_ms` 0..24 h de vídeo; 1..140 / 2..4 de 1..60; `correct` = índice; ventana 10..60 s, por defecto 20) | Host/cohost | `trivia_schedule_state` solo al que la programó. Si la reproducción ya pasó `at_ms` hace ≤ 60 s (`TriviaLateLaunchMS`: "Agregar pregunta en este momento" mientras el vídeo sigue), se lanza en el acto (`trivia_question` a la sala); más atrás queda `pending` hasta que la reproducción vuelva a esa marca |
| `trivia_update{event_id, room_id?, trivia_id, at_ms, question, options, correct, answer_window_s?}` (mismas reglas que `trivia_schedule`, incluido el lanzamiento en el acto si la marca pasó hace ≤ 60 s; reemplaza la pregunta y la nueva versión es la que se dispara) | Host/cohost | `trivia_schedule_state` solo a él; `TRIVIA_NOT_FOUND` si no existe, `TRIVIA_CLOSED` si ya salió |
| `trivia_delete{event_id, room_id?, trivia_id}` | Host/cohost | `trivia_schedule_state` solo a él; `TRIVIA_NOT_FOUND` si no existe, `TRIVIA_CLOSED` si ya salió |
| `trivia_list{event_id, room_id?}` | Host/cohost | `trivia_schedule_state` solo a él |
| `trivia_launch_now{event_id, room_id?, trivia_id}` | Host/cohost | Abre ya una trivia programada que aún no salió: `trivia_question` a la sala (`opens_at_ms` = ahora) y `trivia_schedule_state` solo a él. `TRIVIA_NOT_FOUND` si no existe, `TRIVIA_CLOSED` si ya salió (o la abrió otra réplica o el timer) |
| `trivia_answer{event_id, room_id?, trivia_id, option}` (índice) | Todos (10/s, compartido con votos y recap) | `trivia_ack` solo a quien respondió; una respuesta por usuario |

| Servidor → cliente | Forma |
| :--- | :--- |
| `chat_message` | `{event_id, type, room_id, user_id, nick, text, spoiler?, occurred_at, received_at}` (`spoiler` se omite si es false; se guarda igual en el historial) |
| `chat_settings` | `{event_id, type, room_id, slow_mode_s, muted_user_ids[]}` (`muted_user_ids` ordenado, nunca `null`) |
| `poll_state` | `{event_id, type, room_id, poll_id, question, options[], counts[], closes_at_ms, closed, my_vote?}` |
| `trivia_schedule_state` | `{type, room_id, event_id_ref?, questions: [{trivia_id, at_ms, question, options[], correct, answer_window_s, status}]}`; `status` ∈ `pending`, `open`, `closed`; ordenadas por `at_ms`. Solo para host/cohost (lleva `correct`) |
| `trivia_question` | `{event_id, type, room_id, trivia_id, question, options[], opens_at_ms, closes_at_ms}` (sin `correct`; horas del reloj del servidor) |
| `trivia_ack` | `{type, room_id, event_id_ref, trivia_id, option, score}` |
| `trivia_leaderboard` | `{event_id, type, room_id, leaderboard: [{user_id, nick, score}] (≤ 10, acumulado de la sala; más puntos primero y, a igualdad, menos tiempo acumulado en correctas), my_rank?, my_total?}`. Se envía a **todos** al entrar si la sala ya tiene puntos (persiste en Redis); después el ranking se actualiza con cada `trivia_result` |
| `trivia_result` | `{event_id, type, room_id, trivia_id, correct, top: [{user_id, nick, score}] (≤ 10, de esta pregunta), leaderboard: [{user_id, nick, score}] (≤ 10, acumulado de la sala), my_score, my_total, my_rank}` (`my_rank` = puesto propio en el acumulado; ausente sin puntos) |
| `recap` | `{type, room_id, event_id_ref, top_emoji_user: {user_id, nick, count}\|null, most_paused: {position_ms, count}\|null, peak_reactions: {position_ms, count, laughs}\|null, totals: {reactions, pauses, rewinds, polls}}` |
| `error` | `{type, code, event_id_ref?, retry_after_ms?}` (`retry_after_ms` acompaña `SLOW_MODE` y `RATE_LIMITED`) |

Códigos de `error`: `INVALID_PAYLOAD` (también opción de trivia fuera de rango o más de 50 trivias programadas), `TEXT_TOO_LONG`, `INVALID_EMOJI`, `RATE_LIMITED` (con `retry_after_ms`; reacciones limitadas por `sub` e IP), `FORBIDDEN` (láser, encuestas, moderación del chat, programación o `trivia_launch_now` de trivias sin ser host o cohost), `POLL_ACTIVE`, `POLL_CLOSED` (votar o cerrar una encuesta ya cerrada o vencida), `POLL_NOT_FOUND` (`poll_id` que no es la encuesta actual), `SLOW_MODE` (con `retry_after_ms`), `MUTED`, `TRIVIA_NOT_FOUND` (no existe o todavía no se abrió), `TRIVIA_CLOSED` (responder tras `closes_at_ms`, o borrar, editar o lanzar una que ya salió), `ALREADY_ANSWERED`, `UNAVAILABLE` (sin Redis o Redis caído: encuestas, recap, moderación y trivias; con Redis caído, el `chat_send` de los participantes falla cerrado porque no se puede comprobar el silencio).

**Host/cohost** = un ticket HS256 `tint:social` de identity-api ligado a la sala con `role` `host` o `cohost` (`isModerator`). Es lo que da láser, encuestas, moderación del chat y trivias (y la exención del modo lento y del silencio).

**`my_vote`:** el broadcast es el mismo para todos, así que solo los mensajes dirigidos a un cliente (al entrar y la respuesta a su propio voto) llevan `my_vote`; los broadcasts lo omiten y el cliente conserva el último que conoció para ese `poll_id`.

**Encuestas multirréplica:** cada réplica con clientes en la sala agenda un timer de cierre a `closes_at_ms` (reloj y `AfterFunc` inyectables); cerrar es idempotente (`HSETNX closed`) y solo la réplica que gana emite el `poll_state` final. Si una encuesta vencida no se cerró (p. ej. réplicas reiniciadas), se cierra cuando alguien entra. Votar después de `closes_at_ms` ya da `POLL_CLOSED` aunque el cierre no se haya emitido.

**Moderación del chat:** el modo lento y el silencio se comprueban en un solo Lua (`SISMEMBER` + `SET room:{id}:chat:last:{sub} NX PX`), después de validar el mensaje y del límite de 5/s: un mensaje rechazado no consume la ventana. Se aplican por `sub`, así que valen entre pestañas y réplicas. Host y cohost quedan exentos de ambos. Sin Redis (modo memoria) el chat funciona sin moderación.

**Spoilers:** `spoiler` es opcional y retrocompatible; el servidor solo lo transporta y lo persiste. Difuminar el texto es cosa de la web.

**Trivias:**
- **Disparo:** cada réplica con clientes en la sala mantiene un timer hacia la próxima pregunta pendiente con `at_ms ≥ posición`, donde posición = `recap.Store.Position(now)` = `pos + (now − seen_at_ms) × rate` desde `last_pos`. Se rearma en cada evento de sync del relay, al programar o borrar y al entrar alguien; solo hay timer si el vídeo se reproduce. Al vencer, el Lua `launch` (`HSETNX launched`) deja que una sola réplica emita `trivia_question`. Un `SEEK` que salta la marca no la dispara: queda pendiente y sale si se vuelve atrás. Si el timer vence con la posición más de 1 s por debajo de la marca (un evento perdido), no lanza y se rearma.
- **Salas `live`** (`room:{id}:kind == "live"`, [dominio-transmision §6.1](../../docs/dominio-transmision.md#61-formatos-estándar)): no hay vídeo; la posición es el minuto del stream, `now − started_at_ms` (reloj del servidor, velocidad 1), así que una trivia con `at_ms` se abre en `started_at_ms + at_ms`. `started_at_ms` llega en `STREAM_STARTED` por `room:{id}:stream`; uno repetido con el mismo valor no reprograma (uno con otro valor, sí). Sin `STREAM_STARTED`, lo programado queda pendiente; tras un reinicio se reconstruye con `GET room:{id}:stream:started_at`. `STREAM_ENDED` cancela lo pendiente. Como en `watch`, una marca que ya pasó cuando se programa no se dispara (se usa `trivia_launch_now`). Si Redis no responde al leer `kind`, no se dispara nada. En salas `watch` nada cambia.
- **Relojes:** la proyección usa `seen_at_ms` (reloj de social-core al procesar el evento de sync), nunca `updated_at_ms` (reloj de sync-core). `elapsed` de una respuesta = `now(servidor) − opens_at_ms`; el reloj del cliente no interviene.
- **Puntaje:** `trivia.Score(correcta, elapsed)`: 0 si falla; 1000 + bono lineal hasta 1000 si acierta dentro de 10 s. `trivia_ack` devuelve ese puntaje al instante (así que revela si acertó antes del cierre).
- **Cierre:** cada réplica agenda el cierre a `closes_at_ms` (al lanzarla o al ver el `trivia_question` de otra); `HSETNX closed` deja que una sola emita `trivia_result`. Entre réplicas viaja sin `my_score`/`my_total` y cada una lo personaliza para sus conexiones (puntos de esta pregunta y acumulados; 0 si no respondió). Una pregunta vencida que nadie cerró (réplicas reiniciadas) se cierra cuando alguien entra.
- **Límites conocidos:** las preguntas son de la sala, no del vídeo: tras un `LOAD` de otro vídeo, las pendientes siguen programadas por posición. `trivia_schedule_state` solo se envía a quien programa, borra o lista (y a los moderadores al entrar); otro cohost conectado no lo recibe en vivo.

**Recap:** pausas = `PAUSE`; rebobinados = `SEEK` que cae más de 1 s por debajo de la posición proyectada del ancla previa (`last_pos`; si se reproducía, avanza con `updated_at_ms` y `rate`). Los eventos con `version` menor que el ancla llegaron tarde y no la mueven. Solo se cuentan los eventos que ve alguna réplica con clientes en la sala (la suscripción existe mientras haya conexiones). Empates: bucket más temprano y `user_id` menor. Sin Redis, láser funciona en una réplica; encuestas y recap responden `UNAVAILABLE`.

## Autenticación de `/ws/social`
Solo se aceptan tickets **HS256** emitidos por identity-api con la audiencia de social-core ([ADR 0030](../../docs/adr/0030-tickets-por-servicio-minimo-privilegio.md)): web y Android piden a identity-api un ticket `tint:social` (`POST /api/v1/rooms/:id/tickets/social`) tanto para el host como para el invitado. Los ID tokens de Firebase los verifica **solo** identity-api: aquí un RS256 (aunque su firma sea válida), `alg: none` o cualquier otro `alg` es un token inválido (`401`). Nada se acepta sin firma válida y todo falla cerrado; un ticket emitido para otro servicio nunca abre `/ws/social` ni `GET …/chat`.

| Token | Quién | Verificación |
| :--- | :--- | :--- |
| HS256 (ticket `social` de identity-api; durante la transición también el guest token y el sync-ticket con la audiencia legada) | Host, cohost e invitado | Firma con `JWT_SECRET`, `iss` = `JWT_ISSUER`, `aud` de **un solo valor** (string o lista de un elemento; una lista de varias audiencias se rechaza aunque incluya la propia) igual a `JWT_AUDIENCE` (`tint:social`) o, solo si tiene valor, `JWT_LEGACY_AUDIENCE` (`tint:room` durante la transición de [ADR 0030](../../docs/adr/0030-tickets-por-servicio-minimo-privilegio.md)), `exp` obligatorio, `sub` y `jti` no vacíos, `role` ∈ {`host`, `cohost`, `participant`} (otro rol o ninguno → 401), `room_id` = sala (si no, 403). |
| Cualquier otro `alg` (RS256 de Firebase, `none`, HS512…) | — | `401` |

**Handshake ([ADR 0014](../../docs/adr/0014-upgrade-y-cierre-4xxx-para-estados-terminales.md)):** los estados terminales hacen upgrade y cierran con un código `4xxx` (el `Origin` se comprueba antes, en el upgrade: fuera de `ALLOWED_ORIGINS` → 403):

| Situación | Respuesta |
| :--- | :--- |
| Sin token, firma inválida, `iss`/`aud` incorrectos (incluido el ticket de otro servicio: `tint:sync`, `tint:voice`, `tint:stream`, `tint:analytics`, `tint:api`, aunque esté caducado), varias audiencias, rol desconocido o `alg` distinto de HS256 | `401` sin upgrade |
| HS256 de otra sala (aunque esté caducado) | `403` sin upgrade |
| Bien firmado y de la sala, pero caducado | Upgrade + cierre **`4003`** `TOKEN_EXPIRED` |
| `EXISTS token:revoked:{jti}` | Upgrade + cierre **`4001`** `REVOKED` |
| `EXISTS room:{id}:closed` ([ADR 0019](../../docs/adr/0019-salas-live-y-cierre-room-closed.md)) | Upgrade + cierre **`4010`** `ROOM_DISABLED`, sin `history` |
| Redis no responde a cualquiera de las dos consultas | `503` sin upgrade (falla cerrado) |

**Registro de rechazos:** cada token rechazado en `/ws/social` (`401`, `403`, `4001`, `4003`) y en `GET …/chat` (`401`, `403`) deja una línea `warn` `social: token rechazado` con `reason` (`missing`, `malformed`, `algorithm`, `signature`, `insecure_secret`, `audience`, `issuer`, `missing_claim`, `unknown_role`, `room_mismatch`, `expired`, `revoked`, `not_moderator` o `invalid`), `route` (la ruta sin query), `status` y `room_id`; **nunca** el token.

**Revocación y cierre de sala (contrato con identity-api):** la suscripción Pub/Sub de cada sala con clientes locales escucha también `room:{id}:sync`: ante `REVOKED` cierra con **4001** los sockets de ese `jti` (borrar una sala revoca todos sus `jti`); ante `ROOM_CLOSED` cierra con **4010** todos los sockets de la sala, host incluido (repetirlo no hace nada nuevo). Los mensajes del bus (`ROOM_CLOSED`, `STREAM_*`) se validan contra [§6.1](../../docs/dominio-transmision.md#61-formatos-estándar) y se descartan si están mal formados: `event_id` no vacío, `room_id` igual a la sala del canal, `reason` ∈ {`host_ended`, `grace_expired`} en `ROOM_CLOSED`/`STREAM_ENDED` y `started_at_ms` entero > 0 en `STREAM_STARTED`. Sin `REDIS_URL` (modo memoria) no hay fuente de revocación ni de cierre.

## REST
| Ruta | Quién | Éxito | Errores |
| :--- | :--- | :--- | :--- |
| `GET /api/v1/social/rooms/{id}/chat` (`Authorization: Bearer <ticket tint:social>`) | Host/cohost de esa sala (HS256); también con la sala deshabilitada (HU-LIVE-09 AC3) | `200 {"room_id","messages":[chat_message…]}`: los mismos objetos del WebSocket, del más antiguo al más nuevo, máx. 100 (mientras dure la clave: 12 h) | `401 {"error":"UNAUTHORIZED"}` (sin token, firma inválida, audiencia de otro servicio, caducado o revocado) · `403 {"error":"FORBIDDEN"}` (participante o sala ajena) · `503 {"error":"UNAVAILABLE"}` (sin Redis o Redis caído) |

Sin cabeceras CORS: como `/ws/social`, se sirve por el gateway en el mismo origen que la web.

**Conexiones:** ping cada 20 s (10 s para el pong) y plazo de 5 s por escritura; una conexión muerta se corta y emite el aviso de salida. Los orígenes del handshake se limitan con `ALLOWED_ORIGINS`.

## Analítica (`analytics:events`)
Contrato: [docs/contrato-eventos-analitica.md](../../docs/contrato-eventos-analitica.md). Lo publica `internal/analytics`, con el mismo patrón que la telemetría de sync-core:

- **No bloqueante:** los `Track*` de `Deps` solo encolan en un canal con buffer (4096); una goroutine (`Emitter.Run`, arrancada en `server.Run`) hace `XADD analytics:events MAXLEN ~ 100000`. Con el buffer lleno el evento se descarta y se cuenta (`Dropped`); un `XADD` fallido se cuenta (`Failed`) y solo se registra en el log.
- **Sin `REDIS_URL`** (modo memoria) los `Track*` quedan en `nil`: no se publica nada.
- **Campos comunes:** `event_id`, `type`, `source=social-core`, `room_id`, `user_id` (`sub` del token), `occurred_at` y `received_at` (RFC 3339 UTC con milisegundos). **Nunca** `text` ni `nick` (Ley 1581).

| `type` | Cuándo | Campos propios | `event_id` |
| :--- | :--- | :--- | :--- |
| `chat_message` | Mensaje aceptado (tras validación y límite) | `message_length` (runas tras recortar) | El del `chat_message` difundido |
| `presence` | Se emite un aviso `joined`/`left` (el `left`, tras la gracia de 5 s; multipestaña y reingresos dentro de la gracia no generan evento) | `kind` (`joined`, `left`), `connected_users` | El del aviso (`notice`) |
| `reaction` | Reacción aceptada (después del límite de 5/s) | `emoji`, `position_ms` | El de la `reaction` difundida |
| `trivia_answer` | Respuesta de trivia aceptada y evaluada (no las rechazadas ni las repetidas) | `question_id` (`trivia_id`), `correct` (`true`/`false`), `response_ms` (reloj del servidor) | Propio (no hay broadcast de la respuesta) |

**Limitación de `connected_users`:** es el conteo de usuarios distintos con presencia **en esta réplica** (incluye a quien acaba de salir y sigue dentro de la gracia), tomado bajo el mismo lock que el cambio. La presencia no se comparte entre réplicas: con varias réplicas, cada una publica su propio conteo y Analítica no debe sumarlos como si fueran globales.


## Variables de entorno
| Variable | Por defecto | Uso |
| :--- | :--- | :--- |
| `SOCIAL_CORE_ADDR` | `:8082` | Dirección de escucha |
| `JWT_SECRET` | — (**obligatoria**) | Secreto HS256 compartido con identity-api. El servicio no arranca (sale con código ≠ 0 y registra el motivo, nunca el valor) si, recortado, está vacío, mide menos de 32 bytes o contiene `change-in-prod`, `change-me` o `changeme` (sin distinguir mayúsculas); `VerifyGuest` también falla cerrado con un secreto así |
| `JWT_ISSUER` | `tint-identity` | `iss` esperado en tokens HS256 |
| `JWT_AUDIENCE` | `tint:social` | Audiencia propia de social-core en tokens HS256 (ADR 0030); nunca `tint:room` por defecto. Definida pero vacía, el servicio no arranca |
| `JWT_LEGACY_AUDIENCE` | vacía | Audiencia legada aceptada además de la propia durante la transición de ADR 0030 (`tint:room`). Vacía = desactivada: solo vale `JWT_AUDIENCE` |
| `ALLOWED_ORIGINS` | `localhost:5173,127.0.0.1:5173` | Patrones de origen (host[:puerto]) aceptados en el handshake; en compose sale de `SOCIAL_ALLOWED_ORIGINS` |
| `REDIS_URL` | — (vacía = memoria, una réplica) | Historial, Pub/Sub entre réplicas, revocación, encuestas, recap, moderación del chat, trivias y analítica |
| `SOCIAL_REACTION_LIMIT` | `5` | Reacciones por segundo por usuario (`sub`) |
| `SOCIAL_REACTION_IP_LIMIT` | `5` | Reacciones por segundo por IP de origen |
| `SOCIAL_REACTION_WINDOW_MS` | `1000` | Ventana deslizante compartida por ambos límites, en milisegundos |
| `LOG_LEVEL` | `info` | Nivel mínimo de log (`debug`, `info`, `warn`, `error`). Logs JSON a stdout (ADR 0021). |
| `MONGO_URI` | — (vacía = sin metadatos) | MongoDB de los metadatos del chat. Necesita también `REDIS_URL` y `CHAT_META_PEPPER`; social-core no espera a MongoDB para arrancar |
| `CHAT_META_PEPPER` | — | Secreto de los seudónimos (`author`). Sin él no se guardan metadatos |
| `CHAT_META_RETENTION_DAYS` | `90` | Retención en MongoDB (índice TTL) |

El control interno de arranque expone `POST /internal/events/start/{room_id}` con `{"hostId":"..."}` y `DELETE /internal/events/start/{room_id}` para compensación. Devuelve los datos de sesión WebSocket, no sustituye la conexión del cliente y no se publica por gateway.

## Reglas de Dominio
1. **Bucketing & Rate Limiting:** Limita las reacciones a 5/s por usuario, el láser a 30/s y votos/recap a 10/s. Agrupa datos en buckets de 5 segundos.
2. **Heatmaps (previsto, sin implementar):** emitir el evento de Heatmap en vivo cada 1 s. Consulta el histórico acumulado si existen ≥ 3 sesiones previas.
3. **Trivias:** Calcula el puntaje bonificando la velocidad (hasta 10 000 ms) con el reloj del servidor. Persiste los Leaderboards en Sorted Sets de Redis con TTL de 1 hora post-cierre de sala (12 h de gracia + 1 h, renovado en cada respuesta).
4. **TDD:** Pruebas rigurosas (prueba primero) de algoritmos de puntuación y límites de tasa, con relojes inyectados (nunca `time.Sleep` en tests). Cobertura mínima: **85%**.

## Comandos
```bash
go vet ./...
go test -race -coverprofile=coverage.out ./...
# Con MongoDB real (pruebas de internal/chatmeta; sin la variable se omiten):
MONGO_TEST_URI=mongodb://localhost:27017 go test -race ./internal/chatmeta
../../scripts/check-go-coverage.sh coverage.out 85
```
