"""Public news endpoints for the app (signed requests only, see docs/SIGNATUR.md).

Level 1 content (headlines and teasers, no full texts). The user always comes from the
verified device, never from the request.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import Processor, get_processor, get_upload_encryptor
from server.crypto import Encryptor
from server.db.models import NewsArticle, NewsEvent
from server.db.session import get_session
from server.ingest.news_events import NewsEventUpload, store_events
from server.ingest.news_shared import SharedLinkRequest, store_shared
from server.ingest.uploads import UploadResponse

router = APIRouter(prefix="/v1/news", tags=["public"])

MAX_LIMIT = 100


class NewsItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    title: str = Field(max_length=500)
    summary: str | None = Field(max_length=2000)
    link: str = Field(max_length=2000)
    published_at: datetime
    source: str = Field(max_length=100)
    section: str | None = Field(max_length=100)
    paywall: bool
    # The user opened the article before (the app can show it as read).
    opened: bool
    # The user saved the article for later reading.
    saved: bool


class NewsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    news: list[NewsItem] = Field(max_length=MAX_LIMIT)


def _has_event(kind: str):  # type: ignore[no-untyped-def]
    return exists().where(
        NewsEvent.user_id == NewsArticle.user_id,
        NewsEvent.article_id == NewsArticle.id,
        NewsEvent.event == kind,
    )


@router.get("", response_model=NewsResponse)
async def list_news(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
) -> NewsResponse:
    """Own articles, newest first. Dismissed articles are left out."""
    rows = await session.execute(
        select(NewsArticle, _has_event("opened"), _has_event("saved"))
        .where(NewsArticle.user_id == device.user_id, ~_has_event("dismissed"))
        .order_by(NewsArticle.published_at.desc(), NewsArticle.id)
        .limit(limit)
    )
    return _response(rows.all())


def _response(rows: Sequence[Any]) -> NewsResponse:
    return NewsResponse(
        news=[
            NewsItem(
                id=article.id,
                title=article.title,
                summary=article.summary,
                link=article.link,
                published_at=article.published_at,
                source=article.source_name,
                section=article.section,
                paywall=article.paywall,
                opened=opened,
                saved=saved,
            )
            for article, opened, saved in rows
        ]
    )


@router.post("/events", response_model=UploadResponse)
async def upload_news_events(
    body: NewsEventUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> UploadResponse:
    """Interactions (batch, at most 500). Repeated IDs change nothing."""
    ids = await store_events(session, encryptor, user_id=device.user_id, entries=body.entries)
    await session.commit()
    background.add_task(processor, device.user_id)
    return UploadResponse(accepted_ids=ids)


class SharedLinkResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted_id: UUID


@router.post("/shared", response_model=SharedLinkResponse)
async def share_link(
    body: SharedLinkRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> SharedLinkResponse:
    """A link the user shared to VANTA from another app (https only). Creates the article or
    links the existing one and counts as a strong interest signal. Repeating the ID changes
    nothing."""
    accepted = await store_shared(session, encryptor, user_id=device.user_id, entry=body)
    await session.commit()
    background.add_task(processor, device.user_id)
    return SharedLinkResponse(accepted_id=accepted)


@router.get("/shared", response_model=NewsResponse)
async def list_shared(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
) -> NewsResponse:
    """Own shared links, the most recently shared first (each article once)."""
    shared_at = (
        select(NewsEvent.article_id, func.max(NewsEvent.event_date).label("at"))
        .where(NewsEvent.user_id == device.user_id, NewsEvent.event == "forwarded")
        .group_by(NewsEvent.article_id)
        .subquery()
    )
    rows = await session.execute(
        select(NewsArticle, _has_event("opened"), _has_event("saved"))
        .join(shared_at, shared_at.c.article_id == NewsArticle.id)
        .where(NewsArticle.user_id == device.user_id)
        .order_by(shared_at.c.at.desc(), NewsArticle.id)
        .limit(limit)
    )
    return _response(rows.all())
