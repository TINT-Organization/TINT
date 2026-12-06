from datetime import timedelta

import pytest

from analytics.config import ConfigError, Settings

SECRET = "a3f1c9e07b5d42e8a6c1f0b9d7e3a5c2"  # 32 bytes, sin marcadores de ejemplo
ENV = {"DATABASE_URL": "postgresql://u:p@db:5432/tint", "JWT_SECRET": SECRET}


def test_defaults():
    settings = Settings.from_env(ENV)
    assert settings.database_url == ENV["DATABASE_URL"]
    assert settings.jwt_secret == SECRET
    assert settings.jwt_issuer == "tint-identity"
    assert settings.jwt_audience == "tint:analytics"
    assert settings.jwt_legacy_audience is None, "sin JWT_LEGACY_AUDIENCE no hay audiencia legada"
    assert settings.redis_url == "redis://localhost:6379"
    assert settings.port == 8084
    assert settings.allowed_origins == ("http://localhost:5173",)
    assert settings.consumer
    assert settings.room_grace == timedelta(hours=12)
    assert settings.timezone == "America/Bogota"
    assert settings.admin_password is None
    assert SECRET not in repr(settings)
    assert "u:p" not in repr(settings)


def test_overrides():
    settings = Settings.from_env(
        {
            **ENV,
            "JWT_ISSUER": "iss",
            "JWT_AUDIENCE": "aud",
            "JWT_LEGACY_AUDIENCE": "tint:room",
            "REDIS_URL": "redis://redis:6379",
            "ANALYTICS_PORT": "9000",
            "ANALYTICS_ALLOWED_ORIGINS": " http://a.test , ,http://b.test ",
            "ANALYTICS_CONSUMER": "analytics-1",
            "ANALYTICS_ROOM_GRACE_HOURS": "0",
            "ANALYTICS_TIMEZONE": "UTC",
            "ANALYTICS_ADMIN_PASSWORD": "clave-del-grupo",
        }
    )
    assert (settings.jwt_issuer, settings.jwt_audience) == ("iss", "aud")
    assert settings.jwt_legacy_audience == "tint:room"
    assert settings.redis_url == "redis://redis:6379"
    assert settings.port == 9000
    assert settings.allowed_origins == ("http://a.test", "http://b.test")
    assert settings.consumer == "analytics-1"
    assert settings.room_grace == timedelta(0)
    assert settings.timezone == "UTC"
    assert settings.admin_password == "clave-del-grupo"
    assert "clave-del-grupo" not in repr(settings)


@pytest.mark.parametrize("missing", ["DATABASE_URL", "JWT_SECRET"])
def test_required_variables(missing):
    env = {k: v for k, v in ENV.items() if k != missing}
    with pytest.raises(ConfigError, match=missing):
        Settings.from_env(env)


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_invalid_port(port):
    with pytest.raises(ConfigError, match="ANALYTICS_PORT"):
        Settings.from_env({**ENV, "ANALYTICS_PORT": port})


@pytest.mark.parametrize("hours", ["doce", "-1", "1.5"])
def test_invalid_room_grace(hours):
    with pytest.raises(ConfigError, match="ANALYTICS_ROOM_GRACE_HOURS"):
        Settings.from_env({**ENV, "ANALYTICS_ROOM_GRACE_HOURS": hours})


def test_reads_os_environ_by_default(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    assert Settings.from_env().jwt_secret == SECRET


def test_empty_legacy_audience_is_disabled():
    settings = Settings.from_env({**ENV, "JWT_LEGACY_AUDIENCE": ""})
    assert settings.jwt_legacy_audience is None


@pytest.mark.parametrize("legacy", ["   ", "\t\n"])
def test_blank_legacy_audience_is_disabled(legacy):
    assert Settings.from_env({**ENV, "JWT_LEGACY_AUDIENCE": legacy}).jwt_legacy_audience is None


def test_audiences_are_trimmed():
    settings = Settings.from_env(
        {**ENV, "JWT_AUDIENCE": " tint:analytics\n", "JWT_LEGACY_AUDIENCE": "  tint:room "}
    )
    assert settings.jwt_audience == "tint:analytics"
    assert settings.jwt_legacy_audience == "tint:room"


def test_unset_audience_uses_the_service_default():
    assert Settings.from_env(ENV).jwt_audience == "tint:analytics"


@pytest.mark.parametrize("audience", ["", "   ", "\t"])
def test_blank_audience_is_a_configuration_error(audience):
    # Definida pero vacía es un error de despliegue: no se cae en silencio al valor por defecto.
    with pytest.raises(ConfigError, match="JWT_AUDIENCE"):
        Settings.from_env({**ENV, "JWT_AUDIENCE": audience})


# --- JWT_SECRET débil o de ejemplo: no arranca ----------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "   ",
        "\t\n",
        "k3y-d3bil",
        "a" * 31,
        " " + "b" * 31 + "  ",  # 31 bytes útiles: los espacios no cuentan
        "dev-secret-change-in-prod-0123456789abcdef",
        "DEV-SECRET-CHANGE-IN-PROD-0123456789ABCDEF",
        "x" * 32 + "Change-Me",
        "x" * 32 + "changeme",
        "CHANGEME" + "y" * 32,
    ],
)
def test_weak_or_example_jwt_secret_refuses_to_start(secret):
    with pytest.raises(ConfigError, match="JWT_SECRET") as excinfo:
        Settings.from_env({**ENV, "JWT_SECRET": secret})
    # El motivo sí, el valor nunca.
    if secret.strip():
        assert secret.strip() not in str(excinfo.value)


def test_jwt_secret_length_counts_bytes():
    # 11 caracteres de 3 bytes (33 bytes): suficiente aunque tenga menos de 32 caracteres.
    assert Settings.from_env({**ENV, "JWT_SECRET": "€" * 11}).jwt_secret == "€" * 11


def test_jwt_secret_of_exactly_32_bytes_is_accepted():
    assert Settings.from_env({**ENV, "JWT_SECRET": "z" * 32}).jwt_secret == "z" * 32
