"""Read-only database queries."""

from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from api.models import JobPublication


# Metrics queries for job_publications
def get_outbox_backlog(session: Session) -> tuple[int, float | None]:
    """Return the pending count and oldest age in seconds, if any."""
    pending, age = session.execute(
        select(
            func.count(),
            extract("epoch", func.now())
            - extract("epoch", func.min(JobPublication.created_at)),
        ).where(JobPublication.published_at.is_(None))
    ).one()
    return pending, float(age) if age is not None else None
