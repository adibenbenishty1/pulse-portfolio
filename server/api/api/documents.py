"""Document upload and metadata endpoints."""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from api.api.schemas import DocumentResponse, DocumentUploadResponse
from api.api.utils import get_document_service, read_upload
from api.db.session import get_session
from api.models import Document
from api.monitoring.metrics import record_admission, record_conflict
from api.services.documents import DocumentService
from api.services.idempotency import IdempotencyConflict

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=DocumentUploadResponse,
    responses={
        400: {"description": "Empty file or filename"},
        409: {"description": "Request ID already used for a different upload"},
        413: {"description": "File exceeds the configured upload limit"},
        500: {"description": "Document upload failed"},
    },
)
def upload_document(
    request_id: Annotated[UUID, Header(alias="Idempotency-Key")],
    file: Annotated[UploadFile, File()],
    service: Annotated[DocumentService, Depends(get_document_service)],
) -> DocumentUploadResponse:
    """Validate an upload and delegate admission to DocumentService."""
    if not file.filename or not file.filename.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A nonempty filename is required",
        )
    try:
        content = read_upload(file)
        result = service.admit(
            content,
            request_id=request_id,
            original_filename=file.filename,
            content_type=file.content_type or "application/octet-stream",
        )
        record_admission(replayed=result.replayed, raced=result.raced)
        return DocumentUploadResponse.model_validate(result)
    except IdempotencyConflict as conflict:
        record_conflict(raced=conflict.raced)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(conflict)
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Document upload failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document upload failed",
        ) from None


@router.get(
    "/{document_id}",
    status_code=status.HTTP_200_OK,
    response_model=DocumentResponse,
    responses={
        404: {"description": "Document not found"},
        500: {"description": "Document retrieval failed"},
    },
)
def get_document(
    document_id: UUID,
    session: Annotated[Session, Depends(get_session)],
) -> DocumentResponse:
    """Return public document metadata without accessing stored bytes."""
    try:
        document = session.get(Document, document_id)
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
            )
        return DocumentResponse.model_validate(document)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Document retrieval failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document retrieval failed",
        ) from None
