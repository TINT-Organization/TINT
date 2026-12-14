#!/usr/bin/env python3
"""Orquestador del banco de medición de seguridad vs. rendimiento (Prototipo 3).

Corre en el portátil (generador de carga) y maneja el servidor por SSH. Solo usa la biblioteca estándar.

  python3 bench/run.py prepare                     # para el stack público y deja listo el clon aislado
  python3 bench/run.py measure --label antes-develop
  python3 bench/run.py security --label antes-develop
  python3 bench/run.py segmentation --label antes-develop   # escenario 3: alcanzabilidad desde web e identity-api
  python3 bench/run.py lab6 --label lab6           # Laboratorio 6: curva por VUs y knee de 4 endpoints
  python3 bench/run.py restore                     # baja el banco y devuelve el servidor a como estaba
  python3 bench/summarize.py bench/results/antes-develop [bench/results/despues]

Detalles y método en docs/pruebas-seguridad.md. El servidor del que parte es Windows con Docker Desktop;
el stack de pruebas corre con el proyecto de Compose `tintbench` (volúmenes propios) y no toca los
volúmenes del stack público.

En una sola máquina (`--local`, sin SSH) el banco puede fijar cualquier commit: `prepare --commit` lo
extrae con `git archive` a `bench/results/_src/<image-tag>/`, escribe su `.env` (secreto sintético) y
construye sus imágenes con esa etiqueta; los demás subcomandos corren `docker compose` desde ahí:

  python3 bench/run.py --local --ip 127.0.0.1 --image-tag e0 --project tintevo --services all prepare --commit 5767874
  python3 bench/run.py --local --ip 127.0.0.1 --image-tag e0 --project tintevo --services all measure --label e0 --rate 60
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import segmentation_checks  # noqa: E402
import summarize  # noqa: E402

BENCH = Path(__file__).parent
ROOT = BENCH.parent
RESULTS = BENCH / "results"
REMOTE_BENCH = r"C:\tint\bench"
REMOTE_REPO = REMOTE_BENCH + r"\tint-monorepo"
PUBLIC_REPO = r"C:\tint\tint-monorepo"
PUBLIC_OVERRIDE = r"C:\tint\compose.server.yml"
TASK = "TINT Deploy"
SSH_NOISE = ("post-quantum", "store now, decrypt later", "may need to be upgraded", "openssh.com/pq")
K6_IMAGE = "grafana/k6:2.4.0"
CALIBRATION_RATES = [25, 50, 100, 200, 400, 800, 1200]


SAFE_ARG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def safe_arg(value: str, name: str) -> str:
    """Valida un valor que acaba en una línea de cmd.exe por SSH (etiqueta de imagen, nombre de archivo)."""
    if value and not SAFE_ARG.fullmatch(value):
        raise SystemExit(f"--{name}: solo letras, números, punto, guion y guion bajo (recibido: {value!r})")
    return value


class Ctx:
    def __init__(self, args: argparse.Namespace):
        self.host = args.host
        self.ip = args.ip
        self.port = args.https_port
        self.image_tag = safe_arg(getattr(args, "image_tag", ""), "image-tag")
        self.local = getattr(args, "local", False)
        self.http_port = getattr(args, "http_port", 8880)
        self.project = safe_arg(getattr(args, "project", "") or LOCAL_PROJECT, "project")
        src = getattr(args, "src", "")
        if src:
            self.src = Path(src).resolve()
        elif self.local and self.image_tag:
            self.src = SOURCES / self.image_tag  # árbol del commit fijado con `prepare --local --commit`
        else:
            self.src = ROOT
        compose_file = self.src / "docker-compose.yml"
        default = local_services(compose_file.read_text(encoding="utf-8")) if compose_file.exists() else LOCAL_SERVICES
        services = getattr(args, "services", "") or default
        self.services = "" if services == "all" else services

    @property
    def base(self) -> str:
        # El sitio de Caddy es https://localhost: k6 y curl resuelven `localhost` a la IP del servidor.
        return f"https://localhost:{self.port}"


def ssh(ctx: Ctx, command: str, check: bool = True, timeout: int = 900) -> str:
    # --local: el "servidor" es esta misma máquina (Docker local, sin SSH), desde el árbol del commit medido.
    argv = ["sh", "-c", command] if ctx.local else ["ssh", "-o", "BatchMode=yes", ctx.host, command]
    cwd = ctx.src if ctx.local and ctx.src.exists() else ROOT
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd)
    noise = lambda text: "\n".join(line for line in text.splitlines() if not any(n in line for n in SSH_NOISE))  # noqa: E731
    if check and result.returncode != 0:
        raise RuntimeError(f"ssh falló ({result.returncode}): {command[:80]}\n{noise(result.stderr)[:500]}")
    return noise(result.stdout).strip()


def scp(ctx: Ctx, local: Path, remote_dir: str) -> None:
    subprocess.run(["scp", "-o", "BatchMode=yes", "-q", str(local), f"{ctx.host}:{remote_dir}"], check=True, capture_output=True)


def compose_services(text: str) -> list[str]:
    """Nombres de los servicios de un docker-compose.yml, en orden."""
    names, inside = [], False
    for line in text.splitlines():
        if re.match(r"^services:\s*$", line):
            inside = True
        elif inside and re.match(r"^\S", line):
            break
        elif inside and (m := re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)):
            names.append(m.group(1))
    return names


def filter_bench_override(text: str, keep: list[str]) -> str:
    """Quita de compose.bench.yml los servicios que el commit medido no tiene (p. ej. audit-log en 5767874)."""
    out, skipping, inside = [], False, False
    for line in text.splitlines(keepends=True):
        if re.match(r"^services:\s*$", line):
            inside = True
        elif inside and (m := re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)):
            skipping = m.group(1) not in keep
        elif inside and re.match(r"^\S", line):
            inside = skipping = False
        if not skipping:
            out.append(line)
    return "".join(out)


def built_services(text: str) -> list[str]:
    """Servicios de un docker-compose.yml que se construyen (`build:`) en vez de usar una imagen publicada."""
    built, current, inside = [], None, False
    for line in text.splitlines():
        if re.match(r"^services:\s*$", line):
            inside = True
        elif inside and re.match(r"^\S", line):
            break
        elif inside and (m := re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)):
            current = m.group(1)
        elif inside and current and re.match(r"^    build:", line) and current not in built:
            built.append(current)
    return built


def drop_unbuilt_images(override: str, built: list[str]) -> str:
    """Quita el `image:` del override en servicios que el commit no construye (p. ej. Caddy de imagen oficial en 5767874)."""
    out, current = [], None
    for line in override.splitlines(keepends=True):
        if m := re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line):
            current = m.group(1)
        elif current and current not in built and re.match(r"^    image:", line):
            continue
        out.append(line)
    return "".join(out)


def compose_file_value(bench_dir: str, extra: str = "") -> str:
    """COMPOSE_FILE del banco: el Compose del repo, el override del banco y, si se pide, otro más."""
    files = ["docker-compose.yml", f"{bench_dir}\\compose.bench.yml"]
    if extra:
        files.append(f"{bench_dir}\\{extra}")
    return ";".join(files)


SOURCES = RESULTS / "_src"
LOCAL_PROJECT = "tintlab6"
# Lo mínimo para la feature medida (web, gateway, identity-api, PostgreSQL, Redis y MinIO): cabe en un portátil.
LOCAL_SERVICES = "gateway web identity-api postgres redis minio minio-init firebase-auth-emulator"
# Desde ADR 0031 nginx (reverse-proxy) es la única entrada que publica el puerto HTTPS del banco.
EDGE_SERVICE = "reverse-proxy"
# Desde ADR 0036 el gateway enruta a las instancias del registro: sin él funciona (vuelve al DNS de
# Docker), pero no se mediría la topología del commit.
DISCOVERY_SERVICES = ("consul", "consul-init", "registrar")


def local_services(compose_text: str) -> str:
    """Servicios del stack reducido: LOCAL_SERVICES más la entrada de borde y el registro de servicios
    si el commit medido los tiene."""
    present = compose_services(compose_text)
    extra = [name for name in (EDGE_SERVICE, *DISCOVERY_SERVICES) if name in present]
    return " ".join([*LOCAL_SERVICES.split(), *extra])
LOCAL_OVERRIDE = ".bench/compose.bench.yml"


def bench_secrets() -> dict[str, str]:
    """Secretos aleatorios del banco local. Desde ADR 0030 la plantilla trae los tres vacíos y env-check
    rechaza vacíos, de menos de 32 bytes o con un marcador de ejemplo: sin ellos el stack no arranca.
    Desde ADR 0036 también los tokens de Consul (UUID distintos); a un commit anterior le sobran."""
    hex_secrets = {key: secrets.token_hex(32) for key in ("JWT_SECRET", "TURN_SECRET", "INTERNAL_API_SECRET")}
    consul_tokens = {key: str(uuid.uuid4())
                     for key in ("CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN", "CONSUL_GATEWAY_TOKEN")}
    return {**hex_secrets, **consul_tokens}


def local_env(example: str, overrides: dict[str, str]) -> str:
    """.env del banco local: el .env.example del commit medido con las claves de `overrides` reemplazadas."""
    keep = [line for line in example.splitlines()
            if not re.match(r"^\s*(" + "|".join(re.escape(k) for k in overrides) + r")=", line)]
    return "\n".join([*keep, *(f"{k}={v}" for k, v in overrides.items())]) + "\n"


def compose(ctx: Ctx, args: str, **kwargs) -> str:
    if ctx.local:
        # Proyecto propio con volúmenes propios: `down -v` no toca los datos del stack de desarrollo.
        if ctx.src == ROOT:  # sin commit fijado: el árbol actual, como en el Laboratorio 6
            env = f"GATEWAY_HTTPS_PORT={ctx.port} GATEWAY_HTTP_PORT={ctx.http_port} BENCH_IMAGE_TAG={ctx.image_tag or 'latest'} "
            files = "-f docker-compose.yml -f bench/compose.bench.yml"
        else:  # el .env del árbol fijado ya trae puertos, etiqueta y secretos
            env, files = "", f"-f docker-compose.yml -f {LOCAL_OVERRIDE}"
        services = ctx.services if args.startswith("up") else ""
        return ssh(ctx, f"{env}docker compose -p {ctx.project} {files} {args} {services}", **kwargs)
    prefix = f"set BENCH_IMAGE_TAG={ctx.image_tag}&& " if ctx.image_tag else ""
    return ssh(ctx, f"{prefix}cd /d {REMOTE_REPO} && docker compose {args}", **kwargs)


def public_compose(ctx: Ctx, args: str) -> str:
    return ssh(ctx, f'cd /d {PUBLIC_REPO} && docker compose -f docker-compose.yml -f "{PUBLIC_OVERRIDE}" {args}')


def http_status(ctx: Ctx, path: str) -> int:
    result = subprocess.run(["curl", "-sk", "--max-time", "5", "-o", "/dev/null", "-w", "%{http_code}",
                             "--resolve", f"localhost:{ctx.port}:{ctx.ip}", f"{ctx.base}{path}"],
                            capture_output=True, text=True)
    return int(result.stdout) if result.stdout.isdigit() else 0


def wait_ready(ctx: Ctx, timeout: int = 360) -> None:
    deadline = time.time() + timeout
    stable = 0
    while time.time() < deadline:
        ready = http_status(ctx, "/api/v1/healthz") == 200
        pending = ssh(ctx, 'docker ps --filter "health=starting" --filter "health=unhealthy" --format "{{.Names}}"', check=False)
        stable = stable + 1 if ready and not pending else 0
        if stable >= 3:
            return
        time.sleep(5)
    raise RuntimeError("el stack del banco no quedó sano a tiempo")


def reset(ctx: Ctx) -> None:
    compose(ctx, "down -v --remove-orphans")
    try:
        compose(ctx, "up -d --no-build")
    except RuntimeError as err:
        # Con 2 réplicas de identity-api (ADR 0032) ambas migran a la vez sobre la BD vacía y una puede
        # salir con error y quedar "unhealthy" hasta que Docker la reinicia: `up` falla aunque el stack
        # se recupere solo. Se anota y se reintenta una vez; un segundo fallo sí aborta.
        RESULTS.mkdir(parents=True, exist_ok=True)
        with (RESULTS / "_up_reintentos.log").open("a") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {ctx.project}: {str(err).splitlines()[-1][:300]}\n")
        time.sleep(10)
        compose(ctx, "up -d --no-build")
    wait_ready(ctx)
    time.sleep(20)


def remote_jwt_secret(ctx: Ctx) -> str:
    if ctx.local:
        for line in (ctx.src / ".env").read_text().splitlines():
            if line.startswith("JWT_SECRET="):
                return line.split("=", 1)[1].strip()
        raise RuntimeError(f"{ctx.src}/.env no tiene JWT_SECRET")
    out = ssh(ctx, f"findstr /B JWT_SECRET= {REMOTE_REPO}\\.env")
    return out.split("=", 1)[1].strip()


# --- prepare / restore ---------------------------------------------------------------------------


def prepare_local(ctx: Ctx, args: argparse.Namespace) -> None:
    """Fija un commit en esta máquina: lo extrae, escribe su .env y el override, y construye sus imágenes."""
    if not ctx.image_tag:
        raise SystemExit("prepare --local necesita --image-tag (p. ej. --image-tag e0)")
    commit = subprocess.run(["git", "rev-parse", args.commit or "HEAD"], cwd=ROOT, capture_output=True, text=True,
                            check=True).stdout.strip()
    dest = SOURCES / ctx.image_tag
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.Popen(["git", "archive", commit], cwd=ROOT, stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
    if archive.wait() != 0:
        raise RuntimeError(f"git archive {commit} falló")
    compose_text = (dest / "docker-compose.yml").read_text(encoding="utf-8")
    override = filter_bench_override((BENCH / "compose.bench.yml").read_text(encoding="utf-8"), compose_services(compose_text))
    override = drop_unbuilt_images(override, built_services(compose_text))
    (dest / ".bench").mkdir()
    (dest / LOCAL_OVERRIDE).write_text(override, encoding="utf-8")
    (dest / ".bench" / "commit").write_text(commit + "\n")
    overrides = {
        **bench_secrets(),
        "FIREBASE_PROJECT_ID": "demo-tint",
        "FIREBASE_AUTH_EMULATOR_HOST": "firebase-auth-emulator:9099",
        "GATEWAY_HTTPS_PORT": str(ctx.port),
        "GATEWAY_HTTP_PORT": str(ctx.http_port),
        "BENCH_IMAGE_TAG": ctx.image_tag,
        "COMPOSE_PROJECT_NAME": ctx.project,
        "COMPOSE_FILE": f"docker-compose.yml:{LOCAL_OVERRIDE}",
    }
    for item in args.env:
        key, _, value = item.partition("=")
        overrides[key] = value
    (dest / ".env").write_text(local_env((dest / ".env.example").read_text(encoding="utf-8"), overrides), encoding="utf-8")
    if not args.no_build:
        print(f"construyendo las imágenes de {commit[:7]} con la etiqueta {ctx.image_tag} …", flush=True)
        log = dest / ".bench" / "build.log"
        result = subprocess.run(f"docker compose -p {ctx.project} build > {log} 2>&1", shell=True, cwd=dest)
        if result.returncode != 0:
            raise RuntimeError(f"docker compose build falló (ver {log})")
    print(f"listo: {commit[:7]} en {dest}")


def cmd_prepare(ctx: Ctx, args: argparse.Namespace) -> None:
    if ctx.local:
        prepare_local(ctx, args)
        return
    RESULTS.mkdir(parents=True, exist_ok=True)
    state = RESULTS / "_estado_servidor.json"
    if not state.exists():  # no sobrescribe el estado original si se repite prepare
        state.write_text(json.dumps({
            "contenedores": ssh(ctx, 'docker ps --format "{{.Names}}"').splitlines(),
            "tarea": ssh(ctx, f'schtasks /Query /TN "{TASK}" /FO LIST').splitlines(),
        }, indent=2))
    commit = args.commit or ssh(ctx, f"git -C {PUBLIC_REPO} rev-parse HEAD")
    ssh(ctx, f'schtasks /Change /TN "{TASK}" /DISABLE')
    public_compose(ctx, "stop")
    ssh(ctx, f"if not exist {REMOTE_BENCH} mkdir {REMOTE_BENCH}")
    scp(ctx, BENCH / "remote" / "setup.ps1", "C:/tint/bench/")
    # El override del banco puede nombrar servicios que el commit medido aún no tenía: se filtra.
    shown = subprocess.run(["git", "show", f"{commit}:docker-compose.yml"], cwd=ROOT, capture_output=True, text=True)
    override = (BENCH / "compose.bench.yml").read_text(encoding="utf-8")
    if shown.returncode == 0:
        override = filter_bench_override(override, compose_services(shown.stdout))
    with tempfile.TemporaryDirectory() as tmp:
        filtered = Path(tmp) / "compose.bench.yml"
        filtered.write_text(override, encoding="utf-8")
        scp(ctx, filtered, "C:/tint/bench/")
    extra = safe_arg(args.extra_compose, "extra-compose")
    if extra:
        scp(ctx, BENCH / extra, "C:/tint/bench/")
    secret = secrets.token_hex(24)
    print(ssh(ctx, f"powershell -NoProfile -ExecutionPolicy Bypass -File {REMOTE_BENCH}\\setup.ps1 "
                   f"-Commit {commit} -Secret {secret}" + (f" -ExtraCompose {extra}" if extra else "")))


def cmd_restore(ctx: Ctx, _args: argparse.Namespace) -> None:
    compose(ctx, "down -v --remove-orphans", check=False)
    public_compose(ctx, "start")
    ssh(ctx, f'schtasks /Change /TN "{TASK}" /ENABLE')
    print("stack público arrancado y tarea habilitada. Estado original guardado en bench/results/_estado_servidor.json")
    print(ssh(ctx, 'docker ps --format "{{.Names}} {{.Status}}"'))


# --- medición ------------------------------------------------------------------------------------


def k6(ctx: Ctx, script: str, out: Path, env: dict[str, str]) -> int:
    run = ["run", "--insecure-skip-tls-verify", "--summary-trend-stats=avg,min,med,p(90),p(95),p(99),max"]
    if shutil.which("k6"):
        cmd, out_arg, script_arg = ["k6", *run], str(out), str(ROOT / script)
    else:
        # Sin k6 instalado: la imagen oficial con red del host y el repo montado (las rutas deben quedar bajo ROOT).
        cmd = ["docker", "run", "--rm", "--network", "host", "-u", f"{os.getuid()}:{os.getgid()}",
               "-v", f"{ROOT}:/work", "-w", "/work", K6_IMAGE, *run]
        out_arg, script_arg = f"/work/{out.resolve().relative_to(ROOT)}", script
    cmd += ["--summary-export", out_arg]
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    result = subprocess.run([*cmd, script_arg], capture_output=True, text=True, cwd=ROOT)
    out.with_suffix(".log").write_text(result.stdout + result.stderr)
    return result.returncode


STATS_FORMAT = "{{.Name}},{{.CPUPerc}},{{.MemUsage}}"


def sampler_argv(ctx: Ctx) -> list[str]:
    """`docker stats` del servidor. En local va directo, sin shell: con `sh -c` el `terminate()` solo
    mataba el shell y `docker stats` seguía vivo (18 huérfanos en la ronda "después" del P4)."""
    if ctx.local:
        return ["docker", "stats", "--format", STATS_FORMAT]
    return ["ssh", "-o", "BatchMode=yes", ctx.host, f'docker stats --format "{STATS_FORMAT}"']


class Sampler:
    """`docker stats` del servidor a un CSV mientras dura el bloque `with`.

    El proceso va en su propio grupo y al salir se detiene el grupo entero: no queda ningún hijo
    escribiendo en el CSV ni cargando el daemon de Docker durante las fases siguientes."""

    def __init__(self, ctx: Ctx, path: Path):
        self.ctx, self.path = ctx, path

    def __enter__(self):
        self.file = self.path.open("w")
        self.proc = subprocess.Popen(sampler_argv(self.ctx), stdout=self.file, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        time.sleep(3)
        return self

    def __exit__(self, *exc):
        time.sleep(2)
        self._signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL)
            self.proc.wait(timeout=10)
        self._signal(signal.SIGKILL)  # algún nieto que ignore SIGTERM
        self.file.close()

    def _signal(self, sig: int) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass


def one(values: dict[str, float], *keys: str, default: float = 0.0) -> float:
    for key in keys:
        if key in values:
            return values[key]
    return default


def calibrate(ctx: Ctx, label_dir: Path, hosts: int) -> int:
    """Sube la tasa por escalones de 30 s hasta que p95 > 500 ms, errores > 1 % o se pierden iteraciones."""
    reset(ctx)
    steps, last_ok = [], 0
    for rate in CALIBRATION_RATES:
        out = label_dir / f"calibration-{rate}.json"
        k6(ctx, "bench/k6/api.js", out, {"BASE_URL": ctx.base, "SERVER_IP": ctx.ip, "RATE": str(rate), "DURATION": "30s", "HOSTS": str(hosts)})
        values = summarize.k6_values(json.loads(out.read_text()))
        p95 = one(values, "http_req_duration.p95")
        failed = one(values, "http_req_failed.rate", "http_req_failed.value")
        dropped = one(values, "dropped_iterations.count") / (rate * 30)
        ok = p95 <= 500 and failed <= 0.01 and dropped <= 0.01
        steps.append({"rate": rate, "p95_ms": p95, "failed": failed, "dropped": round(dropped, 4), "ok": ok})
        print(f"  calibración {rate:>5} req/s: p95={p95:.0f} ms fallos={failed:.3f} perdidas={dropped:.3f} -> {'ok' if ok else 'satura'}")
        if not ok:
            break
        last_ok = rate
    result = {"max_rps": last_ok, "rate_used": max(1, round(last_ok * 0.5)), "steps": steps}
    (label_dir / "calibration.json").write_text(json.dumps(result, indent=2))
    return result["rate_used"]


def capture_env(ctx: Ctx, rate: int) -> dict:
    if ctx.local:
        marker = ctx.src / ".bench" / "commit"
        commit = marker.read_text().strip() if marker.exists() else subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    else:
        commit = ssh(ctx, f"git -C {REMOTE_REPO} rev-parse HEAD")
    k6_version = (subprocess.run(["k6", "version"], capture_output=True, text=True).stdout.strip()
                  if shutil.which("k6") else K6_IMAGE)
    return {
        "fecha": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "commit_servidor": commit,
        "docker": ssh(ctx, 'docker version --format "{{.Server.Version}}"'),
        "k6": k6_version,
        "ruta_portatil": subprocess.run(["ip", "route", "get", ctx.ip], capture_output=True, text=True).stdout.splitlines()[0],
        "tasa_api_req_s": rate,
        "nota": "k6 usa --insecure-skip-tls-verify y resuelve localhost a la IP del servidor (certificado interno de Caddy)",
    }


def idle_check(ctx: Ctx) -> str:
    """CPU de contenedores ajenos al banco (p. ej. transcriptor) antes de medir."""
    out = ssh(ctx, 'docker stats --no-stream --format "{{.Name}},{{.CPUPerc}},{{.MemUsage}}" transcriptor', check=False)
    parsed = summarize.parse_stats_line(out.splitlines()[0]) if out else None
    if parsed and parsed[1] > 5.0:
        raise RuntimeError(f"transcriptor no está en reposo ({parsed[1]}% CPU): se descarta la corrida")
    return out


def cmd_measure(ctx: Ctx, args: argparse.Namespace) -> None:
    label_dir = RESULTS / args.label
    label_dir.mkdir(parents=True, exist_ok=True)
    if args.smoke:
        args.runs, args.api_duration, args.burst_duration, args.sync_vus, args.sync_duration, args.warmup = 1, "15s", "5s", 5, "10s", 0
        args.rate, args.skip_calibration, args.hosts = args.rate or 10, True, 2
    if args.rate:
        rate = args.rate
    elif args.skip_calibration:
        rate = json.loads((label_dir / "calibration.json").read_text())["rate_used"]
    else:
        rate = calibrate(ctx, label_dir, args.hosts)
    print(f"Tasa de la fase de latencia: {rate} req/s")
    secret = remote_jwt_secret(ctx)

    for n in range(1, args.runs + 1):
        run_dir = label_dir / f"run-{n}"
        run_dir.mkdir(exist_ok=True)
        print(f"== corrida {n}/{args.runs}")
        reset(ctx)
        idle = idle_check(ctx)
        api_env = {"BASE_URL": ctx.base, "SERVER_IP": ctx.ip, "HOSTS": str(args.hosts)}
        if args.warmup:
            k6(ctx, "bench/k6/api.js", run_dir / "warmup.json", {**api_env, "RATE": str(rate), "DURATION": f"{args.warmup}s"})
        codes = {}
        with Sampler(ctx, run_dir / "stats-api.csv"):
            codes["api"] = k6(ctx, "bench/k6/api.js", run_dir / "api.json",
                              {**api_env, "RATE": str(rate), "DURATION": args.api_duration})
        with Sampler(ctx, run_dir / "stats-burst.csv"):
            codes["burst"] = k6(ctx, "bench/k6/api.js", run_dir / "burst.json",
                                {**api_env, "PHASE": "burst", "RATE": str(args.burst_rate), "DURATION": args.burst_duration})
        with Sampler(ctx, run_dir / "stats-sync.csv"):
            codes["sync"] = k6(ctx, "bench/k6/sync-gateway.js", run_dir / "sync.json", {
                "BASE_URL": f"wss://localhost:{ctx.port}", "SERVER_IP": ctx.ip, "JWT_SECRET": secret, "VUS": str(args.sync_vus),
                "DURATION": args.sync_duration, "ROOM_ID": f"bench-{args.label}-{n}",
            })
        meta = {**capture_env(ctx, rate), "transcriptor_antes": idle, "k6_exit": codes}
        (run_dir / "env.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        print(f"   k6 exit codes (0 = umbrales cumplidos): {codes}")

    print("\n" + summarize.markdown(summarize.load_label(label_dir)))


class LocalCpu:
    """CPU del portátil (generador) desde /proc/stat mientras dura el bloque `with`: descarta escalones limitados por k6."""

    def __init__(self, path: Path, every: float = 2.0):
        self.path, self.every, self.samples = path, every, []

    @staticmethod
    def _read() -> tuple[int, int]:
        fields = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
        return fields[3] + fields[4], sum(fields)  # idle + iowait, total

    def _loop(self) -> None:
        idle, total = self._read()
        while not self.stop.wait(self.every):
            idle2, total2 = self._read()
            busy = 100.0 * (1 - (idle2 - idle) / max(1, total2 - total))
            self.samples.append((round(time.time(), 1), round(busy, 1)))
            idle, total = idle2, total2

    def __enter__(self):
        import threading

        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=5)
        self.path.write_text("epoch,cpu_pct\n" + "".join(f"{t},{c}\n" for t, c in self.samples))


LAB6_TARGETS = ["gateway", "playback", "sync-ticket", "claim"]


def cmd_lab6(ctx: Ctx, args: argparse.Namespace) -> None:
    """Laboratorio 6: para cada endpoint, una corrida por VUs (stages) con el stack recreado, docker stats y CPU local."""
    label_dir = RESULTS / args.label
    label_dir.mkdir(parents=True, exist_ok=True)
    if args.smoke:
        args.runs, args.levels, args.hold = 1, "1,5", 10
    targets = args.targets.split(",")
    for n in range(1, args.runs + 1):
        run_dir = label_dir / f"run-{n}"
        run_dir.mkdir(exist_ok=True)
        for target in targets:
            print(f"== corrida {n}/{args.runs}: {target}", flush=True)
            if not args.no_reset:
                reset(ctx)
            env = {"BASE_URL": ctx.base, "SERVER_IP": ctx.ip, "TARGET": target, "LEVELS": args.levels,
                   "HOLD": str(args.hold), "HOSTS": str(args.hosts), "ROOMS": str(args.rooms_for_list if target == "rooms" else args.rooms)}
            with LocalCpu(run_dir / f"cpu-portatil-{target}.csv"):
                if args.no_stats:
                    code = k6(ctx, "bench/k6/lab6.js", run_dir / f"lab6-{target}.json", env)
                else:
                    with Sampler(ctx, run_dir / f"stats-lab6-{target}.csv"):
                        code = k6(ctx, "bench/k6/lab6.js", run_dir / f"lab6-{target}.json", env)
            print(f"   k6 exit {code}", flush=True)
    print("\n" + summarize.lab6_report(label_dir, hold_s=args.hold))


def cmd_security(ctx: Ctx, args: argparse.Namespace) -> None:
    out = RESULTS / args.label / "security.json"
    subprocess.run([sys.executable, str(BENCH / "security_checks.py"), "--ip", ctx.ip, "--https-port", str(ctx.port),
                    "--out", str(out)], check=True)


def cmd_up(ctx: Ctx, _args: argparse.Namespace) -> None:
    """Recrea el stack del banco desde cero (down -v, up) y espera a que quede sano."""
    reset(ctx)
    print("stack del banco sano")


BUILD_TASK = "TINT Bench Build"


def build_script(tag: str) -> str:
    """.cmd que construye las imágenes con la etiqueta y deja el código de salida en el log."""
    log = f"{REMOTE_BENCH}\\build-{tag}.log"
    return (f"@echo off\r\ncd /d {REMOTE_REPO}\r\nset BENCH_IMAGE_TAG={tag}\r\n"
            f"docker compose build > {log} 2>&1\r\necho EXIT=%ERRORLEVEL% >> {log}\r\n")


def cmd_build(ctx: Ctx, _args: argparse.Namespace) -> None:
    """Construye en el servidor las imágenes del commit fijado con la etiqueta --image-tag.

    Por SSH, Docker Desktop de Windows no puede leer el almacén de credenciales ("A specified logon
    session does not exist") y no descarga las imágenes base. Se lanza entonces como tarea programada
    interactiva (/IT) del usuario con sesión iniciada, la misma que usa "TINT Deploy".
    """
    if not ctx.image_tag:
        raise SystemExit("build necesita --image-tag (p. ej. --image-tag antes)")
    tag = ctx.image_tag
    log = f"{REMOTE_BENCH}\\build-{tag}.log"
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / f"build-{tag}.cmd"
        script.write_bytes(build_script(tag).encode())
        scp(ctx, script, "C:/tint/bench/")
    user = ssh(ctx, "whoami")
    ssh(ctx, f"if exist {log} del {log}")
    ssh(ctx, f'schtasks /Create /F /TN "{BUILD_TASK}" /SC ONCE /ST 23:59 /IT /RU "{user}" /TR "{REMOTE_BENCH}\\build-{tag}.cmd"')
    ssh(ctx, f'schtasks /Run /TN "{BUILD_TASK}"')
    try:
        deadline = time.time() + 3600
        while time.time() < deadline:
            time.sleep(30)
            out = ssh(ctx, f"type {log}", check=False)
            if "EXIT=" in out:
                print("\n".join(out.splitlines()[-15:]))
                if "EXIT=0" not in out:
                    raise RuntimeError("docker compose build falló en el servidor (ver el log)")
                return
        raise RuntimeError("el build no terminó en 60 min")
    finally:
        ssh(ctx, f'schtasks /Delete /F /TN "{BUILD_TASK}"', check=False)


def cmd_segmentation(ctx: Ctx, args: argparse.Namespace) -> None:
    """Escenario 3: qué almacenes alcanzan `web` e `identity-api` y la latencia de PING a Redis."""
    out = RESULTS / args.label / "segmentation.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    result = segmentation_checks.run_checks(
        lambda service, js: compose(ctx, segmentation_checks.exec_command(service, js), check=False, timeout=120))
    result["taken_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="escritorio", help="alias SSH del servidor")
    parser.add_argument("--ip", default="192.168.1.7")
    parser.add_argument("--https-port", type=int, default=8443)
    parser.add_argument("--image-tag", default="", help="BENCH_IMAGE_TAG para el 'después' (por defecto: latest)")
    parser.add_argument("--local", action="store_true",
                        help="stack y carga en esta máquina (Docker local, sin SSH); usar --ip 127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8880, help="--local: GATEWAY_HTTP_PORT")
    parser.add_argument("--project", default="", help=f"--local: proyecto de Compose (por defecto {LOCAL_PROJECT})")
    parser.add_argument("--services", default="", help="--local: servicios a levantar ('all' = todo el Compose)")
    parser.add_argument("--src", default="", help="--local: árbol desde el que se corre Compose (por defecto bench/results/_src/<image-tag>)")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare")
    prepare.add_argument("--commit", default="", help="commit a medir (por defecto el del clon público)")
    prepare.add_argument("--env", action="append", default=[], help="--local: KEY=VALOR extra para el .env (repetible)")
    prepare.add_argument("--no-build", action="store_true", help="--local: no construye las imágenes")
    prepare.add_argument("--extra-compose", default="", help="override de bench/ que se suma al COMPOSE_FILE (p. ej. compose.segmentation.yml)")
    sub.add_parser("restore")

    measure = sub.add_parser("measure")
    measure.add_argument("--label", required=True)
    measure.add_argument("--runs", type=int, default=3)
    measure.add_argument("--rate", type=int, default=0, help="req/s fijos de la fase de latencia (si no, calibra)")
    measure.add_argument("--skip-calibration", action="store_true", help="reutiliza calibration.json de la etiqueta")
    measure.add_argument("--hosts", type=int, default=20)
    measure.add_argument("--warmup", type=int, default=30, help="segundos de calentamiento sin medir")
    measure.add_argument("--api-duration", default="120s")
    measure.add_argument("--burst-rate", type=int, default=300)
    measure.add_argument("--burst-duration", default="15s")
    measure.add_argument("--sync-vus", type=int, default=200)
    measure.add_argument("--sync-duration", default="60s")
    measure.add_argument("--smoke", action="store_true", help="corrida corta de verificación del banco")

    lab6 = sub.add_parser("lab6", help="Laboratorio 6: curva de rendimiento y knee por VUs")
    lab6.add_argument("--label", required=True)
    lab6.add_argument("--targets", default=",".join(LAB6_TARGETS), help="gateway,playback,sync-ticket,claim,rooms,ssr")
    lab6.add_argument("--runs", type=int, default=3)
    lab6.add_argument("--levels", default="1,50,200,500,1000,2000")
    lab6.add_argument("--hold", type=int, default=30, help="segundos de meseta por nivel")
    lab6.add_argument("--hosts", type=int, default=1, help="1 = todos los VUs comparten la fila del host")
    lab6.add_argument("--rooms", type=int, default=3)
    lab6.add_argument("--rooms-for-list", type=int, default=300, help="salas sembradas para TARGET=rooms")
    lab6.add_argument("--no-reset", action="store_true", help="no recrea el stack (p. ej. stack local sin SSH)")
    lab6.add_argument("--no-stats", action="store_true", help="sin docker stats por SSH")
    lab6.add_argument("--smoke", action="store_true", help="niveles 1 y 5 con mesetas de 10 s")

    security = sub.add_parser("security")
    security.add_argument("--label", required=True)

    sub.add_parser("up", help="recrea el stack del banco desde cero y espera a que quede sano")
    sub.add_parser("build", help="construye las imágenes del commit fijado con --image-tag")

    segmentation = sub.add_parser("segmentation", help="escenario 3: alcanzabilidad de almacenes desde web e identity-api")
    segmentation.add_argument("--label", required=True)

    args = parser.parse_args()
    ctx = Ctx(args)
    {"prepare": cmd_prepare, "restore": cmd_restore, "measure": cmd_measure, "security": cmd_security,
     "segmentation": cmd_segmentation, "build": cmd_build, "up": cmd_up, "lab6": cmd_lab6}[args.command](ctx, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
