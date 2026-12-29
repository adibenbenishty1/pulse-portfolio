"""HTTP admission and reads with PostgreSQL isolation and temporary files."""

import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import Engine, delete, event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.config import config
from api.db.session import get_session
from api.models import Document, Job, JobPublication, JobStatus, Registration
from api.storage import LocalFileStorage

pytestmark = pytest.mark.integration


@pytest.fixture
def upload_client(
    database: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setattr(config, "STORAGE_ROOT", tmp_path / "uploads")
    client.headers["Idempotency-Key"] = str(uuid4())
    connection = database.get_bind()

    def request_session() -> Iterator[Session]:
        with Session(
            bind=connection, join_transaction_mode="create_savepoint"
        ) as session:
            yield session

    client.app.dependency_overrides[get_session] = request_session
    return client


def test_upload_and_read_without_rabbitmq(
    upload_client: TestClient, database: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = MagicMock(side_effect=ConnectionError("RabbitMQ unavailable"))
    monkeypatch.setattr("pika.BlockingConnection", connect)
    content = b"opaque upload bytes\x00\xff; invoice JSON is not parsed"
    filename = f"../../{uuid4()}.json"
    response = upload_client.post(
        "/documents", files={"file": (filename, content, "application/json")}
    )
    assert response.status_code == 201
    connect.assert_not_called()
    result = response.json()
    assert result["request_id"] == upload_client.headers["Idempotency-Key"]
    document = database.get(Document, UUID(result["document_id"]))
    job = database.get(Job, UUID(result["job_id"]))
    assert document is not None and job is not None
    assert document.original_filename == filename
    assert document.content_type == "application/json"
    assert document.file_size_bytes == len(content)
    assert document.sha256 == hashlib.sha256(content).hexdigest()
    assert job.document_id == document.id
    assert job.publication is not None
    assert job.publication.published_at is None
    assert job.publication.attempt_count == 0
    assert job.publication.error_message is None
    assert job.status == JobStatus.PENDING
    assert job.attempt_count == 0
    assert document.jobs == [job]
    storage = LocalFileStorage(config.STORAGE_ROOT)
    assert storage.read(document.storage_key) == content
    assert UUID(Path(document.storage_key).stem).version == 4
    assert not (config.STORAGE_ROOT.parent.parent / Path(filename).name).exists()
    assert len(list((config.STORAGE_ROOT / "documents").iterdir())) == 1

    # Metadata reads must also work when the document's bytes are unavailable.
    storage.delete(document.storage_key)
    document_response = upload_client.get(f"/documents/{document.id}")
    assert document_response.status_code == 200
    metadata = document_response.json()
    created_at = metadata.pop("created_at")
    assert datetime.fromisoformat(created_at) == document.created_at
    assert metadata == {
        "id": str(document.id),
        "original_filename": filename,
        "content_type": "application/json",
        "file_size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    job_response = upload_client.get(f"/jobs/{job.id}")
    assert job_response.status_code == 200
    job_metadata = job_response.json()
    created_at = job_metadata.pop("created_at")
    assert datetime.fromisoformat(created_at) == job.created_at
    assert job_metadata == {
        "id": str(job.id),
        "document_id": str(document.id),
        "status": "PENDING",
        "attempt_count": 0,
        "started_at": None,
        "completed_at": None,
        "error_message": None,
    }


@pytest.mark.parametrize(
    "job_status", [JobStatus.PROCESSING, JobStatus.COMPLETED, JobStatus.FAILED]
)
def test_get_job_returns_persisted_processing_details(
    upload_client: TestClient, database: Session, job_status: JobStatus
) -> None:
    created_at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    document = Document(
        original_filename="invoice.pdf",
        storage_key=f"documents/{uuid4()}.bin",
        content_type="application/pdf",
        file_size_bytes=123,
        sha256="a" * 64,
    )
    job = Job(
        document=document,
        status=job_status,
        attempt_count=2,
        created_at=created_at,
        started_at=created_at + timedelta(seconds=1),
        completed_at=(
            None
            if job_status == JobStatus.PROCESSING
            else created_at + timedelta(seconds=2)
        ),
        error_message="Document processing failed"
        if job_status == JobStatus.FAILED
        else None,
    )
    database.add(job)
    database.flush()

    response = upload_client.get(f"/jobs/{job.id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == str(job.id)
    assert payload["document_id"] == str(document.id)
    assert payload["status"] == job_status.value
    assert payload["attempt_count"] == 2
    assert datetime.fromisoformat(payload["created_at"]) == created_at
    assert datetime.fromisoformat(payload["started_at"]) == job.started_at
    if job.completed_at is None:
        assert payload["completed_at"] is None
    else:
        assert datetime.fromisoformat(payload["completed_at"]) == job.completed_at
    assert payload["error_message"] == job.error_message


@pytest.mark.parametrize("resource", ["documents", "jobs", "requests"])
def test_missing_persisted_resource_returns_not_found(
    upload_client: TestClient, resource: str
) -> None:
    response = upload_client.get(f"/{resource}/{uuid4()}")

    assert response.status_code == 404
    assert not config.STORAGE_ROOT.exists()


def test_persistence_failure_rolls_back_rows_and_removes_only_new_file(
    upload_client: TestClient, database: Session
) -> None:
    storage = LocalFileStorage(config.STORAGE_ROOT)
    existing = storage.save(b"unrelated stored document")
    filename = f"{uuid4()}.txt"
    connection = database.get_bind()
    jobs_before = database.scalar(select(func.count()).select_from(Job))

    insert_attempted = False

    def fail_job_insert(
        connection: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        nonlocal insert_attempted
        if statement.lstrip().upper().startswith("INSERT INTO JOBS"):
            insert_attempted = True
            raise SQLAlchemyError("postgresql://user:secret@private-host/pulse")

    event.listen(connection, "before_cursor_execute", fail_job_insert)
    try:
        response = upload_client.post(
            "/documents", files={"file": (filename, b"new upload", "text/plain")}
        )
    finally:
        event.remove(connection, "before_cursor_execute", fail_job_insert)

    assert insert_attempted
    assert response.status_code == 500
    assert response.json() == {"detail": "Document upload failed"}
    assert (
        database.scalar(
            select(func.count())
            .select_from(Document)
            .where(Document.original_filename == filename)
        )
        == 0
    )
    assert database.scalar(select(func.count()).select_from(Job)) == jobs_before
    assert storage.read(existing.storage_key) == b"unrelated stored document"
    assert list((config.STORAGE_ROOT / "documents").iterdir()) == [
        config.STORAGE_ROOT / existing.storage_key
    ]


def admission_counts() -> dict[str, float]:
    names = (
        "files_saved",
        "idempotency_replays",
        "idempotency_conflicts",
        "idempotency_races",
    )
    return {
        name: REGISTRY.get_sample_value(f"pulse_api_{name}_total") for name in names
    }


def test_replay_conflicts_and_request_lookup(
    upload_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    key = upload_client.headers["Idempotency-Key"]
    files = {"file": ("a.txt", b"hello", "text/plain")}
    expected = admission_counts()
    first = upload_client.post("/documents", files=files)
    assert first.status_code == 201
    assert set(first.json()) == {"request_id", "document_id", "job_id"}
    assert first.json()["request_id"] == key
    expected["files_saved"] += 1
    assert admission_counts() == expected

    replay = upload_client.post("/documents", files=files)
    assert replay.status_code == 201
    assert replay.json() == first.json()
    expected["idempotency_replays"] += 1
    assert admission_counts() == expected

    for changed in [
        ("a.txt", b"other", "text/plain"),
        ("b.txt", b"hello", "text/plain"),
        ("a.txt", b"hello", "text/html"),
    ]:
        conflict = upload_client.post("/documents", files={"file": changed})
        assert conflict.status_code == 409
        assert conflict.json() == {
            "detail": "Request ID already used for a different upload"
        }
        expected["idempotency_conflicts"] += 1
        assert admission_counts() == expected
    assert "Document upload failed" not in caplog.text
    assert len(list((config.STORAGE_ROOT / "documents").iterdir())) == 1
    lookup = upload_client.get(f"/requests/{key}")
    assert lookup.status_code == 200
    assert lookup.json() == first.json()
    assert admission_counts() == expected

    other = upload_client.post(
        "/documents", headers={"Idempotency-Key": str(uuid4())}, files=files
    )
    assert other.status_code == 201
    assert all(other.json()[field] != value for field, value in first.json().items())
    expected["files_saved"] += 1
    assert admission_counts() == expected


@pytest.mark.parametrize("matching", [True, False])
def test_concurrent_upload_metrics(
    client: TestClient,
    database_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    matching: bool,
) -> None:
    monkeypatch.setattr(config, "STORAGE_ROOT", tmp_path / "uploads")
    key = uuid4()
    ready = Barrier(2, timeout=10)

    def synchronize(session: Session, *args: object) -> None:
        session.connection()
        ready.wait()

    def independent_session() -> Iterator[Session]:
        with Session(database_engine) as session:
            event.listen(session, "before_flush", synchronize)
            yield session

    client.app.dependency_overrides[get_session] = independent_session

    def submit(content: bytes):
        return client.post(
            "/documents",
            headers={"Idempotency-Key": str(key)},
            files={"file": ("a.txt", content, "text/plain")},
        )

    expected = admission_counts()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, [b"a", b"a" if matching else b"b"]))
        assert sorted(r.status_code for r in responses) == [
            201,
            201 if matching else 409,
        ]
        if matching:
            assert responses[0].json() == responses[1].json()
        expected["files_saved"] += 1
        expected["idempotency_races"] += 1
        expected["idempotency_replays" if matching else "idempotency_conflicts"] += 1
        assert admission_counts() == expected
    finally:
        # Independent transactions really commit. Remove only this request's rows.
        with Session(database_engine) as cleanup, cleanup.begin():
            registration = cleanup.get(Registration, key)
            if registration is not None:
                job_id = registration.job_id
                document_id = registration.job.document_id
                cleanup.execute(
                    delete(Registration).where(Registration.request_id == key)
                )
                cleanup.execute(
                    delete(JobPublication).where(JobPublication.job_id == job_id)
                )
                cleanup.execute(delete(Job).where(Job.id == job_id))
                cleanup.execute(delete(Document).where(Document.id == document_id))
