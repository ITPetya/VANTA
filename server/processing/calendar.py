"""Calendar snapshots to events and a change log.

The snapshot covers a time window. Compared with the stored state of that window:

* not stored before (or stored as deleted): ``new``
* stored with other content: ``changed``
* stored, overlapping the window, missing from the snapshot: ``deleted`` (``deleted_at``)

Changes of events that start within the next 24 hours (or are running) are marked ``urgent``.
Applying the same snapshot twice finds no difference, so the handler is idempotent. A snapshot
older than the newest applied one is ignored (a late retry must not undo newer changes). The
very first snapshot of a user only fills the state and writes no change log.

Personal content is encrypted (level 2) in ``calendar_events.details``.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import CalendarChange, CalendarEvent, CalendarState, RawItem
from server.ingest.calendar import (
    CALENDAR_SENSITIVITY,
    CalendarEntry,
    CalendarSnapshot,
    event_key,
)

URGENT_HORIZON = timedelta(hours=24)

_EVENT_NAMESPACE = uuid.UUID("5b0f7d3e-6a41-4c52-8e0a-3d9c1f7b2a64")


def event_uuid(user_id: int, key: bytes) -> uuid.UUID:
    """Stable ID of an event of this user."""
    return uuid.uuid5(_EVENT_NAMESPACE, f"{user_id}|{key.hex()}")


def _details(entry: CalendarEntry) -> bytes:
    # Canonical JSON: equal content gives equal bytes, so changes are found by comparison.
    return json.dumps(entry.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()


def _is_urgent(starts_at: datetime, ends_at: datetime, now: datetime) -> bool:
    return ends_at >= now and starts_at <= now + URGENT_HORIZON


async def handle_calendar(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_item_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_item_id} not found")
    snapshot = CalendarSnapshot.model_validate_json(
        encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    )
    await apply_snapshot(session, encryptor, user_id=user_id, snapshot=snapshot, raw_item_id=raw.id)


async def apply_snapshot(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    snapshot: CalendarSnapshot,
    raw_item_id: int,
) -> None:
    """Compare the snapshot with the stored state. Caller commits."""
    now = snapshot.generated_at
    # The lock serializes snapshots of one user (the state row is the order).
    state = await session.scalar(
        select(CalendarState).where(CalendarState.user_id == user_id).with_for_update()
    )
    first = state is None
    if state is None:
        session.add(CalendarState(user_id=user_id, last_generated_at=now))
    elif snapshot.generated_at < state.last_generated_at:
        return
    else:
        state.last_generated_at = now
        state.updated_at = datetime.now(UTC)

    keys = {event_key(e.id): e for e in snapshot.events}
    rows = (
        await session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == user_id,
                or_(
                    CalendarEvent.event_key.in_(list(keys)),
                    and_(
                        CalendarEvent.deleted_at.is_(None),
                        CalendarEvent.ends_at >= snapshot.window_start,
                        CalendarEvent.starts_at <= snapshot.window_end,
                    ),
                ),
            )
        )
    ).all()
    existing = {row.event_key: row for row in rows}

    def log(row: CalendarEvent, kind: str, urgent: bool) -> None:
        if not first:
            session.add(
                CalendarChange(
                    user_id=user_id,
                    event_id=row.id,
                    kind=kind,
                    urgent=urgent,
                    detected_at=now,
                    starts_at=row.starts_at,
                    ends_at=row.ends_at,
                )
            )

    for key, entry in keys.items():
        plain = _details(entry)
        row = existing.get(key)
        if row is None:
            row = CalendarEvent(
                user_id=user_id,
                id=event_uuid(user_id, key),
                event_key=key,
                starts_at=entry.start,
                ends_at=entry.end,
                all_day=entry.all_day,
                details=encryptor.encrypt(user_id, CALENDAR_SENSITIVITY, plain),
                raw_item_id=raw_item_id,
            )
            session.add(row)
            await session.flush()
            log(row, "new", _is_urgent(entry.start, entry.end, now))
            continue
        old_start, old_end = row.starts_at, row.ends_at
        was_deleted = row.deleted_at is not None
        changed = was_deleted or (
            encryptor.decrypt(user_id, CALENDAR_SENSITIVITY, row.details) != plain
        )
        if not changed:
            continue
        row.starts_at, row.ends_at, row.all_day = entry.start, entry.end, entry.all_day
        row.details = encryptor.encrypt(user_id, CALENDAR_SENSITIVITY, plain)
        row.raw_item_id = raw_item_id
        row.updated_at = datetime.now(UTC)
        row.deleted_at = None
        await session.flush()
        # A time shift counts as urgent if the old or the new time is within 24 hours.
        urgent = _is_urgent(entry.start, entry.end, now) or _is_urgent(old_start, old_end, now)
        log(row, "new" if was_deleted else "changed", urgent)

    for key, row in existing.items():
        if key in keys or row.deleted_at is not None:
            continue
        row.deleted_at = now
        row.updated_at = datetime.now(UTC)
        await session.flush()
        log(row, "deleted", _is_urgent(row.starts_at, row.ends_at, now))


@dataclass(frozen=True)
class CalendarItem:
    """Decrypted event for readers (briefing)."""

    id: uuid.UUID
    title: str
    start: datetime
    end: datetime
    all_day: bool
    location: str | None
    notes: str | None
    calendar: str
    attendee_count: int
    status: str
    last_modified: datetime | None


@dataclass(frozen=True)
class CalendarChangeItem:
    """Change of an event, without content (look the event up by ``event_id`` if needed)."""

    event_id: uuid.UUID
    kind: str
    urgent: bool
    detected_at: datetime
    starts_at: datetime
    ends_at: datetime


async def events_for_period(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    start: datetime,
    end: datetime,
    include_canceled: bool = False,
) -> list[CalendarItem]:
    """Events of the user overlapping ``[start, end)``, not deleted, ordered by start.

    Events the user declined or that are canceled carry status ``canceled``; they are left out
    unless ``include_canceled`` is set. The content is level 2: callers must not hand it to
    anything but level 2 processing.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("period needs time zones")
    rows = await session.scalars(
        select(CalendarEvent)
        .where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.deleted_at.is_(None),
            CalendarEvent.starts_at < end,
            # Zero-length events at the start of the period belong to it.
            or_(
                CalendarEvent.ends_at > start,
                and_(
                    CalendarEvent.ends_at == CalendarEvent.starts_at,
                    CalendarEvent.starts_at >= start,
                ),
            ),
        )
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )
    items: list[CalendarItem] = []
    for row in rows:
        entry = CalendarEntry.model_validate_json(
            encryptor.decrypt(user_id, CALENDAR_SENSITIVITY, row.details)
        )
        if entry.status == "canceled" and not include_canceled:
            continue
        items.append(
            CalendarItem(
                id=row.id,
                title=entry.title,
                start=row.starts_at,
                end=row.ends_at,
                all_day=row.all_day,
                location=entry.location,
                notes=entry.notes,
                calendar=entry.calendar,
                attendee_count=entry.attendee_count,
                status=entry.status,
                last_modified=entry.last_modified,
            )
        )
    return items


async def changes_since(
    session: AsyncSession, *, user_id: int, since: datetime, urgent_only: bool = False
) -> list[CalendarChangeItem]:
    """Changes detected at or after ``since``, oldest first (for briefing and urgent notices)."""
    stmt = (
        select(CalendarChange)
        .where(CalendarChange.user_id == user_id, CalendarChange.detected_at >= since)
        .order_by(CalendarChange.detected_at, CalendarChange.id)
    )
    if urgent_only:
        stmt = stmt.where(CalendarChange.urgent.is_(True))
    return [
        CalendarChangeItem(
            event_id=c.event_id,
            kind=c.kind,
            urgent=c.urgent,
            detected_at=c.detected_at,
            starts_at=c.starts_at,
            ends_at=c.ends_at,
        )
        for c in await session.scalars(stmt)
    ]
