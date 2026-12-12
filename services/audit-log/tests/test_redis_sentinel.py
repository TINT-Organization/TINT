"""Modo Sentinel del cliente Redis (R3, patrón Cluster)."""

from __future__ import annotations

import pytest

from audit_log.config import ConfigError, Settings, build_redis


def test_settings_sin_sentinel():
    """Sin REDIS_SENTINEL_ADDRS, el modo Sentinel queda desactivado."""
    s = Settings.from_env({"DATABASE_URL": "postgresql://u:p@db/tint"})
    assert s.redis_sentinel_addrs == ()
    assert s.redis_master_name == "mymaster"


def test_settings_con_sentinel():
    """La lista de Sentinels se divide y recorta; REDIS_MASTER_NAME se respeta."""
    s = Settings.from_env(
        {
            "DATABASE_URL": "postgresql://u:p@db/tint",
            "REDIS_SENTINEL_ADDRS": "s1:26379, s2:26379 ,s3:26379",
            "REDIS_MASTER_NAME": "tint-primary",
        }
    )
    assert s.redis_sentinel_addrs == ("s1:26379", "s2:26379", "s3:26379")
    assert s.redis_master_name == "tint-primary"


def test_settings_sentinel_sin_nombre_falla():
    """Sentinels con REDIS_MASTER_NAME vacío no arranca (falla cerrado)."""
    with pytest.raises(ConfigError):
        Settings.from_env(
            {
                "DATABASE_URL": "postgresql://u:p@db/tint",
                "REDIS_SENTINEL_ADDRS": "s1:26379",
                "REDIS_MASTER_NAME": "",
            }
        )


def test_build_redis_una_instancia():
    """Sin Sentinels, build_redis usa la fábrica de URL con las opciones dadas."""
    calls = []

    def factory(url, **kwargs):
        calls.append((url, kwargs))
        return "cliente-url"

    s = Settings.from_env(
        {"DATABASE_URL": "postgresql://u:p@db/tint", "REDIS_URL": "redis://redis:6379"}
    )
    client = build_redis(s, factory=factory, decode_responses=True)
    assert client == "cliente-url"
    assert calls == [("redis://redis:6379", {"decode_responses": True})]


def test_build_redis_sentinel():
    """Con Sentinels, build_redis pregunta al Sentinel por el primario del nombre dado."""
    recorded = {}

    class FakeSentinel:
        def __init__(self, sentinels, **kwargs):
            recorded["sentinels"] = sentinels
            recorded["init_kwargs"] = kwargs

        def master_for(self, name, **kwargs):
            recorded["name"] = name
            recorded["master_kwargs"] = kwargs
            return "cliente-sentinel"

    s = Settings.from_env(
        {
            "DATABASE_URL": "postgresql://u:p@db/tint",
            "REDIS_SENTINEL_ADDRS": "s1:26379, s2:26380",
            "REDIS_MASTER_NAME": "tint-primary",
        }
    )
    client = build_redis(s, sentinel_class=FakeSentinel, decode_responses=True)
    assert client == "cliente-sentinel"
    assert recorded["sentinels"] == [("s1", 26379), ("s2", 26380)]
    assert recorded["name"] == "tint-primary"
    assert recorded["master_kwargs"] == {"decode_responses": True}
