"""Public lab report endpoints for the app (signed requests only, see docs/LABOR.md).

Level 3: everything is read and stored locally. The user always comes from the verified
device, never from the request.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device, require_device_large_body
from server.api.uploads import Processor, get_processor, get_upload_encryptor
from server.crypto import Encryptor
from server.db.session import get_session
from server.ingest.lab import (
    LabConfirm,
    LabConfirmResponse,
    LabDocumentResponse,
    LabDocumentUpload,
    LabParameterInfo,
    LabParametersResponse,
    LabResultsResponse,
    confirm_results,
    custom_parameters,
    get_document,
    list_results,
    store_document,
)
from server.processing.lab_parameters import PARAMETERS

router = APIRouter(prefix="/v1/lab", tags=["public"])


@router.post("/documents", response_model=LabDocumentResponse)
async def upload_document(
    body: LabDocumentUpload,
    device: Annotated[AuthenticatedDevice, Depends(require_device_large_body)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    processor: Annotated[Processor, Depends(get_processor)],
    background: BackgroundTasks,
) -> LabDocumentResponse:
    """Store a lab report (PDF, or one or several photos, at most 8 MiB in total) and start
    reading it locally."""
    document_id = await store_document(session, encryptor, user_id=device.user_id, upload=body)
    await session.commit()
    background.add_task(processor, device.user_id)
    result = await get_document(session, encryptor, user_id=device.user_id, document_id=document_id)
    assert result is not None  # noqa: S101 - just stored
    return result


@router.get("/documents/{document_id}", response_model=LabDocumentResponse)
async def document_status(
    document_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> LabDocumentResponse:
    """Status of reading and, when done, the recognised values for confirmation."""
    result = await get_document(session, encryptor, user_id=device.user_id, document_id=document_id)
    if result is None:
        raise HTTPException(status_code=404, detail="not found")
    return result


@router.post("/results", response_model=LabConfirmResponse)
async def confirm(
    body: LabConfirm,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LabConfirmResponse:
    """Confirm (corrected) values of a document, or enter values by hand with a new ID.

    Only now the values are stored. Repeating the request changes nothing.
    """
    stored = await confirm_results(session, user_id=device.user_id, body=body)
    await session.commit()
    return LabConfirmResponse(document_id=body.document_id, stored=stored)


@router.get("/results", response_model=LabResultsResponse)
async def results(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    parameter: Annotated[str | None, Query(max_length=50)] = None,
) -> LabResultsResponse:
    """Confirmed lab values over the years, newest first, optionally for one parameter."""
    if parameter is not None and parameter not in PARAMETERS:
        own = await custom_parameters(session, user_id=device.user_id)
        if parameter not in own:
            raise HTTPException(status_code=422, detail="unknown parameter")
    return LabResultsResponse(
        results=await list_results(session, user_id=device.user_id, parameter=parameter)
    )


@router.get("/parameters", response_model=LabParametersResponse)
async def parameters(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LabParametersResponse:
    """Known parameters and the user's own ones with name and usual unit (manual entry)."""
    own = await custom_parameters(session, user_id=device.user_id)
    return LabParametersResponse(
        parameters=[
            *(
                LabParameterInfo(parameter=key, label=p.label, unit=p.unit, group=p.group)
                for key, p in PARAMETERS.items()
            ),
            *(
                LabParameterInfo(parameter=key, label=row.label, unit=row.unit)
                for key, row in own.items()
            ),
        ]
    )
