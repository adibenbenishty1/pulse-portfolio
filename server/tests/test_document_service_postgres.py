"""Committed admissions in the test database; cleanup only each test's keys."""

import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import Engine, delete, event, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from api.db.registrations import get_registration
from api.models import Document, Job, JobPublication, JobStatus, Registration
from api.services.documents import DocumentAdmission, DocumentService
from api.services.idempotency import IdempotencyConflict
from api.storage import LocalFileStorage, StoredDocument

pytestmark = pytest.mark.integration


class TrackingStorage(LocalFileStorage):
    """Remember test-created keys, including files removed by compensation."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.keys: list[str] = []

    def save(self, content: bytes) -> StoredDocument:
        stored = super().save(content)
        self.keys.append(stored.storage_key)
        return stored


@pytest.fixture
def storage(database_engine: Engine, tmp_path: Path) -> Iterator[TrackingStorage]:
    storage = TrackingStorage(tmp_path / "storage")
    try:
        yield storage
    finally:
        # These tests intentionally commit, so remove only their generated keys.
        with Session(database_engine) as cleanup, cleanup.begin():
            ids = select(Document.id).where(Document.storage_key.in_(storage.keys))
            jobs = select(Job.id).where(Job.document_id.in_(ids))
            cleanup.execute(
                delete(JobPublication).where(JobPublication.job_id.in_(jobs))
            )
            cleanup.execute(delete(Registration).where(Registration.job_id.in_(jobs)))
            cleanup.execute(delete(Job).where(Job.document_id.in_(ids)))
            cleanup.execute(
                delete(Document).where(Document.storage_key.in_(storage.keys))
            )
        for key in storage.keys:
            try:
                LocalFileStorage.delete(storage, key)
            except FileNotFoundError:
                pass


def test_admission_is_visible_from_another_session(
    database_engine: Engine, storage: TrackingStorage
) -> None:
    content = b"Pulse checkpoint 4 integration document\n"
    with Session(database_engine) as session:
        result = DocumentService(storage, session).admit(
            content,
            request_id=uuid4(),
            original_filename="checkpoint-4-integration.txt",
            content_type="text/plain",
        )
    with Session(database_engine) as verify:
        assert verify.get(Registration, result.request_id).job_id == result.job_id
        document = verify.get(Document, result.document_id)
        job = verify.get(Job, result.job_id)
        assert document is not None and job is not None
        assert job.document_id == document.id and document.jobs == [job]
        assert job.publication is not None
        assert job.publication.published_at is None
        assert job.publication.attempt_count == 0
        assert job.status == JobStatus.PENDING and job.attempt_count == 0
        assert document.original_filename == "checkpoint-4-integration.txt"
        assert document.content_type == "text/plain"
        assert document.file_size_bytes == len(content)
        assert document.sha256 == hashlib.sha256(content).hexdigest()
        assert storage.read(document.storage_key) == content


def test_identical_admissions_create_distinct_records(
    database_engine: Engine, storage: TrackingStorage
) -> None:
    with Session(database_engine) as session:
        service = DocumentService(storage, session)
        first = service.admit(
            b"same",
            request_id=uuid4(),
            original_filename="same.txt",
            content_type="text/plain",
        )
        second = service.admit(
            b"same",
            request_id=uuid4(),
            original_filename="same.txt",
            content_type="text/plain",
        )
    assert first.document_id != second.document_id
    assert first.job_id != second.job_id
    assert len(set(storage.keys)) == 2
    with Session(database_engine) as verify:
        documents = verify.scalars(
            select(Document).where(Document.storage_key.in_(storage.keys))
        ).all()
        assert len(documents) == 2
        assert documents[0].sha256 == documents[1].sha256


@pytest.mark.parametrize("invalid_model", [Document, Job, JobPublication, Registration])
def test_failed_insert_rolls_back_admission_and_cleans_file(
    database_engine: Engine, storage: TrackingStorage, invalid_model
) -> None:
    ids = {}

    def invalidate_record(
        session: Session, flush_context: object, instances: object
    ) -> None:
        for model in session.new:
            ids[type(model)] = (
                model.request_id if isinstance(model, Registration) else model.id
            )
            if isinstance(model, invalid_model):
                if isinstance(model, Document):
                    model.file_size_bytes = -1
                elif isinstance(model, Registration):
                    model.request_fingerprint = "invalid"
                else:
                    model.attempt_count = -1

    with Session(database_engine) as session:
        event.listen(session, "before_flush", invalidate_record)
        with pytest.raises(IntegrityError, match=f"ck_{invalid_model.__tablename__}_"):
            DocumentService(storage, session).admit(
                b"rollback",
                request_id=uuid4(),
                original_filename="rollback.txt",
                content_type="text/plain",
            )
        assert not session.in_transaction()
    with Session(database_engine) as verify:
        for model in (Document, Job, JobPublication, Registration):
            assert verify.get(model, ids[model]) is None
    with pytest.raises(FileNotFoundError):
        storage.read(storage.keys[0])


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_precommit_failure_rolls_back_admission(
    database_engine: Engine,
    storage: TrackingStorage,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_fails: bool,
) -> None:
    error = SQLAlchemyError("simulated pre-commit failure")
    if cleanup_fails:
        monkeypatch.setattr(
            storage, "delete", MagicMock(side_effect=OSError("cleanup failed"))
        )
    with Session(database_engine) as session:
        event.listen(session, "after_flush_postexec", MagicMock(side_effect=error))
        with pytest.raises(SQLAlchemyError) as raised:
            DocumentService(storage, session).admit(
                b"rollback",
                request_id=uuid4(),
                original_filename="rollback.txt",
                content_type="text/plain",
            )
        assert raised.value is error
        assert not session.in_transaction()
    with Session(database_engine) as verify:
        assert (
            verify.scalar(
                select(func.count())
                .select_from(Document)
                .where(Document.storage_key == storage.keys[0])
            )
            == 0
        )
    if cleanup_fails:
        assert storage.read(storage.keys[0]) == b"rollback"
        assert "Storage cleanup failed" in error.__notes__[0]
    else:
        with pytest.raises(FileNotFoundError):
            storage.read(storage.keys[0])


@pytest.mark.parametrize(
    "content,filename,media_type",
    [
        (b"changed", "a", "text/plain"),
        (b"x", "b", "text/plain"),
        (b"x", "a", "text/html"),
    ],
)
def test_reuse_with_changed_inputs(
    database_engine: Engine,
    storage: TrackingStorage,
    content: bytes,
    filename: str,
    media_type: str,
) -> None:
    key = uuid4()
    with Session(database_engine) as session:
        service = DocumentService(storage, session)
        service.admit(
            b"x", request_id=key, original_filename="a", content_type="text/plain"
        )
        with pytest.raises(IdempotencyConflict) as raised:
            service.admit(
                content,
                request_id=key,
                original_filename=filename,
                content_type=media_type,
            )
        assert not raised.value.raced
        assert not session.in_transaction()
    assert len(storage.keys) == 1


@pytest.mark.parametrize("lost_commit_ack", [False, True])
def test_recovery_after_lost_response(
    database_engine: Engine, storage: TrackingStorage, lost_commit_ack: bool
) -> None:
    key = uuid4()

    def submit(session: Session) -> DocumentAdmission:
        return DocumentService(storage, session).admit(
            b"x", request_id=key, original_filename="a", content_type=""
        )

    def lose_write_ack(session: Session) -> None:
        # The preliminary read also commits, before any file exists.
        if storage.keys:
            raise SQLAlchemyError("lost acknowledgement")

    with Session(database_engine) as session:
        if lost_commit_ack:
            event.listen(session, "after_commit", lose_write_ack)
            with pytest.raises(SQLAlchemyError, match="lost acknowledgement"):
                submit(session)
        else:
            submit(session)  # The response never reaches the client.

    with Session(database_engine) as retry:
        result = DocumentService(storage, retry).admit(
            b"x",
            request_id=key,
            original_filename="a",
            content_type="application/octet-stream",
        )
        assert result.replayed and not result.raced
        assert not retry.in_transaction()
        original = get_registration(retry, key)
        assert result.request_id == key
        assert result.job_id == original.job_id
        assert result.document_id == original.document_id
    assert len(storage.keys) == 1
    assert storage.read(storage.keys[0]) == b"x"


@pytest.mark.parametrize("same_content", [True, False])
def test_concurrent_admission(
    database_engine: Engine, storage: TrackingStorage, same_content: bool
) -> None:
    key = uuid4()
    ready = Barrier(2, timeout=10)

    def synchronize_writes(session: Session, *args: object) -> None:
        # Reserve independent connections after both preliminary lookups miss.
        session.connection()
        ready.wait()

    def submit(content: bytes) -> DocumentAdmission | IdempotencyConflict:
        with Session(database_engine) as session:
            event.listen(session, "before_flush", synchronize_writes)
            try:
                outcome = DocumentService(storage, session).admit(
                    content,
                    request_id=key,
                    original_filename="a",
                    content_type="text/plain",
                )
            except IdempotencyConflict as conflict:
                outcome = conflict
            assert not session.in_transaction()
            with session.begin():
                assert get_registration(session, key) is not None
            return outcome

    inputs = [b"first", b"first" if same_content else b"second"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, inputs))
    assert sum(result.raced for result in results) == 1
    winner, loser = sorted(results, key=lambda result: result.raced)
    assert isinstance(winner, DocumentAdmission) and not winner.replayed
    assert winner.request_id == key
    if same_content:
        assert isinstance(loser, DocumentAdmission) and loser.replayed
        assert (loser.request_id, loser.document_id, loser.job_id) == (
            key,
            winner.document_id,
            winner.job_id,
        )
    else:
        assert isinstance(loser, IdempotencyConflict)

    assert len(set(storage.keys)) == 2
    with Session(database_engine) as verify:
        document = verify.scalars(
            select(Document).where(Document.storage_key.in_(storage.keys))
        ).one()
        job = verify.scalars(select(Job).where(Job.document_id == document.id)).one()
        assert document.id == winner.document_id
        assert job.id == winner.job_id
        assert verify.scalars(
            select(JobPublication).where(JobPublication.job_id == job.id)
        ).one()
        assert verify.get(Registration, key).job_id == job.id
        assert storage.read(document.storage_key) == inputs[results.index(winner)]
        (losing_key,) = set(storage.keys) - {document.storage_key}
        with pytest.raises(FileNotFoundError):
            storage.read(losing_key)


def test_unrelated_unique_violation_propagates(
    database_engine: Engine, storage: TrackingStorage
) -> None:
    with Session(database_engine) as session:
        service = DocumentService(storage, session)
        first = service.admit(
            b"original",
            request_id=uuid4(),
            original_filename="a",
            content_type="text/plain",
        )
        second_id = uuid4()

        def duplicate_document_id(session: Session, *args: object) -> None:
            for record in session.new:
                if isinstance(record, Document):
                    record.id = first.document_id

        event.listen(session, "before_flush", duplicate_document_id)
        with pytest.raises(IntegrityError) as raised:
            service.admit(
                b"other",
                request_id=second_id,
                original_filename="b",
                content_type="text/plain",
            )
        assert raised.value.orig.sqlstate == "23505"
        assert raised.value.orig.diag.constraint_name == "pk_documents"
        assert not session.in_transaction()
        assert get_registration(session, second_id) is None
    assert storage.read(storage.keys[0]) == b"original"
    with pytest.raises(FileNotFoundError):
        storage.read(storage.keys[1])


def test_storage_failure_outside_transaction(
    database_engine: Engine, storage: TrackingStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = uuid4()
    with Session(database_engine) as session:

        def fail_save(content: bytes) -> StoredDocument:
            assert not session.in_transaction()
            raise OSError("storage unavailable")

        monkeypatch.setattr(storage, "save", fail_save)
        with pytest.raises(OSError, match="storage unavailable"):
            DocumentService(storage, session).admit(
                b"x", request_id=key, original_filename="a", content_type="text/plain"
            )
        assert not session.in_transaction()
        assert not session.new
        assert get_registration(session, key) is None
