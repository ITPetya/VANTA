"""Public calendar endpoint for the app (signed requests only, see docs/SIGNATUR.md).

The app sends a snapshot of its time window. The user always comes from the verified device.
"""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import Processor, get_processor, get_upload_encryptor
from server.crypto import Encryptor
from server.db.session import get_session
from server.ingest.calendar import CalendarResponse, CalendarSnapshot, store_snapshot

router = APIRouter(prefix="/v1/calendar", tags=["public"])


@router.post("/snapshot", response_model=CalendarResponse)
async def upload_calendar_snapshot(
    body: CalendarSnapshot,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> CalendarResponse:
    """Snapshot of the calendar window. Level 2: stored encrypted. A repeated ID changes nothing."""
    snapshot_id = await store_snapshot(session, encryptor, user_id=device.user_id, snapshot=body)
    await session.commit()
    background.add_task(processor, device.user_id)
    return CalendarResponse(accepted_ids=[snapshot_id])
