# syntax=docker/dockerfile:1
# Image du worker : build multi-stage, non-root (UID 10001), compatible read_only.

# --- Stage 1 : installation des dépendances dans un venv isolé -----------------------------
FROM python:3.12.16-slim-trixie AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
WORKDIR /build
COPY requirements.txt .
RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# --- Stage 2 : image finale, uniquement le venv et le code ---------------------------------
FROM python:3.12.16-slim-trixie
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    METRICS_PORT=9100
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin worker
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=root:root worker.py .
USER 10001
EXPOSE 9100
# Pas de curl dans l'image slim : on interroge le serveur de métriques avec Python
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/metrics', timeout=2)"]
CMD ["python", "worker.py"]
