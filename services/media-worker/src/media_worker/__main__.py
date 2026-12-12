"""Punto de entrada del worker (`python -m media_worker`): consume `media:uploads`.

La configuración del núcleo sale de `config.Settings`; la del disparador (Redis y nombre del
consumidor) vive aparte en `TriggerSettings`, porque el pipeline no depende de Redis. El mismo
cliente Redis publica `media_processed` en `analytics:events` (ver `events.py`).
"""

from __future__ import annotations

import functools
import logging
import os
import signal
import socket
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import boto3
import psycopg
import redis
from redis.sentinel import Sentinel

from media_worker.config import ConfigError, Settings
from media_worker.consumer import DEFAULT_COUNT, StreamConsumer
from media_worker.events import redis_publisher
from media_worker.health import HealthServer, HealthSettings, HealthState
from media_worker.jobs import handle_upload, mark_exhausted
from media_worker.logging_config import LogLevelError, install_logging
from media_worker.repository import VideoRepository
from media_worker.storage import S3BlobStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TriggerSettings:
    """Configuración exclusiva del consumidor de Redis Streams."""

    redis_url: str = "redis://localhost:6379"
    consumer: str = ""
    # Modo Sentinel (R3, patrón Cluster): lista host:puerto; vacía = una sola instancia.
    redis_sentinel_addrs: tuple[str, ...] = ()
    redis_master_name: str = "mymaster"
    # Eventos por `XREADGROUP`; 1 para que las réplicas compitan por cada vídeo (ADR 0034).
    count: int = DEFAULT_COUNT

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> TriggerSettings:
        sentinels = tuple(
            part.strip() for part in env.get("REDIS_SENTINEL_ADDRS", "").split(",") if part.strip()
        )
        master = env.get("REDIS_MASTER_NAME", "mymaster").strip() or "mymaster"
        if sentinels and not env.get("REDIS_MASTER_NAME", "mymaster").strip():
            # En modo Sentinel el nombre del primario es obligatorio (falla cerrado).
            raise ConfigError("REDIS_MASTER_NAME es obligatorio en modo Sentinel")
        return cls(
            redis_url=env.get("REDIS_URL") or "redis://localhost:6379",
            # Sin nombre fijo se usa el hostname del contenedor: estable mientras no se recree,
            # así un reinicio recupera sus propios pendientes.
            consumer=env.get("MEDIA_WORKER_CONSUMER") or socket.gethostname(),
            redis_sentinel_addrs=sentinels,
            redis_master_name=master,
            count=_positive_int(env, "MEDIA_WORKER_COUNT", DEFAULT_COUNT),
        )


def _parse_sentinel(addr: str) -> tuple[str, int]:
    """Separa "host:puerto" en el par que espera redis.sentinel (26379 por defecto)."""
    host, _, port = addr.rpartition(":")
    if not host:
        return addr, 26379
    try:
        return host, int(port)
    except ValueError:
        return host, 26379


def build_redis(
    trigger: TriggerSettings, *, factory=redis.Redis.from_url, sentinel_class=None, **opts
):
    """Construye el cliente Redis.

    Con Sentinels configurados devuelve el primario descubierto por nombre (R3,
    patrón Cluster), que conmuta solo si el primario cae; sin ellos, el cliente
    de una sola instancia desde REDIS_URL.
    """
    if trigger.redis_sentinel_addrs:
        cls = sentinel_class or Sentinel
        sentinel = cls([_parse_sentinel(a) for a in trigger.redis_sentinel_addrs])
        return sentinel.master_for(trigger.redis_master_name, **opts)
    return factory(trigger.redis_url, **opts)


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ConfigError(f"{name} debe ser un entero >= 1 (recibido: {raw!r})")
    return value


def build_consumer(
    env: Mapping[str, str],
    redis_factory=redis.Redis.from_url,
    s3_factory=boto3.client,
    connect=psycopg.connect,
    heartbeat: Callable[[], object] | None = None,
) -> StreamConsumer:
    """Conecta Redis, MinIO/S3 y PostgreSQL y devuelve el consumidor listo para `run`."""
    settings = Settings.from_env(env)
    trigger = TriggerSettings.from_env(env)
    s3 = s3_factory(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
    )
    client = build_redis(trigger, factory=redis_factory, decode_responses=True)
    repo = VideoRepository(connect(settings.database_url, autocommit=True))
    publish = redis_publisher(client)
    handler = functools.partial(
        _handle, repo=repo, blobs=S3BlobStore(s3, settings.bucket), publish=publish
    )
    on_exhausted = functools.partial(_exhausted, repo=repo, publish=publish)
    return StreamConsumer(
        client,
        handler,
        trigger.consumer,
        count=trigger.count,
        on_exhausted=on_exhausted,
        heartbeat=heartbeat,
    )


def _handle(video_id: str, repo, blobs, publish):
    # Se resuelve en cada llamada para poder sustituirlo en las pruebas.
    return handle_upload(video_id, repo, blobs, publish=publish)


def _exhausted(video_id: str, repo, publish):
    return mark_exhausted(video_id, repo, publish=publish)


def main(env: Mapping[str, str] | None = None, health_factory=None) -> int:
    env = os.environ if env is None else env
    try:
        install_logging("media-worker", env)
        health_settings = HealthSettings.from_env(env)
        consumer = build_consumer(env)
    except LogLevelError as exc:
        print(f"media-worker: {exc}", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(f"media-worker: {exc}", file=sys.stderr)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    state = HealthState(max_age_s=health_settings.max_age_s)
    state.touch()
    if consumer is not None and hasattr(consumer, "heartbeat"):
        consumer.heartbeat = state.touch
    server = (health_factory or HealthServer)(state, port=health_settings.port)
    server.start()
    logger.info(
        "media-worker consumiendo media:uploads; salud en :%d (latido máximo %.0f s)",
        server.port,
        health_settings.max_age_s,
    )
    try:
        consumer.run(stop)
    finally:
        server.stop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
