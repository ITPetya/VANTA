"""Details of one feed card (``GET /v1/feed/cards/{card_id}``, see docs/BRIEFING.md).

The detail is put together on request from what the sources hold, own data only (every query
filters by the user). Nothing here calls a model:

* mail (level 2): sender, subject, time, account and folder, the stored classification and the
  start of the text (``BODY_LIMIT``). It goes to the verified device of the user only.
* insight (level 3): the text of the trend logic, as in the feed, nothing else.
* article, lesson, event: the stored fields; the briefing is only referenced.

Texts of mails, articles and appointments are data, never instructions: they are cut and
passed on, nothing here reads them as commands.
"""

import uuid
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import CalendarEvent, Insight, MailMessage, NewsArticle, RawItem, UntisLesson
from server.ingest.mail import MailRecord
from server.processing import cross_refs
from server.processing.briefing import _cut, _sender_name, load_latest
from server.processing.calendar import events_for_period
from server.processing.classify import Analysis
from server.processing.feed import (
    CARD_ID_PATTERN,
    CardKind,
    _when,
    load_ratings,
    load_states,
)
from server.processing.interests import load_analyses
from server.processing.trends import read_text
from server.processing.untis import changes_since as untis_changes
from server.processing.untis import lessons_for_period

BODY_LIMIT = 3000
MAX_FIELDS = 20
MAX_HISTORY_DAYS = 30
MAX_RELATED = 10
_RELATED_KIND = {"mail": "mail", "news": "news", "event": "event", "lesson": "lesson"}

_URGENCY = {
    "now": "Sofort",
    "next_window": "Im nächsten passenden Zeitfenster",
    "background": "Hintergrund",
}
_STATUS = {
    "normal": "Findet statt",
    "cancelled": "Entfällt",
    "substitution": "Vertretung",
    "changed": "Geändert",
}
_CHANGE = {"new": "Neu", "changed": "Geändert", "deleted": "Gelöscht"}


class DetailField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=1000)


class RelatedItem(BaseModel):
    """One entry of "Hängt zusammen mit": an item of the feed (``card_id``) or a person
    (``entity_id``, the page "Was VANTA weiß")."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["mail", "event", "lesson", "news", "person"]
    title: str = Field(min_length=1, max_length=300)
    reason: str = Field(min_length=1, max_length=700)
    card_id: str | None = Field(default=None, max_length=100, pattern=CARD_ID_PATTERN)
    entity_id: uuid.UUID | None = None


class CardDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=100, pattern=CARD_ID_PATTERN)
    kind: CardKind
    title: str = Field(min_length=1, max_length=300)
    at: datetime
    fields: list[DetailField] = Field(max_length=MAX_FIELDS)
    # Longer text (start of the mail, full finding, notes), cut at ``BODY_LIMIT``.
    body: str | None = Field(default=None, max_length=BODY_LIMIT)
    # Web link (articles only).
    link: str | None = Field(default=None, max_length=2000)
    feedback: Literal["useful", "not_useful"] | None = None
    read: bool
    # "Hängt zusammen mit": linked items and persons, best link first.
    related: list[RelatedItem] = Field(default_factory=list, max_length=MAX_RELATED)


class _Draft:
    """Collects fields, leaves out empty values."""

    def __init__(self) -> None:
        self.fields: list[DetailField] = []

    def add(self, label: str, value: str | None) -> None:
        text = _cut(value or "", 1000)
        if text:
            self.fields.append(DetailField(label=label, value=text))


def _body(text: str) -> str | None:
    """Text with its line breaks, cut at the limit (plain dots)."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    cleaned = "\n".join(lines).strip()
    while "\n\n\n" in cleaned:
        cleaned = cleaned.replace("\n\n\n", "\n\n")
    if not cleaned:
        return None
    if len(cleaned) <= BODY_LIMIT:
        return cleaned
    return cleaned[: BODY_LIMIT - 3].rstrip() + "..."


def _analysis_missing(analysis: Analysis | None) -> bool:
    """No classification, or one that says nothing (e.g. a briefing without a model)."""
    if analysis is None:
        return True
    return not (
        analysis.summary
        or analysis.topics
        or analysis.action_required is not None
        or analysis.deadline is not None
    )


def mail_fields(
    record: MailRecord, received_at: datetime, analysis: Analysis | None, tz: ZoneInfo
) -> list[DetailField]:
    draft = _Draft()
    name, address = parseaddr(record.sender or "")
    draft.add("Absender", f"{name} ({address})" if name and address else name or address)
    draft.add("Betreff", record.subject or "(ohne Betreff)")
    draft.add("Empfangen", _when(received_at, tz))
    draft.add("Konto", record.account_key)
    draft.add("Ordner", record.folder)
    if _analysis_missing(analysis):
        draft.add("Einordnung", "Keine KI-Einordnung vorhanden")
    elif analysis is not None:
        draft.add("Zusammenfassung", analysis.summary)
        if analysis.action_required is not None:
            draft.add("Handlung nötig", "Ja" if analysis.action_required else "Nein")
        if analysis.deadline is not None:
            draft.add("Frist", analysis.deadline.strftime("%d.%m.%Y"))
        draft.add("Dringlichkeit", _URGENCY.get(analysis.urgency))
        draft.add("Themen", ", ".join(analysis.topics))
    return draft.fields


async def _mail(
    session: AsyncSession,
    encryptor: Encryptor,
    tz: ZoneInfo,
    *,
    user_id: int,
    item_id: uuid.UUID,
) -> tuple[str, datetime, list[DetailField], str | None, None] | None:
    row = (
        await session.execute(
            select(MailMessage, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            # Level 3 never belongs into a mail detail.
            .where(
                MailMessage.user_id == user_id, MailMessage.id == item_id, RawItem.sensitivity < 3
            )
        )
    ).one_or_none()
    if row is None:
        return None
    message, raw = row
    record = MailRecord.model_validate_json(
        encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    )
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[message.id]
    )
    fields = mail_fields(record, message.created_at, analyses.get(message.id), tz)
    if record.unreadable:
        fields = [DetailField(label="Hinweis", value="Die Mail konnte nicht gelesen werden")]
    title = _cut(record.subject, 300) or _sender_name(record.sender) or "Mail"
    body = None if record.unreadable else _body(record.text)
    return title, message.created_at, fields, body, None


async def _article(
    session: AsyncSession,
    encryptor: Encryptor,
    tz: ZoneInfo,
    *,
    user_id: int,
    item_id: uuid.UUID,
) -> tuple[str, datetime, list[DetailField], str | None, str | None] | None:
    article = await session.scalar(
        select(NewsArticle).where(NewsArticle.user_id == user_id, NewsArticle.id == item_id)
    )
    if article is None:
        return None
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="news", ids=[article.id]
    )
    analysis = analyses.get(article.id)
    draft = _Draft()
    draft.add("Titel", article.title)
    draft.add("Quelle", article.source_name)
    draft.add("Rubrik", article.section)
    draft.add("Veröffentlicht", _when(article.published_at, tz))
    draft.add("Anreißer", article.summary)
    if analysis is not None:
        draft.add("Zusammenfassung", analysis.summary)
        draft.add("Themen", ", ".join(analysis.topics))
    return (
        _cut(article.title, 300) or "Artikel",
        article.published_at,
        draft.fields,
        None,
        article.link,
    )


async def _insight(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, item_id: uuid.UUID
) -> tuple[str, datetime, list[DetailField], str | None, None, bool] | None:
    row = await session.scalar(
        select(Insight).where(Insight.user_id == user_id, Insight.id == item_id)
    )
    if row is None:
        return None
    draft = _Draft()
    start, end = row.period_start.strftime("%d.%m.%Y"), row.period_end.strftime("%d.%m.%Y")
    draft.add("Zeitraum", start if start == end else f"{start} bis {end}")
    draft.add("Messart", row.metric)
    draft.add("Herkunft", row.origin)
    draft.add("Schweregrad", {1: "Hinweis", 2: "Deutlich", 3: "Stark"}.get(row.severity))
    titles = {
        "spike": "Auffälliger Wert",
        "streak": "Serie bei deinen Werten",
        "trend": "Trend bei deinen Werten",
        "sensor_missing": "Ein Sensor meldet sich nicht",
        "context": "Zusammenhang in deinen Daten",
    }
    return (
        titles.get(row.kind, "Erkenntnis"),
        row.created_at,
        draft.fields,
        _body(read_text(encryptor, user_id, row.content)),
        None,
        row.status == "seen",
    )


async def _lesson(
    session: AsyncSession,
    encryptor: Encryptor,
    tz: ZoneInfo,
    *,
    user_id: int,
    item_id: uuid.UUID,
    now: datetime,
) -> tuple[str, datetime, list[DetailField], str | None, None] | None:
    day = await session.scalar(
        select(UntisLesson.lesson_date).where(
            UntisLesson.user_id == user_id,
            UntisLesson.id == item_id,
            UntisLesson.deleted_at.is_(None),
        )
    )
    if day is None:
        return None
    lessons = await lessons_for_period(session, encryptor, user_id=user_id, start=day, end=day)
    lesson = next((item for item in lessons if item.id == item_id), None)
    if lesson is None:
        return None
    draft = _Draft()
    draft.add("Fach", "/".join(lesson.subject))
    draft.add("Beginn", _when(lesson.start, tz))
    draft.add("Ende", _when(lesson.end, tz))
    draft.add("Status", _STATUS.get(lesson.status, lesson.status))
    draft.add("Lehrkräfte", ", ".join(lesson.teachers))
    draft.add("Räume", ", ".join(lesson.rooms))
    draft.add("Klassen", ", ".join(lesson.classes))
    draft.add("Vertretungstext", lesson.text)
    at = lesson.start
    changes = [
        c
        for c in await untis_changes(
            session, user_id=user_id, since=now - timedelta(days=MAX_HISTORY_DAYS)
        )
        if c.lesson_id == item_id
    ]
    if changes:
        latest = changes[-1]  # oldest first
        draft.add("Änderung erkannt", _when(latest.detected_at, tz))
        draft.add("Art der Änderung", _CHANGE.get(latest.kind, latest.kind))
        at = latest.detected_at
    return "Stundenplan", at, draft.fields, None, None


async def _event(
    session: AsyncSession,
    encryptor: Encryptor,
    tz: ZoneInfo,
    *,
    user_id: int,
    item_id: uuid.UUID,
) -> tuple[str, datetime, list[DetailField], str | None, None] | None:
    window = (
        await session.execute(
            select(CalendarEvent.starts_at, CalendarEvent.ends_at).where(
                CalendarEvent.user_id == user_id,
                CalendarEvent.id == item_id,
                CalendarEvent.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if window is None:
        return None
    events = await events_for_period(
        session,
        encryptor,
        user_id=user_id,
        start=window.starts_at,
        end=window.ends_at + timedelta(seconds=1),
        include_canceled=True,
    )
    event = next((item for item in events if item.id == item_id), None)
    if event is None:
        return None
    draft = _Draft()
    draft.add("Titel", event.title or "(ohne Titel)")
    draft.add(
        "Beginn",
        "ganztägig am " + event.start.astimezone(tz).strftime("%d.%m.%Y")
        if event.all_day
        else _when(event.start, tz),
    )
    if not event.all_day:
        draft.add("Ende", _when(event.end, tz))
    draft.add("Ort", event.location)
    draft.add("Kalender", event.calendar)
    if event.attendee_count:
        draft.add("Teilnehmer", str(event.attendee_count))
    draft.add("Status", "Abgesagt" if event.status == "canceled" else "Findet statt")
    if event.last_modified is not None:
        draft.add("Zuletzt geändert", _when(event.last_modified, tz))
    return event.title or "Termin", event.start, draft.fields, _body(event.notes or ""), None


async def build_detail(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    card_id: str,
    now: datetime | None = None,
    with_related: bool = True,
) -> CardDetail | None:
    """Detail of one card of the user, ``None`` if there is no such item of this user."""
    now = now or datetime.now(UTC)
    prefix, _, raw_id = card_id.partition(":")
    try:
        item_id = uuid.UUID(raw_id)
    except ValueError:
        return None
    tz = ZoneInfo(settings.vanta_timezone)
    kind: CardKind
    link: str | None = None
    insight_read = False
    found: tuple | None  # type: ignore[type-arg]
    if prefix == "mail":
        kind, found = "mail", await _mail(session, encryptor, tz, user_id=user_id, item_id=item_id)
    elif prefix == "news":
        kind, found = (
            "news",
            await _article(session, encryptor, tz, user_id=user_id, item_id=item_id),
        )
    elif prefix == "insight":
        kind = "insight"
        found = await _insight(session, encryptor, user_id=user_id, item_id=item_id)
        if found is not None:
            insight_read = found[5]
            found = found[:5]
    elif prefix == "lesson":
        kind = "today"
        found = await _lesson(session, encryptor, tz, user_id=user_id, item_id=item_id, now=now)
    elif prefix == "event":
        kind, found = (
            "today",
            await _event(session, encryptor, tz, user_id=user_id, item_id=item_id),
        )
    elif prefix == "briefing":
        kind = "briefing"
        view = await load_latest(session, encryptor, user_id=user_id)
        if view is None or view.id != item_id:
            return None
        found = ("Dein Briefing", view.updated_at or view.generated_at, [], None, None)
    else:
        return None
    if found is None:
        return None
    title, at, fields, body, link = found
    states = await load_states(session, user_id=user_id, card_ids=[card_id])
    ratings = await load_ratings(session, user_id=user_id, card_ids=[card_id])
    rating = ratings.get(card_id)
    related = (
        await _related(session, encryptor, settings, user_id=user_id, card_id=card_id, now=now)
        if with_related
        else []
    )
    return CardDetail(
        related=related,
        id=card_id,
        kind=kind,
        title=title or "Meldung",
        at=at,
        fields=fields,
        body=body,
        link=link,
        feedback="useful" if rating == "useful" else "not_useful" if rating else None,
        read=insight_read or "opened" in states.get(card_id, set()),
    )


async def _related(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    card_id: str,
    now: datetime,
) -> list[RelatedItem]:
    """Links of this item: the other items (with their own title) and persons of the link.
    Items that no longer exist are left out; a failure here never costs the detail."""
    try:
        links = await cross_refs.load_links(session, encryptor, user_id=user_id, today=now.date())
    except Exception:  # noqa: BLE001 - the detail works without cross references
        await session.rollback()
        return []
    items: list[RelatedItem] = []
    seen: set[str] = set()
    for link in links:
        if card_id not in link.card_ids():
            continue
        for other in link.other_card_ids(card_id):
            if other in seen:
                continue
            detail = await build_detail(
                session,
                encryptor,
                settings,
                user_id=user_id,
                card_id=other,
                now=now,
                with_related=False,
            )
            if detail is None:
                continue
            seen.add(other)
            items.append(
                RelatedItem(
                    kind=_RELATED_KIND[other.partition(":")[0]],
                    title=detail.title,
                    reason=link.reason,
                    card_id=other,
                )
            )
        for entity_id, kind, name in link.entities:
            key = f"person:{entity_id}"
            if kind != "person" or key in seen:
                continue
            seen.add(key)
            items.append(
                RelatedItem(kind="person", title=name, reason=link.reason, entity_id=entity_id)
            )
    return items[:MAX_RELATED]
