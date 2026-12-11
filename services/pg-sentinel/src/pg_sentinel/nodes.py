"""E/S con cada nodo de PostgreSQL: observar su rol y ejecutar las acciones del centinela.

Cada llamada abre una conexión nueva (con `connect_timeout` corto) y la cierra: un nodo caído
debe notarse en el siguiente chequeo, no quedar escondido detrás de una conexión vieja.
`ALTER SYSTEM` no corre dentro de una transacción, así que todo va en autocommit.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import psycopg

from .state import Action, Fence, NodeStatus, Promote, SetSync

logger = logging.getLogger(__name__)

# Rol, línea de tiempo (solo en el primario: pg_current_wal_lsn() falla en recuperación),
# replicación síncrona activa y standbys conectados.
OBSERVE_SQL = """
SELECT pg_is_in_recovery(),
       CASE WHEN pg_is_in_recovery() THEN NULL
            ELSE ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::int END,
       current_setting('synchronous_standby_names'),
       (SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'),
       (SELECT count(*) FROM pg_stat_replication WHERE sync_state IN ('sync', 'quorum'))
""".strip()

PROMOTE_SQL = (
    "SELECT pg_promote(true, 10)",
    # pg_basebackup copia postgresql.auto.conf del primario: el standby trae
    # synchronous_standby_names = '*' y, sin standby propio, cada COMMIT se quedaría esperando.
    "ALTER SYSTEM SET synchronous_standby_names = ''",
    "ALTER SYSTEM RESET default_transaction_read_only",
    "SELECT pg_reload_conf()",
)

FENCE_SQL = (
    "ALTER SYSTEM SET default_transaction_read_only = on",
    "SELECT pg_reload_conf()",
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()",
)


class NodeClient:
    def __init__(
        self,
        *,
        user: str,
        password: str,
        dbname: str,
        connect_timeout: float,
        port: int = 5432,
        connect: Callable[..., Any] = psycopg.connect,
    ) -> None:
        self._params = {"user": user, "password": password, "dbname": dbname, "port": port}
        # libpq usa segundos enteros y trata 1 como 2; el tope real de cada chequeo es _deadline.
        self._timeout = max(1, round(connect_timeout))
        self._deadline = connect_timeout
        self._connect = connect

    def _conn(self, node: str) -> Any:
        return self._connect(
            host=node,
            connect_timeout=self._timeout,
            autocommit=True,
            application_name="pg-sentinel",
            **self._params,
        )

    def observe(self, node: str) -> NodeStatus:
        # Tope duro: el DNS de Docker no responde (timeout, no NXDOMAIN) por un contenedor matado
        # y connect_timeout de libpq no cubre la resolución del nombre. Medido: ~5 s por chequeo.
        box: dict[str, Any] = {}
        worker = threading.Thread(target=self._observe_into, args=(node, box), daemon=True)
        worker.start()
        worker.join(self._deadline)
        if worker.is_alive():
            return NodeStatus(node, reachable=False, error=f"sin respuesta en {self._deadline} s")
        return box["status"]

    def _observe_into(self, node: str, box: dict[str, Any]) -> None:
        box["status"] = self._observe(node)

    def _observe(self, node: str) -> NodeStatus:
        try:
            with self._conn(node) as conn, conn.cursor() as cur:
                cur.execute(OBSERVE_SQL)
                in_recovery, timeline, sync_names, streaming, in_sync = cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - cualquier fallo cuenta como nodo caído
            return NodeStatus(node, reachable=False, error=str(exc).strip()[:200])
        return NodeStatus(
            node,
            reachable=True,
            in_recovery=bool(in_recovery),
            timeline=timeline,
            sync_enabled=bool((sync_names or "").strip()),
            streaming_standbys=int(streaming),
            sync_standbys=int(in_sync),
        )

    def apply(self, action: Action) -> None:
        if isinstance(action, Promote):
            self._run(action.node, PROMOTE_SQL[:1], check_promoted=True)
            self._run(action.node, PROMOTE_SQL[1:])
        elif isinstance(action, SetSync):
            value = "'*'" if action.enabled else "''"
            self._run(
                action.node,
                (
                    f"ALTER SYSTEM SET synchronous_standby_names = {value}",
                    "SELECT pg_reload_conf()",
                ),
            )
        elif isinstance(action, Fence):
            self._run(action.node, FENCE_SQL)
        else:
            raise TypeError(f"acción desconocida: {action!r}")

    def _run(self, node: str, statements: tuple[str, ...], check_promoted: bool = False) -> None:
        with self._conn(node) as conn, conn.cursor() as cur:
            for sql in statements:
                cur.execute(sql)
                if check_promoted:
                    row = cur.fetchone()
                    if not row or not row[0]:
                        raise RuntimeError(f"pg_promote no terminó en {node} dentro de 10 s")
