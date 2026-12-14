"""Modo Sentinel del cliente Redis (R3, patrón Cluster)."""

from __future__ import annotations

import pytest

from media_worker import __main__ as entry
from media_worker.config import ConfigError


def test_trigger_sin_sentinel():
    """Sin REDIS_SENTINEL_ADDRS, el modo Sentinel queda desactivado."""
    t = entry.TriggerSettings.from_env({"REDIS_URL": "redis://redis:6379"})
    assert t.redis_sentinel_addrs == ()
    assert t.redis_master_name == "mymaster"


def test_trigger_con_sentinel():
    """La lista de Sentinels se divide y recorta; REDIS_MASTER_NAME se respeta."""
    t = entry.TriggerSettings.from_env(
        {
            "REDIS_SENTINEL_ADDRS": "s1:26379, s2:26379 ,s3:26379",
            "REDIS_MASTER_NAME": "tint-primary",
        }
    )
    assert t.redis_sentinel_addrs == ("s1:26379", "s2:26379", "s3:26379")
    assert t.redis_master_name == "tint-primary"


def test_trigger_sentinel_sin_nombre_falla():
    """Sentinels con REDIS_MASTER_NAME vacío no arranca (falla cerrado)."""
    with pytest.raises(ConfigError):
        entry.TriggerSettings.from_env(
            {"REDIS_SENTINEL_ADDRS": "s1:26379", "REDIS_MASTER_NAME": ""}
        )


def test_build_redis_una_instancia():
    """Sin Sentinels, build_redis usa la fábrica de URL con las opciones dadas."""
    calls = []

    def factory(url, **kwargs):
        calls.append((url, kwargs))
        return "cliente-url"

    t = entry.TriggerSettings.from_env({"REDIS_URL": "redis://redis:6379"})
    client = entry.build_redis(t, factory=factory, decode_responses=True)
    assert client == "cliente-url"
    assert calls == [("redis://redis:6379", {"decode_responses": True})]


def test_build_redis_sentinel():
    """Con Sentinels, build_redis pregunta al Sentinel por el primario del nombre dado."""
    recorded = {}

    class FakeSentinel:
        def __init__(self, sentinels, **kwargs):
            recorded["sentinels"] = sentinels

        def master_for(self, name, **kwargs):
            recorded["name"] = name
            recorded["master_kwargs"] = kwargs
            return "cliente-sentinel"

    t = entry.TriggerSettings.from_env(
        {"REDIS_SENTINEL_ADDRS": "s1:26379, s2:26380", "REDIS_MASTER_NAME": "tint-primary"}
    )
    client = entry.build_redis(t, sentinel_class=FakeSentinel, decode_responses=True)
    assert client == "cliente-sentinel"
    assert recorded["sentinels"] == [("s1", 26379), ("s2", 26380)]
    assert recorded["name"] == "tint-primary"
    assert recorded["master_kwargs"] == {"decode_responses": True}
