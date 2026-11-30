"""Server commands for the mail connector (see docs/MAIL.md).

python -m server.ingest.mail_cli sync   one retrieval run of all accounts, then process the mails
python -m server.ingest.mail_cli sort   one sorting run (advertising to the VANTA folder, docs/MAIL-SORTIEREN.md)
python -m server.ingest.mail_cli run    scheduled retrieval, then sorting (loop for all users, interval from .env)
"""

import argparse
import asyncio
import logging

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.ingest import mail
from server.ingest.source_store import active_user_ids
from server.ingest.user_sources import for_each_user, mail_accounts
from server.processing import mail_sort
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
            logger.info("Mail sortieren: %s", _sort_summary(await sort_once(settings)))
        except Exception as exc:  # noqa: BLE001 - reported per account, next run retries
            logger.error("Mail sort run failed: %s", type(exc).__name__)
        await asyncio.sleep(settings.mail_fetch_interval_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.ingest.mail_cli")
    parser.add_argument("command", choices=["sync", "sort", "run"])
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
        asyncio.run(run_forever(settings))
    except mail.MailError as exc:
        print(f"Fehler: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
