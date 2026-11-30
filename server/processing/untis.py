"""Untis timetable to lessons and a change log.

The raw item holds the unchanged ``getTimetable`` answer for a period. Compared with the stored
lessons of that period:

* not stored before (or stored as deleted): ``new`` (logged only if the lesson is not normal)
* stored with another status or content: ``cancelled`` (now cancelled) or ``changed``
* stored, inside the period, missing from the answer: ``deleted``

Changes of lessons today or tomorrow are ``urgent``. The comparison is the only source of the
change log, so a change is logged exactly once; applying the same answer twice finds nothing.
An answer older than the newest applied one is ignored. The very first answer only fills the
state and writes no change log.

Personal content is encrypted (level 2) in ``untis_lessons.details``.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import get_settings
from server.crypto import Encryptor
from server.db.models import RawItem, UntisChange, UntisLesson, UntisState
from server.ingest.untis import SENSITIVITY

_LESSON_NAMESPACE = uuid.UUID("0c6a9d52-93f4-4b7e-a1d8-52e7b4c0f3a9")
MAX_TEXT = 500
MAX_NAMES = 20


class RawPayload(BaseModel):
    """What the connector stores (own format around the unchanged WebUntis answer)."""

    model_config = ConfigDict(extra="ignore")

    fetched_at: datetime
    range_start: date
    range_end: date
    timetable: list[dict[str, Any]] = Field(max_length=20000)


@dataclass(frozen=True)
class Lesson:
    lesson_id: int
    day: date
    start: time
    end: time
    status: str  # normal, cancelled, substitution, changed
    subject: list[str]
    teachers: list[str]
    rooms: list[str]
    classes: list[str]
    text: str | None

    def details(self) -> bytes:
        data = {
            "subject": self.subject,
            "teachers": self.teachers,
            "rooms": self.rooms,
            "classes": self.classes,
            "text": self.text,
            "status": self.status,
        }
        return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _time(value: Any) -> time:
    number = int(value)
    return time(number // 100, number % 100)


def _date(value: Any) -> date:
    number = int(value)
    return date(number // 10000, number // 100 % 100, number % 100)


def _names(elements: Any) -> tuple[list[str], bool]:
    """Names of a ``su``, ``te``, ``ro`` or ``kl`` list, and whether one differs from its
    original (``orgid`` or ``orgname`` set: WebUntis marks a substituted element so)."""
    names: list[str] = []
    replaced = False
    if not isinstance(elements, list):
        return names, replaced
    for element in elements[:MAX_NAMES]:
        if not isinstance(element, dict):
            continue
        name = element.get("name") or element.get("longname") or element.get("id")
        if name is not None and str(name).strip():
            names.append(str(name).strip()[:100])
        original = element.get("orgname") or element.get("orgid")
        if original and str(original) != str(element.get("name") or element.get("id")):
            replaced = True
    return names, replaced


def parse_lesson(item: dict[str, Any]) -> Lesson:
    """Lesson from one entry of the answer. Raises on entries without id, date or times."""
    subject, subject_replaced = _names(item.get("su"))
    teachers, teacher_replaced = _names(item.get("te"))
    rooms, room_replaced = _names(item.get("ro"))
    classes, _ = _names(item.get("kl"))
    code = str(item.get("code") or "").lower()
    if code == "cancelled":
        status = "cancelled"
    elif teacher_replaced:
        status = "substitution"
    elif code == "irregular" or room_replaced or subject_replaced:
        status = "changed"
    else:
        status = "normal"
    text = str(item.get("substText") or "").strip()[:MAX_TEXT] or None
    return Lesson(
        lesson_id=int(item["id"]),
        day=_date(item["date"]),
        start=_time(item["startTime"]),
        end=_time(item["endTime"]),
        status=status,
        subject=subject,
        teachers=teachers,
        rooms=rooms,
        classes=classes,
        text=text,
    )


def lesson_key(user_id: int, lesson: Lesson) -> bytes:
    raw = f"vanta-untis|{user_id}|{lesson.lesson_id}|{lesson.day.isoformat()}|{lesson.start:%H%M}"
    return hashlib.sha256(raw.encode()).digest()


def lesson_uuid(user_id: int, key: bytes) -> uuid.UUID:
    return uuid.uuid5(_LESSON_NAMESPACE, f"{user_id}|{key.hex()}")


def is_urgent(day: date, now: datetime, tz: ZoneInfo) -> bool:
    """Today or tomorrow in the local time zone."""
    today = now.astimezone(tz).date()
    return today <= day <= today + timedelta(days=1)


async def handle_untis(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_item_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_item_id} not found")
    payload = RawPayload.model_validate_json(
        encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    )
    await apply_timetable(
        session,
        encryptor,
        user_id=user_id,
        payload=payload,
        raw_item_id=raw.id,
        tz=ZoneInfo(get_settings().vanta_timezone),
    )


async def apply_timetable(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    payload: RawPayload,
    raw_item_id: int,
    tz: ZoneInfo,
) -> None:
    """Compare the answer with the stored state of its period. Caller commits."""
    now = payload.fetched_at
    state = await session.scalar(
        select(UntisState).where(UntisState.user_id == user_id).with_for_update()
    )
    if state is None:
        state = UntisState(user_id=user_id)
        session.add(state)
    first = state.last_applied_at is None
    if state.last_applied_at is not None and now < state.last_applied_at:
        return
    state.last_applied_at = now
    state.updated_at = datetime.now(UTC)

    lessons: dict[bytes, Lesson] = {}
    for item in payload.timetable:
        try:
            lesson = parse_lesson(item)
        except (KeyError, ValueError, TypeError):
            # One malformed entry must not stop the rest; it is not part of the state.
            continue
        if payload.range_start <= lesson.day <= payload.range_end:
            lessons[lesson_key(user_id, lesson)] = lesson

    rows = (
        await session.scalars(
            select(UntisLesson).where(
                UntisLesson.user_id == user_id,
                and_(
                    UntisLesson.lesson_date >= payload.range_start,
                    UntisLesson.lesson_date <= payload.range_end,
                ),
            )
        )
    ).all()
    existing = {row.lesson_key: row for row in rows}

    def log(row: UntisLesson, kind: str) -> None:
        if not first:
            session.add(
                UntisChange(
                    user_id=user_id,
                    lesson_id=row.id,
                    kind=kind,
                    urgent=is_urgent(row.lesson_date, now, tz),
                    detected_at=now,
                    lesson_date=row.lesson_date,
                    starts_at=row.starts_at,
                    ends_at=row.ends_at,
                    status=row.status,
                )
            )

    for key, lesson in lessons.items():
        plain = lesson.details()
        starts = datetime.combine(lesson.day, lesson.start, tzinfo=tz).astimezone(UTC)
        ends = datetime.combine(lesson.day, lesson.end, tzinfo=tz).astimezone(UTC)
        if ends < starts:
            ends = starts
        row = existing.get(key)
        if row is None:
            row = UntisLesson(
                user_id=user_id,
                id=lesson_uuid(user_id, key),
                lesson_key=key,
                lesson_date=lesson.day,
                starts_at=starts,
                ends_at=ends,
                status=lesson.status,
                details=encryptor.encrypt(user_id, SENSITIVITY, plain),
                raw_item_id=raw_item_id,
            )
            session.add(row)
            await session.flush()
            # A normal lesson that appears (the period moves on daily) is no news.
            if lesson.status != "normal":
                log(row, "cancelled" if lesson.status == "cancelled" else "new")
            continue
        was_deleted = row.deleted_at is not None
        old_status = row.status
        changed = was_deleted or encryptor.decrypt(user_id, SENSITIVITY, row.details) != plain
        if not changed:
            continue
        row.lesson_date, row.starts_at, row.ends_at, row.status = (
            lesson.day,
            starts,
            ends,
            lesson.status,
        )
        row.details = encryptor.encrypt(user_id, SENSITIVITY, plain)
        row.raw_item_id = raw_item_id
        row.updated_at = datetime.now(UTC)
        row.deleted_at = None
        await session.flush()
        if lesson.status == "cancelled" and old_status != "cancelled":
            log(row, "cancelled")
        else:
            log(row, "changed")

    for key, row in existing.items():
        if key in lessons or row.deleted_at is not None:
            continue
        row.deleted_at = now
        row.updated_at = datetime.now(UTC)
        await session.flush()
        log(row, "deleted")


@dataclass(frozen=True)
class LessonItem:
    """Decrypted lesson for readers (briefing)."""

    id: uuid.UUID
    day: date
    start: datetime
    end: datetime
    status: str
    subject: list[str]
    teachers: list[str]
    rooms: list[str]
    classes: list[str]
    text: str | None


@dataclass(frozen=True)
class LessonChangeItem:
    """Change of a lesson, without content (look the lesson up by ``lesson_id``)."""

    lesson_id: uuid.UUID
    kind: str
    urgent: bool
    detected_at: datetime
    day: date
    starts_at: datetime
    ends_at: datetime
    status: str


async def lessons_for_period(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    start: date,
    end: date,
) -> list[LessonItem]:
    """Lessons of the user from ``start`` to ``end`` (inclusive), not deleted, by start time.

    Cancelled lessons are included (status ``cancelled``). The content is level 2.
    """
    rows = await session.scalars(
        select(UntisLesson)
        .where(
            UntisLesson.user_id == user_id,
            UntisLesson.deleted_at.is_(None),
            UntisLesson.lesson_date >= start,
            UntisLesson.lesson_date <= end,
        )
        .order_by(UntisLesson.starts_at, UntisLesson.id)
    )
    items: list[LessonItem] = []
    for row in rows:
        data = json.loads(encryptor.decrypt(user_id, SENSITIVITY, row.details))
        items.append(
            LessonItem(
                id=row.id,
                day=row.lesson_date,
                start=row.starts_at,
                end=row.ends_at,
                status=row.status,
                subject=data["subject"],
                teachers=data["teachers"],
                rooms=data["rooms"],
                classes=data["classes"],
                text=data["text"],
            )
        )
    return items


async def changes_since(
    session: AsyncSession, *, user_id: int, since: datetime, urgent_only: bool = False
) -> list[LessonChangeItem]:
    """Changes detected at or after ``since``, oldest first (for briefing and urgent notices)."""
    stmt = (
        select(UntisChange)
        .where(UntisChange.user_id == user_id, UntisChange.detected_at >= since)
        .order_by(UntisChange.detected_at, UntisChange.id)
    )
    if urgent_only:
        stmt = stmt.where(UntisChange.urgent.is_(True))
    return [
        LessonChangeItem(
            lesson_id=c.lesson_id,
            kind=c.kind,
            urgent=c.urgent,
            detected_at=c.detected_at,
            day=c.lesson_date,
            starts_at=c.starts_at,
            ends_at=c.ends_at,
            status=c.status,
        )
        for c in await session.scalars(stmt)
    ]
