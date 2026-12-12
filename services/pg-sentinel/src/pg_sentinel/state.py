"""Decisiones del centinela (ADR 0035), sin E/S: qué nodo es el primario y qué hacer en cada ciclo.

Cada ciclo recibe lo que se observó de cada nodo y devuelve las acciones a ejecutar:

- `Promote`: el primario falló `fail_threshold` chequeos seguidos y hay un standby que estaba
  sincronizado en el último chequeo bueno. Se promueve una sola vez (el primario pasa a ser él).
- `SetSync`: replicación síncrona encendida solo si hay un standby transmitiendo. Sin standby,
  cada COMMIT esperaría para siempre, así que se baja a asíncrona.
- `Fence`: otro nodo acepta escrituras (el primario viejo volvió): se aísla. pg-router ya no le
  manda tráfico porque `/role` no dice `primary`; además queda de solo lectura.

El centinela no guarda estado en disco: si reinicia, lo reconstruye eligiendo al nodo que no está
en recuperación (con dos, el de la línea de tiempo más nueva).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class NodeStatus:
    name: str
    reachable: bool
    in_recovery: bool | None = None
    timeline: int | None = None
    sync_enabled: bool = False
    streaming_standbys: int = 0
    sync_standbys: int = 0
    error: str = ""


@dataclass(frozen=True)
class Promote:
    node: str
    previous: str


@dataclass(frozen=True)
class SetSync:
    node: str
    enabled: bool


@dataclass(frozen=True)
class Fence:
    node: str


Action = Promote | SetSync | Fence


class Sentinel:
    def __init__(
        self, nodes: Sequence[str], fail_threshold: int = 3, require_sync: bool = True
    ) -> None:
        self.nodes = tuple(nodes)
        self.fail_threshold = fail_threshold
        self.require_sync = require_sync
        self.primary: str | None = None
        self.failures = 0
        self.standby_in_sync = False
        self.fenced: set[str] = set()
        self.last_wait = ""
        self._lock = threading.Lock()

    # --- consultas (hilo HTTP) ------------------------------------------------------------------

    def role(self, node: str) -> str:
        with self._lock:
            if node not in self.nodes or self.primary is None:
                return "unknown"
            if node == self.primary:
                return "primary"
            return "fenced" if node in self.fenced else "standby"

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "primary": self.primary,
                "failures": self.failures,
                "standby_in_sync": self.standby_in_sync,
                "fenced": sorted(self.fenced),
            }

    # --- decisión (hilo del bucle) --------------------------------------------------------------

    def step(self, statuses: Mapping[str, NodeStatus]) -> list[Action]:
        with self._lock:
            return self._step(statuses)

    def promotion_failed(self, action: Promote) -> None:
        """La promoción falló: se vuelve al primario anterior y se reintenta en el próximo ciclo."""
        with self._lock:
            self.primary = action.previous
            self.failures = self.fail_threshold - 1
            self.standby_in_sync = True

    def action_failed(self, action: Action) -> None:
        """Una acción no se pudo ejecutar: el próximo ciclo la vuelve a decidir."""
        if isinstance(action, Promote):
            self.promotion_failed(action)
        elif isinstance(action, Fence):
            with self._lock:
                self.fenced.discard(action.node)
        # SetSync se recalcula solo: el próximo ciclo vuelve a comparar lo observado.

    def _step(self, statuses: Mapping[str, NodeStatus]) -> list[Action]:
        self.last_wait = ""
        current = statuses.get(self.primary) if self.primary else None
        if current is None or (current.reachable and current.in_recovery):
            self.primary = self._elect(statuses)
            self.failures = 0
            if self.primary is None:
                return []
            current = statuses[self.primary]

        if not current.reachable:
            return self._on_primary_failure(statuses)

        self.failures = 0
        actions: list[Action] = []
        for name in self.nodes:
            status = statuses.get(name)
            if name == self.primary or status is None or not status.reachable:
                continue
            if status.in_recovery is False and name not in self.fenced:
                self.fenced.add(name)
                actions.append(Fence(name))
            elif status.in_recovery:
                self.fenced.discard(name)

        want_sync = current.streaming_standbys > 0
        if want_sync != current.sync_enabled:
            actions.append(SetSync(self.primary, enabled=want_sync))
        self.standby_in_sync = current.sync_enabled and current.sync_standbys > 0
        return actions

    def _on_primary_failure(self, statuses: Mapping[str, NodeStatus]) -> list[Action]:
        self.failures += 1
        if self.failures < self.fail_threshold:
            return []
        candidate = next(
            (
                n
                for n in self.nodes
                if n != self.primary
                and statuses.get(n) is not None
                and statuses[n].reachable
                and statuses[n].in_recovery
            ),
            None,
        )
        if candidate is None:
            self.last_wait = "sin candidato: ningún standby alcanzable"
            return []
        if self.require_sync and not self.standby_in_sync:
            self.last_wait = "sin candidato seguro: el standby no estaba sincronizado (RPO > 0)"
            return []
        previous = self.primary
        assert previous is not None
        self.primary = candidate
        self.failures = 0
        self.standby_in_sync = False
        self.fenced.discard(candidate)
        return [Promote(candidate, previous=previous)]

    def _elect(self, statuses: Mapping[str, NodeStatus]) -> str | None:
        writable = [
            n
            for n in self.nodes
            if statuses.get(n) is not None
            and statuses[n].reachable
            and statuses[n].in_recovery is False
        ]
        if not writable:
            return None
        # max() conserva el primero ante un empate: gana el orden de SENTINEL_NODES.
        return max(writable, key=lambda n: statuses[n].timeline or 0)
