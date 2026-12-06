"""Escenario 4 (ADR 0030): audiencias de los tickets en Compose.

Transición cerrada: ningún verificador recibe JWT_LEGACY_AUDIENCE (los servicios ya no la leen),
así un token tint:room se rechaza en todos (AC5). social-core tampoco recibe FIREBASE_PROJECT_ID:
ya no acepta ID tokens de Firebase; solo identity-api los verifica.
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

    def test_no_verifier_receives_a_legacy_audience(self):
        for name in VERIFIERS:
            with self.subTest(service=name):
                env = self.services[name]["environment"]
                self.assertNotIn("JWT_LEGACY_AUDIENCE", env)
        for compose in ("docker-compose.yml", "docker-compose.production.yml"):
            text = (ROOT / compose).read_text(encoding="utf-8")
            self.assertNotIn("tint:room", text)
            self.assertNotIn("JWT_LEGACY_AUDIENCE", text)

    def test_identity_api_has_no_sync_ticket_ttl(self):
        self.assertNotIn("SYNC_TICKET_TTL_SECONDS", self.services["identity-api"]["environment"])
        self.assertNotRegex(self.env_example, r"(?m)^SYNC_TICKET_TTL_SECONDS=")

    def test_only_identity_api_verifies_firebase_tokens(self):
        self.assertNotIn("FIREBASE_PROJECT_ID", self.services["social-core"]["environment"])
        self.assertIn("FIREBASE_PROJECT_ID", self.services["identity-api"]["environment"])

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

    def test_env_example_documents_ticket_ttl_without_legacy_audience(self):
        self.assertNotIn("JWT_LEGACY_AUDIENCE", self.env_example)
        self.assertIn("SERVICE_TICKET_TTL_SECONDS=600", self.env_example)


if __name__ == "__main__":
    unittest.main()
