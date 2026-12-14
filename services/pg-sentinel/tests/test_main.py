"""Bucle del centinela: observar, decidir, ejecutar y registrar."""

import io
import json
import logging

import pytest

import pg_sentinel.__main__ as entry
from pg_sentinel.config import Config
from pg_sentinel.loop import tick
from pg_sentinel.state import NodeStatus, Promote, Sentinel, SetSync

NODES = ("postgres", "postgres-replica")


class FakeNodes:
    def __init__(self, statuses, fail=()):
        self.statuses = statuses
        self.applied = []
        self.fail = set(fail)

    def observe(self, name):
        return self.statuses[name]

    def apply(self, action):
        if type(action) in self.fail:
            raise RuntimeError("falló")
        self.applied.append(action)


def healthy():
    return {
        "postgres": NodeStatus("postgres", True, False, 1, True, 1, 1),
        "postgres-replica": NodeStatus("postgres-replica", True, True),
    }


def lost():
    return {
        "postgres": NodeStatus("postgres", False, error="refused"),
        "postgres-replica": NodeStatus("postgres-replica", True, True),
    }


def test_tick_runs_the_actions_and_logs_the_promotion(caplog):
    sentinel = Sentinel(NODES, fail_threshold=1)
    nodes = FakeNodes(healthy())
    tick(sentinel, nodes)
    nodes.statuses = lost()
    with caplog.at_level(logging.INFO):
        tick(sentinel, nodes)
    assert nodes.applied == [Promote("postgres-replica", previous="postgres")]
    assert any("promovido" in r.getMessage() for r in caplog.records)


def test_a_failed_promotion_is_rolled_back(caplog):
    sentinel = Sentinel(NODES, fail_threshold=1)
    nodes = FakeNodes(healthy(), fail={Promote})
    tick(sentinel, nodes)
    nodes.statuses = lost()
    tick(sentinel, nodes)
    assert sentinel.primary == "postgres"
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_a_failed_side_action_is_logged_and_retried_next_tick(caplog):
    sentinel = Sentinel(NODES)
    statuses = healthy()
    statuses["postgres"] = NodeStatus("postgres", True, False, 1, False, 1, 0)
    nodes = FakeNodes(statuses, fail={SetSync})
    tick(sentinel, nodes)
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    nodes.fail.clear()
    tick(sentinel, nodes)
    assert nodes.applied == [SetSync("postgres", enabled=True)]


def test_waiting_for_a_safe_candidate_is_warned(caplog):
    sentinel = Sentinel(NODES, fail_threshold=1)
    statuses = healthy()
    statuses["postgres"] = NodeStatus("postgres", True, False, 1, True, 1, 0)
    nodes = FakeNodes(statuses)
    tick(sentinel, nodes)
    nodes.statuses = lost()
    with caplog.at_level(logging.WARNING):
        tick(sentinel, nodes)
    assert any("sin candidato" in r.getMessage() for r in caplog.records)


def test_main_rejects_a_bad_configuration(capsys):
    assert entry.main({"POSTGRES_USER": "tint"}) == 2
    assert "POSTGRES_PASSWORD" in capsys.readouterr().err


def test_main_rejects_a_bad_log_level(capsys):
    env = {"POSTGRES_USER": "t", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d", "LOG_LEVEL": "loud"}
    assert entry.main(env) == 2


def test_main_runs_until_stopped(monkeypatch):
    env = {"POSTGRES_USER": "t", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d", "SENTINEL_PORT": "0"}
    seen = {}

    def fake_run(config, sentinel, nodes, stop):
        seen["config"] = config
        seen["nodes"] = nodes
        stop.set()

    monkeypatch.setattr(entry, "run_forever", fake_run)
    monkeypatch.setattr(entry, "install_logging", lambda service, env: None)
    monkeypatch.setattr(entry.signal, "signal", lambda *args: None)
    assert entry.main(env) == 0
    assert isinstance(seen["config"], Config)
    assert seen["config"].port == 0


def test_run_forever_ticks_until_the_stop_event(monkeypatch):
    import threading

    from pg_sentinel.loop import run_forever

    stop = threading.Event()
    nodes = FakeNodes(healthy())
    sentinel = Sentinel(NODES)
    calls = []

    def counting_tick(s, n):
        calls.append(1)
        if len(calls) == 3:
            stop.set()

    monkeypatch.setattr("pg_sentinel.loop.tick", counting_tick)
    config = Config.from_env(
        {
            "POSTGRES_USER": "t",
            "POSTGRES_PASSWORD": "p",
            "POSTGRES_DB": "d",
            "SENTINEL_INTERVAL_S": "0.01",
        }
    )
    run_forever(config, sentinel, nodes, stop)
    assert len(calls) == 3


def test_run_forever_survives_an_unexpected_error(monkeypatch, caplog):
    import threading

    from pg_sentinel.loop import run_forever

    stop = threading.Event()
    calls = []

    def boom(s, n):
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        raise ValueError("inesperado")

    monkeypatch.setattr("pg_sentinel.loop.tick", boom)
    config = Config.from_env(
        {
            "POSTGRES_USER": "t",
            "POSTGRES_PASSWORD": "p",
            "POSTGRES_DB": "d",
            "SENTINEL_INTERVAL_S": "0.01",
        }
    )
    run_forever(config, Sentinel(NODES), FakeNodes(healthy()), stop)
    assert len(calls) == 2
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_json_logs(monkeypatch):
    from pg_sentinel.logging_config import install_logging

    stream = io.StringIO()
    install_logging("pg-sentinel", {"LOG_LEVEL": "info"}, stream=stream)
    logging.getLogger("x").info("hola", extra={"node": "postgres"})
    line = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert line["service"] == "pg-sentinel" and line["message"] == "hola"
    assert line["level"] == "info" and line["node"] == "postgres"
    try:
        raise RuntimeError("x")
    except RuntimeError:
        logging.getLogger("x").exception("falla")
    assert "error" in json.loads(stream.getvalue().strip().splitlines()[-1])
    logging.getLogger().handlers.clear()


@pytest.mark.parametrize("level", ["", "debug", "WARN", "error"])
def test_log_levels(level):
    from pg_sentinel.logging_config import parse_level

    assert parse_level(level) in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR)
