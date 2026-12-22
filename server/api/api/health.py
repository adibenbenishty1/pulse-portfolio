"""Health and metrics endpoints for the Pulse API."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.orm import Session

from api.db.session import get_session
from api.monitoring.metrics import collect_outbox_metrics

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live")
def live() -> dict[str, str]:
    """Confirm that the API can handle an HTTP request."""
    return {"status": "ok"}


@router.get("/metrics", include_in_schema=False)
def metrics(session: Annotated[Session, Depends(get_session)]) -> Response:
    """Expose API metrics and the current outbox snapshot."""
    body = generate_latest() + collect_outbox_metrics(session)
    return Response(body, headers={"Content-Type": CONTENT_TYPE_LATEST})
