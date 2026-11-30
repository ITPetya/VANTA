"""Server commands for the interest profile (see docs/INTERESSEN.md).

python -m server.processing.interests_cli once    nightly run now, prints counts
python -m server.processing.interests_cli run     scheduled run (loop, time from .env)
python -m server.processing.interests_cli status  size of the profile (no LLM call)

No public port. Output never contains topics or other content.
"""

import argparse
import asyncio
import logging
from datetime import UTC, datetime, time

from sqlalchemy import select

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import DataSource
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import interests
from server.processing.classify import batch_due

logger = logging.getLogger("vanta.interests")

TICK_SECONDS = 60


async def _last_success(user_id: int) -> datetime | None:
    async with get_session_factory()() as session:
        return await session.scalar(
            select(DataSource.last_success_at).where(
                DataSource.user_id == user_id, DataSource.source_key == interests.SOURCE_KEY
            )
        )


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> interests.RunResult:
        return await interests.run_nightly(factory, encryptor, settings, user_id=user_id)

    results = await for_each_user(user_ids, one, logger, "Interest profile")
    for user_id, result in results.items():
        print(f"Nutzer {user_id}: Profil {interests.describe(result)}")
        if result.unavailable_until is not None:
            print(f"KI nicht verfügbar bis {result.unavailable_until.isoformat()}")


async def status(_settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)
        for user_id in user_ids:
            profile = await interests.load_profile(session, encryptor, user_id=user_id)
            pinned = sum(1 for e in profile.entries if e.state == "pinned")
            muted = sum(1 for e in profile.entries if e.state == "muted")
            when = profile.computed_at.isoformat() if profile.computed_at else "noch nie"
            print(
                f"Nutzer {user_id}: {len(profile.entries)} Themen "
                f"({pinned} festgelegt, {muted} stummgeschaltet), berechnet: {when}"
            )


async def run_forever(settings: Settings) -> None:
    """One run per night. If the model was not reachable for the summary, the run is repeated
    after the pause the model asked for (weights are cheap and do not change meanwhile)."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    run_time = time.fromisoformat(settings.vanta_interest_run_time)
    retry_at: dict[int, datetime] = {}
    while True:
        now = datetime.now(UTC)
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("interest profile: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int, now: datetime = now) -> None:
            waiting = user_id in retry_at and retry_at[user_id] <= now
            last = await _last_success(user_id)
            if not waiting and not batch_due(now, last, [run_time], settings.vanta_timezone):
                return
            result = await interests.run_nightly(factory, encryptor, settings, user_id=user_id)
            logger.info("interest profile: %s", interests.describe(result))
            if result.summary == "unavailable":
                retry_at[user_id] = result.unavailable_until or now.replace(microsecond=0)
            else:
                retry_at.pop(user_id, None)

        await for_each_user(user_ids, tick, logger, "Interest profile")
        await asyncio.sleep(TICK_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.interests_cli")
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
