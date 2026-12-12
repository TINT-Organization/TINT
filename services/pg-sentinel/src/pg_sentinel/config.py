"""Variables de entorno del centinela. Un valor inválido impide el arranque."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


class ConfigError(ValueError):
    """Configuración inválida o incompleta."""


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _required(env: Mapping[str, str], key: str) -> str:
    value = (env.get(key) or "").strip()
    if not value:
        raise ConfigError(f"{key} es obligatoria")
    return value


def _positive(env: Mapping[str, str], key: str, default: str, kind: type) -> float | int:
    raw = env.get(key) or default
    try:
        value = kind(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} inválida: {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{key} debe ser mayor que 0: {raw!r}")
    return value


@dataclass(frozen=True)
class Config:
    user: str
    password: str
    dbname: str
    nodes: tuple[str, ...]
    interval_s: float
    fail_threshold: int
    connect_timeout_s: float
    require_sync: bool
    port: int

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        nodes = tuple(
            n.strip() for n in (env.get("SENTINEL_NODES") or "postgres,postgres-replica").split(",")
        )
        nodes = tuple(n for n in nodes if n)
        if len(nodes) < 2 or len(set(nodes)) != len(nodes):
            raise ConfigError("SENTINEL_NODES necesita al menos dos nodos distintos")

        raw_sync = (env.get("SENTINEL_REQUIRE_SYNC") or "true").strip().lower()
        if raw_sync not in _TRUE | _FALSE:
            raise ConfigError(f"SENTINEL_REQUIRE_SYNC inválida: {raw_sync!r}")

        raw_port = env.get("SENTINEL_PORT") or "8090"
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise ConfigError(f"SENTINEL_PORT inválida: {raw_port!r}") from exc
        if not 0 <= port <= 65535:
            raise ConfigError(f"SENTINEL_PORT fuera de rango: {raw_port!r}")

        return cls(
            user=_required(env, "POSTGRES_USER"),
            password=_required(env, "POSTGRES_PASSWORD"),
            dbname=_required(env, "POSTGRES_DB"),
            nodes=nodes,
            interval_s=float(_positive(env, "SENTINEL_INTERVAL_S", "1", float)),
            fail_threshold=int(_positive(env, "SENTINEL_FAIL_THRESHOLD", "3", int)),
            connect_timeout_s=float(_positive(env, "SENTINEL_CONNECT_TIMEOUT_S", "1", float)),
            require_sync=raw_sync in _TRUE,
            port=port,
        )
