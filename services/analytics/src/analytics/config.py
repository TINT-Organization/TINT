"""Configuración desde variables de entorno (sin secretos por defecto: falla cerrado)."""

from __future__ import annotations

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

import redis
from redis.sentinel import Sentinel

from analytics.api import DEFAULT_ALLOWED_ORIGINS, DEFAULT_PORT
from analytics.consumer import DEFAULT_ROOM_GRACE, DEFAULT_TIMEZONE


class ConfigError(Exception):
    """Faltan variables obligatorias o tienen un valor inválido."""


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
    de una sola instancia desde REDIS_URL. Las opciones (decode_responses y los
    timeouts de la API) se aplican en ambos modos.
    """
    if settings.redis_sentinel_addrs:
        sentinel = sentinel_class([_parse_sentinel(a) for a in settings.redis_sentinel_addrs])
        return sentinel.master_for(settings.redis_master_name, **opts)
    return factory(settings.redis_url, **opts)


# HS256 con una clave de menos de 32 bytes (RFC 7518 §3.2) o con el marcador de ejemplo de
# `.env.example` permite falsificar tickets de cualquier sala.
MIN_JWT_SECRET_BYTES = 32
EXAMPLE_SECRET_MARKERS = ("change-in-prod", "change-me", "changeme")


def check_jwt_secret(secret: str) -> None:
    """Falla rápido con un `JWT_SECRET` vacío, corto o de ejemplo. El mensaje nunca lo incluye."""
    value = secret.strip()
    if not value:
        raise ConfigError("JWT_SECRET está vacío")
    if len(value.encode()) < MIN_JWT_SECRET_BYTES:
        raise ConfigError(f"JWT_SECRET es demasiado corto (mínimo {MIN_JWT_SECRET_BYTES} bytes)")
    lowered = value.lower()
    if any(marker in lowered for marker in EXAMPLE_SECRET_MARKERS):
        raise ConfigError("JWT_SECRET es el valor de ejemplo: genera uno propio")


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    jwt_secret: str = field(repr=False)
    jwt_issuer: str = "tint-identity"
    # Audiencia propia (ADR 0030): solo se aceptan tickets emitidos para analytics.
    jwt_audience: str = "tint:analytics"
    # Audiencia legada aceptada durante la transición; vacía = desactivada (falla cerrado).
    jwt_legacy_audience: str | None = None
    redis_url: str = "redis://localhost:6379"
    # Modo Sentinel (R3, patrón Cluster): lista host:puerto; vacía = una sola instancia.
    redis_sentinel_addrs: tuple[str, ...] = ()
    redis_master_name: str = "mymaster"
    port: int = DEFAULT_PORT
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS
    consumer: str = field(default_factory=socket.gethostname)
    room_grace: timedelta = DEFAULT_ROOM_GRACE
    # Contraseña compartida del panel de negocio; sin ella la ruta no se sirve.
    admin_password: str | None = field(default=None, repr=False)
    timezone: str = DEFAULT_TIMEZONE

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        missing = [name for name in ("DATABASE_URL", "JWT_SECRET") if not env.get(name)]
        if missing:
            raise ConfigError(f"faltan variables de entorno: {', '.join(missing)}")
        check_jwt_secret(env["JWT_SECRET"])

        optional: dict = {}
        # Un espacio o salto de línea de más en el .env haría que ningún ticket coincidiera (o
        # que una legada "vacía" siguiera activa): se recortan. Sin definir = valor por defecto;
        # definida pero vacía = error de despliegue, no se cae en silencio al defecto.
        if "JWT_AUDIENCE" in env:
            audience = env["JWT_AUDIENCE"].strip()
            if not audience:
                raise ConfigError("JWT_AUDIENCE está vacía")
            optional["jwt_audience"] = audience
        # La legada vacía tras recortar = desactivada (falla cerrado).
        legacy = env.get("JWT_LEGACY_AUDIENCE", "").strip()
        if legacy:
            optional["jwt_legacy_audience"] = legacy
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
        for var, attr in (
            ("JWT_ISSUER", "jwt_issuer"),
            ("REDIS_URL", "redis_url"),
            # Nombre estable por réplica: al reiniciar recupera sus propios pendientes.
            ("ANALYTICS_CONSUMER", "consumer"),
            # Zona horaria (nombre IANA) del corte del día en DAU/MAU; la resuelve PostgreSQL.
            ("ANALYTICS_TIMEZONE", "timezone"),
            ("ANALYTICS_ADMIN_PASSWORD", "admin_password"),
        ):
            if env.get(var):
                optional[attr] = env[var]
        if env.get("ANALYTICS_PORT"):
            port = env["ANALYTICS_PORT"]
            if not port.isdigit() or not 0 < int(port) < 65536:
                raise ConfigError(f"ANALYTICS_PORT inválido: {port!r}")
            optional["port"] = int(port)
        if env.get("ANALYTICS_ROOM_GRACE_HOURS"):
            hours = env["ANALYTICS_ROOM_GRACE_HOURS"]
            if not hours.isdigit():
                raise ConfigError(f"ANALYTICS_ROOM_GRACE_HOURS inválido: {hours!r}")
            optional["room_grace"] = timedelta(hours=int(hours))
        if env.get("ANALYTICS_ALLOWED_ORIGINS"):
            origins = [o.strip() for o in env["ANALYTICS_ALLOWED_ORIGINS"].split(",")]
            optional["allowed_origins"] = tuple(o for o in origins if o)
        return cls(database_url=env["DATABASE_URL"], jwt_secret=env["JWT_SECRET"], **optional)
