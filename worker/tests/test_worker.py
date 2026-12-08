"""Tests unitaires du worker : AWS est simulé par moto, Floci n'est pas nécessaire."""

import hashlib
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.pop("AWS_ENDPOINT_URL", None)
os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION="us-east-1")

import worker  # noqa: E402


@pytest.fixture
def aws_env():
    with mock_aws():
        s3, sqs = boto3.client("s3"), boto3.client("sqs")
        s3.create_bucket(Bucket="uploads")
        url = sqs.create_queue(QueueName="jobs")["QueueUrl"]
        boto3.client("dynamodb").create_table(
            TableName="results",
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        table = boto3.resource("dynamodb").Table("results")
        yield s3, sqs, url, table


def send_and_receive(sqs, url, body):
    sqs.send_message(QueueUrl=url, MessageBody=body)
    return sqs.receive_message(QueueUrl=url)["Messages"][0]


def test_compute_stats():
    data = b"un deux trois\nquatre\n"
    assert worker.compute_stats(data) == {
        "lines": 2, "words": 4, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    }


def test_compute_stats_binary_does_not_crash():
    stats = worker.compute_stats(bytes(range(256)))
    assert stats["bytes"] == 256


def test_valid_message_gives_done(aws_env):
    s3, sqs, url, table = aws_env
    s3.put_object(Bucket="uploads", Key="j1/a.txt", Body=b"a b\nc\n")
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j1", "bucket": "uploads", "key": "j1/a.txt"}))
    worker.handle(msg, sqs, url, s3, table)
    item = table.get_item(Key={"job_id": "j1"})["Item"]
    assert item["status"] == "DONE"
    assert (item["lines"], item["words"], item["bytes"]) == (2, 3, 6)
    assert item["filename"] == "a.txt"
    # le message a été supprimé de la queue
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "0"
    assert attrs["ApproximateNumberOfMessagesNotVisible"] == "0"


def test_missing_object_gives_failed(aws_env):
    s3, sqs, url, table = aws_env
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j2", "bucket": "uploads", "key": "j2/absent"}))
    worker.handle(msg, sqs, url, s3, table)
    item = table.get_item(Key={"job_id": "j2"})["Item"]
    assert item["status"] == "FAILED"
    assert "introuvable" in item["error"]


def test_invalid_json_is_retried_not_crashing(aws_env):
    s3, sqs, url, table = aws_env
    msg = send_and_receive(sqs, url, "ceci n'est pas du JSON")
    worker.handle(msg, sqs, url, s3, table)  # ne doit pas lever d'exception
    # visibilité remise à 0 : le message est immédiatement re-livrable (puis DLQ)
    again = sqs.receive_message(QueueUrl=url)["Messages"]
    assert again[0]["Body"] == "ceci n'est pas du JSON"


def test_sigterm_stops_loop():
    worker.running = True
    worker.stop(15, None)
    assert worker.running is False


# --- Tests complémentaires : une décision de conception = un test ---------------------------


def sample(name):
    """Valeur courante d'une métrique Prometheus du worker (0 si absente)."""
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(name) or 0


def test_done_keeps_attributes_written_by_the_api(aws_env):
    """update_item fusionne : les champs posés par l'API au dépôt ne sont pas écrasés."""
    s3, sqs, url, table = aws_env
    table.put_item(Item={"job_id": "j3", "status": "PENDING", "student": "alice", "submitted_at": "2026-01-01"})
    s3.put_object(Bucket="uploads", Key="j3/r.txt", Body=b"x")
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j3", "bucket": "uploads", "key": "j3/r.txt"}))
    worker.handle(msg, sqs, url, s3, table)
    item = table.get_item(Key={"job_id": "j3"})["Item"]
    assert item["status"] == "DONE"
    assert (item["student"], item["submitted_at"]) == ("alice", "2026-01-01")


def test_binary_file_is_done_with_exact_sha256(aws_env):
    """Un fichier illisible en UTF-8 n'est pas une erreur : DONE, et empreinte sur les octets bruts."""
    s3, sqs, url, table = aws_env
    data = bytes(range(256))
    s3.put_object(Bucket="uploads", Key="j4/bin", Body=data)
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j4", "bucket": "uploads", "key": "j4/bin"}))
    worker.handle(msg, sqs, url, s3, table)
    item = table.get_item(Key={"job_id": "j4"})["Item"]
    assert item["status"] == "DONE"
    assert item["sha256"] == hashlib.sha256(data).hexdigest()


def failing_s3():
    """Faux client S3 dont get_object échoue comme un timeout (erreur passagère)."""

    class Boom:
        def get_object(self, **_):
            raise TimeoutError("S3 injoignable")

    return Boom()


def test_transient_error_before_last_attempt_stays_pending(aws_env):
    s3, sqs, url, table = aws_env
    table.put_item(Item={"job_id": "j5", "status": "PENDING"})
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j5", "bucket": "uploads", "key": "j5/f"}))
    msg["Attributes"] = {"ApproximateReceiveCount": "1"}
    worker.handle(msg, sqs, url, failing_s3(), table)
    assert table.get_item(Key={"job_id": "j5"})["Item"]["status"] == "PENDING"
    assert sqs.receive_message(QueueUrl=url).get("Messages"), "le message doit être re-livrable"


def test_last_attempt_marks_job_failed_before_dlq(aws_env):
    """Sans ça, un job dont le message part en DLQ resterait PENDING pour toujours."""
    s3, sqs, url, table = aws_env
    table.put_item(Item={"job_id": "j6", "status": "PENDING"})
    msg = send_and_receive(sqs, url, json.dumps({"job_id": "j6", "bucket": "uploads", "key": "j6/f"}))
    msg["Attributes"] = {"ApproximateReceiveCount": str(worker.MAX_RECEIVE_COUNT)}
    worker.handle(msg, sqs, url, failing_s3(), table)
    item = table.get_item(Key={"job_id": "j6"})["Item"]
    assert item["status"] == "FAILED"
    assert "abandonné" in item["error"]


def test_json_without_job_id_is_retried_and_writes_nothing(aws_env):
    s3, sqs, url, table = aws_env
    msg = send_and_receive(sqs, url, json.dumps({"bucket": "uploads", "key": "x"}))
    worker.handle(msg, sqs, url, s3, table)
    assert table.scan()["Items"] == []
    assert sqs.receive_message(QueueUrl=url).get("Messages")


def test_metrics_are_updated(aws_env):
    s3, sqs, url, table = aws_env
    ok0, ko0 = sample("jobs_processed_total"), sample("jobs_failed_total")
    s3.put_object(Bucket="uploads", Key="j7/a", Body=b"a")
    worker.handle(
        send_and_receive(sqs, url, json.dumps({"job_id": "j7", "bucket": "uploads", "key": "j7/a"})),
        sqs, url, s3, table,
    )  # fmt: skip
    worker.handle(
        send_and_receive(sqs, url, json.dumps({"job_id": "j8", "bucket": "uploads", "key": "j8/absent"})),
        sqs, url, s3, table,
    )  # fmt: skip
    assert sample("jobs_processed_total") == ok0 + 1
    assert sample("jobs_failed_total") == ko0 + 1
    assert sample("job_processing_seconds_count") >= 2
