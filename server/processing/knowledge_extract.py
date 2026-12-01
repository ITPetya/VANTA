"""Recognition of entities in the sources (see docs/WISSENSBASIS.md).

* Mail and news: from the classification (``item_analyses``, depth ``full``). The names come
  from the same model call as the classification, there is no additional call per item.
* Calendar and timetable: by rules (title, place, subject, teacher), no model at all.
* Health data (level 3) is never read here: every query below leaves out level 3, and
  ``knowledge.process_batches`` refuses level 3 mentions as a second barrier.

The content of mails and articles is data. Names are only compared and stored, never
interpreted as instructions.
"""

import json
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import (
    CalendarEvent,
    ItemAnalysis,
    KgProcessed,
    MailMessage,
    NewsArticle,
    RawItem,
    UntisLesson,
)
from server.ingest.calendar import CalendarEntry
from server.ingest.mail import MailRecord
from server.processing.classify import PURPOSE as ANALYSIS_PURPOSE
from server.processing.classify import Analysis, is_automatic_sender
from server.processing.knowledge import (
    VERSION,
    Mention,
    SourceBatch,
    SourceType,
    clean_name,
    split_address,
)

CALENDAR_LEVEL = 2
UNTIS_LEVEL = 2
# Timetable lessons around today are read; older ones are history without news value.
UNTIS_PAST = timedelta(days=14)
UNTIS_FUTURE = timedelta(days=30)
CALENDAR_PAST = timedelta(days=30)
CALENDAR_FUTURE = timedelta(days=90)


def _from_analysis(
    analysis: Analysis,
    *,
    source_type: SourceType,
    source_id: str,
    seen_at: datetime,
    sensitivity: int,
    context: str,
) -> list[Mention]:
    def make(kind: str, name: str, relation: str, day: date | None = None) -> Mention:
        return Mention(
            kind=kind,  # type: ignore[arg-type]
            name=name,
            relation=relation,
            source_type=source_type,
            source_id=source_id,
            seen_at=seen_at,
            sensitivity=sensitivity,
            occurs_on=day,
            context=context,
        )

    result = [make("person", n, "mentioned") for n in analysis.persons]
    result += [make("place", n, "mentioned") for n in analysis.places]
    result += [make("organization", n, "mentioned") for n in analysis.organizations]
    result += [make("topic", n, "topic") for n in analysis.topics]
    result += [make("event", e.title, "event", e.day) for e in analysis.events]
    return result


def mail_batch(
    record: MailRecord,
    analysis: Analysis,
    *,
    mail_id: uuid.UUID,
    seen_at: datetime,
    sensitivity: int,
) -> SourceBatch:
    """Sender (name and address together, so spellings and the address end up in one entity)
    plus everything the classification found. Automatic senders (noreply) are no persons."""
    context = record.subject[:160]
    mentions = _from_analysis(
        analysis,
        source_type="mail",
        source_id=str(mail_id),
        seen_at=seen_at,
        sensitivity=sensitivity,
        context=context,
    )
    if record.sender and not is_automatic_sender(record.sender):
        name, email = split_address(record.sender)
        if name or email:
            mentions.insert(
                0,
                Mention(
                    kind="person",
                    name=name or "",
                    email=email,
                    relation="sender",
                    source_type="mail",
                    source_id=str(mail_id),
                    seen_at=seen_at,
                    sensitivity=sensitivity,
                    context=context,
                ),
            )
    return SourceBatch("mail", str(mail_id), tuple(mentions))


def news_batch(article: NewsArticle, analysis: Analysis, *, sensitivity: int) -> SourceBatch:
    mentions = _from_analysis(
        analysis,
        source_type="news",
        source_id=str(article.id),
        seen_at=article.published_at,
        sensitivity=sensitivity,
        context=article.title[:160],
    )
    return SourceBatch("news", str(article.id), tuple(mentions))


def calendar_batch(
    entry: CalendarEntry, *, event_id: uuid.UUID, starts_at: datetime, tz: ZoneInfo
) -> SourceBatch:
    """Title as an event entity (with its day), place as a place entity. The attendees are
    only counted in the stored calendar entry (no names), so there is nothing to read there."""
    source_id = str(event_id)
    day = starts_at.astimezone(tz).date()
    mentions = [
        Mention(
            kind="event",
            name=clean_name(entry.title),
            relation="event",
            source_type="calendar",
            source_id=source_id,
            seen_at=starts_at,
            sensitivity=CALENDAR_LEVEL,
            occurs_on=day,
            context=entry.title[:160],
        )
    ]
    if entry.location and clean_name(entry.location):
        mentions.append(
            Mention(
                kind="place",
                name=clean_name(entry.location),
                relation="location",
                source_type="calendar",
                source_id=source_id,
                seen_at=starts_at,
                sensitivity=CALENDAR_LEVEL,
                context=entry.title[:160],
            )
        )
    return SourceBatch("calendar", source_id, tuple(mentions), replace=True)


def untis_batch(
    details: dict[str, object], *, lesson_id: uuid.UUID, starts_at: datetime
) -> SourceBatch:
    """Subject as a topic, teachers as persons."""
    source_id = str(lesson_id)
    subjects = [str(s) for s in _as_list(details.get("subject"))]
    teachers = [str(t) for t in _as_list(details.get("teachers"))]
    context = ", ".join(subjects)[:160]

    def make(kind: str, name: str, relation: str) -> Mention:
        return Mention(
            kind=kind,  # type: ignore[arg-type]
            name=clean_name(name),
            relation=relation,
            source_type="untis",
            source_id=source_id,
            seen_at=starts_at,
            sensitivity=UNTIS_LEVEL,
            context=context,
        )

    mentions = [make("topic", s.lower(), "subject") for s in subjects if clean_name(s)]
    mentions += [make("person", t, "teacher") for t in teachers if clean_name(t)]
    return SourceBatch("untis", source_id, tuple(mentions), replace=True)


def _as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


# --- Selection ---------------------------------------------------------------------------


async def _processed(
    session: AsyncSession, *, user_id: int, source_type: str, ids: list[str]
) -> set[str]:
    if not ids:
        return set()
    rows = await session.scalars(
        select(KgProcessed.source_id).where(
            KgProcessed.user_id == user_id,
            KgProcessed.source_type == source_type,
            KgProcessed.version == VERSION,
            KgProcessed.source_id.in_(ids),
        )
    )
    return set(rows)


async def _analyses(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    item_type: str,
    limit: int,
) -> list[tuple[uuid.UUID, Analysis, int]]:
    """Newest ``full`` results of an item type that were not read yet (level 3 never)."""
    done = select(KgProcessed.source_id).where(
        KgProcessed.user_id == user_id,
        KgProcessed.source_type == item_type,
        KgProcessed.version == VERSION,
    )
    rows = await session.scalars(
        select(ItemAnalysis)
        .where(
            ItemAnalysis.user_id == user_id,
            ItemAnalysis.item_type == item_type,
            ItemAnalysis.depth == "full",
            ItemAnalysis.sensitivity < 3,
            ItemAnalysis.item_id.cast(String).not_in(done),
        )
        .order_by(ItemAnalysis.created_at.desc())
        .limit(limit)
    )
    found: dict[uuid.UUID, tuple[uuid.UUID, Analysis, int]] = {}
    for row in rows:
        if row.item_id in found:
            continue
        plain = encryptor.decrypt(user_id, row.sensitivity, row.payload, purpose=ANALYSIS_PURPOSE)
        found[row.item_id] = (row.item_id, Analysis.model_validate_json(plain), row.sensitivity)
    return list(found.values())


async def mail_batches(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, limit: int
) -> list[SourceBatch]:
    batches: list[SourceBatch] = []
    for mail_id, analysis, _level in await _analyses(
        session, encryptor, user_id=user_id, item_type="mail", limit=limit
    ):
        row = (
            await session.execute(
                select(MailMessage, RawItem)
                .join(
                    RawItem,
                    and_(
                        RawItem.user_id == MailMessage.user_id,
                        RawItem.id == MailMessage.raw_item_id,
                    ),
                )
                .where(MailMessage.user_id == user_id, MailMessage.id == mail_id)
            )
        ).first()
        if row is None or row[1].sensitivity >= 3:
            # Nothing to read (gone, or level 3): recorded as read, so it does not block the
            # next rounds.
            batches.append(SourceBatch("mail", str(mail_id), ()))
            continue
        message, raw = row
        record = MailRecord.model_validate_json(
            encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
        )
        batches.append(
            mail_batch(
                record,
                analysis,
                mail_id=mail_id,
                seen_at=message.sent_at or message.created_at,
                sensitivity=raw.sensitivity,
            )
        )
    return batches


async def news_batches(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, limit: int
) -> list[SourceBatch]:
    batches: list[SourceBatch] = []
    for article_id, analysis, sensitivity in await _analyses(
        session, encryptor, user_id=user_id, item_type="news", limit=limit
    ):
        article = await session.scalar(
            select(NewsArticle).where(NewsArticle.user_id == user_id, NewsArticle.id == article_id)
        )
        if article is not None:
            batches.append(news_batch(article, analysis, sensitivity=sensitivity))
    return batches


def _revision(updated_at: datetime) -> str:
    return str(int(updated_at.timestamp()))


async def calendar_batches(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    tz: ZoneInfo,
    limit: int,
) -> list[SourceBatch]:
    """Events around today that are new or changed since they were read. Deleted events
    give an empty batch, which removes their mentions."""
    rows = await session.scalars(
        select(CalendarEvent)
        .where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.starts_at >= now - CALENDAR_PAST,
            CalendarEvent.starts_at <= now + CALENDAR_FUTURE,
        )
        .order_by(CalendarEvent.updated_at.desc())
        .limit(limit * 4)
    )
    candidates = list(rows)
    done = await _processed(
        session,
        user_id=user_id,
        source_type="calendar",
        ids=[f"{r.id}:{_revision(r.updated_at)}" for r in candidates],
    )
    batches: list[SourceBatch] = []
    for row in candidates:
        marker = f"{row.id}:{_revision(row.updated_at)}"
        if marker in done or len(batches) >= limit:
            continue
        if row.deleted_at is not None:
            batches.append(SourceBatch("calendar", str(row.id), (), replace=True, marker=marker))
            continue
        entry = CalendarEntry.model_validate_json(
            encryptor.decrypt(user_id, CALENDAR_LEVEL, row.details)
        )
        if entry.status == "canceled":
            batches.append(SourceBatch("calendar", str(row.id), (), replace=True, marker=marker))
            continue
        batches.append(
            replace(
                calendar_batch(entry, event_id=row.id, starts_at=row.starts_at, tz=tz),
                marker=marker,
            )
        )
    return batches


async def untis_batches(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    tz: ZoneInfo,
    limit: int,
) -> list[SourceBatch]:
    today = now.astimezone(tz).date()
    rows = await session.scalars(
        select(UntisLesson)
        .where(
            UntisLesson.user_id == user_id,
            UntisLesson.lesson_date >= today - UNTIS_PAST,
            UntisLesson.lesson_date <= today + UNTIS_FUTURE,
        )
        .order_by(UntisLesson.updated_at.desc())
        .limit(limit * 4)
    )
    candidates = list(rows)
    done = await _processed(
        session,
        user_id=user_id,
        source_type="untis",
        ids=[f"{r.id}:{_revision(r.updated_at)}" for r in candidates],
    )
    batches: list[SourceBatch] = []
    for row in candidates:
        marker = f"{row.id}:{_revision(row.updated_at)}"
        if marker in done or len(batches) >= limit:
            continue
        if row.deleted_at is not None:
            batches.append(SourceBatch("untis", str(row.id), (), replace=True, marker=marker))
            continue
        details = json.loads(encryptor.decrypt(user_id, UNTIS_LEVEL, row.details))
        batches.append(
            replace(untis_batch(details, lesson_id=row.id, starts_at=row.starts_at), marker=marker)
        )
    return batches
