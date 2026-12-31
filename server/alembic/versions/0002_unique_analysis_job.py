"""Enforce at most one analysis per job without changing existing rows."""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_unique_analysis_job"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # PostgreSQL aborts this migration if any existing job has multiple results.
    op.create_unique_constraint(op.f("uq_analyses_job_id"), "analyses", ["job_id"])


def downgrade() -> None:
    op.drop_constraint(op.f("uq_analyses_job_id"), "analyses", type_="unique")
