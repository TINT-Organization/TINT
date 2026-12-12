FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/

ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1
RUN useradd --create-home sentinel
USER sentinel

# Solo /healthz y /role/{nodo}, dentro de la red data: sin puerto publicado ni ruta en el gateway.
EXPOSE 8090

# Liveness del proceso (ADR 0021).
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f\"http://localhost:{os.environ.get('SENTINEL_PORT','8090')}/healthz\", timeout=2)" || exit 1

CMD ["python", "-m", "pg_sentinel"]
