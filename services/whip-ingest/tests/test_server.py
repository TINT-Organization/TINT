"""Servidor del hook: contrato con MediaMTX (POST /auth) y salud (GET /healthz)."""

import base64
import json
import logging
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from whip_ingest.server import JsonFormatter, make_handler, mediamtx_up


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


TICKET = f"{b64({'alg': 'HS256'})}.{b64({'room_id': 'sala-1', 'role': 'host'})}.firma"


@pytest.fixture
def server(tmp_path):
    state = {"healthy": True, "status": 200}
    handler = make_handler(
        lambda room, token: state["status"], tmp_path, health=lambda: state["healthy"]
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", state, tmp_path
    httpd.shutdown()


def call(url, method="GET", body=None):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_auth_allows_the_host_and_stores_the_ticket(server):
    base, _, tokens = server
    body = {"action": "publish", "protocol": "webrtc", "path": "sala-1", "token": TICKET}
    assert call(f"{base}/auth", "POST", body) == (200, {"allowed": True})
    assert (tokens / "sala-1").read_text() == TICKET


def test_auth_denies_with_401_and_stores_nothing(server):
    base, state, tokens = server
    state["status"] = 401
    body = {"action": "publish", "protocol": "webrtc", "path": "sala-1", "token": TICKET}
    assert call(f"{base}/auth", "POST", body) == (401, {"allowed": False})
    assert not (tokens / "sala-1").exists()


def test_internal_read_is_allowed_without_storing(server):
    base, _, tokens = server
    body = {"action": "read", "protocol": "rtsp", "path": "sala-1", "ip": "127.0.0.1"}
    assert call(f"{base}/auth", "POST", body)[0] == 200
    assert not (tokens / "sala-1").exists()


@pytest.mark.parametrize("raw", [b"no es json", b"[1, 2]"])
def test_auth_rejects_malformed_bodies(server, raw):
    base, _, _ = server
    assert call(f"{base}/auth", "POST", raw)[0] == 400


def test_unknown_paths_are_404(server):
    base, _, _ = server
    assert call(f"{base}/otra", "POST", {})[0] == 404
    assert call(f"{base}/otra")[0] == 404


def test_healthz_reflects_mediamtx(server):
    base, state, _ = server
    assert call(f"{base}/healthz") == (200, {"status": "ok", "service": "whip-ingest"})
    state["healthy"] = False
    assert call(f"{base}/healthz")[0] == 503


def test_mediamtx_up_detects_a_listening_port():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(lambda r, t: 0, None))
    port = httpd.server_address[1]
    assert mediamtx_up(port=port)
    httpd.server_close()
    assert not mediamtx_up(port=port)


def test_json_formatter_adds_the_service_and_fields():
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "acceso rechazado", None, None)
    record.fields = {"reason": "falta el ticket"}
    entry = json.loads(JsonFormatter().format(record))
    assert entry["service"] == "whip-ingest"
    assert entry["level"] == "warning"
    assert entry["reason"] == "falta el ticket"
