"""Server commands for the mail connector (see docs/MAIL.md).

python -m server.ingest.mail_cli sync   one retrieval run of all accounts, then process the mails
python -m server.ingest.mail_cli sort   one sorting run of advertising (docs/MAIL-SORTIEREN.md)
python -m server.ingest.mail_cli run    scheduled retrieval, cleanup stage, sorting (loop)

One-time tidy-up of the older inbox (docs/MAIL-SORTIEREN.md, "Älteren Posteingang aufräumen"):

python -m server.ingest.mail_cli cleanup-start --account KEY [--days 365]   start (or restart)
python -m server.ingest.mail_cli cleanup-cancel --account KEY               stop
python -m server.ingest.mail_cli cleanup-status                             progress per account
python -m server.ingest.mail_cli cleanup                                    one stage now
"""

import argparse
import asyncio
import logging
from datetime import UTC, datetime

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.delivery import push
from server.ingest import mail, mail_backfill
from server.ingest.source_store import active_user_ids
from server.ingest.user_sources import for_each_user, mail_accounts
from server.processing import mail_cleanup, mail_sort
from server.processing.handlers import process_pending

logger = logging.getLogger("vanta.mail")


async def sync_once(settings: Settings) -> mail.SyncResult:
    """One run for all users with active mail accounts; the accounts of all users are
    summed up. A failing user does not stop the others."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")

    async def one(user_id: int) -> mail.SyncResult:
        async with factory() as session:
            accounts = await mail_accounts(session, encryptor, user_id=user_id)
        result = await mail.sync(factory, encryptor, settings, accounts, user_id=user_id)
        await process_pending(factory, encryptor, user_id=user_id)
        return result

    results = await for_each_user(user_ids, one, logger, "Mail")
    return mail.SyncResult(accounts=[a for r in results.values() for a in r.accounts])


async def push_once(settings: Settings) -> None:
    """Push the open alerts of the important list (docs/PUSH.md). A failing ntfy server only
    shows in the push log; the local notification of the app stays the fallback."""
    factory = get_session_factory()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")
    for user_id in user_ids:
        async with factory() as session:
            await push.dispatch_important_alerts(session, settings, user_id=user_id)


async def sort_once(settings: Settings) -> list[mail_sort.SortResult]:
    """One sorting run for all users with active mail accounts. Accounts without the sorting
    switched on are skipped (they are not touched at all)."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")

    async def one(user_id: int) -> list[mail_sort.SortResult]:
        async with factory() as session:
            accounts = await mail_accounts(session, encryptor, user_id=user_id)
        return await mail_sort.sort_user(factory, encryptor, settings, accounts, user_id=user_id)

    results = await for_each_user(user_ids, one, logger, "Mail sortieren")
    return [r for per_user in results.values() for r in per_user]


async def cleanup_once(settings: Settings) -> list[mail_cleanup.CleanupResult]:
    """One stage of the tidy-up for all users: only accounts with a running job are touched."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")

    async def one(user_id: int) -> list[mail_cleanup.CleanupResult]:
        async with factory() as session:
            accounts = await mail_accounts(session, encryptor, user_id=user_id)
        return await mail_cleanup.run_user(factory, encryptor, settings, accounts, user_id=user_id)

    results = await for_each_user(user_ids, one, logger, "Mail aufräumen")
    return [r for per_user in results.values() for r in per_user]


def _cleanup_summary(results: list[mail_cleanup.CleanupResult]) -> str:
    return (
        f"{len(results)} Konten, {sum(r.fetched for r in results)} Mails gelesen, "
        f"{sum(r.proposed for r in results)} vorgeschlagen, "
        f"{sum(1 for r in results if not r.ok)} fehlgeschlagen"
    )


async def cleanup_start(settings: Settings, account_key: str, days: int | None) -> list[str]:
    """Start the tidy-up of the account (of every user that has it). Returns the messages."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")
    messages: list[str] = []
    for user_id in user_ids:
        async with factory() as session:
            accounts = await mail_accounts(session, encryptor, user_id=user_id)
            account = next((a for a in accounts if a.key == account_key), None)
            if account is None:
                continue
            if not account.sort_enabled:
                messages.append(f"Konto {account_key}: Aussortieren ist nicht eingeschaltet")
                continue
            await mail_backfill.start_job(
                session,
                user_id=user_id,
                account_key=account_key,
                days=days or settings.mail_cleanup_default_days,
                per_run=settings.mail_cleanup_per_run,
                now=datetime.now(UTC),
            )
            await session.commit()
            messages.append(f"Konto {account_key}: Aufräumen gestartet")
    return messages or [f"Konto {account_key} nicht gefunden"]


async def cleanup_cancel(account_key: str) -> list[str]:
    factory = get_session_factory()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")
    messages: list[str] = []
    for user_id in user_ids:
        async with factory() as session:
            stopped = await mail_backfill.cancel_job(
                session, user_id=user_id, account_key=account_key, now=datetime.now(UTC)
            )
            await session.commit()
        if stopped:
            messages.append(f"Konto {account_key}: Aufräumen abgebrochen")
    return messages or [f"Konto {account_key}: kein laufendes Aufräumen"]


async def cleanup_status() -> list[str]:
    factory = get_session_factory()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="mail_imap")
    lines: list[str] = []
    for user_id in user_ids:
        async with factory() as session:
            jobs = await mail_cleanup.job_overview(session, user_id=user_id)
        lines.extend(
            f"{job.account_key}: {job.phase}, {job.fetched} von {job.total} gelesen, "
            f"{job.proposed} warten auf Antwort, {job.to_move} zu verschieben, "
            f"{job.moved} verschoben" + (f", Fehler: {job.error}" if job.error else "")
            for job in jobs
        )
    return lines or ["Kein Aufräumen gestartet"]


def _sort_summary(results: list[mail_sort.SortResult]) -> str:
    failed = sum(1 for r in results if not r.ok)
    return (
        f"{len(results)} Konten, {sum(r.moved for r in results)} verschoben, "
        f"{sum(r.asked for r in results)} Fragen, {failed} fehlgeschlagen"
    )


def _summary(result: mail.SyncResult) -> str:
    new = sum(account.new for account in result.accounts)
    return f"{len(result.accounts)} Konten, {new} neue Mails, {len(result.failed)} fehlgeschlagen"


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            logger.info("Mail: %s", _summary(await sync_once(settings)))
        except Exception as exc:  # noqa: BLE001 - failure is reported per account, next run retries
            logger.error(
                "Mail run failed: %s",
                str(exc) if isinstance(exc, mail.MailError) else type(exc).__name__,
            )
        try:
            await push_once(settings)
        except Exception as exc:  # noqa: BLE001 - push must never stop the mail run
            logger.error("Push run failed: %s", type(exc).__name__)
        try:
            logger.info("Mail aufräumen: %s", _cleanup_summary(await cleanup_once(settings)))
        except Exception as exc:  # noqa: BLE001 - reported per account, next run retries
            logger.error("Mail cleanup run failed: %s", type(exc).__name__)
        try:
            logger.info("Mail sortieren: %s", _sort_summary(await sort_once(settings)))
        except Exception as exc:  # noqa: BLE001 - reported per account, next run retries
            logger.error("Mail sort run failed: %s", type(exc).__name__)
        await asyncio.sleep(settings.mail_fetch_interval_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.ingest.mail_cli")
    parser.add_argument(
        "command",
        choices=[
            "sync",
            "sort",
            "run",
            "cleanup",
            "cleanup-start",
            "cleanup-cancel",
            "cleanup-status",
        ],
    )
    parser.add_argument("--account", help="Konto-Schlüssel (cleanup-start, cleanup-cancel)")
    parser.add_argument(
        "--days",
        type=int,
        choices=range(1, mail_backfill.MAX_DAYS + 1),
        metavar="TAGE",
        help=f"Zeitraum in Tagen, höchstens {mail_backfill.MAX_DAYS} (cleanup-start)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    try:
        if args.command == "sync":
            result = asyncio.run(sync_once(settings))
            print(_summary(result))
            for account in result.failed:
                print(f"Fehler in {account.key}: {account.error}")
            return 1 if result.failed else 0
        if args.command == "sort":
            results = asyncio.run(sort_once(settings))
            print(_sort_summary(results))
            for sorted_result in results:
                if not sorted_result.ok:
                    print(f"Fehler in {sorted_result.key}: {sorted_result.error}")
            return 1 if any(not r.ok for r in results) else 0
        if args.command == "cleanup":
            cleanup_results = asyncio.run(cleanup_once(settings))
            print(_cleanup_summary(cleanup_results))
            for cleaned in cleanup_results:
                if not cleaned.ok:
                    print(f"Fehler in {cleaned.key}: {cleaned.error}")
            return 1 if any(not r.ok for r in cleanup_results) else 0
        if args.command in ("cleanup-start", "cleanup-cancel"):
            if not args.account:
                parser.error("--account ist nötig")
            lines = (
                asyncio.run(cleanup_start(settings, args.account, args.days))
                if args.command == "cleanup-start"
                else asyncio.run(cleanup_cancel(args.account))
            )
            print("\n".join(lines))
            return 0
        if args.command == "cleanup-status":
            print("\n".join(asyncio.run(cleanup_status())))
            return 0
        asyncio.run(run_forever(settings))
    except mail.MailError as exc:
        print(f"Fehler: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
