"""Document admission with a shared database transaction and file compensation."""

import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.db.registrations import (
    RegistrationDetails,
    add_registration,
    get_registration,
    is_registration_collision,
)
from api.models import Document, Job, JobPublication
from api.services.idempotency import request_fingerprint, verify_fingerprint
from api.storage import DocumentStorage, StoredDocument

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentAdmission:
    request_id: UUID
    document_id: UUID
    job_id: UUID
    replayed: bool = False
    raced: bool = False


class DocumentService:
    """Admit documents using an idle session that the caller owns and closes.

    New admissions commit all four records together after storage succeeds.
    Do not share the session concurrently or pass a session with unrelated work.
    """

    def __init__(self, storage: DocumentStorage, session: Session) -> None:
        self._storage = storage
        self._session = session

    def read(self, document_id: UUID) -> bytes:
        """Read the stored bytes for an existing document."""
        with self._session.begin():
            document = self._session.get(Document, document_id)
            if document is None:
                raise ValueError(f"Document {document_id} does not exist")
            storage_key = document.storage_key
        return self._storage.read(storage_key)

    def admit(
        self,
        content: bytes,
        *,
        request_id: UUID,
        original_filename: str,
        content_type: str,
    ) -> DocumentAdmission:
        if self._session.in_transaction():
            raise ValueError("Document admission requires an idle session")
        if (
            not isinstance(request_id, UUID)
            or not content
            or not original_filename.strip()
        ):
            raise ValueError("A request UUID, content and filename are required")

        content_type = content_type or "application/octet-stream"
        fingerprint = request_fingerprint(
            content, original_filename=original_filename, content_type=content_type
        )
        existing = self._lookup(request_id)
        if existing is not None:
            return self._replay(existing, fingerprint, raced=False)

        stored = self._storage.save(content)
        try:
            return self._persist(
                stored, request_id, original_filename, content_type, fingerprint
            )
        except IntegrityError as error:
            if not is_registration_collision(error):
                raise
            winner = self._lookup(request_id)
            if winner is None:
                raise
            return self._replay(winner, fingerprint, raced=True)

    def _lookup(self, request_id: UUID) -> RegistrationDetails | None:
        with self._session.begin():
            return get_registration(self._session, request_id)

    @staticmethod
    def _replay(
        existing: RegistrationDetails, fingerprint: str, *, raced: bool
    ) -> DocumentAdmission:
        verify_fingerprint(fingerprint, existing.request_fingerprint, raced=raced)
        return DocumentAdmission(
            request_id=existing.request_id,
            document_id=existing.document_id,
            job_id=existing.job_id,
            replayed=True,
            raced=raced,
        )

    def _persist(
        self,
        stored: StoredDocument,
        request_id: UUID,
        original_filename: str,
        content_type: str,
        fingerprint: str,
    ) -> DocumentAdmission:
        committing = False
        try:
            with self._session.begin():
                document = Document(
                    id=uuid4(),
                    original_filename=original_filename,
                    storage_key=stored.storage_key,
                    content_type=content_type,
                    file_size_bytes=stored.size_bytes,
                    sha256=stored.sha256,
                )
                job = Job(id=uuid4(), document=document)
                publication = JobPublication(id=uuid4(), job=job)
                self._session.add_all([document, job, publication])
                add_registration(
                    self._session,
                    request_id=request_id,
                    job=job,
                    request_fingerprint=fingerprint,
                )
                self._session.flush()
                result = DocumentAdmission(
                    request_id=request_id, document_id=document.id, job_id=job.id
                )
                committing = True
        except Exception as error:
            # Immediate constraints fire during flush. Once COMMIT starts, a lost
            # acknowledgement can leave a durable row referring to this file.
            if not committing:
                self._compensate(stored.storage_key, error)
            raise
        return result

    def _compensate(self, storage_key: str, error: Exception) -> None:
        try:
            self._storage.delete(storage_key)
        except Exception:
            error.add_note(
                f"Storage cleanup failed for {storage_key}; see application logs"
            )
            logger.exception(
                "Document admission cleanup failed for key %s", storage_key
            )
