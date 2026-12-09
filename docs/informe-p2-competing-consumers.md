# Informe P2 — Competing Consumers en media-worker (antes y proyección del después)

| Campo | Valor |
| :--- | :--- |
| **Patrón** | P2 Competing Consumers (propuesto): N consumidores del grupo `media-workers` sobre `media:uploads`, con reclamo de huérfanos (`XAUTOCLAIM`) |
| **Métrica pedida** | Tiempo para procesar un lote de 10 vídeos con 1 vs 3 workers |
| **Fecha** | 2026-12-09, rama `dev-juan` (desde `develop` `6a8ae6d`) |
| **Máquina** | Un portátil: 4 núcleos, 13 GiB, Docker 29.9.2; todo corre en el mismo host |
| **Datos** | [metricas-p2-competing-consumers.csv](metricas-p2-competing-consumers.csv) (una fila por corrida) |
| **Banco** | `bench/competing_consumers.py`, `bench/compose.competing.yml`, `bench/k6/competing-users.js`, `bench/summarize_cc.py` |
| **Estado** | Medición, informe e **implementación** de 2 réplicas con un evento por lectura ([ADR 0033](adr/0033-competing-consumers-en-media-worker.md)); resultado "después" medido en la sección 4.6 |

## 1. Resumen ejecutivo

1. **Hoy, 3 workers no aceleran el lote.** El código ya tiene grupo, `XACK`, reintentos y `XAUTOCLAIM`, pero `XREADGROUP` pide `COUNT=10`. El primer worker que queda libre se lleva el resto del lote. Resultado: reparto 8/1/1 y el mismo tiempo (139,7 s con 1 worker, 146,4 s con 3; mediana de 3 corridas).
2. **Con el patrón bien aplicado (`COUNT=1`) el reparto es justo** (5/5, 4/3/3…), pero en esta máquina el lote de 10 vídeos 1080p solo mejora un **16 %**: 135,3 s con 1 worker, 116,3 s con 2 y 117,0 s con 3. **Speedup 1,16× con 3 workers, no 3×.**
   - La causa es la CPU: un solo FFmpeg/libx264 ya usa los 4 núcleos (host al 96 %).
   - Más workers solo reparten la misma CPU: el tiempo por vídeo pasa de 13 s (N=1) a 35 s (N=3) y 69 s (N=6).
   - El ajuste USL da σ = 0,72: el trabajo es casi todo contención.
3. **Knee:**
   - Vídeos que se re-codifican: **N = 2**. De ahí en adelante, más workers no ganan nada.
   - Vídeos que solo se re-empaquetan (remux, I/O): speedup de 1,59× con 2 workers y 1,98× con 4. El techo teórico de la USL está en N = 5. El knee por eficiencia también es N = 2, y N = 4 es el último N que aún gana más de un 10 %.
4. **Con ~500 usuarios concurrentes en el mismo host, cualquier worker sale caro.**
   - Sin workers, identity-api responde con p95 de 43 ms a 485 req/s.
   - Con 1 worker transcodificando, el p95 sube a 1,19 s (×27) y el throughput baja a 320 req/s.
   - Con 2 workers el p95 llega a 4,5 s, con 3 a 7,3 s y con 6 a 15,5 s.
   - Mientras tanto, la latencia p95 de los vídeos solo baja de 123 s (N=1) a 99 s (N=2) y 95 s (N=3).
   - **Por los vídeos, más workers dejan de compensar en N = 2. Por los usuarios, ya en N = 1 si comparten host.**
5. **El reclamo de huérfanos funciona, pero el umbral es delicado.**
   - Con `claim_idle` de 30 s, el vídeo de un worker muerto se retomó en 66 s. Con el valor actual (15 min) serían ~15-16 min.
   - Pero 30 s es menos que el tiempo de servicio bajo contención (~31-35 s). Los workers sanos se robaron vídeos en curso: 3 reejecuciones, 2 de ellas con FFmpeg completo desperdiciado.
   - Bajar el umbral exige un latido por mensaje (S3).

**Conclusión:** en una máquina de 4 núcleos compartida con el resto de TINT, el patrón aporta **reparto justo, tolerancia a fallos y recuperación**, pero **casi nada de rendimiento**. Para ganar throughput hacen falta núcleos aislados para los workers (S2 o un nodo aparte). Lo correcto es implementar el patrón (S1+S3+S4) y fijar N y el presupuesto de CPU según el hardware de destino.

## 2. Qué hay hoy en el código

| Pieza | Dónde | Estado |
| :--- | :--- | :--- |
| Grupo `media-workers`, `XREADGROUP`, `XACK` tras procesar | `services/media-worker/src/media_worker/consumer.py` | ✅ |
| Reintentos con `attempt` (máx. 3) y `failed` al agotar | `consumer.py` (`_failed`), `jobs.py` (`mark_exhausted`) | ✅ |
| Pendientes propios al arrancar (`recover_pending`) | `consumer.py` | ✅ |
| Huérfanos de otros consumidores (`XAUTOCLAIM`) | `consumer.py` (`claim_stale`), `CLAIM_IDLE_MS` = 15 min, barrido cada 60 s | ✅ pero fijo |
| Idempotencia ante duplicados | `jobs.py` (`handle_upload` descarta un `ready` ya publicado; claves deterministas en el bucket) | ✅ |
| Cuántos mensajes lee cada `XREADGROUP` | `DEFAULT_COUNT = 10`, sin variable de entorno | ❌ **impide competir** (H1) |
| Réplicas en Compose | `docker-compose.yml`: `container_name: tint-media-worker`, `MEDIA_WORKER_CONSUMER: media-worker-1` | ❌ una sola réplica (H2) |
| Nombre de consumidor al escalar | `__main__.py` (`TriggerSettings`): hostname si falta la variable | ⚠️ con `--scale`, cada recreación deja un consumidor fantasma (H3) |
| Límite de CPU / hilos de FFmpeg | `normalize.py`, `renditions.py` (`libx264 -preset veryfast` sin `-threads`), Compose sin `cpus` | ⚠️ cada proceso usa todo el host (H5, H6) |
| Profundidad de cola / lag en la salud | `health.py` (solo latido) | ❌ (H7) |

## 3. Método

- **Aislamiento.** El proyecto de Compose `tintcc` tiene volúmenes propios, puertos solo en `127.0.0.1` y secretos sintéticos (`bench/results/cc/secrets.env`, ignorado por git). No toca el stack de desarrollo. Corre PostgreSQL 16, Redis 7, MinIO e identity-api (imagen `p4`), con el esquema real que crea `identity-migrate`.
- **Workers.** Son N contenedores `cc-worker-{i}` con la imagen real construida desde `services/media-worker`, con 1 GiB cada uno y sin límite de CPU (como hoy). Arrancan con un envoltorio que llama al `main()` real y solo cambia dos cosas:
  - `count`: 10 = código actual, 1 = patrón.
  - `claim_idle_ms`: el umbral de reclamo.
  - Además registra en Redis el inicio, el fin y el consumidor de cada vídeo. **No hay cambios de código en el servicio.**
- **Vídeos** (sintéticos, deterministas, `bench/results/cc/videos/`):
  - `reencode`: 20 s, 1080p30, MPEG-4 Part 2 + AAC. Se re-codifica a H.264, se extrae el Ambilight y se generan 720p y 360p. Es el caso caro, ligado a la CPU.
  - `remux`: 20 s, 360p H.264 + AAC ya normalizado. Se re-empaqueta con `-c copy` y no lleva calidades. Es el caso barato, ligado a la E/S.
- **Lote.** Se siembran 10 filas en `videos` y 10 originales en `incoming/`. Se espera a que los N consumidores estén registrados en el grupo, se hacen 10 `XADD` en ráfaga y se sondea `videos.status`.
  - Makespan: del primer `XADD` al último `ready`.
  - Speedup S(N) = T(1)/T(N); eficiencia = S(N)/N.
  - Se hicieron 3 repeticiones y se reporta la mediana.
- **Knee.**
  - Lote: el último N con ganancia marginal ≥ 10 % y eficiencia ≥ 0,5 (en la línea de `find_knee` del Lab 6).
  - Se ajusta además la Ley Universal de Escalabilidad, S(N) = N / (1 + σ(N−1) + κN(N−1)). σ mide la contención (CPU compartida) y κ la coherencia (coordinación).
- **~500 usuarios.**
  - k6 (`grafana/k6:2.4.0`, red del host) sube 500 VUs que abren la invitación de una sala (`GET /api/v1/invitations/:code`, 3 lecturas en PostgreSQL, lo que hace cada invitado al entrar) con `sleep(1)`. Son ~485 req/s.
  - Durante 150 s llegan 20 subidas con llegadas de Poisson a 8 por minuto.
  - El modelo: 500 usuarios en salas de ~10 personas son ~50 hosts. Si una fracción sube vídeo al empezar el evento, son unas 8 subidas por minuto en el pico.
- **Recuperación.** Con 3 workers y `claim_idle` de 30 s (barrido cada 10 s), a mitad del lote se mata `cc-worker-1` mientras procesa un vídeo:
  - `docker kill`: no vuelve.
  - `docker restart -t 0`: vuelve con el mismo nombre.
- **Recursos.** CPU del host desde `/proc/stat` y `docker stats` de los workers, cada ~1 s.

Reproducir:

```bash
python3 -m venv /tmp/cc && /tmp/cc/bin/pip install boto3==1.35.99 'psycopg[binary]==3.2.13' redis==5.2.1
# vídeos: ver los comandos ffmpeg de la sección 3 (testsrc2 + sine) en bench/results/cc/videos/
docker build -t tintcc-media-worker:bench services/media-worker
/tmp/cc/bin/python bench/competing_consumers.py up
/tmp/cc/bin/python bench/competing_consumers.py batch --prueba M1-M2-actual --workers 1,3 --count 10 --reps 3
/tmp/cc/bin/python bench/competing_consumers.py batch --prueba M3-patron --workers 1,2,3,4,6 --count 1 --reps 3
/tmp/cc/bin/python bench/competing_consumers.py batch --prueba M4-remux --workers 1,2,3,4,6 --count 1 --profile remux --reps 3
/tmp/cc/bin/python bench/competing_consumers.py users --workers 0,1,2,3,4,6 --vus 500 --rate 8 --lote 20 --window 150
/tmp/cc/bin/python bench/competing_consumers.py recovery --n 3 --claim-idle-ms 30000 --claim-interval-s 10
python3 bench/summarize_cc.py
/tmp/cc/bin/python bench/competing_consumers.py down
```

## 4. Resultados

### 4.1 La métrica pedida: lote de 10 con 1 vs 3 workers

| Variante | 1 worker | 3 workers | Speedup | Reparto con 3 |
| :--- | --: | --: | --: | :--- |
| **Antes:** código actual (`COUNT=10`) | 139,7 s | 146,4 s | **0,95×** | 8 / 1 / 1 |
| **Después (proyección):** patrón (`COUNT=1`) | 135,3 s | 117,0 s | **1,16×** | 3 / 4 / 3 |
| Después, vídeos baratos (remux) | 6,05 s | 3,55 s | **1,70×** | 4 / 3 / 3 |

### 4.2 Curva y knee: re-codificación (M3)

| N | Makespan p50 (s) | Rango (s) | Vídeos/min | Tiempo por vídeo p50 (s) | Speedup | Eficiencia | Ganancia marginal | CPU host | CPU workers |
| --: | --: | --: | --: | --: | --: | --: | --: | --: | --: |
| 1 | 135,33 | 126,3-155,5 | 4,43 | 13,3 | 1,00 | 1,00 | — | 95,6 % | 291 % |
| **2 ← knee** | 116,30 | 113,4-130,6 | 5,16 | 23,1 | 1,16 | 0,58 | +16,4 % | 99,2 % | 325 % |
| 3 | 117,03 | 112,9-133,2 | 5,13 | 34,5 | 1,16 | 0,39 | −0,6 % | 99,2 % | 327 % |
| 4 | 113,89 | 111,4-126,1 | 5,27 | 45,0 | 1,19 | 0,30 | +2,8 % | 99,9 % | 337 % |
| 6 | 114,63 | 112,7-122,2 | 5,23 | 68,8 | 1,18 | 0,20 | −0,6 % | 100 % | 341 % |

USL: σ = 0,724, κ = 0,016, con el pico teórico en N = 4 (S = 1,19). Memoria de unos 500 MiB por worker en todos los niveles: 6 workers son ~3 GiB.

```mermaid
xychart-beta
    title "Speedup del lote de 10 vs N workers (COUNT=1)"
    x-axis "workers" [1, 2, 3, 4, 6]
    y-axis "speedup" 0 --> 6
    line "ideal" [1, 2, 3, 4, 6]
    line "remux (I/O)" [1.00, 1.59, 1.70, 1.98, 1.94]
    line "re-codificación (CPU)" [1.00, 1.16, 1.16, 1.19, 1.18]
```

**Lectura.**
- El throughput del sistema (vídeos/min) casi no cambia: 4,4 con 1 worker, ~5,2 con 2 o más.
- Más workers no crean CPU: solo la reparten. Cada vídeo tarda más (13 s → 69 s) y todos terminan juntos al final; con 1 worker los primeros salen antes.
- El 16 % que se gana de 1 a 2 workers viene de llenar huecos que un solo FFmpeg no usa:
  - la descarga y la subida a MinIO;
  - ffprobe;
  - el Ambilight y las calidades, que se ejecutan en serie y no paralelizan igual de bien.

### 4.3 Curva y knee: remux (M4)

| N | Makespan p50 (s) | Vídeos/min | Speedup | Eficiencia | Ganancia marginal | CPU host |
| --: | --: | --: | --: | --: | --: | --: |
| 1 | 6,05 | 99 | 1,00 | 1,00 | — | 56,7 % |
| **2 ← knee** | 3,80 | 158 | 1,59 | 0,80 | +59,2 % | 77,0 % |
| 3 | 3,55 | 169 | 1,70 | 0,57 | +7,0 % | 91,6 % |
| 4 | 3,05 | 197 | 1,98 | 0,50 | +16,4 % | 95,7 % |
| 6 | 3,12 | 193 | 1,94 | 0,32 | −2,2 % | 99,9 % |

USL: σ = 0,253, κ = 0,027, con el pico en N = 5.

**El knee depende del tipo de vídeo.** Si la mayoría de las subidas ya llega en H.264 de baja resolución, escalar a 3-4 workers sí compensa. Si llegan en 1080p o con otro códec, no.

### 4.4 ~500 usuarios: cuándo deja de compensar (M5 / M7)

| N | Espera en cola p95 (s) | Latencia vídeo p50 (s) | Latencia vídeo p95 (s) | Usuarios p50 (ms) | Usuarios p95 (ms) | Usuarios p99 (ms) | req/s servidas | CPU host |
| --: | --: | --: | --: | --: | --: | --: | --: | --: |
| 0 (sin workers) | — | — | — | 4,6 | **43,5** | 97,7 | 485 | 50,4 % |
| 1 | 110,3 | 86,8 | 123,0 | 510,0 | 1 188 | 1 376 | 320 | 94,6 % |
| **2** | 75,2 | 66,3 | **98,6** | 2 107,6 | 4 499 | 5 282 | 167 | 97,4 % |
| 3 | 62,9 | 67,4 | 95,3 | 2 772,2 | 7 324 | 8 786 | 125 | 97,7 % |
| 4 | 54,7 | 72,0 | 101,3 | 2 797,3 | 8 827 | 9 255 | 107 | 97,7 % |
| 6 | 39,5 | 71,9 | 104,4 | 39,4 | 15 533 | 16 724 | 91 | 97,8 % |

Hubo una sola corrida por nivel y 0 % de errores HTTP en todas: las peticiones no fallan, se encolan.

**Lectura.**
- **Para los vídeos**, la latencia p95 mejora un 20 % de N=1 a N=2, un 3 % de N=2 a N=3 y empeora de N=4 en adelante. La espera en cola sí baja siempre (110 s → 39 s), pero lo que se ahorra en espera se paga en tiempo de servicio. **Deja de compensar en N = 2.**
- **Para los usuarios**, un worker en el mismo host multiplica el p95 de identity-api por 27. Cada worker adicional lo multiplica otra vez por 1,5-4. Con 500 usuarios, el host ya va al 50 % sin workers (identity-api, PostgreSQL y el propio k6). FFmpeg se come el resto.
- El p50 de 39 ms con N=6 es un artefacto de cola bimodal: unas peticiones pasan y otras esperan más de 15 s. Por eso hay que mirar p95 y p99.
- **Implicación:** en un host compartido, el patrón solo es aceptable con **un presupuesto de CPU explícito para los workers** (`cpus` por réplica y `-threads`/`nice` en FFmpeg) o con los workers **en otro nodo**. Sin eso, escalar media-worker degrada el login, las invitaciones y los tickets de toda la plataforma. identity-api ya era el cuello del Lab 6 (ADR 0032).

### 4.5 Recuperación de huérfanos (M6)

| Caso | `claim_idle` | Cómo se recuperó | Vídeo huérfano listo tras el fallo | Reejecuciones | Makespan |
| :--- | --: | :--- | --: | --: | --: |
| Worker muere y no vuelve | 30 s | `XAUTOCLAIM` de otro worker | **65,8 s** | 0 | 114,3 s |
| Worker reinicia con el mismo nombre | 30 s | `recover_pending` propio | 36,7 s | **3** (2 con FFmpeg completo) | 136,9 s |
| Worker muere con el valor actual | 15 min | `XAUTOCLAIM` | ~15-16 min (900 s + barrido de 60 s; calculado, no corrido) | — | — |

**Por qué hubo reejecuciones.**
- Con 3 workers en 4 núcleos, cada vídeo tarda ~31-35 s, más que el `claim_idle` de 30 s. El barrido de un worker sano reclamó vídeos que otro worker sano aún procesaba (por ejemplo, `cc-worker-3` → `cc-worker-2` en `eb341100`).
- El pipeline es idempotente y no hubo corrupción ni vídeos `failed`, pero sí CPU desperdiciada, justo en la máquina que ya está saturada.
- **Un umbral de reclamo corto sin latido por mensaje es peor que uno largo.**

### 4.6 Después: código nuevo con 2 réplicas (M8)

Implementado en esta rama ([ADR 0033](adr/0033-competing-consumers-en-media-worker.md)):
- `DEFAULT_COUNT = 1`, configurable con `MEDIA_WORKER_COUNT`;
- 2 réplicas en Compose (`MEDIA_WORKER_REPLICAS`);
- limpieza de consumidores fantasma al arrancar.

Mismo banco, imagen construida con el código nuevo, lote de 10 vídeos de re-codificación, 3 repeticiones:

| Configuración | Makespan p50 (s) | Rango (s) | Reparto | CPU host |
| :--- | --: | --: | :--- | --: |
| Antes en producción: 1 réplica, `COUNT=10` (M1) | 139,7 | 139,0-151,8 | 10 | 96,2 % |
| Código nuevo, 1 réplica (M8) | 145,2 | 143,5-151,3 | 10 | 96,5 % |
| **Código nuevo, 2 réplicas (M8, configuración por defecto)** | **125,5** | 118,9-128,2 | **5 / 5 en las 3 corridas** | 99,2 % |

- **Mismo código, 1 → 2 réplicas:** −13,6 % (speedup 1,16×). Coincide con la proyección M3 (+16 %).
- **Frente a la configuración anterior (1 réplica, M1):** −10,1 %.
- La diferencia entre las dos corridas de 1 réplica (139,7 s y 145,2 s) está dentro de la dispersión del portátil (±15 %, sección 9).
- **Contenedores reales con Compose:** se levantaron las 2 réplicas `healthy` en un proyecto aislado. Aparecieron 2 consumidores distintos en `XINFO CONSUMERS`, 6 eventos se repartieron 3/3 y no quedó ningún pendiente.

Lo que **no** cambia con esta implementación:
- La interferencia con identity-api en el mismo host (sección 4.4). Pendiente: S2 o un host aparte.
- El umbral de reclamo de 15 min. Pendiente: S3.

## 5. Cómo afecta agregar componentes al sistema

| Componente | Efecto medido o esperado de N workers |
| :--- | :--- |
| CPU del host | Es el recurso que se agota (σ = 0,72). Cada worker añade un FFmpeg que pide todos los núcleos. |
| Memoria | ~500 MiB por worker al re-codificar 1080p (88 MiB con remux). El tope de 1 GiB por réplica de ADR 0032 alcanza, pero 6 réplicas reservan hasta 6 GiB. |
| identity-api / PostgreSQL (usuarios) | Con 500 usuarios: p95 ×27 con 1 worker y ×100-350 con 2-6 (sección 4.4). Es el impacto más grave. |
| Redis | Despreciable: un `XREADGROUP` bloqueante por worker, un `XACK` por vídeo y un `XAUTOCLAIM` por barrido. |
| PostgreSQL (conexiones) | Una conexión por worker, en autocommit. Sin riesgo hasta decenas de workers. |
| MinIO | En remux, la descarga y la subida dominan el tiempo; ahí el knee se mueve a N = 4. Con más workers, MinIO y el disco serían el siguiente cuello. |
| Operación | N contenedores para vigilar, N nombres de consumidor en el grupo y consumidores fantasma si los nombres cambian. |

## 6. Soluciones posibles

| # | Solución | Qué resuelve | Coste | Trade-off |
| :-- | :-- | :-- | :-- | :-- |
| **S1** | `MEDIA_WORKER_COUNT` (default 1), `MEDIA_WORKER_CLAIM_IDLE_MS` y réplicas en Compose sin `container_name`, con nombre de consumidor estable | H1, H2. Reparto justo, verificado (5/5, 4/3/3) | Bajo: una variable, el compose y pruebas TDD | COUNT=1 añade un viaje a Redis por vídeo, despreciable frente a segundos de FFmpeg. Sin S2 no hay ganancia de throughput en CPU. |
| **S2** | Presupuesto de CPU: `deploy.resources.limits.cpus` por réplica y `-threads` (o `nice`) de FFmpeg por variable | H5, H6. Protege a identity-api; vuelve predecible el knee | Bajo-medio | Un vídeo suelto tarda más; el lote y la plataforma ganan. Contradice ADR 0032, que no puso límites de CPU para no alterar el banco: hace falta un ADR nuevo. |
| **S3** | Latido por mensaje: mientras FFmpeg corre, `XCLAIM <id> … JUSTID` sobre el propio mensaje cada X s; con eso, `claim_idle` de 60-120 s | H4 y los robos medidos en 4.5 | Medio: un hilo y pruebas de concurrencia | Recuperación en ~1-2 min en lugar de 16, sin duplicados. Más complejidad. |
| **S4** | Limpieza de consumidores: al arrancar, `XINFO CONSUMERS` + `XGROUP DELCONSUMER` de los que tengan 0 pendientes e idle alto | H3 | Bajo | Nunca borrar uno con pendientes: se perderían. |
| **S5** | Métricas de cola: `lag`, `pending` y `XLEN` del grupo en `/healthz` o en un `/metrics` aparte, y una regla de escalado documentada | H7 | Bajo-medio | `/healthz` es un contrato compartido (ADR 0021): mejor un endpoint aparte. El autoescalado real queda fuera de Compose. |
| **S6** | Separar calidades: publicar `source.mp4` y encolar 720p/360p como mensajes aparte | El vídeo queda reproducible antes; las calidades compiten como trabajos pequeños | Medio: cambia el flujo y el contrato `media:uploads` | Más mensajes y estados intermedios; toca identity-api y la web (las calidades llegan después). |
| **S7** | Nodo o host aparte para media-worker (perfil de despliegue) | Elimina la interferencia de 4.4 | Infra | Es la única forma de que N > 2 compense de verdad para vídeos que se re-codifican. |
| ✗ | Concurrencia dentro de un solo proceso (pool) | — | — | Descartada: pierde el aislamiento ante fallos y la conmutación (mismo argumento que `cluster` en ADR 0032). |

**Recomendación.**
- Un PR de media-worker con **S1 + S3 + S4** y el ADR 0033.
- Un PR de infra con **S2**: réplicas, `cpus` y `MEDIA_WORKER_REPLICAS=2` por defecto, que es el knee medido.
- **S5** en otro PR, y **S6/S7** según las preguntas de la sección 8.
- Después, repetir este banco con el código nuevo (los mismos comandos) para cerrar el "después" con datos reales.

## 7. Backlog por implementar (si se aprueba)

1. **media-worker (TDD, cobertura ≥ 85 %):**
   - `TriggerSettings` lee `MEDIA_WORKER_COUNT`, `MEDIA_WORKER_CLAIM_IDLE_MS` y `MEDIA_WORKER_CLAIM_INTERVAL_S`, con validación y defaults 1 / 300 000 / 60.
   - Pruebas de que 2 consumidores con `COUNT=1` se reparten un lote (fakes o Redis real).
2. **S3:** un hilo de latido por mensaje en curso (`XCLAIM … JUSTID`) que se detiene al hacer `XACK` o al fallar. Pruebas de que un mensaje con latido no es reclamado y de que uno sin latido sí.
3. **S4:** limpieza de consumidores al arrancar, con pruebas de que no borra los que tienen pendientes.
4. **FFmpeg:** `-threads` configurable (`MEDIA_WORKER_FFMPEG_THREADS`, vacío = automático) en `normalize.py` y `renditions.py`.
5. **Compose (infra):**
   - quitar `container_name`;
   - `deploy.replicas: ${MEDIA_WORKER_REPLICAS:-2}` y `deploy.resources.limits.cpus`;
   - consumidor estable por réplica: servicios explícitos o `{{.Task.Slot}}`, según lo que se decida;
   - documentar en `.env.example`.
6. **Docs:** ADR 0033 (Competing Consumers + presupuesto de CPU), `services/media-worker/AGENTS.md`, `docs/dominio-reproduccion.md` §6.7, `docs/arquitectura.md` (vista de despliegue).
7. **Banco:** volver a correr `bench/competing_consumers.py` sin el envoltorio (con las variables nuevas) y añadir las filas "después" al CSV. Opcional: un smoke en CI con 2 vídeos remux y 2 workers.

## 8. Preguntas para decidir

**Objetivo y hardware**
1. ¿En qué máquina va a correr producción y cuántos núcleos tiene? Con 4 núcleos compartidos, el patrón no da throughput (σ = 0,72).
2. ¿La métrica oficial es el makespan del lote de 10 o la latencia p95 desde la subida hasta `ready`? Con 500 usuarios cuentan historias distintas.
3. ¿Cuál es el SLA aceptable para que un vídeo quede `ready`: 1, 2 o 5 minutos?
4. ¿Qué mezcla de vídeos es realista: duración, resolución y porcentaje que ya llega en H.264? El knee pasa de N=2 a N=4 según la mezcla.
5. ¿Es realista el modelo de 500 usuarios con ~8 subidas por minuto en el pico, o los hosts suben el vídeo antes del evento?

**Aislamiento y recursos**

6. ¿Se aceptan límites de CPU por réplica (S2) aunque cambien la comparación con el banco del ADR 0032?
7. ¿Qué parte de la CPU del host se le da a media-worker? Por ejemplo, 2 de 4 núcleos para que identity-api conserve un p95 < 100 ms con 500 usuarios.
8. ¿Se contempla un nodo aparte para media-worker (S7) en el despliegue final?
9. ¿Se prioriza la latencia de los usuarios sobre la de los vídeos cuando compiten? Si sí: `nice` / `cpu_shares` menores para los workers.

**Semántica del patrón**

10. ¿Qué tiempo de recuperación tras la caída de un worker es aceptable? Hoy son 15-16 min.
11. ¿Se acepta reprocesar un vídeo de vez en cuando (CPU desperdiciada, sin corrupción) o se implementa el latido por mensaje (S3)?
12. ¿`COUNT` fijo en 1 o configurable? Con vídeos muy cortos, un `COUNT` mayor reduce viajes a Redis, pero rompe el reparto.
13. ¿Hace falta prioridad, por ejemplo para las salas con evento próximo? Eso implica un segundo stream o un grupo por prioridad.
14. ¿Las calidades 720p/360p deben ir como trabajos aparte (S6) para que el vídeo sea reproducible antes?

**Operación**

15. ¿Réplicas con `deploy.replicas` (nombre con `{{.Task.Slot}}`) o servicios explícitos `media-worker-1..N` (nombres estables y logs claros)?
16. ¿Las métricas de cola (S5) van en `/healthz` (contrato ADR 0021, compartido) o en un endpoint nuevo?
17. ¿Cuántas réplicas por defecto en desarrollo: 1 (como hoy, más ligero) o 2 (el knee medido)?
18. ¿Se quiere una alarma o regla de escalado por lag, por ejemplo réplicas = ceil(lag / 5) con un tope por CPU?

**Proceso**

19. ¿Un PR por dominio (media-worker, luego infra/compose, luego docs y ADR) y en qué orden de merge hacia `develop`?
20. ¿Se repite el banco "después" con 3 repeticiones también para el escenario de 500 usuarios (hoy hay 1 por nivel)?
21. ¿El banco entra en CI como smoke o queda solo local?

## 9. Limitaciones

- **Todo en un host.** k6 (500 VUs), las bases, identity-api y los workers comparten 4 núcleos. Sin workers, el host ya va al 50 %; parte de esa carga es del generador. En producción, con el generador fuera, la interferencia sería algo menor, pero el patrón de la curva es el mismo.
- **El "después" es una proyección.** El código del worker se usó tal cual, con un envoltorio que cambia `count` y `claim_idle_ms`. Equivale a S1 sin S2, S3 ni S4.
- **Repeticiones.** El escenario de 500 usuarios y la recuperación tienen 1 corrida por nivel; los lotes tienen 3.
- **Dispersión.** Entre corridas hay hasta ±15 % (por ejemplo, N=1 da entre 126 y 156 s), por el ruido térmico y del portátil. Las diferencias de menos del 5 % entre N ≥ 2 no son significativas.
- **El caso de 15 min de `claim_idle` no se corrió:** está calculado.
- **Vídeos sintéticos** de 20 s: un vídeo real de 2 h escala el tiempo de servicio, pero no cambia σ.
