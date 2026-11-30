"""One-time retrieval of the older inbox of an account (docs/MAIL-SORTIEREN.md).

Reads like the regular retrieval, strictly read-only (``ReadOnlyImap``: EXAMINE, BODY.PEEK),
but goes back up to three years and only for the inbox and the sent folders (the sent folder
feeds the protection "the user already wrote to this sender"). It works in stages: one stage
reads at most ``per_run`` mails and remembers per folder the highest UID done, so a repeated
or interrupted stage costs nothing (mails are known by their identity, ``store_fetched``), and
the user can stop the job at any time (``cancel_job``).

Every mail of the inbox that is read here is registered as a tidy-up item *before* its index
row exists. From then on the ongoing sorting and the classification leave it alone: the old
mails are never moved without the confirmation of the user and never all sent to the
language model.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    MailCleanupFolder,
    MailCleanupItem,
    MailCleanupJob,
    MailSortLog,
    MailSortQuestion,
)
from server.ingest import mail
from server.ingest.mail import FETCH_CHUNK, MailAccount, MailError, MailRecord, ReadOnlyImap
from server.ingest.mail_sort import INBOX, MailMover
from server.ingest.uploads import ensure_source
from server.processing.interests import is_sent_folder, sent_folder_words
from server.processing.mail import mail_id as make_mail_id

logger = logging.getLogger("vanta.mail.cleanup")

MAX_DAYS = 1095


@dataclass
class FetchResult:
    """What one stage did. ``finished``: every folder of the window is read."""

    fetched: int = 0
    registered: int = 0
    finished: bool = False
    cancelled: bool = False
    error: str | None = None


def cleanup_folders(account: MailAccount, settings: Settings) -> list[tuple[str, bool]]:
    """Folders that are read, sent folders first (so the protections are complete before the
    inbox is rated): ``(name, is_sent)``. The inbox always, other folders of the account never."""
    words = sent_folder_words(settings)
    sent = [(f, True) for f in account.folders if f.upper() != INBOX and is_sent_folder(f, words)]
    return [*sent, (INBOX, False)]


async def start_job(
    session: AsyncSession,
    *,
    user_id: int,
    account_key: str,
    days: int,
    per_run: int,
    now: datetime,
) -> None:
    """Start (or start again) the tidy-up of the account. Folder progress is reset, items
    that already exist stay (reading them again is harmless). The caller commits."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError("days out of range")
    await session.execute(
        insert(MailCleanupJob)
        .values(
            user_id=user_id,
            account_key=account_key,
            status="running",
            days=days,
            per_run=per_run,
            error=None,
            started_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "account_key"],
            set_={
                "status": "running",
                "days": days,
                "per_run": per_run,
                "error": None,
                "started_at": now,
                "updated_at": now,
            },
        )
    )
    await session.execute(
        delete(MailCleanupFolder).where(
            MailCleanupFolder.user_id == user_id, MailCleanupFolder.account_key == account_key
        )
    )


async def cancel_job(
    session: AsyncSession, *, user_id: int, account_key: str, now: datetime
) -> bool:
    """Stop a running job. ``False`` if there is none running. The caller commits."""
    result = await session.execute(
        update(MailCleanupJob)
        .where(
            MailCleanupJob.user_id == user_id,
            MailCleanupJob.account_key == account_key,
            MailCleanupJob.status == "running",
        )
        .values(status="cancelled", updated_at=now)
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def _is_running(
    factory: async_sessionmaker[AsyncSession], user_id: int, account_key: str
) -> bool:
    async with factory() as session:
        status = await session.scalar(
            select(MailCleanupJob.status).where(
                MailCleanupJob.user_id == user_id, MailCleanupJob.account_key == account_key
            )
        )
    return status == "running"


async def _register(
    session: AsyncSession,
    *,
    user_id: int,
    account_key: str,
    records: list[MailRecord],
) -> int:
    """Register the inbox mails as items, unless they are decided already (a log row or a
    question of the ongoing sorting). Returns how many are new."""
    wanted: dict[uuid.UUID, None] = {}
    for record in records:
        if record.unreadable or not MailMover.searchable(record.message_id):
            continue  # cannot be found again later, so it is never touched
        wanted[make_mail_id(user_id, mail.message_key(record))] = None
    if not wanted:
        return 0
    ids = list(wanted)
    decided = set(
        await session.scalars(
            select(MailSortLog.mail_id).where(
                MailSortLog.user_id == user_id, MailSortLog.mail_id.in_(ids)
            )
        )
    ) | set(
        await session.scalars(
            select(MailSortQuestion.mail_id).where(
                MailSortQuestion.user_id == user_id, MailSortQuestion.mail_id.in_(ids)
            )
        )
    )
    new = 0
    for mail_id in ids:
        if mail_id in decided:
            continue
        result = await session.execute(
            insert(MailCleanupItem)
            .values(user_id=user_id, mail_id=mail_id, account_key=account_key, status="new")
            .on_conflict_do_nothing(index_elements=["user_id", "mail_id"])
        )
        new += int(bool(result.rowcount))  # type: ignore[attr-defined]
    return new


async def _fetch_folder(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    imap: ReadOnlyImap,
    account: MailAccount,
    folder: str,
    is_sent: bool,
    *,
    user_id: int,
    raw_source_id: int,
    days: int,
    budget: int,
    now: datetime,
    result: FetchResult,
) -> None:
    info = await asyncio.to_thread(imap.examine, folder)
    async with factory() as session:
        state = await session.get(MailCleanupFolder, (user_id, account.key, folder))
    uids = await asyncio.to_thread(imap.search_since, now - timedelta(days=days))
    if state is None or state.uid_validity != info.uid_validity:
        # First look, or the server renumbered the folder: the UIDs of before are void.
        last_uid, total, done_count = 0, len(uids), 0
    else:
        last_uid, total, done_count = state.last_uid, state.total, state.fetched
    todo = [uid for uid in uids if uid > last_uid]
    for start in range(0, min(len(todo), budget), FETCH_CHUNK):
        if not await _is_running(factory, user_id, account.key):
            result.cancelled = True
            break
        chunk = todo[start : min(start + FETCH_CHUNK, budget)]
        fetched: list[tuple[int, bytes | None]] = []
        for uid in chunk:
            fetched.append((uid, await asyncio.to_thread(imap.fetch, uid)))
        async with factory() as session:
            stored = await mail.store_fetched(
                session,
                encryptor,
                settings,
                account,
                folder=folder,
                uid_validity=info.uid_validity,
                fetched=fetched,
                user_id=user_id,
                raw_source_id=raw_source_id,
                now=now,
            )
            if not is_sent:
                result.registered += await _register(
                    session,
                    user_id=user_id,
                    account_key=account.key,
                    records=[record for record, _ in stored],
                )
            last_uid = chunk[-1]
            done_count += len(chunk)
            result.fetched += len(chunk)
            await _save_folder(
                session,
                user_id=user_id,
                account_key=account.key,
                folder=folder,
                uid_validity=info.uid_validity,
                last_uid=last_uid,
                total=total,
                fetched=done_count,
                is_sent=is_sent,
                done=last_uid >= todo[-1],
            )
            await session.commit()
    if not todo:
        async with factory() as session:
            await _save_folder(
                session,
                user_id=user_id,
                account_key=account.key,
                folder=folder,
                uid_validity=info.uid_validity,
                last_uid=last_uid,
                total=total,
                fetched=done_count,
                is_sent=is_sent,
                done=True,
            )
            await session.commit()


async def _save_folder(
    session: AsyncSession,
    *,
    user_id: int,
    account_key: str,
    folder: str,
    uid_validity: int,
    last_uid: int,
    total: int,
    fetched: int,
    is_sent: bool,
    done: bool,
) -> None:
    values = {
        "uid_validity": uid_validity,
        "last_uid": last_uid,
        "total": total,
        "fetched": fetched,
        "is_sent": is_sent,
        "done": done,
    }
    await session.execute(
        insert(MailCleanupFolder)
        .values(user_id=user_id, account_key=account_key, folder=folder, **values)
        .on_conflict_do_update(index_elements=["user_id", "account_key", "folder"], set_=values)
    )


async def fetch_stage(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime,
    connector: mail.Connector | None = None,
) -> FetchResult:
    """One stage: read up to ``per_run`` more mails of the window. Never raises for account
    problems (``error`` is set instead). Does nothing unless the job of the account runs."""
    result = FetchResult()
    errors: list[str] = []
    imap: ReadOnlyImap | None = None
    try:
        async with factory() as session:
            job = await session.get(MailCleanupJob, (user_id, account.key))
            states = {
                row.folder: row
                for row in await session.scalars(
                    select(MailCleanupFolder).where(
                        MailCleanupFolder.user_id == user_id,
                        MailCleanupFolder.account_key == account.key,
                    )
                )
            }
        if job is None or job.status != "running":
            result.cancelled = job is not None and job.status == "cancelled"
            result.finished = job is not None and job.status == "done"
            return result
        plan = cleanup_folders(account, settings)
        if all(states.get(folder) is not None and states[folder].done for folder, _ in plan):
            result.finished = True
            return result
        async with factory() as session:
            raw_source_id = await ensure_source(
                session, user_id=user_id, source_key=mail.SOURCE_KEY
            )
            await session.commit()
        password = mail.read_password(account)
        connect = connector or (
            lambda acc: mail._connect_public(acc, settings.mail_timeout_seconds)  # noqa: SLF001
        )
        try:
            connection = await asyncio.to_thread(connect, account)
        except OSError as exc:
            raise MailError(
                f"Verbindung zu {account.host}:{account.port} für Konto {account.key} "
                f"fehlgeschlagen ({type(exc).__name__})"
            ) from exc
        imap = ReadOnlyImap(connection, account)
        await asyncio.to_thread(imap.login, password)
        budget = job.per_run
        for folder, is_sent in plan:
            state = states.get(folder)
            if state is not None and state.done:
                continue
            if budget <= 0 or result.cancelled:
                break
            before = result.fetched
            try:
                await _fetch_folder(
                    factory,
                    encryptor,
                    settings,
                    imap,
                    account,
                    folder,
                    is_sent,
                    user_id=user_id,
                    raw_source_id=raw_source_id,
                    days=job.days,
                    budget=budget,
                    now=now,
                    result=result,
                )
            except Exception as exc:  # noqa: BLE001 - the other folders still run
                errors.append(str(exc) if isinstance(exc, MailError) else type(exc).__name__)
            budget -= result.fetched - before
        if not result.cancelled:
            async with factory() as session:
                rows = await session.scalars(
                    select(MailCleanupFolder).where(
                        MailCleanupFolder.user_id == user_id,
                        MailCleanupFolder.account_key == account.key,
                    )
                )
                done = {row.folder for row in rows if row.done}
            result.finished = all(folder in done for folder, _ in plan)
    except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
        errors.append(str(exc) if isinstance(exc, MailError) else type(exc).__name__)
    finally:
        if imap is not None:
            await asyncio.to_thread(imap.logout)
    if errors:
        result.error = "; ".join(dict.fromkeys(errors))
    return result
