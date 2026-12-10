# ADR 0039 — Interoperabilidad: publicar desde OBS con un adaptador WHIP y una capa sin simulcast

| Campo | Valor |
| :--- | :--- |
| **Estado** | Propuesta |
| **Fecha** | 2026-12-09 (PR #218, stream-core; rama `feat/interop-whip-adapter`, whip-ingest) |
| **Dominios afectados** | `services/stream-core`, `services/whip-ingest`, `gateway/Caddyfile`, `docker-compose.yml` |

## Contexto
El Prototipo 4 pide un escenario de interoperabilidad. stream-core señaliza con WHIP/WHEP (RFC 9725), y el ADR 0018 lo eligió justamente porque *"deja abierta la puerta a OBS"*. Sin embargo, stream-core solo acepta el perfil de WHIP que publica la web de TINT, y un cliente WHIP estándar no puede publicar.

Prueba del 2026-12-09 sobre `develop` (`6a8ae6d`) con **ffmpeg 8.1** en modo WHIP, que manda lo mismo que OBS (H.264 + Opus en una sola oferta, sin simulcast ni DataChannel). Para ver cada barrera se quitó una a la vez:

| Oferta | Respuesta de stream-core |
| :--- | :--- |
| Audio + vídeo H.264, tal cual | `400 INVALID_SDP`: una sola sección `m=video` y ninguna de audio |
| Solo vídeo H.264 | `400 INVALID_SDP`: el vídeo debe ofrecer VP8 |
| Solo vídeo VP8 sin `rid` | `400 INVALID_SDP`: debe publicarse con simulcast |
| Solo audio Opus en `?kind=audio` | `201` |

El audio ya era interoperable. El vídeo choca con tres reglas: audio y vídeo en una sola sesión, el códec y el simulcast. OBS no codifica VP8 por WHIP (solo H.264, AV1 o HEVC), y el reenvío del SFU depende de VP8: detecta keyframes y reescribe PictureID/TL0PICIDX (ADR 0018).

## Decisión
**Patrón Adapter (Protocol Gateway)** delante de stream-core, con la táctica de interoperabilidad *Tailor Interface* (y *Orchestrate*: el adaptador abre y coordina dos sesiones).

```mermaid
flowchart LR
    OBS["OBS / cliente WHIP externo"] -- "WHIP H.264 + Opus (1 oferta)<br/>/api/v1/stream/ingest/{sala}/whip" --> GW["nginx → Caddy<br/>forward_auth tint:stream"]
    GW --> MTX["whip-ingest: MediaMTX"]
    MTX -- "hook /auth" --> HK["hook (Python)"]
    HK -- "GET ice-servers con el ticket" --> SC
    MTX -- "RTSP loopback" --> AD["whip-ingest: GStreamer<br/>H.264 → VP8"]
    AD -- "WHIP vídeo VP8, 1 capa" --> SC["stream-core"]
    AD -- "WHIP audio Opus (?kind=audio)" --> SC
    SC -- "WHEP" --> V["Espectadores (sin cambios)"]
```

1. **stream-core acepta WHIP de vídeo de una sola capa** (este cambio):
   - Sin `a=rid` la oferta es de una capa; con `a=rid` sigue el simulcast de 1 a 3 capas y exige la extensión `rtp-stream-id` (`src/http/request_decision.cpp`).
   - El DataChannel del host es **opcional** (como mucho uno). Sin él, el host externo no recibe `stream_state`, `host_stats` ni `scene`. El DataChannel del **viewer** sigue siendo obligatorio.
   - `SimulcastDemux` sin rids toma el primer SSRC de vídeo como la capa 0 y descarta los demás, por ejemplo RTX (`src/sfu/layers.cpp`). El selector de capas y el reescritor no cambian: el viewer recibe la única capa que hay.
2. **Servicio `whip-ingest`** (`services/whip-ingest`): un contenedor con MediaMTX 1.22.1, un hook de autorización en Python y GStreamer.
   - **Entrada:** OBS publica en `https://<host>/api/v1/stream/ingest/{sala}/whip` con el ticket de transmisión del host como *Bearer*. Caddy quita el prefijo hacia MediaMTX (`:8889`) y reescribe el `Location` para que el `DELETE` de OBS vuelva por el gateway. Los medios entran por `8189/udp`, y MediaMTX solo anuncia `STREAM_PUBLIC_IP`.
   - **Autorización en dos capas (S4):** como la ruta está bajo `/api/v1/stream/`, `forward_auth` ya exige un ticket `tint:stream`. Después, el hook (`authMethod: http`, solo en loopback) exige `role=host` y `room_id` igual a la sala, y le pide a stream-core que valide el ticket con `GET /api/v1/stream/rooms/{sala}/ice-servers`. El hook **no tiene `JWT_SECRET`**. Lectura: solo RTSP desde loopback (el adaptador); nadie ve la transmisión por MediaMTX. Todo lo demás se niega, y si stream-core no responde también.
   - **Adaptador:** `runOnReady` lanza GStreamer (`bin/publish.sh`): RTSP → `avdec_h264` → `vp8enc` → dos `whipsink` hacia stream-core (vídeo y `?kind=audio`) con el **mismo ticket**. El adaptador no emite credenciales.
   - **Red:** solo `app` (S3); entra por el borde (S2). stream-core anuncia `STREAM_PUBLIC_IP`, que desde otro contenedor no es alcanzable, pero sus verificaciones ICE sí llegan al candidato del adaptador en `app`, y el par se arma como *peer-reflexive*, sin tocar stream-core.

## Verificación (2026-12-09)
**Prueba con `make up` (TINT completo):** login del host con el emulador → `POST /events/start` (`kind: live`) → `POST /rooms/{id}/tickets/stream` → ffmpeg 8.1 en modo WHIP (H.264 + Opus, el mismo perfil que OBS) a `https://localhost/api/v1/stream/ingest/{sala}/whip` → una invitada entra por el enlace de invitación a `/live/{id}` en Chromium y ve la sala **EN VIVO** con el vídeo de 1280×720 reproduciéndose.

| Rechazo por el gateway | Respuesta | Quién lo frena |
| :--- | :--- | :--- |
| Sin ticket | 401 | `forward_auth` |
| Ticket `tint:social` del host | 401 | `forward_auth` (audiencia) |
| ID token de Firebase del host | 401 | `forward_auth` (audiencia) |
| Ticket `tint:stream` de una invitada | 401 | hook: "solo el host puede transmitir" |
| Ruta fuera del patrón | 404 | gateway |

| CPU y memoria con TINT completo (720p30, 3 muestras) | Valor |
| :--- | :--- |
| whip-ingest | 82–97 % de un núcleo; 155 MiB |
| stream-core | ~5 %; 11 MiB |
| gateway y nginx | < 4 % |

**Prueba aislada (fuera de Compose):** ffmpeg → MediaMTX → adaptador → stream-core con este cambio → espectador WHEP en Chromium:

| Medida | Resultado |
| :--- | :--- |
| WHEP del espectador | `201`; por DataChannel llegan `stream_state: live` y `viewer_count: 1` |
| Tiempo al primer cuadro | 548 ms desde el POST WHEP |
| Sesiones del adaptador | vídeo y audio con `201` y `Location` |
| CPU (720p30) | adaptador ~75 % de un núcleo; stream-core ~5 %; MediaMTX ~4 % |

`make test-stream`: 319/319 pruebas, cobertura de líneas 90 %. `services/whip-ingest`: 38 pruebas, cobertura 99 %. `gateway/tests`: 268 pruebas estáticas.

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Que stream-core acepte H.264 y lo reenvíe sin transcodificar | Exige detectar keyframes de H.264, reescribir sin VP8, aceptar dos pistas en una sesión del host y ofrecer H.264 por WHEP. Es el camino más eficiente a largo plazo, pero toca el núcleo del SFU y su camino probado en el navegador a cinco días de la entrega. |
| Solo hacer opcionales el DataChannel y el simulcast, sin adaptador | OBS sigue fuera por el códec: no hay VP8 en su salida WHIP. |
| Que el adaptador publique simulcast VP8 | Tres codificaciones triplican la CPU del adaptador, y `whipsink` no negocia `rid`. Una capa basta para el escenario. |

## Consecuencias
**Positivas**
- Cualquier cliente WHIP estándar (OBS, ffmpeg, GStreamer, vMix) publica en una sala sin cambiar su código ni el de los espectadores.
- stream-core sigue sin transcodificar y sin casos especiales por cliente: la traducción vive en un componente aparte que se puede escalar o quitar.

**Negativas**
- Transcodificar cuesta CPU (75–97 % de un núcleo por transmisión 720p30) y agrega latencia. El contenedor tiene un tope de 1 GiB.
- Una pieza más en la topología: otro puerto UDP publicado (`8189`) y otra imagen, basada en Arch porque `whipsink` no está empaquetado en Debian ni en Alpine.
- Un host sin simulcast no adapta la calidad a cada espectador: todos reciben la única capa.
- Un host sin DataChannel no ve `host_stats` ni los avisos de estado.

**Riesgos**
- `whipsink` está marcado como obsoleto en gst-plugins-rs. Su reemplazo, `whipclientsink`, no está empaquetado en Arch ni en Debian.
- Si un cliente sin simulcast manda RTX antes que el vídeo, el demux tomaría el SSRC equivocado. En la prueba no pasó, porque el primer paquete es de medios.

## Referencias
- Código: `services/stream-core/src/http/request_decision.cpp`, `services/stream-core/src/sfu/layers.cpp`, `services/whip-ingest/`, `gateway/Caddyfile` (`@whip_ingest`)
- Uso con OBS: [`services/whip-ingest/README.md`](../../services/whip-ingest/README.md)
- Documentos: [`docs/dominio-transmision.md`](../dominio-transmision.md) §3, [ADR 0018](0018-stream-core-sfu-cpp-con-libdatachannel.md), [ADR 0030](0030-tickets-por-servicio-minimo-privilegio.md)
