#!/usr/bin/env python3
"""Smoke del Hot Spare de PostgreSQL (escenario R1, ADR 0035).

Corre en un proyecto de Compose aislado (sin container_name fijos y con pg-router en
127.0.0.1:55432), así que no toca el stack ni los datos de quien lo ejecuta. Solo levanta la base:
los dos nodos, pg-sentinel, pg-router y postgres-init.

1. Espera a que el standby esté sincronizado.
2. Nodo perdido (`docker kill`): exige RTO ≤ --max-rto-s y RPO = 0 (bench/db_failover.py).
3. Vuelve a unir el primario viejo como standby (pg_rewind) y espera la sincronía.
4. Caída del proceso con reinicio (`pg_ctl stop -m immediate`): mismo criterio.
5. Sin split brain: un solo primario y ningún nodo aislado al final.

Uso:
    python scripts/replication_smoke.py           # se limpia al terminar
    python scripts/replication_smoke.py --keep    # deja el proyecto para inspeccionarlo
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODES = ("postgres", "postgres-replica")
SERVICES = ("env-check", "postgres", "postgres-replica", "postgres-init", "pg-sentinel", "pg-router")
PORT = 55432
STATE_PY = ("import urllib.request;"
            "print(urllib.request.urlopen('http://127.0.0.1:8090/healthz').read().decode())")


def override() -> str:
    lines = ["services:"]
    for service in SERVICES:
        lines += [f"  {service}:", "    container_name: !reset null"]
        if service == "pg-router":
            lines += ["    ports: !override", f'      - "127.0.0.1:{PORT}:5432"']
    return "\n".join(lines) + "\n"


def run(cmd: list[str], env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:5])}… falló:\n{(result.stderr or result.stdout).strip()[-1500:]}")
    return result


def state(env: dict[str, str]) -> dict:
    out = run(["docker", "compose", "exec", "-T", "pg-sentinel", "python", "-c", STATE_PY], env, check=False)
    return json.loads(out.stdout) if out.returncode == 0 else {}


def wait_in_sync(env: dict[str, str], timeout: float = 180) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = state(env)
        if current.get("primary") and current.get("standby_in_sync") and not current.get("fenced"):
            return current
        time.sleep(1)
    raise RuntimeError(f"el standby no se sincronizó en {timeout} s: {state(env)}")


def failover(env: dict[str, str], stimulus: str, max_rto: float, out: Path) -> bool:
    cmd = [sys.executable, str(ROOT / "bench" / "db_failover.py"), "--project", env["COMPOSE_PROJECT_NAME"],
           "--port", str(PORT), "--stimulus", stimulus, "--duration", "20", "--stimulus-at", "5",
           "--max-rto-s", str(max_rto), "--max-rpo-rows", "0", "--out", str(out)]
    result = run(cmd, env, check=False)
    summary = json.loads(out.read_text(encoding="utf-8"))["resultado"]
    ok = result.returncode == 0
    print(f"  {'✓' if ok else '✗'} {stimulus}: RTO {summary['rto_s']} s, RPO {summary['rpo_rows']} filas, "
          f"{summary['writes_ok']} escrituras confirmadas y {summary['writes_failed']} fallidas")
    if not ok:
        print(result.stderr.strip())
    return ok


def rejoin_stopped(env: dict[str, str]) -> None:
    for node in NODES:
        running = run(["docker", "compose", "ps", "-q", "--status", "running", node], env).stdout.strip()
        if not running:
            run(["docker", "compose", "run", "--rm", "--no-deps", node, "rejoin"], env)
            run(["docker", "compose", "up", "-d", "--no-deps", node], env)
            print(f"  ✓ {node} vuelto a unir como standby (pg_rewind)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="no borrar el proyecto aislado al terminar")
    parser.add_argument("--max-rto-s", type=float, default=10.0)
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args()

    project = f"tint-r1-{secrets.token_hex(3)}"
    workdir = Path(tempfile.mkdtemp(prefix="tint-r1-"))
    (workdir / "isolated.yml").write_text(override(), encoding="utf-8")
    env = dict(os.environ, COMPOSE_PROJECT_NAME=project,
               COMPOSE_FILE=os.pathsep.join([str(ROOT / "docker-compose.yml"), str(workdir / "isolated.yml")]))
    up = ["docker", "compose", "up", "-d", "--wait", "pg-router", "postgres-replica"]
    if not args.no_build:
        up.append("--build")
    results: list[bool] = []
    print(f"Proyecto aislado: {project}")
    try:
        run(up, env)
        print(f"  ✓ standby sincronizado: {wait_in_sync(env)}")
        results.append(failover(env, "lost", args.max_rto_s, workdir / "lost.json"))
        rejoin_stopped(env)
        wait_in_sync(env)
        results.append(failover(env, "crash", args.max_rto_s, workdir / "crash.json"))
        final = state(env)
        no_split = bool(final.get("primary")) and not final.get("fenced")
        print(f"  {'✓' if no_split else '✗'} un solo primario al final: {final}")
        results.append(no_split)
    except RuntimeError as exc:
        print(f"  ✗ {exc}")
        results.append(False)
        for service in ("pg-sentinel", "pg-router", *NODES):
            print(run(["docker", "compose", "logs", "--tail", "30", service], env, check=False).stdout)
    finally:
        if args.keep:
            print(f"Proyecto conservado: COMPOSE_PROJECT_NAME={project} COMPOSE_FILE={env['COMPOSE_FILE']}")
        else:
            run(["docker", "compose", "down", "-v", "--remove-orphans"], env, check=False)
            shutil.rmtree(workdir, ignore_errors=True)
    ok = all(results)
    print("R1 OK" if ok else "R1 FALLÓ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
