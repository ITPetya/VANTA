"""Tests for the calendar snapshot endpoint and the comparison of snapshots.

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. All data is artificial.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.crypto import Encryptor
from server.ingest.calendar import CalendarSnapshot
from server.processing.calendar import changes_since, events_for_period
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


# Fixed per test run, so two calls of ``_event`` with the same ID give the same content.
_BASE = _now()


def _event(event_id: str = "test-event-1", **changes: Any) -> dict[str, Any]:
    start = _BASE + timedelta(days=3)
    event = {
        "id": event_id,
        "title": "Testtermin",
        "start": start.isoformat(),
        "end": (start + timedelta(hours=1)).isoformat(),
        "all_day": False,
        "location": "Testraum",
        "notes": "Künstliche Notiz",
        "calendar": "Testkalender",
        "attendee_count": 2,
        "status": "confirmed",
        "last_modified": _BASE.isoformat(),
    }
    return {**event, **changes}


def _snapshot(*events: dict[str, Any], **changes: Any) -> dict[str, Any]:
    now = _now()
    snapshot = {
        "snapshot_id": str(uuid.uuid4()),
        "generated_at": now.isoformat(),
        "window_start": (now - timedelta(days=7)).isoformat(),
        "window_end": (now + timedelta(days=60)).isoformat(),
        "events": list(events),
    }
    return {**snapshot, **changes}


# Schema tests need no database.
def test_snapshot_schema_accepts_valid_input() -> None:
    CalendarSnapshot.model_validate(_snapshot(_event(), _event("test-event-2", all_day=True)))
    CalendarSnapshot.model_validate(_snapshot())  # an empty calendar is a valid snapshot


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": 1},
        {"snapshot_id": "not-a-uuid"},
        {"generated_at": "2000-01-01T00:00:00+00:00"},
        {"generated_at": (_now() + timedelta(days=5)).isoformat()},
        {"generated_at": "2030-01-01T00:00:00"},  # no time zone
        {"window_end": (_now() - timedelta(days=30)).isoformat()},  # before the start
        {"window_start": (_now() - timedelta(days=900)).isoformat()},
        {"window_end": (_now() + timedelta(days=900)).isoformat()},
        {"events": [_event()] * 2},  # duplicate ID
        {"events": [_event(extra=1)]},
        {"events": [_event(id="")]},
        {"events": [_event(id="x" * 301)]},
        {"events": [_event(title="x" * 201)]},
        {"events": [_event(location="x" * 201)]},
        {"events": [_event(notes="x" * 301)]},
        {"events": [_event(calendar="x" * 101)]},
        {"events": [_event(attendee_count=-1)]},
        {"events": [_event(attendee_count=10_001)]},
        {"events": [_event(status="unknown")]},
        {"events": [_event(all_day="maybe")]},
        {"events": [_event(start="2030-01-01T10:00:00")]},  # no time zone
        {"events": [_event(end=(_now() - timedelta(days=1)).isoformat())]},  # end before start
        {"events": [_event(start=(_now() + timedelta(days=400)).isoformat())]},  # outside window
        {"events": [_event(end=(_now() + timedelta(days=900)).isoformat())]},  # too long
        {"events": [_event(i) for i in map(str, range(801))]},  # too many
    ],
)
def test_snapshot_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CalendarSnapshot.model_validate(_snapshot(**changes))


def _changes(env: Env) -> list[tuple[object, ...]]:
    return env.sql("SELECT kind, urgent FROM calendar_changes ORDER BY id")


@db
def test_requires_signature_and_rejects_bad_input(env: Env) -> None:
    assert env.client.post("/v1/calendar/snapshot", json=_snapshot()).status_code == 401
    device = env.register()
    for bad in (_snapshot(extra=1), _snapshot(_event(status="x")), b"not json"):
        assert post(env, device, "/v1/calendar/snapshot", bad).status_code == 422
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]


@db
def test_new_changed_and_deleted_events(env: Env) -> None:
    device = env.register()
    far = _event("far", title="Später")
    soon_start = _now() + timedelta(hours=5)
    soon = _event(
        "soon", start=soon_start.isoformat(), end=(soon_start + timedelta(hours=1)).isoformat()
    )
    first = _snapshot(far, soon)
    response = post(env, device, "/v1/calendar/snapshot", first)
    assert response.status_code == 200, response.text
    assert response.json()["accepted_ids"] == [first["snapshot_id"]]

    # Raw data first: level 2, encrypted (the title must not be readable).
    raw = env.sql("SELECT sensitivity, payload FROM raw_items")
    assert len(raw) == 1 and raw[0][0] == 2 and b"Testtermin" not in bytes(raw[0][1])  # type: ignore[call-overload]
    assert env.sql("SELECT status, count(*) FROM queue_jobs GROUP BY status") == [("done", 1)]
    assert env.sql("SELECT count(*) FROM calendar_events WHERE deleted_at IS NULL") == [(2,)]
    # Details are encrypted in the table, too.
    details = env.sql("SELECT details FROM calendar_events")
    assert all(b"Testtermin" not in bytes(d[0]) for d in details)  # type: ignore[call-overload]
    # The first snapshot only fills the state.
    assert _changes(env) == []
    assert env.sql("SELECT source_key, last_success_at IS NOT NULL FROM data_sources") == [
        ("calendar", True)
    ]

    # Second snapshot: "far" changed (not urgent), "soon" moved (urgent), "new" is new.
    new_start = _now() + timedelta(days=10)
    second = _snapshot(
        _event("far", title="Später, geändert"),
        _event(
            "soon",
            start=(soon_start + timedelta(hours=1)).isoformat(),
            end=(soon_start + timedelta(hours=2)).isoformat(),
        ),
        _event(
            "new", start=new_start.isoformat(), end=(new_start + timedelta(hours=1)).isoformat()
        ),
    )
    assert post(env, device, "/v1/calendar/snapshot", second).status_code == 200
    assert _changes(env) == [("changed", False), ("changed", True), ("new", False)]

    # Third snapshot: "far" and "soon" are gone (deleted), "soon" was urgent.
    third = _snapshot(second["events"][2])
    assert post(env, device, "/v1/calendar/snapshot", third).status_code == 200
    assert _changes(env)[3:] == [("deleted", False), ("deleted", True)]
    assert env.sql("SELECT count(*) FROM calendar_events WHERE deleted_at IS NULL") == [(1,)]

    # Comes back: counts as new again.
    fourth = _snapshot(second["events"][2], far)
    assert post(env, device, "/v1/calendar/snapshot", fourth).status_code == 200
    assert _changes(env)[5:] == [("new", False)]
    assert env.sql("SELECT count(*) FROM calendar_events WHERE deleted_at IS NULL") == [(2,)]


@db
def test_repeated_upload_creates_no_duplicates(env: Env) -> None:
    device = env.register()
    first = _snapshot(_event("a"), _event("b"))
    assert post(env, device, "/v1/calendar/snapshot", first).status_code == 200
    # Same snapshot ID again (lost answer): nothing new.
    again = post(env, device, "/v1/calendar/snapshot", first)
    assert again.status_code == 200 and again.json()["accepted_ids"] == [first["snapshot_id"]]
    # Same content with a new snapshot ID: stored as raw item, but no changes and no duplicates.
    same = {**first, "snapshot_id": str(uuid.uuid4())}
    assert post(env, device, "/v1/calendar/snapshot", same).status_code == 200
    assert env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert env.sql("SELECT count(*) FROM calendar_events") == [(2,)]
    assert _changes(env) == []


@db
def test_recurring_series_are_separate_occurrences(env: Env) -> None:
    device = env.register()
    base = _now() + timedelta(days=2)
    # ID = event ID plus start of the occurrence, as the app builds it.
    occurrences = [
        _event(
            f"series-1|{(base + timedelta(days=7 * n)).isoformat()}",
            title="Wöchentlicher Test",
            start=(base + timedelta(days=7 * n)).isoformat(),
            end=(base + timedelta(days=7 * n, hours=1)).isoformat(),
        )
        for n in range(4)
    ]
    assert post(env, device, "/v1/calendar/snapshot", _snapshot(*occurrences)).status_code == 200
    assert env.sql("SELECT count(*) FROM calendar_events") == [(4,)]
    # One occurrence is removed (the series itself stays): only that one is deleted.
    assert (
        post(
            env, device, "/v1/calendar/snapshot", _snapshot(*occurrences[:2], *occurrences[3:])
        ).status_code
        == 200
    )
    assert _changes(env) == [("deleted", False)]
    assert env.sql("SELECT count(*) FROM calendar_events WHERE deleted_at IS NULL") == [(3,)]


@db
def test_events_leaving_the_window_are_not_deleted(env: Env) -> None:
    device = env.register()
    old_start = _now() - timedelta(days=6)
    old = _event(
        "old", start=old_start.isoformat(), end=(old_start + timedelta(hours=1)).isoformat()
    )
    assert (
        post(env, device, "/v1/calendar/snapshot", _snapshot(old, _event("a"))).status_code == 200
    )
    # A later window starts after the old event: it is simply not part of it.
    now = _now()
    later = _snapshot(
        _event("a"),
        generated_at=(now + timedelta(seconds=5)).isoformat(),
        window_start=(now - timedelta(days=1)).isoformat(),
    )
    assert post(env, device, "/v1/calendar/snapshot", later).status_code == 200
    assert _changes(env) == []
    assert env.sql("SELECT count(*) FROM calendar_events WHERE deleted_at IS NULL") == [(2,)]


@db
def test_older_snapshot_does_not_undo_newer_state(env: Env) -> None:
    device = env.register()
    now = _now()
    newer = _snapshot(_event("a", title="Neu"), generated_at=now.isoformat())
    older = _snapshot(
        _event("a", title="Alt"),
        generated_at=(now - timedelta(minutes=5)).isoformat(),
    )
    assert post(env, device, "/v1/calendar/snapshot", newer).status_code == 200
    assert post(env, device, "/v1/calendar/snapshot", older).status_code == 200
    assert _changes(env) == []


@db
def test_reader_functions_and_user_separation(env: Env) -> None:
    device = env.register()
    start = _now() + timedelta(days=1)
    events = [
        _event(
            "a",
            title="Erster",
            start=start.isoformat(),
            end=(start + timedelta(hours=1)).isoformat(),
        ),
        _event(
            "b",
            title="Zweiter",
            start=(start + timedelta(days=5)).isoformat(),
            end=(start + timedelta(days=5, hours=1)).isoformat(),
        ),
        _event(
            "c",
            title="Abgesagt",
            status="canceled",
            start=start.isoformat(),
            end=(start + timedelta(hours=2)).isoformat(),
        ),
    ]
    assert post(env, device, "/v1/calendar/snapshot", _snapshot(*events)).status_code == 200
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")

    async def read(user_id: int, start_: datetime, end_: datetime, **kw: Any) -> list[str]:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                items = await events_for_period(
                    session, _encryptor(env), user_id=user_id, start=start_, end=end_, **kw
                )
                return [i.title for i in items]
        finally:
            await engine.dispose()

    day = timedelta(days=1)
    assert asyncio.run(read(1, start - day, start + day)) == ["Erster"]
    # Same start: the order between the two is not defined, so compare sorted.
    assert sorted(asyncio.run(read(1, start - day, start + day, include_canceled=True))) == [
        "Abgesagt",
        "Erster",
    ]
    assert asyncio.run(read(1, start - day, start + 7 * day)) == ["Erster", "Zweiter"]
    # Another user sees nothing of it.
    assert asyncio.run(read(2, start - day, start + 7 * day)) == []

    async def changes(user_id: int) -> int:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            async with async_sessionmaker(engine)() as session:
                return len(await changes_since(session, user_id=user_id, since=start - 30 * day))
        finally:
            await engine.dispose()

    assert asyncio.run(changes(2)) == 0
    with pytest.raises(ValueError):
        asyncio.run(read(1, datetime(2030, 1, 1), start))


def _encryptor(test_env: Env) -> Encryptor:
    # The fixture of test_uploads keeps the key files in the app overrides.
    from server.api.uploads import get_upload_encryptor

    return test_env.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined, no-any-return]
