"""Entry point for the Pulse worker."""

import logging
import sys

import pika

from api.config import config
from api.worker.consumer import handle_message
from api.worker.metrics import metrics_server

logger = logging.getLogger(__name__)


def main() -> None:
    """Configure console logging and start the worker."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logger.info("Pulse worker starting")
    with metrics_server(config.WORKER_METRICS_HOST, config.WORKER_METRICS_PORT):
        connection = pika.BlockingConnection(
            pika.ConnectionParameters(
                host=config.RABBITMQ_HOST,
                port=int(config.RABBITMQ_PORT),
                virtual_host=config.RABBITMQ_VIRTUAL_HOST,
                credentials=pika.PlainCredentials(
                    config.RABBITMQ_USERNAME,
                    config.RABBITMQ_PASSWORD,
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

            channel.basic_qos(prefetch_count=1)

            channel.basic_consume(
                queue=config.RABBITMQ_QUEUE_NAME,
                on_message_callback=handle_message,
                auto_ack=False,
            )
            logger.info("Waiting for jobs. Press Ctrl+C to stop.")
            channel.start_consuming()
        finally:
            if connection.is_open:
                connection.close()


if __name__ == "__main__":
    main()
