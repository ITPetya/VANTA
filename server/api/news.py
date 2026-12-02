"""Public news endpoints for the app (signed requests only, see docs/SIGNATUR.md).

Level 1 content (headlines and teasers, no full texts). The user always comes from the
verified device, never from the request.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import Processor, get_processor, get_upload_encryptor
from server.crypto import Encryptor
from server.db.models import NewsArticle, NewsEvent
from server.db.session import get_session
from server.ingest.news_events import NewsEventUpload, store_events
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
            for article, opened, saved in rows.all()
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
