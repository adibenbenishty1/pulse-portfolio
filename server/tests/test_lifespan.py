"""The API can start, register uploads and shut down without RabbitMQ."""

from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from api.main import create_app


def test_api_lifecycle_does_not_connect_to_rabbitmq(monkeypatch):
    connect = MagicMock(side_effect=ConnectionError("RabbitMQ unavailable"))
    monkeypatch.setattr("pika.BlockingConnection", connect)
    with TestClient(create_app()) as client:
        assert not hasattr(client.app.state, "publisher")
    connect.assert_not_called()
