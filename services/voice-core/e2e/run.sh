#!/usr/bin/env bash
# E2E de la voz con dos Chromium reales: ruta libre y solo TURN.
# Necesita levantados: la web (WEB_URL, por defecto http://localhost:5173), voice-core, Redis
# y coturn (`docker compose up -d voice-core coturn`). Usa la imagen minlag/mermaid-cli, que
# trae Chromium y Puppeteer (la misma que valida los diagramas Mermaid).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

# JWT_SECRET: del entorno o del .env de la raíz. Sin valor por defecto: voice-core no arranca con
# un secreto de ejemplo ni de menos de 32 bytes.
if [[ -z "${JWT_SECRET:-}" && -f "$root/.env" ]]; then
  JWT_SECRET="$(grep -E '^JWT_SECRET=' "$root/.env" | cut -d= -f2- | tr -d '"')"
fi
if [[ -z "${JWT_SECRET:-}" ]]; then
  echo "JWT_SECRET no está en el entorno ni en el .env de la raíz" >&2
  exit 1
fi
# Audiencia (ADR 0030): del entorno o del .env (la que compose le da a voice-core); vacía, el E2E
# usa la propia del servicio (tint:voice).
if [[ -z "${JWT_AUDIENCE:-}" && -f "$root/.env" ]]; then
  JWT_AUDIENCE="$(grep -E '^JWT_AUDIENCE=' "$root/.env" | cut -d= -f2- | tr -d '"' || true)"
fi

image="minlag/mermaid-cli:11.4.2"
status=0
for mode in ${MODES:-normal relay}; do
  docker run --rm --network host --entrypoint node \
    -e JWT_SECRET="$JWT_SECRET" \
    -e JWT_AUDIENCE="${JWT_AUDIENCE:-}" \
    -e WEB_URL="${WEB_URL:-http://localhost:5173}" \
    -e VOICE_HTTP="${VOICE_HTTP:-http://localhost:8085}" \
    -v "$here:/e2e:ro" "$image" /e2e/voice-e2e.cjs "$mode" || status=1
done
exit "$status"
