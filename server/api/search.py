"""Public search endpoint for the app (signed requests only, see docs/SIGNATUR.md).

"Frag VANTA": hybrid search over mails, articles, appointments, briefings and entities
(docs/SUCHE.md). Level 2: titles and snippets are decrypted here and only delivered to the
verified device. The user always comes from the verified device, never from the request.
Read only: no change, no outgoing action.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import get_settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing.embeddings import get_embedder
from server.processing.feed import CARD_ID_PATTERN
from server.processing.search import MAX_LIMIT, MAX_QUERY, SNIPPET_LENGTH, search
from server.processing.search_index import MAX_TITLE, SOURCE_TYPES

router = APIRouter(prefix="/v1/search", tags=["public"])

SourceType = Literal["mail", "news", "calendar", "briefing", "entity"]


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    title: str = Field(max_length=MAX_TITLE)
    # Part of the text around the match, with a leading or trailing ellipsis if cut.
    snippet: str = Field(max_length=SNIPPET_LENGTH + 2)
    occurred_at: datetime
    # 0 to 1, relative to the best hit of this search.
    score: float = Field(ge=0, le=1)
    # Detail view: ``GET /v1/feed/cards/{card_id}`` (mail, article, appointment, briefing).
    card_id: str | None = Field(default=None, max_length=100, pattern=CARD_ID_PATTERN)
    # Entities: ``GET /v1/knowledge/entities/{entity_id}``.
    entity_id: UUID | None = None


class SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``keyword``: the embedding model is not available, only the words were compared.
    mode: Literal["hybrid", "keyword"]
    hits: list[SearchHit] = Field(max_length=MAX_LIMIT)


@router.get("", response_model=SearchResponse)
async def search_all(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    q: Annotated[str, Query(min_length=1, max_length=MAX_QUERY)],
    source: Annotated[list[SourceType] | None, Query(max_length=len(SOURCE_TYPES))] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 10,
) -> SearchResponse:
    """Hits of the own data, best first. ``source`` (repeatable) and the period narrow it."""
    if not q.strip():
        return SearchResponse(mode="hybrid", hits=[])
    outcome = await search(
        session,
        encryptor,
        get_embedder(get_settings()),
        user_id=device.user_id,
        query=q,
        sources=list(dict.fromkeys(source)) if source else list(SOURCE_TYPES),
        since=since,
        until=until,
        limit=limit,
    )
    return SearchResponse(
        mode=outcome.mode,
        hits=[
            SearchHit(
                source_type=h.source_type,
                title=h.title,
                snippet=h.snippet,
                occurred_at=h.occurred_at,
                score=min(max(h.score, 0.0), 1.0),
                card_id=h.card_id,
                entity_id=h.entity_id,
            )
            for h in outcome.hits
        ],
    )
