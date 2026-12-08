"""Worker du pipeline : consomme la queue SQS, analyse le fichier S3, écrit le résultat dans DynamoDB.

Contrat : voir docs/CONTRAT.md (source de vérité partagée avec l'API).
"""

import hashlib
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from prometheus_client import Counter, Histogram, start_http_server

BUCKET_NAME = os.environ.get("BUCKET_NAME", "uploads")
QUEUE_NAME = os.environ.get("QUEUE_NAME", "jobs")
TABLE_NAME = os.environ.get("TABLE_NAME", "results")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9100"))
SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")

logging.basicConfig(level=logging.INFO, format="%(asctime)s worker %(levelname)s %(message)s")
log = logging.getLogger("worker")

# --- Métriques Prometheus (contrat) --------------------------------------------
JOBS_PROCESSED = Counter("jobs_processed_total", "Jobs traités avec succès (status=DONE)")
JOBS_FAILED = Counter("jobs_failed_total", "Jobs en échec (FAILED définitif ou message retenté)")
PROCESSING_SECONDS = Histogram(
    "job_processing_seconds",
    "Durée de traitement d'un message (S3 + calculs + DynamoDB)",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)


class PermanentError(Exception):
    """Erreur définitive (fichier absent...) : inutile de réessayer le message."""

    def __init__(self, job_id, message):
        super().__init__(message)
        self.job_id = job_id


running = True


def stop(signum, _frame):
    """SIGTERM (docker stop, rolling update) : on finit le message en cours puis on sort."""
    global running
    log.info("signal %s reçu, arrêt après le message en cours", signum)
    running = False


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
        config=Config(connect_timeout=2, read_timeout=15, retries={"max_attempts": 2}),
    )


def compute_stats(data):
    """Calcule les statistiques du contrat pour le contenu `data` (bytes)."""
    text = data.decode("utf-8", errors="replace")  # un binaire ne fait jamais planter
    return {
        "lines": len(text.splitlines()),
        "words": len(text.split()),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def now_iso():
    return datetime.now(UTC).isoformat()


def process(body, s3, table):
    """Traite un message SQS. Lève PermanentError si le job ne pourra jamais réussir."""
    # JSON invalide ou champ manquant : json.loads / KeyError remontent volontairement,
    # le message sera retenté puis partira en DLQ (maxReceiveCount=3).
    msg = json.loads(body)
    job_id, bucket, key = msg["job_id"], msg["bucket"], msg["key"]

    try:
        data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            raise PermanentError(job_id, f"fichier introuvable : s3://{bucket}/{key}") from exc
        raise  # Floci indisponible, etc. : erreur passagère, on réessaiera

    item = {
        "job_id": job_id,
        "status": "DONE",
        "filename": key.rsplit("/", 1)[-1],
        **compute_stats(data),
        "processed_at": now_iso(),
    }
    if msg.get("submitted_at"):
        item["submitted_at"] = msg["submitted_at"]  # put_item remplace l'item PENDING : on garde la date
    table.put_item(Item=item)
    log.info("job %s DONE (%d octets)", job_id, item["bytes"])


def handle(message, sqs, queue_url, s3, table):
    """Traite un message et décide de son sort : supprimé, FAILED, ou retenté (→ DLQ)."""
    receipt = message["ReceiptHandle"]
    try:
        with PROCESSING_SECONDS.time():
            process(message["Body"], s3, table)
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
        JOBS_PROCESSED.inc()
    except PermanentError as exc:
        # Erreur définitive : on enregistre FAILED et on retire le message (inutile de réessayer)
        JOBS_FAILED.inc()
        log.warning("job %s FAILED : %s", exc.job_id, exc)
        try:
            table.put_item(Item={"job_id": exc.job_id, "status": "FAILED", "error": str(exc),
                                 "processed_at": now_iso()})
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
        except Exception:  # noqa: BLE001 - Floci injoignable : le message sera re-livré
            log.exception("impossible d'enregistrer l'échec du job %s", exc.job_id)
    except Exception as exc:  # noqa: BLE001 - le worker ne doit JAMAIS planter
        # Erreur passagère ou message illisible : re-livraison immédiate ; après
        # maxReceiveCount=3 réceptions, la redrive policy le déplace en DLQ.
        JOBS_FAILED.inc()
        log.warning("message %s en échec (%s: %s), il sera retenté",
                    message.get("MessageId", "?"), type(exc).__name__, exc)
        try:
            sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)
        except Exception:  # noqa: BLE001
            log.exception("change_message_visibility impossible : retry après le visibility timeout")


def get_queue_url(sqs):
    """Attend que la queue existe (l'init infra peut être en retard au démarrage)."""
    while running:
        try:
            return sqs.get_queue_url(QueueName=QUEUE_NAME)["QueueUrl"]
        except Exception as exc:  # noqa: BLE001
            log.warning("queue %s indisponible (%s), nouvel essai dans 2 s", QUEUE_NAME, exc)
            time.sleep(2)
    return None


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    start_http_server(METRICS_PORT)
    sqs, s3 = aws("sqs"), aws("s3")
    table = aws("dynamodb", "resource").Table(TABLE_NAME)
    queue_url = get_queue_url(sqs)
    log.info("en écoute sur %s, métriques sur :%d", queue_url, METRICS_PORT)
    while running and queue_url:
        try:
            resp = sqs.receive_message(QueueUrl=queue_url, WaitTimeSeconds=10, MaxNumberOfMessages=5)
        except Exception as exc:  # noqa: BLE001 - Floci redémarre ? on patiente
            log.warning("receive_message impossible (%s), nouvel essai dans 2 s", exc)
            time.sleep(2)
            continue
        # Après SIGTERM on termine quand même le lot reçu (sinon il attendrait le visibility timeout)
        for message in resp.get("Messages", []):
            handle(message, sqs, queue_url, s3, table)
    log.info("arrêt propre")


if __name__ == "__main__":
    main()
