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
# Doit rester égal au maxReceiveCount de la redrive policy créée par infra/init/init-aws.sh (3).
MAX_RECEIVE_COUNT = int(os.environ.get("MAX_RECEIVE_COUNT", "3"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s worker %(levelname)s %(message)s")
log = logging.getLogger("worker")

# Métriques exposées sur :9100/metrics (scrapées par Prometheus).
# Sans label volontairement : un Counter sans label est exporté dès le démarrage à 0, donc
# visible dans Prometheus avant même le premier job (utile pour rate() et pour les alertes).
JOBS_PROCESSED = Counter("jobs_processed_total", "Jobs traités avec succès (status DONE)")
JOBS_FAILED = Counter("jobs_failed_total", "Jobs en échec (FAILED définitif ou tentative à retenter)")
PROCESSING_SECONDS = Histogram("job_processing_seconds", "Durée de traitement d'un message, en secondes")


class PermanentError(Exception):
    """Erreur définitive (fichier absent...) : inutile de réessayer le message.

    Porte le job_id (si connu) pour que handle() puisse passer l'item DynamoDB en FAILED.
    """

    def __init__(self, message, job_id=None):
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
    # Le décodage ne sert QU'À compter lignes et mots. errors="replace" : un octet invalide
    # devient « � » au lieu de lever UnicodeDecodeError, donc un binaire ne fait jamais planter.
    text = data.decode("utf-8", errors="replace")
    return {
        "lines": len(text.splitlines()),
        "words": len(text.split()),
        # Taille et empreinte portent sur les octets BRUTS (pas sur `text`) : l'empreinte doit
        # prouver que le fichier archivé est identique à celui déposé, à l'octet près.
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def now_iso():
    """Horodatage UTC ISO 8601 (ex. 2026-12-08T10:15:30+00:00) pour `processed_at`."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def save_result(table, job_id, **fields):
    """Fusionne `fields` dans l'item `job_id` (update_item) sans toucher aux autres attributs.

    update_item et non put_item : put_item remplacerait l'item entier et effacerait ce que
    l'API y a écrit au dépôt. Les noms passent par des placeholders (#a0, #a1...) car
    `status` est un mot réservé de DynamoDB.
    """
    names = {f"#a{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": v for i, v in enumerate(fields.values())}
    expression = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(fields)))
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression=expression,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def process(body, s3, table):
    """Traite un message SQS. Lève PermanentError si le job ne pourra jamais réussir."""
    # json.loads lève ValueError sur un corps illisible : volontairement NON rattrapée ici.
    # Sans job_id on ne peut rien écrire dans DynamoDB ; le message sera retenté puis ira en DLQ.
    msg = json.loads(body)
    if not isinstance(msg, dict) or not msg.get("job_id") or not msg.get("key"):
        raise ValueError("message sans job_id ou key")
    job_id, key = msg["job_id"], msg["key"]
    bucket = msg.get("bucket", BUCKET_NAME)

    try:
        data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        # Seul « l'objet n'existe pas » est définitif. Un timeout ou un 5xx est passager : on
        # laisse remonter pour réessayer (le fichier arrivera peut-être).
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            raise PermanentError(f"fichier introuvable : s3://{bucket}/{key}", job_id) from exc
        raise

    stats = compute_stats(data)
    save_result(
        table,
        job_id,
        status="DONE",
        filename=msg.get("filename") or key.rsplit("/", 1)[-1],
        processed_at=now_iso(),
        **stats,
    )
    log.info("job %s DONE : %s", job_id, stats)
    return job_id


def try_job_id(body):
    """Extrait le job_id d'un corps de message, ou None s'il est illisible (jamais d'exception)."""
    try:
        msg = json.loads(body)
        return msg.get("job_id") if isinstance(msg, dict) else None
    except ValueError:
        return None


def mark_failed(table, job_id, error):
    """Passe le job en FAILED avec la raison, pour que l'étudiant voie l'échec (et pas PENDING)."""
    save_result(table, job_id, status="FAILED", error=error, processed_at=now_iso())


def release(sqs, queue_url, receipt):
    """Remet le message immédiatement à disposition (retry). Après maxReceiveCount => DLQ."""
    try:
        sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)
    except Exception:  # noqa: BLE001
        # Pas grave : sans ça, le message redevient visible tout seul à la fin du visibility timeout.
        log.exception("impossible de remettre le message en visibilité 0")


def handle(message, sqs, queue_url, s3, table):
    """Traite un message et décide de son sort : supprimé, FAILED, ou retenté (→ DLQ).

    Ne lève JAMAIS d'exception : un message toxique ne doit pas faire tomber le worker.
    """
    receipt = message["ReceiptHandle"]
    body = message.get("Body", "")
    # Présent si le message a été reçu avec AttributeNames=["ApproximateReceiveCount"]
    receives = int(message.get("Attributes", {}).get("ApproximateReceiveCount", 1))

    with PROCESSING_SECONDS.time():
        try:
            process(body, s3, table)
        except PermanentError as exc:
            log.warning("job %s FAILED (définitif) : %s", exc.job_id, exc)
            try:
                if exc.job_id:
                    mark_failed(table, exc.job_id, str(exc))
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
            except Exception:  # noqa: BLE001
                # On n'a pas pu enregistrer l'échec : on ne supprime PAS le message, on le retente.
                log.exception("échec de l'enregistrement de FAILED, message retenté")
                release(sqs, queue_url, receipt)
            JOBS_FAILED.inc()
            return
        except Exception as exc:  # noqa: BLE001
            JOBS_FAILED.inc()
            log.exception("erreur sur un message (réception %d/%d) : %s", receives, MAX_RECEIVE_COUNT, exc)
            job_id = try_job_id(body)
            if job_id and receives >= MAX_RECEIVE_COUNT:
                # Dernière chance : SQS enverra ce message en DLQ à la prochaine remise.
                try:
                    mark_failed(table, job_id, f"abandonné après {receives} tentatives : {exc}")
                except Exception:  # noqa: BLE001
                    log.exception("impossible de marquer le job %s en FAILED", job_id)
            release(sqs, queue_url, receipt)
            return

    # Succès : DONE est déjà écrit. On supprime EN DERNIER (voir docstring de l'étape).
    try:
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
    except Exception:  # noqa: BLE001
        # Le message reviendra et sera retraité : sans danger, le résultat est identique.
        log.exception("delete_message a échoué (le message sera retraité, résultat identique)")
    JOBS_PROCESSED.inc()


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
    while running:
        try:
            # Long polling : SQS garde la requête ouverte jusqu'à 10 s tant que la queue est vide.
            resp = sqs.receive_message(
                QueueUrl=queue_url,
                MaxNumberOfMessages=5,
                WaitTimeSeconds=10,
                AttributeNames=["ApproximateReceiveCount"],  # lu par handle() pour détecter la dernière tentative
            )
        except Exception:  # noqa: BLE001
            # Floci ou le réseau est indisponible : on attend un peu au lieu de boucler à vide.
            log.exception("receive_message a échoué, nouvel essai dans 2 s")
            time.sleep(2)
            continue
        for message in resp.get("Messages", []):
            if not running:
                # SIGTERM reçu pendant le lot : on rend les messages non commencés tout de suite.
                release(sqs, queue_url, message["ReceiptHandle"])
                continue
            handle(message, sqs, queue_url, s3, table)
    log.info("arrêt propre")


if __name__ == "__main__":
    main()
