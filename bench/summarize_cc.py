#!/usr/bin/env python3
"""Resume docs/metricas-p2-competing-consumers.csv: medianas por (prueba, perfil, N), speedup,
eficiencia, ajuste de la Ley Universal de Escalabilidad (USL) y knee. Solo biblioteca estándar.

  python3 bench/summarize_cc.py            # tablas Markdown a stdout

Knee (lote en ráfaga): último N cuya ganancia marginal sobre el N anterior es ≥ 10 % y cuya eficiencia
S(N)/N es ≥ 0,5. Escenario de 500 usuarios: último N que mejora la latencia p95 de los vídeos ≥ 10 % sin
subir el p95 de los usuarios más de un 25 % sobre el N anterior.
"""

from __future__ import annotations

import csv
import statistics
from collections import defaultdict
from pathlib import Path

CSV_PATH = Path(__file__).resolve().parent.parent / "docs" / "metricas-p2-competing-consumers.csv"


def num(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def median(rows: list[dict], key: str) -> float | None:
    values = [v for v in (num(r[key]) for r in rows) if v is not None]
    return statistics.median(values) if values else None


def usl(n: float, sigma: float, kappa: float) -> float:
    return n / (1 + sigma * (n - 1) + kappa * n * (n - 1))


def fit_usl(points: list[tuple[int, float]]) -> tuple[float, float]:
    """Mínimos cuadrados por búsqueda en rejilla (σ ∈ [0,1], κ ∈ [0,0.2])."""
    best = (0.0, 0.0, float("inf"))
    for i in range(0, 1001):
        sigma = i / 1000
        for j in range(0, 201):
            kappa = j / 1000
            err = sum((usl(n, sigma, kappa) - s) ** 2 for n, s in points)
            if err < best[2]:
                best = (sigma, kappa, err)
    return best[0], best[1]


def fmt(value, digits=2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def batch_table(rows: list[dict], prueba: str, perfil: str) -> None:
    by_n: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        if r["prueba"] == prueba and r["perfil"] == perfil:
            by_n[int(r["n_workers"])].append(r)
    if not by_n:
        return
    base = median(by_n[min(by_n)], "makespan_s")
    print(f"\n### {prueba} · {perfil}\n")
    print("| N | reps | makespan p50 (s) | min-max (s) | vídeos/min | lat p95 (s) | servicio p50 (s) |"
          " speedup | eficiencia | ganancia marginal | CPU host (%) | CPU workers (%) | mem/worker (MiB) | reparto (última) |")
    print("| --: | --: | --: | --: | --: | --: | --: | --: | --: | --: | --: | --: | --: | :-- |")
    points = []
    prev = None
    knee = None
    for n in sorted(by_n):
        group = by_n[n]
        mk = median(group, "makespan_s")
        spans = [num(r["makespan_s"]) for r in group]
        speed = base / mk if base and mk else None
        eff = speed / n if speed else None
        gain = (prev / mk - 1) if prev and mk else None
        if speed:
            points.append((n, speed))
        if n == min(by_n) or (gain is not None and gain >= 0.10 and eff is not None and eff >= 0.5):
            knee = n if knee is None or n > knee else knee
        print(f"| {n} | {len(group)} | {fmt(mk)} | {fmt(min(spans))}-{fmt(max(spans))} |"
              f" {fmt(median(group, 'throughput_vpm'))} | {fmt(median(group, 'lat_p95_s'))} |"
              f" {fmt(median(group, 'servicio_p50_s'))} | {fmt(speed)} | {fmt(eff)} |"
              f" {'—' if gain is None else f'{gain * 100:+.1f} %'} | {fmt(median(group, 'cpu_host_avg_pct'), 1)} |"
              f" {fmt(median(group, 'cpu_workers_avg_pct'), 1)} | {fmt(median(group, 'mem_worker_max_mib'), 0)} |"
              f" {group[-1]['videos_por_worker']} |")
        prev = mk
    if len(points) >= 3:
        sigma, kappa = fit_usl(points)
        peak = max(range(1, 33), key=lambda n: usl(n, sigma, kappa))
        print(f"\nUSL: σ (contención) = {sigma:.3f}, κ (coherencia) = {kappa:.3f};"
              f" pico teórico en N = {peak} (S = {usl(peak, sigma, kappa):.2f}). Knee medido: N = {knee}.")


def users_table(rows: list[dict]) -> None:
    by_n: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        if r["prueba"] == "usuarios500":
            by_n[int(r["n_workers"])].append(r)
    if not by_n:
        return
    print("\n### usuarios500 · ~500 VUs sobre identity-api + subidas Poisson\n")
    print("| N | vídeos listos | espera cola p95 (s) | lat vídeo p50 (s) | lat vídeo p95 (s) | k6 p50 (ms) |"
          " k6 p95 (ms) | k6 p99 (ms) | k6 req/s | k6 fallos | CPU host (%) |")
    print("| --: | --: | --: | --: | --: | --: | --: | --: | --: | --: | --: |")
    for n in sorted(by_n):
        g = by_n[n]
        print(f"| {n} | {g[-1]['lote'] if n else '—'} | {fmt(median(g, 'espera_p95_s'))} |"
              f" {fmt(median(g, 'lat_p50_s'))} | {fmt(median(g, 'lat_p95_s'))} | {fmt(median(g, 'k6_p50_ms'))} |"
              f" {fmt(median(g, 'k6_p95_ms'))} | {fmt(median(g, 'k6_p99_ms'))} | {fmt(median(g, 'k6_rps'), 0)} |"
              f" {fmt(median(g, 'k6_fallos_pct'))} % | {fmt(median(g, 'cpu_host_avg_pct'), 1)} |")


def other_table(rows: list[dict]) -> None:
    rec = [r for r in rows if r["prueba"].startswith("recuperacion")]
    if not rec:
        return
    print("\n### Recuperación\n")
    print("| prueba | N | claim idle (ms) | makespan (s) | recuperación del vídeo huérfano (s) | duplicados | reparto |")
    print("| :-- | --: | --: | --: | --: | --: | :-- |")
    for r in rec:
        print(f"| {r['prueba']} | {r['n_workers']} | {r['claim_idle_ms']} | {r['makespan_s']} |"
              f" {r['recuperacion_s'] or '—'} | {r['duplicados']} | {r['videos_por_worker']} |")


def main() -> None:
    rows = list(csv.DictReader(CSV_PATH.open()))
    for prueba, perfil in sorted({(r["prueba"], r["perfil"]) for r in rows}):
        if prueba.startswith(("M1", "M3", "M4")):
            batch_table(rows, prueba, perfil)
    users_table(rows)
    other_table(rows)


if __name__ == "__main__":
    main()
