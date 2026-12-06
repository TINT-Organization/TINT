# 🤖 AGENT Guidelines — Domain: Identity (`services/identity-api`)

## Contexto & Responsabilidad
Eres el agente encargado de la **identidad** de TINT. Te ocupas de los usuarios registrados (Host), las salas, las invitaciones, las sesiones de invitado y la emisión de los tokens HS256 que sync-core verifica. También asignas el vídeo de cada sala y firmas su URL de reproducción.

Documentación de referencia: [README del servicio (cómo funciona por dentro)](README.md) · [Usuarios, identidad y permisos](../../docs/usuarios-e-identidad.md) · [Arquitectura](../../docs/arquitectura.md).

## Stack Técnico
- Node.js 22 + TypeScript 5 (ESM) + Express 5. Validación con `zod`.
- PostgreSQL con Drizzle ORM (`drizzle-kit` para migraciones).
- Auth del Host: ID tokens de Firebase (RS256) verificados con `jwks-rsa` + `jsonwebtoken` (`src/modules/auth/firebaseToken.ts`); el JWKS de Google se cachea 6 h, con timeout de 5 s, reintentos y la última clave buena como respaldo acotado a 24 h (`jwks.ts`; falla cerrado ante un `kid` desconocido). Solo en desarrollo, con `FIREBASE_AUTH_EMULATOR_HOST`, también los tokens sin firma (`alg: none`) del Firebase Auth Emulator ([ADR 0024](../../docs/adr/0024-login-local-con-firebase-auth-emulator.md)). Sin dependencias nuevas.
- Tokens propios: `jsonwebtoken` HS256 con `JWT_SECRET`.
- Redis (`ioredis`): revocación de tokens y aviso a sync-core.
- MinIO/S3 (`@aws-sdk/client-s3` + `@aws-sdk/s3-request-presigner`): URLs GET y PUT pre-firmadas, calculadas en local, `HEAD` para confirmar subidas (y su tamaño real) y `DeleteObject` para descartar las que superan el límite.
- Vitest + supertest + cobertura `v8`.

## Responsabilidades
- Crear o recuperar el usuario en cada inicio de sesión: *upsert* atómico `INSERT … ON CONFLICT (provider, provider_sub) DO UPDATE` que refresca email, nombre y avatar.
- Verificar en `/internal/auth/check` los Bearer tokens recibidos por el gateway y devolver únicamente headers de identidad verificada.
- Salas (`rooms`) e invitaciones (`invitations`, código `nanoid(12)`).
- **Guest token** (`role: participant`, 4 h, `aud: tint:api`) al reclamar una invitación, registrado en `guest_sessions`.
- **Un ticket por servicio** ([ADR 0030](../../docs/adr/0030-tickets-por-servicio-minimo-privilegio.md), mínimo privilegio): `POST /rooms/:id/tickets/:service` emite un HS256 de 10 min con `aud = tint:<service>` (`sync`, `social`, `voice`, `stream`, `analytics`) para el host dueño o el invitado de la sala.
- Durante la transición de ADR 0030: **sync-ticket** y **analytics-ticket** (`role: host`, 10 min) para la web vieja, con la audiencia legada (`JWT_LEGACY_AUDIENCE`).
- Publicar eventos de analítica en `analytics:events` (best-effort, sin datos personales).
- Publicar las acciones sensibles y los accesos negados en `audit:events` para la bitácora de auditoría (`services/audit-log`; best-effort, sin datos personales).
- Subida de vídeo: reservar (`videos`), firmar el PUT directo a MinIO, confirmar y encolar en `media:uploads`.
- Vídeo de la sala (`media_id`, `media_key`) y URL firmada de reproducción, con el estado del procesamiento.
- Salas: renombrar y borrado lógico (`status`). Borrar una sala revoca todas sus sesiones de invitado activas.
- Listar y retirar invitados: BD + `token:revoked:{jti}` + `PUBLISH REVOKED`.
- Bloquear invitados por dispositivo (`room_bans`, `deviceId` del claim) y desbloquearlos. Es una barrera contra la reentrada casual, no un control de seguridad: borrar los datos del navegador la evade ([usuarios-e-identidad §6.6](../../docs/usuarios-e-identidad.md#66-bloquear-a-un-invitado-por-dispositivo)).
- Biblioteca de vídeos del host (`GET /videos`, `PATCH /videos/:id`) y reuso de un vídeo propio en una sala (`PUT /rooms/:id/media { videoId }`).
- Salas `live` y su cierre ([ADR 0019](../../docs/adr/0019-salas-live-y-cierre-room-closed.md), [dominio-transmision §6.1](../../docs/dominio-transmision.md#61-formatos-estándar)): `POST /events/start` con `kind=live` registra stream-core en lugar de sync-core; identity-api es el **único escritor** del estado terminal `disabled` (`POST /rooms/:id/end` y `POST /internal/rooms/:id/disable`) y publica `ROOM_CLOSED`.

## Límites de Dominio
- ❌ No gestiones el estado de reproducción: el Reloj Maestro es de sync-core. Aquí solo se asigna el vídeo; el `LOAD` lo envía el cliente por el Canal Sync.
- ❌ No proceses vídeo: transcodificar, `ffprobe` y Ambilight son de `services/media-worker`.
- ❌ No escribas otras claves de Redis que no sean `token:revoked:{jti}`, el `PUBLISH` de `REVOKED` (contrato v2 §5) y, para las salas live (ADR 0019), `room:{id}:closed`, el `PUBLISH` de `ROOM_CLOSED` y `room:{id}:kind`.
- ❌ No pongas datos personales en logs ni en eventos de analítica.
- ❌ No cambies los claims de los tokens sin actualizar también `services/sync-core/internal/auth` y [usuarios-e-identidad.md](../../docs/usuarios-e-identidad.md#4-esquemas-de-tokens).

## Modelo de Datos Involucrado
| Tabla / clave | Tipo | Descripción |
| :--- | :--- | :--- |
| `users` | PostgreSQL | `id`, `provider` (`firebase`), `provider_sub`, `email`, `display_name`, `avatar_url`, timestamps. Único `(provider, provider_sub)` (migración `0005`) |
| `rooms` | PostgreSQL | `id`, `host_id` → `users`, `title` (≤150), `status` (`active` · `deleted`, borrado lógico · `disabled`, sala live terminada, terminal; sin CHECK), `kind` (`watch`/`live`, varchar(10), por defecto `watch`, migración `0009`), `media_id`, `media_key`, timestamps |
| `invitations` | PostgreSQL | `id`, `code` (único, 12), `room_id`, `created_by`, `expires_at`, `revoked` |
| `room_bans` | PostgreSQL | `id`, `room_id`, `device_id` (nullable), `sub`, `nick`, `created_at`, `created_by`. Único `(room_id, device_id)` (migración `0007`). Nunca se exponen `device_id` ni `sub` |
| `guest_sessions` | PostgreSQL | `jti` (PK), `room_id`, `sub` (`guest:<uuid>`), `nick` (≤64), `joined_at`, `expires_at`, `revoked`, `device_id` (uuid nullable, migración `0007`) |
| `videos` | PostgreSQL | `id` (= `video_id`), `room_id`, `uploaded_by`, `storage_key` (`incoming/{id}/original.*` al reservar; el worker la cambia a `{id}/source.*` al publicar), `content_type`, `size_bytes`, `duration_ms`, `status` (`pending` → `processing` al confirmar, en identity-api → `ready`/`failed`, en media-worker), `renditions` (jsonb, `[]` por defecto: alturas publicadas por media-worker en `{id}/{h}p.mp4`, migración `0006`), `failure_reason` (varchar(40), nullable: código del motivo cuando `status = failed`, lo escribe media-worker; `unsupported_format` · `unreadable` · `invalid_duration` · `missing_file` · `processing_failed`; migración `0008`), `title` (≤255, nullable: `filename` sin extensión al reservar, migración `0007`) |
| `token:revoked:{jti}` | Redis String | Marca de revocación con `EXAT` = `exp` del token (la lee sync-core) |
| `media:uploads` | Redis Stream | `XADD MAXLEN ~ 10000 * video_id <id>` al confirmar una subida (lo consume media-worker, grupo `media-workers`). El tope evita que los eventos ya confirmados (`XACK`) se acumulen para siempre |
| `analytics:events` | Redis Stream | `XADD MAXLEN ~ 100000 *` de `user_login`, `room_created`, `room_closed` e `invitation_claimed` (lo consume analytics). Ver [Eventos de analítica](#eventos-de-analítica) |
| `audit:events` | Redis Stream | `XADD MAXLEN ~ 100000 *` de las acciones sensibles y de `access.denied` (lo consume audit-log, grupo `audit-workers`). Ver [Eventos de auditoría](#eventos-de-auditoría) |
| `room:{id}:sync` | Redis Pub/Sub | Se publica `REVOKED{jti}` y `ROOM_CLOSED` (`{"type":"ROOM_CLOSED","event_id","room_id","reason","occurred_at"}`, `reason` `host_ended`/`grace_expired`) |
| `room:{id}:closed` | Redis String | `1` sin TTL al deshabilitar la sala; sync/social/voice/stream la consultan en cada handshake (cierre `4010`) |
| `room:{id}:kind` | Redis String | `live` con `EX 86400` (como `room:{id}:stream:enabled`), al iniciar una sala live; voice-core la usa para el modo escenario |

ER completo y ciclos de vida en [usuarios-e-identidad.md](../../docs/usuarios-e-identidad.md#3-esquema-de-datos-postgresql).

## API
Prefijo `/api/v1`. Los errores siempre tienen la forma `{ "error": "<texto>" }`; los 400 de zod añaden `details`. Los 500 son siempre `{ "error": "Internal error" }`: el detalle se registra en el servidor y nunca llega al cliente.

| Método y ruta | Autorización | Descripción |
| :--- | :--- | :--- |
| `GET /healthz` | — | Estado del servicio |
| `GET /internal/auth/check` | Gateway | Verifica Firebase RS256 o tokens propios HS256, comprueba revocación y devuelve 204 con headers `X-User-*`; responde 401 si el token no es válido. **Audiencia por ruta** (ADR 0030, `X-Forwarded-Uri`): `/ws/sync` → `tint:sync`; `/ws/social` y `/api/v1/social/` → `tint:social`; `/ws/voice` y `/api/v1/voice/` → `tint:voice`; `/api/v1/stream/` → `tint:stream`; `/api/v1/rooms/{id}/kpis`, `…/reactions/heatmap`, `…/timeline` → `tint:analytics`; el resto de rutas → `JWT_AUDIENCE` (`tint:api`); un `/ws/*` desconocido → 401. **La ruta se normaliza como la enruta Caddy** antes de elegir (sin query, decodificada una vez, en minúsculas, barras repetidas fundidas y `.`/`..` resueltos): `/api/v1/%73ocial/...`, `/WS/SYNC`, `//ws/sync` o `/api/v1/rooms/../social/...` esperan la audiencia del servicio al que llegan. **Sin `X-Forwarded-Uri` (o vacía), con codificación mal formada o con `..` que salen de la raíz → 401** (falla cerrado). Un HS256 con otra audiencia o sin `exp` numérico → 401; la legada se acepta además solo si `JWT_LEGACY_AUDIENCE` tiene valor. El ID token de Firebase solo pasa hacia rutas `tint:api`. Handshakes `/ws/*`: token de `?token=`, solo HS256 con firma, `iss` y `aud` válidos y `exp` numérico presente; la caducidad y la revocación las cierra el servicio con `4003`/`4001` tras el upgrade |
| `POST /auth/verify` | Firebase | Verifica el token y crea o recupera el usuario |
| `POST /rooms` | Firebase | Crea sala (`title` 1–150) + invitación inicial **en una transacción** (`rooms.create.ts`): si la invitación falla no queda la sala |
| `POST /events/start` | Firebase | `{ title, kind? }` (`kind` `watch` por defecto o `live`; otro valor → 400). Orquesta en orden la creación de identidad y la inicialización de sync/social/analytics (`watch`) o **stream**/social/analytics (`live`, sin sync-core) y devuelve room (con `kind`), invitación y `sessions` (`{ sync, social, analytics }` en `watch`; `{ stream, social, analytics }` en `live`, **sin `sync`**). En `live`, al final escribe `room:{id}:kind=live` (TTL 24 h). Los fallos de dependencias (o de esa escritura) responden 503 y compensan lo ya iniciado (`DELETE …/internal/events/start/{id}` en orden inverso y borrado de la sala) |
| `GET /rooms` | Firebase | Salas no borradas del usuario (`active` y `disabled`, con `kind`), con su invitación vigente |
| `POST /rooms/:id/end` | Firebase + dueño | Termina una sala `live` → `200 { room_id, status: "disabled", reason: "host_ended", closed_at }`. En orden: `SET room:{id}:closed 1` → `PUBLISH ROOM_CLOSED` → `UPDATE status='disabled'` → `XADD room_closed` (mejor esfuerzo). Si falla uno de los tres primeros, **503** y la sala sigue `active` (el reintento repite todo). `409 NotLive` (sala `watch`: se borra con `DELETE`), `409 AlreadyDisabled` (la BD ya dice `disabled`), `410 Deleted`, 404, 403 |
| `POST /internal/rooms/:id/disable` | `X-Internal-Token` | Lo llama stream-core al vencer la gracia del host; sin ID token de Firebase. Cuerpo opcional `{ reason: "grace_expired" }` (otro → 400). Mismo cierre y respuestas que `/end` con `reason: "grace_expired"`. 401 con un token incorrecto (comparación en tiempo constante); **503 `{ error: "Service unavailable" }`** si `INTERNAL_API_SECRET` no está configurado o está vacío (falla cerrado, aunque la cabecera venga). Caddy no expone `/api/v1/internal/*` |
| `POST /rooms/:id/reactivate` | Firebase + dueño | Siempre `409 { error: "NotReactivable" }`: se crea un evento nuevo |
| `GET /rooms/:id` · `PATCH /rooms/:id` · `DELETE /rooms/:id` | Firebase + dueño | Detalle, renombrar (`{ title }` ≤ 150) y borrado lógico. El detalle responde 200 también con la sala `disabled`; renombrar responde `410 Disabled` (o `410 Deleted`). El borrado revoca las sesiones de invitado activas (`token:revoked:{jti}` + `REVOKED`); si Redis falla responde 503 y repetir el `DELETE` sobre la sala ya borrada re-publica las pendientes (410 cuando termina) |
| `GET /rooms/:id/invitations` | Firebase + dueño | Invitaciones de la sala con `link` (200 también con la sala `disabled`) |
| `POST /rooms/:id/invitations` | Firebase + dueño | Nueva invitación (`ttlHours` opcional, entero 1–720). `410 Deleted` / `410 Disabled` si la sala está borrada o terminada |
| `POST /invitations/:code/revoke` | Firebase + dueño | Cierra la invitación (no retira a quienes ya entraron). 404 si la invitación o su sala no existen, 403 si no es el dueño |
| `GET /invitations/:code` | — | `{ code, roomId, roomTitle, hostName, scheduledStartTime, expiresAt, roomKind }`. Consulta pública (AC1). 404 si no existe, expiró, está revocada o la sala está eliminada (AC2) |
| `POST /invitations/claim` | — | `{ code, nick, deviceId? }` → `{ token, roomId, nick, roomTitle, roomKind }` (`roomKind` `watch`/`live`: la web abre `/watch/:id` o `/live/:id`). `deviceId` es un UUID opcional del navegador que se guarda en `guest_sessions.device_id`. Errores: 400, 404, 409 (revocada), 410 (vencida, sala borrada `Deleted` o deshabilitada `Disabled`), **403 `{ error: "BANNED" }`** (dispositivo bloqueado en la sala; sin `deviceId` no se comprueba) |
| `POST /rooms/:id/tickets/:service` | Firebase + dueño **o** guest token de la sala | Ticket de un solo servicio (ADR 0030) → `200 { token, expires_at, audience }`, `aud = tint:<service>`, `exp = iat + SERVICE_TICKET_TTL_SECONDS`. Se despacha por el `alg` del Bearer: HS256 = invitado; otro = host. **Host** (guardas de `sync-ticket`): los cinco servicios, `jti` nuevo; con la sala `disabled` solo `social` (historial del chat) y `analytics`, el resto `410 Disabled`; `analytics` también con la sala borrada (como `analytics-ticket`). **Invitado** (guest token `tint:api` o legado, no revocado ni bloqueado): `sync`, `social`, `voice`, `stream`; el ticket conserva `sub`, `nick` y **`jti`** de la sesión (retirarlo revoca sus tickets) y su `exp` no supera el de la sesión. Errores: servicio desconocido `404`; invitado pidiendo `analytics` o de otra sala `403`; bloqueado `403 BANNED`; revocado `401`; no se pudo comprobar el bloqueo `503`; sala no activa `410` |
| `POST /rooms/:id/sync-ticket` | Firebase + dueño | **Transición (ADR 0030):** `aud` = `JWT_LEGACY_AUDIENCE` si tiene valor, si no `tint:sync`. Sync-ticket HS256 para `/ws/sync`. Con `requireReadableRoom`: también se emite con la sala `disabled` (no `deleted` → 410) para que el host lea el historial de chat en social-core (`GET /api/v1/social/rooms/{id}/chat`, HU-LIVE-09 AC3); los WS igual cierran con `4010`. `nick` = `displayName`, si no la parte local del email, si no `Host` (nunca el email completo) |
| `POST /rooms/:id/analytics-ticket` | Firebase + dueño | **Transición (ADR 0030):** `aud` = `JWT_LEGACY_AUDIENCE` si tiene valor, si no `tint:analytics`. `{ token, expiresAt }`: ticket de host HS256 (mismos claims y TTL que el sync-ticket, `generateHostTicket`) para la API de lectura de analytics. **Sin** `requireActiveRoom`: también se entrega para una sala borrada o deshabilitada, para ver sus KPIs |
| `POST /rooms/:id/media/uploads` | Firebase + dueño | `{ filename, contentType: video/*, sizeBytes }` → `{ videoId, uploadUrl, storageKey, expiresAt, headers }` (PUT firmado a MinIO; 413 si supera `MAX_UPLOAD_BYTES`, con cuerpo `{ error, maxUploadBytes }`). Antes de reservar borra las subidas `pending` de la sala abandonadas (creadas hace más de `UPLOAD_URL_TTL_SECONDS` + 1 h) y su objeto de `incoming/`; un fallo al limpiar no impide reservar |
| `DELETE /rooms/:id/media/uploads/:videoId` | Firebase + dueño | Cancela una subida interrumpida o abandonada: borra la fila `pending` (borrado condicional) y su objeto de `incoming/`. Idempotente: `204` también si la fila ya no existe o es de otra sala; `409 Upload already confirmed` si ya está `processing`/`ready`; `404` si el id no es uuid; 403, 410. Un fallo al borrar el objeto se registra y se responde `204` (lo recoge la limpieza al reservar) |
| `GET /uploads/limits` | Firebase | `{ maxUploadBytes }` (`MAX_UPLOAD_BYTES`): fuente de verdad del tamaño máximo; la web lo muestra y pre-valida el archivo, pero la decisión es del servidor |
| `POST /rooms/:id/media/uploads/:videoId/complete` | Firebase + dueño | HEAD del objeto (409 `Upload missing`; 413 con `{ error, maxUploadBytes }` y se borra si el tamaño real supera `sizeBytes` o `MAX_UPLOAD_BYTES`), `pending → processing` condicional, `XADD media:uploads` (503 si Redis falla, vuelve a `pending`) y asigna el vídeo → `{ mediaId, mediaKey, status }`. Idempotente: si ya no está en `pending` devuelve el estado actual sin re-encolar |
| `PUT /rooms/:id/media` | Firebase + dueño | `{ mediaKey }` (objeto que ya está en el bucket, `mediaId` nuevo) **o** `{ videoId }` (vídeo de su biblioteca: `mediaId = videoId`, `mediaKey = storage_key`; 404 si no lo subió él, no existe o no está `processing`/`ready`) → `{ mediaId, mediaKey }`. Enviar ambos es 400 |
| `GET /videos` | Firebase | Biblioteca: `{ videos: [{ id, title, durationMs, status, createdAt, previewUrl }] }`, los vídeos con `uploaded_by` = el host y `status` en `processing`/`ready` (subida confirmada), recientes primero. `previewUrl` firma `{id}/360p.mp4` si está `ready` con `360` en `renditions`; si no, `storage_key` |
| `PATCH /videos/:id` | Firebase + quien lo subió | `{ title }` (1–255) → `{ video }` con la forma de la biblioteca. 404 si no es suyo |
| `GET /rooms/:id/playback` | dueño **o** guest token de la sala | `{ mediaId, url, expiresAt, status, failureReason, ambilightUrl, qualities }` (`failureReason` solo con `status: 'failed'`: uno de los códigos de `videos.failure_reason`, o `null` si el worker no lo guardó o el código no se reconoce; o `null`s y `qualities: []`). `qualities: [{ id, label, url }]`: primero `{ id: 'source', label: 'Original' }` con la misma URL que `url`; si el vídeo está `ready`, después `720p` y `360p` (de mayor a menor, solo las de `videos.renditions`) firmadas sobre `{id}/{h}p.mp4` con el mismo TTL. Un vídeo `failed` → `qualities: []` |
| `GET /rooms/:id/guests` | Firebase + dueño | Invitados de la sala (sin `sub`) |
| `POST /rooms/:id/guests/:jti/revoke` | Firebase + dueño | Retira al invitado (idempotente) |
| `POST /rooms/:id/bans` | Firebase + dueño | `{ jti }` (panel) **o** `{ sub }` (chat) → `{ ban: { id, nick, createdAt } }`. Inserta un ban por cada `device_id` de las sesiones del invitado (o uno por `sub` si ninguna lo tiene, cliente viejo) y revoca todas sus sesiones vigentes (`token:revoked:{jti}` + `REVOKED`). Idempotente; 404 si el invitado no tiene sesiones en la sala; **503** si Redis falla (el ban ya quedó guardado, reintentar) |
| `GET /rooms/:id/bans` | Firebase + dueño | `{ bans: [{ id, nick, createdAt }] }`, recientes primero |
| `DELETE /rooms/:id/bans/:banId` | Firebase + dueño | Desbloquea → `{ success: true }`; 404 si no existe en la sala |

Middlewares: `requireAuthHost`, `requireRoomOwner` (no filtra por estado de la sala), `requireRoomGuest` (guest token `tint:api` o legado; deja `req.guest` y `req.guestSession`; su 403 publica `access.denied`), `requireRoomHostOrGuest` (decide según el `alg` del JWT), `requireActiveRoom` (404, `410 Deleted`/`410 Disabled` y `req.room`; falla cerrado ante cualquier `status` distinto de `active`), `requireReadableRoom` (como `requireActiveRoom` pero deja pasar `disabled`; el sync-ticket y los tickets del host), `requireInternalToken` (`X-Internal-Token`) y `validate(schema)`. Las rutas del Canal Sync y de medios y `GET /rooms/:id/playback` responden **410** si la sala tiene borrado lógico (`Deleted`) o está deshabilitada (`Disabled`).

### Eventos de analítica
`src/modules/analytics/analytics.events.ts` → `publishAnalyticsEvent(type, fields)`. Contrato en [contrato-eventos-analitica.md](../../docs/contrato-eventos-analitica.md).

| Ruta | `type` | Campos propios |
| :--- | :--- | :--- |
| `POST /auth/verify` | `user_login` | `method=google`, `user_id` (sin `room_id`) |
| `POST /rooms` | `room_created` | `room_id`, `user_id` |
| `DELETE /rooms/:id` | `room_closed` | `room_id`, `user_id`, `reason=deleted`. Solo el primer borrado exitoso: ni el reintento (sala ya borrada) ni el 503 emiten |
| `POST /rooms/:id/end` · `POST /internal/rooms/:id/disable` | `room_closed` | `room_id`, `reason=host_ended` (con `user_id`) o `reason=grace_expired` (**sin `user_id`**: lo pide stream-core, no un usuario; el campo se omite). Solo tras el `UPDATE` exitoso |
| `POST /invitations/claim` | `invitation_claimed` | `room_id`, `user_id` = `guest:<uuid>` del token emitido |

- Siempre se añaden `event_id` (UUID v4), `source=identity-api`, `occurred_at` y `received_at` (ISO UTC con ms); se omiten los campos `undefined`/`null`.
- `user_id` del host es `users.provider_sub` (uid de Firebase), **no** `users.id`. Nunca `email`, `displayName` ni `nick`.
- **Best-effort:** se llama con `void` después de responder; la promesa nunca rechaza (ni si `xadd` lanza) y el error solo se registra con el tipo del evento. Un fallo de Redis no cambia la respuesta.

### Eventos de auditoría
`src/modules/audit/audit.events.ts` → `auditHostAction(user, action, roomId)`, `auditDenied({ user?, roomId? })` y `publishAuditEvent(event)`. Contrato en [services/audit-log/AGENTS.md](../audit-log/AGENTS.md#contrato-del-stream-auditevents). Bitácora del Prototipo 3, escenario 5.

| Ruta o middleware | `action` | Cuándo |
| :--- | :--- | :--- |
| `POST /rooms` · `POST /events/start` | `room.create` | Tras crear la sala |
| `PATCH /rooms/:id` | `room.update` | Tras renombrar |
| `DELETE /rooms/:id` | `room.delete` | Solo el primer borrado exitoso (como `room_closed`) |
| `POST /rooms/:id/end` | `room.end` | Solo si la sala quedó `disabled` |
| `POST /internal/rooms/:id/disable` | `room.disable` | Igual; `actor_role=service` y **sin `actor_id`** (lo pide stream-core) |
| `POST /rooms/:id/invitations` | `invitation.create` | Tras crearla |
| `POST /invitations/:code/revoke` | `invitation.revoke` | Tras revocarla (el 403 publica `access.denied`) |
| `POST /rooms/:id/guests/:jti/revoke` | `guest.revoke` | Tras revocar |
| `POST /rooms/:id/bans` · `DELETE /rooms/:id/bans/:banId` | `ban.create` · `ban.delete` | Tras guardar o borrar el bloqueo |
| `requireAuthHost` (401) · `requireRoomOwner` (403) | `access.denied` | `outcome=denied`; el 401 va sin actor. El 500 de la BD no publica |
| `requireRoomGuest` (403, otra sala) · `POST /rooms/:id/tickets/:service` (403: invitado pidiendo `analytics` o bloqueado) | `access.denied` | `outcome=denied`, con `room_id` y **sin actor** (el `sub` del invitado nunca va a la bitácora) |
| `requireRoomGuest` (401: sin token, firma, `iss`, `aud`, `exp`, rol, claims o revocado) | `access.denied` | `outcome=denied`, con el `room_id` de la URL y **sin actor**. Además un log `warn` `guestAuth: token rechazado` (ver abajo) |
| `GET /internal/auth/check` (cada 401 propio con un token presentado) | `access.denied` | `outcome=denied`, **sin actor ni sala** (el token no está verificado). Todos los 401 dejan además un log `warn` `auth/check: token rechazado`; sin token (`missing_token`) o con uno que no es un JWT (`malformed`) solo hay log, para que un escaneo anónimo no inunde `audit:events`. Los 401 del ID token de Firebase los publica `requireAuthHost` |

- Campos: `event_id` (UUID v4), `action`, `outcome` (`ok`/`denied`), `occurred_at`, `source=identity-api`; opcionales `actor_id` = `users.provider_sub` (nunca `users.id`), `actor_role` (`host`/`service`) y `room_id` (**solo si es un UUID**: un id inventado en la URL no llega a la bitácora). Nunca email, nombre, nick, `sub` del invitado, `jti`, IP ni tokens.
- Si la acción no ocurre (400, 404, 409, 410, 503) no se publica nada.
- **Tokens rechazados (escenario 4):** `requireRoomGuest` y `auth/check` registran cada 401 con `warn` y los campos `reason` (`missing_token`, `malformed`, `wrong_algorithm`, `bad_signature`, `wrong_audience`, `wrong_issuer`, `expired`, `not_active`, `missing_exp`, `missing_sub`, `missing_claims`, `wrong_role`, `revoked`, `no_route_audience`, `host_token_not_allowed`, `invalid_token`), `expected_audience` y `route` (la ruta normalizada, **sin query**: en `/ws/*` la query lleva el token). Nunca el token ni sus claims (`src/modules/auth/ownToken.ts`, `rejectionReason`).
- **Best-effort**, igual que analítica: se llama con `void` después de responder; la promesa nunca rechaza y el error solo se registra con la acción. Un fallo de Redis no cambia la respuesta; el hueco se ve en la medición "hechas vs registradas".

## Reglas de Dominio
1. **Contratos compartidos:** los claims de los tokens, la clave `token:revoked:{jti}` y el payload `REVOKED` son contratos con sync-core. Cualquier cambio se coordina y se documenta.
2. **Falla cerrado:** si no se puede comprobar una revocación (BD o Redis caídos), responde 503; nunca aceptes el token por defecto.
3. **Tokens sin firma:** `alg: none` solo se acepta en modo Firebase Auth Emulator (`isAuthEmulatorEnabled`), y ese modo impide el arranque con `NODE_ENV=production` o un proyecto no `demo-*`. No añadas otro camino que acepte tokens sin verificar la firma.
4. **Secretos:** `JWT_SECRET` debe coincidir con el de sync-core. Nunca lo subas al repo; usa `.env` local. Sin un `JWT_SECRET` válido (≥ 32 bytes, no de ejemplo) el servicio no arranca.
5. **Migraciones:** todo cambio de `src/db/schema.ts` va acompañado de su migración generada con `npx drizzle-kit generate`, commiteada junto con `migrations/meta`.
6. **Dependencias inyectables:** Redis (`setRedisClient`), el firmado (`setMediaSigner`), el bucket (`setMediaStore`: `stat`/`remove`) y los repos se reemplazan por dobles en las pruebas. Las pruebas no dependen de Postgres, Redis ni MinIO reales.
7. **TDD:** prueba primero (supertest para rutas y mocks de repos). Cobertura mínima **85 %** (`vitest.config.ts`).
8. **Privacidad:** `GET /guests` y `GET /bans` nunca devuelven `sub` (ni `device_id`); no registres tokens ni emails en los logs.

## Variables de Entorno
| Variable | Por defecto | Descripción |
| :--- | :--- | :--- |
| `IDENTITY_API_PORT` | `8081` | Puerto HTTP |
| `DATABASE_URL` | `postgres://tint:tint@localhost:5432/tint` | PostgreSQL |
| `REDIS_URL` | `redis://localhost:6379` | Revocación, `media:uploads`, `analytics:events` y `audit:events` |
| `FIREBASE_PROJECT_ID` | — (**obligatoria**) | `iss`/`aud` de los ID tokens |
| `FIREBASE_AUTH_EMULATOR_HOST` | — (compose dev: `firebase-auth-emulator:9099`) | **Solo desarrollo.** Activa el modo emulador: acepta ID tokens `alg: none` (firma vacía) con `iss`/`aud`/`exp`/`sub` válidos. Falla cerrado: el proceso no arranca con `NODE_ENV=production` ni con un `FIREBASE_PROJECT_ID` sin prefijo `demo-` ([ADR 0024](../../docs/adr/0024-login-local-con-firebase-auth-emulator.md)) |
| `NODE_ENV` | `development` (imagen: `production`; compose dev: `development`) | `production` prohíbe el modo emulador |
| `JWT_SECRET` | — (**obligatorio**) | Igual en todos los servicios que verifican HS256. Genéralo con `openssl rand -hex 32`. **Falla rápido** en todo `NODE_ENV` (también en tests): el proceso no arranca (sale con código 1 y registra el motivo, nunca el valor) si tras `trim` está vacío, mide menos de 32 bytes o contiene `change-in-prod`, `change-me` o `changeme` (sin distinguir mayúsculas) |
| `JWT_ISSUER` | `tint-identity` | Igual en todos los servicios que verifican HS256 |
| `JWT_AUDIENCE` | `tint:api` | Audiencia propia de identity-api (REST y guest token). Cada servicio tiene la suya (ADR 0030). Vacía → no arranca |
| `JWT_LEGACY_AUDIENCE` | — (vacía = desactivada) | **Transición de ADR 0030** (`.env.example`: `tint:room`). Con valor, los verificadores la aceptan además de la propia y se emiten con ella el guest token, el sync-ticket y el analytics-ticket. Vacía: falla cerrado |
| `GUEST_TOKEN_TTL_HOURS` | `4` | Vida del guest token. Entero positivo, máximo `24` (fuera de rango → no arranca) |
| `INVITATION_DEFAULT_TTL_HOURS` | `24` | Vida de una invitación |
| `SYNC_TICKET_TTL_SECONDS` | `600` | Vida del sync-ticket y del analytics-ticket. Máximo `3600` (fuera de rango → no arranca) |
| `SERVICE_TICKET_TTL_SECONDS` | `600` | Vida de los tickets de `POST /rooms/:id/tickets/:service` (el del invitado nunca supera su sesión). Máximo `3600` (fuera de rango → no arranca) |
| `MINIO_ENDPOINT` / `MINIO_PUBLIC_ENDPOINT` | `http://localhost:9000` / = endpoint | El público es el host que ve el navegador (va dentro de la firma SigV4) |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` / `MINIO_REGION` | `tintadmin` / `tintadmin123` / `tint-media` / `us-east-1` | Firmado |
| `PLAYBACK_URL_TTL_SECONDS` | `3600` | Vida de la URL firmada de reproducción |
| `UPLOAD_URL_TTL_SECONDS` | `900` | Vida de la URL PUT de subida |
| `MAX_UPLOAD_BYTES` | `2147483648` | Tamaño máximo de un vídeo (2 GiB) |
| `SYNC_CORE_URL` / `SOCIAL_CORE_URL` / `ANALYTICS_URL` | `http://localhost:8083` / `http://localhost:8082` / `http://localhost:8084` | Upstreams internos para `POST /events/start`; cada llamada tiene deadline de 5 s |
| `STREAM_CORE_URL` | `http://localhost:8086` (compose: `http://stream-core:8086`) | Upstream de `POST /events/start` para salas `live` |
| `INTERNAL_API_SECRET` | — (compose: `dev-internal-secret-change-in-prod`) | Secreto de `X-Internal-Token` para `/api/v1/internal/rooms/*` (el mismo que usa stream-core). Sin él esas rutas responden 503 |
| `LOG_LEVEL` | `info` | Nivel mínimo de log (`debug`, `info`, `warn`, `error`). Logs JSON a stdout (ADR 0021). |

## Comandos
```bash
npm ci                          # sin --legacy-peer-deps
npm run dev                     # :8081 con recarga
npm run typecheck
npx vitest run --coverage       # umbral 85 %
npx drizzle-kit generate        # nueva migración tras cambiar schema.ts
npx drizzle-kit migrate         # aplica migrations/ en DATABASE_URL

# Flujo completo contra docker compose (PostgreSQL, Redis, MinIO, sync-core);
# con WAIT_WORKER=1 espera además a que media-worker deje el vídeo en ready.
npm run test:integration
```

`tests/integration/data-stores.int.test.ts` comprueba los almacenes con la infraestructura real: la sala se guarda con su dueño y su invitación, la transacción revierte, las migraciones se pueden aplicar dos veces (en una base temporal), una marca de Redis caduca, el cliente de Redis se reconecta tras un corte y MinIO deniega el objeto privado sin firma válida.
