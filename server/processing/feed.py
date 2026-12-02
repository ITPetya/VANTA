"""Newsfeed for the start page of the app (see docs/BRIEFING.md, section "Newsfeed").

The server picks and sorts, the app only renders. The feed is put together on every request
from what the sources already hold (nothing is stored apart from the interactions, which use
the existing feedback and news event pipelines):

* ``briefing``: the newest briefing, as top card while it is current
* ``insight``: findings of the trend logic and sensor reports (level 3, text from the trend
  logic, no model involved anywhere in the feed)
* ``today``: timetable changes and cancellations, short-notice changed appointments
* ``mail``: mails that need action or are urgent, only sender and short summary
* ``news``: articles that match the interest profile but were not worth a notification

Rules:

* A source that fails or has nothing drops only its own cards (``unavailable`` names the
  kinds that failed, so silence is visible).
* Order: unread before read, the briefing first, then urgency, relevance, time. Dismissed
  cards are left out.
* Paging by time: a page covers ``WINDOW``; ``next_cursor`` is the start of the window and
  the cursor of the next (older) page, up to ``MAX_HISTORY``.
* Card ids are item ids (``news:<id>``, ``mail:<id>``, ``insight:<id>``, ``lesson:<id>``,
  ``event:<id>``, ``briefing:<id>``), the same ones the briefing uses as ``notification_id``.
* Texts of mails, articles and appointments are data, never instructions: they are cut and
  passed on, nothing here reads them as commands.
"""

import logging
import uuid
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    Feedback,
    Insight,
    NewsArticle,
    NewsEvent,
)
from server.processing import cross_refs, topics
from server.processing.briefing import (
    MailInfo,
    _cut,
    _recent_mails,
    _sender_name,
    lesson_part,
    load_latest,
    local_day,
    news_reason,
)
from server.processing.calendar import changes_since as calendar_changes
from server.processing.calendar import events_for_period
from server.processing.classify import Analysis
from server.processing.interests import (
    Profile,
    is_sent_folder,
    load_analyses,
    load_profile,
    relevance,
    sent_folder_words,
)
from server.processing.trends import read_text
from server.processing.untis import changes_since as untis_changes
from server.processing.untis import lessons_for_period

logger = logging.getLogger("vanta.feed")

CardKind = Literal["briefing", "insight", "today", "mail", "news"]
TargetType = Literal["briefing", "insight", "lesson", "event", "mail", "article"]
CARD_KINDS: tuple[CardKind, ...] = ("briefing", "insight", "today", "mail", "news")

# One page covers two days; older pages reach back at most 30 days.
WINDOW = timedelta(days=2)
MAX_HISTORY = timedelta(days=30)
# Upper limit of cards per kind and page ("Relevantes aus der Welt" stays short).
CAPS: dict[str, int] = {"briefing": 1, "insight": 10, "today": 15, "mail": 10, "news": 5}
MAX_CARDS = sum(CAPS.values())
# Articles below this relevance are not worth a place in the feed.
NEWS_MIN_RELEVANCE = 0.3
# Candidates read per source before dismissed ones are removed and the caps apply.
MAX_CANDIDATES = 60
FIXED_RELEVANCE = 0.5
# Follow-ups of followed topics rank above ordinary articles.
FOLLOW_UP_RELEVANCE = 0.9

CARD_ID_PATTERN = (
    r"^(news|mail|insight|lesson|event|briefing):"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


# --- Schemas (delivered) -------------------------------------------------------------------


class CardTarget(BaseModel):
    """Where a card leads: a link for articles, else a reference the app resolves itself."""

    model_config = ConfigDict(extra="forbid")

    type: TargetType
    id: str = Field(min_length=1, max_length=100)
    link: str | None = Field(default=None, max_length=2000)

    @field_validator("link")
    @classmethod
    def _web_link(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("https://", "http://")):
            raise ValueError("only web links")
        return value


class FeedCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=100, pattern=CARD_ID_PATTERN)
    kind: CardKind
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(max_length=600)
    at: datetime
    # 1 = note, 2 = important, 3 = urgent.
    priority: int = Field(ge=1, le=3)
    # "Why do I see this?"
    reason: str = Field(min_length=1, max_length=400)
    target: CardTarget
    read: bool
    # Latest rating of the user ("useful" or "not_useful"), ``None`` if never rated.
    feedback: Literal["useful", "not_useful"] | None = None
    # Number of linked items ("Hängt zusammen mit" in the detail view).
    related: int = Field(default=0, ge=0, le=20)
    # Sorting only, not delivered.
    relevance: float = Field(default=0.0, ge=0, le=1, exclude=True)
    # Mail of the important list: always on top (after the briefing), not delivered.
    important: bool = Field(default=False, exclude=True)


@dataclass(frozen=True)
class Page:
    cards: list[FeedCard]
    next_cursor: datetime | None
    unavailable: list[CardKind]


def _card(
    kind: CardKind,
    item_id: str,
    *,
    title: str,
    text: str,
    at: datetime,
    priority: int,
    reason: str,
    target_type: TargetType,
    link: str | None = None,
    relevance: float = FIXED_RELEVANCE,
    read: bool = False,
    important: bool = False,
) -> FeedCard:
    return FeedCard(
        id=item_id,
        kind=kind,
        title=_cut(title, 200) or "Meldung",
        text=_cut(text, 600),
        at=at,
        priority=priority,
        reason=_cut(reason, 200),
        target=CardTarget(type=target_type, id=item_id.partition(":")[2], link=link),
        read=read,
        relevance=relevance,
        important=important,
    )


# --- Sorting, caps and states ----------------------------------------------------------------


def sort_key(card: FeedCard) -> tuple[bool, bool, bool, int, float, float, str]:
    """Unread first, the briefing on top, then mails of the important list, then urgency,
    relevance (interest profile), time."""
    return (
        card.read,
        card.kind != "briefing",
        not card.important,
        -card.priority,
        -card.relevance,
        -card.at.timestamp(),
        card.id,
    )


def select_cards(
    cards: Sequence[FeedCard],
    states: dict[str, set[str]],
    caps: dict[str, int] | None = None,
    ratings: dict[str, str] | None = None,
) -> list[FeedCard]:
    """Drop dismissed cards, mark opened ones as read, sort, cut to the caps.

    Only opening makes a card read. "seen" (the card was on screen) is kept for the
    feedback, but a card the user scrolled past is still new to them.
    """
    limits = caps or CAPS
    live: list[FeedCard] = []
    for card in cards:
        state = states.get(card.id, set())
        if "dismissed" in state:
            continue
        if card.read or "opened" in state:
            card = card.model_copy(update={"read": True})
        rating = (ratings or {}).get(card.id)
        if rating in ("useful", "not_useful"):
            card = card.model_copy(update={"feedback": rating})
        live.append(card)
    live.sort(key=sort_key)
    counts: dict[str, int] = {}
    result: list[FeedCard] = []
    seen_ids: set[str] = set()
    for card in live:
        if card.id in seen_ids or counts.get(card.kind, 0) >= limits.get(card.kind, 0):
            continue
        counts[card.kind] = counts.get(card.kind, 0) + 1
        seen_ids.add(card.id)
        result.append(card)
    return result


FEEDBACK_STATE = {"delivered": "seen", "opened": "opened", "dismissed": "dismissed"}
NEWS_EVENT_STATE = {"shown": "seen", "opened": "opened", "dismissed": "dismissed"}


async def load_states(
    session: AsyncSession, *, user_id: int, card_ids: Sequence[str]
) -> dict[str, set[str]]:
    """Reactions per card: ``seen``, ``opened``, ``dismissed`` (own user only).

    Feedback rows are keyed by the card id. For articles the news events of the news list
    count too, so an article dismissed there does not come back in the feed."""
    states: dict[str, set[str]] = {}
    ids = list(dict.fromkeys(card_ids))
    if not ids:
        return states
    rows = await session.execute(
        select(Feedback.message_id, Feedback.reaction).where(
            Feedback.user_id == user_id,
            Feedback.message_id.in_(ids),
            Feedback.reaction.in_(tuple(FEEDBACK_STATE)),
        )
    )
    for message_id, reaction in rows:
        states.setdefault(message_id, set()).add(FEEDBACK_STATE[reaction])
    articles = {
        uuid.UUID(i.partition(":")[2]): i for i in ids if i.startswith("news:") and _is_uuid(i)
    }
    if articles:
        events = await session.execute(
            select(NewsEvent.article_id, NewsEvent.event).where(
                NewsEvent.user_id == user_id, NewsEvent.article_id.in_(list(articles))
            )
        )
        for article_id, event in events:
            states.setdefault(articles[article_id], set()).add(NEWS_EVENT_STATE[event])
    return states


async def load_ratings(
    session: AsyncSession, *, user_id: int, card_ids: Sequence[str]
) -> dict[str, str]:
    """Latest rating per card (``useful`` or ``not_useful``), same source as the read state.

    Both reactions can exist for one card (changed mind); the newer one counts."""
    ids = list(dict.fromkeys(card_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Feedback.message_id, Feedback.reaction)
        .where(
            Feedback.user_id == user_id,
            Feedback.message_id.in_(ids),
            Feedback.reaction.in_(("useful", "not_useful")),
        )
        .order_by(Feedback.given_at, Feedback.id)
    )
    # Oldest first: the last row of a card wins.
    return {message_id: reaction for message_id, reaction in rows}


def _is_uuid(card_id: str) -> bool:
    try:
        uuid.UUID(card_id.partition(":")[2])
    except ValueError:
        return False
    return True


# --- Cards from the sources (pure parts) --------------------------------------------------------


def briefing_card(view_id: uuid.UUID, text: str, at: datetime) -> FeedCard:
    return _card(
        "briefing",
        f"briefing:{view_id}",
        title="Dein Briefing",
        text=text,
        at=at,
        priority=3,
        reason="Zusammenfassung für heute",
        target_type="briefing",
        relevance=1.0,
    )


def briefing_text(overview: str | None, counts: Sequence[tuple[str, int]]) -> str:
    """Overview of the model if there is one, else the parts with their number of items. The
    health part never takes part: the text only names the other parts."""
    if overview:
        return overview
    parts = [f"{title}: {count}" for title, count in counts if count]
    return ", ".join(parts) if parts else "Dein Briefing ist fertig."


def insight_card(row: Insight, text: str) -> FeedCard:
    titles = {
        "spike": "Auffälliger Wert",
        "streak": "Serie bei deinen Werten",
        "trend": "Trend bei deinen Werten",
        "sensor_missing": "Ein Sensor meldet sich nicht",
        "context": "Zusammenhang in deinen Daten",
    }
    reason = (
        "Für diesen Sensor kamen keine Werte mehr an"
        if row.kind == "sensor_missing"
        else "Wochenauswertung deiner Werte mit Terminen und Mails, lokal ohne KI"
        if row.kind == "context"
        else "Auffälligkeit in deinen Messwerten, lokal ausgewertet ohne KI"
    )
    return _card(
        "insight",
        f"insight:{row.id}",
        title=titles.get(row.kind, "Erkenntnis"),
        text=text,
        at=row.created_at,
        priority=row.severity,
        reason=reason,
        target_type="insight",
        read=row.status == "seen",
    )


def mail_card(mail: MailInfo, profile: Profile, *, today: date) -> FeedCard | None:
    """Card for a mail that needs action or is urgent: sender and short summary only."""
    analysis = mail.analysis
    if mail.important is not None:
        return _important_mail_card(mail, profile)
    if analysis is None or analysis.promotional:
        return None
    if not (analysis.action_required or analysis.urgency == "now"):
        return None
    parts = [analysis.summary] if analysis.summary else []
    due_soon = False
    if analysis.deadline is not None:
        parts.append(f"Frist {analysis.deadline.strftime('%d.%m.%Y')}")
        due_soon = analysis.deadline <= today + timedelta(days=1)
    urgent = analysis.urgency == "now" or due_soon
    if analysis.urgency == "now":
        reason = "Als dringend eingeordnet"
    elif analysis.deadline is not None:
        reason = "Mit Frist, die bald abläuft" if due_soon else "Verlangt eine Handlung, mit Frist"
    else:
        reason = "Verlangt eine Handlung"
    return _card(
        "mail",
        f"mail:{mail.id}",
        title=_sender_name(mail.sender) or "Unbekannter Absender",
        text=" ".join(parts) or "Handlung nötig",
        at=mail.received_at,
        priority=3 if urgent else 2,
        reason=reason,
        target_type="mail",
        relevance=relevance(profile, analysis.topics, analysis.urgency),
    )


def _important_mail_card(mail: MailInfo, profile: Profile) -> FeedCard:
    """Card for a mail of the important list: shown with or without action needed. "Report at
    once" gives the highest priority; "highlight only" at least "important"."""
    analysis = mail.analysis
    immediate = mail.important == "immediate"
    parts = []
    if analysis is not None and analysis.summary:
        parts.append(analysis.summary)
    if analysis is not None and analysis.deadline is not None:
        parts.append(f"Frist {analysis.deadline.strftime('%d.%m.%Y')}")
    return _card(
        "mail",
        f"mail:{mail.id}",
        title=_sender_name(mail.sender) or "Unbekannter Absender",
        text=" ".join(parts) or "Neue wichtige Mail",
        at=mail.received_at,
        priority=3 if immediate or (analysis is not None and analysis.urgency == "now") else 2,
        reason="Absender steht auf deiner Wichtig-Liste"
        + (" (sofort melden)" if immediate else ""),
        target_type="mail",
        relevance=relevance(profile, analysis.topics if analysis else [], "now"),
        important=True,
    )


def news_card(article: NewsArticle, analysis: Analysis | None, profile: Profile) -> FeedCard | None:
    """Card for an article with a high match to the profile that is not worth a notification."""
    if analysis is None or analysis.urgency == "now":
        return None
    score = relevance(profile, analysis.topics, analysis.urgency)
    reason = news_reason(profile, analysis)
    if reason is None or score < NEWS_MIN_RELEVANCE:
        return None
    return _card(
        "news",
        f"news:{article.id}",
        title=article.title,
        text=article.source_name,
        at=article.published_at,
        priority=1,
        reason=reason,
        target_type="article",
        link=article.link,
        relevance=score,
    )


def follow_up_card(follow_up: topics.FollowUp) -> FeedCard:
    """Card "Fortsetzung" for a real new event of a followed topic, with the review."""
    return _card(
        "news",
        f"news:{follow_up.article.id}",
        title=f"Fortsetzung: {follow_up.topic}",
        text=follow_up.review,
        at=follow_up.found_at,
        priority=2,
        reason=f"Du verfolgst das Thema «{follow_up.topic}», dazu gibt es Neues",
        target_type="article",
        link=follow_up.article.link,
        relevance=FOLLOW_UP_RELEVANCE,
    )


def _when(value: datetime, tz: ZoneInfo) -> str:
    return value.astimezone(tz).strftime("%d.%m.%Y, %H:%M Uhr")


# --- Loading the cards --------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    lower: datetime
    # ``None`` for the first page (everything up to now and beyond).
    upper: datetime | None

    def contains(self, at: datetime) -> bool:
        return at >= self.lower and (self.upper is None or at < self.upper)


async def _briefing_cards(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    window: Window,
    now: datetime,
) -> list[FeedCard]:
    view = await load_latest(session, encryptor, user_id=user_id, settings=settings, now=now)
    if view is None:
        return []
    at = view.updated_at or view.generated_at
    # On the first page only a current briefing counts; older pages show the old one.
    current = view.day >= local_day(now, settings)
    if window.upper is None and not current:
        return []
    if window.upper is not None and (current or not window.contains(at)):
        return []
    counts = [(s.title, len(s.items)) for s in view.sections if s.key != "health"]
    return [briefing_card(view.id, briefing_text(view.overview, counts), at)]


async def _insight_cards(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, window: Window
) -> list[FeedCard]:
    in_window = Insight.created_at >= window.lower
    if window.upper is not None:
        in_window = and_(in_window, Insight.created_at < window.upper)
    condition = in_window
    if window.upper is None:
        # A silent sensor stays in the feed until values arrive again.
        condition = or_(
            in_window, and_(Insight.kind == "sensor_missing", Insight.resolved_at.is_(None))
        )
    rows = await session.scalars(
        select(Insight)
        .where(Insight.user_id == user_id, condition)
        .order_by(Insight.severity.desc(), Insight.created_at.desc(), Insight.id)
        .limit(MAX_CANDIDATES)
    )
    return [
        insight_card(row, _cut(read_text(encryptor, user_id, row.content), 600)) for row in rows
    ]


async def _today_cards(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    window: Window,
    now: datetime,
) -> list[FeedCard]:
    tz = ZoneInfo(settings.vanta_timezone)
    cards: list[FeedCard] = []
    today = local_day(now, settings)

    changes = [
        c
        for c in await untis_changes(session, user_id=user_id, since=window.lower)
        if window.contains(c.detected_at) and c.kind != "deleted" and c.day >= today
    ]
    if changes:
        latest = {c.lesson_id: c for c in changes}  # oldest first: the newest change wins
        lessons = {
            lesson.id: lesson
            for lesson in await lessons_for_period(
                session,
                encryptor,
                user_id=user_id,
                start=min(c.day for c in latest.values()),
                end=max(c.day for c in latest.values()),
            )
        }
        for change in latest.values():
            lesson = lessons.get(change.lesson_id)
            if lesson is None:
                continue
            _, items = lesson_part([lesson], tz)
            if not items:
                continue  # back to normal
            item = items[0]
            text = f"{item.text}, {_when(lesson.start, tz)}"
            if item.detail:
                text = f"{text}. {item.detail}"
            cards.append(
                _card(
                    "today",
                    f"lesson:{lesson.id}",
                    title="Stundenplan",
                    text=text,
                    at=change.detected_at,
                    priority=3 if change.urgent else 2,
                    reason="Änderung im Stundenplan"
                    if lesson.status != "cancelled"
                    else "Unterricht entfällt",
                    target_type="lesson",
                )
            )

    event_changes = {
        c.event_id: c
        for c in await calendar_changes(session, user_id=user_id, since=window.lower)
        if window.contains(c.detected_at) and c.urgent and c.kind in ("new", "changed")
    }
    if event_changes:
        start = min(c.starts_at for c in event_changes.values())
        end = max(c.ends_at for c in event_changes.values()) + timedelta(seconds=1)
        events = await events_for_period(
            session, encryptor, user_id=user_id, start=start, end=end, include_canceled=False
        )
        for event in events:
            moved = event_changes.get(event.id)
            if moved is None or event.start < now - timedelta(days=1):
                continue
            verb = "Neuer Termin" if moved.kind == "new" else "Termin geändert"
            cards.append(
                _card(
                    "today",
                    f"event:{event.id}",
                    title=verb,
                    text=f"{event.title or '(ohne Titel)'}, {_when(event.start, tz)}",
                    at=moved.detected_at,
                    priority=3,
                    reason="Kurzfristig geänderter Termin",
                    target_type="event",
                )
            )
    return cards


async def _mail_cards(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    profile: Profile,
    *,
    user_id: int,
    window: Window,
    now: datetime,
) -> list[FeedCard]:
    words = sent_folder_words(settings)
    today = local_day(now, settings)
    cards = []
    for mail in await _recent_mails(session, encryptor, user_id=user_id, now=now):
        if is_sent_folder(mail.folder, words) or not window.contains(mail.received_at):
            continue
        card = mail_card(mail, profile, today=today)
        if card is not None:
            cards.append(card)
    return cards


async def _news_cards(
    session: AsyncSession,
    encryptor: Encryptor,
    profile: Profile,
    *,
    user_id: int,
    window: Window,
) -> list[FeedCard]:
    query = select(NewsArticle).where(
        NewsArticle.user_id == user_id, NewsArticle.published_at >= window.lower
    )
    if window.upper is not None:
        query = query.where(NewsArticle.published_at < window.upper)
    articles = (
        await session.scalars(
            query.order_by(NewsArticle.published_at.desc(), NewsArticle.id).limit(200)
        )
    ).all()
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="news", ids=[a.id for a in articles]
    )
    cards = []
    for article in articles:
        card = news_card(article, analyses.get(article.id), profile)
        if card is not None:
            cards.append(card)
    # Follow-ups of followed topics take the place of the plain card of the same article.
    found = await topics.load_follow_ups(
        session,
        encryptor,
        user_id=user_id,
        since=window.lower,
        until=window.upper,
        limit=MAX_CANDIDATES,
    )
    follow_ups = [follow_up_card(f) for f in found]
    taken = {c.id for c in follow_ups}
    return follow_ups + [c for c in cards if c.id not in taken]


async def _guarded(
    session: AsyncSession,
    kind: CardKind,
    work: Awaitable[list[FeedCard]],
    failed: list[CardKind],
) -> list[FeedCard]:
    """A failing source drops only its cards. Only the kind and the exception type are logged
    (never content)."""
    try:
        return await work
    except Exception as exc:  # noqa: BLE001 - any failure of one source must not stop the feed
        await session.rollback()
        logger.warning("feed source %s failed: %s", kind, type(exc).__name__)
        failed.append(kind)
        return []


def window_for(cursor: datetime | None, now: datetime) -> Window:
    if cursor is None:
        return Window(lower=now - WINDOW, upper=None)
    return Window(lower=cursor - WINDOW, upper=cursor)


def cursor_valid(cursor: datetime, now: datetime) -> bool:
    """A cursor is a window start the server handed out: time zone, not in the future, within
    the history."""
    return (
        cursor.tzinfo is not None
        and cursor <= now + timedelta(minutes=1)
        and cursor > now - MAX_HISTORY
    )


LINK_RELEVANCE_BONUS = 0.1


async def _with_links(
    session: AsyncSession,
    encryptor: Encryptor,
    cards: list[FeedCard],
    *,
    user_id: int,
    now: datetime,
) -> list[FeedCard]:
    """Cards that are part of a cross reference carry the number of links, a little more
    relevance (more with a strong link: important person, followed topic) and the reason of
    the best link in "Why do I see this?". A failure here never costs the feed."""
    try:
        links = await cross_refs.load_links(session, encryptor, user_id=user_id, today=now.date())
    except Exception as exc:  # noqa: BLE001 - the feed works without cross references
        await session.rollback()
        logger.warning("feed links failed: %s", type(exc).__name__)
        return cards
    by_card: dict[str, list[cross_refs.ItemLink]] = {}
    for link in links:
        for card_id in link.card_ids():
            by_card.setdefault(card_id, []).append(link)
    result: list[FeedCard] = []
    for card in cards:
        linked = by_card.get(card.id)
        if not linked:
            result.append(card)
            continue
        best = linked[0]
        strength = min(1.0, (best.score - 1.0) / 4)
        result.append(
            card.model_copy(
                update={
                    "related": min(len(linked), 20),
                    "relevance": min(
                        1.0, card.relevance + LINK_RELEVANCE_BONUS + 0.2 * max(0.0, strength)
                    ),
                    "reason": _cut(f"{card.reason}. Zusammenhang: {best.reason}", 400),
                }
            )
        )
    return result


async def build_feed(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime,
    cursor: datetime | None = None,
) -> Page:
    """One page of the feed of one user (own data only, every query filters by the user)."""
    window = window_for(cursor, now)
    failed: list[CardKind] = []
    try:
        profile = await load_profile(session, encryptor, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - without the profile only news and mails suffer
        await session.rollback()
        logger.warning("feed profile failed: %s", type(exc).__name__)
        profile = Profile()
    cards: list[FeedCard] = []
    cards += await _guarded(
        session,
        "briefing",
        _briefing_cards(session, encryptor, settings, user_id=user_id, window=window, now=now),
        failed,
    )
    cards += await _guarded(
        session,
        "insight",
        _insight_cards(session, encryptor, user_id=user_id, window=window),
        failed,
    )
    cards += await _guarded(
        session,
        "today",
        _today_cards(session, encryptor, settings, user_id=user_id, window=window, now=now),
        failed,
    )
    cards += await _guarded(
        session,
        "mail",
        _mail_cards(session, encryptor, settings, profile, user_id=user_id, window=window, now=now),
        failed,
    )
    cards += await _guarded(
        session,
        "news",
        _news_cards(session, encryptor, profile, user_id=user_id, window=window),
        failed,
    )
    cards = await _with_links(session, encryptor, cards, user_id=user_id, now=now)
    card_ids = [c.id for c in cards]
    states = await load_states(session, user_id=user_id, card_ids=card_ids)
    ratings = await load_ratings(session, user_id=user_id, card_ids=card_ids)
    older = window.lower if window.lower > now - MAX_HISTORY else None
    return Page(
        cards=select_cards(cards, states, ratings=ratings),
        next_cursor=older,
        unavailable=sorted(set(failed), key=CARD_KINDS.index),
    )
