"""Import every model so Alembic can discover the complete metadata."""

from api.models.analysis import Analysis
from api.models.document import Document
from api.models.job import Job, JobStatus
from api.models.job_publication import JobPublication

__all__ = ["Document", "JobStatus", "Job", "JobPublication", "Analysis"]
