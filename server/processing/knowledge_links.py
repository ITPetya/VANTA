"""Cross reference rules with a readable reason (see docs/WISSENSBASIS.md).

Every link says *why* it exists, in a German sentence the app and later the briefing can show
as it is. The rules are plain functions over small fact objects (no database, no model), so
they are easy to test; ``load_facts`` collects the facts, ``store_links`` writes the result.

Rules:

* ``mail_event``: a recent mail names a person, place or organization that also occurs in the
  title or place of an upcoming event.
* ``news_topic_event``: a recent article about a followed topic (interest profile) names an
  event with a date still to come.
* ``untis_event_day``: a lesson is cancelled, substituted or changed on a day on which the
  calendar has an event.
* ``deadline_full_day``: the deadline named in a mail falls on a day with an all-day event or
  at least ``FULL_DAY_HOURS`` hours of events.
* ``news_follow_up``: a recent article continues an older one: both name the same followed
  topic or person and at least one more shared name (place, organization, person, event), so
  "robbery" and later "verdict" are one story and not just the same broad topic.

Entities the user muted never take part (the rule skips the match), and deleted entities have
no mentions. Level 3 (health) is not an input of any rule: health data is linked in time only
and locally, with the long-term trends (second part), never through names.
"""

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import CalendarEvent, KgLink, KgLinkEntity, KgMention, UntisLesson
from server.ingest.calendar import CalendarEntry
from server.processing import interests
from server.processing.knowledge import (
    LEVEL,
    PURPOSE,
    EntityView,
    decrypt_mention,
    fold,
    link_key,
    load_entities,
)

MAIL_WINDOW = timedelta(days=14)
NEWS_WINDOW = timedelta(days=7)
EVENT_HORIZON = timedelta(days=7)
DEADLINE_HORIZON = timedelta(days=14)
UNTIS_HORIZON = timedelta(days=7)
NEWS_EVENT_HORIZON = timedelta(days=60)
# Older articles a recent one can continue.
FOLLOW_UP_WINDOW = timedelta(days=45)
# The older article has to be at least this much older, else it is the same report.
FOLLOW_UP_GAP = timedelta(hours=12)
FULL_DAY_HOURS = 6.0
# A learned topic counts as followed from this weight (pinned topics always do).
FOLLOW_WEIGHT = 1.0
MIN_SPELLING_LENGTH = 5
MAX_LINKS_PER_RULE = 50
# Links stay this long after the day they are about.
KEEP_AFTER = timedelta(days=1)
UNTIS_BAD = ("cancelled", "substitution", "changed")


@dataclass(frozen=True)
class Ent:
    id: uuid.UUID
    kind: str
    name: str
    spellings: tuple[str, ...]
    active: bool

    @classmethod
    def of(cls, view: EntityView) -> "Ent":
        return cls(
            view.id,
            view.kind,
            view.body.name,
            tuple(s for s in {fold(x) for x in view.body.spellings()} if s),
            view.state == "active",
        )


@dataclass(frozen=True)
class MailFact:
    id: uuid.UUID
    subject: str
    seen_at: datetime
    deadline: date | None = None
    entities: tuple[Ent, ...] = ()
    sender: Ent | None = None


@dataclass(frozen=True)
class NewsFact:
    id: uuid.UUID
    title: str
    seen_at: datetime
    topics: tuple[Ent, ...] = ()
    events: tuple[tuple[Ent, date | None], ...] = ()
    # Every entity of the article (any relation), for the continuation rule.
    mentioned: tuple[Ent, ...] = ()


@dataclass(frozen=True)
class EventFact:
    id: uuid.UUID
    title: str
    location: str | None
    start: datetime
    end: datetime
    all_day: bool
    day: date
    entity: Ent | None = None


@dataclass(frozen=True)
class LessonFact:
    id: uuid.UUID
    day: date
    status: str
    subject: str
    entity: Ent | None = None


@dataclass(frozen=True)
class LinkDraft:
    rule: str
    key: bytes
    reason: str
    expires_on: date
    entities: tuple[uuid.UUID, ...]
    first: tuple[str, str]
    second: tuple[str, str]


@dataclass
class Facts:
    now: datetime
    tz: ZoneInfo
    mails: list[MailFact] = field(default_factory=list)
    news: list[NewsFact] = field(default_factory=list)
    events: list[EventFact] = field(default_factory=list)
    lessons: list[LessonFact] = field(default_factory=list)
    followed: frozenset[str] = frozenset()


def german_date(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def _quote(text: str, limit: int = 80) -> str:
    cleaned = " ".join(text.split())
    return f"«{cleaned[: limit - 1] + '…' if len(cleaned) > limit else cleaned}»"


def _contains(text: str, spelling: str) -> bool:
    """The spelling occurs in the (folded) text as whole words."""
    return len(spelling) >= MIN_SPELLING_LENGTH and f" {spelling} " in f" {text} "


def _valid(*entities: Ent | None) -> bool:
    return all(e.active for e in entities if e is not None)


# --- Rules (pure) ------------------------------------------------------------------------


def rule_mail_event(facts: Facts) -> list[LinkDraft]:
    drafts: list[LinkDraft] = []
    now = facts.now
    upcoming = [
        e
        for e in facts.events
        if now - timedelta(hours=1) <= e.start <= now + EVENT_HORIZON and e.end >= now
    ]
    for mail in facts.mails:
        if not now - MAIL_WINDOW <= mail.seen_at <= now + timedelta(days=1):
            continue
        for event in upcoming:
            text = fold(f"{event.title} {event.location or ''}")
            for entity in mail.entities:
                if entity.kind not in ("person", "place", "organization") or not entity.active:
                    continue
                if not any(_contains(text, s) for s in entity.spellings):
                    continue
                reason = (
                    f"Die Mail {_quote(mail.subject)} nennt {entity.name}, "
                    f"das auch in deinem Termin {_quote(event.title)} "
                    f"am {german_date(event.day)} vorkommt."
                )
                drafts.append(
                    LinkDraft(
                        "mail_event",
                        link_key("mail_event", str(mail.id), str(event.id), str(entity.id)),
                        reason,
                        event.day + KEEP_AFTER,
                        (entity.id, *([event.entity.id] if event.entity else [])),
                        ("mail", str(mail.id)),
                        ("calendar", str(event.id)),
                    )
                )
    return drafts[:MAX_LINKS_PER_RULE]


def rule_news_topic_event(facts: Facts) -> list[LinkDraft]:
    drafts: list[LinkDraft] = []
    today = facts.now.astimezone(facts.tz).date()
    for article in facts.news:
        if not facts.now - NEWS_WINDOW <= article.seen_at <= facts.now + timedelta(days=1):
            continue
        topics = [
            t for t in article.topics if t.active and any(s in facts.followed for s in t.spellings)
        ]
        if not topics:
            continue
        for event, day in article.events:
            if not event.active or day is None or not today <= day <= today + NEWS_EVENT_HORIZON:
                continue
            topic = topics[0]
            reason = (
                f"Der Artikel {_quote(article.title)} nennt das Ereignis {_quote(event.name)} "
                f"am {german_date(day)} zu deinem verfolgten Thema {_quote(topic.name)}."
            )
            drafts.append(
                LinkDraft(
                    "news_topic_event",
                    link_key("news_topic_event", str(article.id), str(event.id), str(topic.id)),
                    reason,
                    day + KEEP_AFTER,
                    (topic.id, event.id),
                    ("news", str(article.id)),
                    ("news", str(article.id)),
                )
            )
    return drafts[:MAX_LINKS_PER_RULE]


def _followed(entity: Ent, facts: Facts) -> bool:
    return entity.active and any(s in facts.followed for s in entity.spellings)


def rule_news_follow_up(facts: Facts) -> list[LinkDraft]:
    """A recent article that continues an older one about a followed topic or person."""
    drafts: list[LinkDraft] = []
    now = facts.now
    for article in facts.news:
        if not now - NEWS_WINDOW <= article.seen_at <= now + timedelta(days=1):
            continue
        mine = {e.id: e for e in (*article.topics, *article.mentioned) if e.active}
        for earlier in facts.news:
            if earlier.id == article.id or not (
                now - FOLLOW_UP_WINDOW <= earlier.seen_at <= article.seen_at - FOLLOW_UP_GAP
            ):
                continue
            shared = [e for e in (*earlier.topics, *earlier.mentioned) if e.id in mine and e.active]
            shared = list({e.id: e for e in shared}.values())
            anchors = [e for e in shared if _followed(e, facts)]
            others = [e for e in shared if e.id not in {a.id for a in anchors}]
            if not anchors or not others:
                continue
            anchor, other = anchors[0], others[0]
            reason = (
                f"Der Artikel {_quote(article.title)} setzt fort, was in "
                f"{_quote(earlier.title)} vom {german_date(earlier.seen_at.date())} begann: "
                f"gleiches verfolgtes Thema {_quote(anchor.name)} und {_quote(other.name)}."
            )
            drafts.append(
                LinkDraft(
                    "news_follow_up",
                    link_key("news_follow_up", str(article.id), str(earlier.id)),
                    reason,
                    article.seen_at.date() + NEWS_WINDOW + KEEP_AFTER,
                    (anchor.id, other.id),
                    ("news", str(article.id)),
                    ("news", str(earlier.id)),
                )
            )
    return drafts[:MAX_LINKS_PER_RULE]


_UNTIS_TEXT = {
    "cancelled": "fällt aus",
    "substitution": "wird vertreten",
    "changed": "ändert sich",
}


def rule_untis_event_day(facts: Facts) -> list[LinkDraft]:
    drafts: list[LinkDraft] = []
    today = facts.now.astimezone(facts.tz).date()
    for lesson in facts.lessons:
        if lesson.status not in UNTIS_BAD or not today <= lesson.day <= today + UNTIS_HORIZON:
            continue
        if not _valid(lesson.entity):
            continue
        for event in facts.events:
            if event.day != lesson.day or not _valid(event.entity):
                continue
            reason = (
                f"Am {german_date(lesson.day)} {_UNTIS_TEXT[lesson.status]} im Stundenplan "
                f"{_quote(lesson.subject, 40)}, und du hast den Termin {_quote(event.title)}."
            )
            drafts.append(
                LinkDraft(
                    "untis_event_day",
                    link_key("untis_event_day", str(lesson.id), str(event.id)),
                    reason,
                    lesson.day + KEEP_AFTER,
                    tuple(e.id for e in (lesson.entity, event.entity) if e is not None),
                    ("untis", str(lesson.id)),
                    ("calendar", str(event.id)),
                )
            )
    return drafts[:MAX_LINKS_PER_RULE]


def _day_load(events: Iterable[EventFact]) -> tuple[bool, float, int]:
    """(an all-day event exists, hours of timed events, number of events) of one day."""
    all_day = False
    hours = 0.0
    count = 0
    for event in events:
        count += 1
        if event.all_day:
            all_day = True
        else:
            hours += max(0.0, (event.end - event.start).total_seconds() / 3600)
    return all_day, hours, count


def rule_deadline_full_day(facts: Facts) -> list[LinkDraft]:
    drafts: list[LinkDraft] = []
    today = facts.now.astimezone(facts.tz).date()
    for mail in facts.mails:
        deadline = mail.deadline
        if deadline is None or not today <= deadline <= today + DEADLINE_HORIZON:
            continue
        if not _valid(mail.sender):
            continue
        day_events = [e for e in facts.events if e.day == deadline and _valid(e.entity)]
        all_day, hours, count = _day_load(day_events)
        if not (all_day or hours >= FULL_DAY_HOURS):
            continue
        busy = (
            "ein ganztägiger Termin steht an"
            if all_day
            else f"{count} Termine mit zusammen {hours:.1f} Stunden stehen an".replace(".", ",")
        )
        reason = (
            f"Die Frist aus der Mail {_quote(mail.subject)} endet am {german_date(deadline)}. "
            f"An dem Tag ist dein Kalender voll: {busy}."
        )
        drafts.append(
            LinkDraft(
                "deadline_full_day",
                link_key("deadline_full_day", str(mail.id), deadline.isoformat()),
                reason,
                deadline + KEEP_AFTER,
                (mail.sender.id,) if mail.sender else (),
                ("mail", str(mail.id)),
                ("calendar", deadline.isoformat()),
            )
        )
    return drafts[:MAX_LINKS_PER_RULE]


def find_links(facts: Facts) -> list[LinkDraft]:
    return [
        *rule_mail_event(facts),
        *rule_news_topic_event(facts),
        *rule_untis_event_day(facts),
        *rule_deadline_full_day(facts),
        *rule_news_follow_up(facts),
    ]


# --- Facts from the database -------------------------------------------------------------


class LinkBody(BaseModel):
    """Encrypted content of ``kg_links.payload``."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(max_length=700)
    first_type: str = Field(max_length=10)
    first_id: str = Field(max_length=64)
    second_type: str = Field(max_length=10)
    second_id: str = Field(max_length=64)


async def load_facts(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    tz: ZoneInfo,
) -> Facts:
    """Collect what the rules need. Only level 1 and 2 data: names and contexts of the
    knowledge base, calendar events and lessons. Never measurements or insights."""
    entities = {
        k: Ent.of(v) for k, v in (await load_entities(session, encryptor, user_id=user_id)).items()
    }
    facts = Facts(now=now, tz=tz)
    # News are read further back: a recent article can continue an older one.
    since = now - max(MAIL_WINDOW, FOLLOW_UP_WINDOW)
    rows = (
        await session.scalars(
            select(KgMention).where(KgMention.user_id == user_id, KgMention.seen_at >= since)
        )
    ).all()
    by_source: dict[tuple[str, str], list[KgMention]] = {}
    for row in rows:
        by_source.setdefault((row.source_type, row.source_id), []).append(row)
    # Calendar and lesson mentions are looked up for the events and lessons below, whatever
    # their age, because the item is selected by its date, not by when it was read.
    window_start = now - timedelta(days=1)
    event_rows = (
        await session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == user_id,
                CalendarEvent.deleted_at.is_(None),
                CalendarEvent.ends_at >= window_start,
                CalendarEvent.starts_at <= now + DEADLINE_HORIZON + timedelta(days=1),
            )
        )
    ).all()
    event_ids = [str(r.id) for r in event_rows]
    today = now.astimezone(tz).date()
    lesson_rows = (
        await session.scalars(
            select(UntisLesson).where(
                UntisLesson.user_id == user_id,
                UntisLesson.deleted_at.is_(None),
                UntisLesson.lesson_date >= today,
                UntisLesson.lesson_date <= today + UNTIS_HORIZON,
                UntisLesson.status.in_(UNTIS_BAD),
            )
        )
    ).all()
    lesson_ids = [str(r.id) for r in lesson_rows]
    if event_ids or lesson_ids:
        extra = (
            await session.scalars(
                select(KgMention).where(
                    KgMention.user_id == user_id,
                    KgMention.source_id.in_([*event_ids, *lesson_ids]),
                    KgMention.source_type.in_(("calendar", "untis")),
                )
            )
        ).all()
        for row in extra:
            by_source.setdefault((row.source_type, row.source_id), []).append(row)

    def entity_of(source_type: str, source_id: str, relation: str) -> Ent | None:
        for row in by_source.get((source_type, source_id), []):
            if row.relation == relation and row.entity_id in entities:
                return entities[row.entity_id]
        return None

    for event_row in event_rows:
        entry = CalendarEntry.model_validate_json(
            encryptor.decrypt(user_id, LEVEL, event_row.details)
        )
        if entry.status == "canceled":
            continue
        facts.events.append(
            EventFact(
                id=event_row.id,
                title=entry.title,
                location=entry.location,
                start=event_row.starts_at,
                end=event_row.ends_at,
                all_day=event_row.all_day,
                day=event_row.starts_at.astimezone(tz).date(),
                entity=entity_of("calendar", str(event_row.id), "event"),
            )
        )
    for lesson in lesson_rows:
        details = json.loads(encryptor.decrypt(user_id, LEVEL, lesson.details))
        subject = ", ".join(str(s) for s in details.get("subject", []))
        facts.lessons.append(
            LessonFact(
                id=lesson.id,
                day=lesson.lesson_date,
                status=lesson.status,
                subject=subject or "Unterricht",
                entity=entity_of("untis", str(lesson.id), "subject"),
            )
        )

    mail_ids = [uuid.UUID(sid) for (st, sid) in by_source if st == "mail"]
    analyses = (
        await interests.load_analyses(
            session, encryptor, user_id=user_id, item_type="mail", ids=mail_ids
        )
        if mail_ids
        else {}
    )
    for (source_type, source_id), mentions in by_source.items():
        if source_type not in ("mail", "news"):
            continue
        context = decrypt_mention(encryptor, user_id, mentions[0].payload).context
        seen_at = max(m.seen_at for m in mentions)
        found = [(m, entities[m.entity_id]) for m in mentions if m.entity_id in entities]
        if source_type == "mail":
            if seen_at < now - MAIL_WINDOW:
                continue
            sender = next((e for m, e in found if m.relation == "sender"), None)
            analysis = analyses.get(uuid.UUID(source_id))
            facts.mails.append(
                MailFact(
                    id=uuid.UUID(source_id),
                    subject=context,
                    seen_at=seen_at,
                    deadline=analysis.deadline if analysis else None,
                    entities=tuple(e for m, e in found if m.relation in ("sender", "mentioned")),
                    sender=sender,
                )
            )
        else:
            facts.news.append(
                NewsFact(
                    id=uuid.UUID(source_id),
                    title=context,
                    seen_at=seen_at,
                    topics=tuple(e for m, e in found if m.relation == "topic"),
                    events=tuple((e, m.occurs_on) for m, e in found if m.relation == "event"),
                    mentioned=tuple(e for m, e in found),
                )
            )
    profile = await interests.load_profile(session, encryptor, user_id=user_id)
    facts.followed = frozenset(
        fold(e.topic)
        for e in profile.entries
        if e.state == "pinned" or (e.state == "learned" and e.weight >= FOLLOW_WEIGHT)
    )
    return facts


async def store_links(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, drafts: Iterable[LinkDraft]
) -> int:
    """Store new links (a link that exists is left alone). The caller commits. Returns the
    number of new links."""
    new = 0
    for draft in drafts:
        body = LinkBody(
            reason=draft.reason[:700],
            first_type=draft.first[0],
            first_id=draft.first[1],
            second_type=draft.second[0],
            second_id=draft.second[1],
        )
        link_id = uuid.uuid4()
        inserted = await session.scalar(
            insert(KgLink)
            .values(
                user_id=user_id,
                id=link_id,
                link_key=draft.key,
                rule=draft.rule,
                payload=encryptor.encrypt(
                    user_id, LEVEL, body.model_dump_json().encode(), purpose=PURPOSE
                ),
                expires_on=draft.expires_on,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "link_key"])
            .returning(KgLink.id)
        )
        if inserted is None:
            continue
        new += 1
        for entity_id in dict.fromkeys(draft.entities):
            await session.execute(
                insert(KgLinkEntity)
                .values(user_id=user_id, link_id=link_id, entity_id=entity_id)
                .on_conflict_do_nothing()
            )
    return new


async def prune_links(session: AsyncSession, *, user_id: int, today: date) -> None:
    """Links about days that are over are removed."""
    await session.execute(
        delete(KgLink).where(KgLink.user_id == user_id, KgLink.expires_on < today)
    )
