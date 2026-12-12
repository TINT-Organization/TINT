"""Ingesta: consume `audit:events` (`XREADGROUP` + `XACK`) y lo guarda en PostgreSQL.

Copiado del consumidor de `services/analytics` (mismo manejo de pendientes). Por lote leído:
`validate_event` de cada mensaje → `AuditStore.save_many` (INSERT idempotente en una sola
transacción) → `XACK` de todo el lote. Un evento inválido se registra y se confirma para no
envenenar el stream; un fallo de infraestructura deja el lote pendiente y se reintenta.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from redis.exceptions import ResponseError

from audit_log.event import CONSUMER_GROUP, STREAM_KEY, InvalidEvent, validate_event

logger = logging.getLogger(__name__)

DEFAULT_BLOCK_MS = 5000
DEFAULT_COUNT = 500
# Espera tras un fallo de infraestructura antes de reintentar los pendientes.
RETRY_DELAY_S = 5.0


class StreamConsumer:
    """Lee `audit:events` con el grupo `audit-workers` y confirma tras guardar.

    Si el almacén lanza (p. ej. PostgreSQL caído) el lote no se confirma: queda pendiente,
    `run` espera `RETRY_DELAY_S` y lo reintenta (`recover_pending`) sin tumbar el servicio. Al
    reiniciar también se reprocesan los pendientes; el INSERT idempotente evita duplicados.
    """

    def __init__(
        self,
        redis,
        store,
        consumer: str,
        stream: str = STREAM_KEY,
        group: str = CONSUMER_GROUP,
        block_ms: int = DEFAULT_BLOCK_MS,
        count: int = DEFAULT_COUNT,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self.redis = redis
        self.store = store
        self.consumer = consumer
        self.stream = stream
        self.group = group
        self.block_ms = block_ms
        self.count = count
        self.sleep = sleep

    def ensure_group(self) -> None:
        """Crea el grupo (y el stream) desde el inicio; ignora `BUSYGROUP` si ya existe."""
        try:
            self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def poll(self, last_id: str = ">") -> int:
        """Lee un lote (`>` = nuevos, `0` = pendientes propios) y devuelve cuántos procesó."""
        block = None if last_id == "0" else self.block_ms
        response = self.redis.xreadgroup(
            self.group, self.consumer, {self.stream: last_id}, count=self.count, block=block
        )
        messages = [message for _stream, batch in response or [] for message in batch]
        if messages:
            self._handle(messages)
        return len(messages)

    def recover_pending(self) -> int:
        """Reprocesa los eventos entregados a este consumidor que nunca se confirmaron."""
        total = 0
        while handled := self.poll("0"):
            total += handled
        return total

    def _start(self, stop: threading.Event) -> bool:
        """Crea el grupo y reprocesa los pendientes; si Redis aún no responde, espera y reintenta.

        Tras reiniciar el host, Docker levanta los contenedores sin respetar `depends_on`: si
        audit-log arranca antes que Redis, el hilo moría aquí y la bitácora dejaba de registrar
        aunque `/healthz` siguiera en 200. Devuelve False si se pidió parar antes de lograrlo.
        """
        failed = False
        while True:
            try:
                self.ensure_group()
                if stop.is_set():
                    return False
                recovered = self.recover_pending()
                break
            except Exception as exc:
                failed = True
                logger.warning(
                    "Redis no disponible al arrancar (%s); se reintenta en %.0f s",
                    exc,
                    RETRY_DELAY_S,
                )
                if stop.is_set():
                    return False
                self.sleep(RETRY_DELAY_S)
                if stop.is_set():
                    return False
        if failed:
            logger.info("Redis disponible: consumiendo %s", self.stream)
        if recovered:
            logger.info("reprocesados %d eventos pendientes", recovered)
        return True

    def run(self, stop: threading.Event) -> None:
        if not self._start(stop):
            return
        retry = False
        while not stop.is_set():
            try:
                if retry:
                    # Hasta que los pendientes salgan bien no se avanza a eventos nuevos.
                    self.sleep(RETRY_DELAY_S)
                    self.recover_pending()
                    retry = False
                else:
                    self.poll()
            except Exception:
                logger.exception("fallo guardando un evento; se reintenta en %.0f s", RETRY_DELAY_S)
                retry = True

    def _handle(self, messages: list[tuple[str, dict | None]]) -> None:
        """Guarda el lote en una transacción y lo confirma entero (inválidos incluidos)."""
        valid = []
        for message_id, fields in messages:
            try:
                valid.append((message_id, validate_event(dict(fields or {}))))
            except InvalidEvent as exc:
                logger.warning("evento %s inválido, se descarta: %s", message_id, exc)
        if valid:
            try:
                self.store.save_many([event for _id, event in valid])
            except InvalidEvent:
                # PostgreSQL rechazó algún dato y deshizo el lote: uno por uno, para descartar
                # solo el evento malo.
                for message_id, event in valid:
                    try:
                        self.store.save(event)
                    except InvalidEvent as exc:
                        logger.warning("evento %s inválido, se descarta: %s", message_id, exc)
        self.redis.xack(self.stream, self.group, *(message_id for message_id, _ in messages))
