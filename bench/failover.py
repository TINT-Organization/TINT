#!/usr/bin/env python3
"""Conmutación por error de identity-api (ADR 0032) medida por la entrada real.

Modo sondeo (por defecto): un flujo constante de `GET /api/v1/healthz` (p. ej. 400 peticiones, una
cada 25 ms) por el gateway; a los `--kill-at` segundos detiene una réplica de identity-api con
SIGTERM y anota cuántas respuestas fueron 200 y cuántas fallaron, y la ventana de fallos.

Modo carga (`--k6-rate`): la mezcla de la API del banco (bench/k6/api.js) a tasa fija y, a los
`--kill-at` segundos, la misma detención; informa el % de errores total y por segundo.

  python3 bench/failover.py --project tintevo --port 8443 --out bench/results/failover-e4.json
  python3 bench/failover.py --project tintevo --port 8443 --k6-rate 60 --k6-duration 60s --kill-at 20 \\
      --out bench/results/failover-k6-e4.json

R3 (escenario 3, patrón Cluster): conmutación del primario de Redis bajo carga del Canal Sync.
Levanta bench/k6/sync_failover.js (50 conexiones que reconectan), mata el primario que Sentinel
reporta a los --kill-at s y mide el hueco de servicio por los HEARTBEAT que el servidor deja de
emitir (sync_recovery_window). Por defecto entra por el gateway (`--via gateway`,
wss://localhost:PORT/ws/sync): con P1 (ADR 0033) sync-core corre en réplicas sin puerto publicado.
`--via direct` conecta a ws://IP:PORT (una instancia de sync-core con su puerto publicado).
Requiere el overlay sentinel y JWT_SECRET (el mismo de sync-core):

  JWT_SECRET=... python3 bench/failover.py --target sync-redis --project tintp4 --port 8443 \\
      --vus 50 --k6-duration 90s --kill-at 15 --out bench/results/r3/failover-1.json

Solo biblioteca estándar (k6 corre en su imagen de Docker si no está instalado).
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import math
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
K6_IMAGE = "grafana/k6:2.4.0"


def summarize_probes(samples: list[tuple[float, int]], kill_at: float) -> dict:
    """samples: (segundos desde el inicio, estado HTTP; 0 = sin respuesta). Ventana de fallos tras la detención."""
    ok = sum(1 for _, status in samples if status == 200)
    failed = [(t, status) for t, status in samples if status != 200]
    by_status: dict[str, int] = {}
    for _, status in samples:
        by_status[str(status)] = by_status.get(str(status), 0) + 1
    out = {"total": len(samples), "ok": ok, "fallidas": len(failed), "estados": by_status,
           "pct_ok": round(100.0 * ok / len(samples), 2) if samples else None}
    after = [t for t, _ in failed if t >= kill_at]
    if after:
        out["primer_fallo_s"] = round(min(after) - kill_at, 3)
        out["ultimo_fallo_s"] = round(max(after) - kill_at, 3)
    # Recuperación: primera respuesta 200 tras el último fallo.
    if failed:
        last = max(t for t, _ in failed)
        recovered = [t for t, status in samples if status == 200 and t > last]
        out["recupera_s"] = round(min(recovered) - kill_at, 3) if recovered else None
    return out


def failures_per_second(rows: list[tuple[float, bool]], start: float) -> list[dict]:
    """rows: (epoch, falló) de cada petición de k6 → [{segundo, total, fallidas}]."""
    buckets: dict[int, list[int]] = {}
    for epoch, failed in rows:
        second = math.floor(epoch - start)
        bucket = buckets.setdefault(second, [0, 0])
        bucket[0] += 1
        bucket[1] += int(failed)
    return [{"s": s, "total": t, "fallidas": f} for s, (t, f) in sorted(buckets.items())]


# --- R3 (escenario 3): resumen de la caída del primario de Redis bajo carga del Canal Sync -------
#
# Lógica pura que resumirá la prueba de conmutación por error de sync-core (medir comandos perdidos
# y segundos a recuperar cuando Sentinel promueve la réplica). La prueba en vivo que la alimenta
# (abrir /ws/sync, enviar comandos del host y detener el primario que Sentinel reporta) queda fuera
# de este PR: está pendiente de estabilizar.


def summarize_sync_commands(cmds: list[tuple[float, bool]], kill_at: float) -> dict:
    """R3: comandos del host a sync-core durante la caída del primario de Redis.

    cmds: (segundos desde el inicio, ACK recibido). Cuenta aciertos y fallos, la ventana de fallos
    tras la caída del primario y la recuperación (primer ACK tras el último fallo)."""
    cmds = sorted(cmds)
    ok = sum(1 for _, acked in cmds if acked)
    failed = [t for t, acked in cmds if not acked]
    out = {"total": len(cmds), "ok": ok, "fallidos": len(failed),
           "pct_ok": round(100.0 * ok / len(cmds), 2) if cmds else None}
    if failed:
        out["primer_fallo_s"] = round(min(failed) - kill_at, 3)
        out["ultimo_fallo_s"] = round(max(failed) - kill_at, 3)
        last = max(failed)
        recovered = [t for t, acked in cmds if acked and t > last]
        out["recupera_s"] = round(min(recovered) - kill_at, 3) if recovered else None
    return out


def redis_primary_container(master_ip: str, containers: dict[str, str]) -> str | None:
    """Nombre del contenedor cuya IP coincide con la que Sentinel reporta como primario."""
    for name, ip in containers.items():
        if ip == master_ip:
            return name
    return None


def parse_metric(csv_lines: list[str], metric_name: str) -> list[tuple[float, float]]:
    """(epoch, valor) de cada muestra de `metric_name` en el CSV de k6."""
    rows: list[tuple[float, float]] = []
    for row in csv.DictReader(csv_lines):
        if row.get("metric_name") == metric_name:
            rows.append((float(row["timestamp"]), float(row["metric_value"])))
    return rows


def parse_ack_latency(csv_lines: list[str]) -> list[tuple[float, float]]:
    """(epoch, latencia_ms) de cada ACK, leídos de `sync_ack_latency_ms` en el CSV de k6."""
    rows: list[tuple[float, float]] = []
    for row in csv.DictReader(csv_lines):
        if row.get("metric_name") == "sync_ack_latency_ms":
            rows.append((float(row["timestamp"]), float(row["metric_value"])))
    return rows


def ack_latency_recovery(rows: list[tuple[float, float]], kill_epoch: float,
                         umbral_ms: float = 100.0) -> dict:
    """Pico de latencia de ACK tras la caída y segundos hasta volver por debajo del umbral.

    rows: (epoch, latencia_ms). `pico_ms` = máxima latencia tras el kill. `recupera_s` = primer
    ACK, tras el kill y tras el pico, con latencia <= umbral; None si nunca vuelve a bajar."""
    after = sorted((t, ms) for t, ms in rows if t >= kill_epoch)
    out: dict = {"pico_ms": None, "umbral_ms": umbral_ms, "recupera_s": None, "acks_tras_caida": len(after)}
    if not after:
        return out
    out["pico_ms"] = max(ms for _, ms in after)
    # El pico primero: la recuperación es el primer ACK bajo umbral que ocurre después del pico.
    pico_epoch = next(t for t, ms in after if ms == out["pico_ms"])
    for t, ms in after:
        if t >= pico_epoch and ms <= umbral_ms:
            out["recupera_s"] = round(t - kill_epoch, 3)
            break
    return out


def parse_sync_commands(csv_lines: list[str]) -> list[tuple[float, bool]]:
    """(epoch, acked) por comando del host, leídos del CSV de k6 del bench de conmutación.

    `sync_cmd_ok` = el comando recibió ACK; `sync_cmd_fail` = timeout o cierre. El resto de métricas
    se ignoran. Alimenta summarize_sync_commands (tras restarle el epoch de la caída)."""
    rows: list[tuple[float, bool]] = []
    for row in csv.DictReader(csv_lines):
        name = row.get("metric_name")
        if name == "sync_cmd_ok":
            rows.append((float(row["timestamp"]), True))
        elif name == "sync_cmd_fail":
            rows.append((float(row["timestamp"]), False))
    return rows


def sync_recovery_window(sample_epochs: list[float], kill_epoch: float) -> dict:
    """R3: ventana de recuperación del Canal Sync a partir de la actividad por segundo en k6.

    sample_epochs: epoch (s) de cada muestra de una métrica que k6 emite mientras el canal sirve
    (p. ej. sync_broadcast_latency_ms). Agrupa por segundo relativo a la caída del primario y busca
    el hueco: la última actividad antes de que el tráfico se detenga y el primer segundo con
    tráfico después del hueco. `hueco_s` = recupera_s − ultima_actividad_s.

    Devuelve `recupera_s`/`hueco_s` en None si el tráfico nunca se detiene o nunca vuelve."""
    seconds = sorted({math.floor(e - kill_epoch) for e in sample_epochs})
    out = {"muestras": len(sample_epochs), "ultima_actividad_s": None,
           "recupera_s": None, "hueco_s": None}
    if not seconds:
        return out
    # Busca la primera discontinuidad (segundo sin actividad) para delimitar el hueco.
    for i in range(len(seconds) - 1):
        if seconds[i + 1] > seconds[i] + 1:
            out["ultima_actividad_s"] = seconds[i]
            out["recupera_s"] = seconds[i + 1]
            out["hueco_s"] = seconds[i + 1] - seconds[i]
            return out
    # Tráfico continuo: o nunca se detuvo, o se detuvo y no volvió.
    out["ultima_actividad_s"] = seconds[-1]
    return out


# --- E/S -----------------------------------------------------------------------------------------


def replicas(project: str) -> list[str]:
    out = subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
                          "--filter", "label=com.docker.compose.service=identity-api", "--format", "{{.Names}}"],
                         capture_output=True, text=True, check=True).stdout.split()
    return sorted(out)


def stop_replica(name: str) -> dict:
    started = time.time()
    subprocess.run(["docker", "kill", "--signal", "SIGTERM", name], capture_output=True, text=True, check=True)
    return {"contenedor": name, "senal": "SIGTERM", "epoch": round(started, 3)}


def probe(ip: str, port: int, path: str, timeout: float) -> int:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(ip, port, context=ctx, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"localhost:{port}"})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        conn.close()


def run_probes(args: argparse.Namespace) -> dict:
    before = replicas(args.project)
    if not before:
        raise SystemExit(f"no hay réplicas de identity-api en el proyecto {args.project}")
    samples: list[tuple[float, int]] = []
    lock = threading.Lock()
    start = time.time()
    victim: dict = {}

    def one(i: int) -> None:
        delay = start + i * args.every_ms / 1000.0 - time.time()
        if delay > 0:
            time.sleep(delay)
        sent = time.time() - start
        status = probe(args.ip, args.port, args.path, args.timeout)
        with lock:
            samples.append((sent, status))

    def killer() -> None:
        time.sleep(args.kill_at)
        victim.update(stop_replica(before[0]))

    threading.Thread(target=killer, daemon=True).start()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(one, range(args.requests)))
    samples.sort()
    time.sleep(1)
    return {"modo": "sondeo", "ruta": args.path, "peticiones": args.requests, "cada_ms": args.every_ms,
            "detencion_a_s": args.kill_at, "replicas_antes": before, "replicas_despues": replicas(args.project),
            "detenida": victim, "resultado": summarize_probes(samples, args.kill_at)}


def run_k6(args: argparse.Namespace) -> dict:
    before = replicas(args.project)
    out_dir = Path(args.out).resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(args.out).stem
    summary, rows_csv = out_dir / f"{stem}.k6.json", out_dir / f"{stem}.k6.csv"
    env = {"BASE_URL": f"https://localhost:{args.port}", "SERVER_IP": args.ip, "RATE": str(args.k6_rate),
           "DURATION": args.k6_duration, "HOSTS": str(args.hosts)}
    run = ["run", "--insecure-skip-tls-verify", "--summary-trend-stats=avg,min,med,p(90),p(95),p(99),max"]
    if shutil.which("k6"):
        cmd = ["k6", *run, "--summary-export", str(summary), "--out", f"csv={rows_csv}"]
        script = str(ROOT / "bench/k6/api.js")
    else:
        cmd = ["docker", "run", "--rm", "--network", "host", "-u", f"{os.getuid()}:{os.getgid()}", "-v", f"{ROOT}:/work",
               "-w", "/work", K6_IMAGE, *run, "--summary-export", f"/work/{summary.relative_to(ROOT)}",
               "--out", f"csv=/work/{rows_csv.relative_to(ROOT)}"]
        script = "bench/k6/api.js"
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    proc = subprocess.Popen([*cmd, script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=ROOT)
    # El setup de k6 siembra hosts y salas antes de la carga: se espera su primera línea de progreso.
    started = None
    log_lines = []
    assert proc.stdout is not None
    victim: dict = {}
    for line in proc.stdout:
        log_lines.append(line)
        if started is None and "running (" in line:
            started = time.time()
            threading.Timer(args.kill_at, lambda: victim.update(stop_replica(before[0]))).start()
    proc.wait()
    (out_dir / f"{stem}.k6.log").write_text("".join(log_lines))
    rows: list[tuple[float, bool]] = []
    with rows_csv.open() as fh:
        for row in csv.DictReader(fh):
            if row["metric_name"] == "http_req_failed" and row.get("scenario") == "api":
                rows.append((float(row["timestamp"]), row["metric_value"] == "1"))
    values = json.loads(summary.read_text())["metrics"]
    failed = values.get("http_req_failed", {})
    kill_epoch = victim.get("epoch", 0)
    timeline = failures_per_second(rows, kill_epoch) if kill_epoch else []
    rows_csv.unlink(missing_ok=True)  # pesado; queda el resumen por segundo
    return {"modo": "carga", "tasa": args.k6_rate, "duracion": args.k6_duration, "detencion_a_s": args.kill_at,
            "replicas_antes": before, "replicas_despues": replicas(args.project), "detenida": victim,
            "k6_exit": proc.returncode, "peticiones": len(rows),
            "fallidas": sum(1 for _, f in rows if f),
            "pct_fallidas": round(100.0 * sum(1 for _, f in rows if f) / len(rows), 3) if rows else None,
            "http_req_failed": failed, "status_5xx": values.get("status_5xx", {}), "status_429": values.get("status_429", {}),
            "por_segundo_desde_la_detencion": timeline}


def container_ips(project: str, service: str) -> dict[str, str]:
    """Nombre→IP (red `data`) de los contenedores de un servicio del proyecto de Compose."""
    names = subprocess.run(
        ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"],
        capture_output=True, text=True, check=True).stdout.split()
    out: dict[str, str] = {}
    for name in names:
        ip = subprocess.run(
            ["docker", "inspect", "-f",
             "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", name],
            capture_output=True, text=True, check=True).stdout.split()
        if ip:
            out[name] = ip[-1]  # la IP de la red interna (data) es la última declarada
    return out


def sentinel_master_ip(project: str) -> str:
    """IP que un Sentinel del proyecto reporta como primario de `mymaster`."""
    sentinels = subprocess.run(
        ["docker", "ps", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", "label=com.docker.compose.service=redis-sentinel-1", "--format", "{{.Names}}"],
        capture_output=True, text=True, check=True).stdout.split()
    if not sentinels:
        raise SystemExit("no hay redis-sentinel-1 en el proyecto (¿falta el overlay sentinel?)")
    out = subprocess.run(
        ["docker", "exec", sentinels[0], "redis-cli", "-p", "26379",
         "sentinel", "get-master-addr-by-name", "mymaster"],
        capture_output=True, text=True, check=True).stdout.split()
    if not out:
        raise SystemExit("Sentinel no reporta primario de mymaster")
    return out[0]  # ip\npuerto


def kill_container(name: str) -> dict:
    started = time.time()
    subprocess.run(["docker", "kill", name], capture_output=True, text=True, check=True)
    return {"contenedor": name, "epoch": round(started, 3)}


def sync_failover_target(via: str, ip: str, port: int) -> tuple[str, str, dict]:
    """URL base, script de k6 y variables extra de la prueba R3 según por dónde entra."""
    if via == "direct":
        return f"ws://{ip}:{port}", "bench/k6/sync_failover.js", {}
    return f"wss://localhost:{port}", "bench/k6/sync_failover-gateway.js", {"SERVER_IP": ip}


def run_sync_redis(args: argparse.Namespace) -> dict:
    """R3: carga del Canal Sync con k6 y caída del primario de Redis que Sentinel reporta.

    Lanza sync_failover.js por el gateway (o directo, --via direct), exporta el CSV por fila, mata el primario a --kill-at s y
    resume la ventana de recuperación con sync_recovery_window (actividad de sync_broadcast_latency_ms)."""
    jwt_secret = os.environ.get("JWT_SECRET", "")
    if len(jwt_secret.strip()) < 32:
        raise SystemExit("JWT_SECRET (>= 32 bytes, el mismo de sync-core) debe estar en el entorno")

    redis_ips = container_ips(args.project, "redis")
    redis_ips.update(container_ips(args.project, "redis-replica"))
    master_ip = sentinel_master_ip(args.project)
    victim_name = redis_primary_container(master_ip, redis_ips)
    if not victim_name:
        raise SystemExit(f"la IP del primario ({master_ip}) no coincide con ningún contenedor Redis: {redis_ips}")

    out_dir = Path(args.out).resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(args.out).stem
    summary, rows_csv = out_dir / f"{stem}.k6.json", out_dir / f"{stem}.k6.csv"
    room = args.room or f"r3-failover-{int(time.time())}"
    base_url, script_path, extra_env = sync_failover_target(args.via, args.ip, args.port)
    env = {"BASE_URL": base_url, "ROOM_ID": room, "VUS": str(args.vus), "DURATION": args.k6_duration,
           "JWT_SECRET": jwt_secret, **extra_env}
    run = ["run", "--summary-trend-stats=avg,min,med,p(90),p(95),p(99),max"]
    if shutil.which("k6"):
        cmd = ["k6", *run, "--summary-export", str(summary), "--out", f"csv={rows_csv}"]
        script = str(ROOT / script_path)
    else:
        cmd = ["docker", "run", "--rm", "--network", "host", "-u", f"{os.getuid()}:{os.getgid()}",
               "-v", f"{ROOT}:/work", "-w", "/work", K6_IMAGE, *run,
               "--summary-export", f"/work/{summary.relative_to(ROOT)}",
               "--out", f"csv=/work/{rows_csv.relative_to(ROOT)}"]
        script = script_path
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]

    proc = subprocess.Popen([*cmd, script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, cwd=ROOT)
    assert proc.stdout is not None
    started, victim, log_lines = None, {}, []
    for line in proc.stdout:
        log_lines.append(line)
        if started is None and "running (" in line:
            started = time.time()
            threading.Timer(args.kill_at, lambda: victim.update(kill_container(victim_name))).start()
    proc.wait()
    (out_dir / f"{stem}.k6.log").write_text("".join(log_lines))

    # Señal continua: epoch de cada HEARTBEAT recibido. Su hueco = ventana de la conmutación.
    csv_text = rows_csv.read_text().splitlines()
    hb_epochs = [t for t, _ in parse_metric(csv_text, "sync_hb")]
    kill_epoch = victim.get("epoch", 0.0)
    ventana = sync_recovery_window(hb_epochs, kill_epoch) if kill_epoch else {"muestras": len(hb_epochs)}
    values = json.loads(summary.read_text())["metrics"] if summary.exists() else {}
    rows_csv.unlink(missing_ok=True)  # pesado; queda el resumen
    salas_vivas = int(values.get("sync_room_alive", {}).get("count", 0))
    cmd_ok = int(values.get("sync_cmd_ok", {}).get("count", 0))
    return {"modo": "sync-redis", "via": args.via, "sala": room, "vus": args.vus, "duracion": args.k6_duration,
            "detencion_a_s": args.kill_at, "primario": {"ip": master_ip, "contenedor": victim_name},
            "detenido": victim, "k6_exit": proc.returncode,
            "ventana_recuperacion": ventana, "comandos_ack": cmd_ok,
            "salas_vivas_al_final": salas_vivas, "salas_totales": args.vus,
            "sync_ack_latency_ms": values.get("sync_ack_latency_ms", {})}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ip", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--project", required=True, help="proyecto de Compose del banco")
    parser.add_argument("--path", default="/api/v1/healthz")
    parser.add_argument("--requests", type=int, default=400)
    parser.add_argument("--every-ms", type=float, default=25.0)
    parser.add_argument("--kill-at", type=float, default=3.0)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--k6-rate", type=int, default=0, help="si > 0, modo carga con bench/k6/api.js a esta tasa")
    parser.add_argument("--k6-duration", default="60s")
    parser.add_argument("--hosts", type=int, default=40)
    parser.add_argument("--target", choices=["identity", "sync-redis"], default="identity",
                        help="identity (sondeo/k6 por el gateway) o sync-redis (R3: Canal Sync + caída del primario)")
    parser.add_argument("--vus", type=int, default=50, help="conexiones de sync.js en --target sync-redis")
    parser.add_argument("--via", choices=["gateway", "direct"], default="gateway",
                        help="--target sync-redis: por el gateway (wss://localhost:PORT) o directo a sync-core")
    parser.add_argument("--room", default="", help="sala del Canal Sync (por defecto una nueva por corrida)")
    parser.add_argument("--umbral-ms", type=float, default=100.0,
                        help="latencia de ACK (ms) bajo la cual se considera recuperado el Canal Sync")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    if args.target == "sync-redis":
        result = run_sync_redis(args)
    else:
        result = run_k6(args) if args.k6_rate else run_probes(args)
    result["taken_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    brief = {k: v for k, v in result.items() if k != "por_segundo_desde_la_detencion"}
    print(json.dumps(brief, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
