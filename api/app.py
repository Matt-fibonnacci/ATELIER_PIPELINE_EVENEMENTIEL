"""API HTTP du pipeline : reçoit des fichiers, les dépose dans S3 et publie un job dans SQS.

Contrat : voir docs/CONTRAT.md (source de vérité partagée avec le worker).
"""

import json
import os
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, Response, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from werkzeug.utils import secure_filename

APP_VERSION = os.environ.get("APP_VERSION", "dev")
BUCKET_NAME = os.environ.get("BUCKET_NAME", "uploads")
QUEUE_NAME = os.environ.get("QUEUE_NAME", "jobs")
TABLE_NAME = os.environ.get("TABLE_NAME", "results")
SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 Mo max par fichier

# --- Métriques Prometheus -----------------------------------------------------
UPLOADS = Counter("uploads", "Nombre de fichiers déposés avec succès")
HTTP_REQUESTS = Counter("http_requests", "Requêtes HTTP traitées par l'API", ["route", "code"])
UPLOAD_BYTES = Histogram(
    "upload_bytes",
    "Taille des fichiers déposés (octets)",
    buckets=(100, 1_000, 10_000, 100_000, 1_000_000, 5_000_000, 10_000_000),
)


def read_secret(name, env_var):
    """Lit un Docker secret (/run/secrets/<name>), sinon la variable d'environnement."""
    try:
        with open(os.path.join(SECRETS_DIR, name), encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return os.environ.get(env_var)


def aws(service, kind="client"):
    """Crée un client (ou une ressource) boto3 pointant vers Floci."""
    factory = boto3.client if kind == "client" else boto3.resource
    return factory(
        service,
        endpoint_url=os.environ.get("AWS_ENDPOINT_URL"),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=read_secret("aws_access_key_id", "AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=read_secret("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"),
        config=Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 2}),
    )


def to_json(item):
    """DynamoDB renvoie les nombres en Decimal (y compris dans `result`) : on les convertit."""
    if isinstance(item, dict):
        return {k: to_json(v) for k, v in item.items()}
    if isinstance(item, list):
        return [to_json(v) for v in item]
    if isinstance(item, Decimal):
        return int(item) if item == item.to_integral_value() else float(item)
    return item


@app.after_request
def count_request(response):
    """Compte chaque requête par route (pas l'URL brute) et code HTTP."""
    route = request.url_rule.rule if request.url_rule else "unknown"
    HTTP_REQUESTS.labels(route=route, code=str(response.status_code)).inc()
    return response


@app.get("/healthz")
def healthz():
    try:
        aws("s3").head_bucket(Bucket=BUCKET_NAME)
    except (BotoCoreError, ClientError) as exc:
        app.logger.warning("healthz : Floci injoignable : %s", exc)
        return jsonify(status="error", version=APP_VERSION), 503
    return jsonify(status="ok", version=APP_VERSION), 200


@app.post("/upload")
def upload():
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify(error="file_missing", detail="champ multipart 'file' manquant"), 400
    data = file.read()
    job_id = str(uuid.uuid4())
    filename = secure_filename(file.filename) or "fichier"
    key = f"{job_id}/{filename}"
    now = datetime.now(UTC).isoformat()

    # Ordre imposé : le fichier et l'item PENDING doivent exister avant que le worker
    # ne reçoive le message.
    try:
        aws("s3").put_object(Bucket=BUCKET_NAME, Key=key, Body=data, ContentType=file.mimetype)
        aws("dynamodb", "resource").Table(TABLE_NAME).put_item(
            Item={
                "job_id": job_id,
                "status": "PENDING",
                "filename": filename,
                "s3_key": key,
                "submitted_at": now,
                "created_at": now,
                "updated_at": now,
            }
        )
        sqs = aws("sqs")
        queue_url = sqs.get_queue_url(QueueName=QUEUE_NAME)["QueueUrl"]
        message = {
            "version": 1,
            "job_id": job_id,
            "bucket": BUCKET_NAME,
            "key": key,
            "filename": filename,
            "content_type": file.mimetype,
            "size_bytes": len(data),
            "submitted_at": now,
        }
        sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps(message))
    except (BotoCoreError, ClientError) as exc:
        app.logger.error("upload %s : échec AWS : %s", job_id, exc)
        return jsonify(error="aws_unavailable", detail="stockage indisponible, réessayez"), 503

    UPLOADS.inc()
    UPLOAD_BYTES.observe(len(data))
    return jsonify(job_id=job_id, status="PENDING"), 202


@app.errorhandler(413)
def too_large(_):
    return jsonify(error="file_too_large", detail="fichier > 10 Mo"), 413


@app.get("/status/<job_id>")
def status(job_id):
    try:
        item = aws("dynamodb", "resource").Table(TABLE_NAME).get_item(Key={"job_id": job_id}).get("Item")
    except (BotoCoreError, ClientError) as exc:
        app.logger.error("status %s : échec DynamoDB : %s", job_id, exc)
        return jsonify(error="aws_unavailable", detail="stockage indisponible, réessayez"), 503
    if item is None:
        return jsonify(error="job_not_found", detail=f"aucun dépôt {job_id}"), 404
    return jsonify(to_json(item)), 200


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
