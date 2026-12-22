"""Background metrics HTTP server owned by the publisher lifecycle."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from wsgiref.simple_server import WSGIServer

from prometheus_client import Counter, start_http_server

logger = logging.getLogger(__name__)

MESSAGES_PUBLISHED = Counter(
    "pulse_publisher_messages_published_total",
    "Publication attempts confirmed by RabbitMQ.",
)
PUBLISH_FAILURES = Counter(
    "pulse_publisher_publish_failures_total",
    "Publication attempts that raised an exception.",
)


@contextmanager
def metrics_server(host: str, port: int) -> Iterator[WSGIServer]:
    """Serve the default registry, then release the listener and server thread."""
    server, thread = start_http_server(port, addr=host)
    try:
        logger.info("Publisher metrics listening on %s:%s", host, server.server_port)
        yield server
    finally:
        try:
            server.shutdown()
        finally:
            server.server_close()
            thread.join()
