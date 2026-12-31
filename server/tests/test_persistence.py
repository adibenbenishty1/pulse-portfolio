"""PostgreSQL tests using the test database, with per-test rollback."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.models import Analysis, Document, Job, JobPublication, JobStatus, Registration

pytestmark = pytest.mark.integration


def new_document() -> Document:
    return Document(
        original_filename="sample.txt",
        storage_key=str(uuid4()),
        content_type="text/plain",
        file_size_bytes=0,
        sha256="a" * 64,
    )


def test_migration_tables_and_foreign_key(database_engine: Engine) -> None:
    schema = inspect(database_engine)
    assert {
        "documents",
        "jobs",
        "job_publications",
        "registrations",
        "analyses",
        "alembic_version",
    } == set(schema.get_table_names())
    foreign_key = schema.get_foreign_keys("jobs")[0]
    assert foreign_key["constrained_columns"] == ["document_id"]
    assert foreign_key["referred_table"] == "documents"
    assert foreign_key["referred_columns"] == ["id"]
    assert foreign_key["options"]["ondelete"] == "RESTRICT"


def test_duplicate_content_multiple_jobs_and_defaults(database: Session) -> None:
    first, second = new_document(), new_document()
    jobs = [Job(document=first), Job(document=first)]
    database.add_all([first, second, *jobs])
    database.flush()

    assert first.id != second.id
    assert first.sha256 == second.sha256
    assert len(first.jobs) == 2
    assert all(
        job.status == JobStatus.PENDING and job.attempt_count == 0 for job in jobs
    )
    assert first.created_at.utcoffset() == UTC.utcoffset(None)
    assert all(job.created_at.utcoffset() == UTC.utcoffset(None) for job in jobs)


@pytest.mark.parametrize(
    "violation",
    [
        "duplicate_storage_key",
        "negative_file_size",
        "negative_attempt_count",
        "invalid_status",
        "orphan_job",
        "delete_document",
        "invalid_checksum",
        "missing_filename",
    ],
)
def test_database_rejects_invalid_records(database: Session, violation: str) -> None:
    document = new_document()
    job = Job(document=document)
    database.add(job)
    database.flush()

    with pytest.raises(IntegrityError):
        if violation == "duplicate_storage_key":
            duplicate = new_document()
            duplicate.storage_key = document.storage_key
            database.add(duplicate)
        elif violation == "negative_file_size":
            document.file_size_bytes = -1
        elif violation == "negative_attempt_count":
            job.attempt_count = -1
        elif violation == "invalid_status":
            # Bypass ORM enum validation to exercise the database CHECK constraint.
            database.execute(
                text("UPDATE jobs SET status = 'UNKNOWN' WHERE id = :id"),
                {"id": job.id},
            )
        elif violation == "orphan_job":
            job.document_id = uuid4()
        elif violation == "delete_document":
            database.delete(document)
        elif violation == "invalid_checksum":
            document.sha256 = "not-a-sha256"
        elif violation == "missing_filename":
            database.execute(
                text("UPDATE documents SET original_filename = NULL WHERE id = :id"),
                {"id": document.id},
            )
        database.flush()


def test_publication_defaults_and_relationships(database: Session) -> None:
    job = Job(document=new_document())
    publication = JobPublication(job=job)
    database.add(publication)
    database.flush()
    database.expire_all()

    assert publication.id is not None
    assert publication.job is job
    assert job.publication is publication
    assert publication.job_id == job.id
    assert publication.created_at.utcoffset() == UTC.utcoffset(None)
    assert publication.attempt_count == 0
    assert publication.published_at is None
    assert publication.error_message is None
    assert job.failed_at is None

    failed_at = datetime.now(UTC)
    job.failed_at = failed_at
    database.flush()
    database.refresh(job)
    assert job.failed_at == failed_at


@pytest.mark.parametrize("violation", ["duplicate", "orphan", "delete_job"])
def test_publication_constraints(database: Session, violation: str) -> None:
    job = Job(document=new_document())
    database.add(JobPublication(job=job))
    database.flush()
    if violation == "duplicate":
        database.add(JobPublication(job_id=job.id))
    elif violation == "orphan":
        database.add(JobPublication(job_id=uuid4()))
    else:
        database.delete(job)

    with pytest.raises(IntegrityError):
        database.flush()


def test_invalid_publication_rolls_back_admission(database: Session) -> None:
    document = new_document()
    document.id = uuid4()
    job = Job(id=uuid4(), document=document)
    publication = JobPublication(id=uuid4(), job=job, attempt_count=-1)

    with pytest.raises(
        IntegrityError, match="ck_job_publications_attempt_count_nonnegative"
    ):
        with database.begin():
            database.add_all([document, job, publication])

    assert database.get(Document, document.id) is None
    assert database.get(Job, job.id) is None
    assert database.get(JobPublication, publication.id) is None


@pytest.mark.parametrize(
    ("violation", "constraint"),
    [
        ("request", "pk_registrations"),
        ("job", "uq_registrations_job_id"),
        ("orphan", "fk_registrations_job_id_jobs"),
        ("digest", "ck_registrations_fingerprint_format"),
    ],
)
def test_request_constraints(
    database: Session, violation: str, constraint: str
) -> None:
    first, second = Job(document=new_document()), Job(document=new_document())
    request_id = uuid4()
    database.add_all(
        [
            second,
            Registration(
                request_id=request_id, job=first, request_fingerprint="a" * 64
            ),
        ]
    )
    database.flush()
    job_id = first.id if violation == "job" else second.id
    database.add(
        Registration(
            request_id=request_id if violation == "request" else uuid4(),
            job_id=uuid4() if violation == "orphan" else job_id,
            request_fingerprint=("z" if violation == "digest" else "b") * 64,
        )
    )
    with pytest.raises(IntegrityError) as error:
        database.flush()
    assert error.value.orig.diag.constraint_name == constraint


def test_analysis_is_unique_per_job(database: Session) -> None:
    first, second = Job(document=new_document()), Job(document=new_document())
    database.add_all([first, second])
    database.flush()
    database.add_all([Analysis(job_id=first.id), Analysis(job_id=second.id)])
    database.flush()

    with pytest.raises(IntegrityError) as error:
        database.add(Analysis(job_id=first.id))
        database.flush()
    assert error.value.orig.diag.constraint_name == "uq_analyses_job_id"
