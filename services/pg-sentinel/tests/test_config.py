import pytest

from pg_sentinel.config import Config, ConfigError

BASE = {"POSTGRES_USER": "tint", "POSTGRES_PASSWORD": "pw", "POSTGRES_DB": "tint"}


def test_defaults():
    config = Config.from_env(BASE)
    assert config.nodes == ("postgres", "postgres-replica")
    assert config.interval_s == 1.0
    assert config.fail_threshold == 3
    assert config.connect_timeout_s == 1.0
    assert config.require_sync is True
    assert config.port == 8090


def test_overrides():
    config = Config.from_env(
        {
            **BASE,
            "SENTINEL_NODES": " a , b ,c",
            "SENTINEL_INTERVAL_S": "0.5",
            "SENTINEL_FAIL_THRESHOLD": "5",
            "SENTINEL_CONNECT_TIMEOUT_S": "2",
            "SENTINEL_REQUIRE_SYNC": "false",
            "SENTINEL_PORT": "9000",
        }
    )
    assert config.nodes == ("a", "b", "c")
    assert (config.interval_s, config.fail_threshold, config.connect_timeout_s) == (0.5, 5, 2.0)
    assert config.require_sync is False
    assert config.port == 9000


@pytest.mark.parametrize("missing", ["POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"])
def test_credentials_are_required(missing):
    env = {k: v for k, v in BASE.items() if k != missing}
    with pytest.raises(ConfigError, match=missing):
        Config.from_env(env)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SENTINEL_NODES", "solo"),
        ("SENTINEL_NODES", "a,a"),
        ("SENTINEL_INTERVAL_S", "0"),
        ("SENTINEL_INTERVAL_S", "x"),
        ("SENTINEL_FAIL_THRESHOLD", "0"),
        ("SENTINEL_CONNECT_TIMEOUT_S", "-1"),
        ("SENTINEL_REQUIRE_SYNC", "quizas"),
        ("SENTINEL_PORT", "70000"),
    ],
)
def test_invalid_values_fail_at_startup(key, value):
    with pytest.raises(ConfigError, match=key):
        Config.from_env({**BASE, key: value})
