"""Upload ingest for the app: HealthKit samples and notification feedback.

Schemas are strict (``extra="forbid"``, fixed types, ranges, maximum lengths). Flow per entry:
encrypt and store the raw entry, enqueue a job (``server/processing/handlers.py`` turns it
into time series values or feedback rows later). Entries are identified by the ID the app
assigned, so a repeated upload changes nothing.
"""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from enum import IntEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import DataSource
from server.monitoring.reporting import report_success
from server.processing.queue import ingest_raw_item

MAX_BATCH_SIZE = 500
MAX_ENTRY_AGE = timedelta(days=366 * 30)
MAX_FUTURE = timedelta(days=1)
MAX_SPAN = timedelta(hours=24)

HEALTH_SOURCE = "healthkit"
FEEDBACK_SOURCE = "app_feedback"
HEALTH_JOB = "health.sample"
FEEDBACK_JOB = "feedback.entry"
DAILY_JOB = "health.daily"
HEALTH_CONTENT_TYPE = "application/vnd.vanta.health-sample+json"
DAILY_CONTENT_TYPE = "application/vnd.vanta.health-daily+json"
FEEDBACK_CONTENT_TYPE = "application/vnd.vanta.feedback-entry+json"

# (expected interval in seconds, sensitivity). Health data is level 3 (SECURITY.md); the
# background delivery of HealthKit is irregular, so silence counts after a day and a half.
_SOURCES = {
    HEALTH_SOURCE: (24 * 3600, 3),
    FEEDBACK_SOURCE: (7 * 24 * 3600, 2),
    # WHOOP connector (server/ingest/whoop.py): scheduled hourly sync.
    "whoop": (3600, 3),
    # Lab reports (server/ingest/lab.py): about once a year, level 3.
    "lab": (400 * 24 * 3600, 3),
    # Trend logic (server/processing/trends.py): scheduled hourly run, level 3.
    "trends": (3600, 3),
    # Sensor monitoring (server/monitoring/sensors.py): runs together with the trend run.
    "sensors": (3600, 3),
    # LLM access (server/processing/llm.py): no fixed schedule, callers come with the
    # connectors of later milestones. Reports only error classes, never content.
    "llm": (30 * 24 * 3600, 2),
    # News connector (server/ingest/news.py): raw entries of all feeds, level 1. Every feed
    # additionally reports under its own key ``news.<feed>`` (see ``ensure_source``).
    "news": (3600, 1),
    # Mail connector (server/ingest/mail.py): raw mails of all accounts, level 2. Every
    # account additionally reports under its own key ``mail.<account>``.
    "mail": (900, 2),
    # Interactions with news articles from the app (shown, opened, dismissed), level 2.
    "app_news": (7 * 24 * 3600, 2),
    # Links shared from other apps (server/ingest/news_shared.py), level 2. Irregular by nature,
    # so only a long silence counts.
    "app_shared": (30 * 24 * 3600, 2),
    # Calendar snapshots from the app (server/ingest/calendar.py), level 2. The app uploads
    # on opening and on calendar changes; a day without any upload counts as silence.
    "calendar": (24 * 3600, 2),
    # Untis connector (server/ingest/untis.py): timetable and substitutions, level 2. Scheduled
    # at least hourly.
    "untis": (3600, 2),
    # Classification of mails and articles (server/processing/classify.py), level 2. Urgency
    # check of new mails about every 15 minutes; the batch runs a few times per day (the
    # longest gap between two batch times is about 10.5 hours).
    "classify": (900, 2),
    "classify_batch": (12 * 3600, 2),
    # Interest profile (server/processing/interests.py), level 2: nightly run for the weights
    # and for the readable summary (the summary may wait for the model, so it has its own key).
    "interests": (24 * 3600, 2),
    "interests_summary": (36 * 3600, 2),
    # Knowledge base (server/processing/knowledge_run.py), level 2: recognition of entities and
    # cross references, scheduled about every 30 minutes.
    "knowledge": (2 * 3600, 2),
    # Semantic search index (server/processing/search_index.py), level 2: embeddings of new
    # items, scheduled about every 15 minutes.
    "search": (2 * 3600, 2),
    # Morning briefing (server/processing/briefing.py), level 2: one per day. The model text
    # may wait for the model, so it has its own key.
    "briefing": (24 * 3600, 2),
    "briefing_ai": (36 * 3600, 2),
    # Nightly learning of the delivery times (server/processing/delivery_times.py), level 1:
    # only times of the day, no content. A missing night counts as silence.
    "delivery_learning": (36 * 3600, 1),
}

HealthMetric = Literal[
    "sleep",
    "heartRate",
    "hrv",
    "restingHeartRate",
    "bodyMass",
    "steps",
    "bloodGlucose",
    "bodyFatPercentage",
    "leanBodyMass",
    "bmi",
    "respiratoryRate",
    "oxygenSaturation",
    "activeEnergy",
    "workout",
]

# Allowed value range per metric (inclusive). Sleep is the HealthKit sleep category (0 to 5).
# Workout: the value is the HKWorkoutActivityType number, duration comes from start and end.
# ``steps`` and ``activeEnergy`` are daily totals computed by HealthKit (overlaps between
# sources already removed), so one entry covers one day.
VALUE_RANGES: dict[str, tuple[float, float]] = {
    "heartRate": (20, 250),
    "restingHeartRate": (20, 250),
    "hrv": (0.1, 500),
    "bodyMass": (20, 500),
    "steps": (0, 100_000),
    "sleep": (0, 5),
    "bloodGlucose": (10, 800),  # mg/dL
    "bodyFatPercentage": (1, 80),  # percent
    "leanBodyMass": (10, 300),  # kg
    "bmi": (8, 100),
    "respiratoryRate": (1, 100),  # breaths/min
    "oxygenSaturation": (30, 100),  # percent
    "activeEnergy": (0, 20_000),  # kcal
    "workout": (0, 3000),
}
MAX_ENERGY_KCAL = 20_000


class SleepStage(IntEnum):
    """HKCategoryValueSleepAnalysis."""

    IN_BED = 0
    ASLEEP_UNSPECIFIED = 1
    AWAKE = 2
    CORE = 3
    DEEP = 4
    REM = 5


def _check_time(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp needs a time zone")
    now = datetime.now(UTC)
    if value > now + MAX_FUTURE or value < now - MAX_ENTRY_AGE:
        raise ValueError("timestamp out of range")
    return value.astimezone(UTC)


class HealthEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    metric: HealthMetric
    value: float = Field(allow_inf_nan=False)
    start: datetime
    end: datetime
    # Origin of the value (HKSource name, e.g. the device or app that wrote it). Optional so
    # older app versions keep working; stored as "unknown" then.
    source: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    # Energy of a workout in kcal, only allowed for ``workout``.
    energy_kcal: float | None = Field(default=None, ge=0, le=MAX_ENERGY_KCAL, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check(self) -> Self:
        low, high = VALUE_RANGES[self.metric]
        if not low <= self.value <= high:
            raise ValueError(f"value out of range for {self.metric}")
        if self.metric in ("sleep", "workout") and self.value != int(self.value):
            raise ValueError(f"{self.metric} value must be a whole number")
        if self.energy_kcal is not None and self.metric != "workout":
            raise ValueError("energy_kcal is only allowed for 'workout'")
        self.start = _check_time(self.start)
        self.end = _check_time(self.end)
        if not timedelta(0) <= self.end - self.start <= MAX_SPAN:
            raise ValueError("end must not be before start and at most 24 hours after")
        if self.metric in ("sleep", "workout") and self.end == self.start:
            raise ValueError(f"{self.metric} needs a duration")
        return self


class HealthUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[HealthEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


DailyMetric = Literal[
    "bodyMass",
    "bodyFatPercentage",
    "restingHeartRate",
    "hrv",
    "respiratoryRate",
    "oxygenSaturation",
    "steps",
    "activeEnergy",
    "sleepDuration",
    "bloodGlucose",
]
DailyStat = Literal["avg", "min", "max", "sum"]

# Allowed statistics per daily metric. Sums for totals, average for most vitals; blood
# glucose has mean, minimum and maximum (one entry each, so each has its own stable ID).
DAILY_STATS: dict[str, tuple[str, ...]] = {
    "bodyMass": ("avg",),
    "bodyFatPercentage": ("avg",),
    "restingHeartRate": ("avg",),
    "hrv": ("avg",),
    "respiratoryRate": ("avg",),
    "oxygenSaturation": ("avg",),
    "steps": ("sum",),
    "activeEnergy": ("sum",),
    "sleepDuration": ("sum",),
    "bloodGlucose": ("avg", "min", "max"),
}

# Same ranges as for single values; sleep duration is the time asleep in seconds.
DAILY_RANGES: dict[str, tuple[float, float]] = {
    **{k: v for k, v in VALUE_RANGES.items() if k in DAILY_STATS},
    "sleepDuration": (0, 24 * 3600),
}


class DailyEntry(BaseModel):
    """One daily value (day, metric, statistic, source). Kept apart from single values."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    metric: DailyMetric
    stat: DailyStat
    # Calendar day in the time zone of the device; stored as that date at 00:00 UTC.
    day: date
    value: float = Field(allow_inf_nan=False)
    source: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.stat not in DAILY_STATS[self.metric]:
            raise ValueError(f"statistic {self.stat} not allowed for {self.metric}")
        low, high = DAILY_RANGES[self.metric]
        if not low <= self.value <= high:
            raise ValueError(f"value out of range for {self.metric}")
        today = datetime.now(UTC).date()
        if self.day > today + MAX_FUTURE or self.day < today - MAX_ENTRY_AGE:
            raise ValueError("day out of range")
        return self


class DailyUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[DailyEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


# ``useful`` and ``not_useful`` rate one item of the briefing (``notification_id`` is the item
# id of the briefing, e.g. ``news:<id>``, see docs/BRIEFING.md).
FeedbackEvent = Literal["delivered", "opened", "dismissed", "useful", "not_useful"]


class FeedbackEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    notification_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    event: FeedbackEvent
    event_date: datetime
    seconds_to_open: float | None = Field(
        default=None, ge=0, le=30 * 24 * 3600, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        self.event_date = _check_time(self.event_date)
        if self.seconds_to_open is not None and self.event != "opened":
            raise ValueError("seconds_to_open is only allowed for 'opened'")
        return self


class FeedbackUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[FeedbackEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


class UploadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # IDs the server has (newly or already). The app marks exactly these as uploaded.
    accepted_ids: list[UUID] = Field(max_length=MAX_BATCH_SIZE)


def entry_hash(kind: str, entry_id: UUID) -> bytes:
    """Identity of an entry: derived from the app ID only, not from the (encrypted) content."""
    return hashlib.sha256(f"vanta-upload|{kind}|{entry_id}".encode()).digest()


def _payload(entry: BaseModel) -> bytes:
    return json.dumps(entry.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()


def _occurred_at(entry: HealthEntry | FeedbackEntry | DailyEntry) -> datetime:
    if isinstance(entry, DailyEntry):
        return datetime(entry.day.year, entry.day.month, entry.day.day, tzinfo=UTC)
    return entry.start if isinstance(entry, HealthEntry) else entry.event_date


async def ensure_source(
    session: AsyncSession,
    *,
    user_id: int,
    source_key: str,
    spec: tuple[int, int] | None = None,
) -> int:
    """Id of the user's data source; created on first use (idempotent).

    ``spec`` (expected interval in seconds, sensitivity) is for sources that are not in the
    fixed list, like the feeds of the news connector (their keys come from the configuration).
    """
    interval, sensitivity = spec if spec is not None else _SOURCES[source_key]
    await session.execute(
        insert(DataSource)
        .values(
            user_id=user_id,
            source_key=source_key,
            expected_interval_seconds=interval,
            sensitivity=sensitivity,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "source_key"])
    )
    source_id = await session.scalar(
        select(DataSource.id).where(
            DataSource.user_id == user_id, DataSource.source_key == source_key
        )
    )
    assert source_id is not None  # noqa: S101 - just inserted or already present
    return source_id


async def store_upload(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    source_key: str,
    entries: list[HealthEntry] | list[FeedbackEntry] | list[DailyEntry],
) -> list[UUID]:
    """Store raw entries encrypted, enqueue jobs, report the source. Caller commits.

    Returns the IDs of all entries, including those that were stored before.
    """
    daily = bool(entries) and isinstance(entries[0], DailyEntry)
    is_health = source_key == HEALTH_SOURCE
    sensitivity = _SOURCES[source_key][1]
    source_id = await ensure_source(session, user_id=user_id, source_key=source_key)
    accepted: list[UUID] = []
    for entry in entries:
        await ingest_raw_item(
            session,
            user_id=user_id,
            source_id=source_id,
            content_type=(
                DAILY_CONTENT_TYPE
                if daily
                else HEALTH_CONTENT_TYPE
                if is_health
                else FEEDBACK_CONTENT_TYPE
            ),
            payload=encryptor.encrypt(user_id, sensitivity, _payload(entry)),
            sensitivity=sensitivity,
            job_type=DAILY_JOB if daily else HEALTH_JOB if is_health else FEEDBACK_JOB,
            occurred_at=_occurred_at(entry),
            content_hash=entry_hash("healthkit-daily" if daily else source_key, entry.id),
        )
        accepted.append(entry.id)
    await report_success(session, user_id=user_id, source_key=source_key)
    return accepted
