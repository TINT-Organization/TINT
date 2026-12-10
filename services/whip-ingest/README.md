# whip-ingest — publicar en TINT desde OBS (Interoperabilidad, ADR 0039)

Recibe la transmisión de un cliente **WHIP estándar** (OBS Studio, ffmpeg, GStreamer) y la entrega a stream-core en el perfil que usa TINT. Los espectadores no cambian nada: siguen viendo por WHEP desde la web o Android.

```
OBS ──WHIP H.264+Opus──► nginx ─► Caddy (forward_auth tint:stream) ─► MediaMTX ──RTSP loopback──► GStreamer
                                                                          │ hook /auth                │ H.264 → VP8, 1 capa
                                                                          └─► stream-core (ice-servers) └──WHIP vídeo + audio──► stream-core ──WHEP──► espectadores
```

| Pieza | Qué hace |
| :--- | :--- |
| **MediaMTX 1.22.1** | Recibe el WHIP de OBS en `:8889` (solo por el gateway) y los medios por `8189/udp`. Expone la transmisión por RTSP **solo en loopback**. RTMP, HLS, SRT, la API y las métricas están apagados. |
| **Hook de autorización** (`src/whip_ingest`) | `authMethod: http` de MediaMTX, en `127.0.0.1:9000`. Decide quién publica y quién lee (abajo). También sirve `/healthz`. |
| **Adaptador** (`bin/publish.sh`) | `runOnReady` de MediaMTX: GStreamer lee la sala por RTSP, decodifica H.264, codifica VP8 de una capa y publica dos sesiones WHIP en stream-core (vídeo y `?kind=audio`) con el **mismo ticket del host**. |

## Publicar desde OBS
1. En TINT, el host crea una sala **en vivo** y pide su ticket de transmisión (`POST /api/v1/rooms/{id}/tickets/stream`). Dura 10 minutos y solo hace falta al **arrancar**.
2. En OBS: **Ajustes → Emisión → Servicio: WHIP**
   - **Servidor:** `https://<host>/api/v1/stream/ingest/<id-de-la-sala>/whip`
   - **Token Bearer:** el ticket del paso 1.
3. **Iniciar transmisión.** La sala pasa a `live` y los espectadores la ven en `/live/<id>`.

## Quién puede qué
| Petición a MediaMTX | Regla |
| :--- | :--- |
| `publish` por `webrtc` | Sala válida (`[A-Za-z0-9_-]{1,64}`); ticket con `role=host` y `room_id` de esa sala; stream-core lo acepta en `GET /api/v1/stream/rooms/{sala}/ice-servers` (firma, emisor, audiencia `tint:stream`, caducidad y sala con transmisión habilitada). |
| `read` por `rtsp` | Solo desde loopback: el adaptador del propio contenedor. |
| Todo lo demás | Se niega (falla cerrado). Si stream-core no responde, también se niega. |

El hook **no tiene `JWT_SECRET`**: la firma la valida stream-core (mínimo privilegio, ADR 0030). Antes, el gateway ya exigió un ticket `tint:stream` con `forward_auth`, porque la ruta cuelga de `/api/v1/stream/`. Cada decisión queda en el log JSON (`service: whip-ingest`, `allowed`, `reason`).

## Pruebas
```bash
cd services/whip-ingest
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=src --cov-fail-under=85
```

## Límites conocidos
- Transcodificar cuesta ~75 % de un núcleo por transmisión 720p30 (medido el 2026-12-09).
- Una sola capa: los espectadores no reciben simulcast desde OBS.
- `whipsink` está marcado como obsoleto en gst-plugins-rs; su reemplazo, `whipclientsink`, no está empaquetado todavía.
- Si OBS se reconecta después de que el ticket caducó (10 min), hay que pedir uno nuevo.
