#!/bin/sh
# runOnReady de MediaMTX (ADR 0039): cuando OBS publica en la sala $MTX_PATH, lee la transmisión por
# RTSP en loopback, pasa el vídeo H.264 a VP8 de una capa, deja el audio Opus tal cual y publica dos
# sesiones WHIP hacia stream-core con el mismo ticket del host que validó el hook.
set -eu
ROOM="$MTX_PATH"
TOKEN_FILE="${TOKENS_DIR:-/run/whip-ingest/tokens}/$ROOM"
[ -s "$TOKEN_FILE" ] || { echo "sin ticket para la sala $ROOM" >&2; exit 1; }
TOKEN=$(cat "$TOKEN_FILE")
WHIP="${STREAM_CORE_URL:-http://stream-core:8086}/api/v1/stream/rooms/$ROOM/whip"
exec gst-launch-1.0 -e \
  rtspsrc location="rtsp://127.0.0.1:8554/$ROOM" latency=0 protocols=tcp name=src \
  src. ! application/x-rtp,media=video ! rtph264depay ! h264parse ! avdec_h264 ! videoconvert ! \
    vp8enc deadline=1 cpu-used=8 keyframe-max-dist=60 target-bitrate="${VP8_BITRATE:-2500000}" \
      error-resilient=partitions threads="${VP8_THREADS:-2}" ! rtpvp8pay ! \
    whipsink name=video whip-endpoint="$WHIP" auth-token="$TOKEN" \
  src. ! application/x-rtp,media=audio ! rtpopusdepay ! opusparse ! rtpopuspay ! \
    whipsink name=audio whip-endpoint="$WHIP?kind=audio" auth-token="$TOKEN"
