"""HTTP interno del centinela (solo red `data`, sin puerto publicado).

- `GET /healthz`: liveness (ADR 0021) con `status`, `service` y el primario elegido.
- `GET /role/{nodo}`: `primary`, `standby`, `fenced` o `unknown`, en texto plano. Lo consulta el
  chequeo externo de pg-router en cada servidor: solo el que dice `primary` recibe tráfico.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .state import Sentinel

logger = logging.getLogger(__name__)


def create_server(host: str, port: int, sentinel: Sentinel) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "tint-pg-sentinel"
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/healthz":
                body = {"status": "ok", "service": "pg-sentinel", **sentinel.snapshot()}
                self._send(200, json.dumps(body).encode(), "application/json; charset=utf-8")
            elif self.path.startswith("/role/"):
                role = sentinel.role(self.path.removeprefix("/role/"))
                self._send(200, role.encode(), "text/plain; charset=utf-8")
            else:
                self._send(404, b'{"error":"no encontrado"}', "application/json; charset=utf-8")

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("%s %s", self.address_string(), format % args)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
