"""Single-replica transactional outbox publisher."""

import json
import logging
from datetime import UTC, datetime

import pika
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.config import config
from api.db.session import SessionFactory
from api.messaging import metrics
from api.models import JobPublication

logger = logging.getLogger(__name__)


def publish_batch(
    session: Session, channel: pika.adapters.blocking_connection.BlockingChannel
) -> None:
    # Keep the database connection free while waiting for broker confirms.
    with session.begin():
        pending = session.execute(
            select(JobPublication.id, JobPublication.job_id)
            .where(JobPublication.published_at.is_(None))
            .order_by(JobPublication.created_at, JobPublication.id)
            .limit(config.PUBLISHER_BATCH_SIZE)
        ).all()

    for publication_id, job_id in pending:
        try:
            channel.basic_publish(
                exchange="",
                routing_key=config.RABBITMQ_QUEUE_NAME,
                body=json.dumps({"job_id": str(job_id)}).encode(),
                mandatory=True,
                properties=pika.BasicProperties(
                    content_type="application/json", delivery_mode=2
                ),
            )
        except Exception as error:
            metrics.PUBLISH_FAILURES.inc()
            logger.exception("Publication failed for job %s", job_id)
            published_at = None
            error_message = repr(error)
        else:
            metrics.MESSAGES_PUBLISHED.inc()
            published_at = datetime.now(UTC)
            error_message = None

        with session.begin():
            session.execute(
                update(JobPublication)
                .where(JobPublication.id == publication_id)
                .values(
                    attempt_count=JobPublication.attempt_count + 1,
                    published_at=published_at,
                    error_message=error_message,
                )
            )
        if not channel.is_open:
            raise RuntimeError("Publisher channel closed")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    with metrics.metrics_server(
        config.PUBLISHER_METRICS_HOST, config.PUBLISHER_METRICS_PORT
    ):
        run_publisher()


def run_publisher() -> None:
    connection = pika.BlockingConnection(
        pika.ConnectionParameters(
            host=config.RABBITMQ_HOST,
            port=int(config.RABBITMQ_PORT),
            virtual_host=config.RABBITMQ_VIRTUAL_HOST,
            credentials=pika.PlainCredentials(
                config.RABBITMQ_USERNAME, config.RABBITMQ_PASSWORD
            ),
        )
    )
    try:
        channel = connection.channel()
        channel.queue_declare(
            queue=config.RABBITMQ_QUEUE_NAME,
            durable=True,
            arguments={"x-queue-type": "quorum"},
        )
        channel.confirm_delivery()
        while True:
            with SessionFactory() as session:
                publish_batch(session, channel)
            connection.sleep(config.PUBLISHER_POLL_INTERVAL_SECONDS)
    finally:
        if connection.is_open:
            connection.close()


if __name__ == "__main__":
    main()
