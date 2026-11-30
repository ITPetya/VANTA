"""Tests for the WHOOP connector. All names, IDs and values are artificial.

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. HTTP is replaced by ``httpx.MockTransport``.
"""

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.config import Settings
from server.crypto import Encryptor, FileKeyProvider, generate_key_line
from server.ingest import whoop
from server.processing.handlers import process_pending
from server.processing.whoop import rows_for
from server.tests.db_reset import reset_public_schema

TEST_URL = os.environ.get("VANTA_TEST_DATABASE_URL") or None
db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)
REDIRECT = "https://example.invalid/whoop/callback"


def _settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "postgres_password": "unused-test-value",
        "whoop_client_id": "test-client-id",
        "whoop_client_secret": "test-client-secret",
        "whoop_redirect_uri": REDIRECT,
        "_env_file": None,
    }
    return Settings(**{**values, **changes})


# --- Login -------------------------------------------------------------------------------


def test_login_url_has_scopes_state_and_redirect() -> None:
    url = whoop.build_login_url(_settings(), "state-1234567890")
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == whoop.AUTH_URL
    assert query["client_id"] == ["test-client-id"]
    assert query["redirect_uri"] == [REDIRECT]
    assert query["state"] == ["state-1234567890"]
    assert query["response_type"] == ["code"]
    assert "offline" in query["scope"][0].split()
    assert "test-client-secret" not in url


def test_login_url_needs_configuration() -> None:
    with pytest.raises(whoop.WhoopConfigError):
        whoop.build_login_url(_settings(whoop_client_id=""), "state-1234567890")
    with pytest.raises(whoop.WhoopConfigError):
        whoop.build_login_url(_settings(whoop_client_secret=None), "state-1234567890")
    with pytest.raises(whoop.WhoopConfigError):
        whoop.build_login_url(_settings(whoop_redirect_uri=""), "state-1234567890")


def test_new_state_is_long_and_random() -> None:
    assert len(whoop.new_state()) >= 8
    assert whoop.new_state() != whoop.new_state()


def test_parse_redirect_accepts_matching_state() -> None:
    pasted = f"  {REDIRECT}?code=abc123&scope=offline&state=state-1  "
    assert whoop.parse_redirect(pasted, "state-1") == "abc123"


@pytest.mark.parametrize(
    "pasted",
    [
        f"{REDIRECT}?code=abc123&state=other-state",  # wrong state
        f"{REDIRECT}?code=abc123",  # state missing
        f"{REDIRECT}?state=state-1",  # code missing
        f"{REDIRECT}?code=a&code=b&state=state-1",  # ambiguous
        "abc123",  # bare code: state cannot be checked
        "",
        f"{REDIRECT}?error=access_denied&state=state-1",
    ],
)
def test_parse_redirect_rejects(pasted: str) -> None:
    with pytest.raises(whoop.LoginError):
        whoop.parse_redirect(pasted, "state-1")


# --- Records to measurements -------------------------------------------------------------


def _recovery(**changes: Any) -> dict[str, Any]:
    record = {
        "cycle_id": 1001,
        "sleep_id": "00000000-0000-4000-8000-000000000001",
        "user_id": 42,
        "created_at": "2030-01-15T06:00:00.000Z",
        "updated_at": "2030-01-15T06:00:01.000Z",
        "score_state": "SCORED",
        "score": {
            "user_calibrating": False,
            "recovery_score": 70.0,
            "resting_heart_rate": 52.0,
            "hrv_rmssd_milli": 61.5,
            "spo2_percentage": 96.5,
            "skin_temp_celsius": 33.1,
        },
    }
    return {**record, **changes}


def _sleep(**changes: Any) -> dict[str, Any]:
    record = {
        "id": "00000000-0000-4000-8000-000000000002",
        "cycle_id": 1001,
        "start": "2030-01-14T22:00:00.000Z",
        "end": "2030-01-15T06:00:00.000Z",
        "updated_at": "2030-01-15T06:00:02.000Z",
        "nap": False,
        "score_state": "SCORED",
        "score": {
            "stage_summary": {
                "total_in_bed_time_milli": 28_800_000,
                "total_awake_time_milli": 1_800_000,
                "total_light_sleep_time_milli": 14_400_000,
                "total_slow_wave_sleep_time_milli": 5_400_000,
                "total_rem_sleep_time_milli": 7_200_000,
                "sleep_cycle_count": 4,
                "disturbance_count": 7,
            },
            "respiratory_rate": 14.5,
            "sleep_performance_percentage": 88.0,
            "sleep_consistency_percentage": 75.0,
            "sleep_efficiency_percentage": 93.0,
        },
    }
    return {**record, **changes}


def _cycle(**changes: Any) -> dict[str, Any]:
    record = {
        "id": 1001,
        "start": "2030-01-14T06:30:00.000Z",
        "end": "2030-01-15T06:00:00.000Z",
        "updated_at": "2030-01-15T06:00:03.000Z",
        "score_state": "SCORED",
        "score": {
            "strain": 11.5,
            "kilojoule": 8368.0,
            "average_heart_rate": 70,
            "max_heart_rate": 150,
        },
    }
    return {**record, **changes}


def _workout(**changes: Any) -> dict[str, Any]:
    record = {
        "id": "00000000-0000-4000-8000-000000000003",
        "start": "2030-01-14T17:00:00.000Z",
        "end": "2030-01-14T18:00:00.000Z",
        "updated_at": "2030-01-14T18:05:00.000Z",
        "sport_name": "Test Sport (Beispiel)",
        "score_state": "SCORED",
        "score": {"strain": 8.0, "kilojoule": 2092.0, "average_heart_rate": 120},
    }
    return {**record, **changes}


def _values(kind: str, record: dict[str, Any]) -> dict[str, tuple[float, str]]:
    _, rows = rows_for(kind, record, NOW)
    return {metric: (value, unit) for metric, value, unit in rows}


def test_recovery_rows() -> None:
    time, _ = rows_for("recovery", _recovery(), NOW)
    assert time == datetime(2030, 1, 15, 6, 0, tzinfo=UTC)
    assert _values("recovery", _recovery()) == {
        "recovery_score": (70.0, "%"),
        "hrv_rmssd": (61.5, "ms"),
        "resting_heart_rate": (52.0, "bpm"),
        "oxygen_saturation": (96.5, "%"),
        "skin_temperature": (33.1, "degC"),
    }


def test_sleep_rows_in_seconds() -> None:
    values = _values("sleep", _sleep())
    assert values["sleep_deep"] == (5400.0, "s")
    assert values["sleep_rem"] == (7200.0, "s")
    assert values["sleep_light"] == (14400.0, "s")
    assert values["sleep_performance"] == (88.0, "%")
    assert values["sleep_disturbance_count"] == (7.0, "count")


def test_cycle_and_workout_rows() -> None:
    cycle = _values("cycle", _cycle())
    assert cycle["day_strain"] == (11.5, "strain")
    assert cycle["day_energy"][0] == pytest.approx(2000.0)
    workout = _values("workout", _workout())
    assert workout["workout_test_sport_beispiel"] == (3600.0, "s")
    assert workout["workout_energy_test_sport_beispiel"][0] == pytest.approx(500.0)
    assert "workout_max_heart_rate" not in workout  # absent in the record, absent here


def test_running_cycle_yields_nothing_until_it_has_an_end() -> None:
    assert _values("cycle", _cycle(end=None)) == {}
    assert "day_strain" in _values("cycle", _cycle())


def test_body_rows() -> None:
    body = {"height_meter": 1.8, "weight_kilogram": 75.0, "max_heart_rate": 190}
    assert _values("body", body) == {
        "height": (1.8, "m"),
        "body_mass": (75.0, "kg"),
        "max_heart_rate": (190.0, "bpm"),
    }
    with pytest.raises(ValueError):
        rows_for("body", {"weight_kilogram": -5}, NOW)


@pytest.mark.parametrize("state", ["PENDING_SCORE", "UNSCORABLE"])
def test_unscored_records_yield_nothing(state: str) -> None:
    assert _values("recovery", _recovery(score_state=state, score=None)) == {}
    assert _values("sleep", _sleep(score_state=state, score=None)) == {}


def test_naps_and_bad_values_are_not_measured() -> None:
    assert _values("sleep", _sleep(nap=True)) == {}
    record = _recovery()
    record["score"]["hrv_rmssd_milli"] = "not a number"
    record["score"]["recovery_score"] = True
    values = _values("recovery", record)
    assert "hrv_rmssd" not in values and "recovery_score" not in values
    with pytest.raises(ValueError):
        rows_for("unknown", {}, NOW)


def test_record_hash_changes_with_update_only() -> None:
    first = whoop.record_hash("recovery", _recovery())
    assert first == whoop.record_hash("recovery", _recovery())
    assert first != whoop.record_hash("recovery", _recovery(updated_at="2030-01-16T00:00:00.000Z"))
    assert first != whoop.record_hash("cycle", _recovery())
    assert len(first) == 32


# --- Database: tokens, rotation, sync ----------------------------------------------------


class FakeWhoop:
    """Stands in for WHOOP: token endpoint with rotation, and the data endpoints."""

    def __init__(self) -> None:
        self.refresh_token = "login-refresh-0"
        self.counter = 0
        self.expires_in = 3600
        self.data_status: int | None = None
        self.token_calls: list[dict[str, str]] = []
        self.data_calls: list[httpx.Request] = []
        self.pages: dict[str, list[dict[str, Any]]] = {
            "/developer/v2/recovery": [_recovery()],
            "/developer/v2/cycle": [_cycle()],
            "/developer/v2/activity/sleep": [_sleep()],
            "/developer/v2/activity/workout": [_workout()],
        }
        self.body = {"height_meter": 1.8, "weight_kilogram": 75.0, "max_heart_rate": 190}

    def _issue(self) -> dict[str, Any]:
        self.counter += 1
        self.refresh_token = f"refresh-{self.counter}"
        return {
            "access_token": f"access-{self.counter}",
            "refresh_token": self.refresh_token,
            "expires_in": self.expires_in,
            "scope": "offline read:recovery",
            "token_type": "bearer",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/oauth2/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_calls.append(form)
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json=self._issue())
            # Rotation: only the latest refresh token is valid.
            if form.get("refresh_token") != self.refresh_token:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=self._issue())
        self.data_calls.append(request)
        if self.data_status is not None:
            return httpx.Response(self.data_status, json={})
        if request.url.path == "/developer/v2/user/measurement/body":
            return httpx.Response(200, json=self.body)
        records = self.pages[request.url.path]
        token = request.url.params.get("nextToken")
        if len(records) > 1 and token is None:  # two pages: first one carries a next_token
            return httpx.Response(200, json={"records": records[:1], "next_token": "page-2"})
        if token is not None:
            return httpx.Response(200, json={"records": records[1:], "next_token": None})
        return httpx.Response(200, json={"records": records, "next_token": None})


class Ctx:
    def __init__(self, sync_url: str, factory: async_sessionmaker[AsyncSession], enc: Encryptor):
        self.sync_url = sync_url
        self.factory = factory
        self.encryptor = enc
        self.fake = FakeWhoop()
        self.settings = _settings()

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.fake.handler))

    def sql(self, statement: str) -> list[tuple[object, ...]]:
        engine = create_engine(self.sync_url)
        try:
            with engine.begin() as c:
                result = c.execute(text(statement))
                return [tuple(r) for r in result.fetchall()] if result.returns_rows else []
        finally:
            engine.dispose()

    def login(self) -> None:
        async def go() -> None:
            async with self.client() as client:
                await whoop.complete_login(
                    self.factory, self.encryptor, self.settings, client, user_id=1, code="code-1"
                )

        asyncio.run(go())

    def sync(self, now: datetime = NOW) -> whoop.SyncResult:
        async def go() -> whoop.SyncResult:
            async with self.client() as client:
                result = await whoop.sync(
                    self.factory, self.encryptor, self.settings, client, user_id=1, now=now
                )
            await process_pending(self.factory, self.encryptor, user_id=1)
            return result

        return asyncio.run(go())


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[Ctx]:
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
    paths = {}
    for level in (2, 3):
        paths[level] = tmp_path / f"level{level}.key"
        paths[level].write_text(generate_key_line() + "\n", encoding="utf-8")
    encryptor = Encryptor(FileKeyProvider(paths))  # type: ignore[arg-type]
    async_engine = create_async_engine(TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool)
    yield Ctx(sync_url, async_sessionmaker(async_engine, expire_on_commit=False), encryptor)


def _token_rows(ctx: Ctx) -> list[tuple[object, ...]]:
    return ctx.sql("SELECT token_blob FROM oauth_tokens")


@db
def test_login_stores_tokens_encrypted(ctx: Ctx) -> None:
    ctx.login()
    call = ctx.fake.token_calls[0]
    assert call["grant_type"] == "authorization_code"
    assert call["code"] == "code-1"
    assert call["redirect_uri"] == REDIRECT
    (row,) = _token_rows(ctx)
    blob = bytes(row[0])  # type: ignore[call-overload]
    assert b"access-1" not in blob and b"refresh-1" not in blob


@db
def test_sync_stores_raw_then_measurements_and_is_idempotent(ctx: Ctx) -> None:
    ctx.login()
    first = ctx.sync()
    assert first.stored == 5 and first.duplicates == 0
    raw = ctx.sql("SELECT sensitivity, payload FROM raw_items")
    assert len(raw) == 5
    assert all(r[0] == 3 and b"hrv_rmssd_milli" not in bytes(r[1]) for r in raw)  # type: ignore[call-overload]
    assert ctx.sql("SELECT status, count(*) FROM queue_jobs GROUP BY status") == [("done", 5)]
    measured = ctx.sql(
        "SELECT count(*), min(origin), max(origin), min(sensitivity) FROM measurements"
    )
    assert measured[0][1:] == ("whoop", "whoop", 3)
    count = measured[0][0]

    second = ctx.sync(NOW + timedelta(hours=1))
    assert second.stored == 0 and second.duplicates == 5
    assert ctx.sql("SELECT count(*) FROM raw_items") == [(5,)]
    assert ctx.sql("SELECT count(*) FROM measurements") == [(count,)]
    hrv = ctx.sql("SELECT value, unit FROM measurements WHERE metric_type = 'hrv_rmssd'")
    assert hrv == [(61.5, "ms")]


@db
def test_sync_follows_pages_and_reports_to_monitoring(ctx: Ctx) -> None:
    ctx.fake.pages["/developer/v2/activity/workout"] = [
        _workout(),
        _workout(id="00000000-0000-4000-8000-000000000004", start="2030-01-13T17:00:00.000Z"),
    ]
    ctx.login()
    assert ctx.sync().stored == 6
    source = ctx.sql(
        "SELECT expected_interval_seconds, sensitivity, last_success_at IS NOT NULL, last_error"
        " FROM data_sources WHERE source_key = 'whoop'"
    )
    assert source == [(3600, 3, True, None)]


@db
def test_updated_record_is_stored_as_new_version_and_updates_values(ctx: Ctx) -> None:
    ctx.fake.pages["/developer/v2/recovery"] = [
        _recovery(score_state="PENDING_SCORE", score=None, updated_at="2030-01-15T05:00:00.000Z")
    ]
    ctx.login()
    ctx.sync()
    assert ctx.sql("SELECT count(*) FROM measurements WHERE metric_type = 'recovery_score'") == [
        (0,)
    ]
    ctx.fake.pages["/developer/v2/recovery"] = [_recovery()]
    result = ctx.sync(NOW + timedelta(hours=1))
    assert result.stored == 1
    assert ctx.sql("SELECT value FROM measurements WHERE metric_type = 'recovery_score'") == [
        (70.0,)
    ]
    # A rescored version replaces the value (same key), nothing is duplicated.
    ctx.fake.pages["/developer/v2/recovery"] = [
        _recovery(updated_at="2030-01-15T09:00:00.000Z", score={"recovery_score": 80.0})
    ]
    ctx.sync(NOW + timedelta(hours=2))
    assert ctx.sql("SELECT value FROM measurements WHERE metric_type = 'recovery_score'") == [
        (80.0,)
    ]


@db
def test_refresh_rotates_token_and_stores_new_one(ctx: Ctx) -> None:
    ctx.login()

    async def token() -> str:
        async with ctx.client() as client:
            return await whoop.get_access_token(
                ctx.factory, ctx.encryptor, ctx.settings, client, user_id=1, force_refresh=True
            )

    assert asyncio.run(token()) == "access-2"
    assert asyncio.run(token()) == "access-3"  # would fail if the old refresh token were reused
    refresh_calls = [c for c in ctx.fake.token_calls if c["grant_type"] == "refresh_token"]
    assert [c["refresh_token"] for c in refresh_calls] == ["refresh-1", "refresh-2"]
    assert all(c["scope"] == "offline" for c in refresh_calls)


@db
def test_expired_token_is_refreshed_before_sync(ctx: Ctx) -> None:
    ctx.fake.expires_in = 30  # inside the safety margin: every use refreshes
    ctx.login()
    ctx.sync()
    assert any(c["grant_type"] == "refresh_token" for c in ctx.fake.token_calls)
    assert ctx.sql("SELECT count(*) FROM raw_items") == [(5,)]


@db
def test_sync_without_login_is_reported_as_failure(ctx: Ctx) -> None:
    with pytest.raises(whoop.WhoopAuthError):
        ctx.sync()
    row = ctx.sql("SELECT last_success_at, last_error FROM data_sources WHERE source_key='whoop'")
    assert row[0][0] is None
    assert "angemeldet" in str(row[0][1])


@db
def test_failed_sync_keeps_cursor_and_error_is_not_leaky(ctx: Ctx) -> None:
    ctx.login()
    ctx.fake.data_status = 500
    with pytest.raises(httpx.HTTPStatusError):
        ctx.sync()
    row = ctx.sql("SELECT last_error FROM data_sources WHERE source_key='whoop'")
    assert row == [("HTTPStatusError",)]
    assert ctx.sql("SELECT synced_until FROM oauth_tokens") == [(None,)]
    ctx.fake.data_status = None
    assert ctx.sync().stored == 5


@db
def test_rejected_refresh_asks_for_new_login(ctx: Ctx) -> None:
    ctx.login()
    ctx.fake.refresh_token = "something-else"  # WHOOP no longer knows our refresh token
    ctx.fake.expires_in = 3600

    async def token() -> str:
        async with ctx.client() as client:
            return await whoop.get_access_token(
                ctx.factory, ctx.encryptor, ctx.settings, client, user_id=1, force_refresh=True
            )

    with pytest.raises(whoop.WhoopAuthError):
        asyncio.run(token())


@db
def test_tokens_are_per_user(ctx: Ctx) -> None:
    ctx.login()
    ctx.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")

    async def token() -> str:
        async with ctx.client() as client:
            return await whoop.get_access_token(
                ctx.factory, ctx.encryptor, ctx.settings, client, user_id=2
            )

    with pytest.raises(whoop.WhoopAuthError):
        asyncio.run(token())


def test_scopes_cover_requested_data() -> None:
    needed = {"read:recovery", "read:cycles", "read:sleep", "read:workout", "read:body_measurement"}
    assert needed <= set(whoop.SCOPES) and "offline" in whoop.SCOPES
