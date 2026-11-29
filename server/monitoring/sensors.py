"""Sensor monitoring per measurement type and origin (see docs/SENSOREN.md).

The source level monitoring only knows that an upload ran. Here we check that the expected
values per measurement type and origin actually arrive. Silence is an error, but only for
what was delivered at least once: a type the user never had is never reported.

``evaluate`` reads the newest value per type and origin (and is shared by the status and
the check), ``check_sensors`` stores the findings (kind ``sensor_missing`` in ``insights``)
and closes them again when values return.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import Insight, Measurement
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success

logger = logging.getLogger("vanta.sensors")

SOURCE_KEY = "sensors"
KIND = "sensor_missing"
HEALTH_LEVEL = 3
WHOOP_ORIGIN = "whoop"
DEFAULT_HINT = "Sensor prüfen"


class SensorExpectation(BaseModel):
    """Expected frequency of one measurement type (all origins of one kind)."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    # German name used in the message, e.g. "Blutzuckerwerte".
    label: str = Field(min_length=1, max_length=60)
    # Measurement types of the time series; the newest value of any of them counts.
    types: list[str] = Field(min_length=1, max_length=20)
    # True: only origin "whoop". False: every other origin, each one on its own.
    whoop: bool = False
    expected_hours: int = Field(ge=1, le=24 * 365)
    enabled: bool = True
    hint: str = Field(default=DEFAULT_HINT, max_length=100)


def _entry(
    key: str, label: str, types: list[str], hours: int, *, whoop: bool = False, hint: str = ""
) -> SensorExpectation:
    return SensorExpectation(
        key=key,
        label=label,
        types=types,
        whoop=whoop,
        expected_hours=hours,
        hint=hint or DEFAULT_HINT,
    )


# Start values, used when no file is configured (same content as config.example/sensors.json).
DEFAULT_EXPECTATIONS: tuple[SensorExpectation, ...] = (
    _entry("heart_rate", "Herzfrequenzwerte", ["heart_rate"], 6, hint="Uhr tragen und prüfen"),
    _entry(
        "sleep",
        "Schlafdaten",
        ["sleep_core", "sleep_deep", "sleep_rem", "sleep_asleep_unspecified"],
        36,
        hint="Uhr nachts tragen",
    ),
    _entry("blood_glucose", "Blutzuckerwerte", ["blood_glucose"], 6, hint="Sensor prüfen"),
    _entry("body_mass", "Gewichtswerte", ["body_mass"], 7 * 24, hint="Waage synchronisieren"),
    _entry(
        "whoop_sleep",
        "WHOOP-Schlafdaten",
        ["sleep_light", "sleep_deep", "sleep_rem"],
        36,
        whoop=True,
        hint="WHOOP-Band tragen und Verbindung prüfen",
    ),
    _entry(
        "whoop_recovery",
        "WHOOP-Recovery-Werte",
        ["recovery_score"],
        36,
        whoop=True,
        hint="WHOOP-Band tragen und Verbindung prüfen",
    ),
)


def load_expectations(path: Path | None) -> list[SensorExpectation]:
    """Expectations from the JSON file (replaces the start values), else the start values.

    A broken file raises: a monitoring that silently falls back would hide the mistake.
    """
    if path is None:
        return list(DEFAULT_EXPECTATIONS)
    data = json.loads(path.read_text(encoding="utf-8"))
    items = [SensorExpectation.model_validate(item) for item in data["sensors"]]
    keys = [item.key for item in items]
    if len(set(keys)) != len(keys):
        raise ValueError("sensor keys must be unique")
    return items


@dataclass(frozen=True)
class SensorStatus:
    metric: str
    label: str
    hint: str
    origin: str
    online: bool
    last_value_at: datetime
    expected_hours: int


def evaluate(
    expectation: SensorExpectation,
    newest: dict[str, datetime],
    now: datetime,
    give_up_days: int,
) -> list[SensorStatus]:
    """Status per origin from the newest value time per origin (pure function).

    An origin silent for longer than ``give_up_days`` counts as given up (e.g. a replaced
    watch) and is no longer monitored.
    """
    result = []
    for origin, last in sorted(newest.items()):
        if (origin == WHOOP_ORIGIN) != expectation.whoop:
            continue
        age = now - last
        if age > timedelta(days=give_up_days):
            continue
        result.append(
            SensorStatus(
                metric=expectation.key,
                label=expectation.label,
                hint=expectation.hint,
                origin=origin,
                online=age <= timedelta(hours=expectation.expected_hours),
                last_value_at=last,
                expected_hours=expectation.expected_hours,
            )
        )
    return result


async def collect_sensor_status(
    session: AsyncSession,
    expectations: Sequence[SensorExpectation],
    *,
    user_id: int,
    give_up_days: int,
    now: datetime,
) -> list[SensorStatus]:
    """Status of all enabled expectations for one user. Only types delivered before count."""
    result: list[SensorStatus] = []
    for expectation in expectations:
        if not expectation.enabled:
            continue
        rows = await session.execute(
            select(Measurement.origin, func.max(Measurement.time))
            .where(
                Measurement.user_id == user_id,
                Measurement.metric_type.in_(expectation.types),
                # A value from the future (wrong clock) must not hide a real silence.
                Measurement.time <= now,
            )
            .group_by(Measurement.origin)
        )
        newest = {origin: time for origin, time in rows.tuples()}
        result.extend(evaluate(expectation, newest, now, give_up_days))
    return result


def _duration_text(age: timedelta) -> str:
    hours = int(age.total_seconds() // 3600)
    if hours < 48:
        return f"{max(hours, 1)} Stunden" if hours != 1 else "1 Stunde"
    days = age.days
    return f"{days} Tagen"


def message(sensor: SensorStatus, now: datetime) -> str:
    """German message, e.g. "Seit 2 Tagen keine Blutzuckerwerte, Sensor prüfen."."""
    text = f"Seit {_duration_text(now - sensor.last_value_at)} keine {sensor.label}, {sensor.hint}"
    if sensor.origin != WHOOP_ORIGIN:
        text += f" (Herkunft: {sensor.origin})"
    return text + "."


@dataclass(frozen=True)
class SensorResult:
    checked: int
    created: int
    resolved: int


async def check_sensors(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    expectations: Sequence[SensorExpectation] | None = None,
    now: datetime | None = None,
) -> SensorResult:
    """Create one finding per outage and close findings of sensors that deliver again.

    Repeating the run changes nothing: an open finding for the same type and origin blocks
    a new one, and the unique key of ``insights`` backs that up.
    """
    now = now or datetime.now(UTC)
    if expectations is None:
        expectations = load_expectations(settings.vanta_sensor_config_path)
    tz = ZoneInfo(settings.vanta_timezone)
    sensors = await collect_sensor_status(
        session,
        expectations,
        user_id=user_id,
        give_up_days=settings.sensor_give_up_days,
        now=now,
    )
    created = resolved = 0
    for sensor in sensors:
        open_id = await session.scalar(
            select(Insight.id)
            .where(
                Insight.user_id == user_id,
                Insight.kind == KIND,
                Insight.metric == sensor.metric,
                Insight.origin == sensor.origin,
                Insight.resolved_at.is_(None),
            )
            .limit(1)
        )
        if sensor.online:
            if open_id is not None:
                await session.execute(
                    update(Insight)
                    .where(
                        Insight.user_id == user_id,
                        Insight.kind == KIND,
                        Insight.metric == sensor.metric,
                        Insight.origin == sensor.origin,
                        Insight.resolved_at.is_(None),
                    )
                    .values(resolved_at=now)
                )
                resolved += 1
            continue
        if open_id is not None:
            continue
        last_day: date = sensor.last_value_at.astimezone(tz).date()
        content = json.dumps(
            {"text": message(sensor, now), "last_value_at": sensor.last_value_at.isoformat()},
            ensure_ascii=False,
        ).encode()
        inserted = await session.scalar(
            insert(Insight)
            .values(
                user_id=user_id,
                id=uuid4(),
                kind=KIND,
                metric=sensor.metric,
                origin=sensor.origin,
                # Both days are the day of the last value: one finding per outage, whatever
                # the run time is.
                period_start=last_day,
                period_end=last_day,
                severity=2,
                content=encryptor.encrypt(user_id, HEALTH_LEVEL, content),
            )
            .on_conflict_do_nothing()
            .returning(Insight.id)
        )
        if inserted is not None:
            created += 1
    return SensorResult(checked=len(sensors), created=created, resolved=resolved)


async def run_sensor_check(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    expectations: Sequence[SensorExpectation] | None = None,
    now: datetime | None = None,
) -> SensorResult:
    """One run for one user, reported to the self monitoring as source ``sensors``."""
    async with factory() as session:
        try:
            await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            result = await check_sensors(
                session, encryptor, settings, user_id=user_id, expectations=expectations, now=now
            )
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            await report_failure(
                session, user_id=user_id, source_key=SOURCE_KEY, error=type(exc).__name__
            )
            await session.commit()
            raise
