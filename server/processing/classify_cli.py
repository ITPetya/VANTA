"""Server commands for the classification of mails and articles (see docs/EINORDNUNG.md).

python -m server.processing.classify_cli once    urgency check and batch now, prints counts
python -m server.processing.classify_cli run     scheduled runs (loop, times from .env)
python -m server.processing.classify_cli status  how many items wait (no LLM call)

No public port. Output never contains content.
"""

import argparse
import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import DataSource
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import classify

logger = logging.getLogger("vanta.classify")

TICK_SECONDS = 60


async def _last_batch_success(user_id: int) -> datetime | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            select(DataSource.last_success_at).where(
                DataSource.user_id == user_id, DataSource.source_key == classify.BATCH_SOURCE_KEY
            )
        )


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> tuple[classify.PassResult, classify.PassResult]:
        quick = await classify.run_quick(factory, encryptor, settings, user_id=user_id)
        full = await classify.run_full(factory, encryptor, settings, user_id=user_id)
        return quick, full

    results = await for_each_user(user_ids, one, logger, "Classification")
    for user_id, (quick, full) in results.items():
        print(f"Nutzer {user_id}: Dringlichkeit {classify.describe(quick)}")
        print(f"Nutzer {user_id}: Stapel {classify.describe(full)}")
        for result in (quick, full):
            if result.unavailable_until is not None:
                print(f"KI nicht verfügbar bis {result.unavailable_until.isoformat()}")


async def status(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)
    for user_id in user_ids:
        waiting = await classify._count_remaining(  # noqa: SLF001 - same package
            factory, encryptor, settings, user_id=user_id, depth="full", since=None
        )
        print(f"Nutzer {user_id}: wartende Einträge für den Stapel: {waiting}")


async def run_forever(settings: Settings) -> None:
    """Urgency check every few minutes, batch after each batch time. After a failure the user
    waits until the model can be reached again (no error loop, no quota burned)."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    times = classify.parse_batch_times(settings.vanta_classify_batch_times)
    urgent_every = timedelta(minutes=settings.vanta_classify_urgent_minutes)
    next_quick: dict[int, datetime] = {}
    wait_until: dict[int, datetime] = {}
    while True:
        now = datetime.now(UTC)
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("classification: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int, now: datetime = now) -> None:
            if wait_until.get(user_id, now) > now:
                return
            if next_quick.get(user_id, now) <= now:
                quick = await classify.run_quick(factory, encryptor, settings, user_id=user_id)
                next_quick[user_id] = now + urgent_every
                logger.info("urgency check: %s", classify.describe(quick))
                if quick.unavailable_until is not None:
                    wait_until[user_id] = quick.unavailable_until
                    return
            last = await _last_batch_success(user_id)
            if classify.batch_due(now, last, times, settings.vanta_timezone):
                full = await classify.run_full(factory, encryptor, settings, user_id=user_id)
                logger.info("batch: %s", classify.describe(full))
                if full.unavailable_until is not None:
                    wait_until[user_id] = full.unavailable_until

        await for_each_user(user_ids, tick, logger, "Classification")
        await asyncio.sleep(TICK_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.classify_cli")
    parser.add_argument("command", choices=["once", "run", "status"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if args.command == "once":
        asyncio.run(once(settings))
    elif args.command == "status":
        asyncio.run(status(settings))
    else:
        asyncio.run(run_forever(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
