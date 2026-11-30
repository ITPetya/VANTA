"""Public interest profile endpoints for the app (signed requests only, see docs/SIGNATUR.md).

Level 2: the profile is decrypted here on the server and only delivered to the verified
device. The user always comes from the verified device, never from the request.
"""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing.interests import (
    MAX_SUMMARY_LENGTH,
    MAX_TOPIC_LENGTH,
    ChoiceLimitError,
    delete_choice,
    load_profile,
    normalize_topic,
    set_choice,
)

router = APIRouter(prefix="/v1/interests", tags=["public"])

# Learned topics (at most MAX_TOPICS) plus the topics the user set.
MAX_ENTRIES = 400


class TopicOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(max_length=MAX_TOPIC_LENGTH)
    # Weight as of the last nightly run (0 for a topic that was only set by the user).
    weight: float = Field(ge=0)
    state: Literal["learned", "pinned", "muted"]
    last_signal: date | None
    # Only for pinned and muted topics: needed to remove the setting again.
    choice_id: UUID | None


class ProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(max_length=MAX_SUMMARY_LENGTH)
    computed_at: datetime | None
    half_life_days: int = Field(ge=1, le=365)
    topics: list[TopicOut] = Field(max_length=MAX_ENTRIES)


class TopicRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=MAX_TOPIC_LENGTH)
    state: Literal["pinned", "muted"]


class TopicResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice_id: UUID


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


async def _profile(session: AsyncSession, encryptor: Encryptor, user_id: int) -> ProfileResponse:
    profile = await load_profile(session, encryptor, user_id=user_id)
    return ProfileResponse(
        summary=profile.summary,
        computed_at=profile.computed_at,
        half_life_days=profile.half_life_days,
        topics=[
            TopicOut(
                topic=e.topic,
                weight=e.weight,
                state=e.state,
                last_signal=e.last_signal,
                choice_id=e.choice_id,
            )
            for e in profile.entries
        ],
    )


@router.get("", response_model=ProfileResponse)
async def read_profile(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> ProfileResponse:
    """Own profile: summary, learned topics with weights, topics the user pinned or muted."""
    return await _profile(session, encryptor, device.user_id)


@router.put("/topics", response_model=TopicResponse)
async def put_topic(
    body: TopicRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> TopicResponse:
    """Add a topic (``pinned``) or mute one (``muted``, learned or new). Repeating it changes
    nothing; the other state replaces the first."""
    if not normalize_topic(body.topic):
        raise HTTPException(status_code=422, detail="empty topic")
    try:
        choice_id = await set_choice(
            session, encryptor, user_id=device.user_id, topic=body.topic, state=body.state
        )
    except ChoiceLimitError:
        raise HTTPException(status_code=409, detail="too many topics") from None
    await session.commit()
    return TopicResponse(choice_id=choice_id)


@router.delete("/topics/{choice_id}", response_model=StatusResponse)
async def remove_topic(
    choice_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Remove a setting: a pinned topic disappears (a learned weight stays), a muted topic is
    used again. Foreign and unknown ids both give 404."""
    if not await delete_choice(session, user_id=device.user_id, choice_id=choice_id):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()
