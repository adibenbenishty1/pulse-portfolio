from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from api.models import JobStatus
from api.services.job_processing import JobClaim
from api.worker import consumer


@pytest.fixture
def delivery(monkeypatch):
    claim = JobClaim(uuid4(), uuid4(), 1, False)
    session = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(consumer, "SessionFactory", factory)
    monkeypatch.setattr(consumer, "claim_job", MagicMock(return_value=claim))
    monkeypatch.setattr(consumer, "create_document_storage", MagicMock())
    monkeypatch.setattr(consumer, "DocumentService", MagicMock())
    monkeypatch.setattr(consumer, "fail_job", MagicMock(return_value=True))
    monkeypatch.setattr(consumer, "complete_job", MagicMock(return_value=True))
    monkeypatch.setattr(consumer, "get_job_status", MagicMock())
    consumer.DocumentService.return_value.read.return_value = b"hello"
    channel = MagicMock()

    def deliver():
        consumer.handle_message(
            channel,
            MagicMock(delivery_tag=42),
            None,
            f'{{"job_id": "{claim.job_id}"}}'.encode(),
        )

    return deliver, channel, session, claim


@pytest.mark.parametrize("exception", [FileNotFoundError("missing"), ValueError("bad")])
def test_failed_job_records_error_and_rejects_message(delivery, exception):
    deliver, channel, session, claim = delivery
    consumer.DocumentService.return_value.read.side_effect = exception
    deliver()
    consumer.fail_job.assert_called_once_with(session, claim, repr(exception))
    channel.basic_nack.assert_called_once_with(delivery_tag=42, requeue=False)
    channel.basic_ack.assert_not_called()


@pytest.mark.parametrize("stage", ["claim", "read", "complete", "fail"])
def test_uncertain_outcome_returns_delivery(delivery, stage):
    deliver, channel, _, _ = delivery
    error = OperationalError(None, None, Exception("connection lost"))
    read = consumer.DocumentService.return_value.read
    if stage == "read":
        read.side_effect = TimeoutError()
    elif stage == "claim":
        consumer.claim_job.side_effect = error
    elif stage == "complete":
        consumer.complete_job.side_effect = error
    else:
        read.side_effect = ValueError("bad")
        consumer.fail_job.side_effect = error
    deliver()
    if stage != "fail":
        consumer.fail_job.assert_not_called()
    channel.basic_ack.assert_not_called()
    channel.basic_nack.assert_called_once_with(delivery_tag=42, requeue=True)


@pytest.mark.parametrize("stage", ["claim", "complete", "fail"])
@pytest.mark.parametrize("status", list(JobStatus))
def test_missed_claim_or_lost_ownership_rechecks_state(delivery, stage, status):
    deliver, channel, session, claim = delivery
    consumer.get_job_status.return_value = status
    if stage == "claim":
        consumer.claim_job.return_value = None
    elif stage == "complete":
        consumer.complete_job.return_value = False
    else:
        consumer.DocumentService.return_value.read.side_effect = ValueError("bad")
        consumer.fail_job.return_value = False
    deliver()
    if stage == "claim":
        consumer.DocumentService.assert_not_called()
    consumer.get_job_status.assert_called_once_with(session, claim.job_id)
    if status in (JobStatus.FAILED, JobStatus.COMPLETED):
        channel.basic_ack.assert_called_once_with(delivery_tag=42)
        channel.basic_nack.assert_not_called()
    else:
        channel.basic_ack.assert_not_called()
        channel.basic_nack.assert_called_once_with(delivery_tag=42, requeue=True)


def test_ack_failure_does_not_change_committed_outcome(delivery):
    deliver, channel, _, _ = delivery
    channel.basic_ack.side_effect = OSError("connection lost")
    with pytest.raises(OSError):
        deliver()
    consumer.complete_job.assert_called_once()
    consumer.fail_job.assert_not_called()
    channel.basic_nack.assert_not_called()
