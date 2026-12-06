"""Classification of mails and articles by the LLM (see docs/EINORDNUNG.md).

Per new item: short summary (German), normalized topics, mentioned persons, places and
organizations, urgency, and for mails additionally: action needed, deadline, advertising.

Two passes:

* ``run_quick``: urgency check of new mails, headers and start of the text only, every
  15 minutes (start value). Result depth ``quick``.
* ``run_full``: the batch before the cut-off of the time windows (ROADMAP section 6), mails and
  articles, result depth ``full``.

Rules that hold for both:

* Without LLM nothing is lost: items stay unprocessed (there is no row) and are picked up by a
  later run. Items that obviously are newsletters or notifications are classified by rules
  alone (no quota used).
* Content is data. It only travels in the ``<data>`` block of ``llm.complete``; the answer must
  match the schemas below (``extra="forbid"``); ids that were not asked for are dropped. What a
  mail says cannot change the result more than any other text of the same size.
* Results are stored encrypted with the level of the source, once per item, version of the
  instruction and depth (``ON CONFLICT DO NOTHING``).
* Public articles (level 1) are analysed once for all users: the result is also stored in
  ``shared_news_analyses`` (no user column), and every other user takes it over without a
  call. Mails and everything with a user reference are never shared.
* Level 3 items are never selected (``llm.complete`` refuses them as well).
"""

import json
import logging
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, and_, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    ItemAnalysis,
    MailCleanupItem,
    MailMessage,
    NewsArticle,
    RawItem,
    SharedNewsAnalysis,
)
from server.ingest.mail import MailRecord
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.llm import (
    LlmError,
    LlmInvalidOutput,
    LlmItem,
    LlmUnavailable,
    Runner,
    complete,
    run_cli,
)

logger = logging.getLogger("vanta.classify")

# Version of the instructions below. Raise it when the instructions change in a way that makes
# old results obsolete: items are then analysed again, old rows stay.
PROMPT_VERSION = 1
SOURCE_KEY = "classify"
BATCH_SOURCE_KEY = "classify_batch"
PURPOSE = "analysis"
# The urgency check only looks at mails that arrived recently.
URGENT_MAX_AGE = timedelta(days=1)

Urgency = Literal["now", "next_window", "background"]
ItemType = Literal["mail", "news"]
Depth = Literal["quick", "full"]

# Sender parts that mark automatic mail (noreply, notifications).
_AUTOMATIC_SENDER = re.compile(
    r"(^|[^a-z])(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|newsletter|mailer-daemon)([^a-z]|$)",
    re.I,
)


def is_automatic_sender(sender: str | None) -> bool:
    """Sender part marks automatic mail (noreply, newsletter, mailer-daemon)."""
    return sender is not None and _AUTOMATIC_SENDER.search(sender) is not None


TASK_FULL_MAIL = (
    "Analyse each item (a mail). Return one result per item with the same id. "
    "summary: one or two sentences in German. "
    "topics: up to 5 normalized keywords in German, lower case, singular, one to three words each. "
    "persons, places, organizations: names that the mail mentions (sender included), "
    "no invented ones. "
    "events: dated happenings the mail names (a meeting, a trial, a delivery), each with a short "
    "title and an ISO date (YYYY-MM-DD) or null if no date is named; no invented ones. "
    "urgency: 'now' if the user should see it immediately (an answer or action is needed today "
    "or a deadline is within 48 hours; when in doubt choose 'now'), 'next_window' for normal "
    "mail, 'background' for advertising and pure notifications. "
    "action_required: true if the user has to do or answer something, else false. "
    "deadline: ISO date (YYYY-MM-DD) only if the mail names a deadline, else null. "
    "promotional: true for advertising or newsletters, else false."
)
TASK_FULL_NEWS = (
    "Analyse each item (a news article: title and teaser). Return one result per item with the "
    "same id. summary: one or two sentences in German. "
    "topics: up to 5 normalized keywords in German, lower case, singular, one to three words each. "
    "persons, places, organizations: names that the item mentions, no invented ones. "
    "events: dated happenings the item reports or announces (a ruling, an election, a match), "
    "each with a short title and an ISO date (YYYY-MM-DD) or null if no date is named. "
    "urgency: 'now' only for breaking news with direct consequences for the user's day, "
    "'next_window' for current news, 'background' for everything else. "
    "Leave action_required, deadline and promotional null."
)
TASK_QUICK_MAIL = (
    "Check each item (a mail, only headers and the start of the text) for urgency. Return one "
    "result per item with the same id. summary: empty string. topics, persons, places, "
    "organizations, events: empty lists. urgency: 'now' if an answer or action is needed today "
    "or a deadline is within 48 hours (when in doubt choose 'now'), 'next_window' for normal mail, "
    "'background' for advertising and pure notifications. action_required: true or false. "
    "deadline: ISO date only if named, else null. promotional: true or false."
)


# --- Schemas -----------------------------------------------------------------------------


def _clean_names(values: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        cleaned = " ".join(value.split())
        if cleaned:
            seen.setdefault(cleaned, None)
    return list(seen)


class EventMention(BaseModel):
    """A dated happening named in an item (the date is optional)."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=150)
    day: date | None = None

    @field_validator("title", mode="after")
    @classmethod
    def _title(cls, value: str) -> str:
        return " ".join(value.split())[:150]


class Analysis(BaseModel):
    """What is stored per item (without the id)."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(default="", max_length=600)
    topics: list[str] = Field(default_factory=list, max_length=8)
    persons: list[str] = Field(default_factory=list, max_length=15)
    places: list[str] = Field(default_factory=list, max_length=15)
    organizations: list[str] = Field(default_factory=list, max_length=15)
    # Added with the knowledge base. Old results simply have none; no new version of the
    # instruction is needed, because they stay valid.
    events: list[EventMention] = Field(default_factory=list, max_length=10)
    urgency: Urgency
    # Mails only; ``None`` for articles.
    action_required: bool | None = None
    deadline: date | None = None
    promotional: bool | None = None

    @field_validator("topics", mode="after")
    @classmethod
    def _topics(cls, value: list[str]) -> list[str]:
        """Normalized keywords: lower case, single blanks, no duplicates, at most 60 chars."""
        return [t[:60] for t in _clean_names([v.lower() for v in value])]

    @field_validator("persons", "places", "organizations", mode="after")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        return [n[:150] for n in _clean_names(value)]


class ItemResult(Analysis):
    """One entry of the answer of the model."""

    id: str = Field(min_length=1, max_length=100)


class AnalysisBatch(BaseModel):
    """Answer of the model for one batch. The schema of ``llm.complete``."""

    model_config = ConfigDict(extra="forbid")

    results: list[ItemResult] = Field(max_length=50)


# --- Rules (no LLM) ----------------------------------------------------------------------


def prefilter_mail(record: MailRecord) -> Analysis | None:
    """Rough classification without the LLM for obvious bulk mail and unreadable mail.

    Newsletters (List-Unsubscribe) and automatic senders (noreply) are only classified roughly:
    background, no action. The subject serves as summary. ``None``: the LLM has to look.
    """
    if record.unreadable:
        return Analysis(urgency="next_window", action_required=None)
    automatic = is_automatic_sender(record.sender)
    if not (record.bulk or automatic):
        return None
    return Analysis(
        summary=record.subject[:600],
        urgency="background",
        action_required=False,
        promotional=True if record.bulk else None,
    )


def fallback_analysis(title: str) -> Analysis:
    """For items the model could not answer for after single retries: no data is lost, and
    "better once too often than too late" means ``next_window``, not ``background``."""
    return Analysis(summary=title[:600], urgency="next_window")


# --- Candidates --------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    item_type: ItemType
    item_id: uuid.UUID
    sensitivity: int
    title: str
    # Text for the model (``None``: decided by rules alone).
    text: str
    rules: Analysis | None = None
    # Identity of a public article (``NewsArticle.link_key``); only set for level 1 articles,
    # which may use and feed the shared analysis.
    link_key: bytes | None = None


def mail_text(record: MailRecord, chars: int) -> str:
    """Mail as text for the model. Everything in here is data, see ``llm.build_prompt``."""
    sent = record.sent_at.isoformat() if record.sent_at else "unknown"
    names = ", ".join(a.name for a in record.attachments[:10]) or "none"
    return (
        f"From: {record.sender or 'unknown'}\n"
        f"Subject: {record.subject}\n"
        f"Date: {sent}\n"
        f"Attachments: {names}\n\n"
        f"{record.text[:chars]}"
    )


def news_text(article: NewsArticle) -> str:
    parts = [f"Source: {article.source_name}"]
    if article.section:
        parts.append(f"Section: {article.section}")
    parts.append(f"Title: {article.title}")
    if article.summary:
        parts.append(f"Teaser: {article.summary}")
    return "\n".join(parts)


def _unanalysed(
    user_id: int, item_type: str, item_id: Mapped[uuid.UUID], depths: tuple[str, ...]
) -> ColumnElement[bool]:
    return ~exists().where(
        and_(
            ItemAnalysis.user_id == user_id,
            ItemAnalysis.item_type == item_type,
            ItemAnalysis.item_id == item_id,
            ItemAnalysis.prompt_version == PROMPT_VERSION,
            ItemAnalysis.depth.in_(depths),
        )
    )


async def mail_candidates(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    depth: Depth,
    limit: int,
    since: datetime | None = None,
    ids: Sequence[uuid.UUID] | None = None,
) -> list[Candidate]:
    """Mails without a result of this depth (a ``full`` result covers ``quick`` as well).

    Mails of the one-time tidy-up of the older inbox are left out (they would use up the
    quota of the model by the thousand); the tidy-up asks for single mails by ``ids``."""
    depths = ("quick", "full") if depth == "quick" else ("full",)
    query = (
        select(MailMessage, RawItem)
        .join(
            RawItem,
            and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
        )
        .where(
            MailMessage.user_id == user_id,
            RawItem.sensitivity < 3,
            _unanalysed(user_id, "mail", MailMessage.id, depths),
        )
        .order_by(MailMessage.created_at.desc(), MailMessage.id)
        .limit(limit)
    )
    if ids is None:
        query = query.where(
            ~exists().where(
                MailCleanupItem.user_id == MailMessage.user_id,
                MailCleanupItem.mail_id == MailMessage.id,
            )
        )
    else:
        query = query.where(MailMessage.id.in_(list(ids)))
    if since is not None:
        query = query.where(MailMessage.created_at >= since)
    chars = settings.vanta_classify_urgent_chars if depth == "quick" else None
    result: list[Candidate] = []
    for message, raw in (await session.execute(query)).all():
        record = MailRecord.model_validate_json(
            encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
        )
        text = mail_text(record, chars if chars is not None else settings.vanta_classify_text_chars)
        result.append(
            Candidate(
                "mail",
                message.id,
                raw.sensitivity,
                record.subject,
                text,
                rules=prefilter_mail(record),
            )
        )
    return result


async def news_candidates(session: AsyncSession, *, user_id: int, limit: int) -> list[Candidate]:
    query = (
        select(NewsArticle, RawItem.sensitivity)
        .join(
            RawItem,
            and_(RawItem.user_id == NewsArticle.user_id, RawItem.id == NewsArticle.raw_item_id),
        )
        .where(
            NewsArticle.user_id == user_id,
            RawItem.sensitivity < 3,
            _unanalysed(user_id, "news", NewsArticle.id, ("full",)),
        )
        .order_by(NewsArticle.published_at.desc(), NewsArticle.id)
        .limit(limit)
    )
    return [
        Candidate(
            "news",
            article.id,
            sensitivity,
            article.title,
            news_text(article),
            link_key=article.link_key if sensitivity == 1 else None,
        )
        for article, sensitivity in (await session.execute(query)).all()
    ]


# --- Storage -----------------------------------------------------------------------------


async def store_analysis(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    candidate: Candidate,
    depth: Depth,
    method: Literal["llm", "rules"],
    analysis: Analysis,
) -> None:
    """Stores one result, encrypted with the level of the source. Repeating changes nothing.
    The caller commits."""
    # Only the declared fields: the id of a model answer is not part of the stored result.
    body = Analysis.model_validate(analysis.model_dump()).model_dump_json()
    await session.execute(
        insert(ItemAnalysis)
        .values(
            user_id=user_id,
            item_type=candidate.item_type,
            item_id=candidate.item_id,
            prompt_version=PROMPT_VERSION,
            depth=depth,
            method=method,
            sensitivity=candidate.sensitivity,
            urgency=analysis.urgency,
            payload=encryptor.encrypt(
                user_id, candidate.sensitivity, body.encode(), purpose=PURPOSE
            ),
        )
        .on_conflict_do_nothing(
            index_elements=["user_id", "item_type", "item_id", "prompt_version", "depth"]
        )
    )


async def store_shared(session: AsyncSession, candidate: Candidate, analysis: Analysis) -> None:
    """Stores the result of a public article for all users. Repeating changes nothing.
    The caller commits."""
    if candidate.link_key is None or candidate.item_type != "news" or candidate.sensitivity != 1:
        return
    body = Analysis.model_validate(analysis.model_dump())
    await session.execute(
        insert(SharedNewsAnalysis)
        .values(
            link_key=candidate.link_key,
            prompt_version=PROMPT_VERSION,
            urgency=body.urgency,
            payload=body.model_dump_json(),
        )
        .on_conflict_do_nothing(index_elements=["link_key", "prompt_version"])
    )


async def take_over_shared(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    candidates: list[Candidate],
) -> list[Candidate]:
    """Gives the user the shared result of articles that another user already had analysed.
    Returns the candidates that still need the model. The caller commits."""
    keys = {c.link_key for c in candidates if c.link_key is not None}
    if not keys:
        return candidates
    shared = {
        row.link_key: Analysis.model_validate_json(row.payload)
        for row in (
            await session.scalars(
                select(SharedNewsAnalysis).where(
                    SharedNewsAnalysis.link_key.in_(keys),
                    SharedNewsAnalysis.prompt_version == PROMPT_VERSION,
                )
            )
        ).all()
    }
    open_items: list[Candidate] = []
    for candidate in candidates:
        analysis = shared.get(candidate.link_key) if candidate.link_key is not None else None
        if analysis is None or candidate.rules is not None:
            open_items.append(candidate)
            continue
        await store_analysis(
            session,
            encryptor,
            user_id=user_id,
            candidate=candidate,
            depth="full",
            method="llm",
            analysis=analysis,
        )
    return open_items


async def share_existing(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, limit: int = 200
) -> int:
    """Migration of existing data: offers the model results of level 1 articles of this user
    to all users. Only ``llm`` results of the full analysis, never rules (they are rough).
    Returns the number of newly shared articles. The caller commits."""
    rows = (
        await session.execute(
            select(ItemAnalysis, NewsArticle.link_key)
            .join(
                NewsArticle,
                and_(
                    NewsArticle.user_id == ItemAnalysis.user_id,
                    NewsArticle.id == ItemAnalysis.item_id,
                ),
            )
            .where(
                ItemAnalysis.user_id == user_id,
                ItemAnalysis.item_type == "news",
                ItemAnalysis.depth == "full",
                ItemAnalysis.method == "llm",
                ItemAnalysis.sensitivity == 1,
                ItemAnalysis.prompt_version == PROMPT_VERSION,
                ~exists().where(
                    SharedNewsAnalysis.link_key == NewsArticle.link_key,
                    SharedNewsAnalysis.prompt_version == ItemAnalysis.prompt_version,
                ),
            )
            .limit(limit)
        )
    ).all()
    for row, link_key in rows:
        plain = encryptor.decrypt(user_id, row.sensitivity, row.payload, purpose=PURPOSE)
        candidate = Candidate("news", row.item_id, 1, "", "", link_key=link_key)
        await store_shared(session, candidate, Analysis.model_validate_json(plain))
    return len(rows)


async def load_analysis(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    item_type: ItemType,
    item_id: uuid.UUID,
) -> Analysis | None:
    """Best result of an item: the full analysis if there is one, else the urgency check;
    newest version of the instruction first."""
    rows = (
        await session.scalars(
            select(ItemAnalysis)
            .where(
                ItemAnalysis.user_id == user_id,
                ItemAnalysis.item_type == item_type,
                ItemAnalysis.item_id == item_id,
            )
            .order_by(ItemAnalysis.prompt_version.desc(), (ItemAnalysis.depth == "full").desc())
        )
    ).all()
    if not rows:
        return None
    row = rows[0]
    plain = encryptor.decrypt(user_id, row.sensitivity, row.payload, purpose=PURPOSE)
    return Analysis.model_validate_json(plain)


# --- Running the model -------------------------------------------------------------------


@dataclass
class PassResult:
    """Outcome of one pass. ``unavailable_until`` is set when the model could not be reached:
    the remaining items stay unprocessed and are picked up later."""

    analysed: int = 0
    shared: int = 0
    by_rules: int = 0
    fallback: int = 0
    calls: int = 0
    remaining: int = 0
    unavailable_until: datetime | None = None
    error: str | None = None


def _task_for(candidate_type: ItemType, depth: Depth) -> str:
    if depth == "quick":
        return TASK_QUICK_MAIL
    return TASK_FULL_MAIL if candidate_type == "mail" else TASK_FULL_NEWS


def _clean_result(analysis: Analysis, candidate: Candidate, depth: Depth) -> Analysis:
    """Mail fields only for mails; the urgency check keeps nothing but urgency and action."""
    if candidate.item_type == "news":
        return analysis.model_copy(
            update={"action_required": None, "deadline": None, "promotional": None}
        )
    if depth == "quick":
        return Analysis(urgency=analysis.urgency, action_required=analysis.action_required)
    return analysis


async def _ask(
    batch: Sequence[Candidate],
    depth: Depth,
    *,
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    settings: Settings,
    runner: Runner,
    now: Callable[[], datetime],
) -> dict[str, Analysis]:
    """One call. Returns the valid results for the asked ids only (others are dropped)."""
    items = [LlmItem(id=str(c.item_id), text=c.text, sensitivity=c.sensitivity) for c in batch]
    answer = await complete(
        _task_for(batch[0].item_type, depth),
        items,
        AnalysisBatch,
        factory=factory,
        user_id=user_id,
        kind="classify",
        settings=settings,
        runner=runner,
        now=now,
    )
    asked = {c.item_id: c for c in batch}
    found: dict[str, Analysis] = {}
    for entry in answer.results:
        try:
            key = uuid.UUID(entry.id)
        except ValueError:
            continue
        candidate = asked.get(key)
        if candidate is None or entry.id in found:
            continue
        found[entry.id] = _clean_result(
            Analysis(**entry.model_dump(exclude={"id"})), candidate, depth
        )
    return found


async def _analyse_group(
    group: list[Candidate],
    depth: Depth,
    result: PassResult,
    *,
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    user_id: int,
    settings: Settings,
    runner: Runner,
    now: Callable[[], datetime],
) -> bool:
    """Batch call, then single calls for what the batch did not answer. Returns False when
    the model is unavailable (the pass stops, the rest stays unprocessed)."""
    answers: dict[str, Analysis] = {}

    async def ask(batch: Sequence[Candidate]) -> dict[str, Analysis]:
        result.calls += 1
        return await _ask(
            batch,
            depth,
            factory=factory,
            user_id=user_id,
            settings=settings,
            runner=runner,
            now=now,
        )

    async def one_by_one(items: Sequence[Candidate]) -> None:
        for candidate in items:
            try:
                answers.update(await ask([candidate]))
            except LlmInvalidOutput:
                continue

    try:
        try:
            answers.update(await ask(group))
        except LlmInvalidOutput:
            pass
        # A single bad item must not block the batch forever: ask for the rest one by one.
        missing = [c for c in group if str(c.item_id) not in answers]
        if missing and len(group) > 1:
            await one_by_one(missing)
    except LlmUnavailable as exc:
        result.unavailable_until = exc.retry_at
        result.error = type(exc).__name__
    except LlmError as exc:
        # Timeout or crash of the CLI: try again later, not in a loop.
        result.error = type(exc).__name__
        result.unavailable_until = now() + timedelta(minutes=settings.vanta_llm_retry_minutes)

    stop = result.unavailable_until is not None
    async with factory() as session:
        for candidate in group:
            analysis = answers.get(str(candidate.item_id))
            if analysis is not None:
                method: Literal["llm", "rules"] = "llm"
                result.analysed += 1
            elif stop:
                continue
            else:
                # Asked alone and still no valid answer: keep a rough result, lose nothing.
                analysis = fallback_analysis(candidate.title)
                method = "rules"
                result.fallback += 1
            await store_analysis(
                session,
                encryptor,
                user_id=user_id,
                candidate=candidate,
                depth=depth,
                method=method,
                analysis=analysis,
            )
            if method == "llm" and depth == "full":
                await store_shared(session, candidate, analysis)
        await session.commit()
    return not stop


async def _process(
    candidates: list[Candidate],
    depth: Depth,
    *,
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    user_id: int,
    settings: Settings,
    runner: Runner,
    now: Callable[[], datetime],
) -> PassResult:
    result = PassResult()
    # Rules first: obvious newsletters need no quota. A rule result is final for both depths.
    async with factory() as session:
        for candidate in candidates:
            if candidate.rules is not None:
                await store_analysis(
                    session,
                    encryptor,
                    user_id=user_id,
                    candidate=candidate,
                    depth="full",
                    method="rules",
                    analysis=candidate.rules,
                )
                result.by_rules += 1
        if depth == "full":
            before = len(candidates)
            candidates = await take_over_shared(
                session, encryptor, user_id=user_id, candidates=candidates
            )
            result.shared = before - len(candidates)
        await session.commit()
    open_items = [c for c in candidates if c.rules is None]
    size = settings.vanta_classify_batch_size
    for kind in ("mail", "news"):
        typed = [c for c in open_items if c.item_type == kind]
        for start in range(0, len(typed), size):
            if result.calls >= settings.vanta_classify_max_calls:
                break
            ok = await _analyse_group(
                typed[start : start + size],
                depth,
                result,
                factory=factory,
                encryptor=encryptor,
                user_id=user_id,
                settings=settings,
                runner=runner,
                now=now,
            )
            if not ok:
                break
        if result.unavailable_until is not None:
            break
    return result


async def analyse_selected(
    candidates: list[Candidate],
    *,
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    user_id: int,
    settings: Settings,
    runner: Runner = run_cli,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PassResult:
    """Full analysis of exactly these candidates in one batch call (at most
    ``vanta_classify_batch_size`` of them go to the model, obvious newsletters are decided by
    rules alone). Used by the tidy-up of the older inbox, which has its own daily limit."""
    return await _process(
        candidates,
        "full",
        factory=factory,
        encryptor=encryptor,
        user_id=user_id,
        settings=settings.model_copy(update={"vanta_classify_max_calls": 1}),
        runner=runner,
        now=now,
    )


async def _count_remaining(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    depth: Depth,
    since: datetime | None,
) -> int:
    async with factory() as session:
        mails = await mail_candidates(
            session, encryptor, settings, user_id=user_id, depth=depth, limit=100_000, since=since
        )
        news = (
            await news_candidates(session, user_id=user_id, limit=100_000)
            if depth == "full"
            else []
        )
    return sum(1 for c in [*mails, *news] if c.rules is None)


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


async def run_quick(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    runner: Runner = run_cli,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PassResult:
    """Urgency check of the mails of the last day that have no result yet."""
    limit = settings.vanta_classify_batch_size * settings.vanta_classify_max_calls
    async with factory() as session:
        candidates = await mail_candidates(
            session,
            encryptor,
            settings,
            user_id=user_id,
            depth="quick",
            limit=limit,
            since=now() - URGENT_MAX_AGE,
        )
    result = await _process(
        candidates,
        "quick",
        factory=factory,
        encryptor=encryptor,
        user_id=user_id,
        settings=settings,
        runner=runner,
        now=now,
    )
    await _report(factory, user_id=user_id, key=SOURCE_KEY, error=_error_text(result))
    return result


async def run_full(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    runner: Runner = run_cli,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PassResult:
    """The batch: full analysis of all mails and articles without a ``full`` result."""
    limit = settings.vanta_classify_batch_size * settings.vanta_classify_max_calls
    async with factory() as session:
        await share_existing(session, encryptor, user_id=user_id)
        await session.commit()
        candidates = [
            *await mail_candidates(
                session, encryptor, settings, user_id=user_id, depth="full", limit=limit
            ),
            *await news_candidates(session, user_id=user_id, limit=limit),
        ]
    result = await _process(
        candidates,
        "full",
        factory=factory,
        encryptor=encryptor,
        user_id=user_id,
        settings=settings,
        runner=runner,
        now=now,
    )
    result.remaining = await _count_remaining(
        factory, encryptor, settings, user_id=user_id, depth="full", since=None
    )
    error = _error_text(result)
    if error is not None:
        await _report(factory, user_id=user_id, key=BATCH_SOURCE_KEY, error=error)
    elif result.remaining == 0:
        # Success only when everything is done; otherwise the next tick continues.
        await _report(factory, user_id=user_id, key=BATCH_SOURCE_KEY, error=None)
    return result


def _error_text(result: PassResult) -> str | None:
    if result.error is None:
        return None
    return f"classify: KI nicht verfügbar ({result.error}), Einträge werden später nachgeholt"


# --- Schedule ----------------------------------------------------------------------------


def parse_batch_times(value: str) -> list[time]:
    """``"04:00,10:00"`` to times. Invalid values raise ``ValueError``."""
    times = [time.fromisoformat(part) for part in value.split(",")]
    if not times:
        raise ValueError("no batch times")
    return sorted(times)


def batch_due(now: datetime, last_success: datetime | None, times: list[time], tz: str) -> bool:
    """True if a batch time has passed since the last complete batch run.

    The latest batch time that is not in the future counts. Never run before: due at once.
    A run that failed (model unavailable) leaves ``last_success`` untouched, so it is made up
    for at the next tick, also after a restart.
    """
    if last_success is None:
        return True
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    scheduled = [
        datetime.combine(local.date() - timedelta(days=offset), t, tzinfo=zone)
        for offset in (0, 1)
        for t in times
    ]
    latest = max((s for s in scheduled if s <= local), default=None)
    return latest is not None and last_success < latest


def describe(result: PassResult) -> str:
    return json.dumps(
        {
            "analysed": result.analysed,
            "shared": result.shared,
            "by_rules": result.by_rules,
            "fallback": result.fallback,
            "calls": result.calls,
            "remaining": result.remaining,
        }
    )
