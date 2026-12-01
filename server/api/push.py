"""Public endpoints for the push setup (signed requests only, see docs/SIGNATUR.md, docs/PUSH.md).

The user always comes from the verified device. The read-only token is shown here so the app
can display it and build the QR code; it only allows reading topics of the ntfy server.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.config import get_settings
from server.db.session import get_session
from server.delivery import push

router = APIRouter(prefix="/v1/push", tags=["public"])


class PushSetup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # False: ntfy is not set up on the server; the other fields are empty.
    configured: bool
    server_url: str = Field(max_length=300)
    topic: str = Field(max_length=64)
    token: str = Field(max_length=300)


class PushTestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["sent", "failed", "not_configured"]


@router.get("", response_model=PushSetup)
async def get_setup(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PushSetup:
    """Server address, topic and read-only token for the ntfy app."""
    settings = get_settings()
    subscribe = settings.ntfy_subscribe_token
    if not (push.configured(settings) and settings.ntfy_public_url and subscribe is not None):
        return PushSetup(configured=False, server_url="", topic="", token="")
    topic = await push.topic_for(session, user_id=device.user_id)
    await session.commit()
    return PushSetup(
        configured=True,
        server_url=settings.ntfy_public_url,
        topic=topic,
        token=subscribe.get_secret_value(),
    )


@router.post("/test", response_model=PushTestResult)
async def send_test(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PushTestResult:
    """Send the neutral test message. At most one per 30 seconds."""
    settings = get_settings()
    if await push.recent_test(session, user_id=device.user_id, now=datetime.now(UTC)):
        raise HTTPException(status_code=429, detail="too many test messages")
    status = await push.deliver(session, settings, user_id=device.user_id, kind="test")
    await session.commit()
    # A test is never skipped (exempt from budget and quiet hours).
    assert status in ("sent", "failed", "not_configured")  # noqa: S101
    return PushTestResult(status=status)  # type: ignore[arg-type]
