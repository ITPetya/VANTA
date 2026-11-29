"""Public upload endpoints for the app (signed requests only, see docs/SIGNATUR.md)."""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.crypto import Encryptor, get_encryptor
from server.db.session import get_session, get_session_factory
from server.ingest.uploads import (
    FEEDBACK_SOURCE,
    HEALTH_SOURCE,
    DailyUpload,
    FeedbackUpload,
    HealthUpload,
    UploadResponse,
    store_upload,
)
from server.processing.handlers import process_pending
from server.processing.trends import analyse_after_processing

router = APIRouter(prefix="/v1", tags=["public"])

Processor = Callable[[int], Awaitable[None]]


async def get_processor() -> Processor:
    """Runs pending jobs after the response. Replaceable in tests."""

    async def run(user_id: int) -> None:
        factory = get_session_factory()
        done = await process_pending(factory, get_encryptor(), user_id=user_id)
        await analyse_after_processing(factory, user_id=user_id, processed=done)

    return run


def get_upload_encryptor() -> Encryptor:
    return get_encryptor()


@router.post("/health/samples", response_model=UploadResponse)
async def upload_health(
    body: HealthUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> UploadResponse:
    """HealthKit samples (batch). Level 3: stored encrypted. Repeated IDs change nothing."""
    ids = await store_upload(
        session, encryptor, user_id=device.user_id, source_key=HEALTH_SOURCE, entries=body.entries
    )
    await session.commit()
    background.add_task(processor, device.user_id)
    return UploadResponse(accepted_ids=ids)


@router.post("/health/daily", response_model=UploadResponse)
async def upload_health_daily(
    body: DailyUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> UploadResponse:
    """Daily values of the history import (batch). Level 3, apart from single values."""
    ids = await store_upload(
        session, encryptor, user_id=device.user_id, source_key=HEALTH_SOURCE, entries=body.entries
    )
    await session.commit()
    background.add_task(processor, device.user_id)
    return UploadResponse(accepted_ids=ids)


@router.post("/feedback", response_model=UploadResponse)
async def upload_feedback(
    body: FeedbackUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> UploadResponse:
    """Feedback entries for notifications (batch). Repeated IDs change nothing."""
    ids = await store_upload(
        session,
        encryptor,
        user_id=device.user_id,
        source_key=FEEDBACK_SOURCE,
        entries=body.entries,
    )
    await session.commit()
    background.add_task(processor, device.user_id)
    return UploadResponse(accepted_ids=ids)
