"""Exercise committed job ownership across independent PostgreSQL sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.models import Analysis, Document, Job, JobStatus
from api.services.job_processing import (
    claim_job,
    complete_job,
    fail_job,
    get_job_status,
)
from api.services.text_analysis import analyze_text

pytestmark = pytest.mark.integration
RESULT = analyze_text(b"hello")


@pytest.fixture
def job_id(database_engine):
    document_id, job_id = uuid4(), uuid4()
    document = Document(
        id=document_id,
        original_filename="test.txt",
        storage_key=str(document_id),
        content_type="text/plain",
        file_size_bytes=5,
        sha256="a" * 64,
    )
    with Session(database_engine) as session, session.begin():
        session.add(Job(id=job_id, document=document))
    try:
        yield job_id
    finally:
        with database_engine.begin() as connection:
            connection.execute(delete(Analysis).where(Analysis.job_id == job_id))
            connection.execute(delete(Job).where(Job.id == job_id))
            connection.execute(delete(Document).where(Document.id == document_id))


def expire(session, job_id):
    with session.begin():
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(started_at=func.statement_timestamp() - timedelta(minutes=2))
        )


@pytest.mark.parametrize("recovery", [False, True])
def test_competing_claims(database_engine, job_id, recovery):
    if recovery:
        with Session(database_engine) as session:
            assert claim_job(session, job_id, 60).attempt_count == 1
            expire(session, job_id)

    ready = Barrier(2, timeout=10)

    def compete():
        with Session(database_engine) as session:
            ready.wait()
            claim = claim_job(session, job_id, 60)
            assert not session.in_transaction()
            return claim

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        claims = [future.result() for future in futures]
    assert claims.count(None) == 1
    winner = next(c for c in claims if c is not None)
    assert winner.recovered is recovery
    assert winner.attempt_count == (2 if recovery else 1)
    with Session(database_engine) as session:
        assert claim_job(session, job_id, 60) is None
        assert complete_job(session, winner, RESULT)
        assert not session.in_transaction()
        assert claim_job(session, job_id, 60) is None
        assert not fail_job(session, winner, "late")
        assert not complete_job(session, winner, RESULT)
        job = session.get(Job, job_id)
        assert job.attempt_count == winner.attempt_count
        assert job.document_id == winner.document_id
        assert job.status == JobStatus.COMPLETED
        assert job.started_at <= job.completed_at
        assert (
            session.scalars(
                select(Analysis.results).where(Analysis.job_id == job_id)
            ).one()
            == RESULT
        )


def test_takeover_fences_both_terminal_writes(database_engine, job_id):
    with Session(database_engine) as first, Session(database_engine) as second:
        old = claim_job(first, job_id, 60)
        expire(second, job_id)
        current = claim_job(second, job_id, 60)
        assert not complete_job(first, old, RESULT)
        assert not fail_job(first, old, "stale")
        with first.begin():
            job = first.get(Job, job_id)
            assert job.status == JobStatus.PROCESSING
            assert job.completed_at is job.failed_at is job.error_message is None
            assert (
                first.scalar(select(Analysis.id).where(Analysis.job_id == job_id))
                is None
            )
        assert complete_job(second, current, RESULT)
        assert get_job_status(first, job_id) == JobStatus.COMPLETED


def test_expiration_alone_does_not_fence_failure(database_engine, job_id):
    with Session(database_engine) as session:
        claim = claim_job(session, job_id, 60)
        expire(session, job_id)
        assert fail_job(session, claim, "invalid text")
        assert not fail_job(session, claim, "second failure")
        assert claim_job(session, job_id, 60) is None
        job = session.get(Job, job_id)
        assert job.status == JobStatus.FAILED
        assert job.failed_at is not None and job.completed_at is None
        assert job.error_message == "invalid text"
        assert job.attempt_count == 1


def test_unique_constraint_rolls_back_completion(database_engine, job_id):
    with Session(database_engine) as session:
        claim = claim_job(session, job_id, 60)
        with session.begin():
            session.add(Analysis(job_id=job_id, results={"existing": True}))
        with pytest.raises(IntegrityError) as error:
            complete_job(session, claim, RESULT)
        assert error.value.orig.diag.constraint_name == "uq_analyses_job_id"
        assert not session.in_transaction()
        job = session.get(Job, job_id)
        assert job.status == JobStatus.PROCESSING
        assert job.completed_at is None
        assert session.scalars(
            select(Analysis.results).where(Analysis.job_id == job_id)
        ).one() == {"existing": True}
