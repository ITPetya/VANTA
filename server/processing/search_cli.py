"""Server commands for the semantic search index (see docs/SUCHE.md).

python -m server.processing.search_cli once    index now, prints counts
python -m server.processing.search_cli run     scheduled run (loop, interval from .env)
python -m server.processing.search_cli status  sizes per source (no content)

No public port. Output never contains content.
"""

import argparse
import asyncio
import logging

from sqlalchemy import func, select

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import SearchChunk
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import search_index as index

logger = logging.getLogger("vanta.search")


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> index.RunResult:
        return await index.run_once(factory, encryptor, settings, user_id=user_id)

    for user_id, result in (await for_each_user(user_ids, one, logger, "Search")).items():
        print(f"Nutzer {user_id}: Suchindex {index.describe(result)}")
        if result.error:
            print(result.error)


async def status(_settings: Settings) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for user_id in await all_user_ids(session):
            rows = await session.execute(
                select(SearchChunk.source_type, func.count())
                .where(SearchChunk.user_id == user_id)
                .group_by(SearchChunk.source_type)
            )
            counts = ", ".join(f"{t}: {n}" for t, n in sorted(rows.all())) or "leer"
            print(f"Nutzer {user_id}: Suchindex {counts}")


async def run_forever(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    while True:
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("search: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int) -> None:
            result = await index.run_once(factory, encryptor, settings, user_id=user_id)
            logger.info("search: %s", index.describe(result))

        await for_each_user(user_ids, tick, logger, "Search")
        await asyncio.sleep(settings.vanta_search_interval_minutes * 60)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.search_cli")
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
