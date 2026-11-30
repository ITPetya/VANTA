"""Tests for the Untis connector. All answers and names are artificial.

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. WebUntis is replaced by ``httpx.MockTransport``.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.config import Settings
from server.crypto import Encryptor, FileKeyProvider, generate_key_line
from server.ingest import untis
from server.ingest.untis_cli import next_delay
from server.processing.handlers import process_pending
from server.processing.untis import changes_since, lessons_for_period, parse_lesson
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

# Tuesday 08:00 local time (Europe/Berlin, winter).
NOW = datetime(2030, 1, 15, 7, 0, tzinfo=UTC)
TODAY = 20300115
TOMORROW = 20300116
LATER = 20300125
PASSWORD = "test-password-not-real"


def _names(*names: str, **extra: Any) -> list[dict[str, Any]]:
    return [{"id": i + 1, "name": name, **extra} for i, name in enumerate(names)]


def _lesson(
    lesson_id: int = 1, day: int = TODAY, start: int = 800, end: int = 845, **changes: Any
) -> dict[str, Any]:
    item = {
        "id": lesson_id,
        "date": day,
        "startTime": start,
        "endTime": end,
        "kl": _names("TK1"),
        "te": _names("TLEHR"),
        "su": _names("TFACH"),
        "ro": _names("T101"),
    }
    return {**item, **changes}


SOURCE: dict[str, Any] = {
    "server": "untis.example.invalid",
    "school": "test-schule",
    "user": "test-schueler",
}


def _settings(tmp_path: Path, **changes: Any) -> Settings:
    values: dict[str, Any] = {"postgres_password": "unused-test-value", "_env_file": None}
    return Settings(**{**values, **changes})


class FakeUntis:
    """WebUntis JSON-RPC replacement: records the calls, answers with the set timetable."""

    def __init__(self) -> None:
        self.timetable: list[dict[str, Any]] = []
        self.login_error: int | None = None
        self.timetable_error: int | None = None
        self.calls: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        self.calls.append(body)
        method = body["method"]

        def error(code: int) -> httpx.Response:
            return httpx.Response(200, json={"jsonrpc": "2.0", "error": {"code": code}})

        if method == "authenticate":
            if self.login_error is not None:
                return error(self.login_error)
            result: Any = {"sessionId": "TESTSESSION", "personType": 5, "personId": 42}
        elif method == "getTimetable":
            if self.timetable_error is not None:
                return error(self.timetable_error)
            assert request.headers["Cookie"] == "JSESSIONID=TESTSESSION"
            result = self.timetable
        elif method == "logout":
            result = None
        else:
            raise AssertionError(f"unexpected method {method}")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    @property
    def methods(self) -> list[str]:
        return [call["method"] for call in self.calls]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


# --- Parsing and settings without database ------------------------------------------------


def test_normal_lesson_is_parsed() -> None:
    lesson = parse_lesson(_lesson())
    assert lesson.status == "normal"
    assert (lesson.start.hour, lesson.start.minute, lesson.end.minute) == (8, 0, 45)
    assert lesson.teachers == ["TLEHR"] and lesson.rooms == ["T101"] and lesson.classes == ["TK1"]
    assert lesson.text is None


def test_status_is_derived_from_code_and_replaced_elements() -> None:
    assert parse_lesson(_lesson(code="cancelled")).status == "cancelled"
    substitution = _lesson(code="irregular", te=_names("TVERTR", orgname="TLEHR", orgid=9))
    assert parse_lesson(substitution).status == "substitution"
    room_change = _lesson(code="irregular", ro=_names("T202", orgname="T101", orgid=9))
    assert parse_lesson(room_change).status == "changed"
    assert parse_lesson(_lesson(code="irregular")).status == "changed"
    assert parse_lesson(_lesson(substText="Aufgaben im Kurs")).text == "Aufgaben im Kurs"


def test_entry_without_date_is_rejected() -> None:
    broken = _lesson()
    del broken["date"]
    with pytest.raises(KeyError):
        parse_lesson(broken)


def test_config_needs_a_password_and_a_plain_host(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with pytest.raises(untis.UntisError, match="Passwort"):
        untis.UntisConfig.from_source(SOURCE, None, settings)
    with pytest.raises(untis.UntisError, match="Hostname"):
        untis.UntisConfig.from_source({**SOURCE, "server": "https://evil/x?y"}, PASSWORD, settings)
    config = untis.UntisConfig.from_source(SOURCE, PASSWORD, settings)
    assert config.server == "untis.example.invalid"
    assert PASSWORD not in repr(config)


def test_schedule_is_short_on_school_days_only(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert next_delay(settings, NOW) == 900  # Tuesday 08:00
    assert next_delay(settings, NOW.replace(hour=16)) == 3600  # 17:00 local
    assert next_delay(settings, NOW.replace(hour=4)) == 3600  # 05:00 local
    assert next_delay(settings, NOW + timedelta(days=4)) == 3600  # Saturday


def test_end_hour_must_follow_start_hour(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="START_HOUR"):
        _settings(tmp_path, untis_school_start_hour=15, untis_school_end_hour=6)


# --- Retrieval with database --------------------------------------------------------------


class Rig:
    def __init__(self, database: Env, tmp_path: Path) -> None:
        assert TEST_URL is not None
        paths = {}
        for level in (2, 3):
            paths[level] = tmp_path / f"level{level}.key"
            paths[level].write_text(generate_key_line() + "\n", encoding="utf-8")
        self.encryptor = Encryptor(FileKeyProvider(paths))  # type: ignore[arg-type]
        self.engine = create_async_engine(
            TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.settings = _settings(tmp_path)
        self.password: str | None = PASSWORD
        self.fake = FakeUntis()
        self.env = database
        self.at = NOW

    def run(self, minutes: int = 15) -> untis.SyncResult:
        self.at += timedelta(minutes=minutes)

        async def go() -> untis.SyncResult:
            async with self.fake.client() as http:
                result = await untis.sync(
                    self.factory,
                    self.encryptor,
                    self.settings,
                    http,
                    user_id=1,
                    source=SOURCE,
                    password=self.password,
                    now=self.at,
                )
            await process_pending(self.factory, self.encryptor, user_id=1)
            return result

        return asyncio.run(go())

    def changes(self) -> list[tuple[object, ...]]:
        return self.env.sql(
            "SELECT kind, urgent, status, lesson_date FROM untis_changes ORDER BY id"
        )


@pytest.fixture
def rig(env: Env, tmp_path: Path) -> Rig:  # noqa: F811
    return Rig(env, tmp_path)


@db
def test_normal_timetable_is_stored_encrypted_without_change_log(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1), _lesson(2, day=TOMORROW, start=900, end=945)]
    result = rig.run()
    assert result.ok and result.stored
    assert rig.fake.methods == ["authenticate", "getTimetable", "logout"]
    assert rig.env.sql("SELECT count(*) FROM untis_lessons") == [(2,)]
    assert rig.env.sql("SELECT DISTINCT status FROM untis_lessons") == [("normal",)]
    assert rig.changes() == []
    # Level 2, raw data first, job done, content not readable in the database.
    assert rig.env.sql("SELECT DISTINCT sensitivity FROM raw_items") == [(2,)]
    assert rig.env.sql("SELECT DISTINCT status FROM queue_jobs") == [("done",)]
    raw = rig.env.sql("SELECT payload FROM raw_items")[0][0]
    assert isinstance(raw, bytes | memoryview) and b"TLEHR" not in bytes(raw)
    # Request: period of 14 days from today, own person, no password in the URL.
    options = rig.fake.calls[1]["params"]["options"]
    assert options["startDate"] == TODAY and options["endDate"] == 20300129
    assert options["element"] == {"id": 42, "type": 5}
    assert PASSWORD not in str(rig.fake.requests[0].url)

    async def read() -> list[Any]:
        async with rig.factory() as session:
            return await lessons_for_period(
                session,
                rig.encryptor,
                user_id=1,
                start=datetime(2030, 1, 15).date(),
                end=datetime(2030, 1, 16).date(),
            )

    items = asyncio.run(read())
    assert [i.teachers for i in items] == [["TLEHR"], ["TLEHR"]]


@db
def test_cancellation_is_reported_once_and_urgent(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1), _lesson(2, day=TOMORROW), _lesson(3, day=LATER)]
    rig.run()
    rig.fake.timetable = [
        _lesson(1, code="cancelled"),
        _lesson(2, day=TOMORROW, code="cancelled"),
        _lesson(3, day=LATER, code="cancelled"),
    ]
    rig.run()
    assert rig.changes() == [
        ("cancelled", True, "cancelled", datetime(2030, 1, 15).date()),
        ("cancelled", True, "cancelled", datetime(2030, 1, 16).date()),
        ("cancelled", False, "cancelled", datetime(2030, 1, 25).date()),
    ]
    # Same answer again: nothing new, no second notice.
    again = rig.run()
    assert again.ok and not again.stored
    assert len(rig.changes()) == 3
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(2,)]


@db
def test_substitution_and_room_change_are_changes(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1), _lesson(2, start=900, end=945)]
    rig.run()
    rig.fake.timetable = [
        _lesson(
            1,
            code="irregular",
            te=_names("TVERTR", orgname="TLEHR", orgid=9),
            substText="Vertretung, Aufgaben im Kurs",
        ),
        _lesson(
            2, start=900, end=945, code="irregular", ro=_names("T202", orgname="T101", orgid=9)
        ),
    ]
    rig.run()
    assert rig.changes() == [
        ("changed", True, "substitution", datetime(2030, 1, 15).date()),
        ("changed", True, "changed", datetime(2030, 1, 15).date()),
    ]

    async def read() -> list[Any]:
        async with rig.factory() as session:
            return await lessons_for_period(
                session,
                rig.encryptor,
                user_id=1,
                start=datetime(2030, 1, 15).date(),
                end=datetime(2030, 1, 15).date(),
            )

    first = asyncio.run(read())[0]
    assert first.teachers == ["TVERTR"] and first.text == "Vertretung, Aufgaben im Kurs"


@db
def test_returning_to_an_earlier_state_is_detected(rig: Rig) -> None:
    normal = [_lesson(1)]
    rig.fake.timetable = normal
    rig.run()
    rig.fake.timetable = [_lesson(1, code="cancelled")]
    rig.run()
    rig.fake.timetable = normal  # the cancellation was withdrawn
    rig.run()
    assert [row[0] for row in rig.changes()] == ["cancelled", "changed"]
    assert rig.env.sql("SELECT status FROM untis_lessons") == [("normal",)]


@db
def test_removed_lesson_is_logged_as_deleted(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1), _lesson(2, start=900, end=945)]
    rig.run()
    rig.fake.timetable = [_lesson(1)]
    rig.run()
    assert [row[0] for row in rig.changes()] == ["deleted"]
    assert rig.env.sql("SELECT count(*) FROM untis_lessons WHERE deleted_at IS NULL") == [(1,)]


@db
def test_new_non_normal_lesson_is_reported_but_new_normal_one_is_not(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1)]
    rig.run()
    rig.fake.timetable = [_lesson(1), _lesson(2, day=LATER), _lesson(3, code="cancelled")]
    rig.run()
    assert [(row[0], row[2]) for row in rig.changes()] == [("cancelled", "cancelled")]


@db
def test_first_retrieval_with_cancellation_writes_no_change_log(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1, code="cancelled")]
    rig.run()
    assert rig.changes() == []
    assert rig.env.sql("SELECT status FROM untis_lessons") == [("cancelled",)]


@db
def test_changes_since_for_the_briefing(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1)]
    rig.run()
    rig.fake.timetable = [_lesson(1, code="cancelled")]
    rig.run()

    async def read() -> list[Any]:
        async with rig.factory() as session:
            return await changes_since(
                session, user_id=1, since=NOW - timedelta(hours=1), urgent_only=True
            )

    items = asyncio.run(read())
    assert [(i.kind, i.urgent, i.status) for i in items] == [("cancelled", True, "cancelled")]
    assert asyncio.run(read())[0].day == datetime(2030, 1, 15).date()


@db
def test_login_error_is_reported_without_secrets_and_session_is_closed(rig: Rig) -> None:
    rig.fake.login_error = -8504
    result = rig.run()
    assert not result.ok and result.error is not None
    assert "Anmeldung" in result.error and PASSWORD not in result.error
    assert rig.fake.methods == ["authenticate"]  # no session, so no logout
    row = rig.env.sql(
        "SELECT last_success_at, last_error FROM data_sources WHERE source_key = 'untis'"
    )[0]
    assert row[0] is None and "Anmeldung" in str(row[1]) and PASSWORD not in str(row[1])
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    # The next run works and the source reports success.
    rig.fake.login_error = None
    rig.fake.timetable = [_lesson(1)]
    assert rig.run().ok
    row = rig.env.sql(
        "SELECT last_success_at, last_error FROM data_sources WHERE source_key = 'untis'"
    )[0]
    assert row[0] is not None and row[1] is None


@db
def test_logout_runs_when_the_timetable_call_fails(rig: Rig) -> None:
    rig.fake.timetable_error = -8509
    result = rig.run()
    assert not result.ok and "Recht" in str(result.error)
    assert rig.fake.methods == ["authenticate", "getTimetable", "logout"]


@db
def test_missing_password_is_an_error_not_silence(rig: Rig) -> None:
    rig.password = None
    result = rig.run()
    assert not result.ok and "Passwort" in str(result.error)
    assert rig.fake.calls == []
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'untis'") != [
        (None,)
    ]


@db
def test_late_older_answer_does_not_undo_newer_state(rig: Rig) -> None:
    rig.fake.timetable = [_lesson(1)]
    rig.run()
    rig.fake.timetable = [_lesson(1, code="cancelled")]
    rig.run()
    rig.fake.timetable = [_lesson(1)]
    rig.run(minutes=-60)  # clock jumps back: this answer is older than the applied one
    assert rig.env.sql("SELECT status FROM untis_lessons") == [("cancelled",)]
