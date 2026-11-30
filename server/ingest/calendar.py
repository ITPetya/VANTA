"""Calendar snapshots from the app (EventKit), level 2.

The app sends a snapshot of its time window (default: 7 days back to 60 days ahead), not single
changes. The server derives new, changed and deleted events by comparing snapshots
(``server/processing/calendar.py``). Flow: encrypt and store the raw snapshot, enqueue a job.
A snapshot is identified by the ID the app assigned, so a repeated upload changes nothing.

Strict schema like every public input: fixed types, ranges, maximum lengths, no unknown
fields. Title, location, notes and calendar name are personal and stay encrypted.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_success
from server.processing.queue import ingest_raw_item

CALENDAR_SOURCE = "calendar"
CALENDAR_SENSITIVITY = 2
CALENDAR_JOB = "calendar.snapshot"
CALENDAR_CONTENT_TYPE = "application/vnd.vanta.calendar-snapshot+json"

# A snapshot must fit into the request limit of 1 MiB (docs/SIGNATUR.md): 800 events with the
# maximum lengths below stay under it in the usual case.
MAX_EVENTS = 800
MAX_ATTENDEES = 10_000
MAX_EVENT_SPAN = timedelta(days=366)
MAX_WINDOW_SPAN = timedelta(days=800)
MAX_PAST = timedelta(days=366)
MAX_FUTURE_WINDOW = timedelta(days=800)
MAX_FUTURE = timedelta(days=1)

EventStatus = Literal["none", "confirmed", "tentative", "canceled"]
ShortText = Annotated[str, StringConstraints(max_length=200)]


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp needs a time zone")
    return value.astimezone(UTC)


class CalendarEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Stable ID from the app: calendar event ID, for recurring events plus the start of the
    # occurrence. Opaque for the server.
    id: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    title: ShortText
    start: datetime
    end: datetime
    all_day: bool
    location: ShortText | None = None
    # Shortened by the app.
    notes: Annotated[str, StringConstraints(max_length=300)] | None = None
    calendar: Annotated[str, StringConstraints(max_length=100)]
    attendee_count: int = Field(ge=0, le=MAX_ATTENDEES)
    status: EventStatus
    last_modified: datetime | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        self.start = _aware(self.start)
        self.end = _aware(self.end)
        if not timedelta(0) <= self.end - self.start <= MAX_EVENT_SPAN:
            raise ValueError("end must not be before start and at most 366 days after")
        if self.last_modified is not None:
            self.last_modified = _aware(self.last_modified)
        return self


class CalendarSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Chosen by the app per upload attempt; makes a repeated upload harmless.
    snapshot_id: UUID
    generated_at: datetime
    # Window the app read. Events overlapping it are all contained, so events of this window
    # that are missing from ``events`` were deleted.
    window_start: datetime
    window_end: datetime
    events: list[CalendarEntry] = Field(max_length=MAX_EVENTS)

    @model_validator(mode="after")
    def _check(self) -> Self:
        now = datetime.now(UTC)
        self.generated_at = _aware(self.generated_at)
        self.window_start = _aware(self.window_start)
        self.window_end = _aware(self.window_end)
        if self.generated_at > now + MAX_FUTURE or self.generated_at < now - MAX_PAST:
            raise ValueError("generated_at out of range")
        if not timedelta(0) < self.window_end - self.window_start <= MAX_WINDOW_SPAN:
            raise ValueError("window must be positive and at most 800 days")
        if self.window_start < now - MAX_PAST or self.window_end > now + MAX_FUTURE_WINDOW:
            raise ValueError("window out of range")
        seen: set[str] = set()
        for event in self.events:
            if event.id in seen:
                raise ValueError("duplicate event id")
            seen.add(event.id)
            if event.end < self.window_start or event.start > self.window_end:
                raise ValueError("event outside of the window")
        return self


class CalendarResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The app marks the snapshot as delivered only for this ID.
    accepted_ids: list[UUID] = Field(max_length=1)


def snapshot_hash(snapshot_id: UUID) -> bytes:
    """Identity of a snapshot: derived from the app ID only, not from the encrypted content."""
    return hashlib.sha256(f"vanta-upload|calendar-snapshot|{snapshot_id}".encode()).digest()


def event_key(event_id: str) -> bytes:
    """Identity of an event in the database (the app ID is not stored in plain)."""
    return hashlib.sha256(f"vanta-calendar-event|{event_id}".encode()).digest()


async def store_snapshot(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    snapshot: CalendarSnapshot,
) -> UUID:
    """Store the raw snapshot encrypted, enqueue the job, report the source. Caller commits."""
    source_id = await ensure_source(session, user_id=user_id, source_key=CALENDAR_SOURCE)
    payload = json.dumps(snapshot.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    await ingest_raw_item(
        session,
        user_id=user_id,
        source_id=source_id,
        content_type=CALENDAR_CONTENT_TYPE,
        payload=encryptor.encrypt(user_id, CALENDAR_SENSITIVITY, payload.encode()),
        sensitivity=CALENDAR_SENSITIVITY,
        job_type=CALENDAR_JOB,
        occurred_at=snapshot.generated_at,
        content_hash=snapshot_hash(snapshot.snapshot_id),
    )
    await report_success(session, user_id=user_id, source_key=CALENDAR_SOURCE)
    return snapshot.snapshot_id
