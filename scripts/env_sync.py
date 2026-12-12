#!/usr/bin/env python3
"""Sincroniza .env con .env.example: crea .env si no existe y añade las variables que falten.

Nunca modifica ni borra las variables que ya están en .env (aunque estén vacías: de eso avisa
env-check). Los valores añadidos son los de desarrollo de la plantilla. Excepción (escenario 4,
ADR 0030): JWT_SECRET, TURN_SECRET e INTERNAL_API_SECRET vienen vacíos en la plantilla y se
generan al azar; si un .env viejo aún trae el valor de ejemplo (`*change-in-prod*`), se reemplaza
porque los servicios ya no arrancan con él. Los tokens de Consul (ADR 0036) también se generan:
UUID al azar, porque Consul solo acepta SecretID con ese formato. Lo usa `make up` antes de
arrancar; sin make: `python scripts/env_sync.py`. No lo uses en producción: allí los secretos se
definen a mano (ADR 0022).

Uso: python scripts/env_sync.py [ruta/.env] [ruta/.env.example]
"""

from __future__ import annotations

import re
import secrets
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
SECRET_HINTS = ("PASSWORD", "SECRET", "PEPPER", "TOKEN", "URI")
# Secretos que env-check exige fuertes (>= 32 bytes, sin marcador de ejemplo).
HEX_SECRETS = ("JWT_SECRET", "TURN_SECRET", "INTERNAL_API_SECRET")
# Tokens de Consul (ADR 0036): UUID distintos (SecretID de cada token del registro).
UUID_SECRETS = ("CONSUL_MANAGEMENT_TOKEN", "CONSUL_REGISTRAR_TOKEN", "CONSUL_GATEWAY_TOKEN")
GENERATED_SECRETS = HEX_SECRETS + UUID_SECRETS
SAMPLE_MARKERS = ("change-in-prod", "change-me", "changeme")


def keys_and_lines(text: str) -> list[tuple[str, str]]:
    """Pares (variable, línea) de un archivo .env, sin comentarios ni líneas vacías."""
    pairs = []
    for line in text.splitlines():
        match = KEY.match(line)
        if match and not line.lstrip().startswith("#"):
            pairs.append((match.group(1), line))
    return pairs


def is_secret(key: str) -> bool:
    return any(hint in key for hint in SECRET_HINTS)


def is_sample(value: str) -> bool:
    lowered = value.strip().lower()
    return any(marker in lowered for marker in SAMPLE_MARKERS)


def generate(key: str) -> str:
    """Valor aleatorio para un secreto generado: UUID para los tokens de Consul, 32 bytes hex el resto."""
    return str(uuid.uuid4()) if key in UUID_SECRETS else secrets.token_hex(32)


def fill_generated(line: str) -> str:
    """Pone un secreto aleatorio en las líneas de GENERATED_SECRETS que vengan vacías o de ejemplo."""
    match = KEY.match(line)
    if not match or match.group(1) not in GENERATED_SECRETS:
        return line
    value = line.split("=", 1)[1]
    if value.strip() and not is_sample(value):
        return line
    return f"{match.group(1)}={generate(match.group(1))}"


def replace_sample_secrets(text: str) -> tuple[str, list[str]]:
    """Reemplaza en un .env existente los secretos generados que aún tengan el valor de ejemplo."""
    replaced = []
    lines = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\n")
        match = KEY.match(body)
        if match and match.group(1) in GENERATED_SECRETS and is_sample(body.split("=", 1)[1]):
            replaced.append(match.group(1))
            line = fill_generated(body) + line[len(body):]
        lines.append(line)
    return "".join(lines), replaced


def sync(env_path: Path, example_path: Path) -> list[str]:
    """Crea o completa env_path con las variables de example_path; devuelve las añadidas o regeneradas."""
    template = example_path.read_text(encoding="utf-8")
    if not env_path.exists():
        filled = "".join(
            fill_generated(line.rstrip("\n")) + line[len(line.rstrip("\n")):]
            for line in template.splitlines(keepends=True)
        )
        env_path.write_text(filled, encoding="utf-8")
        return [key for key, _ in keys_and_lines(template)]
    current, replaced = replace_sample_secrets(env_path.read_text(encoding="utf-8"))
    if replaced:
        env_path.write_text(current, encoding="utf-8")
    present = {key for key, _ in keys_and_lines(current)}
    missing = [(key, fill_generated(line)) for key, line in keys_and_lines(template) if key not in present]
    if not missing:
        return replaced
    prefix = "" if current.endswith("\n") or not current else "\n"
    block = "\n# Añadidas por scripts/env_sync.py desde .env.example (valores de desarrollo)\n"
    block += "".join(line + "\n" for _, line in missing)
    with env_path.open("a", encoding="utf-8") as handle:
        handle.write(prefix + block)
    return replaced + [key for key, _ in missing]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    env_path = Path(args[0]) if len(args) > 0 else ROOT / ".env"
    example_path = Path(args[1]) if len(args) > 1 else ROOT / ".env.example"
    if not example_path.exists():
        print(f"env-sync: no existe {example_path}")
        return 1
    created = not env_path.exists()
    added = sync(env_path, example_path)
    if not added:
        print(f"env-sync: {env_path.name} está al día con {example_path.name}")
        return 0
    action = "creado" if created else "actualizado"
    print(f"env-sync: {env_path.name} {action}; {len(added)} variable(s) añadida(s): {', '.join(added)}")
    generated = [key for key in added if key in GENERATED_SECRETS]
    if generated:
        print("env-sync: secretos generados al azar: " + ", ".join(generated))
    dev_secrets = [key for key in added if is_secret(key) and key not in GENERATED_SECRETS]
    if dev_secrets:
        print("env-sync: estos secretos tienen valores de desarrollo; cámbialos fuera de tu máquina: " + ", ".join(dev_secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
