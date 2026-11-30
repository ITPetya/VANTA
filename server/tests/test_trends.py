"""Tests for the trend logic. All series and values are artificial.

Statistics tests need no database. Database tests need ``VANTA_TEST_DATABASE_URL`` (see
test_uploads.py) and use an empty throwaway database only.
"""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from server.config import Settings
from server.processing.trends import (
    SERIES,
    Series,
    build_daily,
    detect,
    make_plans,
    theil_sen_slope,
)
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

TODAY = date(2030, 3, 31)
TZ = ZoneInfo("UTC")
RESTING = next(s for s in SERIES if s.key == "resting_heart_rate" and not s.whoop)
HRV = next(s for s in SERIES if s.key == "hrv" and not s.whoop)
BODY = next(s for s in SERIES if s.key == "body_mass" and not s.whoop)


def _settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {"postgres_password": "unused-test-value", **changes}
    return Settings(_env_file=None, **values)


def _series(base: float, days: int, *, wobble: float = 1.0, end: date = TODAY) -> dict[date, float]:
    """Artificial values around ``base`` that alternate by +-wobble (never constant)."""
    return {
        end - timedelta(days=i): base + (wobble if i % 2 else -wobble)
        for i in range(days - 1, -1, -1)
    }


def _kinds(series: Series, values: dict[date, float], **changes: Any) -> list[str]:
    return [f.kind for f in detect(series, "test", values, TODAY, _settings(**changes))]


def test_stable_series_yields_nothing() -> None:
    assert _kinds(RESTING, _series(52, 30)) == []


def test_jump_yields_a_spike() -> None:
    values = _series(52, 30)
    values[TODAY] = 64
    findings = detect(RESTING, "test", values, TODAY, _settings())
    assert [f.kind for f in findings] == ["spike"]
    assert "Ruhepuls" in findings[0].text and "über deinem Normalwert von 52" in findings[0].text


def test_favourable_direction_is_not_reported() -> None:
    values = _series(52, 30)
    values[TODAY] = 40  # resting heart rate far lower is not unfavourable
    assert _kinds(RESTING, values) == []
    hrv = _series(60, 30)
    hrv[TODAY] = 90  # HRV far higher is not unfavourable either
    assert _kinds(HRV, hrv) == []
    hrv[TODAY] = 30
    assert _kinds(HRV, hrv) == ["spike"]


def test_three_days_on_one_side_yield_a_streak_with_numbers() -> None:
    values = _series(52, 30)
    for i in range(3):
        values[TODAY - timedelta(days=i)] = 58 + (i % 2)
    findings = detect(RESTING, "test", values, TODAY, _settings())
    assert [f.kind for f in findings] == ["streak"]
    assert findings[0].period_start == TODAY - timedelta(days=2)
    assert (
        "seit 3 Tagen" in findings[0].text and "Schläge über deinem Normalwert" in findings[0].text
    )


def test_gap_breaks_the_streak() -> None:
    values = _series(52, 30)
    values[TODAY] = 58
    values[TODAY - timedelta(days=2)] = 58
    del values[TODAY - timedelta(days=1)]
    assert "streak" not in _kinds(RESTING, values)


def test_slow_trend_yields_a_trend() -> None:
    values = _series(52, 30)
    for i in range(10):  # +0.6 bpm per day over the last ten days, no single outlier
        values[TODAY - timedelta(days=9 - i)] = 52 + 0.6 * i + (0.3 if i % 2 else -0.3)
    # A strong lasting deviation would be reported as a streak instead (higher threshold here).
    findings = detect(RESTING, "test", values, TODAY, _settings(trend_streak_z=5))
    assert [f.kind for f in findings] == ["trend"]
    assert "steigt" in findings[0].text


def test_too_little_data_yields_no_statement() -> None:
    values = _series(52, 10)
    values[TODAY] = 80
    assert _kinds(RESTING, values) == []
    assert _kinds(RESTING, {}) == []


def test_old_data_yields_no_statement() -> None:
    values = _series(52, 30, end=TODAY - timedelta(days=5))
    values[TODAY - timedelta(days=5)] = 80
    assert _kinds(RESTING, values) == []


def test_thresholds_come_from_settings() -> None:
    values = _series(52, 30)
    values[TODAY] = 56
    assert _kinds(RESTING, values) == []
    assert "spike" in _kinds(RESTING, values, trend_spike_z=1.5)
    with pytest.raises(ValueError):
        _settings(trend_min_days=30, trend_window_days=28)


def test_daily_values_do_not_mix_alternatives() -> None:
    sleep = next(s for s in SERIES if s.key == "sleep_total" and not s.whoop)
    day = datetime(2030, 3, 30, tzinfo=UTC)
    night = datetime(2030, 3, 29, 22, 0, tzinfo=UTC)
    rows = [
        ("daily_sleep_duration", day, 7 * 3600.0),
        ("sleep_core", night, 3600.0),  # same wake day: the daily value wins, no double count
        ("sleep_deep", night + timedelta(hours=1), 3600.0),
    ]
    assert build_daily(sleep, rows, TZ) == {date(2030, 3, 30): 7 * 3600.0}
    samples = build_daily(sleep, rows[1:], TZ)
    assert samples == {date(2030, 3, 30): 7200.0}  # evening sleep belongs to the next day


def test_theil_sen_ignores_single_outlier() -> None:
    points = [(i, float(i)) for i in range(10)]
    points[4] = (4, 100.0)
    assert theil_sen_slope(points) == pytest.approx(1.0)


def _weights(last_age: int) -> dict[date, float]:
    """Artificial weight every third day over 60 days; the newest value is ``last_age`` old."""
    end = TODAY - timedelta(days=last_age)
    return {end - timedelta(days=3 * i): 80 + (0.3 if i % 2 else -0.3) for i in range(20)}


def test_weight_with_gaps_is_evaluated_per_series_limits() -> None:
    values = _weights(last_age=8)
    values[max(values)] = 86  # newest value far above the normal value
    # Global settings would say "too old" (2 days) and "too few days" (14): not for weight.
    assert [f.kind for f in detect(BODY, "test", values, TODAY, _settings())] == ["spike"]
    # Older than the series limit of 10 days: no statement.
    assert detect(BODY, "test", _weights(last_age=12), TODAY, _settings()) == []
    # Fewer than 6 days in the window: no statement.
    few = dict(sorted(_weights(last_age=1).items())[-6:])
    assert detect(BODY, "test", few, TODAY, _settings()) == []


def test_other_series_keep_the_global_limits() -> None:
    values = _series(52, 30, end=TODAY - timedelta(days=5))
    values[TODAY - timedelta(days=5)] = 80
    assert _kinds(RESTING, values) == []
    assert "spike" in _kinds(RESTING, values, trend_max_age_days=7)


def _rows(metric: str, values: dict[date, float]) -> list[tuple[str, datetime, float]]:
    return [(metric, datetime.combine(d, datetime.min.time(), UTC), v) for d, v in values.items()]


def _plans(rows: dict[tuple[str, bool], list[tuple[str, datetime, float]]]) -> dict[Any, str]:
    return {(p.series.key, p.origin): p.skip for p in make_plans(rows, TZ, _settings())}


def test_unknown_is_skipped_only_when_another_origin_exists() -> None:
    days = _series(52, 20)
    both = {
        ("Testgeraet", False): _rows("daily_resting_heart_rate", days),
        ("unknown", False): _rows("daily_resting_heart_rate", days),
    }
    plans = _plans(both)
    assert plans[("resting_heart_rate", "Testgeraet")] == ""
    assert "unknown" in plans[("resting_heart_rate", "unknown")]
    # Only unknown: it is evaluated. Another type with a known origin does not matter.
    only = {
        ("unknown", False): _rows("daily_resting_heart_rate", days),
        ("Testgeraet", False): _rows("daily_hrv", days),
    }
    assert _plans(only)[("resting_heart_rate", "unknown")] == ""


def test_whoop_healthkit_origin_is_skipped_for_api_types_only() -> None:
    days = _series(52, 20)
    rows = {
        ("WHOOP", False): _rows("daily_resting_heart_rate", days) + _rows("daily_hrv", days),
        ("whoop", True): _rows("resting_heart_rate", days),
    }
    plans = _plans(rows)
    assert "WHOOP-API" in plans[("resting_heart_rate", "WHOOP")]
    assert plans[("resting_heart_rate", "whoop")] == ""  # the API series itself is evaluated
    assert plans[("hrv", "WHOOP")] == ""  # SDNN is not delivered by the API
    # The origin name is a setting, matched without regard to case.
    other = make_plans(rows, TZ, _settings(trend_whoop_healthkit_origin="Anderer Name"))
    assert {p.origin: p.skip for p in other if p.series.key == "resting_heart_rate"}["WHOOP"] == ""


def test_whoop_profile_weight_is_not_a_measurement() -> None:
    rows = {("whoop", True): _rows("body_mass", _series(80, 20))}
    assert "Profilangabe" in _plans(rows)[("body_mass", "whoop")]
    whoop_body = next(s for s in SERIES if s.key == "body_mass" and s.whoop)
    assert (
        detect(whoop_body, "whoop", _series(80, 30, wobble=0.2) | {TODAY: 95}, TODAY, _settings())
        == []
    )


def test_running_whoop_cycle_yields_no_values() -> None:
    from server.processing.whoop import rows_for

    fetched = datetime(2030, 3, 31, 8, 0, tzinfo=UTC)
    running = {
        "start": "2030-03-31T04:00:00Z",
        "end": None,
        "score_state": "SCORED",
        "score": {"strain": 0.4, "kilojoule": 300.0},
    }
    assert rows_for("cycle", running, fetched)[1] == []
    assert rows_for("cycle", {k: v for k, v in running.items() if k != "end"}, fetched)[1] == []
    finished = {**running, "end": "2030-04-01T04:00:00Z", "score": {"strain": 11.2}}
    assert rows_for("cycle", finished, fetched)[1] == [("day_strain", 11.2, "strain")]


# Database tests.
USER_B = "INSERT INTO users (display_name) VALUES ('Testnutzer B')"


def _seed(
    env: Env,
    user_id: int,
    metric: str,
    values: dict[date, float],
    origin: str = "Testgeraet",
) -> None:
    env.sql(
        "INSERT INTO data_sources (user_id, source_key, expected_interval_seconds, sensitivity)"
        f" VALUES ({user_id}, 'seed', 3600, 3) ON CONFLICT DO NOTHING"
    )
    for day, value in values.items():
        env.sql(
            "INSERT INTO measurements (user_id, source_id, metric_type, origin, time, value,"
            f" unit, sensitivity) SELECT {user_id}, id, '{metric}', '{origin}',"
            f" '{day.isoformat()}T00:00:00+00', {value}, 'bpm', 3 FROM data_sources"
            f" WHERE user_id = {user_id} AND source_key = 'seed'"
        )


def _run(env: Env, user_id: int = 1) -> tuple[int, int]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from server.api.uploads import get_upload_encryptor
    from server.config import get_settings
    from server.processing.trends import run_trends

    encryptor = env.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]

    async def go() -> tuple[int, int]:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            result = await run_trends(
                async_sessionmaker(engine, expire_on_commit=False),
                encryptor,
                get_settings(),
                user_id=user_id,
                now=datetime(2030, 3, 31, 12, 0, tzinfo=UTC),
            )
            return result.checked, result.created
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _get(env: Env, device: int, path: str) -> Any:
    headers = env.signed(device, method="GET", path=path, body=b"")
    return env.client.get(path, headers=headers)


def _spike_values() -> dict[date, float]:
    values = _series(52, 30)
    values[TODAY] = 66
    return values


@db
def test_run_is_idempotent_and_reports_to_monitoring(env: Env) -> None:
    _seed(env, 1, "daily_resting_heart_rate", _spike_values())
    assert _run(env) == (1, 1)
    assert _run(env) == (1, 0)  # second run: no duplicates
    assert env.sql("SELECT count(*) FROM insights") == [(1,)]
    # Stored encrypted: the explanation is not readable in the table.
    content = env.sql("SELECT content FROM insights")[0][0]
    assert isinstance(content, memoryview | bytes)
    content = bytes(content)
    assert b"Ruhepuls" not in content
    row = env.sql(
        "SELECT last_success_at IS NOT NULL, last_error FROM data_sources"
        " WHERE source_key = 'trends'"
    )
    assert row == [(True, None)]


@db
def test_stable_data_creates_no_insight(env: Env) -> None:
    _seed(env, 1, "daily_resting_heart_rate", _series(52, 30))
    assert _run(env) == (1, 0)
    assert env.sql("SELECT count(*) FROM insights") == [(0,)]


@db
def test_origins_are_separate_series(env: Env) -> None:
    # Apple SDNN and WHOOP RMSSD never mix: each has its own series and its own normal value.
    _seed(env, 1, "daily_hrv", _series(60, 30), origin="Testgeraet")
    _seed(env, 1, "hrv_rmssd", _series(120, 30), origin="whoop")
    assert _run(env) == (2, 0)


@db
def test_endpoints_return_own_data_and_acknowledge(env: Env) -> None:
    device = env.register()
    _seed(env, 1, "daily_resting_heart_rate", _spike_values())
    _run(env)
    response = _get(env, device, "/v1/insights")
    assert response.status_code == 200
    items = response.json()["insights"]
    assert len(items) == 1 and items[0]["status"] == "new"
    assert items[0]["kind"] == "spike" and "Ruhepuls" in items[0]["text"]

    body = {"ids": [items[0]["id"], str(uuid.uuid4())]}
    first = post(env, device, "/v1/insights/seen", body)
    assert first.status_code == 200 and first.json() == {"seen_ids": [items[0]["id"]]}
    assert post(env, device, "/v1/insights/seen", body).json() == first.json()  # repeatable
    assert _get(env, device, "/v1/insights?status=new").json() == {"insights": []}
    assert len(_get(env, device, "/v1/insights?status=seen").json()["insights"]) == 1


@db
def test_users_are_separated(env: Env) -> None:
    env.sql(USER_B)
    device = env.register()  # belongs to user 1
    _seed(env, 2, "daily_resting_heart_rate", _spike_values())
    assert _run(env, user_id=2) == (1, 1)
    assert _get(env, device, "/v1/insights").json() == {"insights": []}
    foreign = env.sql("SELECT id FROM insights WHERE user_id = 2")[0][0]
    response = post(env, device, "/v1/insights/seen", {"ids": [str(foreign)]})
    assert response.json() == {"seen_ids": []}
    assert env.sql("SELECT status FROM insights WHERE user_id = 2") == [("new",)]


@db
def test_requests_need_signature_and_valid_input(env: Env) -> None:
    assert env.client.get("/v1/insights").status_code == 401
    assert (
        env.client.post("/v1/insights/seen", json={"ids": [str(uuid.uuid4())]}).status_code == 401
    )
    device = env.register()
    some_id = str(uuid.uuid4())
    bodies: list[dict[str, Any]] = [
        {"ids": []},
        {"ids": ["not-a-uuid"]},
        {"ids": [str(uuid.uuid4()) for _ in range(101)]},
        {"ids": [some_id], "extra": 1},
        {},
    ]
    for body in bodies:
        assert post(env, device, "/v1/insights/seen", body).status_code == 422
    for query in ("limit=0", "limit=101", "status=other"):
        assert _get(env, device, f"/v1/insights?{query}").status_code == 422
    assert env.sql("SELECT count(*) FROM insights") == [(0,)]


@db
def test_summary_explains_each_series(env: Env) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from server.config import get_settings
    from server.processing.trends import summarise

    _seed(env, 1, "daily_resting_heart_rate", _spike_values())
    _seed(env, 1, "daily_hrv", {TODAY: 60.0})

    async def go() -> list[Any]:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            async with async_sessionmaker(engine)() as session:
                return await summarise(
                    session,
                    get_settings(),
                    user_id=1,
                    now=datetime(2030, 3, 31, 12, 0, tzinfo=UTC),
                )
        finally:
            await engine.dispose()

    rows = {r.label: r for r in asyncio.run(go())}
    assert len(rows) == 2
    evaluated = [r for r in rows.values() if r.reason == "ausgewertet"]
    assert len(evaluated) == 1
    assert evaluated[0].median == 52
    assert evaluated[0].badness is not None and evaluated[0].badness > 3
    assert [r.reason for r in rows.values() if r is not evaluated[0]][0].startswith("zu wenig")
    # Explaining stores nothing.
    assert env.sql("SELECT count(*) FROM insights") == [(0,)]


def test_once_uses_a_single_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: two asyncio.run calls broke the cached engine ("attached to a different loop").
    from server.processing import trends_cli
    from server.processing.trends import TrendResult

    loops: list[object] = []

    async def fake_trends(settings: object) -> Any:
        loops.append(asyncio.get_running_loop())
        return TrendResult(checked=0, created=0)

    async def fake_sensors(settings: object) -> Any:
        loops.append(asyncio.get_running_loop())
        return type("R", (), {"checked": 0, "created": 0, "resolved": 0})()

    monkeypatch.setattr(trends_cli, "run_once", fake_trends)
    monkeypatch.setattr(trends_cli, "run_sensors", fake_sensors)
    asyncio.run(trends_cli.once(object()))  # type: ignore[arg-type]
    assert len(loops) == 2 and loops[0] is loops[1]


def _run_cleanup(env: Env, user_id: int = 1, *, dry_run: bool = False) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from server.processing.cleanup import count_unknown_duplicates, remove_unknown_duplicates

    async def go() -> int:
        engine = create_async_engine(
            env.sync_url.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        try:
            async with async_sessionmaker(engine)() as session:
                if dry_run:
                    return await count_unknown_duplicates(session, user_id=user_id)
                count = await remove_unknown_duplicates(session, user_id=user_id)
                await session.commit()
                return count
        finally:
            await engine.dispose()

    return asyncio.run(go())


@db
def test_cleanup_removes_only_real_unknown_duplicates_and_is_repeatable(env: Env) -> None:
    env.sql(USER_B)
    day, other = date(2030, 3, 30), date(2030, 3, 29)
    _seed(env, 1, "daily_resting_heart_rate", {day: 50.0}, origin="unknown")
    _seed(env, 1, "daily_resting_heart_rate", {day: 50.0}, origin="HealthKit Testwert")
    _seed(env, 1, "daily_resting_heart_rate", {other: 51.0}, origin="unknown")  # only unknown
    _seed(env, 1, "daily_hrv", {day: 60.0}, origin="unknown")  # other type: no twin
    _seed(env, 1, "daily_hrv", {other: 60.0}, origin="Testgeraet")  # other day: no twin
    _seed(env, 2, "daily_resting_heart_rate", {day: 50.0}, origin="unknown")
    _seed(env, 2, "daily_resting_heart_rate", {day: 50.0}, origin="Testgeraet")  # user B

    assert _run_cleanup(env, dry_run=True) == 1
    assert env.sql("SELECT count(*) FROM measurements") == [(7,)]  # dry run deletes nothing
    assert _run_cleanup(env) == 1
    assert _run_cleanup(env) == 0  # repeating changes nothing
    left = env.sql("SELECT user_id, metric_type, origin FROM measurements ORDER BY 1, 2, 3")
    assert (1, "daily_resting_heart_rate", "unknown") in left  # the one without a twin
    assert sum(1 for r in left if r[0] == 1) == 4
    assert sum(1 for r in left if r[0] == 2) == 2  # other user untouched


@db
def test_unknown_and_known_origin_yield_one_insight(env: Env) -> None:
    _seed(env, 1, "daily_resting_heart_rate", _spike_values(), origin="HealthKit Testwert")
    _seed(env, 1, "daily_resting_heart_rate", _spike_values(), origin="unknown")
    assert _run(env) == (1, 1)  # unknown skipped: one series, one finding
    assert env.sql("SELECT origin FROM insights") == [("HealthKit Testwert",)]
