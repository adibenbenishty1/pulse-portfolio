from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from api.models import Job, JobStatus
from api.worker import main as worker


@pytest.mark.parametrize("exception", [FileNotFoundError("missing"), ValueError("bad")])
def test_failed_job_records_error_and_rejects_message(monkeypatch, exception):
    session = MagicMock()
    job = Job(id=uuid4(), document_id=uuid4())
    session.get.return_value = job
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(worker, "SessionFactory", factory)

    service = MagicMock()
    service.read.side_effect = exception
    monkeypatch.setattr(worker, "DocumentService", MagicMock(return_value=service))
    channel = MagicMock()
    method = MagicMock(delivery_tag=42)

    worker.handle_message(channel, method, None, f'{{"job_id": "{job.id}"}}'.encode())

    assert job.status == JobStatus.FAILED
    assert job.failed_at is not None
    assert job.error_message == repr(exception)
    session.rollback.assert_called_once()
    assert session.commit.call_count == 2
    channel.basic_nack.assert_called_once_with(delivery_tag=42, requeue=False)
    channel.basic_ack.assert_not_called()
