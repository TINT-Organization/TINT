#!/usr/bin/env python3
"""Escenario R1 de confiabilidad (ADR 0035): RTO y RPO de PostgreSQL ante la caída del primario.

Un escritor inserta una fila numerada cada `--every-ms` (20 ms) por la dirección de la base que
usan los servicios (en el host, 127.0.0.1:5432: `postgres` antes, `pg-router` después). A los
`--stimulus-at` segundos aplica el estímulo al nodo primario:

- `lost`: `docker kill -s SIGKILL` (nodo perdido: Docker no lo reinicia porque la parada es manual).
- `crash`: `pg_ctl stop -m immediate` dentro del contenedor (el proceso muere sin checkpoint y
  `restart: unless-stopped` lo vuelve a levantar).

Al terminar lee las filas que quedaron y calcula:

- RTO: segundos sin escrituras confirmadas = primera confirmación después del estímulo menos la
  última antes de él. `None` si no se recuperó dentro de la ventana.
- RPO: filas que el cliente vio confirmadas y que faltan en el nodo que quedó atendiendo.
- Latencia de cada escritura (p50/p95) antes y después del estímulo.

  python3 bench/db_failover.py --stimulus lost --out bench/results/r1-after-lost.json
  python3 bench/db_failover.py --stimulus crash --max-rto-s 10 --max-rpo-rows 0   # sale con 1 si no cumple

Necesita `psycopg` (pip install "psycopg[binary]") y Docker en el host.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE_SERVICES = ("postgres", "postgres-replica")
SENTINEL_SERVICE = "pg-sentinel"
TABLE = "r1_failover_probe"


@dataclass(frozen=True)
class Write:
    id: int
    sent_s: float
    ack_s: float


@dataclass(frozen=True)
class Failure:
    id: int
    sent_s: float
    error: str


# --- lógica pura ----------------------------------------------------------------------------------


def _percentiles(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)

    def pct(q: float) -> float:
        k = (len(ordered) - 1) * q
        low, high = math.floor(k), math.ceil(k)
        return ordered[low] + (ordered[high] - ordered[low]) * (k - low)

    return {"n": len(ordered), "p50": round(pct(0.5), 3), "p95": round(pct(0.95), 3),
            "max": round(ordered[-1], 3)}


def summarize(ok: list[Write], failed: list[Failure], stimulus_at: float, present: set[int] | None) -> dict:
    before = [w for w in ok if w.ack_s <= stimulus_at]
    after = [w for w in ok if w.ack_s > stimulus_at]
    failed_after = [f for f in failed if f.sent_s >= stimulus_at]
    recovered = bool(after) and present is not None
    # RTO: el hueco más largo entre confirmaciones seguidas desde la última antes del estímulo.
    # Una escritura que ya iba en camino y se confirma justo después no esconde la caída.
    times = [max((w.ack_s for w in before), default=0.0)] + sorted(w.ack_s for w in after)
    gap, gap_end = max(((b - a, b) for a, b in zip(times, times[1:])), default=(None, None))
    missing = sorted(w.id for w in ok if present is not None and w.id not in present)
    return {
        "writes_ok": len(ok),
        "writes_failed": len(failed),
        "recovered": recovered,
        "rto_s": round(gap, 3) if recovered and gap is not None else None,
        "recovered_after_stimulus_s": round(gap_end - stimulus_at, 3) if recovered else None,
        "first_failure_after_stimulus_s": round(min(f.sent_s for f in failed_after) - stimulus_at, 3)
        if failed_after else None,
        "rpo_rows": len(missing) if present is not None else None,
        "missing_ids": missing[:50],
        "latency_ms_before": _percentiles([(w.ack_s - w.sent_s) * 1000 for w in before]),
        "latency_ms_after": _percentiles([(w.ack_s - w.sent_s) * 1000 for w in after]),
        "errors": sorted({f.error for f in failed})[:10],
    }


def verdict(summary: dict, max_rto_s: float, max_rpo_rows: int) -> list[str]:
    if not summary["recovered"]:
        return ["sin recuperación dentro de la ventana (RTO = ∞)"]
    problems = []
    if summary["rto_s"] > max_rto_s:
        problems.append(f"RTO {summary['rto_s']} s > {max_rto_s} s")
    if summary["rpo_rows"] > max_rpo_rows:
        problems.append(f"RPO {summary['rpo_rows']} filas > {max_rpo_rows}")
    return problems


def stimulus_command(kind: str, container: str) -> list[str]:
    if kind == "lost":
        return ["docker", "kill", "--signal", "SIGKILL", container]
    if kind == "crash":
        return ["docker", "exec", "-u", "postgres", container, "sh", "-c",
                'pg_ctl -D "$PGDATA" stop -m immediate']
    raise ValueError(f"estímulo desconocido: {kind}")


# --- E/S ------------------------------------------------------------------------------------------


def read_env(path: Path) -> dict[str, str]:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    return env


def docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True)


def container(project: str, service: str) -> str | None:
    """Contenedor en marcha de un servicio de Compose (por etiquetas: sirve con o sin container_name)."""
    out = docker("ps", "--filter", f"label=com.docker.compose.project={project}",
                 "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}")
    names = out.stdout.split()
    return names[0] if names else None


def sentinel_state(project: str) -> dict | None:
    name = container(project, SENTINEL_SERVICE)
    if not name:
        return None
    out = docker("exec", name, "python", "-c",
                 "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8090/healthz').read().decode())")
    return json.loads(out.stdout) if out.returncode == 0 else None


def current_primary(project: str) -> str:
    """Contenedor del primario: el que dice el centinela o, sin él (antes), el nodo que escribe."""
    state = sentinel_state(project)
    if state and state.get("primary"):
        name = container(project, state["primary"])
        if name:
            return name
    for service in NODE_SERVICES:
        name = container(project, service)
        if not name:
            continue
        out = docker("exec", name, "sh", "-c",
                     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT pg_is_in_recovery()"')
        if out.returncode == 0 and out.stdout.strip() == "f":
            return name
    raise SystemExit("no se encontró un primario")


def with_timeout(fn, timeout: float):
    """Corre `fn` en un hilo y espera `timeout` s. Si el nodo murió sin cerrar el socket (el reenvío
    de puertos de Docker Desktop lo deja abierto), libpq no vuelve nunca: el hilo se abandona."""
    box: dict = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - se relanza en el hilo que espera
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"sin respuesta en {timeout} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _discard(conn) -> None:
    threading.Thread(target=_close, args=(conn,), daemon=True).start()


def _close(conn) -> None:
    with contextlib.suppress(Exception):
        conn.close()


def run(args: argparse.Namespace) -> dict:
    import psycopg  # solo aquí: las pruebas de la lógica pura no lo necesitan

    env = read_env(Path(args.env_file))
    conninfo = {"host": args.host, "port": args.port, "user": env.get("POSTGRES_USER", "tint"),
                "password": env.get("POSTGRES_PASSWORD", ""), "dbname": env.get("POSTGRES_DB", "tint"),
                "connect_timeout": 2, "autocommit": True, "application_name": "r1-bench"}
    timeout = args.write_timeout

    def connect():
        return with_timeout(lambda: psycopg.connect(**conninfo), timeout)

    run_id = uuid.uuid4().hex[:12]
    with connect() as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (run text, id int, "
                     "at timestamptz DEFAULT now(), PRIMARY KEY (run, id))")
    target = args.container or current_primary(args.project)

    ok: list[Write] = []
    failed: list[Failure] = []
    stimulus: dict = {"tipo": args.stimulus, "contenedor": target}
    start = time.monotonic()

    def fire() -> None:
        delay = start + args.stimulus_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        stimulus["at_s"] = round(time.monotonic() - start, 3)
        proc = subprocess.run(stimulus_command(args.stimulus, target), capture_output=True, text=True)
        stimulus["exit"] = proc.returncode
        stimulus["stderr"] = proc.stderr.strip()[:200]

    threading.Thread(target=fire, daemon=True).start()
    conn = None
    insert = f"INSERT INTO {TABLE} (run, id) VALUES (%s, %s)"
    every = args.every_ms / 1000
    i = 0
    # La ventana es de tiempo, no de intentos: un intento fallido puede tardar `timeout` s.
    while (sent := time.monotonic() - start) < args.duration:
        i += 1
        wait = every - (sent % every) if i > 1 else 0
        if wait > 0:
            time.sleep(wait)
            sent = time.monotonic() - start
        try:
            if conn is None:
                conn = connect()
            with_timeout(lambda c=conn, k=i: c.execute(insert, (run_id, k)), timeout)
            ok.append(Write(i, sent, time.monotonic() - start))
        except Exception as exc:  # noqa: BLE001 - toda escritura fallida cuenta
            failed.append(Failure(i, sent, type(exc).__name__))
            if conn is not None:
                _discard(conn)
            conn = None
    if conn is not None:
        _discard(conn)

    present = None
    deadline = time.monotonic() + args.recover_timeout
    while time.monotonic() < deadline:
        try:
            reader = connect()
            rows = with_timeout(
                lambda: reader.execute(f"SELECT id FROM {TABLE} WHERE run = %s", (run_id,)).fetchall(),
                timeout)
            _discard(reader)
            present = {r[0] for r in rows}
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    summary = summarize(ok, failed, stimulus.get("at_s", args.stimulus_at), present)
    return {"escenario": "R1 Hot Spare (ADR 0035)", "run": run_id, "destino": f"{args.host}:{args.port}",
            "duracion_s": args.duration, "cada_ms": args.every_ms, "estimulo": stimulus,
            "primario_despues": _safe_primary(args.project), "centinela_despues": sentinel_state(args.project),
            "resultado": summary}


def _safe_primary(project: str) -> str | None:
    try:
        return current_primary(project)
    except SystemExit:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME") or ROOT.name.lower(),
                        help="proyecto de Compose (por defecto, el del directorio)")
    parser.add_argument("--env-file", default=str(ROOT / ".env"), help="de aquí salen usuario y contraseña")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--stimulus", choices=("lost", "crash"), default="lost")
    parser.add_argument("--container", help="contenedor a afectar (por defecto, el primario actual)")
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--stimulus-at", type=float, default=10.0)
    parser.add_argument("--every-ms", type=float, default=20.0)
    parser.add_argument("--recover-timeout", type=float, default=15.0)
    parser.add_argument("--write-timeout", type=float, default=2.0,
                        help="tope por conexión o escritura; pasado, cuenta como fallida")
    parser.add_argument("--max-rto-s", type=float, help="si se da, sale con 1 cuando el RTO lo supera")
    parser.add_argument("--max-rpo-rows", type=int, default=0)
    parser.add_argument("--out")
    args = parser.parse_args()

    result = run(args)
    result["taken_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    if args.max_rto_s is not None:
        problems = verdict(result["resultado"], args.max_rto_s, args.max_rpo_rows)
        for problem in problems:
            print(f"FALLA: {problem}", file=sys.stderr)
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
