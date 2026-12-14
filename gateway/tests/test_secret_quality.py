"""Escenario 4 (ADR 0030, paso 3): ningún servicio arranca con un secreto vacío o de ejemplo.

env-check (docker-compose.yml) rechaza JWT_SECRET, TURN_SECRET e INTERNAL_API_SECRET vacíos, de
menos de 32 bytes o con un marcador de ejemplo (change-in-prod, change-me, changeme), y los tokens
de Consul (ADR 0036) que no sean UUID, sean el UUID nulo o se repitan. La plantilla los trae
vacíos y `make env-sync` los genera al azar en el .env local.
"""

import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
GENERATED = ("JWT_SECRET", "TURN_SECRET", "INTERNAL_API_SECRET")
STRONG = "a3f1" * 16  # 64 caracteres hex
# Tokens de Consul (ADR 0036) de baja entropía: con formato UUID, distintos y sin pinta de credencial.
CONSUL_TOKENS = {
    "CONSUL_MANAGEMENT_TOKEN": "11111111-1111-4111-8111-111111111111",
    "CONSUL_REGISTRAR_TOKEN": "22222222-2222-4222-8222-222222222222",
    "CONSUL_GATEWAY_TOKEN": "33333333-3333-4333-8333-333333333333",
}


def env_check_script() -> str:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    command = services["env-check"]["command"]
    # Compose escapa $ como $$: el contenedor recibe el script con un solo $.
    return command[-1].replace("$$", "$")


def base_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "POSTGRES_USER": "tint",
        "POSTGRES_PASSWORD": "tint",
        "POSTGRES_DB": "tint",
        "MINIO_ROOT_USER": "minio",
        "MINIO_ROOT_PASSWORD": "minio-password",
        "MINIO_BUCKET": "tint-media",
        "JWT_ISSUER": "identity-api",
        "FIREBASE_PROJECT_ID": "demo-tint",
        "MONGO_ROOT_PASSWORD": "root",
        "MONGO_URI": "mongodb://mongo",
        "MONGO_APP_PASSWORD": "app",
        "CHAT_META_PEPPER": "pepper",
        "REPLICATION_PASSWORD": "replication",
    }
    for key in GENERATED:
        env[key] = STRONG
    env.update(CONSUL_TOKENS)
    return env


def run_env_check(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-ec", env_check_script()], env=env, capture_output=True, text=True, check=False)


class EnvCheckSecretQualityTests(unittest.TestCase):
    def test_accepts_strong_random_secrets(self):
        result = run_env_check(base_env())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_sample_short_or_empty_secrets(self):
        bad_values = {
            "sample change-in-prod": "dev-secret-change-in-prod-padding-padding-padding",
            "sample change-me": "chat-pepper-change-me-xxxxxxxxxxxxxxxxxxxxxxxxxxx",
            "sample CHANGEME": "CHANGEME" + "x" * 40,
            "short": "x" * 31,
            "empty": "",
        }
        for key in GENERATED:
            for label, value in bad_values.items():
                with self.subTest(variable=key, case=label):
                    env = base_env()
                    env[key] = value
                    result = run_env_check(env)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)
                    if value:
                        self.assertNotIn(value, result.stderr, "nunca se imprime el valor del secreto")

    def test_rejects_consul_tokens_that_are_not_distinct_uuids(self):
        bad_values = {
            "no es un UUID": "registrar-token-aaaa",
            "UUID nulo": "00000000-0000-0000-0000-000000000000",
            "UUID con un carácter de más": CONSUL_TOKENS["CONSUL_GATEWAY_TOKEN"] + "3",
            "vacío": "",
        }
        for key in CONSUL_TOKENS:
            for label, value in bad_values.items():
                with self.subTest(variable=key, case=label):
                    env = base_env()
                    env[key] = value
                    result = run_env_check(env)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)
                    if value:
                        self.assertNotIn(value, result.stderr, "nunca se imprime el valor del secreto")

    def test_rejects_a_consul_token_reused_for_another_role(self):
        # Con el mismo token, consul-init le pondría al de gestión la política del registrador.
        env = base_env()
        env["CONSUL_REGISTRAR_TOKEN"] = env["CONSUL_MANAGEMENT_TOKEN"]
        result = run_env_check(env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("distintos", result.stderr)
        self.assertNotIn(env["CONSUL_MANAGEMENT_TOKEN"], result.stderr)

    def test_accepts_uppercase_uuids(self):
        env = base_env()
        env["CONSUL_GATEWAY_TOKEN"] = "ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF"
        result = run_env_check(env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_template_ships_generated_secrets_empty(self):
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        for key in (*GENERATED, *CONSUL_TOKENS):
            with self.subTest(variable=key):
                self.assertRegex(example, rf"(?m)^{key}=$")
        self.assertNotIn("change-in-prod", example)


if __name__ == "__main__":
    unittest.main()
