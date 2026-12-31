"""Job ownership and fenced writes. Each operation owns one short transaction."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import Row, Update, func, literal_column, select, update
from sqlalchemy.orm import Session

from api.models import Analysis, Job, JobStatus
from api.services.text_analysis import TextStatistics


@dataclass(frozen=True)
class JobClaim:
    job_id: UUID
    document_id: UUID
    attempt_count: int
    recovered: bool


def claim_job(session: Session, job_id: UUID, lease_seconds: int) -> JobClaim | None:
    """Return ownership only after the claim commits."""
    if lease_seconds <= 0:
        raise ValueError("Processing lease must be positive")

    row = _execute_claim_update(session, job_id, lease_seconds)
    if row is None:
        return None

    document_id, attempt_count, previous_status = row
    return JobClaim(
        job_id=job_id,
        document_id=document_id,
        attempt_count=attempt_count,
        recovered=previous_status == JobStatus.PROCESSING,
    )


def _execute_claim_update(
    session: Session, job_id: UUID, lease_seconds: int
) -> Row[tuple[UUID, int, str]] | None:
    """Atomically claim a pending job or take over an expired lease."""
    now = func.statement_timestamp()
    expired = (Job.status == JobStatus.PROCESSING) & (
        Job.started_at <= now - timedelta(seconds=lease_seconds)
    )
    # PostgreSQL 18 exposes OLD in RETURNING, including for legacy attempt zero.
    statement = (
        update(Job)
        .where(Job.id == job_id, (Job.status == JobStatus.PENDING) | expired)
        .values(
            status=JobStatus.PROCESSING,
            started_at=now,
            attempt_count=Job.attempt_count + 1,
        )
        .returning(Job.document_id, Job.attempt_count, literal_column("OLD.status"))
    )
    with session.begin():
        row = session.execute(statement).one_or_none()
    return row


def get_job_status(session: Session, job_id: UUID) -> JobStatus | None:
    """Read fresh state after a missed claim or lost ownership."""
    with session.begin():
        return session.scalar(select(Job.status).where(Job.id == job_id))


def _owned_job(claim: JobClaim) -> Update:
    # Expiry permits takeover. Only a committed takeover changes the token.
    return (
        update(Job)
        .where(
            Job.id == claim.job_id,
            Job.status == JobStatus.PROCESSING,
            Job.attempt_count == claim.attempt_count,
        )
        .returning(Job.id)
    )


def complete_job(session: Session, claim: JobClaim, results: TextStatistics) -> bool:
    """Commit the result and completion together, or discard a stale result."""
    statement = _owned_job(claim).values(
        status=JobStatus.COMPLETED, completed_at=func.statement_timestamp()
    )
    with session.begin():
        if session.scalar(statement) is None:
            return False
        session.add(Analysis(job_id=claim.job_id, results=results))
    return True


def fail_job(session: Session, claim: JobClaim, error_message: str) -> bool:
    """Record a confirmed processing failure only for the current attempt."""
    statement = _owned_job(claim).values(
        status=JobStatus.FAILED,
        failed_at=func.statement_timestamp(),
        error_message=error_message,
    )
    with session.begin():
        return session.scalar(statement) is not None
