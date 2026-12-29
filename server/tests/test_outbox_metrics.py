from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import create_engine, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.db.session import get_session
from api.models import JobPublication
from api.monitoring.metrics import collect_outbox_metrics


def snapshot(session):
    body = collect_outbox_metrics(session).decode()
    return {
        sample.name: sample.value
        for family in text_string_to_metric_families(body)
        if family.type == "gauge"
        for sample in family.samples
        if sample.name.startswith("pulse_outbox_")
    }


def test_outbox_metrics_follow_pending_rows():
    engine = create_engine("sqlite://")
    JobPublication.__table__.create(engine)
    with Session(engine) as session:
        empty = {
            "pulse_outbox_pending_publications": 0,
            "pulse_outbox_oldest_pending_age_seconds": 0,
        }
        assert snapshot(session) == empty
        now = datetime.now(UTC)
        for seconds, published in [(600, now), (120, None), (30, None)]:
            session.add(
                JobPublication(
                    job_id=uuid4(),
                    created_at=now - timedelta(seconds=seconds),
                    published_at=published,
                )
            )
        session.commit()
        values = snapshot(session)
        assert values["pulse_outbox_pending_publications"] == 2
        assert 119 <= values["pulse_outbox_oldest_pending_age_seconds"] <= 125
        session.execute(update(JobPublication).values(published_at=now))
        assert snapshot(session) == empty


def test_each_scrape_queries_once_and_returns_fresh_metrics(client):
    session = MagicMock()
    session.execute.return_value.one.side_effect = [(2, 60), (0, None)]
    client.app.dependency_overrides[get_session] = lambda: session

    for scrape, (count, age) in enumerate([(2, 60), (0, 0)], start=1):
        response = client.get("/health/metrics")
        assert response.status_code == 200
        assert session.execute.call_count == scrape
        assert "pulse_api_files_saved_total" in response.text
        for outcome in ("replays", "conflicts", "races"):
            assert f"pulse_api_idempotency_{outcome}_total " in response.text
        assert f"pulse_outbox_pending_publications {count}.0" in response.text
        assert f"pulse_outbox_oldest_pending_age_seconds {age}.0" in response.text


def test_failed_snapshot_preserves_api_metrics(client):
    session = MagicMock()
    session.execute.side_effect = SQLAlchemyError("offline")
    client.app.dependency_overrides[get_session] = lambda: session
    response = client.get("/health/metrics")
    assert response.status_code == 200
    assert "pulse_api_files_saved_total" in response.text
    assert "pulse_outbox_" not in response.text
