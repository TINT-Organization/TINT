"""Prueba de extremo a extremo del descubrimiento de servicios (bench/discovery.py, ADR 0036, R2).

La prueba real necesita Docker (`make e2e-discovery`). Aquí se prueban sus cálculos (reparto,
tiempos sacados del log de acceso de Caddy y de los estados de Consul), el entorno aislado que genera
(pasa env-check y no choca con `make up`) y su override de Compose.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "bench"))
sys.path.insert(0, str(Path(__file__).parent))

import discovery  # noqa: E402
from test_secret_quality import env_check_script  # noqa: E402

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def sample(sent, status=200, latency=0.01, correlation="c"):
    return discovery.Sample(sent, status, latency, correlation)


def snapshot(t, registered=(), passing=()):
    return discovery.Snapshot(t, frozenset(registered), frozenset(passing))


def health_entry(address, port, statuses, node_address="10.0.0.1"):
    return {
        "Node": {"Address": node_address},
        "Service": {"Address": address, "Port": port},
        "Checks": [{"Status": status} for status in statuses],
    }


def compose_loader():
    # Compose admite etiquetas como `!reset` y `!override`; el cargador conserva el valor.
    loader = type("Loader", (yaml.SafeLoader,), {})
    def construct(ld, suffix, node):
        if isinstance(node, yaml.SequenceNode):
            return ld.construct_sequence(node, deep=True)
        if isinstance(node, yaml.MappingNode):
            return ld.construct_mapping(node, deep=True)
        return ld.construct_scalar(node)

    loader.add_multi_constructor("!", construct)
    return loader


class TrafficStatsTests(unittest.TestCase):
    def test_percentile_uses_the_nearest_rank(self):
        self.assertIsNone(discovery.percentile([], 50))
        self.assertEqual(discovery.percentile([5, 1, 3, 2, 4], 50), 3)
        self.assertEqual(discovery.percentile([1, 2, 3, 4], 99), 4)
        self.assertEqual(discovery.percentile([7], 1), 7)

    def test_window_counts_only_requests_sent_inside_it(self):
        samples = [sample(1.0), sample(2.0, 503), sample(3.0, 0, latency=2.5), sample(4.0)]

        stats = discovery.window(samples, 2.0, 3.0)

        self.assertEqual(stats["peticiones"], 2)
        self.assertEqual(stats["fallidas"], 2, "un 503 y una petición sin respuesta (estado 0)")
        self.assertEqual(stats["estados"], {"0": 1, "503": 1})
        self.assertEqual(stats["lentas_1s"], 1)
        self.assertEqual(stats["max_ms"], 2500.0)

    def test_window_without_requests_has_no_latencies(self):
        stats = discovery.window([], None, None)
        self.assertEqual((stats["peticiones"], stats["fallidas"], stats["p99_ms"]), (0, 0, None))


class AccessLogTests(unittest.TestCase):
    LOG = "\n".join([
        '{"level":"info","ts":12.5,"logger":"http.log.access","status":200,"correlation_id":"disc-alta-1","upstream":"172.20.0.7:8081"}',
        "not json at all",
        '{"level":"error","ts":11.0,"msg":"failed getting dynamic upstreams; falling back to static upstreams"}',
        '{"level":"info","ts":10.0,"status":200,"correlation_id":"disc-alta-0","upstream":"172.20.0.5:8081"}',
        '{"level":"info","ts":13.0,"status":200,"correlation_id":"otra-prueba","upstream":"172.20.0.9:8081"}',
        '{"level":"info","ts":14.0,"status":200,"correlation_id":"disc-alta-2","upstream":"172.20.0.7:8081"}',
        '{"broken json',
    ])

    def test_keeps_only_this_run_requests_in_time_order(self):
        entries = discovery.parse_access_log(self.LOG, "disc-alta")

        self.assertEqual([e["correlation_id"] for e in entries], ["disc-alta-0", "disc-alta-1", "disc-alta-2"])

    def test_first_and_last_request_served_by_an_upstream(self):
        entries = discovery.parse_access_log(self.LOG, "disc-alta")

        self.assertEqual(discovery.first_upstream_time(entries, "172.20.0.7:8081"), 12.5)
        self.assertEqual(discovery.first_upstream_time(entries, "172.20.0.7:8081", after=13.0), 14.0)
        self.assertEqual(discovery.last_upstream_time(entries, "172.20.0.5:8081"), 10.0)
        self.assertIsNone(discovery.first_upstream_time(entries, "172.20.0.9:8081"))

    def test_a_failed_request_is_not_served_by_the_upstream_it_last_tried(self):
        # Caddy pone en `upstream` el último intentado: un 503 tras agotar lb_try_duration en una réplica
        # colgada lleva su dirección, pero esa réplica no atendió nada.
        log = self.LOG + '\n{"ts":15.0,"status":503,"correlation_id":"disc-alta-3","upstream":"172.20.0.5:8081"}'
        entries = discovery.parse_access_log(log, "disc-alta")
        self.assertEqual(discovery.last_upstream_time(entries, "172.20.0.5:8081"), 10.0)
        self.assertIsNone(discovery.first_upstream_time(entries, "172.20.0.5:8081", after=11.0))
        self.assertEqual(discovery.share_by_upstream(entries), {"172.20.0.5:8081": 0.333, "172.20.0.7:8081": 0.667})

    def test_share_by_upstream(self):
        entries = discovery.parse_access_log(self.LOG, "disc-alta")

        self.assertEqual(discovery.share_by_upstream(entries), {"172.20.0.5:8081": 0.333, "172.20.0.7:8081": 0.667})
        self.assertEqual(discovery.share_by_upstream([]), {})


class ConsulStateTests(unittest.TestCase):
    def test_instances_splits_registered_from_passing(self):
        health = [
            health_entry("172.20.0.5", 8081, ["passing", "passing"]),
            health_entry("172.20.0.6", 8081, ["passing", "critical"]),
            health_entry("", 8081, ["passing"], node_address="10.0.0.9"),
        ]

        registered, passing = discovery.instances(health)

        self.assertEqual(registered, {"172.20.0.5:8081", "172.20.0.6:8081", "10.0.0.9:8081"})
        self.assertEqual(passing, {"172.20.0.5:8081", "10.0.0.9:8081"}, "sin dirección de servicio, la del nodo")
        self.assertEqual(discovery.instances(None), (frozenset(), frozenset()))

    def test_first_change_finds_the_first_state_after_the_stimulus(self):
        timeline = [snapshot(1.0, ["a"], ["a"]), snapshot(5.0, ["a", "b"], ["a"]), snapshot(7.0, ["a", "b"], ["a", "b"])]

        self.assertEqual(discovery.first_change(timeline, 2.0, lambda s: "b" in s.registered), 5.0)
        self.assertEqual(discovery.first_change(timeline, 2.0, lambda s: "b" in s.passing), 7.0)
        self.assertEqual(discovery.first_change(timeline, 2.0, lambda s: "a" in s.passing), 2.0, "ya se cumplía")
        self.assertIsNone(discovery.first_change(timeline, 2.0, lambda s: "c" in s.registered))
        self.assertIsNone(discovery.first_change([], 2.0, lambda s: True))

    def test_parse_docker_time_keeps_sub_second_precision(self):
        expected = datetime(2026, 12, 9, 15, 4, 5, tzinfo=timezone.utc).timestamp() + 0.123456789
        self.assertAlmostEqual(discovery.parse_docker_time("2026-12-09T15:04:05.123456789Z"), expected, places=5)
        self.assertEqual(discovery.parse_docker_time("2026-12-09T10:04:05-05:00"), discovery.parse_docker_time("2026-12-09T15:04:05Z"))
        with self.assertRaises(ValueError):
            discovery.parse_docker_time("ayer")


class IsolatedStackTests(unittest.TestCase):
    def setUp(self):
        self.values = discovery.stack_values()
        self.text = discovery.make_env((ROOT / ".env.example").read_text(encoding="utf-8"), self.values)
        self.env = dict(line.split("=", 1) for line in self.text.splitlines() if line and not line.startswith("#"))

    def test_make_env_replaces_keys_in_place_and_appends_missing_ones(self):
        text = discovery.make_env("# comentario\nA=1\nB=2\nD=4\nB=3\n", {"B": "x", "C": "y"})
        self.assertEqual(text, "# comentario\nA=1\nB=x\nD=4\nC=y\n")

    def test_generated_env_passes_env_check(self):
        env = {**self.env, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        result = subprocess.run(["sh", "-ec", env_check_script()], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_secrets_are_fresh_and_consul_tokens_are_distinct_uuids(self):
        tokens = [self.values[key] for key in ("CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN", "CONSUL_GATEWAY_TOKEN")]
        self.assertTrue(all(UUID.match(token) for token in tokens), tokens)
        self.assertEqual(len(set(tokens)), 3)
        self.assertNotEqual(discovery.stack_values()["JWT_SECRET"], self.values["JWT_SECRET"])
        self.assertEqual(self.env["CONSUL_GATEWAY_TOKEN"], self.values["CONSUL_GATEWAY_TOKEN"])

    def test_ports_do_not_collide_with_make_up(self):
        self.assertEqual(self.env["GATEWAY_HTTPS_PORT"], str(discovery.HTTPS_PORT))
        self.assertEqual(self.env["GATEWAY_HTTP_PORT"], str(discovery.HTTP_PORT))
        self.assertNotIn(discovery.HTTPS_PORT, (80, 443, 8500))
        self.assertEqual(self.text.count("\nGATEWAY_HTTPS_PORT="), 1, "la clave no queda repetida")


class IsolatedOverrideTests(unittest.TestCase):
    def setUp(self):
        self.compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
        text = discovery.override_yaml(Path("/tmp/x/discovery.env"), Path("/tmp/x/Caddyfile"))
        self.override = yaml.load(text, Loader=compose_loader())["services"]

    def started(self) -> set:
        """Servicios que arranca `up` con UP_SERVICES: ellos y sus dependencias."""
        pending, seen = list(discovery.UP_SERVICES), set()
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(self.compose[name].get("depends_on") or {})
        return seen

    def test_every_started_service_with_a_fixed_name_gets_it_reset(self):
        for name in self.started():
            if "container_name" in self.compose[name]:
                with self.subTest(service=name):
                    self.assertIn(name, discovery.NAMED)
                    self.assertIn("container_name", self.override[name])

    def test_no_started_service_publishes_a_port_of_make_up(self):
        remapped = {"reverse-proxy", "consul"}  # puertos del entorno aislado (18443/18080, 18500)
        for name in self.started() - remapped:
            if self.compose[name].get("ports"):
                with self.subTest(service=name):
                    self.assertEqual(self.override[name]["ports"], [])
        self.assertEqual(self.override["consul"]["ports"], [f"127.0.0.1:{discovery.CONSUL_PORT}:8500"])

    def test_the_run_exercises_the_registry_and_the_real_entry(self):
        started = self.started()
        for name in ("consul", "consul-init", "registrar", "gateway", "reverse-proxy", "identity-api"):
            self.assertIn(name, started)

    def test_env_check_reads_the_generated_env_and_caddy_a_copy_of_its_config(self):
        self.assertEqual(self.override["env-check"]["env_file"], [{"path": "/tmp/x/discovery.env", "required": True}])
        volumes = self.override["gateway"]["volumes"]
        self.assertIn("/tmp/x/Caddyfile:/etc/caddy/Caddyfile:ro,z", volumes)
        base = [v for v in self.compose["gateway"]["volumes"] if not v.endswith("/etc/caddy/Caddyfile:ro")]
        self.assertEqual(sorted(volumes[1:]), sorted(base), "conserva los demás volúmenes del gateway")


class GatewayAttemptsTests(unittest.TestCase):
    # Log de depuración de Caddy 2.9.1 (formato medido): un `upstream roundtrip` por intento, con el
    # fin (ts), lo que tardó y las cabeceras de la petición; un reintento es otro intento.
    A, B = "172.20.0.5:8081", "172.20.0.7:8081"
    LOG = "\n".join([
        '{"ts":20.0,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081",'
        '"duration":5.0,"request":{"headers":{"X-Correlation-Id":["disc-kill-ab-1"]}},"error":"timeout awaiting response headers"}',
        '{"ts":21.0,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.7:8081",'
        '"duration":0.004,"request":{"headers":{"X-Correlation-Id":["disc-kill-ab-1"]}},"status":200}',
        '{"ts":22.5,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081",'
        '"duration":0.002,"request":{"headers":{"X-Correlation-Id":["disc-kill-ab-2"]}},"error":"connection refused"}',
        '{"ts":23.0,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081",'
        '"duration":0.01,"request":{"headers":{"X-Correlation-Id":["disc-kill-ab-3"]}},"status":503}',
        '{"ts":24.0,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081",'
        '"duration":0.01,"request":{"headers":{"X-Correlation-Id":["disc-kill-ab-4"]}},"status":200}',
        '{"ts":24.5,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081",'
        '"duration":0.01,"request":{"headers":{"X-Correlation-Id":["disc-alta-cd-1"]}},"status":200}',
        '{"ts":25.0,"logger":"http.log.access.log0","msg":"handled request","upstream":"172.20.0.5:8081",'
        '"correlation_id":"disc-kill-ab-5","status":200}',
        '{"ts":25.5,"logger":"http.handlers.reverse_proxy","msg":"upstream roundtrip","upstream":"172.20.0.5:8081","status":200}',
        "no es json",
    ])

    def test_keeps_every_attempt_of_this_run_with_its_start(self):
        attempts = discovery.parse_attempts(self.LOG, "disc-kill")
        self.assertEqual([a["start"] for a in attempts], [15.0, 20.996, 22.498, 22.99, 23.99])
        self.assertEqual([a["upstream"] for a in attempts], [self.A, self.B, self.A, self.A, self.A])
        self.assertEqual([a["ok"] for a in attempts], [False, True, False, False, True], "error o 5xx = fallido")

    def test_attempts_to_an_upstream_after_the_stimulus(self):
        attempts = discovery.parse_attempts(self.LOG, "disc-kill")
        self.assertEqual(discovery.attempt_stats(attempts, self.A, 16.0),
                         {"intentos": 3, "fallidos": 2, "ultimo_s": 7.99})
        self.assertEqual(discovery.attempt_stats(attempts, self.A, 16.0, 23.0),
                         {"intentos": 2, "fallidos": 2, "ultimo_s": 6.99})
        self.assertEqual(discovery.attempt_stats(attempts, "172.20.0.9:8081", 0.0),
                         {"intentos": 0, "fallidos": 0, "ultimo_s": None})


class InstrumentedCaddyfileTests(unittest.TestCase):
    BEFORE = ("# router interno\n{\n    servers {\n        trusted_proxies static private_ranges\n    }\n}\n\n"
              "http://:8080 {\n    log {\n        format json\n    }\n"
              "    log_append correlation_id {http.request.header.X-Correlation-ID}\n"
              "    reverse_proxy identity-api:8081\n}\n")

    def test_adds_the_debug_log_and_the_upstream_to_the_access_log(self):
        lines = discovery.instrument_caddyfile(self.BEFORE).splitlines()
        self.assertEqual(lines[1:3], ["{", "    debug"])
        anchor = lines.index("    log_append correlation_id {http.request.header.X-Correlation-ID}")
        self.assertEqual(lines[anchor + 1], "    " + discovery.UPSTREAM_LOG)

    def test_only_adds_logging(self):
        # Sin las dos líneas añadidas queda el Caddyfile tal cual: el enrutado que se mide no cambia.
        text = discovery.instrument_caddyfile(self.BEFORE)
        kept = [line for line in text.splitlines() if line.strip() not in ("debug", discovery.UPSTREAM_LOG)]
        self.assertEqual("\n".join(kept) + "\n", self.BEFORE)

    def test_both_gateways_end_up_with_the_same_instruments_once(self):
        once = discovery.instrument_caddyfile(self.BEFORE)
        self.assertEqual(discovery.instrument_caddyfile(once), once)
        after = discovery.instrument_caddyfile((ROOT / "gateway" / "Caddyfile").read_text(encoding="utf-8"))
        self.assertEqual(after.count("log_append upstream "), 1, "el gateway con R2 ya registra el upstream")
        self.assertEqual([line.strip() for line in after.splitlines()].count("debug"), 1)

    def test_rejects_a_caddyfile_it_cannot_instrument(self):
        with self.assertRaises(ValueError):
            discovery.instrument_caddyfile("http://:8080 {\n    respond ok\n}\n")  # sin opciones globales
        with self.assertRaises(ValueError):
            discovery.instrument_caddyfile("{\n}\nhttp://:8080 {\n    respond ok\n}\n")  # sin log_append


class BaselineTests(unittest.TestCase):
    def test_compose_services_lists_the_services_and_nothing_else(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertEqual(discovery.compose_services(text), set(yaml.safe_load(text)["services"]))

    def test_baseline_override_names_only_services_the_baseline_has(self):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
        services = set(compose) - {"consul", "consul-init", "registrar"}
        text = discovery.override_yaml(Path("/tmp/x/b.env"), Path("/tmp/x/Caddyfile"), services,
                                       discovery.BASELINE_PROJECT)
        override = yaml.load(text, Loader=compose_loader())["services"]
        self.assertFalse({"consul", "consul-init", "registrar"} & set(override))
        self.assertTrue({"env-check", "gateway", "reverse-proxy"} <= set(override))
        self.assertIn(discovery.BASELINE_PROJECT, text.splitlines()[0])

    def test_baseline_measures_the_traffic_phases_over_the_same_window(self):
        self.assertEqual(discovery.BASELINE_PHASES, ("reparto", "alta", "kill", "stop", "pause"))
        self.assertEqual(discovery.BASELINE_UP_SERVICES, ("gateway", "reverse-proxy"))
        self.assertNotEqual(discovery.BASELINE_PROJECT, discovery.PROJECT)
        self.assertGreater(discovery.OBSERVE_S, 15.0, "más que refresh (5 s) + fail_duration (10 s) del DNS")

    def test_starting_the_stack_is_retried_once(self):
        # Carrera del stack (no de R2): pg_isready por socket pasa contra el servidor temporal de la
        # primera inicialización de PostgreSQL e identity-migrate puede fallar. Un segundo `up` basta.
        class FakeStack:
            def __init__(self, failures):
                self.failures, self.calls = failures, []

            def compose(self, *args, **kwargs):
                self.calls.append(args)
                if len(self.calls) <= self.failures:
                    raise RuntimeError('docker compose up falló:\nservice "identity-migrate" didn\'t complete successfully')
                return ""

        flaky = FakeStack(failures=1)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            discovery.start_stack(flaky, ("gateway", "reverse-proxy"))
        self.assertEqual(len(flaky.calls), 2)
        self.assertIn("--build", flaky.calls[0])
        self.assertNotIn("--build", flaky.calls[1], "las imágenes ya están construidas")
        self.assertEqual(flaky.calls[1][-2:], ("gateway", "reverse-proxy"))
        self.assertIn("identity-migrate", out.getvalue(), "dice por qué reintenta")
        broken = FakeStack(failures=2)
        with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
            discovery.start_stack(broken, ("gateway",))
        self.assertEqual(len(broken.calls), 2, "un solo reintento")

    def test_registry_phases_are_rejected_in_the_baseline_before_touching_docker(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()) as stderr:
            discovery.main(["--baseline", "HEAD", "--phases", "kill,consul"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("consul", stderr.getvalue())


class SummaryTests(unittest.TestCase):
    @staticmethod
    def report(mode, last, failed, slow):
        return {"modo": mode, "fases": {"kill": {"ultimo_intento_s": last, "replica": "tintdiscovery-identity-api-1",
                                                 "trafico": {"fallidas": failed, "lentas_1s": slow},
                                                 "checks": [{"chequeo": "x", "ok": True, "detalle": 3}]}}}

    def test_median_of_each_metric_per_mode(self):
        reports = [self.report("antes", 4.0, 0, 3), self.report("antes", 6.0, 1, 5), self.report("antes", 5.0, 0, None),
                   self.report("despues", 2.0, 0, 0), {"fases": {"kill": {"ultimo_intento_s": 9.0}}}]
        summary = discovery.median_by_mode(reports)
        self.assertEqual(set(summary), {"antes", "despues"}, "una corrida sin modo es de otro instrumento")
        self.assertEqual(summary["antes"]["corridas"], 3)
        metrics = summary["antes"]["metricas"]
        self.assertEqual(metrics["kill.ultimo_intento_s"], {"mediana": 5.0, "n": 3})
        self.assertEqual(metrics["kill.trafico.fallidas"], {"mediana": 0, "n": 3})
        self.assertEqual(metrics["kill.trafico.lentas_1s"], {"mediana": 4.0, "n": 2}, "None no cuenta")
        self.assertNotIn("kill.checks", metrics)
        self.assertEqual(summary["despues"]["metricas"]["kill.ultimo_intento_s"], {"mediana": 2.0, "n": 1})

    def test_summary_prints_a_before_after_table_without_touching_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i, report in enumerate([self.report("antes", 5.0, 0, 3), self.report("despues", 2.0, 0, 0)]):
                path = Path(tmp) / f"r{i}.json"
                path.write_text(json.dumps(report), encoding="utf-8")
                paths.append(str(path))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = discovery.main(["--summary", *paths])
        self.assertEqual(code, 0)
        table = out.getvalue()
        self.assertIn("| Métrica | Antes", table)
        self.assertIn("| 5,00 | 2,00 |", table)


class ScriptContractTests(unittest.TestCase):
    def test_makefile_target_and_documented_thresholds(self):
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("e2e-discovery:\n\tpython3 bench/discovery.py", makefile)
        self.assertRegex(makefile, r"\.PHONY:.*\be2e-discovery\b")
        self.assertEqual(discovery.THRESHOLDS["fallidas"], 0)
        self.assertLessEqual(discovery.THRESHOLDS["sana_a_trafico_s"], 2.0)
        self.assertGreater(discovery.CONSUL_OUTAGE_S, 30.0, "la caída de Consul supera max_stale")

    def test_unknown_phases_are_rejected_before_touching_docker(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()) as stderr:
            discovery.main(["--phases", "alta,inventada"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("inventada", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
