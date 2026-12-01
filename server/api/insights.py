"""Public insight endpoints for the app (signed requests only, see docs/SIGNATUR.md).

Level 3: findings are decrypted here on the server and only delivered to the verified device.
The user always comes from the verified device, never from the request.
"""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.crypto import Encryptor
from server.db.models import Insight
from server.db.session import get_session
from server.processing.trends import read_text

router = APIRouter(prefix="/v1/insights", tags=["public"])

MAX_LIMIT = 100
MAX_SEEN_IDS = 100


class InsightItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: Literal["spike", "streak", "trend", "sensor_missing", "context"]
    metric: str = Field(max_length=50)
    origin: str = Field(max_length=100)
    period_start: date
    period_end: date
    severity: int = Field(ge=1, le=3)
    text: str = Field(max_length=500)
    created_at: datetime
    status: Literal["new", "seen"]
    # Only sensor findings: set when values arrived again.
    resolved_at: datetime | None


class InsightsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    insights: list[InsightItem] = Field(max_length=MAX_LIMIT)


class SeenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[UUID] = Field(min_length=1, max_length=MAX_SEEN_IDS)


class SeenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # IDs the server knows for this user (acknowledged now or before).
    seen_ids: list[UUID] = Field(max_length=MAX_SEEN_IDS)


@router.get("", response_model=InsightsResponse)
async def list_insights(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    status: Annotated[Literal["new", "seen"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
) -> InsightsResponse:
    """Own findings, newest first, optionally only new or only seen ones."""
    query = select(Insight).where(Insight.user_id == device.user_id)
    if status is not None:
        query = query.where(Insight.status == status)
    rows = await session.scalars(query.order_by(Insight.created_at.desc(), Insight.id).limit(limit))
    return InsightsResponse(
        insights=[
            InsightItem(
                id=row.id,
                kind=row.kind,
                metric=row.metric,
                origin=row.origin,
                period_start=row.period_start,
                period_end=row.period_end,
                severity=row.severity,
                text=read_text(encryptor, device.user_id, row.content),
                created_at=row.created_at,
                status=row.status,
                resolved_at=row.resolved_at,
            )
            for row in rows
        ]
    )


@router.post("/seen", response_model=SeenResponse)
async def mark_seen(
    body: SeenRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SeenResponse:
    """Acknowledge findings. Repeating the request changes nothing; foreign IDs are ignored."""
    ids = set(body.ids)
    await session.execute(
        update(Insight)
        .where(Insight.user_id == device.user_id, Insight.id.in_(ids), Insight.status == "new")
        .values(status="seen", seen_at=func.now())
    )
    known = await session.scalars(
        select(Insight.id).where(Insight.user_id == device.user_id, Insight.id.in_(ids))
    )
    seen_ids = list(known)
    await session.commit()
    return SeenResponse(seen_ids=seen_ids)
