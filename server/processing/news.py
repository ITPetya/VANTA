"""News raw entries to articles, app events to interaction rows.

Idempotent (``ON CONFLICT DO NOTHING``): a repeated run changes nothing. The article ID is
derived from the identity of the article, so a repeated run produces the same ID.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import NewsArticle, NewsEvent, RawItem
from server.ingest.news import (
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    NewsError,
    RawEntry,
    clean_text,
    entry_key,
    is_http_link,
    parse_time,
)
from server.ingest.news_events import NewsEventEntry

# Articles dated further in the future than this are treated as "now" (broken feed clocks).
MAX_FUTURE = timedelta(days=1)
_ARTICLE_NAMESPACE = uuid.UUID("6f1b6f36-5c1e-4f55-9a52-3d1a7a0c2b11")


def article_id(user_id: int, link_key: bytes) -> uuid.UUID:
    """Stable ID of an article of this user."""
    return uuid.uuid5(_ARTICLE_NAMESPACE, f"{user_id}|{link_key.hex()}")


async def _load(
    session: AsyncSession, encryptor: Encryptor, user_id: int, raw_id: int
) -> tuple[RawItem, bytes]:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_id} not found")
    return raw, encryptor.decrypt(user_id, raw.sensitivity, raw.payload)


async def handle_news(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw, plain = await _load(session, encryptor, user_id, raw_item_id)
    data: dict[str, Any] = json.loads(plain)
    entry = RawEntry(
        guid=data.get("guid"),
        title=data["title"],
        description=data.get("description"),
        link=data.get("link"),
        published=data.get("published"),
        categories=tuple(data.get("categories", ())),
    )
    key = entry_key(entry)
    if key is None or not entry.link or not is_http_link(entry.link):
        # Ingest only stores entries with a web link; anything else is a defect.
        raise NewsError("entry without usable link")
    title = clean_text(entry.title, MAX_TITLE_LENGTH)
    if not title:
        raise NewsError("entry without title")
    summary = clean_text(entry.description, MAX_SUMMARY_LENGTH) if entry.description else ""
    fetched_at = datetime.fromisoformat(data["fetched_at"])
    published = parse_time(entry.published) or fetched_at
    if published > fetched_at + MAX_FUTURE:
        published = fetched_at
    section = data.get("section")
    await session.execute(
        insert(NewsArticle)
        .values(
            user_id=user_id,
            id=article_id(user_id, key),
            link_key=key,
            feed_key=data["feed_key"],
            source_name=data["source_name"],
            section=section,
            title=title,
            summary=summary or None,
            link=entry.link,
            published_at=published.astimezone(UTC),
            paywall=bool(data.get("paywall", False)),
            raw_item_id=raw.id,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "link_key"])
    )


async def handle_news_event(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw, plain = await _load(session, encryptor, user_id, raw_item_id)
    entry = NewsEventEntry.model_validate_json(plain)
    await session.execute(
        insert(NewsEvent)
        .values(
            user_id=user_id,
            id=entry.id,
            article_id=entry.article_id,
            event=entry.event,
            event_date=entry.event_date,
            dwell_seconds=entry.dwell_seconds,
            scroll_percent=entry.scroll_percent,
            finished=entry.finished,
            word_count=entry.word_count,
            raw_item_id=raw.id,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "id"])
    )
