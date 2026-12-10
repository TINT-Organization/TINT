"""Autorización de MediaMTX (authMethod: http) para la ingesta WHIP (ADR 0039).

MediaMTX llama a este hook antes de aceptar cada publicación o lectura. Reglas:

- **Publicar** (``publish`` por ``webrtc``): el camino es el id de la sala y el Bearer de OBS debe
  ser un ticket ``tint:stream`` de **host** para **esa** sala. La firma no se verifica aquí: el
  hook no tiene ``JWT_SECRET`` (mínimo privilegio, ADR 0030). Se la pregunta a stream-core con
  ``GET /api/v1/stream/rooms/{sala}/ice-servers``, que valida firma, emisor, audiencia,
  caducidad, sala y que la sala tenga transmisión habilitada. Si responde 200, los claims del
  token son auténticos y el rol se lee de ellos.
- **Leer** (``read`` por ``rtsp``): solo el adaptador de este mismo contenedor (loopback). Nadie
  de fuera puede ver la transmisión por MediaMTX: los espectadores entran por stream-core (WHEP).
- Todo lo demás se niega (falla cerrado).

Si se acepta una publicación, el ticket se guarda en ``TOKENS_DIR/<sala>`` (modo 600) para que
``publish.sh`` lo presente a stream-core: el adaptador publica con el mismo ticket del host y no
emite credenciales propias.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LOOPBACK = {"127.0.0.1", "::1"}

Verifier = Callable[[str, str], int]


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


def token_claims(token: str) -> dict | None:
    """Payload de un JWT **sin verificar la firma** (solo se usa tras validarlo stream-core)."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return None
    return claims if isinstance(claims, dict) else None


def stream_core_verifier(base_url: str, timeout: float = 3.0) -> Verifier:
    """Pregunta a stream-core si el ticket vale para la sala.

    Devuelve el código HTTP, o 0 si stream-core no responde.
    """

    def verify(room: str, token: str) -> int:
        req = urllib.request.Request(
            f"{base_url}/api/v1/stream/rooms/{room}/ice-servers",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310 (URL interna fija)
                return res.status
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0

    return verify


def decide(req: dict, verify: Verifier) -> Decision:
    action = req.get("action")
    protocol = req.get("protocol")
    path = req.get("path") or ""

    if action == "read" and protocol == "rtsp":
        if req.get("ip") in LOOPBACK:
            return Decision(True, "adaptador interno")
        return Decision(False, "lectura externa")

    if action != "publish" or protocol != "webrtc":
        return Decision(False, f"acción no permitida: {action}/{protocol}")
    if not ROOM_RE.match(path):
        return Decision(False, "sala inválida")
    token = req.get("token") or ""
    if not token:
        return Decision(False, "falta el ticket")
    claims = token_claims(token)
    if claims is None:
        return Decision(False, "ticket ilegible")
    if claims.get("room_id") != path:
        return Decision(False, "el ticket es de otra sala")
    if claims.get("role") != "host":
        return Decision(False, "solo el host puede transmitir")

    status = verify(path, token)
    if status == 200:
        return Decision(True, "host verificado por stream-core")
    if status == 0:
        return Decision(False, "stream-core no responde")
    return Decision(False, f"stream-core rechazó el ticket ({status})")


def store_token(tokens_dir: Path, room: str, token: str) -> Path:
    """Guarda el ticket de la sala para publish.sh (solo lectura del dueño)."""
    tokens_dir.mkdir(parents=True, exist_ok=True)
    target = tokens_dir / room
    tmp = target.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.replace(tmp, target)
    return target
