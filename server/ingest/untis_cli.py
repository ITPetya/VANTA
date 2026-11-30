"""Server commands for the Untis connector (see docs/UNTIS.md).

python -m server.ingest.untis_cli sync   one retrieval, then process the answer
python -m server.ingest.untis_cli run    scheduled retrieval (loop, intervals from .env)
"""

import argparse
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.ingest import untis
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


async def sync_once(settings: Settings) -> untis.SyncResult:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with httpx.AsyncClient(follow_redirects=False) as http:
        result = await untis.sync(
            factory, encryptor, settings, http, user_id=settings.vanta_user_id
        )
    await process_pending(factory, encryptor, user_id=settings.vanta_user_id)
    return result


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
