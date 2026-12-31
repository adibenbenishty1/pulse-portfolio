"""Process one delivery and settle it only after the database outcome is known."""

import json
import logging
from enum import Enum, auto
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.config import config
from api.db.session import SessionFactory
from api.models import JobStatus
from api.services.documents import DocumentService
from api.services.job_processing import (
    claim_job,
    complete_job,
    fail_job,
    get_job_status,
)
from api.services.text_analysis import analyze_text
from api.storage import create_document_storage
from api.worker.metrics import JOBS_COMPLETED, JOBS_FAILED, MESSAGES_RECEIVED

logger = logging.getLogger(__name__)


class DeliveryAction(Enum):
    ACK = auto()
    REQUEUE = auto()
    REJECT = auto()


def _resolve_delivery_action(session: Session, job_id: UUID) -> DeliveryAction:
    """A competing worker may have finished since the conditional update."""
    status = get_job_status(session, job_id)
    if status is None:
        raise ValueError(f"Job {job_id} does not exist")
    if status in (JobStatus.COMPLETED, JobStatus.FAILED):
        return DeliveryAction.ACK
    return DeliveryAction.REQUEUE


def _process(session: Session, job_id: UUID) -> DeliveryAction:
    claim = claim_job(session, job_id, config.WORKER_PROCESSING_LEASE_SECONDS)
    if claim is None:
        return _resolve_delivery_action(session, job_id)

    documents = DocumentService(create_document_storage(config), session)
    try:
        content = documents.read(claim.document_id)
        result = analyze_text(content)
    except (FileNotFoundError, ValueError) as error:
        logger.exception("Processing job %s failed", job_id)
        if not fail_job(session, claim, repr(error)):
            return _resolve_delivery_action(session, job_id)
        JOBS_FAILED.inc()
        return DeliveryAction.REJECT

    if not complete_job(session, claim, result):
        return _resolve_delivery_action(session, job_id)
    JOBS_COMPLETED.inc()
    return DeliveryAction.ACK


def handle_message(channel, method, properties, body):
    MESSAGES_RECEIVED.inc()
    job_id = UUID(json.loads(body)["job_id"])
    try:
        with SessionFactory() as session:
            action = _process(session, job_id)
    except (SQLAlchemyError, OSError, BotoCoreError, ClientError):
        # Even a failed commit response can mean the transaction committed.
        # Redelivery resolves ownership with a fresh session.
        logger.exception("Uncertain outcome for job %s, returning delivery", job_id)
        action = DeliveryAction.REQUEUE

    # Transport failures must never be mistaken for processing failures.
    if action is DeliveryAction.ACK:
        channel.basic_ack(delivery_tag=method.delivery_tag)
    else:
        channel.basic_nack(
            delivery_tag=method.delivery_tag, requeue=action is DeliveryAction.REQUEUE
        )
