"""Public endpoints for followed topics (signed requests only, see docs/SIGNATUR.md).

Level 2: names and summaries are decrypted here and only delivered to the verified device. The
user always comes from the verified device, never from the request; a foreign or unknown id
gives 404. Changes only touch the own list of topics, nothing leaves the server.
"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.crypto import Encryptor
from server.db.models import NewsArticle
from server.db.session import get_session
from server.processing import topics
from server.processing.classify import load_analysis
from server.processing.topics import (
    DEFAULT_EXPIRE_DAYS,
    MAX_EXPIRE_DAYS,
    MAX_KEYWORD_LENGTH,
    MAX_KEYWORDS,
    MAX_NAME_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TEXT_LENGTH,
    MAX_TOPICS,
    MIN_EXPIRE_DAYS,
    TopicLimitError,
    TopicState,
    UserState,
)

router = APIRouter(prefix="/v1/topics", tags=["public"])

MAX_HISTORY = 100


class TopicOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str = Field(max_length=MAX_NAME_LENGTH)
    state: TopicState
    origin: str = Field(pattern="^(auto|manual)$")
    keywords: list[str] = Field(max_length=MAX_KEYWORDS)
    # What is known so far.
    summary: str = Field(max_length=MAX_SUMMARY_LENGTH)
    expire_days: int = Field(ge=MIN_EXPIRE_DAYS, le=MAX_EXPIRE_DAYS)
    started_at: datetime
    last_news_at: datetime
    update_count: int = Field(ge=0)


class TopicListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topics: list[TopicOut] = Field(max_length=MAX_TOPICS)


class HistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Card of the article in the feed ("news:<id>").
    card_id: str = Field(pattern=r"^news:[0-9a-f-]{36}$")
    title: str = Field(max_length=500)
    source: str = Field(max_length=100)
    link: str | None = Field(default=None, max_length=2000)
    at: datetime
    text: str = Field(max_length=MAX_TEXT_LENGTH)
    # "Am 03.11. berichtet: ..., jetzt: ..."
    review: str = Field(max_length=600)


class TopicDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: TopicOut
    history: list[HistoryEntry] = Field(max_length=MAX_HISTORY)


class CreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    keywords: list[Annotated[str, Field(min_length=1, max_length=MAX_KEYWORD_LENGTH)]] = Field(
        default_factory=list, max_length=MAX_KEYWORDS
    )
    # "Thema verfolgen" in the detail view: the article the topic comes from. The server takes
    # its keywords and what it reports as the first state of knowledge.
    article_id: UUID | None = None
    expire_days: int = Field(default=DEFAULT_EXPIRE_DAYS, ge=MIN_EXPIRE_DAYS, le=MAX_EXPIRE_DAYS)


class CreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    created: bool


class UpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``active`` confirms a suggestion or starts an ended topic again, ``muted`` keeps following
    # without feed cards and briefing, ``ended`` stops it.
    state: UserState
    expire_days: int | None = Field(default=None, ge=MIN_EXPIRE_DAYS, le=MAX_EXPIRE_DAYS)


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str = Field(default="ok", pattern="^ok$")


def _out(view: topics.TopicView, count: int) -> TopicOut:
    return TopicOut(
        id=view.row.id,
        name=view.body.name,
        state=view.row.state,  # type: ignore[arg-type]
        origin=view.row.origin,
        keywords=view.body.keywords,
        summary=view.body.summary,
        expire_days=view.row.expire_days,
        started_at=view.row.created_at,
        last_news_at=view.row.last_news_at,
        update_count=count,
    )


@router.get("", response_model=TopicListResponse)
async def list_topics(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> TopicListResponse:
    """All own topics: suggestions to confirm, followed, muted, ended and expired ones."""
    views = await topics.load_topics(session, encryptor, user_id=device.user_id)
    counts = await topics.count_updates(
        session, user_id=device.user_id, topic_ids=[v.row.id for v in views]
    )
    return TopicListResponse(topics=[_out(v, counts.get(v.row.id, 0)) for v in views])


@router.post("", response_model=CreateResponse)
async def create_topic(
    body: CreateRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> CreateResponse:
    """Follow a topic. Repeating it changes nothing (the same name exists once)."""
    keywords = list(body.keywords)
    if body.article_id is not None:
        article = await session.get(NewsArticle, (device.user_id, body.article_id))
        if article is None:
            raise HTTPException(status_code=404, detail="not found")
        analysis = await load_analysis(
            session, encryptor, user_id=device.user_id, item_type="news", item_id=article.id
        )
        keywords += topics.analysis_keywords(analysis)
    try:
        topic_id, created = await topics.create_topic(
            session,
            encryptor,
            user_id=device.user_id,
            name=body.name,
            origin="manual",
            now=datetime.now(UTC),
            keywords=keywords,
            article_id=body.article_id,
            expire_days=body.expire_days,
        )
    except ValueError:
        raise HTTPException(status_code=422, detail="empty topic") from None
    except TopicLimitError:
        raise HTTPException(status_code=409, detail="too many topics") from None
    await session.commit()
    return CreateResponse(id=topic_id, created=created)


@router.get("/{topic_id}", response_model=TopicDetailResponse)
async def read_topic(
    topic_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> TopicDetailResponse:
    """One topic with its history: every real new event with the review, newest first."""
    view = await topics.get_topic(session, encryptor, user_id=device.user_id, topic_id=topic_id)
    if view is None:
        raise HTTPException(status_code=404, detail="not found")
    found = await topics.load_follow_ups(
        session,
        encryptor,
        user_id=device.user_id,
        since=datetime(2000, 1, 1, tzinfo=UTC),
        topic_id=topic_id,
        include_muted=True,
        limit=MAX_HISTORY,
    )
    counts = await topics.count_updates(session, user_id=device.user_id, topic_ids=[topic_id])
    return TopicDetailResponse(
        topic=_out(view, counts.get(topic_id, 0)),
        history=[
            HistoryEntry(
                card_id=f"news:{f.article.id}",
                title=f.article.title,
                source=f.article.source_name,
                link=f.article.link,
                at=f.found_at,
                text=f.text,
                review=f.review,
            )
            for f in found
        ],
    )


@router.patch("/{topic_id}", response_model=StatusResponse)
async def update_topic(
    topic_id: UUID,
    body: UpdateRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Confirm (``active``), mute or end a topic, or change the expiry. Repeating it changes
    nothing. A foreign or unknown id gives 404."""
    found = await topics.set_state(
        session,
        user_id=device.user_id,
        topic_id=topic_id,
        state=body.state,
        expire_days=body.expire_days,
        now=datetime.now(UTC),
    )
    if not found:
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()
