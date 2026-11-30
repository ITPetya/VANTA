"""Server commands for the news connector (see docs/NEWS.md).

python -m server.ingest.news_cli sync   one retrieval run of all feeds, then process the entries
python -m server.ingest.news_cli run    scheduled retrieval (loop, interval from .env)
"""

import argparse
import asyncio
import logging

import httpx

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.ingest import news
from server.ingest.source_store import active_user_ids
from server.ingest.user_sources import for_each_user, news_feeds
from server.processing.handlers import process_pending

logger = logging.getLogger("vanta.news")


async def sync_once(settings: Settings) -> news.SyncResult:
    """One run for all users with active feeds; the feeds of all users are summed up."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await active_user_ids(session, kind="rss")
    async with httpx.AsyncClient() as client:

        async def one(user_id: int) -> news.SyncResult:
            async with factory() as session:
                feeds = await news_feeds(session, user_id=user_id)
            result = await news.sync(factory, encryptor, settings, client, feeds, user_id=user_id)
            await process_pending(factory, encryptor, user_id=user_id)
            return result

        results = await for_each_user(user_ids, one, logger, "News")
    return news.SyncResult(
        feeds=[f for r in results.values() for f in r.feeds],
        purged=sum(r.purged for r in results.values()),
    )


def _summary(result: news.SyncResult) -> str:
    new = sum(feed.new for feed in result.feeds)
    return (
        f"{len(result.feeds)} Feeds, {new} neu, {len(result.failed)} fehlgeschlagen, "
        f"{result.purged} alte Artikel gelöscht"
    )


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            logger.info("News: %s", _summary(await sync_once(settings)))
        except Exception as exc:  # noqa: BLE001 - failure is reported per feed, next run retries
            logger.error(
                "News run failed: %s",
                str(exc) if isinstance(exc, news.NewsError) else type(exc).__name__,
            )
        await asyncio.sleep(settings.news_fetch_interval_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.ingest.news_cli")
    parser.add_argument("command", choices=["sync", "run"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    try:
        if args.command == "sync":
            result = asyncio.run(sync_once(settings))
            print(_summary(result))
            for feed in result.failed:
                print(f"Fehler in {feed.key}: {feed.error}")
            return 1 if result.failed else 0
        asyncio.run(run_forever(settings))
    except news.NewsError as exc:
        print(f"Fehler: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
