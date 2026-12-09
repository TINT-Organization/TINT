# 📚 Documentación de TINT

| Documento | Para qué leerlo |
| :--- | :--- |
| [Arquitectura del sistema](arquitectura.md) | Visión general: servicios, contratos entre dominios, almacenes, puertos y CI. **Empieza aquí.** |
| ↳ [Instrucciones de ejecución del prototipo](../README.md#-instrucciones-de-ejecución-del-prototipo-ops-06) | Guía de 1 página para evaluadores: clone, arranque en contenedores (R10), verificación y solución de problemas (OPS-06, [ADR 0023](adr/0023-instrucciones-de-ejecucion-del-prototipo.md)). |
| ↳ [Vista de componentes y conectores](arquitectura.md#4-vista-de-componentes-y-conectores-cc) | Capas de presentación, gateway, lógica y datos; conectores HTTP/REST, WebSocket, Pub/Sub, Streams, S3, SQL y WebRTC; más los flujos de reproducción y social. |
| ↳ [Vista de despliegue](arquitectura.md#7-vista-de-despliegue) | Contenedores de `docker compose`, procesos locales (identity-api y web), volúmenes, puertos, variables, estado de producción y pipeline de CI/CD. |
| [Decisiones de arquitectura (ADRs)](adr/README.md) | Por qué el sistema es como es: una decisión por archivo, con contexto, alternativas y consecuencias. |
| [Usuarios, identidad y permisos](usuarios-e-identidad.md) | Tipos de usuario, matriz de permisos, esquema de PostgreSQL, esquemas de tokens, flujos de login, invitación, retiro y bloqueo. |
| [Dominio de Reproducción](dominio-reproduccion.md) | Canal Sync v2: Reloj Maestro, comandos, drift, presencia, delegación, revocación, subida y biblioteca de vídeos, métricas, benchmarks y pruebas. |
| [Dominio de Voz](dominio-voz.md) | Canal de voz (voice-core, C++): unirse, señalización WebRTC P2P, revocación, plan por fases y verificación. |
| [Dominio de Transmisión en vivo](dominio-transmision.md) | Transmisión del host (stream-core, C++ SFU): HU y AC, WHIP/WHEP, simulcast, salas `live`, `ROOM_CLOSED`, performance y spikes. *Especificación.* |
| [Contrato de eventos de analítica](contrato-eventos-analitica.md) | Qué publica cada servicio en `analytics:events` y qué entrega Analítica a cambio (tablas y API de lectura de KPIs). |
| [Pruebas de seguridad y rendimiento](pruebas-seguridad.md) | Banco de medición del Prototipo 3: método, cómo correrlo y línea base antes de las medidas de seguridad. |
| ↳ [Evidencia de la línea base](evidencia-linea-base.md) | Qué prueba se aplicó, con qué herramienta y qué resultado dio cada una en `develop`. |
| ↳ [Rendimiento por usuarios concurrentes (Lab 6)](pruebas-rendimiento-lab6.md) | Curva y knee por VUs de sync-ticket, playback, el gateway por capas y claim. |
| ↳ [Resultados del Lab 6](resultados-rendimiento-lab6.md) | Curva, knee y recursos por endpoint de la corrida del 2026-11-16. |
| ↳ [Evolución con el Prototipo 3](evolucion-prototipo3.md) | Gate funcional de E4 (integración) y Lab 6 antes (2026-11-16) vs. después (E4) en la misma máquina; qué quedó pendiente. |
| ↳ [Línea base del Prototipo 4](linea-base-prototipo4.md) | Tabla "antes" común a todos los escenarios del P4, medida sobre develop con S4 cerrado (`ca9963a`): seguridad, matriz S4, latencia a tasa fija y Lab 6. |
| ↳ [Informe P2 Competing Consumers (media-worker)](informe-p2-competing-consumers.md) | Antes, proyección y después medido de escalar media-worker a N consumidores (implementado: 2 réplicas, [ADR 0033](adr/0033-competing-consumers-en-media-worker.md)): lote de 10 con 1 vs 3 workers, curva, knee, ~500 usuarios, recuperación, trade-offs y preguntas por decidir. Datos en [metricas-p2-competing-consumers.csv](metricas-p2-competing-consumers.csv). |
| [Bug hunting 2026-10](bug-hunting-2026-10.md) | Hallazgos de la ronda de bug hunting de octubre de 2026 y cómo se corrigieron. |

## README de cada servicio

| Servicio | README | Guía para agentes |
| :--- | :--- | :--- |
| web | [apps/web/README.md](../apps/web/README.md) | [AGENTS](../apps/web/AGENTS.md) |
| identity-api | [services/identity-api/README.md](../services/identity-api/README.md) | [AGENTS](../services/identity-api/AGENTS.md) |
| sync-core | [services/sync-core/README.md](../services/sync-core/README.md) | [AGENTS](../services/sync-core/AGENTS.md) |
| social-core | [services/social-core/README.md](../services/social-core/README.md) | [AGENTS](../services/social-core/AGENTS.md) |
| media-worker | [services/media-worker/README.md](../services/media-worker/README.md) | [AGENTS](../services/media-worker/AGENTS.md) |
| analytics | [services/analytics/README.md](../services/analytics/README.md) | [AGENTS](../services/analytics/AGENTS.md) |
| voice-core | [services/voice-core/README.md](../services/voice-core/README.md) | [AGENTS](../services/voice-core/AGENTS.md) |

Cada `AGENTS.md` tiene stack, límites, modelo de datos y comandos (ver la tabla en el [AGENTS.md raíz](../AGENTS.md)).

## Convenciones de esta carpeta
- Español y diagramas **Mermaid**, que GitHub renderiza.
- Un documento por feature o tema transversal. Actualízalo en el mismo PR que cambie el flujo o el contrato.
- Una decisión de arquitectura nueva (o que reemplaza a otra) va como ADR en [`adr/`](adr/README.md), con la [plantilla](adr/0000-plantilla.md).
- Antes de hacer commit, verifica que los diagramas compilen (por ejemplo, con `mmdc` de `@mermaid-js/mermaid-cli` o en [mermaid.live](https://mermaid.live)).
- Usa nombres reales de archivos, rutas, claves Redis y tablas, y marca qué está implementado y qué está previsto.
