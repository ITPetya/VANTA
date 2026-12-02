"""Links the user shares to VANTA from other apps (Shortcuts action / share sheet), level 2.

Strict schema like every public input: only ``https`` links, no credentials, no control
characters, fixed lengths. Flow: encrypt and store the raw entry, enqueue a job
(``server/processing/news.py`` creates or links the article and records the ``forwarded``
event). The ID is assigned by the device, so a repeated upload changes nothing.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.ingest.news import MAX_LINK_LENGTH
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_success
from server.processing.queue import ingest_raw_item

SHARED_SOURCE = "app_shared"
SHARED_SENSITIVITY = 2
SHARED_JOB = "news.shared"
SHARED_CONTENT_TYPE = "application/vnd.vanta.news-shared+json"

MAX_SHARED_TITLE = 300
MAX_AGE = timedelta(days=366)
MAX_FUTURE = timedelta(days=1)


def is_https_link(value: str) -> bool:
    """Plain https address with a host: no spaces or control characters, no credentials."""
    if len(value) > MAX_LINK_LENGTH or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
    )


class SharedLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ID assigned by the device, makes a repeated upload harmless.
    id: UUID
    url: str = Field(min_length=1, max_length=MAX_LINK_LENGTH)
    # Title as the other app gave it; optional, the host is used if it is missing.
    title: str | None = Field(default=None, max_length=MAX_SHARED_TITLE)
    shared_at: datetime

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not is_https_link(value):
            raise ValueError("only https links are accepted")
        return value

    @field_validator("shared_at")
    @classmethod
    def _check_date(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamp needs a time zone")
        now = datetime.now(UTC)
        if value > now + MAX_FUTURE or value < now - MAX_AGE:
            raise ValueError("timestamp out of range")
        return value.astimezone(UTC)


def shared_hash(entry_id: UUID) -> bytes:
    """Identity of a shared link: derived from the device ID only, not from the ciphertext."""
    return hashlib.sha256(f"vanta-upload|news-shared|{entry_id}".encode()).digest()


async def store_shared(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, entry: SharedLinkRequest
) -> UUID:
    """Store the raw entry encrypted, enqueue the job, report the source. Caller commits."""
    source_id = await ensure_source(session, user_id=user_id, source_key=SHARED_SOURCE)
    payload = json.dumps(entry.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    await ingest_raw_item(
        session,
        user_id=user_id,
        source_id=source_id,
        content_type=SHARED_CONTENT_TYPE,
        payload=encryptor.encrypt(user_id, SHARED_SENSITIVITY, payload.encode()),
        sensitivity=SHARED_SENSITIVITY,
        job_type=SHARED_JOB,
        occurred_at=entry.shared_at,
        content_hash=shared_hash(entry.id),
    )
    await report_success(session, user_id=user_id, source_key=SHARED_SOURCE)
    return entry.id
