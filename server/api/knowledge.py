"""Public knowledge base endpoints for the app (signed requests only, docs/SIGNATUR.md).

"What does VANTA know about X": entities with mentions and cross references, plus the
decisions of the user (separate a spelling, merge or reject a suggestion, mute, delete).
Level 2: names are decrypted here and only delivered to the verified device. The user always
comes from the verified device; foreign and unknown ids both give 404.
"""

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import get_settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing import knowledge, knowledge_read
from server.processing.knowledge import MAX_CONTEXT, MAX_NAME

router = APIRouter(prefix="/v1/knowledge", tags=["public"])

Kind = Literal["person", "place", "organization", "topic", "event"]
Name = Annotated[str, Field(max_length=MAX_NAME)]


class EntityOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: Kind
    name: Name
    state: Literal["active", "muted"]
    mentions: int = Field(ge=0)
    last_seen_at: datetime
    weight: float = Field(ge=0)


class EntityListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entities: list[EntityOut] = Field(max_length=100)


class MentionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: Literal["mail", "news", "calendar", "untis"]
    relation: str = Field(max_length=16)
    seen_at: datetime
    surface: Name
    context: str = Field(max_length=MAX_CONTEXT)


class LinkOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    rule: str = Field(max_length=24)
    reason: str = Field(max_length=700)
    expires_on: date


class RelatedOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: Kind
    name: Name
    shared: int = Field(ge=1)


class SuggestionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    score: float = Field(ge=0, le=1)
    first: EntityOut
    second: EntityOut


class EntityDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity: EntityOut
    aliases: list[Name] = Field(max_length=knowledge.MAX_ALIASES)
    emails: list[str] = Field(max_length=knowledge.MAX_EMAILS)
    day: date | None
    mentions: list[MentionOut] = Field(max_length=knowledge_read.MAX_MENTIONS)
    links: list[LinkOut] = Field(max_length=100)
    related: list[RelatedOut] = Field(max_length=knowledge_read.MAX_RELATED)
    suggestions: list[SuggestionOut] = Field(max_length=50)


class SuggestionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suggestions: list[SuggestionOut] = Field(max_length=50)


class StateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["active", "muted"]


class SeparateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A spelling or an address that is listed for the entity.
    spelling: str = Field(min_length=1, max_length=MAX_NAME)


class SeparateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: UUID


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["merge", "reject"]


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


def _entity(s: knowledge_read.EntitySummary) -> EntityOut:
    return EntityOut(
        id=s.id,
        kind=s.kind,
        name=s.name,
        state="muted" if s.state == "muted" else "active",
        mentions=s.mentions,
        last_seen_at=s.last_seen_at,
        weight=s.weight,
    )


def _suggestion(s: knowledge_read.SuggestionInfo) -> SuggestionOut:
    return SuggestionOut(id=s.id, score=s.score, first=_entity(s.first), second=_entity(s.second))


def _half_life() -> float:
    return float(get_settings().vanta_knowledge_half_life_days)


@router.get("/entities", response_model=EntityListResponse)
async def list_entities(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    q: Annotated[str, Query(max_length=100)] = "",
    kind: Kind | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> EntityListResponse:
    """Own entities, heaviest first. ``q`` searches names, spellings and addresses."""
    found = await knowledge_read.list_entities(
        session,
        encryptor,
        user_id=device.user_id,
        now=datetime.now(UTC),
        half_life_days=_half_life(),
        query=q,
        kind=kind,
        limit=limit,
    )
    return EntityListResponse(entities=[_entity(s) for s in found])


@router.get("/entities/{entity_id}", response_model=EntityDetailResponse)
async def read_entity(
    entity_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> EntityDetailResponse:
    """What VANTA knows about one entity: spellings, mentions, cross references (with the
    reason), related entities and open merge suggestions."""
    detail = await knowledge_read.describe_entity(
        session,
        encryptor,
        user_id=device.user_id,
        entity_id=entity_id,
        now=datetime.now(UTC),
        half_life_days=_half_life(),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="not found")
    return EntityDetailResponse(
        entity=_entity(detail.summary),
        aliases=detail.aliases,
        emails=detail.emails,
        day=detail.day,
        mentions=[
            MentionOut(
                source_type=m.source_type,
                relation=m.relation,
                seen_at=m.seen_at,
                surface=m.surface,
                context=m.context,
            )
            for m in detail.mentions
        ],
        links=[
            LinkOut(id=x.id, rule=x.rule, reason=x.reason, expires_on=x.expires_on)
            for x in detail.links
        ],
        related=[
            RelatedOut(id=r.id, kind=r.kind, name=r.name, shared=r.shared) for r in detail.related
        ],
        suggestions=[_suggestion(s) for s in detail.suggestions],
    )


@router.post("/entities/{entity_id}/state", response_model=StatusResponse)
async def set_state(
    entity_id: UUID,
    body: StateRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Mute an entity (kept, but never used for cross references; its links go away) or use
    it again. Repeating it changes nothing."""
    if not await knowledge.set_state(
        session, user_id=device.user_id, entity_id=entity_id, state=body.state
    ):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.delete("/entities/{entity_id}", response_model=StatusResponse)
async def delete_entity(
    entity_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Delete an entity with all mentions and links. It is not recognized again."""
    if not await knowledge.delete_entity(session, user_id=device.user_id, entity_id=entity_id):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.post("/entities/{entity_id}/separate", response_model=SeparateResponse)
async def separate_entity(
    entity_id: UUID,
    body: SeparateRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> SeparateResponse:
    """Undo a merge: a spelling or address becomes an entity of its own, with the mentions
    written that way. The two are never merged again."""
    try:
        new_id = await knowledge.separate(
            session, encryptor, user_id=device.user_id, entity_id=entity_id, spelling=body.spelling
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="not found") from None
    except knowledge.SeparationError:
        raise HTTPException(status_code=409, detail="cannot separate") from None
    await session.commit()
    return SeparateResponse(entity_id=new_id)


@router.get("/suggestions", response_model=SuggestionListResponse)
async def list_suggestions(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> SuggestionListResponse:
    """Uncertain merges the user decides on."""
    found = await knowledge_read.list_suggestions(
        session,
        encryptor,
        user_id=device.user_id,
        now=datetime.now(UTC),
        half_life_days=_half_life(),
    )
    return SuggestionListResponse(suggestions=[_suggestion(s) for s in found])


@router.post("/suggestions/{suggestion_id}", response_model=StatusResponse)
async def decide_suggestion(
    suggestion_id: UUID,
    body: DecisionRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> StatusResponse:
    """Merge the two entities, or reject the suggestion for good. Decided or unknown: 404."""
    if not await knowledge.decide_suggestion(
        session,
        encryptor,
        user_id=device.user_id,
        suggestion_id=suggestion_id,
        merge=body.decision == "merge",
    ):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()
