"""Server commands for the followed topics (see docs/THEMEN.md).

python -m server.processing.topics_cli once    run the follow-up search now, prints counts
python -m server.processing.topics_cli run     scheduled run (loop, interval from .env)
python -m server.processing.topics_cli status  numbers per state (no content)

No public port. Output never contains topics or other content.
"""

import argparse
import asyncio
import logging

from sqlalchemy import func, select

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import FollowedTopic, TopicUpdate
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import topics

logger = logging.getLogger("vanta.topics")


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> topics.RunResult:
        return await topics.run_once(factory, encryptor, settings, user_id=user_id)

    for user_id, result in (await for_each_user(user_ids, one, logger, "Topics")).items():
        print(f"Nutzer {user_id}: Themen {topics.describe(result)}")
        if result.unavailable_until is not None:
            print(f"KI nicht verfügbar bis {result.unavailable_until.isoformat()}")


async def status(_settings: Settings) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for user_id in await all_user_ids(session):
            states = await session.execute(
                select(FollowedTopic.state, func.count())
                .where(FollowedTopic.user_id == user_id)
                .group_by(FollowedTopic.state)
            )
            updates = await session.execute(
                select(TopicUpdate.state, func.count())
                .where(TopicUpdate.user_id == user_id)
                .group_by(TopicUpdate.state)
            )
            t = ", ".join(f"{s}: {n}" for s, n in sorted(states.all())) or "keine"
            u = ", ".join(f"{s}: {n}" for s, n in sorted(updates.all())) or "keine"
            print(f"Nutzer {user_id}: Themen {t}; Prüfungen {u}")


async def run_forever(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    while True:
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("topics: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int) -> None:
            result = await topics.run_once(factory, encryptor, settings, user_id=user_id)
            logger.info("topics: %s", topics.describe(result))

        await for_each_user(user_ids, tick, logger, "Topics")
        await asyncio.sleep(settings.vanta_topics_interval_minutes * 60)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.topics_cli")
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
