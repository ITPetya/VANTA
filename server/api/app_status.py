"""Public, reduced status endpoint for the app (signed requests only, see docs/SIGNATUR.md).

Only what the app needs to show: server reachable, per source online/offline and last sync,
last backup. Deliberately left out: error texts, queue lengths, intervals, paths, versions.
The data is always the one of the authenticated device's user.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.config import get_settings
from server.db.session import get_session
from server.monitoring.sensors import load_expectations
from server.monitoring.status import StatusReport, collect_status

router = APIRouter(prefix="/v1", tags=["public"])


class AppSourceStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_key: str = Field(max_length=100)
    online: bool
    last_sync: datetime | None


class AppSensorStatus(BaseModel):
    """Online/offline per measurement type and origin, no error texts."""

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(max_length=50)
    origin: str = Field(max_length=100)
    online: bool


class AppStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Receiving this response already proves the server is reachable.
    server: Literal["ok"]
    generated_at: datetime
    sources: list[AppSourceStatus] = Field(max_length=100)
    sensors: list[AppSensorStatus] = Field(max_length=200)
    last_backup: datetime | None


async def get_app_status_report(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusReport:
    # The user comes from the verified device, never from the request.
    settings = get_settings()
    return await collect_status(
        session,
        user_id=device.user_id,
        backup_marker_path=settings.vanta_backup_marker_path,
        sensor_expectations=load_expectations(settings.vanta_sensor_config_path),
        sensor_give_up_days=settings.sensor_give_up_days,
    )


@router.get("/status", response_model=AppStatusResponse)
async def app_status(
    report: Annotated[StatusReport, Depends(get_app_status_report)],
) -> AppStatusResponse:
    """Reduced status for the app: sources and sensors online/offline, last sync, last backup."""
    return AppStatusResponse(
        server="ok",
        generated_at=report.generated_at,
        sources=[
            AppSourceStatus(source_key=s.source_key, online=s.online, last_sync=s.last_sync)
            for s in report.sources
        ],
        sensors=[
            AppSensorStatus(metric=x.metric, origin=x.origin, online=x.online)
            for x in report.sensors
        ],
        last_backup=report.last_backup,
    )
