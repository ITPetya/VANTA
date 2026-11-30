"""Public newsfeed endpoints for the app (signed requests only, see docs/SIGNATUR.md).

The server picks and sorts the cards, the app only renders them. Level 3: findings of the
trend logic are decrypted here and only delivered to the verified device. The user always
comes from the verified device, never from the request.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import Processor, get_processor, get_upload_encryptor
from server.config import get_settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.ingest.news_events import MAX_EVENT_AGE, NewsEventEntry, store_events
from server.ingest.uploads import (
    FEEDBACK_SOURCE,
    MAX_BATCH_SIZE,
    FeedbackEntry,
    UploadResponse,
    _check_time,
    store_upload,
)
from server.processing.feed import (
    CARD_ID_PATTERN,
    MAX_CARDS,
    CardKind,
    FeedCard,
    build_feed,
    cursor_valid,
)
from server.processing.feed_detail import CardDetail, build_detail

router = APIRouter(prefix="/v1/feed", tags=["public"])

FeedEventKind = Literal["seen", "opened", "dismissed", "useful", "not_useful"]
# The feed events use the feedback pipeline (reaction ``delivered`` is "seen").
_FEEDBACK_EVENT = {
    "seen": "delivered",
    "opened": "opened",
    "dismissed": "dismissed",
    "useful": "useful",
    "not_useful": "not_useful",
}
_NEWS_EVENT = {"seen": "shown", "opened": "opened", "dismissed": "dismissed"}


class FeedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cards: list[FeedCard] = Field(max_length=MAX_CARDS)
    # Start of the covered window: pass it as ``cursor`` for older entries. ``None`` at the end.
    next_cursor: datetime | None
    # Kinds whose source failed (their cards are missing, not "nothing to say").
    unavailable: list[CardKind] = Field(max_length=5)


class FeedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ID assigned by the app, makes a repeated upload harmless.
    id: UUID
    card_id: str = Field(min_length=1, max_length=100, pattern=CARD_ID_PATTERN)
    event: FeedEventKind
    event_date: datetime

    @field_validator("event_date")
    @classmethod
    def _check_date(cls, value: datetime) -> datetime:
        # Time zone and range as for every upload; at most a year back, because the same
        # event may also become a news event (see ``NewsEventEntry``).
        checked = _check_time(value)
        if checked < datetime.now(UTC) - MAX_EVENT_AGE:
            raise ValueError("timestamp out of range")
        return checked


class FeedEventUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[FeedEvent] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


@router.get("", response_model=FeedResponse)
async def get_feed(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    cursor: Annotated[datetime | None, Query()] = None,
) -> FeedResponse:
    """Own feed, selected and sorted. ``cursor`` (from ``next_cursor``) gives older entries."""
    now = datetime.now(UTC)
    if cursor is not None and not cursor_valid(cursor, now):
        raise HTTPException(status_code=422, detail=[{"loc": ["query", "cursor"], "type": "range"}])
    page = await build_feed(
        session, encryptor, get_settings(), user_id=device.user_id, now=now, cursor=cursor
    )
    return FeedResponse(
        cards=page.cards, next_cursor=page.next_cursor, unavailable=page.unavailable
    )


@router.get("/cards/{card_id}", response_model=CardDetail)
async def get_card(
    card_id: Annotated[str, Path(min_length=1, max_length=100, pattern=CARD_ID_PATTERN)],
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> CardDetail:
    """Details of one card of the own feed. Other users' items and unknown ones give 404; a
    malformed id is rejected (422) before anything is read."""
    detail = await build_detail(
        session, encryptor, get_settings(), user_id=device.user_id, card_id=card_id
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="not found")
    return detail


@router.post("/events", response_model=UploadResponse)
async def upload_feed_events(
    body: FeedEventUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> UploadResponse:
    """Reactions to cards (batch). They land in the feedback and, for articles, the news
    events, so the interest profile learns from them. Repeated IDs change nothing."""
    ids = await store_upload(
        session,
        encryptor,
        user_id=device.user_id,
        source_key=FEEDBACK_SOURCE,
        entries=[
            FeedbackEntry(
                id=e.id,
                notification_id=e.card_id,
                event=_FEEDBACK_EVENT[e.event],
                event_date=e.event_date,
            )
            for e in body.entries
        ],
    )
    news = [
        NewsEventEntry(
            id=e.id,
            article_id=UUID(e.card_id.partition(":")[2]),
            event=_NEWS_EVENT[e.event],
            event_date=e.event_date,
        )
        for e in body.entries
        if e.card_id.startswith("news:") and e.event in _NEWS_EVENT
    ]
    if news:
        await store_events(session, encryptor, user_id=device.user_id, entries=news)
    await session.commit()
    background.add_task(processor, device.user_id)
    return UploadResponse(accepted_ids=ids)
