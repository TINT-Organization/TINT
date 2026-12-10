# Ingesta WHIP de clientes externos (ADR 0039): MediaMTX recibe a OBS, un hook en Python autoriza
# con stream-core y GStreamer transcodifica H.264 -> VP8 hacia stream-core.
FROM bluenviron/mediamtx:1.22.1 AS mediamtx

# Arch: whipsink (gst-plugin-webrtchttp, de gst-plugins-rs) no está empaquetado en Debian ni Alpine.
FROM archlinux:base
RUN pacman -Syu --noconfirm --needed \
      gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav gst-plugin-webrtchttp \
      libnice python curl \
    && pacman -Scc --noconfirm \
    && gst-inspect-1.0 whipsink >/dev/null && gst-inspect-1.0 vp8enc >/dev/null

COPY --from=mediamtx /mediamtx /usr/local/bin/mediamtx
COPY mediamtx.yml /etc/whip-ingest/mediamtx.yml
COPY bin/ /usr/local/bin/
COPY src/ /app/src/

ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 TOKENS_DIR=/run/whip-ingest/tokens
RUN useradd --create-home --system ingest && install -d -o ingest -m 700 /run/whip-ingest
USER ingest

# 8889/tcp: WHIP (solo por el gateway). 8189/udp: medios WebRTC de OBS.
EXPOSE 8889 8189/udp

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s \
  CMD curl -fs http://127.0.0.1:9000/healthz || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
