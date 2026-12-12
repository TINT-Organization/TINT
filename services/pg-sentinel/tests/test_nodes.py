"""Consultas y órdenes a cada nodo de PostgreSQL (con dobles de psycopg)."""

import pytest
from fakes import FakeConnection, FakeConnector

from pg_sentinel.nodes import OBSERVE_SQL, NodeClient
from pg_sentinel.state import Fence, Promote, SetSync


def client(conns):
    connector = FakeConnector(conns)
    return NodeClient(
        user="tint", password="pw", dbname="tint", connect_timeout=1.0, connect=connector
    ), connector


def test_observe_a_primary():
    conn = FakeConnection(rows={OBSERVE_SQL: (False, 2, "*", 1, 1)})
    nodes, connector = client({"postgres": conn})
    status = nodes.observe("postgres")
    assert status.reachable and status.in_recovery is False
    assert status.timeline == 2
    assert status.sync_enabled is True
    assert (status.streaming_standbys, status.sync_standbys) == (1, 1)
    call = connector.calls[0]
    assert call["host"] == "postgres" and call["port"] == 5432
    assert call["connect_timeout"] == 1 and call["autocommit"] is True
    assert call["application_name"] == "pg-sentinel"


def test_observe_a_standby():
    conn = FakeConnection(rows={OBSERVE_SQL: (True, None, "*", 0, 0)})
    nodes, _ = client({"postgres-replica": conn})
    status = nodes.observe("postgres-replica")
    assert status.reachable and status.in_recovery is True
    assert status.timeline is None


def test_empty_sync_names_mean_async():
    conn = FakeConnection(rows={OBSERVE_SQL: (False, 1, "", 0, 0)})
    nodes, _ = client({"postgres": conn})
    assert nodes.observe("postgres").sync_enabled is False


def test_an_unreachable_node_is_reported_not_raised():
    nodes, _ = client({})
    status = nodes.observe("postgres")
    assert status.reachable is False
    assert "translate host name" in status.error


def test_a_hung_observation_gives_up_after_the_timeout():
    """Docker no responde el DNS de un contenedor matado (timeout, no NXDOMAIN) y libpq no acota
    la resolución con connect_timeout: sin este tope cada chequeo tardaba ~5 s (RTO de 16 s)."""
    import time

    def hanging(**kwargs):
        time.sleep(3)
        raise OSError("tarde")

    nodes = NodeClient(user="t", password="p", dbname="d", connect_timeout=0.2, connect=hanging)
    started = time.monotonic()
    status = nodes.observe("postgres")
    assert time.monotonic() - started < 1.0
    assert status.reachable is False
    assert "sin respuesta" in status.error


def test_a_query_error_counts_as_unreachable():
    conn = FakeConnection(errors={OBSERVE_SQL: RuntimeError("the database system is starting up")})
    nodes, _ = client({"postgres": conn})
    assert nodes.observe("postgres").reachable is False


def test_promote_waits_and_resets_the_settings():
    conn = FakeConnection(rows={"pg_promote": (True,)})
    nodes, _ = client({"postgres-replica": conn})
    nodes.apply(Promote("postgres-replica", previous="postgres"))
    sql = "\n".join(conn.executed)
    assert "SELECT pg_promote(true, 10)" in sql
    # El standby trae synchronous_standby_names del primario (pg_basebackup copia auto.conf).
    assert "ALTER SYSTEM SET synchronous_standby_names = ''" in sql
    assert "ALTER SYSTEM RESET default_transaction_read_only" in sql
    assert sql.index("pg_promote") < sql.index("pg_reload_conf")


def test_a_promotion_that_does_not_finish_raises():
    conn = FakeConnection(rows={"pg_promote": (False,)})
    nodes, _ = client({"postgres-replica": conn})
    with pytest.raises(RuntimeError):
        nodes.apply(Promote("postgres-replica", previous="postgres"))


@pytest.mark.parametrize(("enabled", "value"), [(True, "'*'"), (False, "''")])
def test_set_sync(enabled, value):
    conn = FakeConnection()
    nodes, _ = client({"postgres": conn})
    nodes.apply(SetSync("postgres", enabled=enabled))
    assert conn.executed[0] == f"ALTER SYSTEM SET synchronous_standby_names = {value}"
    assert conn.executed[1] == "SELECT pg_reload_conf()"


def test_fence_makes_the_node_read_only_and_drops_its_clients():
    conn = FakeConnection()
    nodes, _ = client({"postgres": conn})
    nodes.apply(Fence("postgres"))
    sql = "\n".join(conn.executed)
    assert "ALTER SYSTEM SET default_transaction_read_only = on" in sql
    assert "pg_reload_conf" in sql
    assert "pg_terminate_backend" in sql and "client backend" in sql


def test_unknown_actions_are_rejected():
    nodes, _ = client({})
    with pytest.raises(TypeError):
        nodes.apply(object())
