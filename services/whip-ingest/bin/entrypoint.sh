#!/bin/sh
# El hook de autorización y MediaMTX en el mismo contenedor: si el hook cae, MediaMTX niega todo
# (falla cerrado) y el healthcheck lo marca unhealthy; si MediaMTX cae, el contenedor termina.
set -eu
python3 -m whip_ingest &
exec mediamtx /etc/whip-ingest/mediamtx.yml
