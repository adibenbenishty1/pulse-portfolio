"""Read committed request identifiers without accessing document storage."""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from api.api.schemas import DocumentUploadResponse
from api.db.registrations import get_registration
from api.db.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/requests", tags=["requests"])


@router.get(
    "/{request_id}",
    response_model=DocumentUploadResponse,
    responses={
        404: {"description": "Request not found"},
        500: {"description": "Request retrieval failed"},
    },
)
def get_request(
    request_id: UUID, session: Annotated[Session, Depends(get_session)]
) -> DocumentUploadResponse:
    """Recover the identifiers returned by a successful document upload."""
    try:
        registration = get_registration(session, request_id)
        if registration is not None:
            return DocumentUploadResponse.model_validate(registration)
    except Exception:
        logger.exception("Request retrieval failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Request retrieval failed",
        ) from None
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Request not found"
    )
