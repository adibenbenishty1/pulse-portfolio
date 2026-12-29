"""API counters and per-scrape outbox metrics."""

import logging

from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.monitoring.queries import get_outbox_backlog

logger = logging.getLogger(__name__)


FILES_SAVED = Counter(
    "pulse_api_files_saved_total", "Successful new document admissions."
)
REPLAYS = Counter(
    "pulse_api_idempotency_replays_total", "Successful replays of document uploads."
)
CONFLICTS = Counter(
    "pulse_api_idempotency_conflicts_total",
    "Request IDs reused with different upload inputs.",
)
RACES = Counter(
    "pulse_api_idempotency_races_total",
    "Concurrent uploads that lost a request ID race.",
)


def record_admission(*, replayed: bool, raced: bool) -> None:
    if replayed:
        REPLAYS.inc()
    else:
        FILES_SAVED.inc()
    if raced:
        RACES.inc()


def record_conflict(*, raced: bool) -> None:
    CONFLICTS.inc()
    if raced:
        RACES.inc()


def collect_outbox_metrics(session: Session) -> bytes:
    """Serialize a fresh snapshot, omitting unavailable data instead of reporting zero."""
    try:
        pending, age = get_outbox_backlog(session)
    except SQLAlchemyError:
        logger.exception("Could not collect outbox metrics")
        return b""

    registry = CollectorRegistry()
    Gauge(
        "pulse_outbox_pending_publications",
        "Publications awaiting broker confirmation.",
        registry=registry,
    ).set(pending)
    Gauge(
        "pulse_outbox_oldest_pending_age_seconds",
        "Age of the oldest pending publication, or zero for an empty outbox.",
        registry=registry,
    ).set(max(0, age or 0))
    return generate_latest(registry)
