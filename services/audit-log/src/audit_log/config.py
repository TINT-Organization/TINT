"""Configuración desde variables de entorno (sin secretos por defecto: falla cerrado)."""

from __future__ import annotations

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field

import redis
from redis.sentinel import Sentinel

from audit_log.health import DEFAULT_PORT


def _split_addrs(raw: str) -> tuple[str, ...]:
    """Divide una lista host:puerto separada por coma, recortando los huecos."""
    return tuple(part.strip() for part in raw.split(",") if part.strip())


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
    settings: Settings, *, factory=redis.Redis.from_url, sentinel_class=Sentinel, **opts
):
    """Construye el cliente Redis.

    Con Sentinels configurados devuelve el primario descubierto por nombre (R3,
    patrón Cluster), que conmuta solo si el primario cae; sin ellos, el cliente
    de una sola instancia desde REDIS_URL. Las opciones (p. ej. decode_responses)
    se aplican en ambos modos.
    """
    if settings.redis_sentinel_addrs:
        sentinel = sentinel_class([_parse_sentinel(a) for a in settings.redis_sentinel_addrs])
        return sentinel.master_for(settings.redis_master_name, **opts)
    return factory(settings.redis_url, **opts)


class ConfigError(Exception):
    """Faltan variables obligatorias o tienen un valor inválido."""


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    redis_url: str = "redis://localhost:6379"
    # Modo Sentinel (R3, patrón Cluster): lista host:puerto; vacía = una sola instancia.
    redis_sentinel_addrs: tuple[str, ...] = ()
    redis_master_name: str = "mymaster"
    port: int = DEFAULT_PORT
    consumer: str = field(default_factory=socket.gethostname)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        if not env.get("DATABASE_URL"):
            raise ConfigError("faltan variables de entorno: DATABASE_URL")

        optional: dict = {}
        if env.get("REDIS_URL"):
            optional["redis_url"] = env["REDIS_URL"]
        sentinels = _split_addrs(env.get("REDIS_SENTINEL_ADDRS", ""))
        if sentinels:
            optional["redis_sentinel_addrs"] = sentinels
            # En modo Sentinel el nombre del primario es obligatorio (falla cerrado).
            name = env.get("REDIS_MASTER_NAME", "mymaster").strip()
            if not name:
                raise ConfigError("REDIS_MASTER_NAME es obligatorio en modo Sentinel")
            optional["redis_master_name"] = name
        elif env.get("REDIS_MASTER_NAME"):
            optional["redis_master_name"] = env["REDIS_MASTER_NAME"].strip()
        # Nombre estable por réplica: al reiniciar recupera sus propios pendientes.
        if env.get("AUDIT_LOG_CONSUMER"):
            optional["consumer"] = env["AUDIT_LOG_CONSUMER"]
        if env.get("AUDIT_LOG_PORT"):
            port = env["AUDIT_LOG_PORT"]
            if not port.isdigit() or not 0 < int(port) < 65536:
                raise ConfigError(f"AUDIT_LOG_PORT inválido: {port!r}")
            optional["port"] = int(port)
        return cls(database_url=env["DATABASE_URL"], **optional)
