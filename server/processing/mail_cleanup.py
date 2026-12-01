"""One-time tidy-up of the older inbox: rating, groups, confirmation (docs/MAIL-SORTIEREN.md).

Flow of one stage per account (``run_account``), as long as the job of the account runs:

1. Read more of the old mails (``server/ingest/mail_backfill.py``, read-only), then turn the
   raw items into index rows.
2. Rate the new items with the same features, rules, protections and learned model as the
   ongoing sorting. No language model for the bulk: only unsure mails go to it, in small
   batches and within an own daily limit.
3. Everything that looks like advertising is put into a group per sender domain. Nothing is
   moved here. The user answers per group in the app ("sort out" or "keep"); only then the
   confirmed mails are moved, in stages, by ``sort_account`` (``_cleanup_moves``).

The answer trains the model like an answer to a question and can set a rule for the domain.
Personal values (domain, sender, subject) are encrypted at level 2; all statements filter by
user.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    DataSource,
    MailCleanupFolder,
    MailCleanupGroup,
    MailCleanupItem,
    MailCleanupJob,
    MailMessage,
    MailSortLog,
    RawItem,
)
from server.ingest import mail, mail_backfill
from server.ingest.mail import MailAccount
from server.ingest.mail_sort import INBOX, MailMover
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing import classify, mail_sort
from server.processing.handlers import process_pending
from server.processing.important import load_matcher
from server.processing.interests import load_analyses
from server.processing.llm import Runner, run_cli
from server.processing.mail_sort_model import (
    confidence_of,
    decide,
    extract_features,
    protection_reason,
    rule_verdict,
)

logger = logging.getLogger("vanta.mail.cleanup")

SOURCE_PREFIX = "mail_cleanup"
# Items rated per pass (the rest follows in the next stage).
MAX_RATED = 1000
MAX_GROUPS = 200
MAX_GROUP_MAILS = 100

# Helpers of the ongoing sorting (same encryption purpose, same record decoding).
_enc = mail_sort._enc  # noqa: SLF001
_dec = mail_sort._dec  # noqa: SLF001
_record = mail_sort._record  # noqa: SLF001
_cut = mail_sort._cut  # noqa: SLF001

AnswerOutcome = Literal["ok", "not_found", "conflict"]


class GroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str = Field(min_length=1, max_length=253)
    name: str = Field(default="", max_length=100)


def _source_key(account: MailAccount) -> str:
    return f"{SOURCE_PREFIX}.{account.key}"


# --- Rating ------------------------------------------------------------------------------


@dataclass
class RateResult:
    proposed: int = 0
    skipped: int = 0
    # Unsure mails that wait for the language model (daily limit used up).
    waiting_ai: int = 0
    ai_asked: int = 0
    error: str | None = None


async def _ai_used_last_day(session: AsyncSession, *, user_id: int, now: datetime) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(MailCleanupItem)
        .where(MailCleanupItem.user_id == user_id, MailCleanupItem.ai_at >= now - timedelta(days=1))
    )
    return int(count or 0)


async def _load_groups(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, account_key: str
) -> dict[str, uuid.UUID]:
    rows = await session.scalars(
        select(MailCleanupGroup).where(
            MailCleanupGroup.user_id == user_id, MailCleanupGroup.account_key == account_key
        )
    )
    return {
        GroupBody.model_validate_json(_dec(encryptor, user_id, row.payload)).domain: row.id
        for row in rows
    }


async def _rate_pass(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime,
    ai_enabled: bool,
    result: RateResult,
) -> list[tuple[int, uuid.UUID]]:
    """Rate the items that are new. Returns the unsure ones (``(confidence, mail id)``,
    they stay ``new``) if the language model may look at them, else they are final."""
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
                MailCleanupItem.account_key == account.key,
                MailCleanupItem.status == "new",
                RawItem.sensitivity < 3,
            )
            .order_by(MailCleanupItem.created_at, MailCleanupItem.mail_id)
            .limit(MAX_RATED)
        )
    ).all()
    if not rows:
        return []
    analyses = await load_analyses(
        session, encryptor, user_id=user_id, item_type="mail", ids=[m.id for _, m, _ in rows]
    )
    rules = [
        stored.rule for stored in await mail_sort.load_rules(session, encryptor, user_id=user_id)
    ]
    model = await mail_sort.load_model(session, encryptor, user_id=user_id)
    sent = await mail_sort.load_sent_index(session, encryptor, settings, user_id=user_id)
    important = await load_matcher(session, encryptor, user_id=user_id)
    groups = await _load_groups(session, encryptor, user_id=user_id, account_key=account.key)
    unsure: list[tuple[int, uuid.UUID]] = []
    for item, message, raw in rows:
        record = _record(encryptor, user_id, raw)
        analysis = analyses.get(message.id)
        features = extract_features(record, analysis)
        verdict = rule_verdict(rules, features.address)
        if (
            record.unreadable
            or not MailMover.searchable(record.message_id)
            or message.folder.upper() != INBOX
            or not features.domain
            # No time to wait for a classification: these mails are old.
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
            result.skipped += 1
            continue
        confidence = confidence_of(features, model)
        # Nothing is moved on its own here: a sure mail is only proposed as well.
        decision = decide(
            confidence,
            verdict=verdict,
            auto_threshold=settings.mail_sort_auto_threshold,
            ask_threshold=settings.mail_sort_ask_threshold,
            auto_allowed=False,
            trial=False,
        )
        if decision.action == "none":
            if (
                ai_enabled
                and analysis is None
                and item.ai_at is None
                and verdict is None
                and confidence >= settings.mail_cleanup_ai_min_confidence
            ):
                unsure.append((confidence, message.id))
                continue
            item.status = "skipped"
            result.skipped += 1
            continue
        group_id = groups.get(features.domain)
        if group_id is None:
            group_id = uuid.uuid4()
            name = " ".join(parseaddr(record.sender or "")[0].split())[:100]
            session.add(
                MailCleanupGroup(
                    user_id=user_id,
                    id=group_id,
                    account_key=account.key,
                    payload=_enc(
                        encryptor, user_id, GroupBody(domain=features.domain[:253], name=name)
                    ),
                )
            )
            await session.flush()
            groups[features.domain] = group_id
        item.status = "proposed"
        item.group_id = group_id
        item.confidence = decision.confidence
        result.proposed += 1
    return sorted(unsure, key=lambda entry: (-entry[0], entry[1]))


async def rate_items(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime,
    runner: Runner = run_cli,
) -> RateResult:
    """Rate the new items, ask the language model about a few unsure ones (own daily limit),
    rate those again. Repeating changes nothing for rated items."""
    result = RateResult()
    ai_enabled = settings.mail_cleanup_ai_daily_limit > 0
    async with factory() as session:
        unsure = await _rate_pass(
            session,
            encryptor,
            settings,
            account,
            user_id=user_id,
            now=now,
            ai_enabled=ai_enabled,
            result=result,
        )
        budget = (
            settings.mail_cleanup_ai_daily_limit
            - await _ai_used_last_day(session, user_id=user_id, now=now)
            if ai_enabled
            else 0
        )
        await session.commit()
    if not unsure:
        return result
    asked = unsure[: max(0, min(settings.mail_cleanup_ai_batch, budget))]
    result.waiting_ai = len(unsure) - len(asked)
    if asked:
        ids = [mail_id for _, mail_id in asked]
        try:
            async with factory() as session:
                candidates = await classify.mail_candidates(
                    session,
                    encryptor,
                    settings,
                    user_id=user_id,
                    depth="full",
                    limit=len(ids),
                    ids=ids,
                )
            outcome = await classify.analyse_selected(
                candidates,
                factory=factory,
                encryptor=encryptor,
                user_id=user_id,
                settings=settings,
                runner=runner,
                now=lambda: now,
            )
            unavailable = outcome.unavailable_until is not None
            result.error = outcome.error
            # Obvious newsletters are decided by rules alone and cost no quota of the model.
            asked_model = [c.item_id for c in candidates if c.rules is None]
        except Exception as exc:  # noqa: BLE001 - the model must not stop the tidy-up
            unavailable = True
            asked_model = []
            result.error = type(exc).__name__
        if unavailable:
            # Try again in a later stage; these mails keep waiting.
            result.waiting_ai += len(asked)
            return result
        result.ai_asked = len(asked)
        async with factory() as session:
            await session.execute(
                update(MailCleanupItem)
                .where(MailCleanupItem.user_id == user_id, MailCleanupItem.mail_id.in_(asked_model))
                .values(ai_at=now)
            )
            await session.commit()
    async with factory() as session:
        await _rate_pass(
            session,
            encryptor,
            settings,
            account,
            user_id=user_id,
            now=now,
            ai_enabled=ai_enabled,
            result=result,
        )
        await session.commit()
    return result


# --- The stage per account ---------------------------------------------------------------


@dataclass
class CleanupResult:
    key: str
    ok: bool = True
    fetched: int = 0
    proposed: int = 0
    waiting_ai: int = 0
    finished: bool = False
    cancelled: bool = False
    error: str | None = None
    notes: list[str] = field(default_factory=list)


async def _sent_ready(
    session: AsyncSession, settings: Settings, account: MailAccount, *, user_id: int
) -> bool:
    """The sent folders are read completely, so the protections can work."""
    rows = await session.scalars(
        select(MailCleanupFolder).where(
            MailCleanupFolder.user_id == user_id, MailCleanupFolder.account_key == account.key
        )
    )
    done = {row.folder for row in rows if row.done}
    return all(
        folder in done
        for folder, is_sent in mail_backfill.cleanup_folders(account, settings)
        if is_sent
    )


async def run_account(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime | None = None,
    connector: mail.Connector | None = None,
    runner: Runner = run_cli,
) -> CleanupResult:
    """One stage for one account. Does nothing unless its job runs. Never raises for account
    problems; reports to the self monitoring under ``mail_cleanup.<key>`` while the job runs."""
    now = now or datetime.now(UTC)
    result = CleanupResult(account.key)
    source_key = _source_key(account)
    async with factory() as session:
        job = await session.get(MailCleanupJob, (user_id, account.key))
    if job is None or job.status != "running":
        result.cancelled = job is not None and job.status == "cancelled"
        result.finished = job is not None and job.status == "done"
        return result
    try:
        async with factory() as session:
            await ensure_source(
                session,
                user_id=user_id,
                source_key=source_key,
                spec=(mail.ACCOUNT_INTERVAL_SECONDS, mail.SENSITIVITY),
            )
            await session.commit()
        fetch = await mail_backfill.fetch_stage(
            factory, encryptor, settings, account, user_id=user_id, now=now, connector=connector
        )
        result.fetched = fetch.fetched
        result.cancelled = fetch.cancelled
        result.error = fetch.error
        if fetch.fetched:
            await process_pending(factory, encryptor, user_id=user_id)
        if not fetch.cancelled:
            async with factory() as session:
                ready = await _sent_ready(session, settings, account, user_id=user_id)
            if ready:
                rated = await rate_items(
                    factory, encryptor, settings, account, user_id=user_id, now=now, runner=runner
                )
                result.proposed = rated.proposed
                result.waiting_ai = rated.waiting_ai
                if rated.error and result.error is None:
                    result.error = "KI nicht verfügbar"
        if not mail_sort.has_sent_folder(account, settings):
            result.notes.append("no_sent_folder")
        async with factory() as session:
            open_items = await session.scalar(
                select(func.count())
                .select_from(MailCleanupItem)
                .where(
                    MailCleanupItem.user_id == user_id,
                    MailCleanupItem.account_key == account.key,
                    MailCleanupItem.status == "new",
                )
            )
        result.finished = fetch.finished and not open_items and result.error is None
    except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
        result.error = str(exc) if isinstance(exc, mail.MailError) else type(exc).__name__
    result.ok = result.error is None
    async with factory() as session:
        values: dict[str, object] = {"updated_at": now, "error": (result.error or "")[:300] or None}
        if result.finished:
            values["status"] = "done"
        await session.execute(
            update(MailCleanupJob)
            .where(
                MailCleanupJob.user_id == user_id,
                MailCleanupJob.account_key == account.key,
                MailCleanupJob.status == "running",
            )
            .values(**values)
        )
        # Silence is only an error while the job runs.
        await session.execute(
            update(DataSource)
            .where(DataSource.user_id == user_id, DataSource.source_key == source_key)
            .values(monitored=not (result.finished or result.cancelled))
        )
        if result.ok:
            await report_success(session, user_id=user_id, source_key=source_key, at=now)
        else:
            logger.warning("cleanup %s failed: %s", account.key, result.error)
            await report_failure(
                session,
                user_id=user_id,
                source_key=source_key,
                error=result.error or "error",
                at=now,
            )
        await session.commit()
    return result


async def run_user(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    accounts: Sequence[MailAccount],
    *,
    user_id: int,
    now: datetime | None = None,
    connector: mail.Connector | None = None,
    runner: Runner = run_cli,
) -> list[CleanupResult]:
    """One stage for every account with a running job (the others are not touched)."""
    results = []
    for account in accounts:
        result = await run_account(
            factory,
            encryptor,
            settings,
            account,
            user_id=user_id,
            now=now,
            connector=connector,
            runner=runner,
        )
        if result.fetched or result.proposed or result.error or result.finished or result.cancelled:
            results.append(result)
    return results


# --- Overview, groups and answers (app) --------------------------------------------------


@dataclass(frozen=True)
class JobInfo:
    account_key: str
    status: str
    # reading, rating, waiting_ai, done, cancelled
    phase: str
    days: int
    started_at: datetime
    updated_at: datetime
    total: int
    fetched: int
    proposed: int
    to_move: int
    moved: int
    waiting_ai: int
    error: str | None


async def job_overview(
    session: AsyncSession, *, user_id: int, account_key: str | None = None
) -> list[JobInfo]:
    query = select(MailCleanupJob).where(MailCleanupJob.user_id == user_id)
    if account_key is not None:
        query = query.where(MailCleanupJob.account_key == account_key)
    jobs = (await session.scalars(query.order_by(MailCleanupJob.account_key).limit(50))).all()
    result = []
    for job in jobs:
        folders = (
            await session.scalars(
                select(MailCleanupFolder).where(
                    MailCleanupFolder.user_id == user_id,
                    MailCleanupFolder.account_key == job.account_key,
                )
            )
        ).all()
        count_rows = await session.execute(
            select(MailCleanupItem.status, func.count())
            .where(
                MailCleanupItem.user_id == user_id,
                MailCleanupItem.account_key == job.account_key,
            )
            .group_by(MailCleanupItem.status)
        )
        counts: dict[str, int] = {status: int(count) for status, count in count_rows.all()}
        moved = await session.scalar(
            select(func.count())
            .select_from(MailCleanupItem)
            .join(
                MailSortLog,
                and_(
                    MailSortLog.user_id == MailCleanupItem.user_id,
                    MailSortLog.mail_id == MailCleanupItem.mail_id,
                ),
            )
            .where(
                MailCleanupItem.user_id == user_id,
                MailCleanupItem.account_key == job.account_key,
                MailCleanupItem.status == "sort",
                MailSortLog.status.in_(("moved", "restore", "restored")),
            )
        )
        moved = int(moved or 0)
        waiting = int(counts.get("new", 0))
        plan_done = bool(folders) and all(row.done for row in folders)
        if job.status != "running":
            phase = job.status
        elif not plan_done:
            phase = "reading"
        else:
            phase = "waiting_ai" if waiting else "rating"
        result.append(
            JobInfo(
                account_key=job.account_key,
                status=job.status,
                phase=phase,
                days=job.days,
                started_at=job.started_at,
                updated_at=job.updated_at,
                total=sum(row.total for row in folders),
                fetched=sum(row.fetched for row in folders),
                proposed=int(counts.get("proposed", 0)),
                to_move=max(0, int(counts.get("sort", 0)) - moved),
                moved=moved,
                waiting_ai=waiting,
                error=job.error,
            )
        )
    return result


@dataclass(frozen=True)
class GroupInfo:
    id: uuid.UUID
    account_key: str
    domain: str
    name: str
    count: int
    confidence: int
    min_confidence: int


async def list_groups(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    account_key: str | None = None,
) -> list[GroupInfo]:
    """Groups with mails that wait for an answer, the biggest first."""
    query = (
        select(
            MailCleanupGroup,
            func.count(),
            func.avg(MailCleanupItem.confidence),
            func.min(MailCleanupItem.confidence),
        )
        .join(
            MailCleanupItem,
            and_(
                MailCleanupItem.user_id == MailCleanupGroup.user_id,
                MailCleanupItem.group_id == MailCleanupGroup.id,
            ),
        )
        .where(MailCleanupGroup.user_id == user_id, MailCleanupItem.status == "proposed")
        .group_by(MailCleanupGroup.user_id, MailCleanupGroup.id)
        .order_by(func.count().desc(), MailCleanupGroup.id)
        .limit(MAX_GROUPS)
    )
    if account_key is not None:
        query = query.where(MailCleanupGroup.account_key == account_key)
    result = []
    for group, count, average, lowest in (await session.execute(query)).all():
        body = GroupBody.model_validate_json(_dec(encryptor, user_id, group.payload))
        result.append(
            GroupInfo(
                group.id,
                group.account_key,
                body.domain,
                body.name,
                int(count),
                round(float(average or 0)),
                int(lowest or 0),
            )
        )
    return result


@dataclass(frozen=True)
class GroupMail:
    mail_id: uuid.UUID
    sender: str
    subject: str
    sent_at: datetime | None
    confidence: int


async def group_mails(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, group_id: uuid.UUID
) -> list[GroupMail] | None:
    """The mails of a group that wait for an answer (newest first), ``None`` for an unknown
    or foreign group."""
    exists_group = await session.scalar(
        select(MailCleanupGroup.id).where(
            MailCleanupGroup.user_id == user_id, MailCleanupGroup.id == group_id
        )
    )
    if exists_group is None:
        return None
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
                MailCleanupItem.group_id == group_id,
                MailCleanupItem.status == "proposed",
            )
            .order_by(
                func.coalesce(MailMessage.sent_at, MailMessage.created_at).desc(), MailMessage.id
            )
            .limit(MAX_GROUP_MAILS)
        )
    ).all()
    result = []
    for item, message, raw in rows:
        record = _record(encryptor, user_id, raw)
        result.append(
            GroupMail(
                message.id,
                _cut(record.sender or "", 300),
                _cut(record.subject, 500),
                message.sent_at,
                item.confidence,
            )
        )
    return result


@dataclass(frozen=True)
class GroupAnswered:
    outcome: AnswerOutcome
    account_key: str | None = None
    count: int = 0


async def answer_group(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    group_id: uuid.UUID,
    answer: Literal["sort", "keep"],
    remember: bool,
    now: datetime,
) -> GroupAnswered:
    """Answer for all mails of the group that wait: ``sort`` lets the next runs move them,
    ``keep`` leaves them. Trains the model (every mail is a label), ``remember`` sets a rule
    for the domain (always or never). Repeating changes nothing. The caller commits."""
    group = await session.scalar(
        select(MailCleanupGroup)
        .where(MailCleanupGroup.user_id == user_id, MailCleanupGroup.id == group_id)
        .with_for_update()
    )
    if group is None:
        return GroupAnswered("not_found")
    items = (
        await session.scalars(
            select(MailCleanupItem)
            .where(
                MailCleanupItem.user_id == user_id,
                MailCleanupItem.group_id == group_id,
                MailCleanupItem.status == "proposed",
            )
            .with_for_update()
        )
    ).all()
    count = 0
    for item in items:
        tokens = await mail_sort._tokens_of_mail(
            session, encryptor, user_id=user_id, mail_id=item.mail_id
        )
        if tokens is None:
            item.status = "skipped"
            continue
        await mail_sort._record_label(
            session,
            encryptor,
            user_id=user_id,
            mail_id=item.mail_id,
            is_promotional=answer == "sort",
            tokens=tokens,
        )
        item.status = answer
        count += 1
    if count:
        if remember:
            body = GroupBody.model_validate_json(_dec(encryptor, user_id, group.payload))
            await mail_sort.set_rule(
                session,
                encryptor,
                user_id=user_id,
                kind="domain",
                verdict="always" if answer == "sort" else "never",
                value=body.domain,
            )
        await session.flush()
        await mail_sort.retrain(session, encryptor, user_id=user_id, now=now)
    return GroupAnswered("ok", group.account_key, count)


async def answer_item(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    group_id: uuid.UUID,
    mail_id: uuid.UUID,
    answer: Literal["sort", "keep"],
    now: datetime,
) -> GroupAnswered:
    """Answer for one mail of a group ("view individually"). The same answer again changes
    nothing, the other answer to a decided mail is a conflict. The caller commits."""
    item = await session.scalar(
        select(MailCleanupItem)
        .where(
            MailCleanupItem.user_id == user_id,
            MailCleanupItem.mail_id == mail_id,
            MailCleanupItem.group_id == group_id,
        )
        .with_for_update()
    )
    if item is None:
        return GroupAnswered("not_found")
    if item.status == answer:
        return GroupAnswered("ok", item.account_key, 0)
    if item.status != "proposed":
        return GroupAnswered("conflict")
    tokens = await mail_sort._tokens_of_mail(session, encryptor, user_id=user_id, mail_id=mail_id)
    if tokens is None:
        return GroupAnswered("not_found")
    await mail_sort._record_label(
        session,
        encryptor,
        user_id=user_id,
        mail_id=mail_id,
        is_promotional=answer == "sort",
        tokens=tokens,
    )
    item.status = answer
    await session.flush()
    await mail_sort.retrain(session, encryptor, user_id=user_id, now=now)
    return GroupAnswered("ok", item.account_key, 1)
