"""Arranque: `python -m pg_sentinel`. Valida el entorno, sirve el HTTP interno y corre el bucle."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from collections.abc import Mapping

from .config import Config, ConfigError
from .http import create_server
from .logging_config import LogLevelError, install_logging
from .loop import run_forever
from .nodes import NodeClient
from .state import Sentinel

logger = logging.getLogger("pg_sentinel")


def main(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        install_logging("pg-sentinel", env)
        config = Config.from_env(env)
    except (ConfigError, LogLevelError) as exc:
        print(f"pg-sentinel: {exc}", file=sys.stderr)
        return 2

    sentinel = Sentinel(config.nodes, config.fail_threshold, config.require_sync)
    nodes = NodeClient(
        user=config.user,
        password=config.password,
        dbname=config.dbname,
        connect_timeout=config.connect_timeout_s,
    )
    server = create_server("0.0.0.0", config.port, sentinel)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    logger.info(
        "centinela iniciado",
        extra={
            "nodes": list(config.nodes),
            "interval_s": config.interval_s,
            "fail_threshold": config.fail_threshold,
            "require_sync": config.require_sync,
        },
    )
    try:
        run_forever(config, sentinel, nodes, stop)
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
