"""Escenario 4 (ADR 0030): audiencias de los tickets en Compose.

Transición cerrada (paso 3): JWT_LEGACY_AUDIENCE sigue llegando a cada verificador, pero vacía
por defecto, así un token tint:room se rechaza en todos los servicios (AC5). Con `:-tint:room`
no se podía desactivar desde .env.
"""

from pathlib import Path
import unittest

from test_network_segmentation import load

ROOT = Path(__file__).parents[2]
VERIFIERS = ("identity-api", "sync-core", "social-core", "voice-core", "stream-core", "analytics")


class ServiceAudienceTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.services = load(ROOT / "docker-compose.yml")["services"]
        cls.env_example = (ROOT / ".env.example").read_text(encoding="utf-8")

    def test_legacy_audience_is_disabled_by_default(self):
        for name in VERIFIERS:
            with self.subTest(service=name):
                env = self.services[name]["environment"]
                self.assertEqual(env["JWT_LEGACY_AUDIENCE"], "${JWT_LEGACY_AUDIENCE:-}")
        self.assertNotIn("tint:room", (ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    def test_every_verifier_has_its_own_audience(self):
        expected = {
            "identity-api": "tint:api",
            "sync-core": "tint:sync",
            "social-core": "tint:social",
            "voice-core": "tint:voice",
            "stream-core": "tint:stream",
            "analytics": "tint:analytics",
        }
        for name, audience in expected.items():
            with self.subTest(service=name):
                self.assertEqual(self.services[name]["environment"]["JWT_AUDIENCE"], audience)

    def test_identity_api_receives_the_service_ticket_ttl(self):
        env = self.services["identity-api"]["environment"]
        self.assertEqual(env["SERVICE_TICKET_TTL_SECONDS"], "${SERVICE_TICKET_TTL_SECONDS:-600}")

    def test_env_example_has_no_shared_audience(self):
        # Cada servicio recibe su audiencia literal en Compose; una JWT_AUDIENCE global (tint:room)
        # ya no la lee nadie y solo confunde a los scripts que firman con la del .env.
        self.assertNotRegex(self.env_example, r"(?m)^JWT_AUDIENCE=")
        self.assertNotIn("tint:room", self.env_example)
        command = " ".join(str(part) for part in self.services["env-check"]["command"])
        self.assertNotIn("JWT_AUDIENCE", command)

    def test_new_variables_are_documented_in_env_example(self):
        self.assertRegex(self.env_example, r"(?m)^JWT_LEGACY_AUDIENCE=$")
        self.assertIn("SERVICE_TICKET_TTL_SECONDS=600", self.env_example)


if __name__ == "__main__":
    unittest.main()
