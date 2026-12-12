"""Hot Spare de PostgreSQL (escenario R1 de confiabilidad, ADR 0035).

- `postgres` (nodo 1) y `postgres-replica` (nodo 2) son nodos simétricos: el standby sigue al
  primario por streaming replication síncrona, con un slot físico.
- `pg-sentinel` observa ambos nodos cada segundo y, si el primario falla 3 chequeos seguidos,
  promueve el standby con `pg_promote()`. Si el primario viejo vuelve, lo aísla (fencing).
- `pg-router` (HAProxy) es la única dirección que usan los clientes: solo manda tráfico al nodo
  que el centinela dice que es el primario.

Todo vive en la red `data` (interna en producción) y nada publica puertos en producción.
"""

from pathlib import Path
import re
import unittest

from test_network_segmentation import load, networks_of

ROOT = Path(__file__).parents[2]
COMPOSE = ROOT / "docker-compose.yml"
PRODUCTION_COMPOSE = ROOT / "docker-compose.production.yml"
HAPROXY = ROOT / "pg-router" / "haproxy.cfg"
ROLE_CHECK = ROOT / "pg-router" / "role-check.sh"
PG_DIR = ROOT / "postgres"
ENV_EXAMPLE = ROOT / ".env.example"
ADR = ROOT / "docs" / "adr" / "0035-hot-spare-de-postgresql.md"
ADR_INDEX = ROOT / "docs" / "adr" / "README.md"
MAKEFILE = ROOT / "Makefile"
CI = ROOT / ".github" / "workflows" / "ci-pipeline.yml"

NODES = ("postgres", "postgres-replica")
HA = NODES + ("pg-router", "pg-sentinel", "postgres-init")
DB_CLIENTS = ("identity-api", "identity-migrate", "media-worker", "analytics", "audit-log")


def env_of(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(item.split("=", 1) for item in env)
    return env


class TopologyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = load(COMPOSE)["services"]

    def test_every_ha_component_exists_and_lives_only_in_data(self):
        for name in HA:
            with self.subTest(service=name):
                self.assertIn(name, self.services)
                self.assertEqual(networks_of(self.services[name]), {"data"})

    def test_both_nodes_run_the_same_image_and_postgres_settings(self):
        primary, replica = (self.services[n] for n in NODES)
        self.assertEqual(primary["image"], replica["image"])
        self.assertEqual(primary["command"], replica["command"])
        command = " ".join(primary["command"])
        # pg_rewind necesita wal_log_hints; el slot no puede llenar el disco del primario.
        for setting in ("hba_file=/etc/postgresql/pg_hba.conf", "wal_log_hints=on",
                        "max_slot_wal_keep_size="):
            self.assertIn(setting, command)

    def test_each_node_has_its_own_volume(self):
        mounts = {n: [str(v) for v in self.services[n]["volumes"]] for n in NODES}
        self.assertIn("postgres-data:/var/lib/postgresql/data", mounts["postgres"])
        self.assertIn("postgres-replica-data:/var/lib/postgresql/data", mounts["postgres-replica"])
        self.assertIn("postgres-replica-data", load(COMPOSE)["volumes"])

    def test_both_nodes_share_the_bootstrap_entrypoint(self):
        for name in NODES:
            with self.subTest(service=name):
                node = self.services[name]
                self.assertEqual(node["entrypoint"], ["sh", "/usr/local/bin/tint-pg-entrypoint"])
                self.assertIn("./postgres/entrypoint.sh:/usr/local/bin/tint-pg-entrypoint:ro",
                              [str(v) for v in node["volumes"]])
                self.assertEqual(env_of(node)["PG_NODE_NAME"], name)
        self.assertEqual(env_of(self.services["postgres"])["PG_BOOTSTRAP"], "initdb-or-clone")
        self.assertEqual(env_of(self.services["postgres-replica"])["PG_BOOTSTRAP"], "clone")

    def test_the_replica_clones_only_after_the_replication_role_exists(self):
        depends = self.services["postgres-replica"]["depends_on"]
        self.assertEqual(depends["postgres-init"]["condition"], "service_completed_successfully")

    def test_sentinel_watches_both_nodes(self):
        sentinel = self.services["pg-sentinel"]
        env = env_of(sentinel)
        self.assertEqual(env["SENTINEL_NODES"], "postgres,postgres-replica")
        self.assertEqual(str(env["SENTINEL_FAIL_THRESHOLD"]), "${SENTINEL_FAIL_THRESHOLD:-3}")
        self.assertEqual(str(env["SENTINEL_INTERVAL_S"]), "${SENTINEL_INTERVAL_S:-1}")
        self.assertEqual(sentinel["build"], "./services/pg-sentinel")
        self.assertEqual(sentinel["depends_on"]["postgres"]["condition"], "service_healthy")

    def test_router_starts_after_the_sentinel(self):
        depends = self.services["pg-router"]["depends_on"]
        self.assertEqual(depends["pg-sentinel"]["condition"], "service_healthy")

    def test_replication_role_is_created_through_the_router(self):
        """El rol y su contraseña se crean en el primario de turno (tras una conmutación es el nodo 2)."""
        init = self.services["postgres-init"]
        self.assertEqual(init["restart"], "no")
        self.assertEqual(init["depends_on"]["pg-router"]["condition"], "service_healthy")
        self.assertIn("pg-router", " ".join(init["command"]))


class ClientsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = load(COMPOSE)["services"]

    def test_db_clients_only_know_the_router(self):
        for name in DB_CLIENTS:
            with self.subTest(service=name):
                url = env_of(self.services[name])["DATABASE_URL"]
                self.assertIn("@pg-router:5432/", url)
                self.assertNotIn("@postgres:", url)

    def test_db_clients_wait_for_a_router_with_a_primary(self):
        for name in DB_CLIENTS:
            with self.subTest(service=name):
                depends = self.services[name]["depends_on"]
                self.assertNotIn("postgres", depends)
                self.assertEqual(depends["pg-router"]["condition"], "service_healthy")


class RouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = HAPROXY.read_text(encoding="utf-8")
        cls.service = load(COMPOSE)["services"]["pg-router"]

    def test_image_is_pinned(self):
        self.assertEqual(self.service["build"], "./pg-router")
        dockerfile = (ROOT / "pg-router" / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"(?m)^FROM haproxy:\d+\.\d+\.\d+-alpine$")
        self.assertIn("--chmod=755 role-check.sh", dockerfile)

    def test_tcp_frontend_on_5432(self):
        self.assertRegex(self.cfg, r"bind :5432")
        self.assertIn("mode tcp", self.cfg)

    def test_only_one_server_takes_traffic(self):
        self.assertIn("balance first", self.cfg)

    def test_both_nodes_are_servers_resolved_by_docker_dns(self):
        for node in NODES:
            self.assertRegex(self.cfg, rf"server {node} {node}:5432")
        self.assertIn("nameserver docker 127.0.0.11:53", self.cfg)
        self.assertIn("resolvers docker", self.cfg)

    def test_servers_start_down_and_ask_the_sentinel_for_their_role(self):
        self.assertIn("init-state down", self.cfg)
        self.assertIn("option external-check", self.cfg)
        self.assertIn("external-check command /usr/local/bin/role-check.sh", self.cfg)
        script = ROLE_CHECK.read_text(encoding="utf-8")
        self.assertIn("http://pg-sentinel:8090/role/", script)
        self.assertIn('= "primary"', script)

    def test_a_node_marked_down_loses_its_sessions(self):
        """Sin esto, las conexiones abiertas seguirían escribiendo en el primario viejo."""
        self.assertIn("on-marked-down shutdown-sessions", self.cfg)

    def test_health_is_json_and_fails_without_a_primary(self):
        self.assertIn('"service":"pg-router"', self.cfg)
        self.assertRegex(self.cfg, r"nbsrv\(primary\) lt 1")
        test = " ".join(self.service["healthcheck"]["test"])
        self.assertIn("/healthz", test)

    def test_development_publishes_the_router_on_loopback_only(self):
        self.assertEqual([str(p) for p in self.service["ports"]], ["127.0.0.1:5432:5432"])


class PostgresScriptsTests(unittest.TestCase):
    def test_hba_allows_replication_only_to_the_replication_role_with_scram(self):
        hba = (PG_DIR / "pg_hba.conf").read_text(encoding="utf-8")
        self.assertRegex(hba, r"host\s+replication\s+replicator\s+all\s+scram-sha-256")
        self.assertRegex(hba, r"host\s+all\s+all\s+all\s+scram-sha-256")
        self.assertNotRegex(hba, r"host\s+\S+\s+\S+\s+\S+\s+trust")

    def test_entrypoint_clones_with_a_slot_and_follows_the_router(self):
        script = (PG_DIR / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("pg_basebackup", script)
        self.assertIn("--create-slot", script)
        self.assertIn("--write-recovery-conf", script)
        self.assertIn("ROUTER=${PG_ROUTER_HOST:-pg-router}", script)
        self.assertIn("host=%s port=5432 user=replicator", script)
        self.assertIn("exec docker-entrypoint.sh", script)

    def test_rejoin_rewinds_the_old_primary(self):
        script = (PG_DIR / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("pg_rewind", script)
        self.assertIn("standby.signal", script)


class SecretsTests(unittest.TestCase):
    def test_replication_password_is_documented_and_required(self):
        self.assertRegex(ENV_EXAMPLE.read_text(encoding="utf-8"), r"(?m)^REPLICATION_PASSWORD=.+")
        env_check = " ".join(load(COMPOSE)["services"]["env-check"]["command"])
        self.assertIn("REPLICATION_PASSWORD", env_check)

    def test_no_insecure_fallback(self):
        self.assertNotRegex(COMPOSE.read_text(encoding="utf-8"), r"\$\{REPLICATION_PASSWORD:-")


class ProductionTests(unittest.TestCase):
    def test_production_publishes_no_database_port(self):
        production = load(PRODUCTION_COMPOSE)["services"]
        self.assertEqual(production["pg-router"]["ports"], [])


class ResilienceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = load(COMPOSE)["services"]

    def test_long_running_components_restart_have_health_and_memory_caps(self):
        for name in ("postgres", "postgres-replica", "pg-router", "pg-sentinel"):
            with self.subTest(service=name):
                service = self.services[name]
                self.assertEqual(service["restart"], "unless-stopped")
                self.assertIn("healthcheck", service)
                self.assertRegex(str(service["deploy"]["resources"]["limits"]["memory"]), r"^\d+[MG]$")


class ToolingAndDocsTests(unittest.TestCase):
    def test_make_targets(self):
        makefile = MAKEFILE.read_text(encoding="utf-8")
        for target in ("failover-db:", "db-rejoin:", "smoke-replication:"):
            self.assertIn(target, makefile)

    def test_ci_runs_the_failover_smoke(self):
        ci = CI.read_text(encoding="utf-8")
        self.assertIn("replication-failover-smoke:", ci)
        self.assertIn("scripts/replication_smoke.py", ci)
        self.assertRegex(ci, r"needs\.replication-failover-smoke\.result")

    def test_adr_0035_is_written_and_indexed(self):
        text = ADR.read_text(encoding="utf-8")
        for fragment in ("Hot Spare", "RTO", "RPO", "pg_promote", "fencing", "síncrona", "pg_rewind"):
            self.assertIn(fragment, text)
        self.assertRegex(ADR_INDEX.read_text(encoding="utf-8"),
                         r"\[0035\]\(0035-hot-spare-de-postgresql\.md\)")


if __name__ == "__main__":
    unittest.main()
