# pg-sentinel

Centinela del Hot Spare de PostgreSQL de TINT ([ADR 0035](../../docs/adr/0035-hot-spare-de-postgresql.md)). Observa los dos nodos, promueve el standby si el primario se pierde y aísla a un primario viejo que vuelva.

```mermaid
flowchart LR
    S["servicios"] -->|"DATABASE_URL<br/>pg-router:5432"| R["pg-router<br/>(HAProxy TCP)"]
    R -->|"solo el primario"| P1[("postgres")]
    R -.->|"sin tráfico"| P2[("postgres-replica")]
    P1 ==>|"WAL síncrono"| P2
    C["pg-sentinel"] -->|"cada 1 s"| P1
    C -->|"cada 1 s"| P2
    R -->|"GET /role/{nodo}"| C
```

## Ciclo
1. Observa ambos nodos en paralelo (1 s de tope por nodo): ¿en recuperación?, línea de tiempo, `synchronous_standby_names`, standbys transmitiendo y sincronizados.
2. Decide (`state.py`):

| Situación | Acción |
| :--- | :--- |
| Primario sano, standby transmitiendo y síncrona apagada | `SetSync(on)` |
| Primario sano, sin standby y síncrona encendida | `SetSync(off)` |
| Otro nodo acepta escrituras | `Fence` (solo lectura, sin conexiones, sin tráfico) |
| Primario caído 3 chequeos y standby estaba sincronizado | `Promote` (una vez) |
| Primario caído y standby no sincronizado o caído | Espera y lo registra |

3. Ejecuta las acciones. Si una falla, la vuelve a decidir en el ciclo siguiente.

## Pruebas
```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=src --cov-fail-under=85
```
Integración real (dos nodos, router, centinela, nodo perdido y caída con reinicio): `make smoke-replication` desde la raíz.

## Operación
```bash
docker compose exec pg-sentinel python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8090/healthz').read().decode())"
make failover-db STIMULUS=lost     # mide RTO y RPO contra tu stack
make db-rejoin NODE=postgres       # vuelve a unir el primario viejo como standby
```
