#!/usr/bin/env python3
"""Descubrimiento de servicios (ADR 0036, R2) probado y medido por la entrada real.

Levanta un stack reducido y aislado (proyecto de Compose `tintdiscovery`, sin nombres ni puertos que
choquen con `make up`): nginx, Caddy, dos réplicas de identity-api con sus almacenes, Consul,
consul-init y el registrador. Con un flujo constante de `GET /api/v1/healthz` por
https://localhost:18443 (a través de nginx y Caddy, como un cliente real), cada fase provoca un
cambio y mide lo que ve el cliente:

  seguridad    ACL en deny (anónimo no lee nada; el token del gateway no escribe; el del registrador
               no registra otro nombre), Consul fuera del alcance del borde y el token del gateway
               fuera de la configuración de Caddy.
  reparto      las réplicas registradas y sanas reciben tráfico.
  alta         una réplica más (--scale): segundos hasta que queda registrada, sana y atiende.
  kill         docker kill (SIGKILL) a una réplica: segundos hasta que sale de las instancias sanas.
  stop         docker stop (SIGTERM, apagado ordenado): ídem.
  pause        docker pause (réplica colgada: sigue en el DNS de Docker y no responde): ídem; solo
               el chequeo de salud de Consul la saca.
  consul       Consul detenido más que max_stale (30 s): el gateway sigue con la última lista sana y
               luego con el DNS de Docker; al volver Consul, se resincroniza.
  registrador  registrador detenido: lo registrado se queda y Consul lo sigue chequeando.

Cada fase tiene umbrales (THRESHOLDS); sale con 1 si alguno falla. Resultados en
bench/results/discovery/ (no versionado).

  python3 bench/discovery.py                  # levanta, prueba y borra el stack (make e2e-discovery)
  python3 bench/discovery.py --keep           # deja el stack arriba al terminar
  python3 bench/discovery.py --skip-up        # reutiliza el stack de una corrida con --keep
  python3 bench/discovery.py --phases alta,kill

Solo biblioteca estándar. Necesita Docker con Compose v2.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import re
import secrets
import shutil
import socket
import ssl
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
PROJECT = "tintdiscovery"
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

THRESHOLDS = {
    "sana_a_trafico_s": 2.0,       # alta: de sana en Consul a recibir tráfico (consultas bloqueantes)
    "arranque_a_trafico_s": 30.0,  # alta: de arrancar el contenedor a atender (incluye arrancar Node)
    "salida_s": 5.0,               # kill/stop/pause: de la falla a quedar fuera de las instancias sanas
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


def first_upstream_time(entries: list, upstream: str, after: float = 0.0) -> Optional[float]:
    times = [e["ts"] for e in entries if e["upstream"] == upstream and e["ts"] >= after]
    return min(times) if times else None


def last_upstream_time(entries: list, upstream: str, after: float = 0.0) -> Optional[float]:
    times = [e["ts"] for e in entries if e["upstream"] == upstream and e["ts"] >= after]
    return max(times) if times else None


def share_by_upstream(entries: list) -> dict:
    counts = Counter(e["upstream"] for e in entries if e["upstream"])
    total = sum(counts.values())
    return {upstream: round(count / total, 3) for upstream, count in sorted(counts.items())} if total else {}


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


def override_yaml(env_file: Path, caddyfile: Path) -> str:
    """Override de Compose del stack aislado. El Caddyfile es una copia montada con `z`: con SELinux
    el contenedor no lee el montaje sin etiquetar, y así no se reetiqueta el del repositorio."""
    lines = ["# Generado por bench/discovery.py: stack aislado (proyecto tintdiscovery).", "services:"]
    for name in NAMED:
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


# --- Docker, Consul y tráfico ---------------------------------------------------------------------


class Stack:
    def __init__(self, state: Path):
        self.state = state
        self.env_file = state / "discovery.env"
        self.override = state / "compose.override.yml"
        self.caddyfile = state / "Caddyfile"

    def prepare(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.env_file.write_text(make_env(example, stack_values()), encoding="utf-8")
        self.env_file.chmod(0o600)
        shutil.copyfile(ROOT / "gateway" / "Caddyfile", self.caddyfile)
        self.override.write_text(override_yaml(self.env_file, self.caddyfile), encoding="utf-8")

    def env(self, key: str) -> str:
        for line in self.env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
        raise KeyError(key)

    def compose(self, *args: str, timeout: int = 1200) -> str:
        cmd = ["docker", "compose", "-p", PROJECT, "--env-file", str(self.env_file),
               "-f", str(ROOT / "docker-compose.yml"), "-f", str(self.override), *args]
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"docker compose {' '.join(args)} falló:\n{result.stderr[-3000:]}")
        return result.stdout

    def containers(self, service: str) -> list:
        out = subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={PROJECT}",
                              "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"],
                             capture_output=True, text=True, check=True).stdout
        return sorted(out.split())

    def container(self, service: str) -> str:
        names = self.containers(service)
        if not names:
            raise RuntimeError(f"{service} no está corriendo en el proyecto {PROJECT}")
        return names[0]

    @staticmethod
    def inspect(container: str, template: str) -> str:
        return subprocess.run(["docker", "inspect", "-f", template, container],
                              capture_output=True, text=True, check=True).stdout.strip()

    def address(self, container: str) -> str:
        ip = self.inspect(container, '{{with index .NetworkSettings.Networks "' + PROJECT + '_app"}}{{.IPAddress}}{{end}}')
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
    def __init__(self, stack: Stack, every_ms: float):
        self.stack = stack
        self.every_ms = every_ms
        self.management = stack.env("CONSUL_MANAGEMENT_TOKEN")
        self.registrar = stack.env("CONSUL_REGISTRAR_TOKEN")
        self.gateway = stack.env("CONSUL_GATEWAY_TOKEN")

    def replicas(self) -> list:
        return self.stack.containers(SERVICE)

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
            check("hay al menos 2 réplicas sanas en Consul", len(passing) >= 2, sorted(passing)),
            check(f"cada réplica sana atiende ≥ {THRESHOLDS['reparto_min']:.0%}",
                  all(share.get(a, 0) >= THRESHOLDS["reparto_min"] for a in passing), share),
            check("solo se enruta a instancias sanas del registro", set(share) <= set(passing), sorted(share)),
            check("0 peticiones fallidas", stats["fallidas"] <= THRESHOLDS["fallidas"], stats["estados"]),
        ]
        return {"sanas": sorted(passing), "reparto": share, "trafico": stats, "checks": checks}

    def alta(self) -> dict:
        before = set(self.replicas())
        with ConsulWatch(self.management) as watch, Prober("alta", self.every_ms) as probe:
            time.sleep(2)
            t0 = time.time()
            self.stack.compose("up", "-d", "--no-deps", "--no-recreate", "--scale", f"{SERVICE}={len(before) + 1}", SERVICE)
            new = sorted(set(self.replicas()) - before)
            if not new:
                raise RuntimeError("--scale no creó una réplica nueva")
            container = new[0]
            address = self.stack.address(container)
            started = self.stack.started_at(container)
            passing = watch.wait_for(lambda s: address in s.passing, t0, timeout=120)
            registered = first_change(watch.timeline, t0, lambda s: address in s.registered)
            traffic = wait_for_traffic(self.stack, t0, probe.tag, address, timeout=30)
            time.sleep(1)
        metrics = {
            "replica": container, "direccion": address,
            "arranque_a_registro_s": seconds(registered, started),
            "registro_a_sana_s": seconds(passing, registered),
            "sana_a_trafico_s": seconds(traffic, passing),
            "arranque_a_trafico_s": seconds(traffic, started),
        }
        stats = window(probe.samples)
        checks = [
            check("la réplica nueva recibe tráfico", traffic is not None, address),
            check(f"de sana a recibir tráfico ≤ {THRESHOLDS['sana_a_trafico_s']} s",
                  within(metrics["sana_a_trafico_s"], THRESHOLDS["sana_a_trafico_s"]), metrics["sana_a_trafico_s"]),
            check(f"de arrancar a recibir tráfico ≤ {THRESHOLDS['arranque_a_trafico_s']} s",
                  within(metrics["arranque_a_trafico_s"], THRESHOLDS["arranque_a_trafico_s"]),
                  metrics["arranque_a_trafico_s"]),
            check("0 peticiones fallidas", stats["fallidas"] <= THRESHOLDS["fallidas"], stats["estados"]),
        ]
        return {**metrics, "trafico": stats, "checks": checks}

    def falla(self, kind: str) -> dict:
        """kill (SIGKILL), stop (SIGTERM) o pause (colgada) de una réplica con tráfico constante."""
        if not self.wait_all_passing():
            raise RuntimeError("no todas las réplicas están sanas antes de la falla")
        victim = self.replicas()[0]
        address = self.stack.address(victim)
        command = {"kill": ["kill", victim], "stop": ["stop", victim], "pause": ["pause", victim]}[kind]
        with ConsulWatch(self.management) as watch, Prober(kind, self.every_ms) as probe:
            time.sleep(3)
            t0 = time.time()
            action = subprocess.Popen(["docker", *command], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            out = watch.wait_for(lambda s: address not in s.passing, t0, timeout=30)
            deregistered = first_change(watch.timeline, t0, lambda s: address not in s.registered)
            time.sleep(4)
            end = time.time()
            action.wait(timeout=60)
        entries = parse_access_log(self.stack.gateway_log(t0 - 1), probe.tag)
        metrics = {
            "replica": victim, "direccion": address,
            "salida_s": seconds(out, t0),
            "baja_del_registro_s": seconds(deregistered, t0),
            "ultima_peticion_atendida_s": seconds(last_upstream_time(entries, address, t0), t0),
        }
        during = window(probe.samples, t0, end)
        # Restaurar: la réplica vuelve y el registro la reincorpora.
        restore_start = time.time()
        docker("unpause" if kind == "pause" else "start", victim, check_result=False)
        back = self.wait_all_passing(timeout=120)
        metrics["vuelve_a_estar_sana_s"] = round(time.time() - restore_start, 3) if back else None
        checks = [
            check(f"sale de las instancias sanas en ≤ {THRESHOLDS['salida_s']} s",
                  within(metrics["salida_s"], THRESHOLDS["salida_s"]), metrics["salida_s"]),
            check("0 peticiones fallidas", during["fallidas"] <= THRESHOLDS["fallidas"], during["estados"]),
            check("al volver, el registro la reincorpora", back, metrics["vuelve_a_estar_sana_s"]),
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


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phases", default=",".join(PHASES), help=f"fases separadas por coma ({','.join(PHASES)})")
    parser.add_argument("--every-ms", type=float, default=25.0, help="una petición cada N ms (25 = 40 req/s)")
    parser.add_argument("--keep", action="store_true", help="no borrar el stack al terminar")
    parser.add_argument("--skip-up", action="store_true", help="usar el stack de una corrida anterior con --keep")
    args = parser.parse_args(argv)
    phases = [p.strip() for p in args.phases.split(",") if p.strip()]
    unknown = sorted(set(phases) - set(PHASES))
    if unknown:
        parser.error(f"fases desconocidas: {', '.join(unknown)}")

    stack = Stack(STATE)
    if not args.skip_up:
        busy = [p for p in (HTTPS_PORT, HTTP_PORT, CONSUL_PORT) if not port_free(p)]
        if busy:
            print(f"Puertos ocupados en 127.0.0.1: {busy}. ¿Quedó un stack con --keep? Usa --skip-up o "
                  f"docker compose -p {PROJECT} down -v.", file=sys.stderr)
            return 2
        stack.prepare()
        print(f"==> Levantando el stack aislado ({PROJECT}); la primera vez construye las imágenes...")
        stack.compose("up", "-d", "--build", "--wait", "--wait-timeout", "600", *UP_SERVICES)
    elif not stack.env_file.exists():
        print(f"--skip-up necesita una corrida anterior con --keep ({stack.env_file} no existe)", file=sys.stderr)
        return 2

    run = Run(stack, args.every_ms)
    results: dict = {}
    try:
        if not run.wait_all_passing(timeout=180):
            raise RuntimeError("las réplicas de identity-api no quedaron sanas en Consul")
        actions = {"seguridad": run.seguridad, "reparto": run.reparto, "alta": run.alta,
                   "kill": lambda: run.falla("kill"), "stop": lambda: run.falla("stop"),
                   "pause": lambda: run.falla("pause"), "consul": run.consul, "registrador": run.registrador}
        for phase in phases:
            print(f"==> Fase {phase}...")
            results[phase] = actions[phase]()
    finally:
        if not args.keep:
            print(f"==> Borrando el stack aislado ({PROJECT})...")
            try:
                stack.compose("down", "-v", "--remove-orphans")
                # Sin el stack, sus secretos de usar y tirar ya no sirven: solo queda el JSON.
                for generated in (stack.env_file, stack.override, stack.caddyfile):
                    generated.unlink(missing_ok=True)
            except RuntimeError as err:
                print(err, file=sys.stderr)

    ok = all(item["ok"] for result in results.values() for item in result.get("checks", []))
    report = {"taken_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ok": ok, "umbrales": THRESHOLDS,
              "peticion_cada_ms": args.every_ms, "fases": results}
    STATE.mkdir(parents=True, exist_ok=True)
    out = STATE / f"discovery-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print_report(results)
    print(f"\n{'✅ Todos los chequeos pasaron' if ok else '❌ Hay chequeos que fallaron'} · resultados en {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
