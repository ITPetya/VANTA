"""Sorting out advertising: questions, answers, rules, model and the run per account.

Flow of one run per account (``sort_account``):

1. Look at the mails of the inbox that are not decided yet (no log row, no question) and rate
   them (``server/processing/mail_sort_model.py``): high confidence moves, medium becomes a
   question for the briefing, low does nothing. Protections come first and are never lifted.
2. Move: ``pending`` log row first, then ``UID MOVE``, then ``moved`` (so a crash loses
   nothing; the next run finds the mail in the sort folder and completes the row).
3. Bring back what the user asked for, move mails the user answered "sort" for.

Moving itself is in ``server/ingest/mail_sort.py`` (the only place that writes to a mailbox).
Personal values (sender, subject, Message-ID, rule values, features) are encrypted at level 2
in their rows. All statements filter by user.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    MailCleanupItem,
    MailMessage,
    MailSortLabel,
    MailSortLog,
    MailSortModel,
    MailSortQuestion,
    MailSortRule,
    MailSortState,
    RawItem,
    User,
)
from server.ingest import mail
from server.ingest.mail import MailAccount, MailError, MailRecord
from server.ingest.mail_sort import INBOX, MailMover, SortImapConnection
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.classify import Analysis
from server.processing.important import load_matcher
from server.processing.interests import is_sent_folder, load_analyses, sent_folder_words
from server.processing.mail_sort_model import (
    Rule,
    RuleKind,
    RuleVerdict,
    SentIndex,
    SortModel,
    build_sent_index,
    confidence_of,
    decide,
    extract_features,
    normalize_rule_value,
    protection_reason,
    rule_verdict,
    tokens_of,
    train,
)

logger = logging.getLogger("vanta.mail.sort")

LEVEL = 2
PURPOSE = "mail-sort"
SOURCE_PREFIX = "mail_sort"
MAX_RULES = 500
# Open questions that nobody answered fall away after this long.
QUESTION_EXPIRY = timedelta(days=14)
# The model is trained again at least this often (and after every answer).
RETRAIN_AFTER = timedelta(hours=20)
MAX_CANDIDATES = 300
MAX_SENT_READ = 3000
MAX_LISTED = 200

SortConnector = Callable[[MailAccount], SortImapConnection]


# --- Encrypted bodies --------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LogBody(_Body):
    sender: str = Field(default="", max_length=300)
    subject: str = Field(default="", max_length=500)
    # Needed to find the mail again in the sort folder.
    message_id: str = Field(max_length=300)
    why: str = Field(default="", max_length=100)


class QuestionBody(_Body):
    sender: str = Field(default="", max_length=300)
    subject: str = Field(default="", max_length=500)
    summary: str = Field(default="", max_length=600)


class ValueBody(_Body):
    value: str = Field(min_length=1, max_length=320)


class TokensBody(_Body):
    tokens: list[str] = Field(max_length=80)


def _enc(encryptor: Encryptor, user_id: int, body: BaseModel) -> bytes:
    return encryptor.encrypt(user_id, LEVEL, body.model_dump_json().encode(), purpose=PURPOSE)


def _dec(encryptor: Encryptor, user_id: int, blob: bytes) -> bytes:
    return encryptor.decrypt(user_id, LEVEL, blob, purpose=PURPOSE)


def _cut(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


# --- Rules -------------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredRule:
    id: uuid.UUID
    rule: Rule
    created_at: datetime


async def load_rules(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> list[StoredRule]:
    rows = await session.scalars(
        select(MailSortRule)
        .where(MailSortRule.user_id == user_id)
        .order_by(MailSortRule.created_at, MailSortRule.id)
    )
    return [
        StoredRule(
            row.id,
            Rule(
                cast(RuleKind, row.kind),
                cast(RuleVerdict, row.verdict),
                ValueBody.model_validate_json(_dec(encryptor, user_id, row.payload)).value,
            ),
            row.created_at,
        )
        for row in rows
    ]


class RuleLimitError(Exception):
    pass


async def set_rule(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    kind: RuleKind,
    verdict: RuleVerdict,
    value: str,
) -> uuid.UUID:
    """One rule per sender or domain: a new verdict replaces the old one. The caller commits."""
    value = normalize_rule_value(kind, value)
    if not value:
        raise ValueError("empty rule value")
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())
    existing = await load_rules(session, encryptor, user_id=user_id)
    for stored in existing:
        if stored.rule.kind == kind and stored.rule.value == value:
            await session.execute(
                update(MailSortRule)
                .where(MailSortRule.user_id == user_id, MailSortRule.id == stored.id)
                .values(verdict=verdict)
            )
            return stored.id
    if len(existing) >= MAX_RULES:
        raise RuleLimitError
    rule_id = uuid.uuid4()
    session.add(
        MailSortRule(
            user_id=user_id,
            id=rule_id,
            kind=kind,
            verdict=verdict,
            payload=_enc(encryptor, user_id, ValueBody(value=value)),
        )
    )
    return rule_id


async def delete_rule(session: AsyncSession, *, user_id: int, rule_id: uuid.UUID) -> bool:
    """Foreign and unknown ids are the same: ``False``. The caller commits."""
    result = await session.execute(
        delete(MailSortRule).where(MailSortRule.user_id == user_id, MailSortRule.id == rule_id)
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


# --- Model -------------------------------------------------------------------------------


async def load_model(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> SortModel | None:
    row = await session.get(MailSortModel, user_id)
    if row is None:
        return None
    return SortModel.model_validate_json(_dec(encryptor, user_id, row.payload))


async def retrain(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, now: datetime
) -> SortModel:
    """Train the model of the user again from all labels (a pure function of them, so a
    repeated run stores an equal model). The caller commits."""
    rows = (
        await session.scalars(select(MailSortLabel).where(MailSortLabel.user_id == user_id))
    ).all()
    labels = [
        (
            row.is_promotional,
            TokensBody.model_validate_json(_dec(encryptor, user_id, row.payload)).tokens,
        )
        for row in rows
    ]
    model = train(labels)
    payload = _enc(encryptor, user_id, model)
    await session.execute(
        insert(MailSortModel)
        .values(user_id=user_id, payload=payload, label_count=len(labels), trained_at=now)
        .on_conflict_do_update(
            index_elements=["user_id"],
            set_={"payload": payload, "label_count": len(labels), "trained_at": now},
        )
    )
    return model


async def retrain_if_due(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, now: datetime
) -> bool:
    row = await session.get(MailSortModel, user_id)
    if row is not None and now - row.trained_at < RETRAIN_AFTER:
        return False
    await retrain(session, encryptor, user_id=user_id, now=now)
    return True


async def _record_label(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    mail_id: uuid.UUID,
    is_promotional: bool,
    tokens: list[str],
) -> None:
    """The latest decision about a mail wins (a restore after a "sort" answer turns it)."""
    payload = _enc(encryptor, user_id, TokensBody(tokens=tokens[:80]))
    await session.execute(
        insert(MailSortLabel)
        .values(user_id=user_id, mail_id=mail_id, is_promotional=is_promotional, payload=payload)
        .on_conflict_do_update(
            index_elements=["user_id", "mail_id"],
            set_={"is_promotional": is_promotional, "payload": payload},
        )
    )


# --- Reading mails -----------------------------------------------------------------------


@dataclass(frozen=True)
class LoadedMail:
    message: MailMessage
    record: MailRecord


def _record(encryptor: Encryptor, user_id: int, raw: RawItem) -> MailRecord:
    return MailRecord.model_validate_json(encryptor.decrypt(user_id, raw.sensitivity, raw.payload))


async def _load_mail(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, mail_id: uuid.UUID
) -> LoadedMail | None:
    row = (
        await session.execute(
            select(MailMessage, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(MailMessage.user_id == user_id, MailMessage.id == mail_id)
        )
    ).first()
    if row is None:
        return None
    return LoadedMail(row[0], _record(encryptor, user_id, row[1]))


async def _tokens_of_mail(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, mail_id: uuid.UUID
) -> list[str] | None:
    loaded = await _load_mail(session, encryptor, user_id=user_id, mail_id=mail_id)
    if loaded is None:
        return None
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[mail_id]
    )
    return tokens_of(extract_features(loaded.record, analyses.get(mail_id)))


async def load_sent_index(
    session: AsyncSession, encryptor: Encryptor, settings: Settings, *, user_id: int
) -> SentIndex:
    """What the user wrote, from the synced sent folders of all accounts."""
    words = sent_folder_words(settings)
    rows = (
        await session.execute(
            select(MailMessage.folder, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(MailMessage.user_id == user_id, RawItem.sensitivity < 3)
            .order_by(MailMessage.created_at.desc())
            .limit(MAX_SENT_READ * 4)
        )
    ).all()
    records = [
        _record(encryptor, user_id, raw) for folder, raw in rows if is_sent_folder(folder, words)
    ]
    return build_sent_index(records[:MAX_SENT_READ])


def has_sent_folder(account: MailAccount, settings: Settings) -> bool:
    """Without a synced sent folder the protections "wrote to the sender" and "own thread"
    cannot work, so such an account never moves automatically."""
    words = sent_folder_words(settings)
    return any(is_sent_folder(folder, words) for folder in account.folders)


# --- Questions and answers ---------------------------------------------------------------


@dataclass(frozen=True)
class OpenQuestion:
    mail_id: uuid.UUID
    account_key: str
    sender: str
    subject: str
    summary: str
    confidence: int
    created_at: datetime


async def open_questions(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, limit: int
) -> list[OpenQuestion]:
    """Open questions, the surest first."""
    rows = await session.scalars(
        select(MailSortQuestion)
        .where(MailSortQuestion.user_id == user_id, MailSortQuestion.status == "open")
        .order_by(MailSortQuestion.confidence.desc(), MailSortQuestion.created_at.desc())
        .limit(limit)
    )
    result = []
    for row in rows:
        body = QuestionBody.model_validate_json(_dec(encryptor, user_id, row.payload))
        result.append(
            OpenQuestion(
                row.mail_id,
                row.account_key,
                body.sender,
                body.subject,
                body.summary,
                row.confidence,
                row.created_at,
            )
        )
    return result


async def moved_count_since(session: AsyncSession, *, user_id: int, since: datetime) -> int:
    """Mails sorted out since ``since`` (restored ones included: they were moved, too)."""
    count = await session.scalar(
        select(func.count())
        .select_from(MailSortLog)
        .where(
            MailSortLog.user_id == user_id,
            MailSortLog.moved_at >= since,
            MailSortLog.status.in_(("moved", "restore", "restored")),
        )
    )
    return int(count or 0)


AnswerOutcome = Literal["ok", "not_found", "conflict"]


@dataclass(frozen=True)
class Answered:
    outcome: AnswerOutcome
    account_key: str | None = None
    # Other open questions the new sender or domain rule answered at the same time.
    also_answered: tuple[uuid.UUID, ...] = ()
    also_accounts: tuple[str, ...] = ()


async def answer_question(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    mail_id: uuid.UUID,
    answer: Literal["sort", "keep"],
    rule: tuple[RuleKind, RuleVerdict] | None,
    now: datetime,
) -> Answered:
    """Record the answer, train the model and set the rule. Repeating the same answer changes
    nothing; the other answer to a decided question is a conflict. The caller commits (and
    then lets ``sort_account`` do the move)."""
    question = await session.scalar(
        select(MailSortQuestion)
        .where(MailSortQuestion.user_id == user_id, MailSortQuestion.mail_id == mail_id)
        .with_for_update()
    )
    if question is None:
        return Answered("not_found")
    if question.status == answer:
        return Answered("ok", question.account_key)
    if question.status != "open":
        return Answered("conflict")
    loaded = await _load_mail(session, encryptor, user_id=user_id, mail_id=mail_id)
    if loaded is None:
        return Answered("not_found")
    tokens = await _tokens_of_mail(session, encryptor, user_id=user_id, mail_id=mail_id) or []
    question.status = answer
    question.answered_at = now
    await _record_label(
        session,
        encryptor,
        user_id=user_id,
        mail_id=mail_id,
        is_promotional=answer == "sort",
        tokens=tokens,
    )
    also: list[uuid.UUID] = []
    accounts: set[str] = set()
    if rule is not None:
        kind, verdict = rule
        address = extract_features(loaded.record, None).address
        value = address if kind == "sender" else address.rsplit("@", 1)[-1]
        if value:
            await set_rule(
                session, encryptor, user_id=user_id, kind=kind, verdict=verdict, value=value
            )
            # The rule applies to the questions already asked as well, so the user does not
            # have to answer every mail of the same sender again.
            for other in await _open_questions_matching(
                session, encryptor, user_id=user_id, kind=kind, value=value, skip=mail_id
            ):
                other.status = answer
                other.answered_at = now
                await _record_label(
                    session,
                    encryptor,
                    user_id=user_id,
                    mail_id=other.mail_id,
                    is_promotional=answer == "sort",
                    tokens=await _tokens_of_mail(
                        session, encryptor, user_id=user_id, mail_id=other.mail_id
                    )
                    or [],
                )
                also.append(other.mail_id)
                if other.account_key != question.account_key:
                    accounts.add(other.account_key)
    await session.flush()
    await retrain(session, encryptor, user_id=user_id, now=now)
    return Answered("ok", question.account_key, tuple(also), tuple(sorted(accounts)))


async def _open_questions_matching(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    kind: RuleKind,
    value: str,
    skip: uuid.UUID,
) -> list[MailSortQuestion]:
    """Open questions of the user whose sender (or sender domain) is ``value``."""
    open_questions = await session.scalars(
        select(MailSortQuestion)
        .where(
            MailSortQuestion.user_id == user_id,
            MailSortQuestion.status == "open",
            MailSortQuestion.mail_id != skip,
        )
        .with_for_update()
    )
    wanted = value.lower()
    matching = []
    for candidate in open_questions:
        loaded = await _load_mail(session, encryptor, user_id=user_id, mail_id=candidate.mail_id)
        if loaded is None:
            continue
        address = extract_features(loaded.record, None).address.lower()
        found = address if kind == "sender" else address.rsplit("@", 1)[-1]
        if found == wanted:
            matching.append(candidate)
    return matching


@dataclass(frozen=True)
class SortedMail:
    mail_id: uuid.UUID
    account_key: str
    sender: str
    subject: str
    reason: str
    confidence: int
    moved_at: datetime
    status: str


async def list_sorted(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, since: datetime
) -> list[SortedMail]:
    rows = await session.scalars(
        select(MailSortLog)
        .where(
            MailSortLog.user_id == user_id,
            MailSortLog.moved_at >= since,
            MailSortLog.status.in_(("moved", "restore", "restored")),
        )
        .order_by(MailSortLog.moved_at.desc(), MailSortLog.mail_id)
        .limit(MAX_LISTED)
    )
    result = []
    for row in rows:
        body = LogBody.model_validate_json(_dec(encryptor, user_id, row.payload))
        result.append(
            SortedMail(
                row.mail_id,
                row.account_key,
                body.sender,
                body.subject,
                row.reason,
                row.confidence,
                row.moved_at,
                row.status,
            )
        )
    return result


async def request_restore(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, mail_id: uuid.UUID, now: datetime
) -> Answered:
    """Ask to bring a sorted out mail back. The mail counts as "not advertising" for the
    model right away and is never moved automatically again (its log row stays). The caller
    commits and then lets ``sort_account`` move it."""
    log = await session.scalar(
        select(MailSortLog)
        .where(MailSortLog.user_id == user_id, MailSortLog.mail_id == mail_id)
        .with_for_update()
    )
    if log is None:
        return Answered("not_found")
    if log.status in ("restore", "restored"):
        return Answered("ok", log.account_key)
    if log.status != "moved":
        return Answered("conflict")
    tokens = await _tokens_of_mail(session, encryptor, user_id=user_id, mail_id=mail_id) or []
    log.status = "restore"
    await _record_label(
        session, encryptor, user_id=user_id, mail_id=mail_id, is_promotional=False, tokens=tokens
    )
    await session.flush()
    await retrain(session, encryptor, user_id=user_id, now=now)
    return Answered("ok", log.account_key)


# --- The run per account -----------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    mail_id: uuid.UUID
    uid_validity: int
    uid: int
    message_id: str
    sender: str
    subject: str
    confidence: int
    reason: Literal["auto", "answer"]


@dataclass
class SortResult:
    key: str
    ok: bool = True
    moved: int = 0
    asked: int = 0
    restored: int = 0
    error: str | None = None
    # Why nothing was done although the account is switched on.
    notes: list[str] = field(default_factory=list)


def _source_key(account: MailAccount) -> str:
    return f"{SOURCE_PREFIX}.{account.key}"


async def _trial_start(
    session: AsyncSession, *, user_id: int, account_key: str, now: datetime
) -> datetime:
    await session.execute(
        insert(MailSortState)
        .values(user_id=user_id, account_key=account_key, started_at=now)
        .on_conflict_do_nothing(index_elements=["user_id", "account_key"])
    )
    started = await session.scalar(
        select(MailSortState.started_at).where(
            MailSortState.user_id == user_id, MailSortState.account_key == account_key
        )
    )
    return started or now


async def _expire_questions(session: AsyncSession, *, user_id: int, now: datetime) -> None:
    await session.execute(
        update(MailSortQuestion)
        .where(
            MailSortQuestion.user_id == user_id,
            MailSortQuestion.status == "open",
            MailSortQuestion.created_at < now - QUESTION_EXPIRY,
        )
        .values(status="expired")
    )


async def _evaluate(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime,
    trial: bool,
    budget: int,
) -> tuple[list[Move], int]:
    """Rate the undecided inbox mails of the account. Returns the moves to do (at most
    ``budget``) and the number of new questions (stored right here)."""
    decided_log = exists().where(
        MailSortLog.user_id == MailMessage.user_id, MailSortLog.mail_id == MailMessage.id
    )
    decided_question = exists().where(
        MailSortQuestion.user_id == MailMessage.user_id, MailSortQuestion.mail_id == MailMessage.id
    )
    # The older inbox (one-time tidy-up) is its own candidate group: never decided here.
    in_cleanup = exists().where(
        MailCleanupItem.user_id == MailMessage.user_id, MailCleanupItem.mail_id == MailMessage.id
    )
    rows = (
        await session.execute(
            select(MailMessage, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(
                MailMessage.user_id == user_id,
                MailMessage.account_key == account.key,
                func.upper(MailMessage.folder) == INBOX,
                ~in_cleanup,
                MailMessage.created_at >= now - timedelta(days=settings.mail_sort_candidate_days),
                RawItem.sensitivity < 3,
                ~decided_log,
                ~decided_question,
            )
            .order_by(MailMessage.created_at.desc(), MailMessage.id)
            .limit(MAX_CANDIDATES)
        )
    ).all()
    if not rows:
        return [], 0
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[m.id for m, _ in rows]
    )
    rules = [stored.rule for stored in await load_rules(session, encryptor, user_id=user_id)]
    model = await load_model(session, encryptor, user_id=user_id)
    sent = await load_sent_index(session, encryptor, settings, user_id=user_id)
    important = await load_matcher(session, encryptor, user_id=user_id)
    sent_known = has_sent_folder(account, settings)
    moves: list[Move] = []
    asked = 0
    for message, raw in rows:
        record = _record(encryptor, user_id, raw)
        if record.unreadable or not MailMover.searchable(record.message_id):
            continue  # cannot be found again later, so it is never touched
        analysis: Analysis | None = analyses.get(message.id)
        features = extract_features(record, analysis)
        verdict = rule_verdict(rules, features.address)
        if protection_reason(
            record,
            analysis,
            verdict=verdict,
            sent=sent,
            received_at=message.created_at,
            now=now,
            min_age=timedelta(minutes=settings.mail_sort_min_age_minutes),
            important=important.matches(record.sender),
        ):
            continue
        decision = decide(
            confidence_of(features, model),
            verdict=verdict,
            auto_threshold=settings.mail_sort_auto_threshold,
            ask_threshold=settings.mail_sort_ask_threshold,
            auto_allowed=analysis is not None and sent_known and len(moves) < budget,
            trial=trial,
        )
        if decision.action == "none":
            continue
        sender = _cut(record.sender or "", 300)
        subject = _cut(record.subject, 500)
        if decision.action == "move":
            assert record.message_id is not None  # noqa: S101 - checked by ``searchable``
            moves.append(
                Move(
                    message.id,
                    message.uid_validity,
                    message.uid,
                    record.message_id,
                    sender,
                    subject,
                    decision.confidence,
                    "auto",
                )
            )
            continue
        body = QuestionBody(
            sender=sender, subject=subject, summary=_cut(analysis.summary if analysis else "", 600)
        )
        result = await session.execute(
            insert(MailSortQuestion)
            .values(
                user_id=user_id,
                mail_id=message.id,
                account_key=account.key,
                status="open",
                confidence=decision.confidence,
                payload=_enc(encryptor, user_id, body),
            )
            .on_conflict_do_nothing(index_elements=["user_id", "mail_id"])
        )
        asked += int(bool(result.rowcount))  # type: ignore[attr-defined]
    return moves, asked


async def _answered_moves(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, account_key: str
) -> list[Move]:
    """Mails the user answered "sort" for that are not moved yet."""
    rows = (
        await session.execute(
            select(MailSortQuestion, MailMessage, RawItem)
            .join(
                MailMessage,
                and_(
                    MailMessage.user_id == MailSortQuestion.user_id,
                    MailMessage.id == MailSortQuestion.mail_id,
                ),
            )
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(
                MailSortQuestion.user_id == user_id,
                MailSortQuestion.account_key == account_key,
                MailSortQuestion.status == "sort",
                ~exists().where(
                    MailSortLog.user_id == MailSortQuestion.user_id,
                    MailSortLog.mail_id == MailSortQuestion.mail_id,
                ),
            )
            .order_by(MailSortQuestion.answered_at)
            .limit(MAX_CANDIDATES)
        )
    ).all()
    moves = []
    for question, message, raw in rows:
        record = _record(encryptor, user_id, raw)
        if not MailMover.searchable(record.message_id) or record.message_id is None:
            continue
        moves.append(
            Move(
                message.id,
                message.uid_validity,
                message.uid,
                record.message_id,
                _cut(record.sender or "", 300),
                _cut(record.subject, 500),
                question.confidence,
                "answer",
            )
        )
    return moves


async def _cleanup_moves(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    account_key: str,
    now: datetime,
) -> list[Move]:
    """Old mails the user confirmed in a group ("sort out") that are not moved yet, at most
    ``mail_cleanup_move_batch`` per run. The protections are checked once more: the user may
    have written to the sender since the question. A protected mail is dropped from the
    tidy-up (``skipped``), it is never moved against a protection."""
    rows = (
        await session.execute(
            select(MailCleanupItem, MailMessage, RawItem)
            .join(
                MailMessage,
                and_(
                    MailMessage.user_id == MailCleanupItem.user_id,
                    MailMessage.id == MailCleanupItem.mail_id,
                ),
            )
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(
                MailCleanupItem.user_id == user_id,
                MailCleanupItem.account_key == account_key,
                MailCleanupItem.status == "sort",
                ~exists().where(
                    MailSortLog.user_id == MailCleanupItem.user_id,
                    MailSortLog.mail_id == MailCleanupItem.mail_id,
                ),
            )
            .order_by(MailCleanupItem.created_at, MailCleanupItem.mail_id)
            .limit(settings.mail_cleanup_move_batch)
        )
    ).all()
    if not rows:
        return []
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[m.id for _, m, _ in rows]
    )
    rules = [stored.rule for stored in await load_rules(session, encryptor, user_id=user_id)]
    sent = await load_sent_index(session, encryptor, settings, user_id=user_id)
    important = await load_matcher(session, encryptor, user_id=user_id)
    moves: list[Move] = []
    for item, message, raw in rows:
        record = _record(encryptor, user_id, raw)
        analysis = analyses.get(message.id)
        verdict = rule_verdict(rules, extract_features(record, analysis).address)
        if (
            record.unreadable
            or record.message_id is None
            or not MailMover.searchable(record.message_id)
            or message.folder.upper() != INBOX
            or protection_reason(
                record,
                analysis,
                verdict=verdict,
                sent=sent,
                received_at=now,
                now=now,
                min_age=timedelta(0),
                important=important.matches(record.sender),
            )
        ):
            item.status = "skipped"
            continue
        moves.append(
            Move(
                message.id,
                message.uid_validity,
                message.uid,
                record.message_id,
                _cut(record.sender or "", 300),
                _cut(record.subject, 500),
                item.confidence,
                "answer",
            )
        )
    return moves


async def _log_rows(
    session: AsyncSession, *, user_id: int, account_key: str, status: str
) -> list[MailSortLog]:
    return list(
        (
            await session.scalars(
                select(MailSortLog).where(
                    MailSortLog.user_id == user_id,
                    MailSortLog.account_key == account_key,
                    MailSortLog.status == status,
                )
            )
        ).all()
    )


async def _auto_moves_last_day(
    session: AsyncSession, *, user_id: int, account_key: str, now: datetime
) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(MailSortLog)
        .where(
            MailSortLog.user_id == user_id,
            MailSortLog.account_key == account_key,
            MailSortLog.reason == "auto",
            MailSortLog.moved_at >= now - timedelta(days=1),
        )
    )
    return int(count or 0)


def _default_connect(settings: Settings) -> SortConnector:
    def connect(account: MailAccount) -> SortImapConnection:
        return cast(
            SortImapConnection,
            mail._connect_public(account, settings.mail_timeout_seconds),  # noqa: SLF001
        )

    return connect


async def sort_account(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime | None = None,
    connector: SortConnector | None = None,
    evaluate: bool = True,
) -> SortResult:
    """One run for one account. Never raises for account problems; reports to the self
    monitoring under ``mail_sort.<key>``.

    ``evaluate=False`` (after an answer in the app) only does what the user asked for: bring
    back, move answered mails. Restores run even if the sorting was switched off later.
    """
    now = now or datetime.now(UTC)
    result = SortResult(account.key)
    source_key = _source_key(account)
    mover: MailMover | None = None
    try:
        if account.sort_enabled:  # a switched off account is not monitored (silence is fine)
            async with factory() as session:
                await ensure_source(
                    session,
                    user_id=user_id,
                    source_key=source_key,
                    spec=(mail.ACCOUNT_INTERVAL_SECONDS, mail.SENSITIVITY),
                )
                await session.commit()
        async with factory() as session:
            restore_rows = await _log_rows(
                session, user_id=user_id, account_key=account.key, status="restore"
            )
            pending_rows = await _log_rows(
                session, user_id=user_id, account_key=account.key, status="pending"
            )
            moves: list[Move] = []
            if account.sort_enabled:
                started = await _trial_start(
                    session, user_id=user_id, account_key=account.key, now=now
                )
                # No trial period configured means no trial, even if the stored start lies
                # after ``now`` (clock moved back, or runs with explicit times).
                trial = account.sort_trial_days > 0 and now < started + timedelta(
                    days=account.sort_trial_days
                )
                used = await _auto_moves_last_day(
                    session, user_id=user_id, account_key=account.key, now=now
                )
                budget = max(0, account.sort_daily_limit - used)
                moves = await _answered_moves(
                    session, encryptor, user_id=user_id, account_key=account.key
                )
                moves += await _cleanup_moves(
                    session, encryptor, settings, user_id=user_id, account_key=account.key, now=now
                )
                if evaluate:
                    await _expire_questions(session, user_id=user_id, now=now)
                    auto, result.asked = await _evaluate(
                        session,
                        encryptor,
                        settings,
                        account,
                        user_id=user_id,
                        now=now,
                        trial=trial,
                        budget=budget,
                    )
                    moves += auto
            await session.commit()
        if account.sort_enabled and not has_sent_folder(account, settings):
            result.notes.append("no_sent_folder")
        if moves or restore_rows or pending_rows:
            connect = connector or _default_connect(settings)
            try:
                connection = await asyncio.to_thread(connect, account)
            except OSError as exc:
                raise MailError(
                    f"Verbindung zu {account.host}:{account.port} für Konto {account.key} "
                    f"fehlgeschlagen ({type(exc).__name__})"
                ) from exc
            mover = MailMover(connection, account)
            await asyncio.to_thread(mover.login, mail.read_password(account))
            if not await asyncio.to_thread(mover.supports_move):
                raise MailError(
                    f"Der Server von Konto {account.key} kann kein MOVE: Aussortieren ist für "
                    "dieses Konto aus (kein Kopieren und Löschen als Ersatz)"
                )
            await asyncio.to_thread(mover.ensure_folder)
            await _reconcile(factory, mover, user_id, pending_rows, encryptor, now)
            result.restored = await _restore(factory, mover, user_id, restore_rows, encryptor, now)
            result.moved = await _move_all(factory, encryptor, mover, account, user_id, moves, now)
    except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
        result.ok = False
        result.error = str(exc) if isinstance(exc, MailError) else type(exc).__name__
    finally:
        if mover is not None:
            await asyncio.to_thread(mover.logout)
    try:
        async with factory() as session:
            if result.ok:
                await report_success(session, user_id=user_id, source_key=source_key, at=now)
            else:
                logger.warning("sort %s failed: %s", account.key, result.error)
                await report_failure(
                    session,
                    user_id=user_id,
                    source_key=source_key,
                    error=result.error or "error",
                    at=now,
                )
            await session.commit()
    except Exception as report_exc:  # noqa: BLE001 - reporting must not stop the run either
        logger.error("sort %s: report failed: %s", account.key, type(report_exc).__name__)
    return result


async def _reconcile(
    factory: async_sessionmaker[AsyncSession],
    mover: MailMover,
    user_id: int,
    rows: Sequence[MailSortLog],
    encryptor: Encryptor,
    now: datetime,
) -> None:
    """Rows left ``pending`` by an interrupted run: the mail is in the sort folder (the move
    happened, the row is completed) or it is not (the row is dropped, the mail is a
    candidate again)."""
    for row in rows:
        body = LogBody.model_validate_json(_dec(encryptor, user_id, row.payload))
        found = await asyncio.to_thread(mover.locate_in_sort_folder, body.message_id)
        async with factory() as session:
            if found:
                await session.execute(
                    update(MailSortLog)
                    .where(
                        MailSortLog.user_id == user_id,
                        MailSortLog.mail_id == row.mail_id,
                        MailSortLog.status == "pending",
                    )
                    .values(status="moved")
                )
            else:
                await session.execute(
                    delete(MailSortLog).where(
                        MailSortLog.user_id == user_id,
                        MailSortLog.mail_id == row.mail_id,
                        MailSortLog.status == "pending",
                    )
                )
            await session.commit()


async def _restore(
    factory: async_sessionmaker[AsyncSession],
    mover: MailMover,
    user_id: int,
    rows: Sequence[MailSortLog],
    encryptor: Encryptor,
    now: datetime,
) -> int:
    done = 0
    for row in rows:
        body = LogBody.model_validate_json(_dec(encryptor, user_id, row.payload))
        # ``False``: not in the sort folder any more (the user moved it back): also done.
        await asyncio.to_thread(mover.move_back_to_inbox, body.message_id)
        async with factory() as session:
            await session.execute(
                update(MailSortLog)
                .where(
                    MailSortLog.user_id == user_id,
                    MailSortLog.mail_id == row.mail_id,
                    MailSortLog.status == "restore",
                )
                .values(status="restored", restored_at=now)
            )
            await session.commit()
        done += 1
    return done


async def _move_all(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    mover: MailMover,
    account: MailAccount,
    user_id: int,
    moves: Sequence[Move],
    now: datetime,
) -> int:
    done = 0
    for move in moves:
        body = LogBody(
            sender=move.sender,
            subject=move.subject,
            message_id=move.message_id,
            why="Antwort" if move.reason == "answer" else "Modell",
        )
        async with factory() as session:
            inserted = await session.execute(
                insert(MailSortLog)
                .values(
                    user_id=user_id,
                    mail_id=move.mail_id,
                    account_key=account.key,
                    status="pending",
                    reason=move.reason,
                    confidence=move.confidence,
                    payload=_enc(encryptor, user_id, body),
                    moved_at=now,
                )
                .on_conflict_do_nothing(index_elements=["user_id", "mail_id"])
            )
            await session.commit()
        if not inserted.rowcount:  # type: ignore[attr-defined]
            continue  # already logged (a parallel run): idempotent
        moved = await asyncio.to_thread(
            mover.move_to_sort_folder,
            uid_validity=move.uid_validity,
            uid=move.uid,
            message_id=move.message_id,
        )
        async with factory() as session:
            if moved:
                await session.execute(
                    update(MailSortLog)
                    .where(MailSortLog.user_id == user_id, MailSortLog.mail_id == move.mail_id)
                    .values(status="moved")
                )
                done += 1
            else:
                # Not in the inbox any more: nothing was moved, so nothing stays logged. An
                # answered question is closed, or it would be tried again forever.
                await session.execute(
                    delete(MailSortLog).where(
                        MailSortLog.user_id == user_id,
                        MailSortLog.mail_id == move.mail_id,
                        MailSortLog.status == "pending",
                    )
                )
                if move.reason == "answer":
                    await session.execute(
                        update(MailCleanupItem)
                        .where(
                            MailCleanupItem.user_id == user_id,
                            MailCleanupItem.mail_id == move.mail_id,
                            MailCleanupItem.status == "sort",
                        )
                        .values(status="skipped")
                    )
                    await session.execute(
                        update(MailSortQuestion)
                        .where(
                            MailSortQuestion.user_id == user_id,
                            MailSortQuestion.mail_id == move.mail_id,
                        )
                        .values(status="expired")
                    )
            await session.commit()
    return done


async def sort_user(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    accounts: Sequence[MailAccount],
    *,
    user_id: int,
    now: datetime | None = None,
    connector: SortConnector | None = None,
) -> list[SortResult]:
    """Training if due, then every account one after the other. Accounts that neither sort
    nor have anything to bring back are left alone."""
    now = now or datetime.now(UTC)
    async with factory() as session:
        await retrain_if_due(session, encryptor, user_id=user_id, now=now)
        await session.commit()
    results = []
    for account in accounts:
        if not account.sort_enabled and not await _has_open_work(factory, user_id, account.key):
            continue
        results.append(
            await sort_account(
                factory, encryptor, settings, account, user_id=user_id, now=now, connector=connector
            )
        )
    return results


async def _has_open_work(
    factory: async_sessionmaker[AsyncSession], user_id: int, account_key: str
) -> bool:
    async with factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(MailSortLog)
            .where(
                MailSortLog.user_id == user_id,
                MailSortLog.account_key == account_key,
                MailSortLog.status.in_(("pending", "restore")),
            )
        )
    return bool(count)
