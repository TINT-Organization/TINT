#!/usr/bin/env python3
"""Descubrimiento de servicios (ADR 0036, R2) probado y medido por la entrada real.

Levanta un stack reducido y aislado (proyecto de Compose `tintdiscovery`, sin nombres ni puertos que
choquen con `make up`): nginx, Caddy, dos réplicas de identity-api con sus almacenes, Consul,
consul-init y el registrador. Con un flujo constante de `GET /api/v1/healthz` por
https://localhost:18443 (a través de nginx y Caddy, como un cliente real), cada fase provoca un
cambio y mide lo que ve el cliente y lo que hace el gateway:

  seguridad    ACL en deny (anónimo no lee nada; el token del gateway no escribe; el del registrador
               no registra otro nombre), Consul fuera del alcance del borde y el token del gateway
               fuera de la configuración de Caddy.
  reparto      las réplicas registradas y sanas reciben tráfico.
  alta         una réplica más (--scale): segundos hasta que queda registrada, sana y atiende, e
               intentos que el gateway le mandó antes de que pudiera atender.
  kill         docker kill (SIGKILL) a una réplica: segundos hasta que sale de las instancias sanas y
               hasta el último intento del gateway hacia ella, en una ventana fija (OBSERVE_S).
  stop         docker stop (SIGTERM, apagado ordenado): ídem.
  pause        docker pause (réplica colgada: sigue en el DNS de Docker y no responde): ídem; solo
               el chequeo de salud de Consul la saca.
  consul       Consul detenido más que max_stale (30 s): el gateway sigue con la última lista sana y
               luego con el DNS de Docker; al volver Consul, se resincroniza.
  registrador  registrador detenido: lo registrado se queda y Consul lo sigue chequeando.

Línea base (--baseline REF, la columna "antes"): las fases de tráfico (reparto, alta, kill, stop,
pause) sobre un commit sin R2, en el que Caddy toma las réplicas del DNS de Docker (`dynamic a`,
ADR 0032). Construye ese commit con `git archive` en un proyecto aparte (tintdiscovery-base) y no
evalúa los umbrales de R2: solo mide. Los dos modos instrumentan igual el gateway, con una copia del
Caddyfile que añade el log de depuración (un `upstream roundtrip` por intento a cada upstream) y el
upstream que atendió en el log de acceso; el enrutado no cambia.

Cada fase tiene umbrales (THRESHOLDS); sale con 1 si alguno falla. Resultados en
bench/results/discovery/ (no versionado); --summary da la mediana por modo de varias corridas.

  python3 bench/discovery.py                  # levanta, prueba y borra el stack (make e2e-discovery)
  python3 bench/discovery.py --keep           # deja el stack arriba al terminar
  python3 bench/discovery.py --skip-up        # reutiliza el stack de una corrida con --keep
  python3 bench/discovery.py --phases alta,kill
  python3 bench/discovery.py --baseline 085fbd4                    # develop sin R2
  python3 bench/discovery.py --summary bench/results/discovery/*.json

Solo biblioteca estándar. Necesita Docker con Compose v2.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import re
import secrets
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "bench" / "results" / "discovery"
SOURCES = STATE / "_src"  # árboles de los commits de la línea base (git archive)
PROJECT = "tintdiscovery"
BASELINE_PROJECT = "tintdiscovery-base"
HTTPS_PORT = 18443
HTTP_PORT = 18080
CONSUL_PORT = 18500
SERVICE = "identity-api"
SERVICE_PORT = 8081
PROBE_PATH = "/api/v1/healthz"
# Servicios que se piden a `up`; Compose arranca también sus dependencias (env-check, PostgreSQL,
# Redis, MinIO, minio-init, identity-migrate, identity-api, Consul y consul-init).
UP_SERVICES = ("registrar", "gateway", "reverse-proxy")
# Servicios del stack reducido con container_name fijo: chocarían con los de `make up`.
NAMED = ("env-check", "reverse-proxy", "gateway", "postgres", "pg-sentinel", "pg-router", "redis",
         "minio", "minio-init", "consul", "consul-init", "registrar")
# Almacenes que publican puertos fijos en el host: en el stack aislado no publican nada. Con el Hot
# Spare (ADR 0035) postgres depende de pg-sentinel y pg-router, y pg-router publica el 5432.
PUBLISHED_STORES = ("postgres", "pg-router", "redis", "minio")
PHASES = ("seguridad", "reparto", "alta", "kill", "stop", "pause", "consul", "registrador")
CONSUL_OUTAGE_S = 40.0  # más que max_stale (30 s): se ven la lista conservada y el respaldo por DNS
# Línea base: sin registro solo tienen sentido las fases de tráfico; `up` arranca el gateway, nginx y
# sus dependencias (las dos réplicas de identity-api con sus almacenes).
BASELINE_PHASES = ("reparto", "alta", "kill", "stop", "pause")
BASELINE_UP_SERVICES = ("gateway", "reverse-proxy")
# kill/stop/pause: ventana fija tras la falla, igual en los dos modos. Cubre varias vueltas del DNS
# (refresh 5 s) y de la salud pasiva (fail_duration 10 s): se ve si el gateway vuelve a intentarla.
OBSERVE_S = 30.0
# Instrumento añadido a la copia del Caddyfile: el upstream que atendió, en el log de acceso.
UPSTREAM_LOG = "log_append upstream {http.reverse_proxy.upstream.hostport}"

THRESHOLDS = {
    "sana_a_trafico_s": 2.0,       # alta: de sana en Consul a recibir tráfico (consultas bloqueantes)
    "arranque_a_trafico_s": 30.0,  # alta: de arrancar el contenedor a atender (incluye arrancar Node)
    "salida_s": 5.0,               # kill/stop/pause: de la falla a quedar fuera de las instancias sanas
    "ultimo_intento_s": 5.0,       # kill/stop/pause: de la falla al último intento del gateway hacia ella
    "fallidas": 0,                 # peticiones fallidas que ve el cliente en cada fase
    "reparto_min": 0.10,           # reparto: fracción mínima de peticiones por réplica sana
    "resincroniza_s": 20.0,        # consul: de Consul sano otra vez a enrutar a todas las réplicas
}


# --- Cálculos (funciones puras, probadas en gateway/tests/test_discovery_bench.py) ---------------


@dataclass(frozen=True)
class Sample:
    sent: float  # epoch en que salió la petición
    status: int  # estado HTTP; 0 = sin respuesta
    latency: float  # segundos
    correlation_id: str


@dataclass(frozen=True)
class Snapshot:
    t: float
    registered: frozenset
    passing: frozenset


def percentile(values: list, p: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(p / 100.0 * len(ordered)) - 1))
    return ordered[index]


def window(samples: list, start: Optional[float] = None, end: Optional[float] = None) -> dict:
    """Peticiones enviadas en [start, end]: total, fallidas, estados y latencias."""
    chosen = [s for s in samples if (start is None or s.sent >= start) and (end is None or s.sent <= end)]
    latencies = [s.latency for s in chosen]
    statuses = Counter(str(s.status) for s in chosen)

    def ms(value: Optional[float]) -> Optional[float]:
        return None if value is None else round(value * 1000, 1)

    return {
        "peticiones": len(chosen),
        "fallidas": sum(1 for s in chosen if s.status != 200),
        "estados": dict(sorted(statuses.items())),
        "lentas_1s": sum(1 for s in chosen if s.latency > 1.0),
        "p50_ms": ms(percentile(latencies, 50)),
        "p99_ms": ms(percentile(latencies, 99)),
        "max_ms": ms(max(latencies) if latencies else None),
    }


def parse_access_log(text: str, prefix: str) -> list:
    """Entradas del log de acceso de Caddy de las peticiones de la prueba (correlation_id con prefix)."""
    entries = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        correlation = str(data.get("correlation_id") or "")
        if not correlation.startswith(prefix):
            continue
        entries.append({"ts": float(data.get("ts") or 0), "upstream": data.get("upstream") or "",
                        "status": data.get("status"), "correlation_id": correlation})
    return sorted(entries, key=lambda e: e["ts"])


def served(entry: dict) -> bool:
    """La petición la atendió su `upstream`. Caddy anota el último intentado aunque falle: un 503 tras
    agotar lb_try_duration en una réplica colgada lleva su dirección sin que ella atendiera nada."""
    return isinstance(entry.get("status"), int) and entry["status"] < 500


def first_upstream_time(entries: list, upstream: str, after: float = 0.0) -> Optional[float]:
    times = [e["ts"] for e in entries if e["upstream"] == upstream and e["ts"] >= after and served(e)]
    return min(times) if times else None


def last_upstream_time(entries: list, upstream: str, after: float = 0.0) -> Optional[float]:
    times = [e["ts"] for e in entries if e["upstream"] == upstream and e["ts"] >= after and served(e)]
    return max(times) if times else None


def share_by_upstream(entries: list) -> dict:
    counts = Counter(e["upstream"] for e in entries if e["upstream"] and served(e))
    total = sum(counts.values())
    return {upstream: round(count / total, 3) for upstream, count in sorted(counts.items())} if total else {}


def parse_attempts(text: str, prefix: str) -> list:
    """Intentos del gateway hacia cada upstream de las peticiones de la prueba, del log de depuración
    de Caddy (`upstream roundtrip`, uno por intento: un reintento es otro). Cada uno con su inicio
    (fin menos lo que tardó), el upstream y si salió bien (sin error y por debajo de 500)."""
    attempts = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get("msg") != "upstream roundtrip":
            continue
        headers = (data.get("request") or {}).get("headers") or {}
        values = headers.get("X-Correlation-Id") or headers.get("X-Correlation-ID") or [""]
        correlation = str(values[0] if isinstance(values, list) else values)
        if not correlation.startswith(prefix):
            continue
        end = float(data.get("ts") or 0)
        status = data.get("status")
        attempts.append({"start": round(end - float(data.get("duration") or 0), 6), "end": end,
                         "upstream": data.get("upstream") or "", "correlation_id": correlation,
                         "ok": "error" not in data and isinstance(status, int) and status < 500})
    return sorted(attempts, key=lambda a: a["start"])


def attempt_stats(attempts: list, upstream: str, start: float, end: Optional[float] = None) -> dict:
    """Intentos hacia upstream que empezaron en [start, end]: cuántos, cuántos fallaron y el último
    (segundos desde start; None si no hubo ninguno)."""
    chosen = [a for a in attempts if a["upstream"] == upstream and a["start"] >= start
              and (end is None or a["start"] <= end)]
    return {"intentos": len(chosen), "fallidos": sum(1 for a in chosen if not a["ok"]),
            "ultimo_s": round(max(a["start"] for a in chosen) - start, 3) if chosen else None}


def instances(health: list) -> tuple:
    """(registradas, sanas) como host:puerto a partir de /v1/health/service/<servicio>."""
    registered, passing = set(), set()
    for entry in health or []:
        service = entry.get("Service") or {}
        address = service.get("Address") or (entry.get("Node") or {}).get("Address")
        if not address:
            continue
        key = f"{address}:{service.get('Port')}"
        registered.add(key)
        if all(check.get("Status") == "passing" for check in entry.get("Checks") or []):
            passing.add(key)
    return frozenset(registered), frozenset(passing)


def first_change(timeline: list, after: float, predicate: Callable) -> Optional[float]:
    """Primer instante >= after en que el estado observado (timeline, en orden) cumple predicate.
    Si ya lo cumplía al llegar a after, devuelve after."""
    before = [snapshot for snapshot in timeline if snapshot.t < after]
    if before and predicate(before[-1]):
        return after
    return next((snapshot.t for snapshot in timeline if snapshot.t >= after and predicate(snapshot)), None)


def parse_docker_time(text: str) -> float:
    """Epoch de una fecha de `docker inspect` (RFC 3339 con nanosegundos)."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)", text.strip())
    if not match:
        raise ValueError(f"fecha de Docker inesperada: {text!r}")
    moment = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if match.group(3) != "Z":
        sign = 1 if match.group(3)[0] == "+" else -1
        hours, minutes = int(match.group(3)[1:3]), int(match.group(3)[4:6])
        moment -= sign * timedelta(hours=hours, minutes=minutes)
    return moment.timestamp() + float(match.group(2) or 0)


def make_env(example: str, values: dict) -> str:
    """El .env.example con las claves de values reemplazadas en su sitio (las que no estén, al final)."""
    key = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=")
    lines, seen = [], set()
    for line in example.splitlines():
        match = key.match(line)
        if match and match.group(1) in values:
            if match.group(1) not in seen:
                seen.add(match.group(1))
                lines.append(f"{match.group(1)}={values[match.group(1)]}")
            continue
        lines.append(line)
    lines += [f"{name}={value}" for name, value in values.items() if name not in seen]
    return "\n".join(lines) + "\n"


def stack_values() -> dict:
    """Variables del stack aislado: secretos nuevos y puertos que no chocan con `make up`."""
    return {
        **{key: secrets.token_hex(32) for key in ("JWT_SECRET", "TURN_SECRET", "INTERNAL_API_SECRET",
                                                   "REPLICATION_PASSWORD")},
        **{key: str(uuid.uuid4()) for key in ("CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN",
                                               "CONSUL_GATEWAY_TOKEN")},
        "GATEWAY_HTTPS_PORT": str(HTTPS_PORT),
        "GATEWAY_HTTP_PORT": str(HTTP_PORT),
        "MINIO_PUBLIC_ENDPOINT": f"https://localhost:{HTTPS_PORT}",
        "IDENTITY_API_REPLICAS": "2",
        "LOG_LEVEL": "info",
        "GATEWAY_LOG_LEVEL": "INFO",
    }


def instrument_caddyfile(text: str) -> str:
    """El Caddyfile con los instrumentos de medida, iguales antes y después de R2: el log de depuración
    (un `upstream roundtrip` por intento) y el upstream que atendió en el log de acceso. Solo añade
    logging: el enrutado que se mide no cambia."""
    lines = text.splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")), None)
    if first is None or lines[first].strip() != "{":
        raise ValueError("el Caddyfile no empieza con el bloque de opciones globales")
    if not any(line.strip().startswith("log_append upstream ") for line in lines):
        anchor = next((i for i, line in enumerate(lines) if line.strip().startswith("log_append correlation_id ")), None)
        if anchor is None:
            raise ValueError("el Caddyfile no tiene log_append correlation_id junto al que poner el upstream")
        indent = lines[anchor][: len(lines[anchor]) - len(lines[anchor].lstrip())]
        lines.insert(anchor + 1, indent + UPSTREAM_LOG)
    if not any(line.strip() == "debug" for line in lines):
        lines.insert(first + 1, "    debug")
    return "\n".join(lines) + "\n"


def compose_services(text: str) -> set:
    """Servicios de un docker-compose.yml: las claves con dos espacios bajo `services:`."""
    services, inside = set(), False
    for line in text.splitlines():
        if re.match(r"^[A-Za-z0-9_.-]+:", line):
            inside = line.startswith("services:")
            continue
        match = re.match(r"^  ([A-Za-z0-9_.-]+):(\s.*)?$", line)
        if inside and match:
            services.add(match.group(1))
    return services


def override_yaml(env_file: Path, caddyfile: Path, services: Optional[set] = None, project: str = PROJECT) -> str:
    """Override de Compose del stack aislado. El Caddyfile es una copia montada con `z`: con SELinux
    el contenedor no lee el montaje sin etiquetar, y así no se reetiqueta el del repositorio. Con
    services (los del compose medido) solo nombra los que existen: la línea base no tiene Consul."""
    lines = [f"# Generado por bench/discovery.py: stack aislado (proyecto {project}).", "services:"]
    for name in NAMED:
        if services is not None and name not in services:
            continue
        lines += [f"  {name}:", "    container_name: !reset null"]
        if name == "env-check":
            lines += ["    env_file: !override", f"      - path: {env_file}", "        required: true"]
        if name == "gateway":
            lines += ["    volumes: !override", f"      - {caddyfile}:/etc/caddy/Caddyfile:ro,z",
                      "      - gateway-data:/data", "      - gateway-config:/config"]
        if name in PUBLISHED_STORES:
            lines += ["    ports: !reset []"]
        if name == "consul":
            lines += ["    ports: !override", f'      - "127.0.0.1:{CONSUL_PORT}:8500"']
    return "\n".join(lines) + "\n"


def check(name: str, ok: bool, detail) -> dict:
    return {"chequeo": name, "ok": bool(ok), "detalle": detail}


def seconds(end: Optional[float], start: Optional[float]) -> Optional[float]:
    return None if end is None or start is None else round(end - start, 3)


def within(value: Optional[float], limit: float) -> bool:
    return value is not None and value <= limit


def flatten(value, prefix: str):
    """(clave, número) de un resultado de fase: "fase.metrica", "fase.trafico.fallidas"; sin checks."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key != "checks":
                yield from flatten(item, f"{prefix}.{key}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield prefix, value


def median_by_mode(reports: list) -> dict:
    """Mediana de cada métrica por modo ("antes" / "despues") de varias corridas. Un valor None no
    cuenta (`n` dice en cuántas corridas hubo valor). Las corridas sin modo son de un instrumento
    anterior y no se mezclan."""
    collected: dict = {}
    for report in reports:
        mode = report.get("modo")
        if not mode:
            continue
        bucket = collected.setdefault(mode, {"corridas": 0, "valores": {}})
        bucket["corridas"] += 1
        for phase, result in (report.get("fases") or {}).items():
            for key, value in flatten(result, phase):
                bucket["valores"].setdefault(key, []).append(value)
    return {mode: {"corridas": data["corridas"],
                   "metricas": {key: {"mediana": statistics.median(values), "n": len(values)}
                                for key, values in sorted(data["valores"].items())}}
            for mode, data in collected.items()}


def _summary_rows() -> list:
    rows = [
        ("reparto.trafico.p99_ms", "Reparto · p99 con 2 réplicas sanas (ms)"),
        ("alta.arranque_a_trafico_s", "Alta · de arrancar el contenedor a atender (s)"),
        ("alta.intentos_fallidos_antes_de_atender", "Alta · intentos fallidos del gateway antes de que atienda"),
        ("alta.sana_a_trafico_s", "Alta · de sana en Consul a atender (s)"),
        ("alta.trafico.fallidas", "Alta · peticiones fallidas"),
        ("alta.trafico.lentas_1s", "Alta · peticiones de más de 1 s"),
    ]
    for phase in ("kill", "stop", "pause"):
        name = phase.capitalize()
        rows += [
            (f"{phase}.ultimo_intento_s", f"{name} · de la falla al último intento del gateway (s)"),
            (f"{phase}.salida_s", f"{name} · de la falla a salir de las instancias sanas de Consul (s)"),
            (f"{phase}.intentos_fallidos", f"{name} · intentos fallidos del gateway"),
            (f"{phase}.trafico.fallidas", f"{name} · peticiones fallidas"),
            (f"{phase}.trafico.lentas_1s", f"{name} · peticiones de más de 1 s"),
            (f"{phase}.trafico.max_ms", f"{name} · petición más lenta (ms)"),
            (f"{phase}.vuelve_a_recibir_trafico_s", f"{name} · de volver a arrancar a recibir tráfico (s)"),
        ]
    return rows


SUMMARY_ROWS = _summary_rows()
MODE_LABELS = {"antes": "Antes", "despues": "Después"}


def format_number(value) -> str:
    """Con coma decimal, como en los documentos: enteros tal cual; 2 decimales, o ninguno desde 100."""
    if isinstance(value, int):
        return str(value)
    return (f"{value:.0f}" if abs(value) >= 100 else f"{value:.2f}").replace(".", ",")


def summary_table(summary: dict) -> str:
    """Tabla Markdown antes/después con la mediana de cada métrica; "(n/corridas)" si faltó en alguna."""
    def header(mode: str) -> str:
        runs = summary.get(mode, {}).get("corridas", 0)
        return f"{MODE_LABELS[mode]} (mediana de {runs})" if runs else f"{MODE_LABELS[mode]} (sin corridas)"

    def cell(mode: str, key: str) -> Optional[str]:
        data = summary.get(mode) or {}
        metric = (data.get("metricas") or {}).get(key)
        if metric is None:
            return None
        text = format_number(metric["mediana"])
        return text if metric["n"] == data["corridas"] else f"{text} ({metric['n']}/{data['corridas']})"

    lines = [f"| Métrica | {header('antes')} | {header('despues')} |", "| :--- | ---: | ---: |"]
    for key, label in SUMMARY_ROWS:
        cells = [cell("antes", key), cell("despues", key)]
        if any(c is not None for c in cells):
            lines.append(f"| {label} | {cells[0] or '—'} | {cells[1] or '—'} |")
    return "\n".join(lines)


# --- Docker, Consul y tráfico ---------------------------------------------------------------------


class Stack:
    """Stack aislado del árbol source (el repositorio o, en la línea base, un commit extraído)."""

    def __init__(self, state: Path, project: str = PROJECT, source: Path = ROOT):
        self.state = state
        self.project = project
        self.source = source
        self.env_file = state / f"{project}.env"
        self.override = state / f"{project}.override.yml"
        self.caddyfile = state / f"{project}.Caddyfile"

    def prepare(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        example = (self.source / ".env.example").read_text(encoding="utf-8")
        self.env_file.write_text(make_env(example, stack_values()), encoding="utf-8")
        self.env_file.chmod(0o600)
        caddyfile = (self.source / "gateway" / "Caddyfile").read_text(encoding="utf-8")
        self.caddyfile.write_text(instrument_caddyfile(caddyfile), encoding="utf-8")
        services = compose_services((self.source / "docker-compose.yml").read_text(encoding="utf-8"))
        self.override.write_text(override_yaml(self.env_file, self.caddyfile, services, self.project),
                                 encoding="utf-8")

    def env(self, key: str) -> str:
        for line in self.env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
        raise KeyError(key)

    def compose(self, *args: str, timeout: int = 1200) -> str:
        cmd = ["docker", "compose", "-p", self.project, "--env-file", str(self.env_file),
               "-f", str(self.source / "docker-compose.yml"), "-f", str(self.override), *args]
        result = subprocess.run(cmd, cwd=self.source, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"docker compose {' '.join(args)} falló:\n{result.stderr[-3000:]}")
        return result.stdout

    def containers(self, service: str) -> list:
        out = subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={self.project}",
                              "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"],
                             capture_output=True, text=True, check=True).stdout
        return sorted(out.split())

    def container(self, service: str) -> str:
        names = self.containers(service)
        if not names:
            raise RuntimeError(f"{service} no está corriendo en el proyecto {self.project}")
        return names[0]

    @staticmethod
    def inspect(container: str, template: str) -> str:
        return subprocess.run(["docker", "inspect", "-f", template, container],
                              capture_output=True, text=True, check=True).stdout.strip()

    def address(self, container: str) -> str:
        network = f"{self.project}_app"
        ip = self.inspect(container, '{{with index .NetworkSettings.Networks "' + network + '"}}{{.IPAddress}}{{end}}')
        return f"{ip}:{SERVICE_PORT}"

    def started_at(self, container: str) -> float:
        return parse_docker_time(self.inspect(container, "{{.State.StartedAt}}"))

    def health(self, container: str) -> str:
        return self.inspect(container, "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}")

    def gateway_log(self, since: float) -> str:
        result = subprocess.run(["docker", "logs", "--since", f"{since:.3f}", self.container("gateway")],
                                capture_output=True, text=True)
        return result.stdout + "\n" + result.stderr


def consul_request(method: str, path: str, token: Optional[str] = None, body=None, timeout: float = 5.0):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{CONSUL_PORT}{path}", data=data, method=method)
    if token:
        request.add_header("X-Consul-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode()
            return response.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(errors="replace")


class ConsulWatch:
    """Sondea /v1/health/service/<servicio> cada 100 ms y guarda los cambios de registradas y sanas."""

    def __init__(self, token: str):
        self.token = token
        self.timeline: list = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                status, body = consul_request("GET", f"/v1/health/service/{SERVICE}", self.token, timeout=2)
                if status == 200:
                    registered, passing = instances(body)
                    with self._lock:
                        last = self.timeline[-1] if self.timeline else None
                        if last is None or last.registered != registered or last.passing != passing:
                            self.timeline.append(Snapshot(time.time(), registered, passing))
            except (OSError, ValueError):
                pass
            self._stop.wait(0.1)

    def current(self) -> Optional[Snapshot]:
        with self._lock:
            return self.timeline[-1] if self.timeline else None

    def wait_for(self, predicate: Callable, after: float, timeout: float) -> Optional[float]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            last = self.current()
            if last is not None and predicate(last):
                with self._lock:
                    return first_change(list(self.timeline), after, predicate)
            time.sleep(0.05)
        return None


class Prober:
    """Flujo constante de GET por la entrada real, cada uno con su X-Correlation-ID (llega al log de Caddy)."""

    def __init__(self, tag: str, every_ms: float):
        self.tag = f"disc-{tag}-{uuid.uuid4().hex[:6]}"
        self.every = every_ms / 1000.0
        self.samples: list = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=192)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._tls = ssl.create_default_context()
        self._tls.check_hostname = False
        self._tls.verify_mode = ssl.CERT_NONE

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        self._pool.shutdown(wait=True)
        self.samples.sort(key=lambda s: s.sent)

    def _run(self) -> None:
        start, i = time.time(), 0
        while not self._stop.is_set():
            delay = start + i * self.every - time.time()
            if delay > 0 and self._stop.wait(delay):
                break
            self._pool.submit(self._one, f"{self.tag}-{i}")
            i += 1

    def _one(self, correlation: str) -> None:
        sent, status = time.time(), 0
        conn = http.client.HTTPSConnection("127.0.0.1", HTTPS_PORT, context=self._tls, timeout=20)
        try:
            conn.request("GET", PROBE_PATH, headers={"Host": f"localhost:{HTTPS_PORT}", "X-Correlation-ID": correlation})
            response = conn.getresponse()
            response.read()
            status = response.status
        except (OSError, http.client.HTTPException):
            status = 0
        finally:
            conn.close()
        with self._lock:
            self.samples.append(Sample(sent, status, time.time() - sent, correlation))


def wait_for_traffic(stack: Stack, since: float, tag: str, upstream: str, timeout: float) -> Optional[float]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = first_upstream_time(parse_access_log(stack.gateway_log(since), tag), upstream, since)
        if found is not None:
            return found
        time.sleep(0.5)
    return None


def wait_until(condition: Callable, timeout: float, every: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(every)
    return False


def docker(*args: str, check_result: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check_result)


# --- Fases ------------------------------------------------------------------------------------------


class Run:
    def __init__(self, stack: Stack, every_ms: float, baseline: bool = False):
        self.stack = stack
        self.every_ms = every_ms
        self.baseline = baseline  # sin registro: solo se mide (sin umbrales de R2)
        self.management = stack.env("CONSUL_MANAGEMENT_TOKEN")
        self.registrar = stack.env("CONSUL_REGISTRAR_TOKEN")
        self.gateway = stack.env("CONSUL_GATEWAY_TOKEN")

    def replicas(self) -> list:
        return self.stack.containers(SERVICE)

    def watch(self):
        """Estados de Consul durante una fase; en la línea base no hay registro que mirar."""
        return contextlib.nullcontext() if self.baseline else ConsulWatch(self.management)

    def wait_ready(self, timeout: float = 120) -> bool:
        """Todas las réplicas listas: sanas en Consul o, en la línea base, sanas para Docker."""
        if not self.baseline:
            return self.wait_all_passing(timeout)

        def healthy() -> bool:
            replicas = self.replicas()
            return bool(replicas) and all(self.stack.health(c) == "healthy" for c in replicas)
        return wait_until(healthy, timeout)

    def wait_all_passing(self, timeout: float = 120) -> bool:
        def healthy() -> bool:
            status, body = consul_request("GET", f"/v1/health/service/{SERVICE}", self.management)
            if status != 200:
                return False
            _, passing = instances(body)
            return len(passing) == len(self.replicas()) > 0
        return wait_until(healthy, timeout)

    def seguridad(self) -> dict:
        checks = []
        status, body = consul_request("GET", "/v1/catalog/services")
        checks.append(check("anónimo: no ve servicios", status == 200 and body == {}, body))
        status, body = consul_request("GET", f"/v1/health/service/{SERVICE}")
        checks.append(check("anónimo: no ve instancias", status == 200 and body == [], body))
        status, body = consul_request("GET", f"/v1/health/service/{SERVICE}", self.gateway)
        checks.append(check("gateway: lee las instancias de identity-api",
                            status == 200 and isinstance(body, list) and len(body) >= 1,
                            len(body) if isinstance(body, list) else body))
        bogus = {"ID": "discovery-test-forbidden", "Name": SERVICE, "Address": "203.0.113.9", "Port": 80}
        status, _ = consul_request("PUT", "/v1/agent/service/register", self.gateway, bogus)
        checks.append(check("gateway: no puede registrar (403)", status == 403, status))
        if status == 200:
            consul_request("PUT", "/v1/agent/service/deregister/discovery-test-forbidden", self.management)
        evil = {"ID": "discovery-test-evil", "Name": "evil-api", "Address": "203.0.113.9", "Port": 80}
        status, _ = consul_request("PUT", "/v1/agent/service/register", self.registrar, evil)
        checks.append(check("registrador: no registra otro nombre (403)", status == 403, status))
        if status == 200:
            consul_request("PUT", "/v1/agent/service/deregister/discovery-test-evil", self.management)
        edge = docker("exec", self.stack.container("reverse-proxy"), "wget", "-q", "-T", "2", "-O-",
                      "http://consul:8500/v1/status/leader", check_result=False)
        checks.append(check("borde (nginx, red edge): no alcanza a Consul", edge.returncode != 0,
                            (edge.stderr or edge.stdout).strip()[:120]))
        # 127.0.0.1 y no localhost: en el contenedor localhost resuelve primero a ::1 y la API de
        # administración de Caddy escucha solo en IPv4.
        config = docker("exec", self.stack.container("gateway"), "wget", "-qO-", "http://127.0.0.1:2019/config/",
                        check_result=False).stdout
        placeholder = '"token":"{env.CONSUL_HTTP_TOKEN}"' in config
        checks.append(check("Caddy: el token queda como {env.CONSUL_HTTP_TOKEN}, no su valor",
                            placeholder and self.gateway not in config,
                            "placeholder" if placeholder else "sin placeholder" if config.strip()
                            else "la API de administración no respondió"))
        return {"checks": checks}

    def reparto(self) -> dict:
        if self.baseline:
            passing = frozenset(self.stack.address(c) for c in self.replicas())
        else:
            status, body = consul_request("GET", f"/v1/health/service/{SERVICE}", self.management)
            _, passing = instances(body if status == 200 else [])
        with Prober("reparto", self.every_ms) as probe:
            start = time.time()
            time.sleep(6)
        time.sleep(1)
        entries = parse_access_log(self.stack.gateway_log(start - 1), probe.tag)
        share = share_by_upstream(entries)
        stats = window(probe.samples)
        checks = [
            check("hay al menos 2 réplicas sanas" + ("" if self.baseline else " en Consul"), len(passing) >= 2,
                  sorted(passing)),
            check(f"cada réplica sana atiende ≥ {THRESHOLDS['reparto_min']:.0%}",
                  all(share.get(a, 0) >= THRESHOLDS["reparto_min"] for a in passing), share),
            check("0 peticiones fallidas", stats["fallidas"] <= THRESHOLDS["fallidas"], stats["estados"]),
        ]
        if not self.baseline:
            checks.insert(2, check("solo se enruta a instancias sanas del registro", set(share) <= set(passing),
                                   sorted(share)))
        return {"sanas": sorted(passing), "reparto": share, "trafico": stats, "checks": checks}

    def alta(self) -> dict:
        before = set(self.replicas())
        with self.watch() as watch, Prober("alta", self.every_ms) as probe:
            time.sleep(2)
            t0 = time.time()
            self.stack.compose("up", "-d", "--no-deps", "--no-recreate", "--scale", f"{SERVICE}={len(before) + 1}", SERVICE)
            new = sorted(set(self.replicas()) - before)
            if not new:
                raise RuntimeError("--scale no creó una réplica nueva")
            container = new[0]
            address = self.stack.address(container)
            started = self.stack.started_at(container)
            passing = registered = None
            if watch is not None:
                passing = watch.wait_for(lambda s: address in s.passing, t0, timeout=120)
                registered = first_change(watch.timeline, t0, lambda s: address in s.registered)
            traffic = wait_for_traffic(self.stack, t0, probe.tag, address, timeout=120 if self.baseline else 30)
            time.sleep(1)
        # Antes de su primera petición atendida, cada intento hacia ella fue tráfico a una réplica que
        # aún no podía atender (y se salvó, si se salvó, por el reintento en otra).
        early = attempt_stats(parse_attempts(self.stack.gateway_log(t0 - 1), probe.tag), address, t0, traffic)
        metrics = {"replica": container, "direccion": address}
        if not self.baseline:
            metrics.update({"arranque_a_registro_s": seconds(registered, started),
                            "registro_a_sana_s": seconds(passing, registered),
                            "sana_a_trafico_s": seconds(traffic, passing)})
        metrics.update({"arranque_a_trafico_s": seconds(traffic, started),
                        "intentos_fallidos_antes_de_atender": early["fallidos"]})
        stats = window(probe.samples)
        checks = [check("la réplica nueva recibe tráfico", traffic is not None, address)]
        if not self.baseline:
            checks += [
                check(f"de sana a recibir tráfico ≤ {THRESHOLDS['sana_a_trafico_s']} s",
                      within(metrics["sana_a_trafico_s"], THRESHOLDS["sana_a_trafico_s"]), metrics["sana_a_trafico_s"]),
                check(f"de arrancar a recibir tráfico ≤ {THRESHOLDS['arranque_a_trafico_s']} s",
                      within(metrics["arranque_a_trafico_s"], THRESHOLDS["arranque_a_trafico_s"]),
                      metrics["arranque_a_trafico_s"]),
                check("el gateway no la intenta antes de que pueda atender", early["fallidos"] == 0, early["fallidos"]),
                check("0 peticiones fallidas", stats["fallidas"] <= THRESHOLDS["fallidas"], stats["estados"]),
            ]
        return {**metrics, "trafico": stats, "checks": checks}

    def falla(self, kind: str) -> dict:
        """kill (SIGKILL), stop (SIGTERM) o pause (colgada) de una réplica con tráfico constante. Se observa
        una ventana fija (OBSERVE_S, igual en los dos modos) y luego la réplica vuelve."""
        if not self.wait_ready():
            raise RuntimeError("no todas las réplicas están sanas antes de la falla")
        victim = self.replicas()[0]
        address = self.stack.address(victim)
        command = {"kill": ["kill", victim], "stop": ["stop", victim], "pause": ["pause", victim]}[kind]
        with self.watch() as watch, Prober(kind, self.every_ms) as probe:
            time.sleep(3)
            t0 = time.time()
            action = subprocess.Popen(["docker", *command], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(OBSERVE_S)
            end = time.time()
            action.wait(timeout=60)
            timeline = list(watch.timeline) if watch is not None else []
        log = self.stack.gateway_log(t0 - 1)
        gateway = attempt_stats(parse_attempts(log, probe.tag), address, t0, end)
        metrics = {"replica": victim, "direccion": address}
        if not self.baseline:
            metrics.update({
                "salida_s": seconds(first_change(timeline, t0, lambda s: address not in s.passing), t0),
                "baja_del_registro_s": seconds(first_change(timeline, t0, lambda s: address not in s.registered), t0),
            })
        metrics.update({
            "ultimo_intento_s": gateway["ultimo_s"], "intentos": gateway["intentos"],
            "intentos_fallidos": gateway["fallidos"],
            "ultima_peticion_atendida_s": seconds(last_upstream_time(parse_access_log(log, probe.tag), address, t0), t0),
        })
        during = window(probe.samples, t0, end)
        # Restaurar con tráfico: la réplica vuelve (con la misma IP o con otra) y se mide cuándo atiende.
        with self.watch() as watch, Prober(f"{kind}-vuelta", self.every_ms) as back_probe:
            restore_start = time.time()
            docker("unpause" if kind == "pause" else "start", victim, check_result=False)
            back_address = self.stack.address(victim)
            back_traffic = wait_for_traffic(self.stack, restore_start, back_probe.tag, back_address, timeout=90)
            ready = self.wait_ready(timeout=120)
            if watch is not None:
                metrics["vuelve_a_estar_sana_s"] = seconds(
                    first_change(list(watch.timeline), restore_start, lambda s: back_address in s.passing), restore_start)
        metrics["vuelve_a_recibir_trafico_s"] = seconds(back_traffic, restore_start)
        checks = [check("la réplica vuelve a recibir tráfico", back_traffic is not None and ready,
                        metrics["vuelve_a_recibir_trafico_s"])]
        if not self.baseline:
            checks = [
                check(f"sale de las instancias sanas en ≤ {THRESHOLDS['salida_s']} s",
                      within(metrics["salida_s"], THRESHOLDS["salida_s"]), metrics["salida_s"]),
                check(f"el gateway deja de intentarla en ≤ {THRESHOLDS['ultimo_intento_s']} s",
                      metrics["ultimo_intento_s"] is None or metrics["ultimo_intento_s"] <= THRESHOLDS["ultimo_intento_s"],
                      metrics["ultimo_intento_s"]),
                check("0 peticiones fallidas", during["fallidas"] <= THRESHOLDS["fallidas"], during["estados"]),
                check("al volver, el registro la reincorpora", metrics.get("vuelve_a_estar_sana_s") is not None,
                      metrics.get("vuelve_a_estar_sana_s")),
                *checks,
            ]
        return {**metrics, "trafico": during, "checks": checks}

    def consul(self) -> dict:
        if not self.wait_all_passing():
            raise RuntimeError("no todas las réplicas están sanas antes de detener Consul")
        consul = self.stack.container("consul")
        replicas = {self.stack.address(c) for c in self.replicas()}
        with Prober("consul", self.every_ms) as probe:
            time.sleep(2)
            t0 = time.time()
            docker("stop", consul)
            stopped = time.time()
            time.sleep(CONSUL_OUTAGE_S)
            restart = time.time()
            docker("start", consul)
            healthy = wait_until(lambda: self.stack.health(consul) == "healthy", 90)
            t_healthy = time.time() if healthy else None
            routed_all = None
            if healthy and self.wait_all_passing(timeout=60):
                passing_again = time.time()

                def routes_to_every_replica() -> bool:
                    entries = parse_access_log(self.stack.gateway_log(passing_again), probe.tag)
                    return replicas <= {e["upstream"] for e in entries}
                if wait_until(routes_to_every_replica, 30):
                    routed_all = time.time()
            time.sleep(2)
        log = self.stack.gateway_log(t0)
        outage = window(probe.samples, t0, restart)
        after = window(probe.samples, restart, None)
        metrics = {
            "caida_s": round(restart - stopped, 1),
            "respaldo_dns_activado": "falling back to static upstreams" in log,
            "aviso_registro_inalcanzable": "registry unreachable" in log,
            "resincroniza_s": seconds(routed_all, t_healthy),
        }
        checks = [
            check("0 fallidas con Consul caído (lista conservada y luego DNS de Docker)",
                  outage["fallidas"] <= THRESHOLDS["fallidas"], outage["estados"]),
            check("tras max_stale el gateway usa el respaldo por DNS", metrics["respaldo_dns_activado"],
                  metrics["respaldo_dns_activado"]),
            check("0 fallidas al volver Consul", after["fallidas"] <= THRESHOLDS["fallidas"], after["estados"]),
            check(f"vuelve a enrutar a todas las réplicas en ≤ {THRESHOLDS['resincroniza_s']} s",
                  within(metrics["resincroniza_s"], THRESHOLDS["resincroniza_s"]), metrics["resincroniza_s"]),
        ]
        return {**metrics, "trafico_caido": outage, "trafico_despues": after, "checks": checks}

    def registrador(self) -> dict:
        registrar = self.stack.container("registrar")
        with ConsulWatch(self.management) as watch, Prober("registrador", self.every_ms) as probe:
            time.sleep(2)
            t0 = time.time()
            docker("stop", registrar)
            time.sleep(8)
            end = time.time()
            docker("start", registrar)
            time.sleep(3)
        lost = first_change(watch.timeline, t0, lambda s: len(s.passing) < len(self.replicas()))
        during = window(probe.samples, t0, end)
        checks = [
            check("las instancias siguen sanas sin el registrador", lost is None or lost > end, seconds(lost, t0)),
            check("0 peticiones fallidas", during["fallidas"] <= THRESHOLDS["fallidas"], during["estados"]),
        ]
        return {"trafico": during, "checks": checks}


# --- Principal --------------------------------------------------------------------------------------


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def print_report(results: dict) -> None:
    print(f"\n{'fase':<12} {'resultado':<9} chequeo (detalle)")
    for phase, result in results.items():
        for item in result.get("checks", []):
            mark = "OK" if item["ok"] else "FALLA"
            print(f"{phase:<12} {mark:<9} {item['chequeo']} ({json.dumps(item['detalle'], ensure_ascii=False)})")


def extract(ref: str) -> tuple:
    """Árbol del commit ref (git archive) para la línea base; se niega si ese commit ya tiene R2."""
    resolved = subprocess.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=ROOT,
                              capture_output=True, text=True)
    if resolved.returncode != 0:
        raise ValueError(f"no existe el commit {ref!r}")
    sha = resolved.stdout.strip()
    if subprocess.run(["git", "cat-file", "-e", f"{sha}:discovery/registrar"], cwd=ROOT,
                      capture_output=True).returncode == 0:
        raise ValueError(f"{ref} ({sha[:12]}) ya tiene el registro de servicios: la línea base es un commit sin R2")
    dest = SOURCES / sha[:12]
    if not dest.exists():
        partial = dest.with_name(dest.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        archive = subprocess.Popen(["git", "archive", sha], cwd=ROOT, stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(partial)], stdin=archive.stdout, check=True)
        archive.stdout.close()
        if archive.wait() != 0:
            raise RuntimeError(f"git archive {sha} falló")
        partial.rename(dest)
    return dest, sha


def start_stack(stack, services: tuple) -> None:
    """Levanta el stack; si falla, reintenta una vez sin reconstruir. Carrera del stack, no de R2: el
    healthcheck de PostgreSQL (pg_isready por socket) pasa contra el servidor temporal de su primera
    inicialización e identity-migrate puede conectarse antes de que exista la base. Ocurre antes de
    medir, así que no cambia ningún resultado."""
    try:
        stack.compose("up", "-d", "--build", "--wait", "--wait-timeout", "600", *services)
    except RuntimeError as err:
        reason = next((line.strip() for line in reversed(str(err).splitlines()) if line.strip()), "sin detalle")
        print(f"==> El stack no arrancó a la primera ({reason}); se reintenta una vez...")
        stack.compose("up", "-d", "--wait", "--wait-timeout", "600", *services)


def print_summary(paths: list) -> int:
    reports = []
    for path in paths:
        try:
            reports.append(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as err:
            print(f"No se pudo leer {path}: {err}", file=sys.stderr)
            return 2
    summary = median_by_mode(reports)
    if not summary:
        print("Ninguna corrida trae modo (antes/despues): son de un instrumento anterior.", file=sys.stderr)
        return 2
    print(summary_table(summary))
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phases", help=f"fases separadas por coma ({','.join(PHASES)}); por defecto, todas "
                                         f"las del modo")
    parser.add_argument("--every-ms", type=float, default=25.0, help="una petición cada N ms (25 = 40 req/s)")
    parser.add_argument("--keep", action="store_true", help="no borrar el stack al terminar")
    parser.add_argument("--skip-up", action="store_true", help="usar el stack de una corrida anterior con --keep")
    parser.add_argument("--baseline", metavar="REF", help="línea base: mide el commit REF, sin R2 (DNS de Docker)")
    parser.add_argument("--summary", nargs="+", metavar="JSON", help="mediana por modo de corridas anteriores "
                                                                    "(tabla antes/después); no levanta nada")
    args = parser.parse_args(argv)
    if args.summary:
        return print_summary(args.summary)
    allowed = BASELINE_PHASES if args.baseline else PHASES
    phases = [p.strip() for p in (args.phases or ",".join(allowed)).split(",") if p.strip()]
    unknown = sorted(set(phases) - set(PHASES))
    if unknown:
        parser.error(f"fases desconocidas: {', '.join(unknown)}")
    without_registry = sorted(set(phases) - set(allowed))
    if without_registry:
        parser.error(f"la línea base no tiene registro de servicios: {', '.join(without_registry)}")

    if args.baseline:
        try:
            source, ref = extract(args.baseline)
        except ValueError as err:
            print(err, file=sys.stderr)
            return 2
        stack, up_services, ports = Stack(STATE, BASELINE_PROJECT, source), BASELINE_UP_SERVICES, (HTTPS_PORT, HTTP_PORT)
    else:
        ref = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        stack, up_services, ports = Stack(STATE), UP_SERVICES, (HTTPS_PORT, HTTP_PORT, CONSUL_PORT)
    mode = "antes" if args.baseline else "despues"

    if not args.skip_up:
        busy = [p for p in ports if not port_free(p)]
        if busy:
            print(f"Puertos ocupados en 127.0.0.1: {busy}. ¿Quedó un stack con --keep? Usa --skip-up o "
                  f"docker compose -p {stack.project} down -v.", file=sys.stderr)
            return 2
        stack.prepare()
        print(f"==> Levantando el stack aislado ({stack.project}, {mode}, {ref[:12]}); la primera vez construye "
              f"las imágenes...")
        start_stack(stack, up_services)
    elif not stack.env_file.exists():
        print(f"--skip-up necesita una corrida anterior con --keep ({stack.env_file} no existe)", file=sys.stderr)
        return 2

    run = Run(stack, args.every_ms, baseline=bool(args.baseline))
    results: dict = {}
    try:
        if not run.wait_ready(timeout=180):
            raise RuntimeError("las réplicas de identity-api no quedaron sanas")
        actions = {"seguridad": run.seguridad, "reparto": run.reparto, "alta": run.alta,
                   "kill": lambda: run.falla("kill"), "stop": lambda: run.falla("stop"),
                   "pause": lambda: run.falla("pause"), "consul": run.consul, "registrador": run.registrador}
        for phase in phases:
            print(f"==> Fase {phase}...")
            results[phase] = actions[phase]()
    finally:
        if not args.keep:
            print(f"==> Borrando el stack aislado ({stack.project})...")
            try:
                stack.compose("down", "-v", "--remove-orphans")
                # Sin el stack, sus secretos de usar y tirar ya no sirven: solo queda el JSON.
                for generated in (stack.env_file, stack.override, stack.caddyfile):
                    generated.unlink(missing_ok=True)
                if args.baseline:
                    shutil.rmtree(stack.source, ignore_errors=True)
            except RuntimeError as err:
                print(err, file=sys.stderr)

    ok = all(item["ok"] for result in results.values() for item in result.get("checks", []))
    report = {"taken_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "modo": mode, "ref": ref, "ok": ok,
              "umbrales": None if args.baseline else THRESHOLDS, "peticion_cada_ms": args.every_ms,
              "ventana_falla_s": OBSERVE_S, "fases": results}
    STATE.mkdir(parents=True, exist_ok=True)
    out = STATE / f"discovery-{mode}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print_report(results)
    print("\n" + summary_table(median_by_mode([report])))
    print(f"\n{'✅ Todos los chequeos pasaron' if ok else '❌ Hay chequeos que fallaron'} · resultados en {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
