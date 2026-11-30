"""Public briefing endpoint for the app (signed requests only, see docs/SIGNATUR.md).

Level 2 and 3: the briefing is decrypted here on the server (the health part with the level 3
key) and only delivered to the verified device. The user always comes from the verified device,
never from the request. Feedback to single items uses the existing ``POST /v1/feedback``.
"""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing.briefing import (
    MAX_OVERVIEW_LENGTH,
    BriefingSection,
    load_latest,
)

router = APIRouter(prefix="/v1/briefings", tags=["public"])


class BriefingOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    # Local day the briefing is made for.
    day: date
    # "ai": with a short overview, "list": structured list without running text.
    composed_with: Literal["ai", "list"]
    generated_at: datetime
    updated_at: datetime | None
    overview: str | None = Field(max_length=MAX_OVERVIEW_LENGTH)
    sections: list[BriefingSection] = Field(max_length=4)


class LatestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``None`` as long as no briefing exists.
    briefing: BriefingOut | None


@router.get("/latest", response_model=LatestResponse)
async def latest_briefing(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> LatestResponse:
    """Newest own briefing, or ``null``."""
    view = await load_latest(session, encryptor, user_id=device.user_id)
    if view is None:
        return LatestResponse(briefing=None)
    return LatestResponse(
        briefing=BriefingOut(
            id=view.id,
            day=view.day,
            composed_with="ai" if view.composed_with == "ai" else "list",
            generated_at=view.generated_at,
            updated_at=view.updated_at,
            overview=view.overview,
            sections=view.sections,
        )
    )
