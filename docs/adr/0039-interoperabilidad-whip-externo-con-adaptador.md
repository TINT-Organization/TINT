# ADR 0039 — Interoperabilidad: publicar desde OBS con un adaptador WHIP y una capa sin simulcast

| Campo | Valor |
| :--- | :--- |
| **Estado** | Propuesta |
| **Fecha** | 2026-12-09 (rama `feat/interop-whip-obs`) |
| **Dominios afectados** | `services/stream-core`, infra (adaptador WHIP, pendiente de integrar en Compose) |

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
    OBS["OBS / cliente WHIP externo"] -- "WHIP H.264 + Opus (1 oferta)" --> MTX["MediaMTX (ingesta WHIP)"]
    MTX -- "RTSP" --> AD["whip-adapter (GStreamer)<br/>H.264 → VP8"]
    AD -- "WHIP vídeo VP8, 1 capa" --> SC["stream-core"]
    AD -- "WHIP audio Opus (?kind=audio)" --> SC
    SC -- "WHEP" --> V["Espectadores (sin cambios)"]
```

1. **stream-core acepta WHIP de vídeo de una sola capa** (este cambio):
   - Sin `a=rid` la oferta es de una capa; con `a=rid` sigue el simulcast de 1 a 3 capas y exige la extensión `rtp-stream-id` (`src/http/request_decision.cpp`).
   - El DataChannel del host es **opcional** (como mucho uno). Sin él, el host externo no recibe `stream_state`, `host_stats` ni `scene`. El DataChannel del **viewer** sigue siendo obligatorio.
   - `SimulcastDemux` sin rids toma el primer SSRC de vídeo como la capa 0 y descarta los demás, por ejemplo RTX (`src/sfu/layers.cpp`). El selector de capas y el reescritor no cambian: el viewer recibe la única capa que hay.
2. **Adaptador** (pendiente de integrar): MediaMTX recibe el WHIP de OBS; un pipeline de GStreamer lee por RTSP, decodifica H.264, codifica VP8 (`vp8enc deadline=1`) y publica dos sesiones WHIP hacia stream-core con el **mismo token de host**. El adaptador no emite tokens (S4, ADR 0030). Debe quedar detrás del borde (S2, ADR 0031) y en la red `app` (S3, ADR 0027).

## Verificación (prueba, 2026-12-09)
ffmpeg → MediaMTX → adaptador → stream-core con este cambio → espectador WHEP en Chromium:

| Medida | Resultado |
| :--- | :--- |
| WHEP del espectador | `201`; por DataChannel llegan `stream_state: live` y `viewer_count: 1` |
| Tiempo al primer cuadro | 548 ms desde el POST WHEP |
| Sesiones del adaptador | vídeo y audio con `201` y `Location` |
| CPU (720p30) | adaptador ~75 % de un núcleo; stream-core ~5 %; MediaMTX ~4 % |

`make test-stream`: 319/319 pruebas, cobertura de líneas 90 %.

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
- Transcodificar cuesta CPU (~75 % de un núcleo por transmisión 720p30) y agrega latencia.
- Un host sin simulcast no adapta la calidad a cada espectador: todos reciben la única capa.
- Un host sin DataChannel no ve `host_stats` ni los avisos de estado.

**Riesgos**
- `whipsink` está marcado como obsoleto en gst-plugins-rs. Su reemplazo, `whipclientsink`, no está empaquetado en Arch ni en Debian.
- Si un cliente sin simulcast manda RTX antes que el vídeo, el demux tomaría el SSRC equivocado. En la prueba no pasó, porque el primer paquete es de medios.

## Referencias
- Código: `services/stream-core/src/http/request_decision.cpp`, `services/stream-core/src/sfu/layers.cpp`
- Documentos: [`docs/dominio-transmision.md`](../dominio-transmision.md) §3, [ADR 0018](0018-stream-core-sfu-cpp-con-libdatachannel.md), [ADR 0030](0030-tickets-por-servicio-minimo-privilegio.md)
