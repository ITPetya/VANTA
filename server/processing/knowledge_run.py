"""One run of the knowledge base: read new items, find cross references (docs/WISSENSBASIS.md).

No model call here: the names come from the classification that already ran, the calendar and
the timetable are read by rules. The run is safe to repeat and picks up where it stopped.
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing import knowledge_extract as extract
from server.processing import knowledge_links as links
from server.processing.knowledge import SourceBatch, process_batches

logger = logging.getLogger("vanta.knowledge")

SOURCE_KEY = "knowledge"
# Items per source and round; the rounds repeat until nothing is left (or MAX_ROUNDS).
ROUND_SIZE = 100
MAX_ROUNDS = 20


@dataclass
class RunResult:
    sources: int = 0
    mentions: int = 0
    entities: int = 0
    merged: int = 0
    suggested: int = 0
    links: int = 0
    skipped_level3: int = 0
    error: str | None = None


async def _round(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    tz: ZoneInfo,
) -> list[SourceBatch]:
    return [
        *await extract.mail_batches(session, encryptor, user_id=user_id, limit=ROUND_SIZE),
        *await extract.news_batches(session, encryptor, user_id=user_id, limit=ROUND_SIZE),
        *await extract.calendar_batches(
            session, encryptor, user_id=user_id, now=now, tz=tz, limit=ROUND_SIZE
        ),
        *await extract.untis_batches(
            session, encryptor, user_id=user_id, now=now, tz=tz, limit=ROUND_SIZE
        ),
    ]


async def run_once(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
) -> RunResult:
    """Recognition and links for one user. A failure is reported to the self monitoring with a
    fixed text (never content) and leaves everything unread for the next run."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.vanta_timezone)
    result = RunResult()
    try:
        for _ in range(MAX_ROUNDS):
            async with factory() as session:
                batches = await _round(session, encryptor, user_id=user_id, now=now, tz=tz)
                if not batches:
                    break
                outcome = await process_batches(
                    session, encryptor, user_id=user_id, batches=batches
                )
                await session.commit()
            result.sources += outcome.sources
            result.mentions += outcome.mentions
            result.entities += outcome.entities_created
            result.merged += outcome.merged
            result.suggested += outcome.suggested
            result.skipped_level3 += outcome.skipped_level3
        async with factory() as session:
            facts = await links.load_facts(session, encryptor, user_id=user_id, now=now, tz=tz)
            drafts = links.find_links(facts)
            result.links = await links.store_links(
                session, encryptor, user_id=user_id, drafts=drafts
            )
            await links.prune_links(session, user_id=user_id, today=now.astimezone(tz).date())
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - reported, the next run continues
        result.error = f"knowledge: Lauf fehlgeschlagen ({type(exc).__name__})"
        logger.error("knowledge for user %s failed: %s", user_id, type(exc).__name__)
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        if result.error is None:
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
        else:
            await report_failure(
                session, user_id=user_id, source_key=SOURCE_KEY, error=result.error
            )
        await session.commit()
    return result


def describe(result: RunResult) -> str:
    return json.dumps(
        {
            "sources": result.sources,
            "mentions": result.mentions,
            "entities": result.entities,
            "merged": result.merged,
            "suggested": result.suggested,
            "links": result.links,
            "skipped_level3": result.skipped_level3,
        }
    )
