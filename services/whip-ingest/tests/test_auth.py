"""Reglas del hook de autorización de MediaMTX (ADR 0039)."""

import base64
import json
import stat
import urllib.error
from unittest import mock

import pytest

from whip_ingest.auth import (
    decide,
    store_token,
    stream_core_verifier,
    token_claims,
)


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def ticket(room="sala-1", role="host") -> str:
    return f"{b64({'alg': 'HS256'})}.{b64({'room_id': room, 'role': role})}.firma"


def publish(token=None, path="sala-1", **extra) -> dict:
    req = {"action": "publish", "protocol": "webrtc", "path": path, "ip": "172.20.0.4"}
    if token is not None:
        req["token"] = token
    return {**req, **extra}


class Verifier:
    def __init__(self, status=200):
        self.status = status
        self.calls = []

    def __call__(self, room, token):
        self.calls.append((room, token))
        return self.status


# --- Publicar ----------------------------------------------------------------------------


def test_host_of_the_room_verified_by_stream_core_can_publish():
    verify = Verifier(200)
    d = decide(publish(ticket()), verify)
    assert d.allowed
    assert verify.calls == [("sala-1", ticket())]


@pytest.mark.parametrize(
    "req, reason",
    [
        (publish(), "falta el ticket"),
        (publish(""), "falta el ticket"),
        (publish("no-es-un-jwt"), "ticket ilegible"),
        (publish("a.%%%.c"), "ticket ilegible"),
        (publish(f"a.{b64(['lista'])}.c"), "ticket ilegible"),
        (publish(ticket(room="otra")), "el ticket es de otra sala"),
        (publish(ticket(role="participant")), "solo el host puede transmitir"),
        (publish(ticket(), path="../etc"), "sala inválida"),
        (publish(ticket(), path=""), "sala inválida"),
    ],
)
def test_rejected_before_asking_stream_core(req, reason):
    verify = Verifier(200)
    d = decide(req, verify)
    assert not d.allowed
    assert d.reason == reason
    assert verify.calls == [], "no se consulta a stream-core si el ticket ya es inválido"


@pytest.mark.parametrize("status", [401, 403, 404, 410, 503])
def test_stream_core_rejection_denies(status):
    d = decide(publish(ticket()), Verifier(status))
    assert not d.allowed
    assert str(status) in d.reason


def test_stream_core_down_fails_closed():
    d = decide(publish(ticket()), Verifier(0))
    assert not d.allowed
    assert d.reason == "stream-core no responde"


# --- Leer y otras acciones ------------------------------------------------------------------


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1"])
def test_internal_adapter_reads_over_rtsp_on_loopback(ip):
    req = {"action": "read", "protocol": "rtsp", "path": "sala-1", "ip": ip}
    assert decide(req, Verifier()).allowed


@pytest.mark.parametrize(
    "req",
    [
        {"action": "read", "protocol": "rtsp", "path": "sala-1", "ip": "172.20.0.9"},
        {"action": "read", "protocol": "webrtc", "path": "sala-1", "ip": "127.0.0.1"},
        {"action": "publish", "protocol": "rtsp", "path": "sala-1", "token": ticket()},
        {"action": "api", "protocol": "", "path": ""},
        {"action": "playback", "protocol": "", "path": "sala-1"},
        {},
    ],
)
def test_everything_else_is_denied(req):
    assert not decide(req, Verifier(200)).allowed


# --- Utilidades ----------------------------------------------------------------------------


def test_token_claims_reads_payload_without_padding():
    assert token_claims(ticket())["role"] == "host"
    assert token_claims("solo.dos") is None


def test_store_token_is_owner_only_and_replaces(tmp_path):
    path = store_token(tmp_path / "tokens", "sala-1", "uno")
    store_token(tmp_path / "tokens", "sala-1", "dos")
    assert path.read_text() == "dos"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list((tmp_path / "tokens").glob("*.tmp"))


def test_verifier_calls_ice_servers_with_the_bearer():
    response = mock.MagicMock(status=200)
    response.__enter__.return_value = response
    with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
        assert stream_core_verifier("http://stream-core:8086")("sala-1", "tok") == 200
    req = urlopen.call_args.args[0]
    assert req.full_url == "http://stream-core:8086/api/v1/stream/rooms/sala-1/ice-servers"
    assert req.get_header("Authorization") == "Bearer tok"


def test_verifier_returns_http_error_code():
    err = urllib.error.HTTPError("u", 401, "no", {}, None)
    with mock.patch("urllib.request.urlopen", side_effect=err):
        assert stream_core_verifier("http://x")("sala-1", "tok") == 401


def test_verifier_returns_zero_when_unreachable():
    with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("caído")):
        assert stream_core_verifier("http://x")("sala-1", "tok") == 0
