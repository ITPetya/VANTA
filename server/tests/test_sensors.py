"""Tests for the sensor monitoring per measurement type. All data is artificial.

Pure tests need no database. Database tests need ``VANTA_TEST_DATABASE_URL`` (see
test_uploads.py) and use an empty throwaway database only.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.monitoring.sensors import (
    DEFAULT_EXPECTATIONS,
    SensorExpectation,
    SensorStatus,
    evaluate,
    load_expectations,
    message,
)
from server.tests.test_device_auth import Env
from server.tests.test_trends import USER_B, _get, db
from server.tests.test_uploads import env  # noqa: F401 - env is a fixture

NOW = datetime(2030, 3, 31, 12, 0, tzinfo=UTC)
GLUCOSE = SensorExpectation(
    key="blood_glucose", label="Blutzuckerwerte", types=["blood_glucose"], expected_hours=6
)
WHOOP_RECOVERY = SensorExpectation(
    key="whoop_recovery",
    label="WHOOP-Recovery-Werte",
    types=["recovery_score"],
    whoop=True,
    expected_hours=36,
)


def test_recent_value_is_online_and_old_value_is_offline() -> None:
    online = evaluate(GLUCOSE, {"Testgeraet": NOW - timedelta(hours=5)}, NOW, 30)
    offline = evaluate(GLUCOSE, {"Testgeraet": NOW - timedelta(hours=7)}, NOW, 30)
    assert [s.online for s in online] == [True]
    assert [s.online for s in offline] == [False]


def test_origins_are_separate_and_whoop_is_split_from_the_rest() -> None:
    newest = {"Uhr A": NOW - timedelta(hours=1), "Uhr B": NOW - timedelta(days=2), "whoop": NOW}
    result = evaluate(GLUCOSE, newest, NOW, 30)
    assert [(s.origin, s.online) for s in result] == [("Uhr A", True), ("Uhr B", False)]
    whoop = evaluate(WHOOP_RECOVERY, newest, NOW, 30)
    assert [(s.origin, s.online) for s in whoop] == [("whoop", True)]


def test_origin_silent_for_very_long_is_given_up() -> None:
    assert evaluate(GLUCOSE, {"Alte Uhr": NOW - timedelta(days=31)}, NOW, 30) == []


def test_message_is_understandable_german() -> None:
    sensor = SensorStatus("blood_glucose", "Blutzuckerwerte", "Sensor prüfen", "Uhr A", False,
                          NOW - timedelta(days=2, hours=3), 6)  # fmt: skip
    assert (
        message(sensor, NOW)
        == "Seit 2 Tagen keine Blutzuckerwerte, Sensor prüfen (Herkunft: Uhr A)."
    )
    recent = SensorStatus("blood_glucose", "Blutzuckerwerte", "Sensor prüfen", "whoop", False,
                          NOW - timedelta(hours=7), 6)  # fmt: skip
    assert message(recent, NOW) == "Seit 7 Stunden keine Blutzuckerwerte, Sensor prüfen."


def test_defaults_match_the_template() -> None:
    template = Path(__file__).parents[2] / "config.example" / "sensors.json"
    assert load_expectations(template) == list(DEFAULT_EXPECTATIONS)
    assert load_expectations(None) == list(DEFAULT_EXPECTATIONS)


def test_config_rejects_unknown_fields_and_bad_values(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SensorExpectation(key="x", label="X", types=["a"], expected_hours=6, extra=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        SensorExpectation(key="x", label="X", types=["a"], expected_hours=0)
    with pytest.raises(ValidationError):
        SensorExpectation(key="X Y", label="X", types=["a"], expected_hours=6)
    entry = {"key": "x", "label": "X", "types": ["a"], "expected_hours": 6}
    duplicate = tmp_path / "dup.json"
    duplicate.write_text(json.dumps({"sensors": [entry, entry]}), encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        load_expectations(duplicate)


# Database tests.


def _put(env: Env, user_id: int, metric: str, time: datetime, origin: str = "Testgeraet") -> None:
    env.sql(
        "INSERT INTO data_sources (user_id, source_key, expected_interval_seconds, sensitivity)"
        f" VALUES ({user_id}, 'seed', 3600, 3) ON CONFLICT DO NOTHING"
    )
    env.sql(
        "INSERT INTO measurements (user_id, source_id, metric_type, origin, time, value, unit,"
        f" sensitivity) SELECT {user_id}, id, '{metric}', '{origin}', '{time.isoformat()}',"
        f" 100, 'x', 3 FROM data_sources WHERE user_id = {user_id} AND source_key = 'seed'"
    )


def _check(env: Env, now: datetime = NOW, user_id: int = 1) -> tuple[int, int, int]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from server.api.uploads import get_upload_encryptor
    from server.config import get_settings
    from server.monitoring.sensors import run_sensor_check

    encryptor = env.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]

    async def go() -> tuple[int, int, int]:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            result = await run_sensor_check(
                async_sessionmaker(engine, expire_on_commit=False),
                encryptor,
                get_settings(),
                user_id=user_id,
                expectations=[GLUCOSE],
                now=now,
            )
            return result.checked, result.created, result.resolved
        finally:
            await engine.dispose()

    return asyncio.run(go())


@db
def test_outage_is_detected_once_and_stored_encrypted(env: Env) -> None:
    _put(env, 1, "blood_glucose", NOW - timedelta(days=2))
    assert _check(env) == (1, 1, 0)
    assert _check(env) == (1, 0, 0)  # repeated run: no second finding
    assert _check(env, NOW + timedelta(hours=3)) == (1, 0, 0)
    assert env.sql("SELECT kind, metric, origin, resolved_at FROM insights") == [
        ("sensor_missing", "blood_glucose", "Testgeraet", None)
    ]
    content = env.sql("SELECT content FROM insights")[0][0]
    assert isinstance(content, memoryview | bytes)
    assert b"Blutzucker" not in bytes(content)
    row = env.sql("SELECT last_success_at IS NOT NULL FROM data_sources WHERE source_key='sensors'")
    assert row == [(True,)]


@db
def test_never_delivered_type_creates_nothing(env: Env) -> None:
    _put(env, 1, "heart_rate", NOW - timedelta(days=5))  # other type only
    assert _check(env) == (0, 0, 0)
    assert env.sql("SELECT count(*) FROM insights") == [(0,)]


@db
def test_returning_values_close_the_finding_and_new_outage_opens_a_new_one(env: Env) -> None:
    _put(env, 1, "blood_glucose", NOW - timedelta(days=2))
    assert _check(env) == (1, 1, 0)
    _put(env, 1, "blood_glucose", NOW - timedelta(minutes=10))
    assert _check(env) == (1, 0, 1)
    assert env.sql("SELECT resolved_at IS NOT NULL FROM insights") == [(True,)]
    assert _check(env) == (1, 0, 0)  # online and closed: nothing more
    assert _check(env, NOW + timedelta(days=1)) == (1, 1, 0)  # silent again: new finding
    assert env.sql("SELECT count(*) FROM insights") == [(2,)]


@db
def test_users_are_separated(env: Env) -> None:
    env.sql(USER_B)
    _put(env, 2, "blood_glucose", NOW - timedelta(days=2))
    assert _check(env, user_id=1) == (0, 0, 0)  # user 1 never delivered
    assert env.sql("SELECT count(*) FROM insights") == [(0,)]
    assert _check(env, user_id=2) == (1, 1, 0)
    assert env.sql("SELECT user_id FROM insights") == [(2,)]


@db
def test_status_and_insight_endpoints(env: Env) -> None:
    device = env.register()
    _put(env, 1, "blood_glucose", NOW - timedelta(days=2))
    _check(env)
    items = _get(env, device, "/v1/insights").json()["insights"]
    assert [i["kind"] for i in items] == ["sensor_missing"]
    assert items[0]["text"].startswith("Seit 2 Tagen keine Blutzuckerwerte")
    assert items[0]["resolved_at"] is None
