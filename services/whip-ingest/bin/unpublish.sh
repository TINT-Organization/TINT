#!/bin/sh
# runOnNotReady de MediaMTX: OBS dejó de publicar; se borra el ticket guardado de la sala.
rm -f "${TOKENS_DIR:-/run/whip-ingest/tokens}/$MTX_PATH"
