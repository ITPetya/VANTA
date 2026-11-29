"""Server commands for the WHOOP connector (see docs/WHOOP.md).

python -m server.ingest.whoop_cli login   one-time login (prints a URL, asks for the redirect)
python -m server.ingest.whoop_cli sync    one retrieval run, then process the new records
python -m server.ingest.whoop_cli run     scheduled retrieval (loop, interval from .env)
"""

import argparse
import asyncio
import logging
from collections.abc import Callable

import httpx

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import User
from server.db.session import get_session_factory
from server.ingest import whoop
from server.processing.handlers import process_pending
from server.processing.trends import analyse_after_processing

logger = logging.getLogger("vanta.whoop")


async def login(
    settings: Settings,
    *,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
) -> int:
    factory = get_session_factory()
    async with factory() as session:
        if await session.get(User, settings.vanta_user_id) is None:
            out(f"Nutzer {settings.vanta_user_id} existiert nicht.")
            return 1
    state = whoop.new_state()
    out("Diese Adresse im Browser öffnen und bei WHOOP anmelden:\n")
    out(whoop.build_login_url(settings, state))
    out(
        "\nDanach leitet WHOOP auf die Redirect-URI weiter. Die Seite darf einen Fehler "
        "zeigen. Die komplette Adresse aus der Adressleiste (mit code und state) hier einfügen:"
    )
    code = whoop.parse_redirect(ask("> "), state)
    async with httpx.AsyncClient() as client:
        await whoop.complete_login(
            factory, get_encryptor(), settings, client, user_id=settings.vanta_user_id, code=code
        )
    out("Angemeldet. Tokens sind verschlüsselt gespeichert. Weiter mit: whoop_cli sync")
    return 0


async def sync_once(settings: Settings) -> whoop.SyncResult:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with httpx.AsyncClient() as client:
        result = await whoop.sync(
            factory, encryptor, settings, client, user_id=settings.vanta_user_id
        )
    done = await process_pending(factory, encryptor, user_id=settings.vanta_user_id)
    await analyse_after_processing(factory, user_id=settings.vanta_user_id, processed=done)
    return result


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            result = await sync_once(settings)
            logger.info("WHOOP sync: %s new, %s known", result.stored, result.duplicates)
        except Exception as exc:  # noqa: BLE001 - failure is recorded, next run retries
            logger.error("WHOOP sync failed: %s", type(exc).__name__)
        await asyncio.sleep(settings.whoop_sync_interval_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.ingest.whoop_cli")
    parser.add_argument("command", choices=["login", "sync", "run"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    try:
        if args.command == "login":
            return asyncio.run(login(settings))
        if args.command == "sync":
            result = asyncio.run(sync_once(settings))
            print(f"Neu gespeichert: {result.stored}, bereits bekannt: {result.duplicates}")
            return 0
        asyncio.run(run_forever(settings))
    except whoop.WhoopError as exc:
        print(f"Fehler: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
