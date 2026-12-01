"""Learned delivery times (server/processing/delivery_times.py): artificial reading times only."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from server.config import Settings
from server.processing import briefing, delivery_times
from server.processing.delivery_times import Reading, propose
from server.tests.test_briefing import _call
from server.tests.test_classify import Rig
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2030, 3, 20, 3, 0, tzinfo=TZ)  # a Wednesday, night of the run
LONG_AGO = NOW - timedelta(days=30)


def _settings(**changes: Any) -> Settings:
    return Settings(postgres_password="unused-test-value", _env_file=None, **changes)


def _readings(minutes: list[int], *, busy: bool = False, kind: str = "morning") -> list[Reading]:
    base = date(2030, 3, 4)
    return [
        Reading(
            kind=kind,  # type: ignore[arg-type]
            day=base + timedelta(days=i),
            day_type="weekday",
            read_minutes=m,
            busy=busy,
        )
        for i, m in enumerate(minutes)
    ]


def _propose(readings: list[Reading], current: str = "07:00", **changes: Any) -> Any:
    return propose(
        "morning",
        readings,
        current=current,
        start_value="07:00",
        last_change=None,
        now=NOW,
        settings=_settings(**changes),
    )


# --- Pure parts ----------------------------------------------------------------------------


def test_too_few_readings_change_nothing() -> None:
    result = _propose(_readings([8 * 60] * 6))
    assert (result.window, result.changed) == ("07:00", False)
    assert "zu wenig" in result.reason


def test_the_time_moves_toward_the_median_minus_the_lead_in_a_limited_step() -> None:
    # Read around 09:00: target 08:50, but one step is 15 minutes.
    result = _propose(_readings([9 * 60] * 8))
    assert (result.window, result.changed) == ("07:15", True)
    assert "09:00" in result.reason
    # Close to the target the last bit is taken exactly.
    near = _propose(_readings([7 * 60 + 40] * 8), current="07:25")
    assert near.window == "07:30"
    # Earlier readings move the time earlier.
    assert _propose(_readings([6 * 60 + 45] * 8)).window == "06:45"


def test_the_time_changes_at_most_once_per_week() -> None:
    readings = _readings([9 * 60] * 8)
    recent = propose(
        "morning",
        readings,
        current="07:15",
        start_value="07:00",
        last_change=NOW - timedelta(days=3),
        now=NOW,
        settings=_settings(),
    )
    assert (recent.window, recent.changed) == ("07:15", False)
    later = propose(
        "morning",
        readings,
        current="07:15",
        start_value="07:00",
        last_change=NOW - timedelta(days=8),
        now=NOW,
        settings=_settings(),
    )
    assert (later.window, later.changed) == ("07:30", True)


def test_the_corridor_around_the_start_value_holds() -> None:
    result = propose(
        "morning",
        _readings([12 * 60] * 8),
        current="08:55",
        start_value="07:00",
        last_change=None,
        now=NOW,
        settings=_settings(),
    )
    # Corridor of two hours: 09:00 at most, so one more step only goes to 09:00.
    assert result.window == "09:00"
    stuck = propose(
        "morning",
        _readings([12 * 60] * 8),
        current="09:00",
        start_value="07:00",
        last_change=None,
        now=NOW,
        settings=_settings(),
    )
    assert (stuck.window, stuck.changed) == ("09:00", False)


def test_quiet_hours_are_never_entered() -> None:
    # Reads at 05:30: the target 05:20 lies in the quiet hours (until 06:30).
    result = _propose(_readings([5 * 60 + 30] * 8), current="06:30")
    assert result.window == "06:30"
    assert not delivery_times.in_quiet(delivery_times.to_minutes(result.window), 22 * 60 + 30, 390)
    # Evening: a reading at 23:00 does not push the time into the night.
    late = propose(
        "evening",
        _readings([23 * 60] * 8, kind="evening"),
        current="22:15",
        start_value="21:00",
        last_change=None,
        now=NOW,
        settings=_settings(),
    )
    assert delivery_times.to_minutes(late.window) < 22 * 60 + 30


def test_quiet_hours_across_midnight() -> None:
    assert delivery_times.in_quiet(23 * 60, 22 * 60 + 30, 6 * 60 + 30)
    assert delivery_times.in_quiet(60, 22 * 60 + 30, 6 * 60 + 30)
    assert not delivery_times.in_quiet(12 * 60, 22 * 60 + 30, 6 * 60 + 30)


def test_days_with_an_appointment_at_delivery_time_do_not_count() -> None:
    normal = _readings([7 * 60 + 40] * 7)
    busy = [
        Reading(r.kind, r.day + timedelta(days=30), r.day_type, 11 * 60, busy=True)
        for r in _readings([0] * 6)
    ]
    with_busy = _propose(normal + busy)
    without = _propose(normal)
    assert with_busy.window == without.window == "07:15"
    assert "nicht gezählt" in with_busy.reason
    # The same late readings without the appointment do pull the median later.
    late = [Reading(r.kind, r.day, r.day_type, r.read_minutes) for r in busy]
    assert _propose(normal + late * 2, current="08:45").window == "09:00"
    assert _propose(normal + busy, current="08:45").window == "08:30"
    # Only busy days: nothing to learn from.
    assert not _propose(_readings([11 * 60] * 9, busy=True)).changed


def test_the_cutoff_moves_with_the_window() -> None:
    assert delivery_times.shifted_cutoff("12:30", "10:30", "12:45") == "10:45"
    assert delivery_times.shifted_cutoff("07:00", None, "07:30") is None


def test_exploration_is_deterministic_marked_and_inside_the_limits() -> None:
    settings = _settings(vanta_delivery_explore_share=0.5)
    days = [date(2030, 3, 1) + timedelta(days=i) for i in range(60)]
    first = [delivery_times.exploration(1, "morning", d, "07:00", "07:00", settings) for d in days]
    assert first == [
        delivery_times.exploration(1, "morning", d, "07:00", "07:00", settings) for d in days
    ]
    explored = [x for x in first if x[1] != 0]
    assert 10 < len(explored) < 50
    for window, offset in explored:
        assert abs(offset) <= 20
        assert delivery_times.to_minutes(window) == 7 * 60 + offset
    none = _settings(vanta_delivery_explore_share=0)
    assert all(
        delivery_times.exploration(1, "morning", d, "07:00", "07:00", none) == ("07:00", 0)
        for d in days
    )
    # Another user has other trial days.
    other = [delivery_times.exploration(2, "morning", d, "07:00", "07:00", settings) for d in days]
    assert other != first


def test_exploration_share_is_about_ten_percent_by_default() -> None:
    settings = _settings()
    days = [date(2030, 1, 1) + timedelta(days=i) for i in range(1000)]
    explored = sum(
        delivery_times.exploration(1, "break", d, "12:30", "12:30", settings)[1] != 0 for d in days
    )
    assert 60 < explored < 140


def test_notification_and_view_ids_are_read() -> None:
    parsed = delivery_times._parse_reading("briefing-break-203003201230", NOW, TZ)
    assert parsed is not None
    assert parsed[0] == "break" and parsed[1] == date(2030, 3, 20)
    view = delivery_times._parse_reading(
        delivery_times.view_id("evening", date(2030, 3, 20)), NOW, TZ
    )
    assert view == ("evening", date(2030, 3, 20), None)
    assert delivery_times._parse_reading("briefing-morning-notadate", NOW, TZ) is None
    assert delivery_times._parse_reading("insight-123", NOW, TZ) is None


def test_settings_reject_bad_quiet_hours() -> None:
    with pytest.raises(ValueError):
        _settings(quiet_hours_start="25:00")


# --- With database -------------------------------------------------------------------------


def _read(rig_env: Env, kind: str, day: date, delivered: str, read: str, user_id: int = 1) -> None:
    """A delivered and opened notification on ``day`` (local times)."""
    # ruff: noqa: S608
    fire = f"{day:%Y%m%d}{delivered.replace(':', '')}"
    opened = datetime.combine(day, datetime.strptime(read, "%H:%M").time(), TZ).astimezone(UTC)
    rig_env.sql(
        "INSERT INTO feedback (user_id, message_id, reaction, seconds_to_open, given_at)"
        f" VALUES ({user_id}, 'briefing-{kind}-{fire}', 'opened', 60, '{opened.isoformat()}')"
    )


def _learn(rig: Rig, now: datetime = NOW) -> dict[int, delivery_times.LearnResult]:
    return asyncio.run(
        delivery_times.run_nightly(rig.factory, rig.settings, user_ids=[1, 2], now=now)
    )


def _times(rig_env: Env, user_id: int = 1) -> list[tuple[object, ...]]:
    return rig_env.sql(
        "SELECT kind, day_type, window_time, observations FROM delivery_times"
        f" WHERE user_id = {user_id} ORDER BY kind, day_type"
    )


def _weekdays(count: int) -> list[date]:
    """Weekdays before ``NOW``, newest first."""
    days: list[date] = []
    day = NOW.date() - timedelta(days=1)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return days


@db
def test_the_nightly_run_learns_in_steps_and_is_repeatable(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        _read(env, "morning", day, "07:00", "09:00")
    _learn(rig)
    assert _times(env) == [("morning", "weekday", "07:15", 8)]
    # The same night again changes nothing (one step per week).
    _learn(rig)
    assert _times(env) == [("morning", "weekday", "07:15", 8)]
    # The reason keeps naming the last change.
    assert "wandert" in str(env.sql("SELECT reason FROM delivery_times")[0][0])
    # A week later the next step follows.
    _learn(rig, NOW + timedelta(days=8))
    assert _times(env)[0][2] == "07:30"
    # Weekend days have their own value and no readings: nothing learned there.
    assert all(row[1] == "weekday" for row in _times(env))


@db
def test_too_few_readings_keep_the_start_value(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(6):
        _read(env, "morning", day, "07:00", "09:00")
    _learn(rig)
    assert _times(env) == [("morning", "weekday", "07:00", 6)]


@db
def test_an_appointment_at_delivery_time_is_not_disinterest(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    days = _weekdays(14)
    env.sql(
        "INSERT INTO data_sources (user_id, source_key, expected_interval_seconds, sensitivity)"
        " VALUES (1, 'test_calendar', 3600, 2)"
    )
    env.sql(
        "INSERT INTO raw_items (user_id, source_id, sensitivity, content_hash, content_type,"
        " payload) SELECT 1, id, 2, decode(repeat('ab', 32), 'hex'), 'text/plain', '\\x00'"
        " FROM data_sources WHERE source_key = 'test_calendar'"
    )
    raw_id = env.sql("SELECT id FROM raw_items")[0][0]
    for day in days[:7]:
        _read(env, "morning", day, "07:00", "07:40")
    for day in days[7:]:
        _read(env, "morning", day, "07:00", "11:00")
        start = datetime.combine(day, datetime.strptime("06:45", "%H:%M").time(), TZ)
        end = start + timedelta(hours=3)
        env.sql(
            "INSERT INTO calendar_events (user_id, id, event_key, starts_at, ends_at, all_day,"
            " details, raw_item_id) VALUES (1, gen_random_uuid(), decode(md5("
            f"'{day}'), 'hex'), '{start.isoformat()}', '{end.isoformat()}', false,"
            f" '\\x00', {raw_id})"
        )
    _learn(rig)
    # Only the seven normal days count: median 07:40, target 07:30, one step of 15 minutes.
    assert _times(env) == [("morning", "weekday", "07:15", 7)]


@db
def test_a_manual_time_wins_and_pauses_the_learning(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        _read(env, "morning", day, "07:00", "09:00")
    device = env.register()
    put = _call(
        env,
        device,
        "PUT",
        "/v1/briefings/schedule",
        {"kind": "morning", "window": "06:45", "cutoff": None},
    )
    assert put.status_code == 200, put.text
    assert env.sql("SELECT auto_adjust FROM briefing_schedules") == [(False,)]
    _learn(rig)
    assert _times(env) == []
    info = _call(env, device, "GET", "/v1/briefings/delivery").json()["kinds"][0]
    assert (info["current"], info["manual"], info["auto_adjust"]) == ("06:45", True, False)
    # Switching on again hands over to the learning.
    on = _call(
        env, device, "PUT", "/v1/briefings/auto-adjust", {"kind": "morning", "enabled": True}
    )
    assert on.status_code == 200, on.text
    _learn(rig)
    assert _times(env) == [("morning", "weekday", "07:15", 8)]


@db
def test_the_switch_off_stops_the_learning(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        _read(env, "morning", day, "07:00", "09:00")
    device = env.register()
    off = _call(
        env, device, "PUT", "/v1/briefings/auto-adjust", {"kind": "morning", "enabled": False}
    )
    assert off.status_code == 200, off.text
    _learn(rig)
    assert _times(env) == []
    assert (
        _call(env, device, "PUT", "/v1/briefings/auto-adjust", {"kind": "morning"}).status_code
        == 422
    )
    bad = {"kind": "morning", "enabled": True, "extra": 1}
    assert _call(env, device, "PUT", "/v1/briefings/auto-adjust", bad).status_code == 422


@db
def test_users_are_kept_apart(env: Env, tmp_path: Path) -> None:  # noqa: F811
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        _read(env, "morning", day, "07:00", "09:00", user_id=1)
        _read(env, "morning", day, "07:00", "06:40", user_id=2)
    _learn(rig)
    assert _times(env, 1) == [("morning", "weekday", "07:15", 8)]
    assert _times(env, 2) == [("morning", "weekday", "06:45", 8)]

    async def schedules(user_id: int) -> str:
        async with rig.factory() as session:
            found = await briefing.load_schedules(
                session, rig.settings, user_id=user_id, day=NOW.date()
            )
        return found["morning"].window

    assert asyncio.run(schedules(1)) == "07:15"
    assert asyncio.run(schedules(2)) == "06:45"


@db
def test_learned_time_moves_window_and_cutoff_and_is_explained(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        _read(env, "break", day, "12:30", "13:30")
    _learn(rig)
    assert _times(env) == [("break", "weekday", "12:45", 8)]

    async def schedule() -> briefing.Schedule:
        async with rig.factory() as session:
            return await briefing.load_schedule(
                session, rig.settings, user_id=1, kind="break", day=NOW.date()
            )

    found = asyncio.run(schedule())
    assert (found.window, found.cutoff) == ("12:45", "10:45")
    device = env.register()
    kinds = {
        k["kind"]: k for k in _call(env, device, "GET", "/v1/briefings/delivery").json()["kinds"]
    }
    assert kinds["break"]["start_value"] == "12:30"
    assert "Pausenbriefing" in kinds["break"]["reason"] and "13:30" in kinds["break"]["reason"]
    assert kinds["morning"]["auto_adjust"] is True


@db
def test_trial_days_are_marked_in_the_data(env: Env, tmp_path: Path) -> None:  # noqa: F811
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0.5)
    _learn(rig)
    rows = env.sql("SELECT kind, day, window_time, explored, offset_minutes FROM delivery_days")
    assert len(rows) == 2 * 3 * 2  # users, kinds, today and tomorrow
    for _, _, window, explored, offset in rows:
        assert explored == (offset != 0)
        assert explored or window in ("07:00", "12:30", "21:00")
    # The run is repeatable: same rows.
    _learn(rig)
    assert env.sql("SELECT count(*) FROM delivery_days") == [(12,)]


@db
def test_first_looks_in_the_app_count_as_readings(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = Rig(env, tmp_path, vanta_delivery_explore_share=0)
    for day in _weekdays(8):
        opened = datetime.combine(day, datetime.strptime("21:50", "%H:%M").time(), TZ).astimezone(
            UTC
        )
        env.sql(
            "INSERT INTO feedback (user_id, message_id, reaction, given_at) VALUES (1,"
            f" '{delivery_times.view_id('evening', day)}', 'opened', '{opened.isoformat()}')"
        )
    _learn(rig)
    assert _times(env) == [("evening", "weekday", "21:15", 8)]
