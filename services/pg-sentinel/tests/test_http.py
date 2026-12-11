"""`/healthz` (ADR 0021) y `/role/{nodo}`, que consulta el chequeo externo de pg-router."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from pg_sentinel.http import create_server
from pg_sentinel.state import NodeStatus, Sentinel


@pytest.fixture
def served():
    sentinel = Sentinel(("postgres", "postgres-replica"))
    server = create_server("127.0.0.1", 0, sentinel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield sentinel, base
    server.shutdown()
    server.server_close()


def get(url):
    with urllib.request.urlopen(url, timeout=2) as resp:
        return resp.status, resp.headers.get("Content-Type"), resp.read().decode()


def test_healthz_reports_status_service_and_primary(served):
    sentinel, base = served
    sentinel.step(
        {
            "postgres": NodeStatus("postgres", True, False, 1, True, 1, 1),
            "postgres-replica": NodeStatus("postgres-replica", True, True),
        }
    )
    status, ctype, body = get(base + "/healthz")
    assert status == 200 and ctype.startswith("application/json")
    data = json.loads(body)
    assert data["status"] == "ok" and data["service"] == "pg-sentinel"
    assert data["primary"] == "postgres"


def test_role_endpoint(served):
    sentinel, base = served
    assert get(base + "/role/postgres")[2] == "unknown"
    sentinel.step(
        {
            "postgres": NodeStatus("postgres", True, False, 1, True, 1, 1),
            "postgres-replica": NodeStatus("postgres-replica", True, True),
        }
    )
    assert get(base + "/role/postgres")[2] == "primary"
    assert get(base + "/role/postgres-replica")[2] == "standby"


def test_other_paths_are_404(served):
    _, base = served
    with pytest.raises(urllib.error.HTTPError) as err:
        get(base + "/otro")
    assert err.value.code == 404
