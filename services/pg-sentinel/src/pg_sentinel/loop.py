"""Un ciclo del centinela: observar cada nodo, decidir y ejecutar las acciones."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol

from .config import Config
from .state import Action, NodeStatus, Promote, Sentinel

logger = logging.getLogger("pg_sentinel")


class Nodes(Protocol):
    def observe(self, name: str) -> NodeStatus: ...

    def apply(self, action: Action) -> None: ...


def tick(sentinel: Sentinel, nodes: Nodes) -> None:
    # En paralelo: un nodo que no responde no retrasa la observación del otro.
    with ThreadPoolExecutor(max_workers=len(sentinel.nodes)) as pool:
        statuses = dict(zip(sentinel.nodes, pool.map(nodes.observe, sentinel.nodes), strict=True))
    before = sentinel.primary
    actions = sentinel.step(statuses)
    if sentinel.primary != before and not any(isinstance(a, Promote) for a in actions):
        logger.info("primario elegido", extra={"node": sentinel.primary})
    if sentinel.last_wait:
        logger.warning(sentinel.last_wait, extra={"node": before, "failures": sentinel.failures})
    for action in actions:
        started = time.monotonic()
        try:
            nodes.apply(action)
        except Exception as exc:  # noqa: BLE001 - se registra y se reintenta en el próximo ciclo
            sentinel.action_failed(action)
            logger.error(
                "acción fallida",
                extra={"action": type(action).__name__, "node": action.node, "detail": str(exc)},
            )
            continue
        took_ms = round((time.monotonic() - started) * 1000, 1)
        if isinstance(action, Promote):
            logger.info(
                "standby promovido a primario",
                extra={"node": action.node, "previous": action.previous, "took_ms": took_ms},
            )
        else:
            logger.info(
                type(action).__name__,
                extra={"node": action.node, "took_ms": took_ms, **_details(action)},
            )


def _details(action: Action) -> dict:
    enabled = getattr(action, "enabled", None)
    return {} if enabled is None else {"sync": enabled}


def run_forever(config: Config, sentinel: Sentinel, nodes: Nodes, stop: threading.Event) -> None:
    while not stop.is_set():
        started = time.monotonic()
        try:
            tick(sentinel, nodes)
        except Exception:  # noqa: BLE001 - el centinela no debe morir por un ciclo malo
            logger.exception("ciclo fallido")
        stop.wait(max(0.0, config.interval_s - (time.monotonic() - started)))
