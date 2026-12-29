"""Request persistence within caller-owned transactions."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.models import Job, Registration


@dataclass(frozen=True)
class RegistrationDetails:
    request_id: UUID
    document_id: UUID
    job_id: UUID
    request_fingerprint: str


def get_registration(session: Session, request_id: UUID) -> RegistrationDetails | None:
    statement = (
        select(
            Registration.request_id,
            Job.document_id,
            Registration.job_id,
            Registration.request_fingerprint,
        )
        .join(Registration.job)
        .where(Registration.request_id == request_id)
    )
    row = session.execute(statement).one_or_none()
    return RegistrationDetails(*row) if row is not None else None


def add_registration(
    session: Session, *, request_id: UUID, job: Job, request_fingerprint: str
) -> None:
    session.add(
        Registration(
            request_id=request_id, job=job, request_fingerprint=request_fingerprint
        )
    )


def is_registration_collision(error: IntegrityError) -> bool:
    """Only a duplicate request ID can be recovered as a replay."""
    original = error.orig
    return (
        getattr(original, "sqlstate", None) == "23505"
        and getattr(getattr(original, "diag", None), "constraint_name", None)
        == "pk_registrations"
    )
