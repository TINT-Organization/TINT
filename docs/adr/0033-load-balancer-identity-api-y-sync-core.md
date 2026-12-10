# ADR 0033 — Load Balancer sobre réplicas de identity-api y sync-core

| Campo | Valor |
| :--- | :--- |
| **Estado** | Aceptada (2026-12-10) |
| **Fecha** | 2026-12-10 |
| **Dominios afectados** | Infraestructura (`docker-compose.yml`, `gateway/Caddyfile`, `.env.example`), sync-core |

## Contexto
El Prototipo 4 pide un escenario de rendimiento (patrón *Load Balancer*). El [ADR 0032](0032-resiliencia-replicas-y-salud.md) ya puso a **identity-api** con réplicas y a Caddy repartiéndolas con el snippet `(identity_upstream)`, porque el Laboratorio 6 lo midió como el cuello de botella. Faltaba el otro servicio con estado compartido que puede saturarse bajo carga: **sync-core**.

sync-core mantiene miles de conexiones WebSocket `/ws/sync` de larga vida y ya está preparado para N réplicas: el reloj maestro, la idempotencia, la presencia y la difusión de comandos viven en Redis (estado maestro + Pub/Sub entre réplicas, [ADR 0003](0003-redis-pubsub-para-fanout-entre-replicas.md)), de modo que dos réplicas comparten estado y un comando aplicado en una llega a los clientes de la otra. Pese a eso, en `develop` sync-core corría como una sola instancia (`container_name: tint-sync-core`, puerto de host `8083:8080`) y el gateway la direccionaba por un upstream estático de un solo host (`{$SYNC_CORE_UPSTREAM:sync-core:8080}`): no había reparto ni conmutación por error para el Canal Sync.

Este ADR cierra **P1** del plan de rendimiento: llevar el reparto de Caddy a las réplicas de sync-core, con el mismo patrón ya validado para identity-api. P1 no toca la política de reparto que luego cambiará **R2** (descubrimiento de servicios con Consul): hoy se usa el DNS de Docker.

## Decisión
1. **sync-core con réplicas** (`deploy.replicas: ${SYNC_CORE_REPLICAS:-2}` en `docker-compose.yml`), por defecto 2, igual que `IDENTITY_API_REPLICAS`. Las réplicas no tienen `container_name` ni puerto de host (uno fijo haría chocar a las instancias): se entra por el borde ([ADR 0031](0031-nginx-en-el-borde-y-caddy-como-router.md)), como ya hace identity-api. No hacen falta migraciones: todo el estado vive en Redis.
2. **Caddy reparte y conmuta** con un snippet nuevo `(sync_upstream)` en `gateway/Caddyfile`, análogo a `(identity_upstream)` y usado por la ruta `@sync` (`/ws/sync`):
   - `dynamic a {$SYNC_CORE_HOST:sync-core} {$SYNC_CORE_PORT:8080}` (refresco 5 s): una IP por réplica desde el DNS de Docker.
   - `lb_policy least_conn`: con conexiones WebSocket de duración dispar, el menor número de conexiones reparte mejor que round-robin.
   - Salud **pasiva** (`fail_duration 10s`, `max_fails 3`, `unhealthy_status 5xx`): la réplica que falla sale de rotación 10 s. Caddy no sondea upstreams dinámicos; la salud activa la da el healthcheck de Compose.
3. **Variables nuevas** en `.env.example`: `SYNC_CORE_HOST`, `SYNC_CORE_PORT` (lo que Caddy descubre por DNS) y `SYNC_CORE_REPLICAS`. `SYNC_CORE_UPSTREAM` se mantiene para quien no esté balanceado.
4. **Alcance de P1:** se reparte por el DNS de Docker. La política de descubrimiento la revisará R2 (Consul) sin tocar el reparto `least_conn` que aquí se fija.

```mermaid
flowchart LR
    NG["reverse-proxy<br/>nginx :443"] --> GW["gateway<br/>Caddy :8080"]
    GW -- "forward_auth · /api/*<br/>(identity_upstream)" --> IDDNS["DNS Docker<br/>identity-api"]
    GW -- "/ws/sync<br/>(sync_upstream) least_conn" --> SYNCDNS["DNS Docker<br/>sync-core"]
    IDDNS --> ID1["identity-api réplica 1"]
    IDDNS --> ID2["identity-api réplica 2"]
    SYNCDNS --> S1["sync-core réplica 1"]
    SYNCDNS --> S2["sync-core réplica 2"]
    S1 -- "Pub/Sub" --> RD["Redis<br/>estado + bus"]
    S2 -- "Pub/Sub" --> RD
```

## Escenario de calidad: Performance · Scenario 1

*Táctica* de Bass, Clements & Kazman §9.2: **Manage resources → Increase resources** e **Introduce concurrency** (más instancias que atienden en paralelo). *Patrón* arquitectónico: **Load Balancer** (un repartidor delante de un conjunto de réplicas sin estado propio). El estímulo de disponibilidad lo cubre el reparto con salud pasiva (*Recover from faults → removal from service* y *retry*, como en ADR 0032).

| Parte | Valor |
| :--- | :--- |
| **Fuente del estímulo** | Muchos invitados de una o varias salas que abren el Canal Sync a la vez (pico de un evento en vivo). |
| **Estímulo** | Un gran número de conexiones `/ws/sync` y de comandos de reproducción concurrentes. |
| **Artefacto** | El gateway (Caddy) y el conjunto de réplicas de sync-core detrás de él. |
| **Entorno** | Operación normal, con `SYNC_CORE_REPLICAS ≥ 2` y Redis compartido. |
| **Respuesta** | Caddy reparte las conexiones entre réplicas por `least_conn`; cada réplica atiende su parte; si una falla, sale de rotación 10 s y las nuevas conexiones van a otra. La carga por réplica baja al añadir réplicas. |
| **Medida de la respuesta** | Reparto equilibrado de conexiones entre réplicas (las conexiones de sync caen cerca de `total / N`); p95 de `ws_connecting` y p99 de broadcast que no empeoran al subir la carga respecto a la [línea base del P4](../linea-base-prototipo4.md); 0 fallos al caer una réplica. |

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Dejar sync-core en una sola instancia | Un pico de conexiones la satura y su caída deja todo el Canal Sync sin servicio; ya hay estado compartido en Redis para repartir. |
| `lb_policy round_robin` | Con conexiones WebSocket de duración muy dispar, reparte peor: una réplica puede acumular conexiones largas. `least_conn` sigue la carga real. |
| Upstreams estáticos con salud activa | Exige listar cada réplica a mano y no sigue al `--scale`; el DNS dinámico descubre las réplicas sin tocar el Caddyfile. |
| Esperar a R2 (Consul) para repartir | R2 cambia el **descubrimiento**, no el patrón: el reparto se puede entregar ya con el DNS de Docker (regla 3 del plan). |

## Consecuencias
**Positivas**
- La capacidad del Canal Sync crece con `SYNC_CORE_REPLICAS`; el reparto y la conmutación por error usan el mismo patrón probado en identity-api (ADR 0032).
- Caerse o redeplegar una réplica de sync-core ya no corta el Canal Sync: las conexiones nuevas van a otra réplica.

**Negativas**
- En desarrollo sync-core deja de estar en `localhost:8083`: se entra por el borde (igual que identity-api desde ADR 0032). Un caller en el host que apunte a `SYNC_CORE_URL=http://localhost:8083` deja de alcanzarlo; dentro de Compose, identity-api usa el DNS `http://sync-core:8080`, que con réplicas resuelve a una de ellas.
- Los clientes de un WebSocket ya establecido no se rebalancean: `least_conn` solo aplica a las conexiones nuevas (es inherente a una conexión de larga vida).

**Riesgos**
- El reparto solo es correcto porque sync-core comparte todo su estado por Redis (ADR 0003); una réplica con estado local rompería la sincronía. Lo cubren las pruebas de sync-core (`go test -race`) y el contrato del canal.

## Referencias
- Código: `docker-compose.yml`, `gateway/Caddyfile`, `gateway/tests/test_resilience.py`, `.env.example`
- Documentos: [`docs/linea-base-prototipo4.md`](../linea-base-prototipo4.md), [`services/sync-core/AGENTS.md`](../../services/sync-core/AGENTS.md)
- ADR 0003 (Pub/Sub entre réplicas), 0031 (nginx en el borde, Caddy router), 0032 (réplicas de identity-api, salud y failover)
- Bass, Clements, Kazman, *Software Architecture in Practice*: tácticas de rendimiento (*Manage resources*) y patrón *Load Balancer*.
