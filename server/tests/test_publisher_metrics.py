from unittest.mock import MagicMock
from urllib.request import urlopen
from uuid import uuid4

import pytest
from prometheus_client import REGISTRY

from api.messaging import jobpublisher, metrics


def counts():
    return (
        REGISTRY.get_sample_value("pulse_publisher_messages_published_total"),
        REGISTRY.get_sample_value("pulse_publisher_publish_failures_total"),
    )


@pytest.mark.parametrize(
    "attempts, successes, failures",
    [([], 0, 0), ([None], 1, 0), ([RuntimeError("rejected"), None], 1, 1)],
)
def test_publish_attempts(attempts, successes, failures):
    session = MagicMock()
    session.execute.return_value.all.return_value = [
        (uuid4(), uuid4()) for _ in attempts
    ]
    channel = MagicMock()
    channel.basic_publish.side_effect = attempts
    published, failed = counts()

    jobpublisher.publish_batch(session, channel)

    assert counts() == (published + successes, failed + failures)


def test_confirmation_counted_even_if_database_update_fails():
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = [(uuid4(), uuid4())]
    session.execute.side_effect = [result, RuntimeError("update failed")]
    published, failed = counts()

    with pytest.raises(RuntimeError, match="update failed"):
        jobpublisher.publish_batch(session, MagicMock())

    assert counts() == (published + 1, failed)


def test_metrics_endpoint_and_cleanup():
    with metrics.metrics_server("127.0.0.1", 0) as server:
        with urlopen(
            f"http://127.0.0.1:{server.server_port}/metrics", timeout=2
        ) as response:
            assert response.status == 200
            body = response.read().decode()
        assert "pulse_publisher_messages_published_total " in body
        assert "pulse_publisher_publish_failures_total " in body
    assert server.socket.fileno() == -1


def test_metrics_close_on_connection_failure(monkeypatch):
    listener = MagicMock()
    monkeypatch.setattr(metrics, "metrics_server", listener)
    connect = MagicMock(side_effect=RuntimeError("broker unavailable"))
    monkeypatch.setattr(jobpublisher.pika, "BlockingConnection", connect)

    with pytest.raises(RuntimeError, match="broker unavailable"):
        jobpublisher.main()

    listener.assert_called_once_with(
        jobpublisher.config.PUBLISHER_METRICS_HOST,
        jobpublisher.config.PUBLISHER_METRICS_PORT,
    )
    listener.return_value.__exit__.assert_called_once()
