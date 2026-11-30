"""Server commands for the Untis connector (see docs/UNTIS.md).

python -m server.ingest.untis_cli sync   one retrieval, then process the answer
python -m server.ingest.untis_cli run    scheduled retrieval (loop, intervals from .env)
"""

import argparse
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.ingest import untis
from server.ingest.source_store import active_user_ids
from server.ingest.user_sources import for_each_user, untis_source
from server.processing.handlers import process_pending

logger = logging.getLogger("vanta.untis")


def next_delay(settings: Settings, now: datetime) -> int:
    """Seconds until the next run: short on school days within the school hours, else long."""
    local = now.astimezone(ZoneInfo(settings.vanta_timezone))
    school_time = (
        local.weekday() < 5
        and settings.untis_school_start_hour <= local.hour < settings.untis_school_end_hour
    )
    if school_time:
        return settings.untis_school_interval_seconds
    return settings.untis_idle_interval_seconds


@dataclass(frozen=True)
class RunResult:
    ok: bool
    error: str | None = None


async def sync_once(settings: Settings) -> RunResult:
    """One run for all users with an active Untis source. Ok only if every user worked."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="untis")
    async with httpx.AsyncClient(follow_redirects=False) as http:

        async def one(user_id: int) -> untis.SyncResult:
            async with factory() as session:
                found = await untis_source(session, encryptor, user_id=user_id)
            if found is None:
                return untis.SyncResult(ok=True, stored=False)
            source, password = found
            result = await untis.sync(
                factory,
                encryptor,
                settings,
                http,
                user_id=user_id,
                source=source,
                password=password,
            )
            await process_pending(factory, encryptor, user_id=user_id)
            return result

        results = await for_each_user(user_ids, one, logger, "Untis")
    errors = [r.error or "Fehler" for r in results.values() if not r.ok]
    failed_users = len(user_ids) - len(results)
    if failed_users:
        errors.append(f"{failed_users} Nutzer nicht verarbeitet")
    return RunResult(ok=not errors, error="; ".join(errors) or None)


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            result = await sync_once(settings)
            logger.info("Untis: %s", "ok" if result.ok else f"Fehler: {result.error}")
        except Exception as exc:  # noqa: BLE001 - reported by the run itself, next run retries
            logger.error("Untis run failed: %s", type(exc).__name__)
        await asyncio.sleep(next_delay(settings, datetime.now(ZoneInfo("UTC"))))


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.ingest.untis_cli")
    parser.add_argument("command", choices=["sync", "run"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if args.command == "sync":
        result = asyncio.run(sync_once(settings))
        print("Untis: ok" if result.ok else f"Fehler: {result.error}")
        return 0 if result.ok else 1
    asyncio.run(run_forever(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
