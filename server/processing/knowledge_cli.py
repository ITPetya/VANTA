"""Server commands for the knowledge base (see docs/WISSENSBASIS.md).

python -m server.processing.knowledge_cli once    run now, prints counts
python -m server.processing.knowledge_cli run     scheduled run (loop, interval from .env)
python -m server.processing.knowledge_cli status  sizes (no names)

No public port. Output never contains names or other content.
"""

import argparse
import asyncio
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import KgEntity, KgLink, KgMention, KgSuggestion
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import knowledge_run as run

logger = logging.getLogger("vanta.knowledge")


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> run.RunResult:
        return await run.run_once(factory, encryptor, settings, user_id=user_id)

    for user_id, result in (await for_each_user(user_ids, one, logger, "Knowledge")).items():
        print(f"Nutzer {user_id}: Wissensbasis {run.describe(result)}")
        if result.error:
            print(result.error)


async def _count(session: AsyncSession, model: Any, user_id: int) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(model).where(model.user_id == user_id)
        )
        or 0
    )


async def status(_settings: Settings) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for user_id in await all_user_ids(session):
            counts = {
                label: await _count(session, model, user_id)
                for label, model in (
                    ("Entitäten", KgEntity),
                    ("Erwähnungen", KgMention),
                    ("Verknüpfungen", KgLink),
                )
            }
            open_suggestions = await session.scalar(
                select(func.count())
                .select_from(KgSuggestion)
                .where(KgSuggestion.user_id == user_id, KgSuggestion.state == "open")
            )
            print(
                f"Nutzer {user_id}: {counts['Entitäten']} Entitäten, "
                f"{counts['Erwähnungen']} Erwähnungen, {counts['Verknüpfungen']} Verknüpfungen, "
                f"{open_suggestions} offene Vorschläge"
            )


async def run_forever(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    while True:
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("knowledge: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int) -> None:
            result = await run.run_once(factory, encryptor, settings, user_id=user_id)
            logger.info("knowledge: %s", run.describe(result))

        await for_each_user(user_ids, tick, logger, "Knowledge")
        await asyncio.sleep(settings.vanta_knowledge_interval_minutes * 60)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.knowledge_cli")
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
