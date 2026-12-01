"""Public endpoint for the Siri commands (signed requests only, see docs/SIGNATUR.md and
docs/SIRI.md).

``GET /v1/assistant/{intent}`` gives a short, speakable answer made from existing data, without
an extra AI call. Levels 2 and 3: content is decrypted here and only delivered to the verified
device. The user always comes from the verified device, never from the request. Intent and
parameters have fixed values; unknown query parameters are rejected.
"""

from datetime import UTC, datetime
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import Settings, get_settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing import assistant
from server.processing.assistant import (
    MAX_CARD_LINES,
    MAX_MORE,
    MAX_SPEECH,
    MAX_TOPIC_LENGTH,
    PARAMETERS,
    PROTECTED,
    BriefingChoice,
    DayChoice,
    Intent,
    Target,
)

router = APIRouter(prefix="/v1/assistant", tags=["public"])


class CardOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(max_length=80)
    lines: list[str] = Field(max_length=MAX_CARD_LINES)
    # Page the app opens when the card is tapped.
    target: Target


class AssistantResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent
    generated_at: datetime
    # Spoken answer: whole sentences, times written out, no abbreviations.
    speech: str = Field(min_length=1, max_length=MAX_SPEECH)
    # Longer follow-up answer ("Mehr Details?"), ``None`` if there is none.
    more: str | None = Field(max_length=MAX_MORE)
    card: CardOut
    # Health, mail and deadlines: the app speaks them only on an unlocked device by default.
    protected: bool


def _check_query(request: Request, intent: str) -> None:
    """Only the parameters of this intent may be present (422, no echo of the input)."""
    allowed = PARAMETERS.get(intent, frozenset())
    unknown = [key for key in request.query_params if key not in allowed]
    if unknown:
        raise HTTPException(status_code=422, detail=[{"loc": ["query"], "type": "extra_forbidden"}])


@router.get("/{intent}", response_model=AssistantResponse)
async def get_answer(
    request: Request,
    intent: Annotated[Intent, Path()],
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_settings)],
    kind: Annotated[BriefingChoice, Query()] = "latest",
    day: Annotated[DayChoice, Query()] = "today",
    topic: Annotated[str | None, Query(min_length=1, max_length=MAX_TOPIC_LENGTH)] = None,
) -> AssistantResponse:
    """Answer of one command for the own user. Parameters: ``kind`` (briefing), ``day``
    (timetable), ``topic`` (news); every other parameter gives 422."""
    _check_query(request, intent)
    result = await assistant.answer(
        session,
        encryptor,
        settings,
        user_id=device.user_id,
        intent=intent,
        now=datetime.now(UTC),
        kind=kind,
        day=day,
        topic=topic,
    )
    # Reading only: nothing was written, so nothing is committed.
    return AssistantResponse(
        intent=intent,
        generated_at=datetime.now(UTC),
        speech=result.speech,
        more=result.more,
        card=CardOut(title=result.title, lines=result.lines, target=result.target),
        protected=intent in PROTECTED,
    )


assert set(get_args(Intent)) == set(assistant.INTENTS)  # noqa: S101 - list and type agree
