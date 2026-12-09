# ADR 0033 — Competing Consumers en media-worker: 2 réplicas y un evento por lectura

| Campo | Valor |
| :--- | :--- |
| **Estado** | Aceptada |
| **Fecha** | 2026-12-09 (rama `dev-juan`) |
| **Dominios afectados** | `services/media-worker`, infra (`docker-compose.yml`, `.env.example`, `scripts/observability_smoke.py`, `scripts/e2e/run.sh`) |

## Contexto
El patrón P2 Competing Consumers propone escalar media-worker a N consumidores del grupo `media-workers` de `media:uploads`, con reclamo de huérfanos (`XAUTOCLAIM`). El banco del 2026-12-09 ([informe](../informe-p2-competing-consumers.md), [CSV](../metricas-p2-competing-consumers.csv), `bench/competing_consumers.py`) midió, en un host de 4 núcleos y con un lote de 10 vídeos 1080p:

- **El patrón estaba a medias.** Ya había grupo, `XACK`, reintentos y `XAUTOCLAIM`. Faltaban dos cosas:
  - `XREADGROUP` pedía `COUNT 10`: con 3 workers, el primero libre se llevaba el resto del lote (reparto 8/1/1) y el lote tardaba **más** que con 1 (146 s frente a 140 s).
  - Compose fijaba `container_name: tint-media-worker` y `MEDIA_WORKER_CONSUMER: media-worker-1`, así que no se podía escalar.
- **Con un evento por lectura el reparto es justo** (5/5, 4/3/3). Con 2 workers el lote baja de 135 s a 116 s (+16 %). A partir de 3 no hay más ganancia: un solo FFmpeg ya usa ~2,9 de los 4 núcleos (USL: σ = 0,72). Con vídeos que solo se re-empaquetan el speedup llega a 1,98× con 4 workers.
- **El knee en este host es N = 2.** Con ~500 usuarios en el mismo host, cada worker extra multiplica el p95 de identity-api (43 ms sin workers, 1,2 s con 1 y 4,5 s con 2). Un despliegue con más núcleos o con los workers aislados sube el knee (proyección en el informe).

## Decisión
1. **Un evento por lectura.** `consumer.DEFAULT_COUNT = 1`, configurable con `MEDIA_WORKER_COUNT` (entero ≥ 1; un valor inválido es `ConfigError` y el proceso sale con 2).
2. **Réplicas en Compose.** `media-worker` pasa a `deploy.replicas: ${MEDIA_WORKER_REPLICAS:-2}`, sin `container_name` y sin `MEDIA_WORKER_CONSUMER` fijo. Cada réplica se registra en el grupo con su hostname, que se mantiene en un reinicio, así `recover_pending` recupera sus propios pendientes. Es el mismo patrón que identity-api en [ADR 0032](0032-resiliencia-replicas-y-salud.md).
3. **Limpieza de consumidores fantasma.** Al arrancar, `StreamConsumer.prune_consumers` borra con `XGROUP DELCONSUMER` los consumidores ajenos que cumplen las dos condiciones:
   - **0 pendientes**: nunca se borra uno con pendientes, porque se perderían;
   - **inactivos ≥ `claim_idle_ms`** (15 min).

   Con réplicas, cada contenedor recreado entra con un nombre nuevo. Es best-effort: un error solo se registra.
4. **Sin cambios** en el umbral de reclamo (15 min), en los hilos de FFmpeg ni en los límites de CPU.
   - El banco mostró que un `claim_idle` de 30 s, menor que el tiempo por vídeo bajo contención, hace que los workers sanos se roben vídeos en curso.
   - Bajarlo exige antes un latido por mensaje (pendiente).

```mermaid
flowchart LR
    ID["identity-api"] -- "XADD media:uploads" --> RS[("Redis Stream<br/>grupo media-workers")]
    RS -- "XREADGROUP COUNT 1" --> W1["media-worker réplica 1"]
    RS -- "XREADGROUP COUNT 1" --> W2["media-worker réplica 2"]
    W1 -. "XAUTOCLAIM huérfanos (15 min)" .-> RS
    W2 -. "XAUTOCLAIM huérfanos (15 min)" .-> RS
```

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Escalar sin cambiar `COUNT` | Medido: 3 workers con `COUNT 10` tardan más que 1 (0,95×). |
| Servicios explícitos `media-worker-1..N` con nombres fijos | Nombres de consumidor estables incluso al recrear, pero duplica el bloque de Compose y obliga a tocar pruebas de red, persistencia, observabilidad y CI por cada réplica. Los fantasmas se resuelven con `prune_consumers`. |
| Nombre de consumidor por DNS inverso de la réplica | Verificado: dentro del contenedor la IP propia resuelve al hostname (ID del contenedor), no a `<proyecto>-media-worker-N`. |
| Pool de procesos dentro de un contenedor | Pierde el aislamiento ante fallos y la conmutación (mismo argumento que `cluster` en ADR 0032). |
| 3 o más réplicas por defecto | En 4 núcleos no ganan nada (+0 %) y degradan a identity-api. Se suben con `MEDIA_WORKER_REPLICAS` en hosts más grandes. |

## Consecuencias
**Positivas**
- **Lote de 10 vídeos.** Medido antes del cambio: 135 s con 1 réplica y 116 s con 2, con COUNT=1 forzado por el banco (+16 %). Con este código (M8, 3 corridas): 145,2 s con 1 réplica y **125,5 s con 2** (−13,6 %), reparto 5/5 en todas.
- **Tolerancia a fallos.** Si una réplica cae, la otra sigue consumiendo y reclama sus huérfanos.
- **Más rendimiento solo con más hardware.** `MEDIA_WORKER_REPLICAS` permite subir N en hosts con más núcleos sin tocar código.

**Negativas**
- Las réplicas ya no se llaman `tint-media-worker`: los scripts usan `docker compose ps -q media-worker`.
- Dos FFmpeg compiten por la CPU con el resto de servicios del mismo host. Con 500 usuarios, el p95 de identity-api empeora mientras se transcodifica: medido 4,5 s con 2 workers frente a 1,2 s con 1.

**Riesgos**
- Sin límites de CPU por réplica, un pico de subidas puede degradar el login y los tickets. Mitigación prevista (pendiente): `deploy.resources.limits.cpus` y `-threads` de FFmpeg, o workers en otro host.
- Si se recrea una réplica a mitad de un vídeo, ese vídeo espera hasta 15 min al reclamo. Pendiente: un latido por mensaje (`XCLAIM … JUSTID`) para bajar el umbral sin robos.

## Referencias
- Código: `services/media-worker/src/media_worker/consumer.py`, `services/media-worker/src/media_worker/__main__.py`, `docker-compose.yml`
- Documentos: [informe P2](../informe-p2-competing-consumers.md) (también en PDF), [métricas](../metricas-p2-competing-consumers.csv), [ADR 0009](0009-procesamiento-asincrono-con-redis-streams.md), [ADR 0032](0032-resiliencia-replicas-y-salud.md)
- Banco: `bench/competing_consumers.py`, `bench/compose.competing.yml`, `bench/k6/competing-users.js`, `bench/summarize_cc.py`
