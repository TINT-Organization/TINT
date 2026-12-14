"""Pruebas de la lógica pura de bench/s4_matrix.py, bench/failover.py y el .env local de bench/run.py."""

from pathlib import Path
import base64
import hashlib
import hmac
import json
import struct
import sys
import time
import unittest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "bench"))

import evolution  # noqa: E402
import failover  # noqa: E402
import run  # noqa: E402
import s4_matrix  # noqa: E402


def close_frame(code: int) -> bytes:
    payload = struct.pack(">H", code) + b"bye"
    return bytes([0x88, len(payload)]) + payload


class FrameTests(unittest.TestCase):
    def test_parses_a_text_frame_and_a_close_frame(self):
        text = bytes([0x81, 2]) + b"hi"

        frames, rest = s4_matrix.parse_frames(text + close_frame(4003))

        self.assertEqual(frames[0], (0x1, b"hi"))
        self.assertEqual(frames[1][0], 0x8)
        self.assertEqual(s4_matrix.close_code(frames[1][1]), 4003)
        self.assertEqual(rest, b"")

    def test_incomplete_frame_stays_in_the_buffer(self):
        frames, rest = s4_matrix.parse_frames(bytes([0x81, 5]) + b"ab")

        self.assertEqual(frames, [])
        self.assertEqual(rest, bytes([0x81, 5]) + b"ab")

    def test_extended_16_bit_length(self):
        payload = b"x" * 300

        frames, _ = s4_matrix.parse_frames(bytes([0x82, 126]) + struct.pack(">H", 300) + payload)

        self.assertEqual(frames, [(0x2, payload)])

    def test_close_without_code_is_1005(self):
        self.assertEqual(s4_matrix.close_code(b""), 1005)


class ClassifyTests(unittest.TestCase):
    def test_http(self):
        self.assertEqual(s4_matrix.classify_http(401), "rechazado")
        self.assertEqual(s4_matrix.classify_http(403), "rechazado")
        self.assertEqual(s4_matrix.classify_http(200), "aceptado")
        # WHEP en una sala sin transmisión: pasó la autenticación y respondió 404.
        self.assertEqual(s4_matrix.classify_http(404), "aceptado")
        self.assertEqual(s4_matrix.classify_http(503), "error")
        self.assertEqual(s4_matrix.classify_http(429), "error")
        self.assertEqual(s4_matrix.classify_http(0), "error")

    def test_websocket(self):
        self.assertEqual(s4_matrix.classify_ws(101, None), "aceptado")
        self.assertEqual(s4_matrix.classify_ws(101, 4001), "rechazado")
        self.assertEqual(s4_matrix.classify_ws(101, 4003), "rechazado")
        self.assertEqual(s4_matrix.classify_ws(101, 4009), "cerrado")
        self.assertEqual(s4_matrix.classify_ws(401, None), "rechazado")


class CrossedSummaryTests(unittest.TestCase):
    def test_counts_only_tickets_of_another_service(self):
        acc, rej = {"resultado": "aceptado"}, {"resultado": "rechazado"}
        matrix = {
            "ticket:sync": {"sync": acc, "social": rej, "analytics": rej},
            "ticket:analytics": {"sync": acc, "analytics": acc},
            "sesion-invitado": {"sync": acc},  # sin dueño: no cuenta
        }

        summary = s4_matrix.crossed_summary(matrix)

        self.assertEqual(summary["cruzados"], 3)
        self.assertEqual(summary["cruzados_rechazados"], 2)
        self.assertEqual(summary["pct_cruzados_rechazados"], 66.7)
        self.assertEqual((summary["propios"], summary["propios_aceptados"]), (2, 2))

    def test_without_crossed_cells_the_percentage_is_none(self):
        self.assertIsNone(s4_matrix.crossed_summary({})["pct_cruzados_rechazados"])


class TokenTests(unittest.TestCase):
    def test_hs256_signature_verifies_with_the_secret(self):
        token = s4_matrix.sign_hs256({"aud": "tint:room", "sub": "x"}, "secreto")
        head, body, sig = token.split(".")
        expected = hmac.new(b"secreto", f"{head}.{body}".encode(), hashlib.sha256).digest()

        self.assertEqual(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)), expected)
        self.assertEqual(s4_matrix.jwt_claims(token), {"aud": "tint:room", "sub": "x"})

    def test_emulator_token_is_alg_none(self):
        head = s4_matrix.emulator_token("h").split(".")[0]

        self.assertEqual(json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))["alg"], "none")

    def test_percentile_interpolates(self):
        self.assertEqual(s4_matrix.percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertAlmostEqual(s4_matrix.percentile(list(range(1, 101)), 95), 95.05)


class FailoverTests(unittest.TestCase):
    def test_probe_summary_window_and_recovery(self):
        samples = [(0.0, 200), (3.1, 502), (3.2, 0), (3.5, 200), (4.0, 200)]

        out = failover.summarize_probes(samples, kill_at=3.0)

        self.assertEqual((out["ok"], out["fallidas"]), (3, 2))
        self.assertEqual(out["primer_fallo_s"], 0.1)
        self.assertEqual(out["ultimo_fallo_s"], 0.2)
        self.assertEqual(out["recupera_s"], 0.5)
        self.assertEqual(out["estados"], {"200": 3, "502": 1, "0": 1})

    def test_no_failures(self):
        out = failover.summarize_probes([(0.0, 200), (1.0, 200)], kill_at=0.5)

        self.assertEqual(out["fallidas"], 0)
        self.assertNotIn("recupera_s", out)

    def test_failures_per_second_from_the_kill(self):
        rows = [(100.2, False), (100.9, True), (101.5, False), (99.5, False)]

        self.assertEqual(failover.failures_per_second(rows, start=100.0), [
            {"s": -1, "total": 1, "fallidas": 0}, {"s": 0, "total": 2, "fallidas": 1}, {"s": 1, "total": 1, "fallidas": 0}])


class SyncRedisFailoverTests(unittest.TestCase):
    def test_summary_counts_window_and_recovery(self):
        # Comandos SEEK del host: (segundos desde el inicio, ACK recibido). El primario cae a 3.0 s.
        cmds = [(0.0, True), (0.25, True), (3.25, False), (3.5, False), (3.75, False),
                (10.25, True), (10.5, True)]

        out = failover.summarize_sync_commands(cmds, kill_at=3.0)

        self.assertEqual((out["total"], out["ok"], out["fallidos"]), (7, 4, 3))
        self.assertEqual(out["primer_fallo_s"], 0.25)
        self.assertEqual(out["ultimo_fallo_s"], 0.75)
        # Recuperación: primer ACK tras el último comando fallido, relativo a la caída.
        self.assertEqual(out["recupera_s"], 7.25)
        self.assertEqual(out["pct_ok"], round(100.0 * 4 / 7, 2))

    def test_summary_without_failures_has_no_recovery(self):
        out = failover.summarize_sync_commands([(0.0, True), (1.0, True)], kill_at=0.5)

        self.assertEqual(out["fallidos"], 0)
        self.assertNotIn("recupera_s", out)
        self.assertNotIn("primer_fallo_s", out)

    def test_primary_container_maps_sentinel_ip_to_name(self):
        containers = {
            "tint-redis": "172.19.0.2",
            "tint-redis-replica": "172.19.0.3",
        }

        self.assertEqual(failover.redis_primary_container("172.19.0.3", containers), "tint-redis-replica")
        self.assertIsNone(failover.redis_primary_container("172.19.0.9", containers))


class SyncFailoverTargetTests(unittest.TestCase):
    """R3 por la entrada real: con P1 (ADR 0033) sync-core tiene réplicas y no publica puerto."""

    def test_gateway_is_the_default_and_goes_through_tls_with_the_server_ip(self):
        base_url, script, extra = failover.sync_failover_target("gateway", "192.168.1.7", 8443)

        self.assertEqual(base_url, "wss://localhost:8443")
        self.assertEqual(script, "bench/k6/sync_failover-gateway.js")
        self.assertEqual(extra, {"SERVER_IP": "192.168.1.7"})

    def test_direct_keeps_the_plain_websocket_to_one_instance(self):
        base_url, script, extra = failover.sync_failover_target("direct", "127.0.0.1", 8083)

        self.assertEqual(base_url, "ws://127.0.0.1:8083")
        self.assertEqual(script, "bench/k6/sync_failover.js")
        self.assertEqual(extra, {})

    def test_gateway_wrapper_reuses_the_script_and_accepts_the_bench_certificate(self):
        wrapper = (ROOT / "bench" / "k6" / "sync_failover-gateway.js").read_text(encoding="utf-8")

        self.assertIn("from './sync_failover.js'", wrapper)
        self.assertIn("insecureSkipTLSVerify: true", wrapper)
        self.assertIn("localhost: __ENV.SERVER_IP", wrapper)


class SyncRecoveryWindowTests(unittest.TestCase):
    """Ventana de recuperación a partir de la actividad por segundo del Canal Sync en k6.

    Entrada: muestras (epoch, métrica) de k6 (p. ej. sync_broadcast_latency_ms) mientras el canal
    sirve. El hueco es la racha de segundos sin actividad tras la caída del primario; la
    recuperación es el primer segundo con actividad después del hueco.
    """

    def test_detects_gap_and_recovery_after_kill(self):
        # 4 muestras/s mientras sirve; sin muestras entre s=1 y s=8 (tras el kill en epoch 100).
        samples = []
        for s in [-2, -1, 0]:          # antes del kill y justo al caer
            samples += [100.0 + s + i * 0.25 for i in range(4)]
        for s in [9, 10]:              # tras recuperar
            samples += [100.0 + s + i * 0.25 for i in range(4)]

        out = failover.sync_recovery_window(samples, kill_epoch=100.0)

        self.assertEqual(out["ultima_actividad_s"], 0)   # último segundo con tráfico antes del hueco
        self.assertEqual(out["recupera_s"], 9)            # primer segundo con tráfico tras el hueco
        self.assertEqual(out["hueco_s"], 9)               # 9 - 0
        self.assertEqual(out["muestras"], 20)

    def test_no_gap_when_traffic_never_stops(self):
        samples = [100.0 + i * 0.25 for i in range(40)]   # 10 s continuos

        out = failover.sync_recovery_window(samples, kill_epoch=100.0)

        self.assertIsNone(out["recupera_s"])
        self.assertIsNone(out["hueco_s"])

    def test_never_recovers_reports_null_recovery(self):
        # Tráfico solo antes y durante la caída; nunca vuelve.
        samples = [100.0 - 2 + i * 0.25 for i in range(8)]   # s=-2,-1 y parte de 0

        out = failover.sync_recovery_window(samples, kill_epoch=100.0)

        self.assertIsNotNone(out["ultima_actividad_s"])
        self.assertIsNone(out["recupera_s"])
        self.assertIsNone(out["hueco_s"])

    def test_empty_samples(self):
        out = failover.sync_recovery_window([], kill_epoch=100.0)

        self.assertEqual(out["muestras"], 0)
        self.assertIsNone(out["recupera_s"])


class SyncCommandCsvTests(unittest.TestCase):
    """Extrae los comandos del host (ACK vs fallo) del CSV de k6 del bench de conmutación.

    El script marca cada comando con una métrica Counter: `sync_cmd_ok` (recibió ACK) o
    `sync_cmd_fail` (timeout/cierre). parse_sync_commands devuelve (epoch, acked) por comando,
    lista que alimenta summarize_sync_commands."""

    CSV = (
        "metric_name,timestamp,metric_value\n"
        "sync_cmd_ok,100,1\n"
        "sync_broadcast_latency_ms,100,3\n"   # se ignora
        "sync_cmd_fail,118,1\n"
        "sync_cmd_ok,130,1\n"
    )

    def test_reads_ok_and_fail_rows(self):
        rows = failover.parse_sync_commands(self.CSV.splitlines())

        self.assertEqual(rows, [(100.0, True), (118.0, False), (130.0, True)])

    def test_feeds_summary(self):
        rows = failover.parse_sync_commands(self.CSV.splitlines())
        # kill a los 15 s si el inicio fue en epoch 100 → relativo a 115.
        out = failover.summarize_sync_commands([(t - 115.0, acked) for t, acked in rows], kill_at=0.0)

        self.assertEqual((out["total"], out["ok"], out["fallidos"]), (3, 2, 1))


class AckLatencyRecoveryTests(unittest.TestCase):
    """Ventana de recuperación por la latencia de ACK por segundo (sync_ack_latency_ms).

    La conmutación se ve como un pico de latencia de ACK tras la caída; la recuperación es el primer
    segundo en que la latencia vuelve por debajo del umbral. parse_ack_latency lee (epoch, ms) del
    CSV; ack_latency_recovery mide el pico y los segundos a recuperar."""

    CSV = (
        "metric_name,timestamp,metric_value\n"
        "sync_ack_latency_ms,110,2\n"      # antes del kill: baja
        "sync_cmd_ok,110,1\n"              # se ignora
        "sync_ack_latency_ms,116,9000\n"   # tras el kill (115): pico
        "sync_ack_latency_ms,120,8000\n"
        "sync_ack_latency_ms,126,3\n"      # recuperada
    )

    def test_parses_latency_rows(self):
        rows = failover.parse_ack_latency(self.CSV.splitlines())

        self.assertEqual(rows, [(110.0, 2.0), (116.0, 9000.0), (120.0, 8000.0), (126.0, 3.0)])

    def test_measures_peak_and_recovery(self):
        rows = failover.parse_ack_latency(self.CSV.splitlines())

        out = failover.ack_latency_recovery(rows, kill_epoch=115.0, umbral_ms=100.0)

        self.assertEqual(out["pico_ms"], 9000.0)
        # Primer segundo tras el kill con latencia <= umbral: epoch 126 → +11 s.
        self.assertEqual(out["recupera_s"], 11)

    def test_recovery_null_if_never_recovers(self):
        rows = [(116.0, 9000.0), (120.0, 8000.0)]  # solo pico, nunca baja

        out = failover.ack_latency_recovery(rows, kill_epoch=115.0, umbral_ms=100.0)

        self.assertEqual(out["pico_ms"], 9000.0)
        self.assertIsNone(out["recupera_s"])

    def test_parse_metric_filters_by_name(self):
        csv_lines = [
            "metric_name,timestamp,metric_value",
            "sync_hb,100,1",
            "sync_cmd_ok,100,1",
            "sync_hb,101,1",
        ]

        self.assertEqual(failover.parse_metric(csv_lines, "sync_hb"), [(100.0, 1.0), (101.0, 1.0)])


class UnbuiltImageTests(unittest.TestCase):
    COMPOSE = "services:\n  gateway:\n    image: caddy:2.9-alpine\n  web:\n    build:\n      context: ./apps/web\nvolumes:\n  x:\n"

    def test_built_services(self):
        self.assertEqual(run.built_services(self.COMPOSE), ["web"])

    def test_override_keeps_image_only_for_built_services(self):
        override = ("services:\n  gateway:\n    container_name: !reset null\n    image: tint-monorepo-gateway:x\n"
                    "  web:\n    container_name: !reset null\n    image: tint-monorepo-web:x\n")

        out = run.drop_unbuilt_images(override, ["web"])

        self.assertNotIn("tint-monorepo-gateway", out)
        self.assertIn("tint-monorepo-web:x", out)
        self.assertEqual(out.count("container_name: !reset null"), 2)


class EvolutionTests(unittest.TestCase):
    def test_replicas_are_summed_per_service_and_phase(self):
        run = {"res.api.tintevo-identity-api-1.cpu_mean": 40.0, "res.api.tintevo-identity-api-2.cpu_mean": 35.5,
               "res.api.tintevo-gateway-1.cpu_mean": 20.0, "res.api.tintevo-identity-api-1.mem_max_mib": 100.0,
               "res.api.tintevo-identity-api-2.mem_max_mib": 90.0, "api.http_req_duration.p95": 12.0}

        out = evolution.derived(run)

        self.assertEqual(out["cpu.api.identity-api"], 75.5)
        self.assertEqual(out["cpu.api.gateway"], 20.0)
        self.assertEqual(out["mem.api.identity-api"], 190.0)
        self.assertEqual(out["api.http_req_duration.p95"], 12.0)

    def test_format_median_and_range(self):
        self.assertEqual(evolution.fmt({"median": 12.34, "min": 11.0, "max": 13.0}, 1), "12.3 (11.0–13.0)")
        self.assertEqual(evolution.fmt({"median": 0.001, "min": 0.0, "max": 0.002}, 100), "0.10 (0.00–0.20)")
        self.assertEqual(evolution.fmt(None, 1), "pendiente")


class LocalEnvTests(unittest.TestCase):
    def test_overrides_replace_keys_and_keep_the_rest(self):
        example = "# comentario\nJWT_SECRET=dev-secret\nPOSTGRES_USER=tint\nJWT_SECRET_OTHER=x\n"

        env = run.local_env(example, {"JWT_SECRET": "abc", "GATEWAY_HTTPS_PORT": "8443"})

        self.assertIn("POSTGRES_USER=tint", env)
        self.assertIn("JWT_SECRET_OTHER=x", env)
        self.assertNotIn("dev-secret", env)
        self.assertEqual(env.count("JWT_SECRET="), 1)
        self.assertTrue(env.endswith("JWT_SECRET=abc\nGATEWAY_HTTPS_PORT=8443\n"))

    def test_bench_secrets_pass_env_check(self):
        # Desde ADR 0030 la plantilla trae JWT_SECRET, TURN_SECRET e INTERNAL_API_SECRET vacíos y
        # env-check rechaza vacíos, cortos o de ejemplo: el banco local debe generar los tres. Desde
        # ADR 0036, también los tres tokens de Consul, como UUID distintos.
        generated = run.bench_secrets()
        consul = {"CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN", "CONSUL_GATEWAY_TOKEN"}
        self.assertEqual(set(generated), {"JWT_SECRET", "TURN_SECRET", "INTERNAL_API_SECRET", *consul})
        for key, value in generated.items():
            with self.subTest(key=key):
                if key in consul:
                    self.assertRegex(value, r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
                else:
                    self.assertGreaterEqual(len(value.encode()), 32)
                    self.assertNotRegex(value.lower(), "change-in-prod|change-me|changeme")
        self.assertEqual(len(set(generated.values())), 6, "cada secreto es distinto")
        self.assertNotEqual(generated, run.bench_secrets(), "cada banco genera los suyos")

    def test_local_services_include_the_edge_when_the_commit_has_it(self):
        # Desde ADR 0031 solo nginx (reverse-proxy) publica el puerto HTTPS: sin él, el Lab 6 local
        # no alcanza /api/v1/healthz y el banco nunca queda sano. Un commit anterior a nginx no lo tiene.
        with_edge = "services:\n  reverse-proxy:\n    image: x\n  gateway:\n    image: y\n"
        without_edge = "services:\n  gateway:\n    image: y\n"
        self.assertIn("reverse-proxy", run.local_services(with_edge).split())
        self.assertNotIn("reverse-proxy", run.local_services(without_edge).split())
        for name in ("gateway", "web", "identity-api", "postgres", "redis"):
            self.assertIn(name, run.local_services(without_edge).split())

    def test_local_services_include_the_service_registry_when_the_commit_has_it(self):
        # ADR 0036: el gateway enruta a las instancias de Consul; un commit anterior no lo tiene.
        with_registry = "services:\n  gateway:\n    image: y\n  consul:\n    image: c\n  consul-init:\n    image: c\n  registrar:\n    image: r\n"
        without_registry = "services:\n  gateway:\n    image: y\n"
        for name in ("consul", "consul-init", "registrar"):
            with self.subTest(service=name):
                self.assertIn(name, run.local_services(with_registry).split())
                self.assertNotIn(name, run.local_services(without_registry).split())


if __name__ == "__main__":
    unittest.main()


class SamplerTests(unittest.TestCase):
    """`docker stats` del banco: al salir del bloque no puede quedar ningún proceso vivo.

    En la ronda "después" del P4, el modo --local lanzaba `sh -c "docker stats …"` y al terminar
    solo mataba el `sh`: quedaron 18 `docker stats` huérfanos escribiendo en sus CSV."""

    class _Ctx:
        local, host = True, "servidor"

    def test_local_runs_docker_stats_directly_without_a_shell(self):
        argv = run.sampler_argv(self._Ctx())

        self.assertEqual(argv[:2], ["docker", "stats"])
        self.assertEqual(argv[2:], ["--format", "{{.Name}},{{.CPUPerc}},{{.MemUsage}}"])

    def test_remote_quotes_the_format_for_the_remote_shell(self):
        ctx = self._Ctx()
        ctx.local = False

        argv = run.sampler_argv(ctx)

        self.assertEqual(argv[:4], ["ssh", "-o", "BatchMode=yes", "servidor"])
        self.assertEqual(argv[4], 'docker stats --format "{{.Name}},{{.CPUPerc}},{{.MemUsage}}"')

    def test_exit_stops_the_whole_process_group(self):
        import os
        import tempfile
        from unittest import mock

        # Un shell con un hijo que no termina solo: el caso de la fuga.
        child = ["sh", "-c", "sleep 300; true"]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(run, "sampler_argv", return_value=child), \
                mock.patch.object(run.time, "sleep"):
            with run.Sampler(self._Ctx(), Path(tmp) / "stats.csv") as sampler:
                pgid = os.getpgid(sampler.proc.pid)
                self.assertEqual(pgid, sampler.proc.pid, "el muestreo va en su propio grupo de procesos")
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError, msg="quedó un proceso del muestreo vivo"):
            os.killpg(pgid, 0)
