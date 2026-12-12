# ADR 0037 — Alta disponibilidad de Redis con Sentinel (patrón Cluster, R3 escenario 3)

| Campo | Valor |
| :--- | :--- |
| **Estado** | Aceptada (2026-12-12) |
| **Fecha** | 2026-12-12 |
| **Dominios afectados** | Infraestructura (`docker-compose.sentinel.yml`, `bench/failover.py`, `bench/k6/sync_failover.js`), sync-core, identity-api, audit-log, analytics, media-worker (cliente Redis en modo Sentinel) |

## Contexto
Redis es un punto único de fallo para el estado compartido de TINT: el Reloj Maestro del Canal Sync (`room:{id}:sync_state`), el Pub/Sub entre réplicas, la presencia, la revocación de tokens y los streams de analítica/auditoría viven ahí. Una sola instancia de `redis` significa que, si el contenedor cae, todas las salas en vivo dejan de sincronizarse y los nuevos handshakes fallan. El escenario 3 de Reliability (Prototipo 3) pide tolerar la caída del almacén compartido con una táctica de disponibilidad.

## Decisión
**Redundancia activa con conmutación por error** del estado compartido, aplicando el **patrón Cluster** vía **Redis Sentinel** (no un replica set de MongoDB: el estado caliente es Redis).

1. **Topología opt-in por overlay** (`docker-compose.sentinel.yml`): un `docker compose up -d` normal sigue levantando una sola instancia de `redis`, **sin cambio de contrato**. Para la conmutación se levanta con el overlay:

   ```
   docker compose -f docker-compose.yml -f docker-compose.sentinel.yml up -d
   ```

   Añade una réplica de solo lectura (`redis-replica`) y 3 Sentinels (`redis-sentinel-1/2/3`, quórum 2) en la red interna `data` (ADR 0027). Ningún contenedor nuevo publica puertos.

2. **El cliente Redis se construye en un solo punto por servicio.** Con `REDIS_SENTINEL_ADDRS` (+ `REDIS_MASTER_NAME`) el servicio descubre el primario por los Sentinels y conmuta; sin ellas sigue en una sola instancia. Falla cerrado si hay Sentinels pero falta el nombre del primario. Conmutan los servicios con cliente ya adaptado: **sync-core, identity-api, audit-log, analytics y media-worker**. social-core, voice-core y stream-core siguen conectados directo a `redis` (ver *Pendiente*).

3. **Sentinel vigila el primario por IP, no por hostname.** Con `resolve-hostnames yes` y `docker kill` del primario, re-resolver `redis` falla, el Sentinel se bloquea y entra en **TILT** → no conmuta (reproducido). Monitoreando por IP (se resuelve `redis` una sola vez al arrancar) conmuta limpio; la IP del contenedor es alcanzable dentro de `data`. `down-after-milliseconds 5000`, `failover-timeout 10000`, `parallel-syncs 1`.

## Verificación (infra real, misma máquina, 2026-12-12)
Promoción medida a mano: `docker kill` del primario → réplica promovida en **~7 s** (down-after 5 s + elección ~2 s), sin TILT; al reiniciar, el viejo primario vuelve como réplica (self-heal).

Prueba de falla en vivo bajo carga del Canal Sync (`bench/k6/sync_failover.js` + `bench/failover.py --target sync-redis`): 50 conexiones a una sala que reconectan al cerrarse (como el navegador); a los +15 s se mata el contenedor que Sentinel reporta como primario. La recuperación se mide por el HEARTBEAT que el servidor emite cada segundo (su hueco = ventana sin servicio). 3 corridas, topología limpia por corrida:

| Corrida | Salas vivas al final | Hueco de servicio (s) |
| :--- | :--- | :--- |
| 1 | 50/50 | 63 |
| 2 | 50/50 | 63 |
| 3 | 50/50 | 64 |
| **Mediana (mín–máx)** | **50/50** | **63 (63–64)** |

**Lectura:** las salas sobreviven a la conmutación (las 50 reconectan y siguen sincronizadas), pero con el `FailoverClient` por defecto había un hueco de ~63 s en el que sync-core no completaba el handshake de las reconexiones: la comprobación `EXISTS room:{id}:closed` del handshake daba `context deadline exceeded` (`duration_ms: 2000`, el `ioTimeout`), 835 veces en una ventana de 60 s. go-redis aprende el nuevo primario por `+switch-master` razonablemente rápido, pero con DialTimeout 5 s y sin reintentos útiles cada comando contra una conexión muerta del pool esperaba el timeout, y bajo 50 reconexiones en bucle se acumulaba.

**Corrección aplicada** (commit `perf(sync-core)`, con su gate de Go): afinar `FailoverOptions` solo en modo Sentinel —`DialTimeout 500 ms`, `MaxRetries 3`, backoff 20–200 ms—. Cada intento fallido se resuelve rápido y se reintenta contra el primario nuevo; no afecta la operación normal (fuera de un fallo de conexión no hay redial ni reintento en el camino caliente). **Efecto medido (3 corridas):**

| | Antes (FailoverClient por defecto) | Después (afinado) |
| :--- | :--- | :--- |
| Hueco de servicio | 63 s (63–64) | ~2 s |
| `context deadline exceeded` | 589 (ventana 28–60 s) | 2 (ventana ~2 s) |
| HEARTBEAT | con hueco | sin interrupción (4500/4500) |
| Salas vivas al final | 50/50 | 50/50 |

El residual de ~2 s es el tiempo en que go-redis procesa `+switch-master`.

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Dejar Redis como instancia única | No tolera la caída del estado compartido; es justo lo que pide cubrir el escenario. |
| Redis Cluster (sharding) | TINT no necesita repartir claves entre nodos; Sentinel da conmutación sin re-sharding ni cambios de cliente mayores. |
| Replica set de MongoDB | MongoDB solo guarda metadatos del chat (ADR 0025); el estado caliente que se pierde al caer es Redis. |
| Monitorear el primario por hostname | Entra en TILT al no poder re-resolver `redis` tras el kill (reproducido). |
| Overlay siempre activo (no opt-in) | Cambiaría el arranque por defecto y el contrato; se deja opt-in para medir y no afectar el flujo normal. |

## Consecuencias
**Positivas**
- La caída del primario de Redis ya no tumba las salas: Sentinel promueve la réplica (~7 s) y las conexiones reconectan (50/50 medido).
- El cambio es opt-in y sin cambio de contrato: el arranque por defecto no se altera.
- La prueba de falla queda automatizada y repetible (`bench/`), con lógica pura cubierta por pruebas.

**Negativas / pendiente**
- **Residual de ~2 s** mientras go-redis procesa `+switch-master`: unos pocos comandos aún dan timeout. Aceptable frente a los ~63 s originales.
- **C++ diferido con motivo:** voice-core y stream-core usan hiredis crudo sin descubrimiento por Sentinel; en el overlay siguen directo a `redis` y no conmutan. La métrica de R3 se mide por sync-core (Go), así que no bloquea.
- Tres Sentinels y una réplica más de consumo de memoria cuando el overlay está activo.

## Referencias
- Código: `docker-compose.sentinel.yml`, `services/*/…/redisclient` (cliente en modo Sentinel), `bench/failover.py`, `bench/k6/sync_failover.js`, `gateway/tests/test_s4_matrix.py` (lógica pura del resumen).
- Resultados: `bench/results/r3/` (git-ignored: `failover-{1,2,3}.json`, `RESUMEN.md`).
- ADR 0003 (Redis Pub/Sub), 0027 (segmentación de red), 0032 (resiliencia de identity-api); Bass, Clements, Kazman, tácticas de disponibilidad (*Recover from faults*: active redundancy, failover del estado compartido).
