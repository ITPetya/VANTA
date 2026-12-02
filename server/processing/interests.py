"""Interest profile: which topics interest the user (see docs/INTERESSEN.md).

The profile is a weight per topic. Weights come from signals that decay with a half-life
(start value 30 days):

* articles: opened (+), hidden (-), shown but never touched (slightly -); reading time in
  relation to the length of the article (+ for reading it through, slightly - for a bounce),
  saved for later (+), shared (+) and shared to VANTA from another app (strong +)
* mails: sent (strong +), received (weak +); advertising and newsletters count for nothing
* calendar events: title and place of the event (+)
* feedback to briefing items: rated useful (+) or not useful (-)

Topics set by the user ride on top: ``pinned`` topics always weigh the maximum and never
decay, ``muted`` topics are never used.

Rules:

* Level 3 never takes part: topics only come from the classification (``item_analyses``) of
  mails and articles and from calendar events, never from health data. The same holds for the
  readable summary that goes to the model.
* The weights are a pure function of the stored signals. A repeated nightly run therefore
  produces the same profile (idempotent), and nothing is lost when a run fails.
* Topics are personal (level 2) and stored encrypted.
* Feedback ``message_id`` convention for briefing items: ``news:<article id>`` or
  ``mail:<mail id>``. Other ids are ignored (the briefing does not exist yet).
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    CalendarEvent,
    Feedback,
    InterestChoice,
    InterestProfile,
    ItemAnalysis,
    MailMessage,
    NewsEvent,
    User,
)
from server.ingest.calendar import CalendarEntry
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.classify import PURPOSE as ANALYSIS_PURPOSE
from server.processing.classify import Analysis, ItemType, Urgency
from server.processing.llm import (
    LlmError,
    LlmItem,
    LlmUnavailable,
    Runner,
    complete,
    run_cli,
)

logger = logging.getLogger("vanta.interests")

PURPOSE = "interests"
LEVEL = 2
SOURCE_KEY = "interests"
SUMMARY_SOURCE_KEY = "interests_summary"
CALENDAR_LEVEL = 2

MAX_TOPIC_LENGTH = 60
MAX_TOPICS = 100
MAX_CHOICES = 200
# Weights below this are noise and are dropped from the profile.
MIN_WEIGHT = 0.05
# Topics (by weight) that the readable summary is based on.
SUMMARY_TOPICS = 25
SUMMARY_DIGEST_TOPICS = 15
MAX_SUMMARY_LENGTH = 1200
# A signal older than this many half-lives is below 1/16 of its strength: not read anymore.
LOOKBACK_HALF_LIVES = 4
MAX_LOOKBACK_DAYS = 365
# Calendar events that start soon already show interest.
CALENDAR_HORIZON = timedelta(days=14)
# An article that was shown and not touched for this long counts as ignored.
IGNORED_AFTER = timedelta(days=1)

# Reading speed that turns a word count into the expected reading time.
WORDS_PER_MINUTE = 200
# Expected reading time if the app did not send a length.
DEFAULT_READ_SECONDS = 120
# Reading shorter than this share of the expected time is a bounce (headline looked at only).
BOUNCE_SHARE = 0.15
# Even a very short article is expected to take this long.
MIN_EXPECTED_SECONDS = 20

# Strength of one signal (before decay).
STRENGTH = {
    "news_opened": 1.0,
    "news_hidden": -1.0,
    "news_ignored": -0.2,
    "news_read": 1.0,
    "news_bounced": -0.3,
    "news_saved": 0.7,
    "news_shared": 1.0,
    # Actively shared to VANTA from another app: the strongest news signal.
    "news_forwarded": 1.5,
    "mail_sent": 1.0,
    "mail_received": 0.3,
    "event": 0.5,
    "feedback_useful": 1.0,
    "feedback_not_useful": -1.0,
}

# Relevance = share of the match with the profile + share of the urgency (sums to 1).
MATCH_SHARE = 0.6
URGENCY_SHARE = 0.4
URGENCY_SCORE: dict[str, float] = {"now": 1.0, "next_window": 0.4, "background": 0.0}

State = Literal["learned", "pinned", "muted"]


def normalize_topic(value: str) -> str:
    """Same normalization as the classification: lower case, single blanks, cut."""
    return " ".join(value.lower().split())[:MAX_TOPIC_LENGTH].strip()


# --- Weights (pure) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Signal:
    topic: str
    strength: float
    at: datetime
    kind: str = ""


def compute_weights(
    signals: Iterable[Signal], *, now: datetime, half_life_days: float
) -> dict[str, float]:
    """Sum of strength * 0.5 ** (age / half-life) per topic. Only positive weights remain,
    at most ``MAX_TOPICS`` (the heaviest). Signals from the future count as of now."""
    totals: dict[str, float] = {}
    for signal in signals:
        topic = normalize_topic(signal.topic)
        if not topic:
            continue
        age_days = max(0.0, (now - signal.at).total_seconds() / 86400)
        factor = 0.5 ** (age_days / half_life_days)
        totals[topic] = totals.get(topic, 0.0) + signal.strength * factor
    kept = sorted(
        ((t, w) for t, w in totals.items() if w >= MIN_WEIGHT), key=lambda p: (-p[1], p[0])
    )
    return dict(kept[:MAX_TOPICS])


def strength_of(weight: float) -> float:
    """Weight to 0..1 (saturating): 1 signal of full strength gives 0.5, many approach 1."""
    return weight / (weight + 1.0) if weight > 0 else 0.0


# --- Stored and merged profile -----------------------------------------------------------


class ProfileTopic(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=MAX_TOPIC_LENGTH)
    weight: float = Field(ge=0, le=100000)
    last_signal: date | None = None


class StoredProfile(BaseModel):
    """Encrypted content of ``interest_profiles.payload``: the learned part only."""

    model_config = ConfigDict(extra="forbid")

    half_life_days: int = Field(ge=1, le=365)
    topics: list[ProfileTopic] = Field(default_factory=list, max_length=MAX_TOPICS)
    summary: str = Field(default="", max_length=MAX_SUMMARY_LENGTH)
    # Digest of the topics the summary was written for (a new summary only if they change).
    summary_digest: str = Field(default="", max_length=64)


class ChoiceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=MAX_TOPIC_LENGTH)


@dataclass(frozen=True)
class TopicEntry:
    topic: str
    weight: float
    state: State
    last_signal: date | None = None
    # Id of the choice of the user (pinned or muted), else ``None``.
    choice_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Profile:
    """The profile as the briefing and the app see it: learned weights and user choices."""

    entries: tuple[TopicEntry, ...] = ()
    summary: str = ""
    computed_at: datetime | None = None
    half_life_days: int = 30
    _strengths: dict[str, float] = field(default_factory=dict, compare=False, repr=False)
    _muted: frozenset[str] = field(default_factory=frozenset, compare=False, repr=False)

    def strength(self, topic: str) -> float:
        return self._strengths.get(normalize_topic(topic), 0.0)

    def is_muted(self, topic: str) -> bool:
        return normalize_topic(topic) in self._muted


def build_profile(
    stored: StoredProfile | None,
    choices: Sequence[tuple[uuid.UUID, str, str]],
    *,
    computed_at: datetime | None = None,
    half_life_days: int = 30,
) -> Profile:
    """Merge learned weights with the choices (id, topic, state). A muted topic stays visible
    with its learned weight but is not used; a pinned topic weighs the maximum."""
    learned = {normalize_topic(t.topic): t for t in (stored.topics if stored else [])}
    pinned: dict[str, uuid.UUID] = {}
    muted: dict[str, uuid.UUID] = {}
    for choice_id, topic, state in choices:
        key = normalize_topic(topic)
        if not key:
            continue
        (pinned if state == "pinned" else muted)[key] = choice_id
    entries: list[TopicEntry] = []
    strengths: dict[str, float] = {}
    for key in sorted(set(learned) | set(pinned) | set(muted)):
        item = learned.get(key)
        weight = item.weight if item else 0.0
        last = item.last_signal if item else None
        if key in muted:
            entries.append(TopicEntry(key, weight, "muted", last, muted[key]))
        elif key in pinned:
            entries.append(TopicEntry(key, weight, "pinned", last, pinned[key]))
            strengths[key] = 1.0
        else:
            entries.append(TopicEntry(key, weight, "learned", last))
            strengths[key] = strength_of(weight)
    entries.sort(key=lambda e: (e.state != "pinned", e.state == "muted", -e.weight, e.topic))
    return Profile(
        entries=tuple(entries),
        summary=stored.summary if stored else "",
        computed_at=computed_at,
        half_life_days=stored.half_life_days if stored else half_life_days,
        _strengths=strengths,
        _muted=frozenset(muted),
    )


def relevance(profile: Profile, topics: Sequence[str], urgency: Urgency) -> float:
    """Relevance of one entry, 0..1: match with the profile plus urgency.

    Match: every topic of the entry that the profile knows counts with its strength; several
    topics add up without ever passing 1 (``1 - prod(1 - s)``). Muted topics count for
    nothing, but they do not hide an urgent entry: the urgency part stays.
    """
    miss = 1.0
    for topic in {normalize_topic(t) for t in topics}:
        if topic and not profile.is_muted(topic):
            miss *= 1.0 - profile.strength(topic)
    match = 1.0 - miss
    score = MATCH_SHARE * match + URGENCY_SHARE * URGENCY_SCORE[urgency]
    return round(min(1.0, max(0.0, score)), 6)


@dataclass(frozen=True)
class Reading:
    """All reading sessions of one article, summed up."""

    dwell_seconds: int
    scroll_percent: int
    finished: bool
    word_count: int | None
    at: datetime


def expected_seconds(word_count: int | None) -> float:
    """Expected reading time of an article, from its length if the app sent one."""
    seconds = word_count / WORDS_PER_MINUTE * 60 if word_count else DEFAULT_READ_SECONDS
    return max(float(MIN_EXPECTED_SECONDS), seconds)


def read_quality(reading: Reading) -> float:
    """How thoroughly the article was read, 0..1.

    Time in relation to the expected time (from the word count), but the reader scrolling to
    the end counts as read through. The scroll depth caps the result, so an article left open
    on the table does not count as read: time only counts as far as the user scrolled.
    """
    expected = expected_seconds(reading.word_count)
    by_time = min(1.0, reading.dwell_seconds / expected)
    depth = 1.0 if reading.finished else reading.scroll_percent / 100
    return round(min(by_time, max(depth, 0.0)), 6)


def reading_signal_kind(reading: Reading) -> tuple[str, float]:
    """Signal kind and the factor to its strength: bounce, or read with the given quality."""
    expected = expected_seconds(reading.word_count)
    if not reading.finished and reading.dwell_seconds < BOUNCE_SHARE * expected:
        return "news_bounced", 1.0
    return "news_read", read_quality(reading)


# --- Reading and writing ------------------------------------------------------------------


def _encrypt(encryptor: Encryptor, user_id: int, text: str) -> bytes:
    return encryptor.encrypt(user_id, LEVEL, text.encode(), purpose=PURPOSE)


def _decrypt(encryptor: Encryptor, user_id: int, blob: bytes) -> str:
    return encryptor.decrypt(user_id, LEVEL, blob, purpose=PURPOSE).decode()


async def load_stored(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> tuple[StoredProfile | None, datetime | None]:
    row = await session.get(InterestProfile, user_id)
    if row is None:
        return None, None
    stored = StoredProfile.model_validate_json(_decrypt(encryptor, user_id, row.payload))
    return stored, row.computed_at


async def load_choices(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> list[tuple[uuid.UUID, str, str]]:
    rows = await session.scalars(
        select(InterestChoice)
        .where(InterestChoice.user_id == user_id)
        .order_by(InterestChoice.updated_at, InterestChoice.id)
    )
    return [
        (
            row.id,
            ChoiceBody.model_validate_json(_decrypt(encryptor, user_id, row.payload)).topic,
            row.state,
        )
        for row in rows
    ]


async def load_profile(session: AsyncSession, encryptor: Encryptor, *, user_id: int) -> Profile:
    """The profile for the briefing and the app (own user only)."""
    stored, computed_at = await load_stored(session, encryptor, user_id=user_id)
    choices = await load_choices(session, encryptor, user_id=user_id)
    return build_profile(stored, choices, computed_at=computed_at)


class ChoiceLimitError(Exception):
    """Too many topics set by the user."""


async def set_choice(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    topic: str,
    state: Literal["pinned", "muted"],
) -> uuid.UUID:
    """Pin or mute a topic. Repeating changes nothing; the other state replaces the first
    (one row per topic). The caller commits.

    The user row is locked, so two requests of the same user cannot create the topic twice.
    """
    key = normalize_topic(topic)
    if not key:
        raise ValueError("empty topic")
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())
    existing = await load_choices(session, encryptor, user_id=user_id)
    for choice_id, name, _state in existing:
        if normalize_topic(name) == key:
            await session.execute(
                InterestChoice.__table__.update()  # type: ignore[attr-defined]
                .where(InterestChoice.user_id == user_id, InterestChoice.id == choice_id)
                .values(state=state, updated_at=func.now())
            )
            return choice_id
    if len(existing) >= MAX_CHOICES:
        raise ChoiceLimitError
    choice_id = uuid.uuid4()
    session.add(
        InterestChoice(
            user_id=user_id,
            id=choice_id,
            state=state,
            payload=_encrypt(encryptor, user_id, ChoiceBody(topic=key).model_dump_json()),
        )
    )
    return choice_id


async def delete_choice(session: AsyncSession, *, user_id: int, choice_id: uuid.UUID) -> bool:
    """Remove a choice (a pinned topic disappears, a muted one is used again). Returns False
    if there is none; a foreign id is the same as an unknown one. The caller commits."""
    result = await session.execute(
        InterestChoice.__table__.delete().where(  # type: ignore[attr-defined]
            InterestChoice.user_id == user_id, InterestChoice.id == choice_id
        )
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


# --- Collecting the signals ---------------------------------------------------------------


def sent_folder_words(settings: Settings) -> list[str]:
    return [w.strip().lower() for w in settings.vanta_interest_sent_folders.split(",") if w.strip()]


def is_sent_folder(folder: str, words: Sequence[str]) -> bool:
    name = folder.lower()
    return any(word in name for word in words)


async def load_analyses(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    item_type: ItemType,
    ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, Analysis]:
    """Best result per item: newest instruction version, full before quick. Level 3 results
    do not exist (the classification never selects them)."""
    found: dict[uuid.UUID, Analysis] = {}
    unique = list(dict.fromkeys(ids))
    for start in range(0, len(unique), 500):
        chunk = unique[start : start + 500]
        rows = await session.scalars(
            select(ItemAnalysis)
            .where(
                ItemAnalysis.user_id == user_id,
                ItemAnalysis.item_type == item_type,
                ItemAnalysis.item_id.in_(chunk),
                ItemAnalysis.sensitivity < 3,
            )
            .order_by(ItemAnalysis.prompt_version.desc(), (ItemAnalysis.depth == "full").desc())
        )
        for row in rows:
            if row.item_id not in found:
                plain = encryptor.decrypt(
                    user_id, row.sensitivity, row.payload, purpose=ANALYSIS_PURPOSE
                )
                found[row.item_id] = Analysis.model_validate_json(plain)
    return found


def _topic_signals(topics: Iterable[str], kind: str, at: datetime) -> list[Signal]:
    return [Signal(t, STRENGTH[kind], at, kind) for t in topics if normalize_topic(t)]


async def _news_signals(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, since: datetime, now: datetime
) -> list[Signal]:
    rows = (
        await session.execute(
            select(NewsEvent.article_id, NewsEvent.event, func.max(NewsEvent.event_date))
            .where(NewsEvent.user_id == user_id, NewsEvent.event_date >= since)
            .group_by(NewsEvent.article_id, NewsEvent.event)
        )
    ).all()
    per_article: dict[uuid.UUID, dict[str, datetime]] = {}
    for article_id, event, at in rows:
        per_article.setdefault(article_id, {})[event] = at
    readings = await _load_readings(session, user_id=user_id, since=since)
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="news", ids=list(per_article)
    )
    signals: list[Signal] = []
    for article_id, events in per_article.items():
        analysis = analyses.get(article_id)
        if analysis is None:
            continue
        # What the user did last with the article counts: opened (or read) beats hidden
        # beats ignored. Reading, saving and sharing come on top of the opening.
        if "opened" in events or "read" in events:
            kind, at = "news_opened", events.get("opened") or events["read"]
        elif "dismissed" in events:
            kind, at = "news_hidden", events["dismissed"]
        elif "shown" in events and now - events["shown"] >= IGNORED_AFTER:
            kind, at = "news_ignored", events["shown"]
        else:
            kind, at = "", now
        if kind:
            signals += _topic_signals(analysis.topics, kind, at)
        reading = readings.get(article_id)
        if reading is not None:
            read_kind, factor = reading_signal_kind(reading)
            strength = STRENGTH[read_kind] * factor
            signals += [
                Signal(t, strength, reading.at, read_kind)
                for t in analysis.topics
                if normalize_topic(t) and strength != 0
            ]
        for extra in ("saved", "shared", "forwarded"):
            if extra in events:
                signals += _topic_signals(analysis.topics, f"news_{extra}", events[extra])
    return signals


async def _load_readings(
    session: AsyncSession, *, user_id: int, since: datetime
) -> dict[uuid.UUID, Reading]:
    """Sum up the reading sessions per article: time adds up, depth and length take the
    maximum, one session that reached the end is enough."""
    rows = (
        await session.execute(
            select(
                NewsEvent.article_id,
                func.sum(NewsEvent.dwell_seconds),
                func.max(NewsEvent.scroll_percent),
                func.bool_or(NewsEvent.finished),
                func.max(NewsEvent.word_count),
                func.max(NewsEvent.event_date),
            )
            .where(
                NewsEvent.user_id == user_id,
                NewsEvent.event == "read",
                NewsEvent.event_date >= since,
            )
            .group_by(NewsEvent.article_id)
        )
    ).all()
    return {
        article_id: Reading(
            dwell_seconds=int(dwell or 0),
            scroll_percent=int(scroll or 0),
            finished=bool(finished),
            word_count=int(words) if words else None,
            at=at,
        )
        for article_id, dwell, scroll, finished, words, at in rows
    }


async def _mail_signals(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    since: datetime,
) -> list[Signal]:
    moment = func.coalesce(MailMessage.sent_at, MailMessage.created_at)
    rows = (
        await session.execute(
            select(MailMessage.id, MailMessage.folder, moment)
            .where(MailMessage.user_id == user_id, moment >= since)
            .order_by(moment, MailMessage.id)
        )
    ).all()
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[r[0] for r in rows]
    )
    words = sent_folder_words(settings)
    signals: list[Signal] = []
    for mail_id, folder, at in rows:
        analysis = analyses.get(mail_id)
        # Advertising and newsletters say nothing about interests.
        if analysis is None or analysis.promotional:
            continue
        kind = "mail_sent" if is_sent_folder(folder, words) else "mail_received"
        signals += _topic_signals(analysis.topics, kind, at)
    return signals


async def _event_signals(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, since: datetime, now: datetime
) -> list[Signal]:
    rows = await session.scalars(
        select(CalendarEvent).where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.deleted_at.is_(None),
            and_(
                CalendarEvent.starts_at >= since, CalendarEvent.starts_at <= now + CALENDAR_HORIZON
            ),
        )
    )
    signals: list[Signal] = []
    for row in rows:
        entry = CalendarEntry.model_validate_json(
            encryptor.decrypt(user_id, CALENDAR_LEVEL, row.details)
        )
        at = min(row.starts_at, now)
        signals += _topic_signals([entry.title, entry.location or ""], "event", at)
    return signals


async def _feedback_signals(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, since: datetime
) -> list[Signal]:
    rows = (
        await session.execute(
            select(Feedback.message_id, Feedback.reaction, Feedback.given_at).where(
                Feedback.user_id == user_id,
                Feedback.given_at >= since,
                Feedback.reaction.in_(("useful", "not_useful")),
            )
        )
    ).all()
    wanted: dict[ItemType, list[uuid.UUID]] = {"mail": [], "news": []}
    parsed: list[tuple[ItemType, uuid.UUID, str, datetime]] = []
    for message_id, reaction, at in rows:
        kind, _, rest = message_id.partition(":")
        if kind not in ("mail", "news"):
            continue
        try:
            item_id = uuid.UUID(rest)
        except ValueError:
            continue
        item_type: ItemType = "mail" if kind == "mail" else "news"
        wanted[item_type].append(item_id)
        parsed.append((item_type, item_id, reaction, at))
    analyses = {
        item_type: await load_analyses(
            session, encryptor, user_id=user_id, item_type=item_type, ids=ids
        )
        for item_type, ids in wanted.items()
    }
    signals: list[Signal] = []
    for item_type, item_id, reaction, at in parsed:
        analysis = analyses[item_type].get(item_id)
        if analysis is not None:
            signals += _topic_signals(analysis.topics, f"feedback_{reaction}", at)
    return signals


async def collect_signals(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime,
) -> list[Signal]:
    days = min(MAX_LOOKBACK_DAYS, settings.vanta_interest_half_life_days * LOOKBACK_HALF_LIVES)
    since = now - timedelta(days=days)
    return [
        *await _news_signals(session, encryptor, user_id=user_id, since=since, now=now),
        *await _mail_signals(session, encryptor, settings, user_id=user_id, since=since),
        *await _event_signals(session, encryptor, user_id=user_id, since=since, now=now),
        *await _feedback_signals(session, encryptor, user_id=user_id, since=since),
    ]


# --- Summary by the model ------------------------------------------------------------------


class SummaryAnswer(BaseModel):
    """Answer of the model. The schema of ``llm.complete``."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_SUMMARY_LENGTH)


TASK_SUMMARY = (
    "The data block holds one item: a JSON list of the topics that interest a person, with "
    "weights (higher is more) and whether the person fixed the topic. Write a short, readable "
    "description of the person's interests in German: two to four sentences, group related "
    "topics, mention the strongest first. Use only the given topics, do not invent anything "
    "and do not guess personal details. Answer with the field text."
)


def summary_digest(topics: Sequence[str]) -> str:
    names = sorted(topics[:SUMMARY_DIGEST_TOPICS])
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def _summary_input(profile: Profile) -> tuple[list[str], str]:
    """Topics for the summary (pinned first, then by weight; muted ones never) and the
    ``LlmItem`` text. Only level 1 and 2 signals feed these topics."""
    used = [e for e in profile.entries if e.state != "muted"][:SUMMARY_TOPICS]
    names = [e.topic for e in used]
    body = [
        {"topic": e.topic, "weight": round(e.weight, 2), "fixed": e.state == "pinned"} for e in used
    ]
    return names, json.dumps(body, ensure_ascii=False)


# --- The nightly run -----------------------------------------------------------------------


@dataclass
class RunResult:
    topics: int = 0
    # "updated", "unchanged", "empty" (nothing to describe) or "unavailable" (model).
    summary: str = "unchanged"
    unavailable_until: datetime | None = None


async def _report(
    factory: async_sessionmaker[AsyncSession], *, user_id: int, key: str, error: str | None
) -> None:
    """Self monitoring. Only fixed texts, never content."""
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=key)
        if error is None:
            await report_success(session, user_id=user_id, source_key=key)
        else:
            await report_failure(session, user_id=user_id, source_key=key, error=error)
        await session.commit()


async def _store(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    stored: StoredProfile,
    computed_at: datetime,
) -> None:
    payload = _encrypt(encryptor, user_id, stored.model_dump_json())
    await session.execute(
        insert(InterestProfile)
        .values(user_id=user_id, payload=payload, computed_at=computed_at)
        .on_conflict_do_update(
            index_elements=["user_id"], set_={"payload": payload, "computed_at": computed_at}
        )
    )


async def update_weights(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime,
) -> StoredProfile:
    """Recompute the weights from the signals. The summary stays as it was (it is renewed
    separately, so a missing model never blocks the weights)."""
    half_life = settings.vanta_interest_half_life_days
    async with factory() as session:
        signals = await collect_signals(session, encryptor, settings, user_id=user_id, now=now)
        previous, _ = await load_stored(session, encryptor, user_id=user_id)
        weights = compute_weights(signals, now=now, half_life_days=half_life)
        last: dict[str, datetime] = {}
        for signal in signals:
            key = normalize_topic(signal.topic)
            if signal.strength > 0 and (key not in last or signal.at > last[key]):
                last[key] = signal.at
        stored = StoredProfile(
            half_life_days=half_life,
            topics=[
                ProfileTopic(
                    topic=t,
                    weight=round(w, 4),
                    last_signal=last[t].date() if t in last else None,
                )
                for t, w in weights.items()
            ],
            summary=previous.summary if previous else "",
            summary_digest=previous.summary_digest if previous else "",
        )
        await _store(session, encryptor, user_id=user_id, stored=stored, computed_at=now)
        await session.commit()
    return stored


async def update_summary(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    runner: Runner,
    now: datetime,
) -> RunResult:
    """Renew the readable text if the strongest topics changed. Without the model the old
    text stays and the run is reported as an error of ``interests_summary``."""
    async with factory() as session:
        profile = await load_profile(session, encryptor, user_id=user_id)
        stored, computed_at = await load_stored(session, encryptor, user_id=user_id)
    assert stored is not None  # noqa: S101 - written by update_weights just before
    names, text = _summary_input(profile)
    result = RunResult(topics=len(profile.entries))
    new_summary, digest = stored.summary, stored.summary_digest
    if not names:
        new_summary, digest, result.summary = "", "", "empty"
    elif summary_digest(names) == stored.summary_digest and stored.summary:
        result.summary = "unchanged"
    else:
        try:
            answer = await complete(
                TASK_SUMMARY,
                [LlmItem(id="profile", text=text, sensitivity=LEVEL)],
                SummaryAnswer,
                factory=factory,
                user_id=user_id,
                kind="classify",
                settings=settings,
                runner=runner,
                now=lambda: now,
            )
        except LlmUnavailable as exc:
            result.summary, result.unavailable_until = "unavailable", exc.retry_at
            await _report(
                factory,
                user_id=user_id,
                key=SUMMARY_SOURCE_KEY,
                error="interests: KI nicht verfügbar, Text bleibt wie er war",
            )
            return result
        except LlmError:
            result.summary = "unavailable"
            await _report(
                factory,
                user_id=user_id,
                key=SUMMARY_SOURCE_KEY,
                error="interests: Text konnte nicht erstellt werden",
            )
            return result
        new_summary, digest, result.summary = (
            " ".join(answer.text.split()),
            summary_digest(names),
            "updated",
        )
    if (new_summary, digest) != (stored.summary, stored.summary_digest):
        stored = stored.model_copy(update={"summary": new_summary, "summary_digest": digest})
        async with factory() as session:
            await _store(
                session,
                encryptor,
                user_id=user_id,
                stored=stored,
                computed_at=computed_at or now,
            )
            await session.commit()
    await _report(factory, user_id=user_id, key=SUMMARY_SOURCE_KEY, error=None)
    return result


async def run_nightly(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    runner: Runner = run_cli,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunResult:
    """Weights first (always), then the summary. A failing weights run is reported and raised."""
    moment = now()
    try:
        await update_weights(factory, encryptor, settings, user_id=user_id, now=moment)
    except Exception as exc:
        await _report(
            factory,
            user_id=user_id,
            key=SOURCE_KEY,
            error=f"interests: Lauf fehlgeschlagen ({type(exc).__name__})",
        )
        raise
    await _report(factory, user_id=user_id, key=SOURCE_KEY, error=None)
    return await update_summary(
        factory, encryptor, settings, user_id=user_id, runner=runner, now=moment
    )


def describe(result: RunResult) -> str:
    return json.dumps(
        {"topics": result.topics, "summary": result.summary}, sort_keys=True, ensure_ascii=False
    )
