"""R2 Service Discovery (ADR 0036): contrato estático del registro de servicios.

Consul guarda las instancias de cada servicio con su chequeo de salud; el registrador
(discovery/registrar) las registra a partir del DNS de Docker y el gateway (plugin gateway/consul)
enruta solo a las sanas. Estas pruebas fijan el cableado de Compose, los permisos de cada token, que
la lista de servicios descubiertos coincida con las rutas de Caddy y con los chequeos de cada
servicio, y el respaldo por DNS. Lo dinámico (tiempos de alta y de salida) lo mide
bench/discovery.py (`make e2e-discovery`).
"""

import re
import tomllib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
CADDYFILE = (ROOT / "gateway" / "Caddyfile").read_text(encoding="utf-8")
REGISTRY = ("consul", "consul-init", "registrar")
TOKENS = ("CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN", "CONSUL_GATEWAY_TOKEN")


# Rutas del gateway que no pasan por el registro (ADR 0036), con su servicio. whip-ingest (ADR 0039)
# es una sola instancia con sesiones WHIP, y su /healthz está en el puerto 9000 de su hook, no en el
# 8889 que enruta el gateway: Consul chequearía un puerto que no lleva el tráfico.
STATIC_ROUTES = {"whip_ingest": "whip-ingest"}


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def discovered() -> dict[str, tuple[str, str]]:
    """x-discovered-services: nombre -> (puerto, ruta del chequeo)."""
    entries = {}
    for item in COMPOSE["x-discovered-services"].split():
        match = re.fullmatch(r"([a-z0-9-]+):([^/]+)(/\S*)", item)
        assert match, item
        entries[match.group(1)] = (match.group(2), match.group(3))
    return entries


def default_port(port: str) -> str:
    """'8081' -> '8081'; '${ANALYTICS_PORT:-8084}' -> '8084'."""
    match = re.fullmatch(r"\$\{[A-Z_]+:-(\d+)\}", port)
    return match.group(1) if match else port


def environment(service: str) -> dict:
    return SERVICES[service].get("environment") or {}


class DiscoveredServicesTests(unittest.TestCase):
    def test_every_routed_service_is_discovered_and_nothing_else(self):
        imported = set(re.findall(r"import discovered ([a-z0-9-]+)", CADDYFILE))

        self.assertEqual(imported, set(discovered()))
        self.assertEqual(set(discovered()), {"identity-api", "sync-core", "social-core", "analytics", "voice-core",
                                             "stream-core", "web"})

    def test_registrar_and_acl_init_share_the_one_list(self):
        # Un solo ancla (x-discovered-services): lo que se registra es lo que tiene permisos.
        expected = COMPOSE["x-discovered-services"]
        self.assertEqual(environment("registrar")["REGISTRAR_SERVICES"], expected)
        self.assertEqual(environment("consul-init")["DISCOVERED_SERVICES"], expected)

    def test_each_service_is_reachable_by_consul_and_checked_where_compose_checks_it(self):
        # El chequeo de Consul usa el mismo puerto y la misma ruta que el healthcheck de Compose (ADR 0021).
        for name, (port, path) in discovered().items():
            with self.subTest(service=name):
                self.assertIn("app", SERVICES[name]["networks"], "Consul y el registrador viven en app")
                probe = " ".join(SERVICES[name]["healthcheck"]["test"])
                self.assertIn(path, probe)
                if port.isdigit():
                    self.assertIn(f":{port}{path}", probe)
                else:
                    variable = re.fullmatch(r"\$\{([A-Z_]+):-\d+\}", port).group(1)
                    self.assertIn(variable, probe)
                    self.assertEqual(environment(name)[variable], port)

    def test_static_upstreams_stay_as_fallback_on_the_same_port(self):
        # Si Consul no responde (más de max_stale) o no hay instancias sanas, Caddy usa el upstream
        # estático: el nombre del servicio en el DNS de Docker, en el mismo puerto que el registrado.
        routes = re.findall(r"reverse_proxy @\w+ (?:\{\$[A-Z_]+:)?([a-z0-9-]+):(\d+)\}? \{\s*import discovered ([a-z0-9-]+)",
                            CADDYFILE)
        self.assertGreaterEqual(len(routes), 7, routes)
        for host, port, service in routes:
            with self.subTest(service=service):
                self.assertEqual(host, service)
                self.assertEqual(port, default_port(discovered()[service][0]))
        identity = CADDYFILE.split("(identity_upstream) {", 1)[1].split("\n}", 1)[0]
        self.assertIn("to {$IDENTITY_API_HOST:identity-api}:{$IDENTITY_API_PORT:8081}", identity)
        self.assertIn("import discovered identity-api", identity)
        self.assertEqual(default_port(discovered()["identity-api"][0]), "8081")

    def test_every_proxy_to_a_discovered_service_uses_the_registry(self):
        # Ningún reverse_proxy a un servicio descubierto queda solo con el DNS fijo de Docker. Las
        # excepciones (STATIC_ROUTES) tienen su razón, una ruta que exista y un servicio no descubierto.
        routes = list(re.finditer(r"reverse_proxy @(\w+)[^\n]*\{\n([^}]*)\}", CADDYFILE))
        self.assertGreaterEqual(len(routes), 9)
        self.assertLessEqual(set(STATIC_ROUTES), {m.group(1) for m in routes}, "una excepción sin ruta sobra")
        for match in routes:
            with self.subTest(route=match.group(1)):
                if match.group(1) in STATIC_ROUTES:
                    self.assertNotIn(STATIC_ROUTES[match.group(1)], discovered())
                    self.assertNotRegex(match.group(2), r"import discovered")
                else:
                    self.assertRegex(match.group(2), r"import (discovered|identity_upstream|sync_upstream)")
        self.assertNotRegex(CADDYFILE, r"\bdynamic (a|srv)\b", "el DNS de Docker ya no es la fuente de instancias")


class GatewayRegistryClientTests(unittest.TestCase):
    def setUp(self):
        self.snippet = CADDYFILE.split("(discovered) {", 1)[1].split("\n}", 1)[0]

    def test_snippet_reads_consul_with_a_runtime_token(self):
        self.assertIn("dynamic consul {args[0]}", self.snippet)
        self.assertIn("address {$CONSUL_HTTP_ADDR:http://consul:8500}", self.snippet)
        # {env.*} se resuelve en cada consulta: el token no queda en la configuración JSON de Caddy.
        self.assertIn("token {env.CONSUL_HTTP_TOKEN}", self.snippet)
        self.assertNotIn("{$CONSUL_HTTP_TOKEN", CADDYFILE)

    def test_access_log_names_the_instance_that_served_each_request(self):
        self.assertIn("log_append upstream {http.reverse_proxy.upstream.hostport}", CADDYFILE)

    def test_r2_does_not_change_the_resilience_policy_of_t05(self):
        identity = CADDYFILE.split("(identity_upstream) {", 1)[1].split("\n}", 1)[0]
        # unhealthy_status sin 503: ADR 0038 (R4), identity-api responde 503 por una dependencia compartida.
        for directive in ("lb_policy least_conn", "lb_try_duration 8s", "lb_try_interval 250ms", "fail_duration 10s",
                          "max_fails 3", "unhealthy_status 500 502 504"):
            self.assertIn(directive, identity)

    def test_sync_upstream_uses_the_registry_with_a_static_fallback(self):
        # P1 (ADR 0033) reparte /ws/sync entre réplicas; con R2 las instancias salen del registro.
        sync = CADDYFILE.split("(sync_upstream) {", 1)[1].split("\n}", 1)[0]
        self.assertIn("to {$SYNC_CORE_HOST:sync-core}:{$SYNC_CORE_PORT:8080}", sync)
        self.assertIn("import discovered sync-core", sync)

    def test_plugin_is_compiled_into_the_gateway_image(self):
        dockerfile = read("gateway/Dockerfile")
        self.assertIn("COPY consul /src/consul", dockerfile)
        self.assertIn("--with github.com/HanamDavid/tint-monorepo/gateway/consul=/src/consul", dockerfile)
        self.assertIn('grep -qx "http.reverse_proxy.upstreams.consul"', dockerfile)
        source = read("gateway/consul/consul.go")
        self.assertIn('ID:  "http.reverse_proxy.upstreams.consul"', source)

    def test_gateway_reads_the_registry_but_does_not_wait_for_it(self):
        env = environment("gateway")
        self.assertEqual(env["CONSUL_HTTP_TOKEN"], "${CONSUL_GATEWAY_TOKEN}")
        self.assertEqual(env["CONSUL_HTTP_ADDR"], "http://consul:8500")
        # Dependencia blanda: sin Consul, Caddy arranca y enruta por el DNS de Docker.
        for name in REGISTRY:
            self.assertNotIn(name, SERVICES["gateway"]["depends_on"])


class RegistryComposeTests(unittest.TestCase):
    def test_registry_lives_only_in_the_app_network(self):
        # El gateway debe alcanzarlo y no entra a data (ADR 0027); el borde (edge) no lo alcanza.
        for name in REGISTRY:
            with self.subTest(service=name):
                self.assertEqual(SERVICES[name]["networks"], ["app"])
        self.assertNotIn("app", SERVICES["reverse-proxy"]["networks"])
        self.assertIn("app", SERVICES["gateway"]["networks"])

    def test_each_token_goes_only_to_its_role(self):
        holders = {token: set() for token in TOKENS}
        for name, service in SERVICES.items():
            text = yaml.safe_dump(service.get("environment") or {})
            for token in TOKENS:
                if "${" + token + "}" in text:
                    holders[token].add(name)
        self.assertEqual(holders["CONSUL_MANAGEMENT_TOKEN"], {"consul", "consul-init"})
        self.assertEqual(holders["CONSUL_REGISTRAR_TOKEN"], {"consul-init", "registrar"})
        self.assertEqual(holders["CONSUL_GATEWAY_TOKEN"], {"consul-init", "gateway"})
        self.assertEqual(environment("registrar")["CONSUL_HTTP_TOKEN"], "${CONSUL_REGISTRAR_TOKEN}")

    def test_bootstrap_order(self):
        self.assertEqual(SERVICES["consul-init"]["depends_on"]["consul"]["condition"], "service_healthy")
        self.assertEqual(SERVICES["consul-init"]["restart"], "no")
        self.assertEqual(SERVICES["consul-init"]["user"], "consul")
        self.assertEqual(SERVICES["registrar"]["depends_on"]["consul-init"]["condition"], "service_completed_successfully")
        for name in REGISTRY:
            self.assertEqual(SERVICES[name]["depends_on"]["env-check"]["condition"], "service_completed_successfully")

    def test_consul_api_is_loopback_only_in_development_and_closed_in_production(self):
        self.assertEqual(SERVICES["consul"]["ports"], ["127.0.0.1:8500:8500"])
        production = read("docker-compose.production.yml")
        self.assertRegex(production, r"\n  consul:\n    ports: !reset \[\]\n")

    def test_registry_state_survives_restarts(self):
        self.assertIn("consul-data:/consul/data", SERVICES["consul"]["volumes"])
        self.assertIn("consul-data", COMPOSE["volumes"])

    def test_registry_containers_are_bounded(self):
        for name in ("consul", "registrar"):
            self.assertIn("memory", SERVICES[name]["deploy"]["resources"]["limits"], name)
        self.assertEqual(SERVICES["registrar"]["healthcheck"]["test"], ["CMD", "/registrar", "-healthcheck"])


class RegistryImageTests(unittest.TestCase):
    def test_consul_denies_by_default_and_serves_only_http(self):
        config = read("discovery/consul/server.hcl")
        self.assertRegex(config, r'acl \{[^}]*enabled\s*=\s*true[^}]*default_policy\s*=\s*"deny"')
        self.assertRegex(config, r"dns\s*=\s*-1")
        self.assertRegex(config, r"connect \{\s*enabled\s*=\s*false")
        self.assertIn('FROM hashicorp/consul:2.1.1', read("discovery/consul/Dockerfile"))

    def test_acl_init_grants_least_privilege(self):
        script = read("discovery/consul/acl-init.sh")
        self.assertTrue(script.startswith("#!/bin/sh"))
        self.assertIn("set -euf", script)
        self.assertIn('service \\"$name\\" { policy = \\"write\\" }', script, "el registrador solo escribe esos nombres")
        self.assertIn('service \\"$name\\" { policy = \\"read\\" }', script, "el gateway solo los lee")
        self.assertNotRegex(script, r'service_prefix ""\s*\{\s*policy\s*=\s*\\?"write', "nada de escribir cualquier servicio")

    def test_acl_init_never_puts_a_token_in_argv(self):
        script = read("discovery/consul/acl-init.sh")
        self.assertIn('-H @"$headers"', script)
        for line in script.splitlines():
            if "curl " in line:
                self.assertNotIn("X-Consul-Token", line)
                self.assertNotIn("TOKEN", line.replace("CONSUL_HTTP_ADDR", ""))

    def test_registrar_image_is_minimal_and_unprivileged(self):
        dockerfile = read("discovery/registrar/Dockerfile")
        self.assertIn("FROM scratch", dockerfile)
        self.assertIn("USER 65534:65534", dockerfile)
        self.assertIn('HEALTHCHECK', dockerfile)


class DeliveryContractTests(unittest.TestCase):
    def test_go_modules_run_in_ci_and_make(self):
        workflow = yaml.safe_load(read(".github/workflows/ci-pipeline.yml"))
        paths = {entry["path"] for entry in workflow["jobs"]["go"]["strategy"]["matrix"]["include"]}
        self.assertTrue({"gateway/consul", "discovery/registrar", "services/sync-core", "services/social-core"} <= paths)
        go_services = re.search(r"^GO_SERVICES := (.+)$", read("Makefile"), re.M).group(1).split()
        self.assertIn("gateway/consul", go_services)
        self.assertIn("discovery/registrar", go_services)

    def test_observability_smoke_brings_up_the_registry(self):
        workflow = read(".github/workflows/ci-pipeline.yml")
        smoke = re.search(r'--services "([^"]+)"', workflow).group(1).split(",")
        for name in REGISTRY:
            self.assertIn(name, smoke)

    def test_secret_scan_lets_the_health_specs_through_and_nothing_broader(self):
        # Gitleaks (generic-api-key) lee "identity-api:8081/api/v1/healthz" como `api: <secreto>`
        # y rompe el CI. El allowlist acepta "puerto/ruta…healthz" y nada más amplio.
        patterns = tomllib.loads(read(".gitleaks.toml"))["allowlist"]["regexes"]

        def allowed(value: str) -> bool:
            return any(re.search(pattern, value) for pattern in patterns)

        for name, (port, path) in discovered().items():
            self.assertTrue(allowed(default_port(port) + path), name)
        for value in ("8081/api/v1/healthz/extra", "api/v1/healthz"):
            self.assertFalse(allowed(value), value)

    def test_adr_and_docs(self):
        adr = read("docs/adr/0036-service-discovery-con-consul.md")
        for term in ("Consul", "max_stale", "registrador", "DNS de Docker", *TOKENS):
            self.assertIn(term, adr)
        self.assertIn("0036-service-discovery-con-consul.md", read("docs/adr/README.md"))
        architecture = read("docs/arquitectura.md")
        for term in ("ADR 0036", "Consul", "registrar"):
            self.assertIn(term, architecture)
        agents = read("AGENTS.md")
        self.assertIn("discovery/", agents)
        self.assertIn("e2e-discovery", agents)


if __name__ == "__main__":
    unittest.main()
