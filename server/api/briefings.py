"""Public briefing endpoint for the app (signed requests only, see docs/SIGNATUR.md).

Level 2 and 3: the briefing is decrypted here on the server (the health part with the level 3
key) and only delivered to the verified device. The user always comes from the verified device,
never from the request. Feedback to single items uses the existing ``POST /v1/feedback``.
"""

from datetime import UTC, date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import Settings, get_settings
from server.crypto import Encryptor
from server.db.models import BriefingSchedule
from server.db.session import get_session
from server.processing.briefing import (
    KINDS,
    MAX_OVERVIEW_LENGTH,
    MAX_SECTIONS,
    BriefingSection,
    BriefingView,
    Kind,
    load_archive,
    load_latest,
    load_schedule,
    planned_windows,
)

router = APIRouter(prefix="/v1/briefings", tags=["public"])


class BriefingOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    # "morning", "break" or "evening".
    kind: Kind
    # Local day the briefing is made for.
    day: date
    # "ai": with a short overview, "list": structured list without running text.
    composed_with: Literal["ai", "list"]
    generated_at: datetime
    updated_at: datetime | None
    overview: str | None = Field(max_length=MAX_OVERVIEW_LENGTH)
    sections: list[BriefingSection] = Field(max_length=MAX_SECTIONS + 1)


class LatestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``None`` as long as no briefing exists.
    briefing: BriefingOut | None


class ArchiveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    briefings: list[BriefingOut] = Field(max_length=60)


class WindowOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Kind
    # Local times "HH:MM"; ``cutoff`` is ``None`` for the morning briefing.
    window: str = Field(pattern=r"^\d{2}:\d{2}$")
    cutoff: str | None = Field(pattern=r"^\d{2}:\d{2}$")
    # The briefing exists or will be made: the app announces only these windows.
    has_content: bool


class ScheduleResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: date
    windows: list[WindowOut] = Field(max_length=len(KINDS))


class ScheduleIn(BaseModel):
    """Own times of the user for one kind. Both ``None`` takes the own values back."""

    model_config = ConfigDict(extra="forbid")

    kind: Kind
    window: str | None = Field(pattern=r"^\d{2}:\d{2}$")
    cutoff: str | None = Field(pattern=r"^\d{2}:\d{2}$")

    @field_validator("window", "cutoff")
    @classmethod
    def _real_time(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                time.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("not a time of day") from exc
        return value


def _factory(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Own sessions for the dry run of the selection, on the connection pool of the request."""
    return async_sessionmaker(session.bind, expire_on_commit=False)


def _out(view: BriefingView) -> BriefingOut:
    return BriefingOut(
        id=view.id,
        kind=view.kind,
        day=view.day,
        composed_with="ai" if view.composed_with == "ai" else "list",
        generated_at=view.generated_at,
        updated_at=view.updated_at,
        overview=view.overview,
        sections=view.sections,
    )


@router.get("/latest", response_model=LatestResponse)
async def latest_briefing(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_settings)],
    kind: Annotated[Kind | None, Query()] = None,
) -> LatestResponse:
    """Current own briefing (or the newest of ``kind``), or ``null``."""
    view = await load_latest(
        session, encryptor, user_id=device.user_id, kind=kind, settings=settings
    )
    return LatestResponse(briefing=_out(view) if view else None)


@router.get("/archive", response_model=ArchiveResponse)
async def archive(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    kind: Annotated[Kind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=30)] = 14,
) -> ArchiveResponse:
    """Recent own briefings, newest first, optionally of one kind."""
    views = await load_archive(session, encryptor, user_id=device.user_id, kind=kind, limit=limit)
    return ArchiveResponse(briefings=[_out(v) for v in views])


@router.get("/schedule", response_model=ScheduleResponse)
async def schedule(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ScheduleResponse:
    """The windows of today with the times (settings, own values win) and ``has_content``."""
    day, windows = await planned_windows(
        _factory(session), encryptor, settings, user_id=device.user_id, now=datetime.now(UTC)
    )
    return ScheduleResponse(
        day=day,
        windows=[
            WindowOut(kind=w.kind, window=w.window, cutoff=w.cutoff, has_content=w.has_content)
            for w in windows
        ],
    )


@router.put("/schedule", response_model=ScheduleResponse)
async def set_schedule(
    body: ScheduleIn,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ScheduleResponse:
    """Own times for one kind (idempotent). The cut-off must be before the window; the
    morning briefing has no cut-off."""
    user_id = device.user_id
    if body.kind == "morning" and body.cutoff is not None:
        raise HTTPException(status_code=422, detail="the morning briefing has no cut-off")
    if body.window is None and body.cutoff is None:
        await session.execute(
            delete(BriefingSchedule).where(
                BriefingSchedule.user_id == user_id, BriefingSchedule.kind == body.kind
            )
        )
    else:
        current = await load_schedule(session, settings, user_id=user_id, kind=body.kind)
        window = body.window or current.window
        cutoff = body.cutoff or current.cutoff
        if cutoff is not None and cutoff >= window:
            raise HTTPException(status_code=422, detail="the cut-off must be before the window")
        values = {
            "window_time": body.window,
            "cutoff_time": body.cutoff,
            "updated_at": datetime.now(UTC),
        }
        await session.execute(
            insert(BriefingSchedule)
            .values(user_id=user_id, kind=body.kind, **values)
            .on_conflict_do_update(index_elements=["user_id", "kind"], set_=values)
        )
    await session.commit()
    day, windows = await planned_windows(
        _factory(session), encryptor, settings, user_id=user_id, now=datetime.now(UTC)
    )
    return ScheduleResponse(
        day=day,
        windows=[
            WindowOut(kind=w.kind, window=w.window, cutoff=w.cutoff, has_content=w.has_content)
            for w in windows
        ],
    )
