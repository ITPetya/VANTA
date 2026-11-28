"""Job handlers: raw upload entries to time series values and feedback rows.

Handlers are idempotent (``ON CONFLICT DO NOTHING``), so a repeated run changes nothing.
``process_pending`` claims jobs one by one; a failing job goes through the retry and error
queue logic of ``queue.py``.
"""

import logging
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.crypto import Encryptor
from server.db.models import Feedback, Measurement, RawItem
from server.ingest.uploads import (
    FEEDBACK_JOB,
    HEALTH_JOB,
    FeedbackEntry,
    HealthEntry,
    SleepStage,
)
from server.processing import queue

logger = logging.getLogger("vanta.processing")

_UNITS = {
    "heartRate": ("heart_rate", "bpm"),
    "restingHeartRate": ("resting_heart_rate", "bpm"),
    "hrv": ("hrv", "ms"),
    "bodyMass": ("body_mass", "kg"),
    "steps": ("steps", "count"),
}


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
    if entry.metric == "sleep":
        metric = f"sleep_{SleepStage(int(entry.value)).name.lower()}"
        value, unit = (entry.end - entry.start).total_seconds(), "s"
    else:
        metric, unit = _UNITS[entry.metric]
        value = entry.value
    await session.execute(
        insert(Measurement)
        .values(
            user_id=user_id,
            source_id=raw.source_id,
            metric_type=metric,
            time=entry.start,
            value=value,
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
    await session.execute(
        insert(Feedback)
        .values(
            user_id=user_id,
            message_id=entry.notification_id,
            reaction=entry.event,
            seconds_to_open=entry.seconds_to_open,
            given_at=entry.event_date,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "message_id", "reaction"])
    )


Handler = Callable[..., object]
HANDLERS = {HEALTH_JOB: handle_health, FEEDBACK_JOB: handle_feedback}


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
