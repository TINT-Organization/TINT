"""Servidor HTTP del hook: ``POST /auth`` (MediaMTX) y ``GET /healthz`` (ADR 0021)."""

from __future__ import annotations

import json
import logging
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from whip_ingest.auth import Verifier, decide, store_token, stream_core_verifier

log = logging.getLogger("whip-ingest")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname.lower(),
            "service": "whip-ingest",
            "message": record.getMessage(),
        }
        entry.update(getattr(record, "fields", {}))
        return json.dumps(entry, ensure_ascii=False)


def mediamtx_up(host: str = "127.0.0.1", port: int = 8889) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def make_handler(verify: Verifier, tokens_dir: Path, health=mediamtx_up):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 (API de http.server)
            if self.path != "/healthz":
                self._reply(404, {"error": "not_found"})
                return
            if health():
                self._reply(200, {"status": "ok", "service": "whip-ingest"})
            else:
                self._reply(503, {"status": "unavailable", "service": "whip-ingest"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/auth":
                self._reply(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(req, dict):
                    raise ValueError
            except ValueError:
                self._reply(400, {"error": "bad_request"})
                return
            decision = decide(req, verify)
            fields = {
                "action": req.get("action"),
                "protocol": req.get("protocol"),
                "room_id": req.get("path"),
                "allowed": decision.allowed,
                "reason": decision.reason,
            }
            if decision.allowed and req.get("action") == "publish":
                store_token(tokens_dir, req["path"], req["token"])
            log.log(
                logging.INFO if decision.allowed else logging.WARNING,
                "acceso autorizado" if decision.allowed else "acceso rechazado",
                extra={"fields": fields},
            )
            self._reply(200 if decision.allowed else 401, {"allowed": decision.allowed})

        def log_message(self, *_args) -> None:  # el acceso ya queda en el log JSON
            pass

    return Handler


def main() -> None:  # pragma: no cover (arranque del proceso)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "info").upper(), handlers=[handler])
    verify = stream_core_verifier(os.environ.get("STREAM_CORE_URL", "http://stream-core:8086"))
    tokens_dir = Path(os.environ.get("TOKENS_DIR", "/run/whip-ingest/tokens"))
    # Solo loopback: lo llaman MediaMTX y el healthcheck, ambos dentro de este contenedor.
    server = ThreadingHTTPServer(("127.0.0.1", 9000), make_handler(verify, tokens_dir))
    log.info("hook escuchando en 127.0.0.1:9000 (/auth y /healthz)")
    server.serve_forever()
