#!/usr/bin/env python3
"""Banco del patrón P2 Competing Consumers en media-worker (antes / proyección del después).

Levanta un proyecto de Compose aislado (`tintcc`, bench/compose.competing.yml) con PostgreSQL,
Redis, MinIO e identity-api, y para cada corrida N contenedores `cc-worker-{i}` con la imagen real
de media-worker. El código del worker NO se modifica: el contenedor arranca con un envoltorio
(`WORKER_ENTRY`) que llama al `main()` real y solo:
  - fija `count` (lo que lee cada `XREADGROUP`; 10 = código actual) y `claim_idle_ms`;
  - registra en Redis (`cc:log`) inicio, fin y consumidor de cada ejecución del handler.

Uso (desde la raíz; necesita boto3, psycopg y redis en el Python que lo corre):
  python3 bench/competing_consumers.py up
  python3 bench/competing_consumers.py smoke
  python3 bench/competing_consumers.py batch --workers 1,2,3,4,6 --count 1 --profile reencode --reps 3
  python3 bench/competing_consumers.py users --workers 0,1,2,3,4,6 --vus 500
  python3 bench/competing_consumers.py recovery --claim-idle-ms 30000
  python3 bench/competing_consumers.py down

Cada corrida añade una fila a docs/metricas-p2-competing-consumers.csv y el detalle por vídeo a
bench/results/cc/. Método y resultados: docs/informe-p2-competing-consumers.md.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import secrets
import statistics
import subprocess
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import boto3
import psycopg
import redis

BENCH = Path(__file__).parent
ROOT = BENCH.parent
RESULTS = BENCH / "results" / "cc"
VIDEOS = RESULTS / "videos"
CSV_PATH = ROOT / "docs" / "metricas-p2-competing-consumers.csv"
BASE_COMPOSE = BENCH / "compose.competing.yml"
WORKERS_COMPOSE = RESULTS / "compose.workers.yml"
SECRETS_FILE = RESULTS / "secrets.env"
PROJECT = "tintcc"
WORKER_IMAGE = "tintcc-media-worker:bench"
K6_IMAGE = "grafana/k6:2.4.0"
STREAM = "media:uploads"
GROUP = "media-workers"
BUCKET = "tint-media"
PG_DSN = "postgresql://tint:{pw}@127.0.0.1:55432/tint"
REDIS_URL = "redis://127.0.0.1:56379"
S3_URL = "http://127.0.0.1:59000"
IDENTITY_URL = "http://127.0.0.1:58081"
INVITE_CODE = "CCBENCH00001"

CSV_FIELDS = [
    "fecha", "commit", "prueba", "perfil", "n_workers", "count", "claim_idle_ms", "lote",
    "llegadas", "repeticion", "makespan_s", "throughput_vpm", "espera_p50_s", "espera_p95_s",
    "lat_p50_s", "lat_p95_s", "lat_max_s", "servicio_p50_s", "speedup", "eficiencia",
    "cpu_host_avg_pct", "cpu_host_max_pct", "cpu_workers_avg_pct", "mem_worker_max_mib",
    "videos_por_worker", "fallidos", "duplicados", "recuperacion_s", "k6_vus", "k6_p50_ms",
    "k6_p95_ms", "k6_p99_ms", "k6_rps", "k6_fallos_pct", "notas",
]

# Envoltorio del contenedor: el main() real, con count/claim_idle_ms del banco y registro por vídeo.
WORKER_ENTRY = r"""
import json, os, sys, time
import media_worker.consumer as cm
import media_worker.__main__ as m
cm.CLAIM_INTERVAL_S = float(os.environ.get("CC_CLAIM_INTERVAL_S", cm.CLAIM_INTERVAL_S))
_build = m.build_consumer
def build(env, **kw):
    c = _build(env, **kw)
    c.count = int(os.environ["CC_COUNT"])
    c.claim_idle_ms = int(os.environ["CC_CLAIM_IDLE_MS"])
    handler, r, name = c.handler, c.redis, c.consumer
    def logged(video_id):
        t0 = time.time()
        r.hset("cc:inprog", video_id, name)
        ok = False
        try:
            out = handler(video_id)
            ok = True
            return out
        finally:
            r.hdel("cc:inprog", video_id)
            r.rpush("cc:log", json.dumps({"vid": video_id, "c": name, "t0": t0, "t1": time.time(), "ok": ok}))
    c.handler = logged
    return c
m.build_consumer = build
sys.exit(m.main())
"""


# ---------------------------------------------------------------- infraestructura

def load_secrets() -> dict[str, str]:
    if not SECRETS_FILE.exists():
        RESULTS.mkdir(parents=True, exist_ok=True)
        values = {k: secrets.token_hex(24) for k in
                  ("CC_PG_PASSWORD", "CC_MINIO_PASSWORD", "CC_INTERNAL_SECRET", "CC_JWT_SECRET")}
        SECRETS_FILE.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        SECRETS_FILE.chmod(0o600)
    return dict(line.split("=", 1) for line in SECRETS_FILE.read_text().split())


def compose(*args: str, check: bool = True, workers: bool = False) -> subprocess.CompletedProcess:
    files = ["-f", str(BASE_COMPOSE)]
    if workers and WORKERS_COMPOSE.exists():
        files += ["-f", str(WORKERS_COMPOSE)]
    env = {**os.environ, **load_secrets()}
    return subprocess.run(["docker", "compose", "-p", PROJECT, *files, *args], check=check, env=env,
                          capture_output=True, text=True)


def clients():
    s = load_secrets()
    pg = psycopg.connect(PG_DSN.format(pw=s["CC_PG_PASSWORD"]), autocommit=True)
    r = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    s3 = boto3.client("s3", endpoint_url=S3_URL, aws_access_key_id="tintadmin",
                      aws_secret_access_key=s["CC_MINIO_PASSWORD"], region_name="us-east-1")
    return pg, r, s3


def cmd_up(_args=None) -> None:
    out = compose("up", "-d", "--wait", check=False)
    if out.returncode:
        raise SystemExit(out.stderr[-2000:])
    pg, _r, s3 = clients()
    try:
        s3.create_bucket(Bucket=BUCKET)
    except s3.exceptions.BucketAlreadyOwnedByYou:
        pass
    for name in ("reencode", "remux"):
        s3.upload_file(str(VIDEOS / f"{name}.mp4"), BUCKET, f"cc-src/{name}.mp4")
    host = pg.execute(
        "INSERT INTO users (provider_sub, email, display_name) VALUES ('cc-bench-host','cc@bench.local','CC')"
        " ON CONFLICT DO NOTHING RETURNING id").fetchone()
    host_id = host[0] if host else pg.execute(
        "SELECT id FROM users WHERE provider_sub='cc-bench-host'").fetchone()[0]
    room = pg.execute("SELECT id FROM rooms WHERE host_id=%s", (host_id,)).fetchone()
    room_id = room[0] if room else pg.execute(
        "INSERT INTO rooms (host_id, title) VALUES (%s,'CC bench') RETURNING id", (host_id,)).fetchone()[0]
    pg.execute("INSERT INTO invitations (code, room_id, expires_at) VALUES (%s,%s, now() + interval '30 days')"
               " ON CONFLICT (code) DO NOTHING", (INVITE_CODE, room_id))
    print(f"infra lista (sala {room_id})")


def cmd_down(_args=None) -> None:
    compose("down", "-v", "--remove-orphans", check=False, workers=True)
    print("banco tintcc eliminado (volúmenes incluidos)")


def write_workers(n: int, count: int, claim_idle_ms: int, claim_interval_s: float) -> None:
    s = load_secrets()
    lines = ["services:"]
    for i in range(1, n + 1):
        lines += [
            f"  cc-worker-{i}:",
            f"    image: {WORKER_IMAGE}",
            "    command: [\"python\", \"-c\", " + json.dumps(WORKER_ENTRY) + "]",
            "    deploy: {resources: {limits: {memory: 1G}}}",
            "    environment:",
            f"      DATABASE_URL: postgresql://tint:{s['CC_PG_PASSWORD']}@postgres:5432/tint",
            "      REDIS_URL: redis://redis:6379",
            "      S3_ENDPOINT_URL: http://minio:9000",
            "      S3_ACCESS_KEY: tintadmin",
            f"      S3_SECRET_KEY: {s['CC_MINIO_PASSWORD']}",
            f"      MINIO_BUCKET: {BUCKET}",
            f"      MEDIA_WORKER_CONSUMER: cc-worker-{i}",
            "      LOG_LEVEL: warn",
            f"      CC_COUNT: '{count}'",
            f"      CC_CLAIM_IDLE_MS: '{claim_idle_ms}'",
            f"      CC_CLAIM_INTERVAL_S: '{claim_interval_s}'",
        ]
    WORKERS_COMPOSE.write_text("\n".join(lines) + "\n" if n else "services: {}\n")


def worker_names(n: int) -> list[str]:
    return [f"cc-worker-{i}" for i in range(1, n + 1)]


def stop_workers() -> None:
    names = [line for line in compose("ps", "-a", "--services", workers=True, check=False).stdout.split()
             if line.startswith("cc-worker-")]
    if names:
        compose("rm", "-sf", *names, workers=True, check=False)


def start_workers(n: int, r) -> None:
    if not n:
        return
    out = compose("up", "-d", "--no-deps", *worker_names(n), workers=True, check=False)
    if out.returncode:
        raise SystemExit(out.stderr[-2000:])
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            consumers = {c["name"] for c in r.xinfo_consumers(STREAM, GROUP)}
        except redis.ResponseError:
            consumers = set()
        if set(worker_names(n)) <= consumers:
            return
        time.sleep(0.2)
    raise SystemExit("los workers no se registraron en el grupo a tiempo")


def reset_state(pg, r) -> None:
    stop_workers()
    r.delete(STREAM, "analytics:events", "cc:log", "cc:inprog")
    r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    pg.execute("DELETE FROM videos")


def seed_videos(pg, s3, lote: int, profile: str) -> list[str]:
    room_id = pg.execute("SELECT id FROM rooms LIMIT 1").fetchone()[0]
    ids = []
    for _ in range(lote):
        vid = str(uuid.uuid4())
        key = f"incoming/{vid}/original.mp4"
        s3.copy_object(Bucket=BUCKET, Key=key, CopySource={"Bucket": BUCKET, "Key": f"cc-src/{profile}.mp4"})
        size = (VIDEOS / f"{profile}.mp4").stat().st_size
        pg.execute("INSERT INTO videos (id, room_id, storage_key, content_type, size_bytes, status)"
                   " VALUES (%s,%s,%s,'video/mp4',%s,'pending')", (vid, room_id, key, size))
        ids.append(vid)
    return ids


# ---------------------------------------------------------------- muestreo de recursos

class Sampler:
    """CPU del host (/proc/stat) y `docker stats` de los workers, cada ~1 s, en un hilo."""

    def __init__(self, project: str = PROJECT):
        self.project = project
        self.host: list[float] = []
        self.workers_cpu: list[float] = []
        self.worker_mem: float = 0.0
        self._stop = threading.Event()

    @staticmethod
    def _cpu_times():
        parts = Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]
        values = list(map(int, parts))
        idle = values[3] + values[4]
        return idle, sum(values)

    def _host_loop(self):
        idle0, total0 = self._cpu_times()
        while not self._stop.wait(1.0):
            idle1, total1 = self._cpu_times()
            if total1 > total0:
                self.host.append(100.0 * (1 - (idle1 - idle0) / (total1 - total0)))
            idle0, total0 = idle1, total1

    def _docker_loop(self):
        while not self._stop.is_set():
            out = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.Name}};{{.CPUPerc}};{{.MemUsage}}"],
                capture_output=True, text=True).stdout
            total = 0.0
            seen = False
            for line in out.splitlines():
                name, cpu, mem = line.split(";")
                if "cc-worker-" not in name:
                    continue
                seen = True
                total += float(cpu.rstrip("%") or 0)
                self.worker_mem = max(self.worker_mem, _mib(mem.split("/")[0].strip()))
            if seen:
                self.workers_cpu.append(total)

    def __enter__(self):
        self._threads = [threading.Thread(target=self._host_loop, daemon=True),
                         threading.Thread(target=self._docker_loop, daemon=True)]
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)


def _mib(text: str) -> float:
    units = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "B": 1 / 1024 / 1024, "kB": 1 / 1024, "MB": 1, "GB": 1024}
    for unit in sorted(units, key=len, reverse=True):
        if text.endswith(unit):
            return float(text[: -len(unit)]) * units[unit]
    return 0.0


# ---------------------------------------------------------------- k6 (500 usuarios)

def start_k6(vus: int, duration_s: int, tag: str):
    out = RESULTS / f"k6-{tag}.json"
    out.unlink(missing_ok=True)
    cmd = ["docker", "run", "--rm", "--network", "host", "-u", f"{os.getuid()}:{os.getgid()}",
           "-v", f"{BENCH / 'k6'}:/scripts:ro", "-v", f"{RESULTS}:/out",
           "-e", f"BASE_URL={IDENTITY_URL}", "-e", f"VUS={vus}", "-e", f"DURATION={duration_s}s",
           "-e", f"CODE={INVITE_CODE}", K6_IMAGE, "run", "--quiet",
           "--summary-export", f"/out/{out.name}", "/scripts/competing-users.js"]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True), out


def k6_metrics(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())["metrics"]
    dur = data["http_req_duration"]
    return {
        "k6_p50_ms": round(dur["med"], 2),
        "k6_p95_ms": round(dur["p(95)"], 2),
        "k6_p99_ms": round(dur.get("p(99)", 0), 2),
        "k6_rps": round(data["http_reqs"]["rate"], 1),
        "k6_fallos_pct": round(100 * data["http_req_failed"]["value"], 2),
    }


# ---------------------------------------------------------------- una corrida

def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def run_once(*, prueba: str, n: int, count: int, profile: str, lote: int, rep: int,
             arrivals: str = "rafaga", rate_per_min: float = 0.0, claim_idle_ms: int = 900_000,
             claim_interval_s: float = 60.0, k6_vus: int = 0, k6_window_s: int = 0,
             kill: str = "", notas: str = "", baseline: float | None = None, timeout_s: int = 1800) -> dict:
    pg, r, s3 = clients()
    reset_state(pg, r)
    write_workers(n, count, claim_idle_ms, claim_interval_s)
    ids = seed_videos(pg, s3, lote, profile)
    start_workers(n, r)
    time.sleep(1.0)
    tag = f"{prueba}-{profile}-n{n}-c{count}-r{rep}-{int(time.time())}"

    k6_proc = k6_out = None
    if k6_vus:
        k6_proc, k6_out = start_k6(k6_vus, k6_window_s, tag)
        time.sleep(5)  # que la carga de usuarios esté estable antes de las subidas

    added: dict[str, float] = {}
    killed_at = None
    recovered_vid = None
    with Sampler() as sampler:
        t_start = time.time()
        rng = random.Random(1000 + rep)
        if arrivals == "rafaga":
            for vid in ids:
                r.xadd(STREAM, {"video_id": vid})
                added[vid] = time.time()
        else:
            # Poisson con tasa fija: el hilo publica mientras el principal sondea.
            def feeder():
                for vid in ids:
                    time.sleep(rng.expovariate(rate_per_min / 60.0))
                    r.xadd(STREAM, {"video_id": vid})
                    added[vid] = time.time()
            threading.Thread(target=feeder, daemon=True).start()

        done_at: dict[str, float] = {}
        statuses: dict[str, str] = {}
        while len(done_at) < lote and time.time() - t_start < timeout_s:
            if kill and killed_at is None and n > 1:
                inprog = r.hgetall("cc:inprog")
                victim = next((vid for vid, c in inprog.items() if c == "cc-worker-1"), None)
                if victim and time.time() - t_start > 2:
                    action = ["kill"] if kill == "muere" else ["restart", "-t", "0"]
                    cid = compose("ps", "-q", "cc-worker-1", workers=True).stdout.strip()
                    subprocess.run(["docker", *action, cid], capture_output=True)
                    killed_at, recovered_vid = time.time(), victim
            rows = pg.execute("SELECT id::text, status FROM videos WHERE status IN ('ready','failed')").fetchall()
            now = time.time()
            for vid, status in rows:
                if vid not in done_at:
                    done_at[vid] = now
                    statuses[vid] = status
            time.sleep(0.25)
        if lote == 0 and k6_proc:
            # Línea base sin workers: solo los 500 usuarios, para comparar la interferencia.
            k6_proc.wait(timeout=k6_window_s + 120)
        t_end = max(done_at.values(), default=time.time())

    k6 = {}
    if k6_proc:
        k6_proc.wait(timeout=k6_window_s + 120)
        k6 = k6_metrics(k6_out)

    log = [json.loads(x) for x in r.lrange("cc:log", 0, -1)]
    stop_workers()

    execs: dict[str, list[dict]] = {}
    for e in log:
        execs.setdefault(e["vid"], []).append(e)
    first_add = min(added.values()) if added else t_start
    latencies = [done_at[v] - added[v] for v in done_at if v in added]
    waits = [min(e["t0"] for e in execs[v]) - added[v] for v in execs if v in added]
    service = [e["t1"] - e["t0"] for e in log if e["ok"]]
    per_worker: dict[str, int] = {}
    for e in log:
        if e["ok"]:
            per_worker[e["c"]] = per_worker.get(e["c"], 0) + 1
    makespan = t_end - first_add
    recovery = ""
    if killed_at and recovered_vid in done_at:
        recovery = round(done_at[recovered_vid] - killed_at, 2)

    with (RESULTS / f"detalle-{tag}.json").open("w") as fh:
        json.dump({"added": added, "done": done_at, "status": statuses, "log": log}, fh)

    row = {
        "fecha": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                 capture_output=True, text=True).stdout.strip(),
        "prueba": prueba, "perfil": profile, "n_workers": n, "count": count,
        "claim_idle_ms": claim_idle_ms, "lote": lote,
        "llegadas": arrivals if arrivals == "rafaga" else f"poisson {rate_per_min}/min",
        "repeticion": rep,
        "makespan_s": round(makespan, 2) if n else "",
        "throughput_vpm": round(60 * len(done_at) / makespan, 2) if n and makespan > 0 else "",
        "espera_p50_s": round(pct(waits, 0.5), 2), "espera_p95_s": round(pct(waits, 0.95), 2),
        "lat_p50_s": round(pct(latencies, 0.5), 2), "lat_p95_s": round(pct(latencies, 0.95), 2),
        "lat_max_s": round(max(latencies, default=0), 2),
        "servicio_p50_s": round(pct(service, 0.5), 2),
        "speedup": round(baseline / makespan, 2) if baseline and n else "",
        "eficiencia": round(baseline / makespan / n, 2) if baseline and n else "",
        "cpu_host_avg_pct": round(statistics.fmean(sampler.host), 1) if sampler.host else "",
        "cpu_host_max_pct": round(max(sampler.host), 1) if sampler.host else "",
        "cpu_workers_avg_pct": round(statistics.fmean(sampler.workers_cpu), 1) if sampler.workers_cpu else "",
        "mem_worker_max_mib": round(sampler.worker_mem, 1) if n else "",
        "videos_por_worker": " ".join(f"{k.removeprefix('cc-worker-')}:{v}" for k, v in sorted(per_worker.items())),
        "fallidos": sum(1 for s in statuses.values() if s == "failed") + (lote - len(done_at) if n else 0),
        "duplicados": sum(max(0, len(v) - 1) for v in execs.values()),
        "recuperacion_s": recovery,
        "k6_vus": k6_vus or "", **{k: "" for k in ("k6_p50_ms", "k6_p95_ms", "k6_p99_ms", "k6_rps", "k6_fallos_pct")},
        **k6, "notas": notas,
    }
    append_csv(row)
    print(f"[{prueba}] {profile} N={n} count={count} rep={rep}: makespan={row['makespan_s']} s "
          f"lat_p95={row['lat_p95_s']} s reparto={row['videos_por_worker']} "
          f"cpu_host={row['cpu_host_avg_pct']} k6_p95={row.get('k6_p95_ms')}", flush=True)
    return row


def append_csv(row: dict) -> None:
    new = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def ints(text: str) -> list[int]:
    return [int(x) for x in text.split(",") if x != ""]


# ---------------------------------------------------------------- comandos

def cmd_smoke(_args) -> None:
    run_once(prueba="smoke", n=1, count=10, profile="remux", lote=2, rep=1, notas="smoke")


def cmd_batch(args) -> None:
    for rep in range(1, args.reps + 1):
        baseline = None
        for n in ints(args.workers):
            row = run_once(prueba=args.prueba, n=n, count=args.count, profile=args.profile, lote=args.lote,
                           rep=rep, baseline=baseline or args.baseline, notas=args.notas)
            if n == 1 and baseline is None and not args.baseline:
                baseline = row["makespan_s"]


def cmd_users(args) -> None:
    for rep in range(1, args.reps + 1):
        for n in ints(args.workers):
            run_once(prueba="usuarios500", n=n, count=args.count, profile=args.profile, lote=args.lote if n else 0,
                     rep=rep, arrivals="poisson", rate_per_min=args.rate, k6_vus=args.vus,
                     k6_window_s=args.window, notas=args.notas)


def cmd_recovery(args) -> None:
    for rep in range(1, args.reps + 1):
        for mode in args.modes.split(","):
            run_once(prueba=f"recuperacion-{mode}", n=args.n, count=1, profile=args.profile, lote=args.lote,
                     rep=rep, claim_idle_ms=args.claim_idle_ms, claim_interval_s=args.claim_interval_s,
                     kill=mode, notas=args.notas)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("up").set_defaults(fn=cmd_up)
    sub.add_parser("down").set_defaults(fn=cmd_down)
    sub.add_parser("smoke").set_defaults(fn=cmd_smoke)

    b = sub.add_parser("batch", help="lote en ráfaga (M1-M4)")
    b.add_argument("--prueba", default="lote10")
    b.add_argument("--workers", default="1,3")
    b.add_argument("--count", type=int, default=10, help="10 = código actual; 1 = patrón")
    b.add_argument("--profile", default="reencode", choices=["reencode", "remux"])
    b.add_argument("--lote", type=int, default=10)
    b.add_argument("--reps", type=int, default=3)
    b.add_argument("--baseline", type=float, default=0.0, help="makespan de N=1 para el speedup")
    b.add_argument("--notas", default="")
    b.set_defaults(fn=cmd_batch)

    u = sub.add_parser("users", help="~500 usuarios: k6 contra identity-api + subidas Poisson (M5/M7)")
    u.add_argument("--workers", default="0,1,2,3,4,6")
    u.add_argument("--count", type=int, default=1)
    u.add_argument("--profile", default="reencode", choices=["reencode", "remux"])
    u.add_argument("--lote", type=int, default=20)
    u.add_argument("--rate", type=float, default=8.0, help="subidas por minuto")
    u.add_argument("--vus", type=int, default=500)
    u.add_argument("--window", type=int, default=150, help="duración de k6 en s")
    u.add_argument("--reps", type=int, default=1)
    u.add_argument("--notas", default="")
    u.set_defaults(fn=cmd_users)

    rc = sub.add_parser("recovery", help="worker que muere o reinicia a mitad del lote (M6)")
    rc.add_argument("--n", type=int, default=3)
    rc.add_argument("--modes", default="muere,reinicia")
    rc.add_argument("--profile", default="reencode", choices=["reencode", "remux"])
    rc.add_argument("--lote", type=int, default=10)
    rc.add_argument("--claim-idle-ms", type=int, default=30_000)
    rc.add_argument("--claim-interval-s", type=float, default=10.0)
    rc.add_argument("--reps", type=int, default=1)
    rc.add_argument("--notas", default="")
    rc.set_defaults(fn=cmd_recovery)

    args = p.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    args.fn(args)


if __name__ == "__main__":
    main()
