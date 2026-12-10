# ADR 0036 — Descubrimiento de servicios con Consul (R2)

| Campo | Valor |
| :--- | :--- |
| **Estado** | Propuesta (reemplaza el DNS de Docker como origen de las réplicas: `dynamic a` del punto 2 de [ADR 0032](0032-resiliencia-replicas-y-salud.md)) |
| **Fecha** | 2026-12-09 |
| **Dominios afectados** | Infraestructura (`discovery/`, `gateway/consul/`, `gateway/Caddyfile`, `gateway/Dockerfile`, `docker-compose.yml`, `docker-compose.production.yml`, `.env.example`, `scripts/env_sync.py`, `scripts/observability_smoke.py`, `bench/`, CI) |

## Contexto
Escenario 2 de confiabilidad del Prototipo 4 (T10, R2): cuando una réplica aparece o se cae, el gateway debe enterarse sin intervención. La medida de respuesta es el **tiempo hasta que una réplica nueva recibe tráfico y hasta que una caída sale de la rotación**. Lo que faltaba: un registro explícito con salud, los servicios registrados y el gateway resolviendo por el registro en vez de por el DNS fijo de Docker.

Hasta ahora Caddy encontraba las réplicas de identity-api con `dynamic a` (DNS de Docker, refresco cada 5 s), y los demás servicios con un nombre fijo (`*_UPSTREAM`). El DNS de Docker lista todo contenedor en marcha en la red y no sabe nada de su salud:
- **Una réplica nueva** entra al DNS al arrancar, antes de escuchar, y Caddy la ve en su siguiente refresco (hasta 5 s). Si la ve antes de que Node escuche, le manda peticiones que fallan (conexión rechazada) y la salud pasiva puede sacarla 10 s de rotación. En la línea base medida no pasó: tardó 3,78 s de arrancar a atender, sin intentos fallidos (ver Verificación).
- **Una réplica colgada** (proceso vivo que no responde: bloqueo, `docker pause`, máquina saturada) sigue en el DNS y nunca sale de la rotación. La salud pasiva la saca 10 s tras 3 fallos, cada uno de 5 s (`response_header_timeout`), y después se vuelve a intentar. Medido: el gateway la siguió intentando durante toda la ventana de 30 s, con 6 peticiones de 5 a 10 s y una 503 en 2 de 3 corridas.
- **Una réplica caída** sale del DNS y Caddy refresca su lista en hasta 5 s, pero el reparto `least_conn` y el reintento de ADR 0032 ya dejan de mandarle peticiones antes: medido, el último intento fue a 0,30 s (`docker kill`) y a 0,90 s (`docker stop`), sin peticiones fallidas.
- El healthcheck de Compose no cambia nada de esto: Docker no saca del DNS a un contenedor `unhealthy`.

## Decisión
Un **registro de servicios** (Consul) con **registro de terceros** (un registrador) y **descubrimiento del lado del servidor** (el gateway consulta el registro y enruta).

```mermaid
flowchart LR
    DNS["DNS de Docker"] -- "réplicas en marcha (cada 1 s)" --> REG["registrar<br/>(discovery/registrar)"]
    REG -- "HTTP · registra y da de baja · token tint-registrar" --> C[("Consul 2.1.1<br/>red app · ACL deny")]
    C -. "chequeo HTTP /healthz cada 1 s" .-> S["réplicas de cada servicio"]
    GW["gateway Caddy<br/>plugin consul"] -- "HTTP · consultas bloqueantes · solo instancias sanas · token tint-gateway" --> C
    GW == "HTTP / WebSocket" ==> S
```

1. **Consul como registro** (`discovery/consul/`, imagen `hashicorp/consul:2.1.1` con `server.hcl` y el script de ACL): un servidor (`bootstrap_expect = 1`) en la red `app`, ACL con `default_policy = "deny"`, sin DNS (`ports.dns = -1`), sin Connect y con la UI. Su estado vive en el volumen `consul-data`. En desarrollo la API y la UI quedan en `127.0.0.1:8500` (con `CONSUL_MANAGEMENT_TOKEN`); el override de producción no publica nada.
   - Va en `app` y no en `data`: el gateway debe alcanzarlo y no entra a `data` (ADR 0027). nginx (`edge`) no lo alcanza.
   - Un solo servidor: el registro es una dependencia blanda (punto 5) y perderlo no corta el servicio. Tres servidores para tener quórum serían tres contenedores más sin ganancia a esta escala.
2. **Registro de terceros: el registrador** (`discovery/registrar/`, Go sin dependencias, imagen `scratch` de unos 8 MB, usuario 65534). Cada segundo resuelve en el DNS de Docker cada servicio de la lista `x-discovered-services` de `docker-compose.yml` (nombre, puerto y ruta de salud) y concilia Consul con lo que ve. Resuelve todos los nombres a la vez, con 1 s como máximo por consulta: un nombre sin contenedores lo reenvía Docker al DNS del host, que puede tardar segundos (ver Verificación).
   - Registra cada IP nueva como una instancia `nombre-ip` (etiqueta `tint`, meta `registered_by=tint-registrar`). Le pone un chequeo HTTP `GET http://ip:puerto/ruta` cada 1 s, con timeout de 1 s. La marca crítica tras 2 fallos seguidos y Consul la borra si sigue crítica 1 min. La instancia nace **crítica**: no recibe tráfico hasta pasar su chequeo.
   - Da de baja las instancias cuya IP salió del DNS, y las suyas de servicios que ya no están en la lista.
   - Ante un error transitorio de DNS no toca ese servicio. Al apagarse no da de baja nada: lo registrado se queda y Consul lo sigue chequeando.
   - Al arrancar vuelve a registrar todas sus instancias una vez, servicio por servicio, aunque no hayan cambiado. Hace falta porque el agente de Consul sincroniza cada registro con el catálogo usando **el token con que se registró**. Medido: tras rotar el token, el chequeo del agente pasó a crítico pero el catálogo, que es lo que lee el gateway, siguió dando la instancia como sana. Volver a registrar conserva el estado del chequeo, así que no hay parpadeo.
   - `/healthz` es la sonda de liveness de su bucle (ADR 0021): da 503 solo si el bucle deja de completar pasadas, no si Consul no responde. El campo `consul` (`ok`/`error`) informa si la última pasada pudo escribir. Logs JSON con `timestamp`, `level`, `service`, `message`.
   - Por qué un registrador y no autorregistro: TINT tiene servicios en Go, Node, Python y C++. El autorregistro exigiría un cliente de Consul y un token en cada uno; con el registrador ningún servicio cambia.
3. **El gateway enruta por el registro.** Caddy lleva compilado el plugin `http.reverse_proxy.upstreams.consul` (`gateway/consul/`). El plugin sigue `GET /v1/health/service/<servicio>?passing=true` con **consultas bloqueantes** (espera de 10 s): un cambio en Consul llega a Caddy en cuanto Consul lo ve, sin recargar la configuración (una recarga cerraría los WebSocket).
   - El snippet `(discovered)` del `Caddyfile` lo usan todas las rutas a servicios descubiertos. Para identity-api, tanto su ruta como `forward_auth`; además sync-core, social-core, analytics, voice-core, stream-core y web.
   - El log de acceso añade `upstream`: la instancia que atendió cada petición.
   - whip-ingest ([ADR 0039](0039-interoperabilidad-whip-externo-con-adaptador.md)) sigue con su upstream fijo: es una sola instancia con sesiones WHIP y su `/healthz` está en el puerto 9000 de su hook, no en el 8889 que enruta el gateway, así que Consul chequearía un puerto que no lleva el tráfico.
   - nginx no cambia: su único upstream es Caddy. Las llamadas entre servicios (p. ej. identity-api → sync-core) siguen por el DNS de Docker: van a servicios de una sola instancia y quedan fuera del escenario.
4. **ACL de mínimo privilegio.** `consul-init` es un contenedor de un solo uso, con la misma imagen y el usuario `consul`. Con el token de gestión crea o actualiza las políticas y los tokens:
   - `tint-registrar`: `service "<nombre>" { policy = "write" }` solo para los servicios de la lista.
   - `tint-gateway`: `service "<nombre>" { policy = "read" }` y `node_prefix "" { policy = "read" }`.
   - Cada token usa como SecretID el valor de `.env`: `CONSUL_MANAGEMENT_TOKEN`, `CONSUL_REGISTRAR_TOKEN` y `CONSUL_GATEWAY_TOKEN`. Son UUID distintos; `make env-sync` los genera y en producción se generan con `uuidgen`. `env-check` rechaza un valor que no sea UUID, el UUID nulo o uno repetido (sin eso, el token del registrador podría ser el de gestión).
   - Rotación: se cambia el valor en `.env` y se vuelve a correr `consul-init`, que actualiza el token y borra el anterior de ese rol.
   - Ningún token va en argv: viaja en un archivo de cabeceras. El del gateway va como `{env.CONSUL_HTTP_TOKEN}`, que se resuelve en cada consulta y no queda en la configuración JSON de Caddy.
   - Solo `consul` y `consul-init` reciben el token de gestión. Sin token no se lee nada: el anónimo ve `{}`.
5. **Respaldo por DNS (dependencia blanda).** El gateway no espera a Consul (no hay `depends_on`).
   - Si Consul no responde, el plugin sigue usando la última lista sana durante `max_stale` (30 s).
   - Pasado ese tiempo, o si el servicio no tiene instancias sanas, Caddy usa el upstream estático de la ruta: el nombre del servicio en el DNS de Docker, como antes (`IDENTITY_API_HOST:IDENTITY_API_PORT`, `*_UPSTREAM`). Esas variables pasan a ser el respaldo.
   - En ese modo identity-api es un solo upstream (el nombre), y Caddy registra un ERROR por petición (`failed getting dynamic upstreams; falling back to static upstreams`).
6. **Sin cambios en ADR 0032:** `lb_policy least_conn`, `lb_try_duration 8s`, la salud pasiva y los timeouts quedan igual. R2 solo cambia de dónde salen las instancias.

## Verificación (imágenes reales, 3 corridas por modo, 2026-12-10)
`make e2e-discovery` (`bench/discovery.py`) levanta un stack aislado: nginx → Caddy → 2 réplicas de identity-api, Consul y el registrador. La línea base (`--baseline 085fbd4`: develop sin R2, con `dynamic a` y la salud pasiva de ADR 0032) levanta el mismo stack sin registro. Cada fase manda `GET /api/v1/healthz` por `https://localhost:18443` cada 25 ms (40 req/s, a través de nginx y Caddy) y provoca un cambio.

Los dos modos miden con el mismo instrumento: una copia del Caddyfile con el log de depuración (cada intento del gateway hacia una réplica) y el upstream que atendió en el log de acceso. En las caídas se observa una ventana fija de 30 s, con 3 réplicas (después del alta). Con R2 también se sondea Consul cada 100 ms. Valores: mediana de 3 corridas, y entre corchetes el mínimo y el máximo. Host: i5-10400F (12 hilos), Docker 29.9.3, Compose 5.8.0. `python3 bench/discovery.py --summary <json>` rehace la tabla de medianas.

| Fase (estímulo) | Medida | Antes (DNS de Docker) | Con R2 (Consul) |
| :--- | :--- | :--- | :--- |
| **Alta**: `--scale identity-api=3` | De arrancar el contenedor a atender su primera petición | 3,78 s [3,60–3,87] | **2,51 s** [2,30–2,76]: registrada a 2,06 s, sana 0,61 s después y tráfico inmediato |
| | Intentos del gateway antes de que pueda atender; peticiones fallidas | 0; 0 | 0; 0 |
| **Colgada**: `docker pause` (sigue en el DNS) | Del fallo al último intento del gateway hacia ella | **25,5 s** [25,46–25,48]: no sale nunca, se reintenta tras cada `fail_duration` | **0,10 s** [0,05–0,10]; fuera de las instancias sanas de Consul a 3,46 s [3,37–3,67] |
| | Peticiones de más de 1 s; fallidas; la más lenta | 6; 1 (503, en 2 de 3 corridas); 10,3 s | 1; 0; 5,25 s |
| **Caída**: `docker kill` (SIGKILL) | Último intento del gateway; fallidas; de más de 1 s | 0,30 s; 0; 1 | 0,50 s; 0; 1 (fuera de las sanas de Consul a 2,31 s) |
| **Caída**: `docker stop` (SIGTERM) | Ídem | 0,90 s; 0; 1 | 0,90 s; 0; 1 (fuera de las sanas a 2,52 s) |
| **Vuelta**: `docker start` tras kill y stop; `docker unpause` | Hasta recibir tráfico otra vez | 2,54 s; 2,22 s; 0,03 s | 3,03 s; 3,73 s; 0,15 s |
| Reparto con 2 réplicas sanas | Fracción por réplica; p99 | 48–52 %; 16,8 ms | 43–57 %; 16,1 ms |
| Consul detenido 40 s (más que `max_stale`) | Peticiones fallidas; vuelta al registro | — | 0 de unas 1700 en cada corrida (última lista sana y luego DNS de Docker); enruta otra vez a todas las réplicas 2,07 s después de que Consul está sano |
| Registrador detenido 8 s | Instancias sanas y peticiones fallidas | — | Siguen sanas; 0 fallidas |
| Seguridad | ACL y segmentación | — | En las 3 corridas: el anónimo no ve nada (`{}`); el token del gateway lee pero no registra (403); el del registrador no registra otro nombre (403); nginx no resuelve `consul`; la configuración de Caddy guarda `{env.CONSUL_HTTP_TOKEN}`, no el token |

- **Lo que mejora R2 es la réplica colgada.** Sin registro sigue en el DNS: cada intento hacia ella cuesta 5 s y, si el reintento vuelve a caer en ella, la petición agota `lb_try_duration` (8 s) y da 503. Con R2 su chequeo crítico la saca de la lista del gateway y no vuelve mientras siga colgada.
- **Alta:** recibe tráfico 1,3 s antes, porque el registrador y el chequeo van cada 1 s y el refresco del DNS de Caddy cada 5 s. En ningún modo se le mandó tráfico antes de que pudiera atender. "Tráfico inmediato" es de −0,07 a +0,05 s: el gateway se entera por consulta bloqueante y el banco sondea Consul cada 100 ms.
- **Caídas (kill y stop): empate.** El reparto y el reintento de ADR 0032 ya dejan de mandarle peticiones en 1,1 s como máximo, antes de que Consul la saque. La única petición lenta de cada caída es la que estaba en curso hacia la réplica: esperó el `response_header_timeout` de 5 s y se reintentó en otra.
- **Costo de R2:** una réplica que vuelve tarda de 0,1 a 1,5 s más en recibir tráfico, porque espera a pasar su chequeo en vez de entrar en cuanto el DNS o la salud pasiva la dejan.
- El banco reintenta una vez levantar el stack. Es una carrera previa a R2: el healthcheck de PostgreSQL (`pg_isready` por socket) pasa contra el servidor temporal de su primera inicialización e `identity-migrate` puede conectarse antes de que exista la base. Pasó dos veces durante estas mediciones; ocurre antes de medir.
- **2026-12-09, primera corrida con las consultas de DNS en serie:** de arranque a tráfico tardó 8,8 s, y una réplica muerta nunca se dio de baja por el DNS. El stack reducido no tiene seis de los siete servicios de la lista. Docker reenvía esos nombres al DNS del host, que tardaba de 0,5 s a más de 2 s en responder, y en serie cada pasada tardaba ~12 s. Además, esos servicios omitidos impedían marcar la pasada como completa, así que se reescribían todas las instancias en cada pasada (40 registros en 5 min). Con las consultas a la vez (1 s como máximo cada una) y el refresco por servicio se llegó a los valores de la tabla. El banco local (`bench/run.py`) también levanta un stack reducido, así que habría sufrido lo mismo.

## Alternativas consideradas
| Alternativa | Por qué no |
| :--- | :--- |
| Seguir con el DNS de Docker y salud activa en Caddy | Caddy no corre salud activa sobre upstreams dinámicos, y con upstreams estáticos habría que listar cada réplica a mano (no sigue al `--scale`). El DNS de Docker no sabe de salud. |
| `dynamic srv` de Caddy contra el DNS de Consul | No necesita plugin, pero sondea con `refresh` en vez de consultas bloqueantes y abre el DNS de Consul. Una consulta DNS no lleva token: el token por defecto del agente tendría que poder leer los servicios, y cualquiera en `app` los leería. |
| Autorregistro en cada servicio | Un cliente de Consul y un token en Go, Node, Python y C++; cada servicio cambiaría y tendría un secreto más. |
| registrator (gliderlabs) | Sin versiones desde 2016 y necesita el socket de Docker, que equivale a root en el host. El registrador solo usa el DNS que ya tiene todo contenedor. |
| etcd o ZooKeeper | Solo tienen claves con TTL (etcd) o nodos efímeros (ZooKeeper): el chequeo de salud habría que construirlo encima. Consul trae catálogo, chequeos, ACL y consultas bloqueantes. |
| Consul Connect (service mesh) | Sidecars, mTLS y una autoridad de certificados: mucho más de lo que pide el escenario. Se puede añadir después sobre este registro. |
| nginx resolviendo por Consul | Su único upstream es Caddy, un contenedor sin réplicas que descubrir; tendría que entrar a `app` (ADR 0027). |
| Docker Swarm o Kubernetes | Cambian la plataforma de despliegue (Compose, ADR 0017). |

## Consecuencias
**Positivas**
- Una réplica colgada (aún en el DNS) sale de la rotación y no vuelve mientras siga colgada. Medido: el gateway dejó de intentarla a 0,10 s; sin registro la siguió intentando toda la ventana, con peticiones de 5 a 10 s y alguna 503.
- Una réplica nueva recibe tráfico solo cuando pasa su chequeo, y 1,3 s antes que con el DNS de Docker.
- Los cambios llegan a Caddy sin recargar la configuración: los WebSocket abiertos no se cortan.
- El registro muestra cada instancia y su salud (UI de Consul en http://127.0.0.1:8500 con el token de gestión).
- Ningún servicio cambia su código. Solo el registrador y el gateway tienen tokens del registro, cada uno con el mínimo permiso.

**Negativas**
- Tres contenedores más (`consul`, `consul-init` de un solo uso y `registrar`) y tres secretos más en `.env`.
- Con Consul caído más de 30 s, identity-api pierde la granularidad por réplica y Caddy registra un ERROR por petición hasta que Consul vuelve.
- El registrador sondea el DNS cada segundo: registrar o dar de baja tarda hasta 1 s más que el cambio en Docker.
- Una réplica que vuelve tarda de 0,1 a 1,5 s más en recibir tráfico: espera a pasar su chequeo.
- Ante una caída (kill o stop) no hay mejora medible para el cliente: ADR 0032 ya la cubría.

**Riesgos**
- Un solo servidor de Consul: si su volumen se pierde, el registrador vuelve a registrar todo en su siguiente pasada, pero hay que volver a correr `consul-init` para recrear los tokens.
- Una réplica en bucle de reinicios queda registrada como crítica (sin tráfico) y Consul la borra tras 1 min crítica (el mínimo de Consul).
- Al rotar un token hay que recrear `consul-init` y luego el registrador o el gateway con el valor nuevo.

## Referencias
- Código: `discovery/consul/`, `discovery/registrar/`, `gateway/consul/`, `gateway/Caddyfile`, `gateway/Dockerfile`, `docker-compose.yml`, `docker-compose.production.yml`, `scripts/env_sync.py`
- Pruebas: `gateway/tests/test_service_discovery.py` (contrato estático), `gateway/tests/test_discovery_bench.py`, `bench/discovery.py` (`make e2e-discovery`, de extremo a extremo con Docker), pruebas Go de `gateway/consul` y `discovery/registrar`
- Documentos: [arquitectura §7.1, §7.6 y §8.2](../arquitectura.md), Plan de entrega del Prototipo 4 (T10)
- Patrones: Service Registry, Third-Party Registration, Server-Side Discovery y Health Check API (C. Richardson, *Microservices Patterns*)
