"""Tests for the upload endpoints (health samples and feedback).

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. All data is artificial.
"""

import json
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.api.main import create_app
from server.api.uploads import get_processor, get_upload_encryptor
from server.config import get_settings
from server.crypto import Encryptor, FileKeyProvider, generate_key_line
from server.db.session import get_session
from server.ingest.uploads import DailyEntry, HealthEntry
from server.processing.handlers import process_pending
from server.tests.db_reset import reset_public_schema
from server.tests.test_device_auth import Env

TEST_URL = os.environ.get("VANTA_TEST_DATABASE_URL") or None


def _entry(**changes: Any) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0)
    entry = {
        "id": str(uuid.uuid4()),
        "metric": "heartRate",
        "value": 62,
        "start": (now - timedelta(minutes=5)).isoformat(),
        "end": now.isoformat(),
    }
    return {**entry, **changes}


def _feedback(**changes: Any) -> dict[str, Any]:
    entry = {
        "id": str(uuid.uuid4()),
        "notification_id": "test-notification-1",
        "event": "opened",
        "event_date": datetime.now(UTC).isoformat(),
        "seconds_to_open": 12.5,
    }
    return {**entry, **changes}


# Schema tests need no database.
@pytest.mark.parametrize(
    "changes",
    [
        {"value": 19},
        {"value": 251},
        {"metric": "restingHeartRate", "value": 300},
        {"metric": "bodyMass", "value": 5},
        {"metric": "hrv", "value": 0},
        {"metric": "steps", "value": -1},
        {"metric": "sleep", "value": 6},
        {"metric": "sleep", "value": 2.5},
        {"metric": "unknown"},
        {"metric": "bloodGlucose", "value": 5},
        {"metric": "oxygenSaturation", "value": 101},
        {"metric": "bodyFatPercentage", "value": 0},
        {"metric": "activeEnergy", "value": 20_001},
        {"metric": "workout", "value": 1.5},
        {"metric": "workout", "value": 37, "end": "same-as-start"},
        {"energy_kcal": 100},  # only allowed for workout
        {"metric": "workout", "value": 37, "energy_kcal": -1},
        {"source": ""},
        {"source": "x" * 101},
        {"value": float("nan")},
        {"id": "not-a-uuid"},
        {"start": "2026-01-01T10:00:00"},  # no time zone
        {"start": "1980-01-01T00:00:00+00:00", "end": "1980-01-01T00:01:00+00:00"},
        {"extra": 1},
    ],
)
def test_health_entry_schema_rejects(changes: dict[str, Any]) -> None:
    entry = _entry(**changes)
    if entry["end"] == "same-as-start":
        entry["end"] = entry["start"]
    with pytest.raises(ValueError):
        HealthEntry.model_validate(entry)


def test_health_entry_accepts_new_types_and_source() -> None:
    for changes in (
        {"metric": "bloodGlucose", "value": 95, "source": "Dexcom G7"},
        {"metric": "bodyFatPercentage", "value": 18.5, "source": "Waage"},
        {"metric": "leanBodyMass", "value": 60},
        {"metric": "bmi", "value": 23.4},
        {"metric": "respiratoryRate", "value": 14},
        {"metric": "oxygenSaturation", "value": 97},
        {"metric": "activeEnergy", "value": 450},
        {"metric": "workout", "value": 37, "energy_kcal": 300, "source": "WHOOP"},
    ):
        HealthEntry.model_validate(_entry(**changes))


def test_health_entry_rejects_end_before_start_and_future() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValueError):
        HealthEntry.model_validate(
            _entry(start=now.isoformat(), end=(now - timedelta(minutes=1)).isoformat())
        )
    with pytest.raises(ValueError):
        HealthEntry.model_validate(
            _entry(
                start=(now + timedelta(days=3)).isoformat(),
                end=(now + timedelta(days=3, minutes=1)).isoformat(),
            )
        )


def _daily(**changes: Any) -> dict[str, Any]:
    entry = {
        "id": str(uuid.uuid4()),
        "metric": "bodyMass",
        "stat": "avg",
        "day": (datetime.now(UTC).date() - timedelta(days=30)).isoformat(),
        "value": 70.5,
    }
    return {**entry, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"stat": "sum"},  # not allowed for body mass
        {"metric": "steps", "stat": "avg", "value": 100},
        {"metric": "sleepDuration", "stat": "avg", "value": 100},
        {"metric": "bloodGlucose", "stat": "sum", "value": 90},
        {"value": 19},
        {"metric": "bloodGlucose", "stat": "min", "value": 5},
        {"metric": "steps", "stat": "sum", "value": -1},
        {"metric": "sleepDuration", "stat": "sum", "value": 24 * 3600 + 1},
        {"metric": "workout"},  # no daily metric
        {"metric": "heartRate"},
        {"day": "2999-01-01"},
        {"day": "1900-01-01"},
        {"day": "not-a-date"},
        {"source": ""},
        {"source": "x" * 101},
        {"value": float("nan")},
        {"id": "not-a-uuid"},
        {"extra": 1},
    ],
)
def test_daily_entry_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        DailyEntry.model_validate(_daily(**changes))


def test_daily_entry_accepts_all_metrics() -> None:
    for changes in (
        {},
        {"metric": "bodyFatPercentage", "value": 20},
        {"metric": "restingHeartRate", "value": 55},
        {"metric": "hrv", "value": 45},
        {"metric": "respiratoryRate", "value": 14},
        {"metric": "oxygenSaturation", "value": 97},
        {"metric": "steps", "stat": "sum", "value": 8000},
        {"metric": "activeEnergy", "stat": "sum", "value": 500},
        {"metric": "sleepDuration", "stat": "sum", "value": 7 * 3600},
        {"metric": "bloodGlucose", "value": 95, "source": "Test Sensor"},
        {"metric": "bloodGlucose", "stat": "min", "value": 70},
        {"metric": "bloodGlucose", "stat": "max", "value": 140},
    ):
        DailyEntry.model_validate(_daily(**changes))


db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    assert TEST_URL is not None
    url = make_url(TEST_URL)
    sync_url = TEST_URL.replace("+asyncpg", "+psycopg")
    engine = create_engine(sync_url)
    reset_public_schema(engine)
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "-c", "server/db/alembic.ini", "upgrade", "head"],
        check=True,
        env={
            **os.environ,
            "POSTGRES_HOST": url.host or "localhost",
            "POSTGRES_PORT": str(url.port or 5432),
            "POSTGRES_DB": url.database or "postgres",
            "POSTGRES_USER": url.username or "postgres",
            "POSTGRES_PASSWORD": url.password or "x",
        },
    )
    with engine.begin() as c:
        c.execute(text("INSERT INTO users (display_name) VALUES ('Testnutzer A')"))
    engine.dispose()

    os.environ.setdefault("POSTGRES_PASSWORD", "unused-test-value")
    get_settings.cache_clear()
    paths = {}
    for level in (2, 3):
        paths[level] = tmp_path / f"level{level}.key"
        paths[level].write_text(generate_key_line() + "\n", encoding="utf-8")
    encryptor = Encryptor(FileKeyProvider(paths))  # type: ignore[arg-type]

    async_engine = create_async_engine(TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool)
    factory = async_sessionmaker(async_engine, expire_on_commit=False)

    async def session_override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    async def processor_override() -> Any:
        async def run(user_id: int) -> None:
            await process_pending(factory, encryptor, user_id=user_id)

        return run

    app = create_app()
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_upload_encryptor] = lambda: encryptor
    app.dependency_overrides[get_processor] = processor_override
    yield Env(TestClient(app), sync_url)
    get_settings.cache_clear()


def post(env: Env, device_id: int, path: str, payload: dict[str, Any] | bytes) -> Any:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = env.signed(device_id, method="POST", path=path, body=body)
    headers["Content-Type"] = "application/json"
    return env.client.post(path, content=body, headers=headers)


@db
def test_upload_requires_signature(env: Env) -> None:
    response = env.client.post("/v1/health/samples", json={"entries": [_entry()]})
    assert response.status_code == 401
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    assert env.client.post("/v1/feedback", json={"entries": [_feedback()]}).status_code == 401


@db
def test_health_upload_stores_encrypted_then_processes(env: Env) -> None:
    device = env.register()
    entries = [
        _entry(),
        _entry(metric="hrv", value=48.5),
        _entry(metric="bodyMass", value=70),
        _entry(metric="steps", value=120),
        _entry(metric="restingHeartRate", value=55),
        _entry(metric="sleep", value=4),
    ]
    response = post(env, device, "/v1/health/samples", {"entries": entries})
    assert response.status_code == 200, response.text
    assert response.json()["accepted_ids"] == [e["id"] for e in entries]

    # Raw data: level 3 and encrypted (plain JSON would contain the metric name).
    rows = env.sql("SELECT sensitivity, payload FROM raw_items")
    assert len(rows) == 6
    assert all(r[0] == 3 and b"heartRate" not in bytes(r[1]) for r in rows)  # type: ignore[call-overload]
    assert env.sql("SELECT status, count(*) FROM queue_jobs GROUP BY status") == [("done", 6)]
    metrics = env.sql("SELECT metric_type, unit, sensitivity FROM measurements ORDER BY 1")
    assert [m[0] for m in metrics] == [
        "body_mass",
        "heart_rate",
        "hrv",
        "resting_heart_rate",
        "sleep_deep",
        "steps",
    ]
    assert all(m[2] == 3 for m in metrics)
    sleep = env.sql("SELECT value, unit FROM measurements WHERE metric_type = 'sleep_deep'")
    assert sleep == [(300.0, "s")]


@db
def test_sources_and_new_types_are_stored_per_value(env: Env) -> None:
    device = env.register()
    start = (datetime.now(UTC) - timedelta(minutes=10)).replace(microsecond=0)
    base = {"start": start.isoformat(), "end": (start + timedelta(minutes=5)).isoformat()}
    entries = [
        _entry(metric="heartRate", value=60, source="Source A", **base),
        _entry(metric="heartRate", value=61, source="Source B", **base),
        _entry(metric="heartRate", value=62, **base),
        _entry(metric="bloodGlucose", value=95, source="Source C", **base),
        _entry(metric="workout", value=37, energy_kcal=300, source="Source A", **base),
    ]
    response = post(env, device, "/v1/health/samples", {"entries": entries})
    assert response.status_code == 200, response.text
    rows = env.sql("SELECT metric_type, origin, value FROM measurements ORDER BY 1, 2")
    assert rows == [
        ("blood_glucose", "Source C", 95.0),
        ("heart_rate", "Source A", 60.0),
        ("heart_rate", "Source B", 61.0),
        ("heart_rate", "unknown", 62.0),
        ("workout_37", "Source A", 300.0),  # duration in seconds (5 minutes)
        ("workout_energy_37", "Source A", 300.0),  # kcal
    ]


@db
def test_daily_upload_is_stored_apart_and_idempotent(env: Env) -> None:
    device = env.register()
    day = (datetime.now(UTC).date() - timedelta(days=40)).isoformat()
    entries = [
        _daily(day=day, source="Source A"),
        _daily(day=day, source="Source B", value=71),
        _daily(day=day, metric="bloodGlucose", stat="avg", value=100),
        _daily(day=day, metric="bloodGlucose", stat="min", value=70),
        _daily(day=day, metric="bloodGlucose", stat="max", value=150),
        _daily(day=day, metric="steps", stat="sum", value=9000),
    ]
    first = post(env, device, "/v1/health/daily", {"entries": entries})
    assert first.status_code == 200, first.text
    assert first.json()["accepted_ids"] == [e["id"] for e in entries]
    again = post(env, device, "/v1/health/daily", {"entries": entries})
    assert again.status_code == 200
    # Same day, type and source with a new ID: the key keeps the first value.
    other_id = post(
        env, device, "/v1/health/daily", {"entries": [_daily(day=day, source="Source A", value=99)]}
    )
    assert other_id.status_code == 200
    rows = env.sql("SELECT metric_type, origin, value, time FROM measurements ORDER BY 1, 2")
    assert [r[:3] for r in rows] == [
        ("daily_blood_glucose_max", "unknown", 150.0),
        ("daily_blood_glucose_mean", "unknown", 100.0),
        ("daily_blood_glucose_min", "unknown", 70.0),
        ("daily_body_mass", "Source A", 70.5),
        ("daily_body_mass", "Source B", 71.0),
        ("daily_steps", "unknown", 9000.0),
    ]
    assert all(r[3].date().isoformat() == day and r[3].hour == 0 for r in rows)  # type: ignore[attr-defined]
    raw = env.sql("SELECT sensitivity, payload FROM raw_items")
    assert all(r[0] == 3 and b"bodyMass" not in bytes(r[1]) for r in raw)  # type: ignore[call-overload]


@db
def test_repeated_upload_is_harmless_and_reports_success(env: Env) -> None:
    device = env.register()
    entries = [_entry(), _entry(metric="steps", value=10)]
    first = post(env, device, "/v1/health/samples", {"entries": entries})
    second = post(env, device, "/v1/health/samples", {"entries": entries})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert env.sql("SELECT count(*) FROM queue_jobs") == [(2,)]
    assert env.sql("SELECT count(*) FROM measurements") == [(2,)]


@db
def test_same_id_with_other_content_does_not_overwrite(env: Env) -> None:
    device = env.register()
    entry = _entry()
    post(env, device, "/v1/health/samples", {"entries": [entry]})
    again = post(env, device, "/v1/health/samples", {"entries": [{**entry, "value": 99}]})
    assert again.status_code == 200
    assert env.sql("SELECT value FROM measurements") == [(62.0,)]


@db
def test_upload_reports_to_self_monitoring(env: Env) -> None:
    device = env.register()
    post(env, device, "/v1/health/samples", {"entries": [_entry()]})
    post(env, device, "/v1/feedback", {"entries": [_feedback()]})
    rows = env.sql(
        "SELECT source_key, sensitivity, last_success_at IS NOT NULL FROM data_sources"
        " ORDER BY source_key"
    )
    assert rows == [("app_feedback", 2, True), ("healthkit", 3, True)]


@db
def test_feedback_upload_is_idempotent_and_processed(env: Env) -> None:
    device = env.register()
    entries = [
        _feedback(event="delivered", seconds_to_open=None),
        _feedback(),
        _feedback(event="dismissed", seconds_to_open=None),
    ]
    for _ in range(2):
        response = post(env, device, "/v1/feedback", {"entries": entries})
        assert response.status_code == 200, response.text
        assert response.json()["accepted_ids"] == [e["id"] for e in entries]
    assert env.sql("SELECT count(*) FROM raw_items") == [(3,)]
    assert env.sql("SELECT reaction, seconds_to_open FROM feedback ORDER BY reaction") == [
        ("delivered", None),
        ("dismissed", None),
        ("opened", 12.5),
    ]
    # Level 2: encrypted as well.
    assert env.sql("SELECT DISTINCT sensitivity FROM raw_items") == [(2,)]


@db
@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/health/samples", {"entries": []}),
        ("/v1/health/samples", {}),
        ("/v1/health/samples", {"entries": [_entry(value=300)]}),
        ("/v1/health/samples", {"entries": [_entry(extra="x")]}),
        ("/v1/health/samples", {"entries": [_entry()], "extra": 1}),
        ("/v1/health/samples", {"entries": [_entry() for _ in range(501)]}),
        ("/v1/feedback", {"entries": [_feedback(event="liked")]}),
        ("/v1/feedback", {"entries": [_feedback(notification_id="x" * 101)]}),
        ("/v1/feedback", {"entries": [_feedback(event="dismissed", seconds_to_open=1)]}),
        ("/v1/feedback", {"entries": [_feedback(seconds_to_open=-1)]}),
        ("/v1/feedback", {"entries": [_feedback(extra=True)]}),
        ("/v1/feedback", {"entries": [_feedback(), {"id": "broken"}]}),
        ("/v1/health/daily", {"entries": [_daily(stat="sum")]}),
        ("/v1/health/daily", {"entries": [_daily(), _daily(extra=1)]}),
        ("/v1/health/daily", {"entries": []}),
    ],
)
def test_invalid_uploads_are_rejected_and_store_nothing(
    env: Env, path: str, payload: dict[str, Any]
) -> None:
    device = env.register()
    response = post(env, device, path, payload)
    assert response.status_code == 422
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    assert env.sql("SELECT count(*) FROM data_sources") == [(0,)]


@db
def test_batch_of_maximum_size_is_accepted(env: Env) -> None:
    device = env.register()
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    entries = [
        _entry(
            start=(base + timedelta(seconds=i)).isoformat(),
            end=(base + timedelta(seconds=i + 1)).isoformat(),
        )
        for i in range(500)
    ]
    response = post(env, device, "/v1/health/samples", {"entries": entries})
    assert response.status_code == 200, response.text
    assert len(response.json()["accepted_ids"]) == 500
    assert env.sql("SELECT count(*) FROM measurements") == [(500,)]


@db
def test_failing_job_goes_to_retry_not_lost(env: Env) -> None:
    device = env.register()
    post(env, device, "/v1/health/samples", {"entries": [_entry()]})
    # Break the stored payload: processing must fail, the raw item must remain.
    env.sql("DELETE FROM measurements")
    env.sql("UPDATE raw_items SET payload = '\\x00'::bytea")
    env.sql("UPDATE queue_jobs SET status = 'pending', run_after = now()")

    async def run() -> None:
        assert TEST_URL is not None
        engine = create_async_engine(TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool)
        try:
            from server.crypto import FileKeyProvider as Provider

            encryptor = Encryptor(Provider({}))
            await process_pending(
                async_sessionmaker(engine, expire_on_commit=False), encryptor, user_id=1
            )
        finally:
            await engine.dispose()

    import asyncio

    asyncio.run(run())
    assert env.sql("SELECT status, attempts FROM queue_jobs") == [("pending", 1)]
    assert env.sql("SELECT count(*) FROM raw_items") == [(1,)]
    assert env.sql("SELECT count(*) FROM job_failures") == [(1,)]


@db
def test_app_status_needs_signature(env: Env) -> None:
    assert env.client.get("/v1/status").status_code == 401
    assert env.rejections() == ["bad_device_header"]


@db
def test_app_status_shows_only_own_users_sources(env: Env) -> None:
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    env.sql(
        "INSERT INTO data_sources (user_id, source_key, expected_interval_seconds, sensitivity,"
        " last_success_at, last_error) VALUES "
        "(1, 'own_source', 3600, 1, now(), 'internal error text'),"
        "(2, 'foreign_source', 3600, 1, NULL, NULL)"
    )
    device_id = env.register()
    response = env.client.get("/v1/status", headers=env.signed(device_id, path="/v1/status"))
    assert response.status_code == 200
    body = response.json()
    assert [s["source_key"] for s in body["sources"]] == ["own_source"]
    assert body["sources"][0]["online"] is True
    assert body["server"] == "ok"
    assert "internal error text" not in response.text
    assert "foreign_source" not in response.text
