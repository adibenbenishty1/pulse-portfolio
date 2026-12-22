import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, call
from uuid import UUID, uuid4

import pika
import pytest

from api.config import config
from api.messaging import jobpublisher
from api.models import Document, Job, JobPublication, JobStatus


def test_confirmed_publish_reuses_connection_between_polls(monkeypatch):
    monkeypatch.setattr(jobpublisher.metrics, "metrics_server", MagicMock())
    connect = MagicMock()
    monkeypatch.setattr(pika, "BlockingConnection", connect)
    connection = connect.return_value
    channel = connection.channel.return_value
    connection.sleep.side_effect = [None, KeyboardInterrupt]
    factory = MagicMock()
    monkeypatch.setattr(jobpublisher, "SessionFactory", factory)
    session = factory.return_value.__enter__.return_value
    job_id = uuid4()
    session.execute.return_value.all.side_effect = [[(uuid4(), job_id)], []]

    with pytest.raises(KeyboardInterrupt):
        jobpublisher.main()

    connect.assert_called_once()
    connection.channel.assert_called_once()
    channel.queue_declare.assert_called_once_with(
        queue=config.RABBITMQ_QUEUE_NAME,
        durable=True,
        arguments={"x-queue-type": "quorum"},
    )
    assert [item[0] for item in channel.method_calls] == [
        "queue_declare",
        "confirm_delivery",
        "basic_publish",
    ]
    message = channel.basic_publish.call_args.kwargs
    assert message["exchange"] == ""
    assert message["routing_key"] == config.RABBITMQ_QUEUE_NAME
    assert message["mandatory"] is True
    assert json.loads(message["body"]) == {"job_id": str(job_id)}
    assert message["properties"].delivery_mode == 2
    assert message["properties"].content_type == "application/json"
    assert (
        connection.sleep.call_args_list
        == [call(config.PUBLISHER_POLL_INTERVAL_SECONDS)] * 2
    )
    connection.close.assert_called_once()


@pytest.fixture
def publications(database, monkeypatch):
    monkeypatch.setattr(config, "PUBLISHER_BATCH_SIZE", 2)
    document = Document(
        original_filename="sample.txt",
        storage_key=str(uuid4()),
        content_type="text/plain",
        file_size_bytes=0,
        sha256="a" * 64,
    )
    now = datetime.now(UTC)
    rows = [
        JobPublication(
            id=UUID(int=i),
            job=Job(document=document),
            created_at=now + timedelta(seconds=delay),
        )
        for i, delay in [(1, 1), (3, 0), (2, 0)]
    ]
    database.add_all(rows)
    database.commit()
    later, second, first = rows
    return first, second, later


@pytest.mark.integration
def test_interruption_preserves_prior_confirmation(database, publications):
    first, second, _ = publications
    channel = MagicMock()
    channel.basic_publish.side_effect = [None, KeyboardInterrupt]
    with pytest.raises(KeyboardInterrupt):
        jobpublisher.publish_batch(database, channel)
    database.rollback()
    database.expire_all()
    assert first.published_at is not None
    assert second.attempt_count == 0


@pytest.mark.integration
def test_ordered_batch_retries_only_unconfirmed_jobs(database, publications):
    first, second, later = publications
    channel = MagicMock()
    error = pika.exceptions.NackError([])
    channel.basic_publish.side_effect = [error, None, None, None]

    jobpublisher.publish_batch(database, channel)
    assert first.attempt_count == 1
    assert first.published_at is None
    assert first.error_message == repr(error)
    assert first.job.status == JobStatus.PENDING
    assert first.job.failed_at is first.job.error_message is None
    assert second.published_at is not None
    assert later.attempt_count == 0
    database.commit()

    jobpublisher.publish_batch(database, channel)
    assert first.attempt_count == 2
    assert first.error_message is None
    assert first.published_at is not None
    assert second.attempt_count == later.attempt_count == 1
    assert [
        json.loads(item.kwargs["body"])["job_id"]
        for item in channel.basic_publish.call_args_list
    ] == [str(row.job_id) for row in (first, second, first, later)]
