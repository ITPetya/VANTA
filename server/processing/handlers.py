"""Job handlers: raw upload entries to time series values and feedback rows.

Handlers are idempotent (``ON CONFLICT DO NOTHING``), so a repeated run changes nothing.
``process_pending`` claims jobs one by one; a failing job goes through the retry and error
queue logic of ``queue.py``.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.crypto import Encryptor
from server.db.models import Feedback, Measurement, RawItem
from server.ingest.calendar import CALENDAR_JOB
from server.ingest.lab import LAB_JOB
from server.ingest.mail import MAIL_JOB
from server.ingest.news import NEWS_JOB
from server.ingest.news_events import EVENT_JOB as NEWS_EVENT_JOB
from server.ingest.news_shared import SHARED_JOB as NEWS_SHARED_JOB
from server.ingest.untis import UNTIS_JOB
from server.ingest.uploads import (
    DAILY_JOB,
    FEEDBACK_JOB,
    HEALTH_JOB,
    DailyEntry,
    FeedbackEntry,
    HealthEntry,
    SleepStage,
)
from server.ingest.whoop import WHOOP_JOB
from server.processing import queue
from server.processing.calendar import handle_calendar
from server.processing.lab import handle_lab
from server.processing.mail import handle_mail
from server.processing.news import handle_news, handle_news_event, handle_news_shared
from server.processing.untis import handle_untis
from server.processing.whoop import handle_whoop

logger = logging.getLogger("vanta.processing")

_UNITS = {
    "heartRate": ("heart_rate", "bpm"),
    "restingHeartRate": ("resting_heart_rate", "bpm"),
    "hrv": ("hrv", "ms"),
    "bodyMass": ("body_mass", "kg"),
    "steps": ("steps", "count"),
    "bloodGlucose": ("blood_glucose", "mg/dL"),
    "bodyFatPercentage": ("body_fat_percentage", "%"),
    "leanBodyMass": ("lean_body_mass", "kg"),
    "bmi": ("bmi", "kg/m2"),
    "respiratoryRate": ("respiratory_rate", "1/min"),
    "oxygenSaturation": ("oxygen_saturation", "%"),
    "activeEnergy": ("active_energy", "kcal"),
}

# Daily values: (metric, statistic) -> (metric type, unit). The prefix ``daily_`` keeps them
# apart from single values (a daily mean never mixes with minute values of the same type).
_DAILY_TYPES = {
    ("bodyMass", "avg"): ("daily_body_mass", "kg"),
    ("bodyFatPercentage", "avg"): ("daily_body_fat_percentage", "%"),
    ("restingHeartRate", "avg"): ("daily_resting_heart_rate", "bpm"),
    ("hrv", "avg"): ("daily_hrv", "ms"),
    ("respiratoryRate", "avg"): ("daily_respiratory_rate", "1/min"),
    ("oxygenSaturation", "avg"): ("daily_oxygen_saturation", "%"),
    ("steps", "sum"): ("daily_steps", "count"),
    ("activeEnergy", "sum"): ("daily_active_energy", "kcal"),
    ("sleepDuration", "sum"): ("daily_sleep_duration", "s"),
    ("bloodGlucose", "avg"): ("daily_blood_glucose_mean", "mg/dL"),
    ("bloodGlucose", "min"): ("daily_blood_glucose_min", "mg/dL"),
    ("bloodGlucose", "max"): ("daily_blood_glucose_max", "mg/dL"),
}

# Stored when the app sent no source (older app versions).
UNKNOWN_ORIGIN = "unknown"


async def _load(
    session: AsyncSession, encryptor: Encryptor, user_id: int, raw_id: int
) -> tuple[RawItem, bytes]:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_id} not found")
    return raw, encryptor.decrypt(user_id, raw.sensitivity, raw.payload)


async def handle_health(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw, plain = await _load(session, encryptor, user_id, raw_item_id)
    entry = HealthEntry.model_validate_json(plain)
    # (metric type, value, unit) rows of this entry; workouts yield duration and energy.
    rows: list[tuple[str, float, str]]
    if entry.metric == "sleep":
        stage = SleepStage(int(entry.value)).name.lower()
        rows = [(f"sleep_{stage}", (entry.end - entry.start).total_seconds(), "s")]
    elif entry.metric == "workout":
        activity = int(entry.value)
        rows = [(f"workout_{activity}", (entry.end - entry.start).total_seconds(), "s")]
        if entry.energy_kcal is not None:
            rows.append((f"workout_energy_{activity}", entry.energy_kcal, "kcal"))
    else:
        metric, unit = _UNITS[entry.metric]
        rows = [(metric, entry.value, unit)]
    # The origin is part of the key: several sources may report the same type at the same
    # time and none overwrites another. Readers pick one source per type (no double counting).
    for metric_type, value, unit in rows:
        await session.execute(
            insert(Measurement)
            .values(
                user_id=user_id,
                source_id=raw.source_id,
                metric_type=metric_type,
                origin=entry.source or UNKNOWN_ORIGIN,
                time=entry.start,
                value=value,
                unit=unit,
                sensitivity=raw.sensitivity,
                raw_item_id=raw.id,
            )
            .on_conflict_do_nothing()
        )


async def handle_daily(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw, plain = await _load(session, encryptor, user_id, raw_item_id)
    entry = DailyEntry.model_validate_json(plain)
    metric_type, unit = _DAILY_TYPES[(entry.metric, entry.stat)]
    # One value per day, type and source: the primary key makes a repeated import harmless.
    await session.execute(
        insert(Measurement)
        .values(
            user_id=user_id,
            source_id=raw.source_id,
            metric_type=metric_type,
            origin=entry.source or UNKNOWN_ORIGIN,
            time=datetime(entry.day.year, entry.day.month, entry.day.day, tzinfo=UTC),
            value=entry.value,
            unit=unit,
            sensitivity=raw.sensitivity,
            raw_item_id=raw.id,
        )
        .on_conflict_do_nothing()
    )


async def handle_feedback(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw, plain = await _load(session, encryptor, user_id, raw_item_id)
    entry = FeedbackEntry.model_validate_json(plain)
    statement = insert(Feedback).values(
        user_id=user_id,
        message_id=entry.notification_id,
        reaction=entry.event,
        seconds_to_open=entry.seconds_to_open,
        given_at=entry.event_date,
    )
    if entry.event in ("useful", "not_useful"):
        # A rating can change back and forth: the newest time wins, so "the latest rating"
        # (feed) stays right. Repeating the same entry changes nothing (greatest is stable).
        statement = statement.on_conflict_do_update(
            index_elements=["user_id", "message_id", "reaction"],
            set_={"given_at": func.greatest(Feedback.given_at, statement.excluded.given_at)},
        )
    else:
        statement = statement.on_conflict_do_nothing(
            index_elements=["user_id", "message_id", "reaction"]
        )
    await session.execute(statement)


Handler = Callable[..., object]
HANDLERS = {
    HEALTH_JOB: handle_health,
    DAILY_JOB: handle_daily,
    FEEDBACK_JOB: handle_feedback,
    WHOOP_JOB: handle_whoop,
    LAB_JOB: handle_lab,
    MAIL_JOB: handle_mail,
    NEWS_JOB: handle_news,
    NEWS_EVENT_JOB: handle_news_event,
    NEWS_SHARED_JOB: handle_news_shared,
    CALENDAR_JOB: handle_calendar,
    UNTIS_JOB: handle_untis,
}


async def process_pending(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    *,
    user_id: int,
    limit: int = 1000,
) -> int:
    """Run due jobs of the user. Returns the number of jobs finished successfully."""
    done = 0
    for _ in range(limit):
        async with factory() as session:
            job = await queue.claim_next(session, user_id=user_id)
            await session.commit()
            if job is None:
                break
            try:
                handler = HANDLERS.get(job.job_type)
                if handler is None:
                    raise LookupError(f"no handler for job type {job.job_type}")
                await handler(session, encryptor, user_id=user_id, raw_item_id=job.raw_item_id)
                await queue.complete(session, user_id=user_id, job_id=job.id)
                await session.commit()
                done += 1
            except Exception as exc:  # noqa: BLE001 - any failure goes to the error queue
                await session.rollback()
                logger.warning("job %s failed: %s", job.id, type(exc).__name__)
                # Only the exception type: messages could contain payload content.
                await queue.fail(session, user_id=user_id, job_id=job.id, error=type(exc).__name__)
                await session.commit()
    return done
