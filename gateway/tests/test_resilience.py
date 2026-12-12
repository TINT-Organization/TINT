"""Resiliencia del despliegue (Prototipo 3, ADR 0032).

- identity-api es el cuello de botella medido en el Laboratorio 6 (un solo proceso Node al
  108-128 % de CPU, del que depende todo /api y /ws por forward_auth): corre con réplicas y Caddy
  reparte la carga, las sondea y las saca de rotación si fallan.
- Cada servicio de larga vida se reinicia solo, tiene healthcheck y un tope de memoria, y arranca
  después de que sus dependencias estén sanas.
"""

from pathlib import Path
import re
import unittest

from test_network_segmentation import load

ROOT = Path(__file__).parents[2]
COMPOSE = ROOT / "docker-compose.yml"
CADDYFILE = ROOT / "gateway" / "Caddyfile"
ADR = ROOT / "docs" / "adr" / "0032-resiliencia-replicas-y-salud.md"
ADR_LB = ROOT / "docs" / "adr" / "0033-load-balancer-identity-api-y-sync-core.md"
ADR_INDEX = ROOT / "docs" / "adr" / "README.md"

ONE_SHOT = {"env-check", "minio-init", "mongo-init", "identity-migrate", "consul-init", "postgres-init"}
STORES = {"postgres", "redis", "mongodb", "minio"}


class IdentityReplicasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.identity = load(COMPOSE)["services"]["identity-api"]

    def test_identity_api_runs_with_replicas(self):
        self.assertEqual(str(self.identity["deploy"]["replicas"]), "${IDENTITY_API_REPLICAS:-2}")

    def test_replicas_cannot_have_a_fixed_name_or_host_port(self):
        self.assertNotIn("container_name", self.identity)
        self.assertNotIn("ports", self.identity)


class SyncCoreReplicasTests(unittest.TestCase):
    """T06 (P1): sync-core escala horizontalmente igual que identity-api. Ya está preparado para N
    réplicas con Redis Pub/Sub (ADR 0003): el estado maestro, la presencia y el bus viven en Redis,
    así que las réplicas comparten estado y Caddy reparte las conexiones WebSocket entre ellas."""

    @classmethod
    def setUpClass(cls):
        cls.sync = load(COMPOSE)["services"]["sync-core"]

    def test_sync_core_runs_with_replicas(self):
        self.assertEqual(str(self.sync["deploy"]["replicas"]), "${SYNC_CORE_REPLICAS:-2}")

    def test_replicas_cannot_have_a_fixed_name_or_host_port(self):
        # Con réplicas, un container_name o un puerto de host fijo haría chocar a las instancias.
        self.assertNotIn("container_name", self.sync)
        self.assertNotIn("ports", self.sync)


class MigrationsRunOnceTests(unittest.TestCase):
    """Con réplicas, cada una corría `npm run migrate` al arrancar y en un volumen vacío chocaban
    (una quedaba unhealthy y `up` fallaba; medido 1 de cada 18 arranques). Migra un contenedor
    de una sola vez y las réplicas solo arrancan."""

    @classmethod
    def setUpClass(cls):
        cls.services = load(COMPOSE)["services"]

    def test_a_one_shot_container_migrates_with_the_identity_image(self):
        migrate = self.services["identity-migrate"]
        self.assertEqual(migrate["build"], self.services["identity-api"]["build"])
        self.assertIn("npm run migrate", " ".join(migrate["command"]))
        self.assertEqual(migrate["restart"], "no")
        # ADR 0035: la base se alcanza por pg-router, que solo está sano con un primario detrás.
        self.assertEqual(migrate["depends_on"]["pg-router"]["condition"], "service_healthy")

    def test_replicas_wait_for_the_migration_and_do_not_migrate(self):
        identity = self.services["identity-api"]
        self.assertEqual(identity["depends_on"]["identity-migrate"]["condition"], "service_completed_successfully")
        self.assertNotIn("migrate", " ".join(identity["command"]))


class GracefulShutdownTests(unittest.TestCase):
    """ADR 0038: SIGTERM debe llegar a Node (no a npm ni a un `sh -c`) y el proceso debe tener
    tiempo de drenar antes de que Docker mande SIGKILL."""

    @classmethod
    def setUpClass(cls):
        cls.identity = load(COMPOSE)["services"]["identity-api"]

    @staticmethod
    def default(value):
        """`${VAR:-8000}` -> 8000."""
        match = re.fullmatch(r"\$\{[A-Z_]+:-(\d+)\}", str(value))
        return int(match.group(1)) if match else int(value)

    def test_node_runs_directly_under_an_init_process(self):
        self.assertEqual(self.identity["command"], ["node", "dist/server.js"])
        self.assertIs(self.identity["init"], True)

    def test_grace_period_covers_drain_and_shutdown_timeout(self):
        grace = re.fullmatch(r"(\d+)s", self.identity["stop_grace_period"])
        self.assertIsNotNone(grace)
        env = self.identity["environment"]
        budget_ms = self.default(env["SHUTDOWN_DRAIN_DELAY_MS"]) + self.default(env["SHUTDOWN_TIMEOUT_MS"])
        self.assertLess(budget_ms, int(grace.group(1)) * 1000)


class CaddyLoadBalancingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caddyfile = CADDYFILE.read_text(encoding="utf-8")
        start = cls.caddyfile.index("(identity_upstream) {")
        cls.snippet = cls.caddyfile[start: cls.caddyfile.index("\n}\n", start)]

    def test_identity_upstream_discovers_every_healthy_replica_in_the_registry(self):
        # ADR 0036: las réplicas sanas salen de Consul; el nombre en el DNS de Docker queda de respaldo.
        self.assertIn("import discovered identity-api", self.snippet)
        self.assertRegex(self.snippet, r"to \{\$IDENTITY_API_HOST:identity-api\}:\{\$IDENTITY_API_PORT:8081\}")

    def test_identity_upstream_balances_and_retries_on_another_replica(self):
        self.assertIn("lb_policy least_conn", self.snippet)
        self.assertRegex(self.snippet, r"lb_try_duration \d+s")

    def test_identity_upstream_has_passive_health_checks(self):
        # Los chequeos activos los corre el registro (Consul sondea cada instancia, ADR 0036); los
        # pasivos sacan de rotación al instante la réplica que falla y lb_try_duration reintenta en otra.
        self.assertRegex(self.snippet, r"fail_duration \d+s")
        self.assertRegex(self.snippet, r"max_fails \d+")
        self.assertRegex(self.snippet, r"unhealthy_status 500 502 504\n")

    def test_identity_upstream_does_not_eject_replicas_for_a_shared_dependency(self):
        # ADR 0038: el 503 de identity-api (con Retry-After) significa que falta una dependencia que
        # comparten todas las réplicas (Redis, MinIO). Contarlo como falla de la réplica sacaba de
        # rotación a todas, y el cliente esperaba lb_try_duration (8 s) por el 503 genérico de Caddy.
        status = re.search(r"unhealthy_status ([^\n]*)", self.snippet).group(1).split()
        self.assertNotIn("503", status)
        self.assertNotIn("5xx", status)

    def test_forward_auth_and_identity_routes_use_the_balanced_upstream(self):
        forward_auth = self.caddyfile[self.caddyfile.index("forward_auth @protected"):]
        forward_auth = forward_auth[: forward_auth.index("}") + 1]
        self.assertIn("import identity_upstream", forward_auth)
        identity_route = self.caddyfile[self.caddyfile.index("reverse_proxy @identity"):]
        identity_route = identity_route[: identity_route.index("}") + 1]
        self.assertIn("import identity_upstream", identity_route)

    def test_every_upstream_fails_fast_when_down(self):
        timeout = self.caddyfile[self.caddyfile.index("(service_timeout) {"):]
        timeout = timeout[: timeout.index("\n}\n")]
        self.assertIn("dial_timeout 5s", timeout)
        self.assertRegex(timeout, r"fail_duration \d+s")


class CaddySyncLoadBalancingTests(unittest.TestCase):
    """T06 (P1): Caddy reparte las conexiones /ws/sync entre las réplicas de sync-core con el mismo
    patrón que identity-api: descubrimiento por DNS de Docker (`dynamic a`) y `lb_policy least_conn`.
    P1 usa el DNS de Docker; la política de reparto es la que R2 (service discovery) podrá cambiar."""

    @classmethod
    def setUpClass(cls):
        cls.caddyfile = CADDYFILE.read_text(encoding="utf-8")
        start = cls.caddyfile.index("(sync_upstream) {")
        cls.snippet = cls.caddyfile[start: cls.caddyfile.index("\n}\n", start)]

    def test_sync_upstream_takes_every_replica_from_the_registry(self):
        # Con R2 (ADR 0036) las réplicas salen del registro: el registrador da de alta cada IP que el
        # DNS de Docker devuelve para sync-core. El host y el puerto quedan como respaldo estático.
        self.assertIn("to {$SYNC_CORE_HOST:sync-core}:{$SYNC_CORE_PORT:8080}", self.snippet)
        self.assertIn("import discovered sync-core", self.snippet)

    def test_sync_upstream_balances_by_least_connections(self):
        self.assertIn("lb_policy least_conn", self.snippet)

    def test_sync_upstream_has_passive_health_checks(self):
        self.assertRegex(self.snippet, r"fail_duration \d+s")
        self.assertRegex(self.snippet, r"max_fails \d+")
        self.assertIn("unhealthy_status 5xx", self.snippet)

    def test_sync_websocket_route_uses_the_balanced_upstream(self):
        sync_route = self.caddyfile[self.caddyfile.index("reverse_proxy @sync"):]
        sync_route = sync_route[: sync_route.index("}") + 1]
        self.assertIn("import sync_upstream", sync_route)
        # El upstream estático de un solo host ya no debe quedar en la ruta de sync.
        self.assertNotIn("{$SYNC_CORE_UPSTREAM:sync-core:8080}", sync_route)


class ServiceHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = load(COMPOSE)["services"]
        cls.long_running = {n: s for n, s in cls.services.items() if n not in ONE_SHOT}

    def test_every_long_running_service_restarts_on_failure(self):
        for name, service in self.long_running.items():
            with self.subTest(service=name):
                self.assertEqual(service.get("restart"), "unless-stopped")

    def test_every_long_running_service_has_a_healthcheck(self):
        for name, service in self.long_running.items():
            with self.subTest(service=name):
                self.assertIn("healthcheck", service)

    def test_every_long_running_service_has_a_memory_cap(self):
        for name, service in self.long_running.items():
            with self.subTest(service=name):
                memory = service["deploy"]["resources"]["limits"]["memory"]
                self.assertRegex(str(memory), r"^\d+[MG]$")

    def test_services_wait_for_healthy_stores(self):
        for name, service in self.long_running.items():
            depends = service.get("depends_on") or {}
            for store in STORES & set(depends):
                with self.subTest(service=name, store=store):
                    self.assertEqual(depends[store]["condition"], "service_healthy")

    def test_gateway_starts_after_a_healthy_identity_api(self):
        """Sin identity-api no hay forward_auth: el gateway espera a que alguna réplica esté sana."""
        depends = self.services["gateway"]["depends_on"]
        self.assertEqual(depends["identity-api"]["condition"], "service_healthy")


class ResilienceDocsTests(unittest.TestCase):
    def test_adr_0032_is_written_and_indexed(self):
        text = ADR.read_text(encoding="utf-8")
        for fragment in ("réplicas", "least_conn", "fail_duration", "unless-stopped", "Laboratorio 6"):
            self.assertIn(fragment, text)
        self.assertIn("0032-resiliencia-replicas-y-salud.md", ADR_INDEX.read_text(encoding="utf-8"))

    def test_adr_0033_load_balancer_is_written_and_indexed(self):
        # T06 (P1): el ADR 0033 documenta el reparto sobre réplicas de identity-api y sync-core.
        text = ADR_LB.read_text(encoding="utf-8")
        for fragment in ("sync-core", "identity-api", "least_conn", "dynamic a", "Aceptada"):
            self.assertIn(fragment, text)
        index = ADR_INDEX.read_text(encoding="utf-8")
        self.assertIn("0033-load-balancer-identity-api-y-sync-core.md", index)


if __name__ == "__main__":
    unittest.main()
