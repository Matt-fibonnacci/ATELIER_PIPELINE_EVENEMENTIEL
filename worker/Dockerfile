# syntax=docker/dockerfile:1

# ---- Stage 1 : builder -------------------------------------------------------------------
# Installe les dépendances dans un venv isolé. Ce stage n'est PAS livré : seul /opt/venv
# est copié dans l'image finale (pas de cache pip, pas d'outils de build).
FROM python:3.12.16-slim-trixie AS builder
WORKDIR /build
# --without-pip : le venv livré n'embarque pas pip (13 Mo) ; on installe avec le pip du stage.
# --no-compile  : pas de .pyc (inutiles, le FS final est en lecture seule) => image plus légère.
RUN python -m venv --without-pip /opt/venv
COPY requirements.txt .
RUN pip --python /opt/venv/bin/python install --no-cache-dir --no-compile -r requirements.txt

# ---- Stage 2 : image finale --------------------------------------------------------------
FROM python:3.12.16-slim-trixie

# PYTHONDONTWRITEBYTECODE : pas de .pyc (le système de fichiers sera en lecture seule)
# PYTHONUNBUFFERED       : logs immédiatement visibles dans `docker logs`
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Utilisateur non-root d'UID fixe 10001, sans shell ni répertoire personnel
RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
# Le code reste propriété de root : l'utilisateur d'exécution ne peut pas le modifier
COPY worker.py .

USER 10001:10001

# Métriques sur :9100 (contrat). Pas de curl dans l'image slim : test en Python.
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/metrics', timeout=3)"]

CMD ["python", "worker.py"]
