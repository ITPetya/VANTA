"""Interactions with news articles from the app (shown, opened, dismissed), level 2.

Strict schema like every public input. Flow per entry: encrypt and store the raw entry, enqueue
a job (``server/processing/news.py`` turns it into a row of ``news_events``). Entries are
identified by the ID the app assigned, so a repeated upload changes nothing.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.ingest.uploads import MAX_BATCH_SIZE, ensure_source
from server.monitoring.reporting import report_success
from server.processing.queue import ingest_raw_item

EVENT_SOURCE = "app_news"
EVENT_SENSITIVITY = 2
EVENT_JOB = "news.event"
EVENT_CONTENT_TYPE = "application/vnd.vanta.news-event+json"

# The app may send events with a delay (offline), but not from the far past or future.
MAX_EVENT_AGE = timedelta(days=366)
MAX_FUTURE = timedelta(days=1)

NewsEventKind = Literal["shown", "opened", "dismissed", "read", "saved", "shared"]

# One reading session lasts at most a day; longer values are a defect of the app.
MAX_DWELL_SECONDS = 86400
MAX_WORD_COUNT = 100000


class NewsEventEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    article_id: UUID
    event: NewsEventKind
    event_date: datetime
    # Only for ``read``: foreground time, how far the user scrolled (0..100), whether the end
    # was reached, and the length of the article as a word count (never the text itself).
    dwell_seconds: int | None = Field(default=None, ge=0, le=MAX_DWELL_SECONDS)
    scroll_percent: int | None = Field(default=None, ge=0, le=100)
    finished: bool | None = None
    word_count: int | None = Field(default=None, ge=0, le=MAX_WORD_COUNT)

    @model_validator(mode="after")
    def _check_reading_fields(self) -> "NewsEventEntry":
        reading = (self.dwell_seconds, self.scroll_percent, self.finished)
        if self.event == "read":
            if any(value is None for value in reading):
                raise ValueError("read needs dwell_seconds, scroll_percent and finished")
        elif any(value is not None for value in (*reading, self.word_count)):
            raise ValueError("reading fields only belong to the event read")
        return self

    @field_validator("event_date")
    @classmethod
    def _check_date(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamp needs a time zone")
        now = datetime.now(UTC)
        if value > now + MAX_FUTURE or value < now - MAX_EVENT_AGE:
            raise ValueError("timestamp out of range")
        return value.astimezone(UTC)


class NewsEventUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[NewsEventEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


def event_hash(entry_id: UUID) -> bytes:
    """Identity of an event: derived from the app ID only, not from the encrypted content."""
    return hashlib.sha256(f"vanta-upload|news-event|{entry_id}".encode()).digest()


async def store_events(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    entries: list[NewsEventEntry],
) -> list[UUID]:
    """Store raw events encrypted, enqueue jobs, report the source. Caller commits.

    Returns the IDs of all entries, including those that were stored before.
    """
    source_id = await ensure_source(session, user_id=user_id, source_key=EVENT_SOURCE)
    accepted: list[UUID] = []
    for entry in entries:
        payload = json.dumps(entry.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        await ingest_raw_item(
            session,
            user_id=user_id,
            source_id=source_id,
            content_type=EVENT_CONTENT_TYPE,
            payload=encryptor.encrypt(user_id, EVENT_SENSITIVITY, payload.encode()),
            sensitivity=EVENT_SENSITIVITY,
            job_type=EVENT_JOB,
            occurred_at=entry.event_date,
            content_hash=event_hash(entry.id),
        )
        accepted.append(entry.id)
    await report_success(session, user_id=user_id, source_key=EVENT_SOURCE)
    return accepted
