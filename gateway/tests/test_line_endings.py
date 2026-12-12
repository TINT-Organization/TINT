"""Los scripts de shell que entran a una imagen deben llegar con LF aunque el clon sea de Windows.

Con `core.autocrlf=true` (el clon del servidor de pruebas) git sacaba los `.sh` con CRLF: el
shebang quedaba como `#!/bin/sh\\r` y whip-ingest se reiniciaba en bucle con
`exec /usr/local/bin/entrypoint.sh: no such file or directory`. `.gitattributes` fija `eol=lf`.
"""

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[2]


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


class ShellScriptLineEndingsTest(unittest.TestCase):
    def test_todo_script_de_shell_versionado_sale_con_lf(self):
        scripts = git("ls-files", "*.sh", "**/gradlew").split()
        self.assertTrue(scripts, "no se encontraron scripts de shell versionados")
        attrs = git("check-attr", "eol", "--", *scripts)
        sin_lf = [line for line in attrs.splitlines() if not line.endswith(": eol: lf")]
        self.assertEqual(sin_lf, [], "scripts sin eol=lf en .gitattributes")

    def test_un_script_nuevo_en_cualquier_carpeta_tambien_sale_con_lf(self):
        attrs = git("check-attr", "eol", "--", "services/nuevo/bin/entrypoint.sh")
        self.assertTrue(attrs.strip().endswith(": eol: lf"), attrs)


if __name__ == "__main__":
    unittest.main()
