"""Public endpoints to set up the data sources of the own user (signed requests only).

See docs/QUELLEN.md. The user always comes from the verified device, never from the request.
Secrets are write only: no response contains one, not even in part. Every change lands in the
audit trail (time, device, kind of change, no content).
"""

import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import get_settings
from server.crypto import CryptoError, Encryptor
from server.db.session import get_session
from server.ingest import oauth_state, whoop
from server.ingest.source_check import CheckResult, DefaultChecker, SourceChecker
from server.ingest.source_schemas import (
    MAX_SECRET_LENGTH,
    SECRET_KINDS,
    KeyStr,
    NameStr,
    SourceKind,
    validate_secret,
    validate_settings,
)
from server.ingest.source_store import (
    SourceExistsError,
    SourceNotFoundError,
    SourceStatus,
    audit,
    create_source,
    delete_source,
    get_source,
    list_sources,
    load_secret,
    set_secret,
    update_source,
)

router = APIRouter(prefix="/v1/sources", tags=["public"])

MAX_SOURCES = 50
# Connection tests per user: at most this many within the window.
TEST_LIMIT = 5
TEST_WINDOW_SECONDS = 60.0

SourceState = Literal["ok", "error", "pending", "inactive", "needs_secret", "not_connected"]


class SourceOut(BaseModel):
    """One source as shown in the app. No field can hold a secret."""

    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    key: str = Field(max_length=40)
    name: str = Field(max_length=100)
    active: bool
    settings: dict[str, Any]
    status: SourceState
    # Only whether a secret exists, never the secret itself.
    has_secret: bool
    last_success_at: datetime | None
    last_error: str | None = Field(max_length=500)


class SourceListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[SourceOut] = Field(max_length=MAX_SOURCES)


class SourceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    key: KeyStr
    name: NameStr
    settings: dict[str, Any] = {}
    active: bool = True
    secret: SecretStr | None = Field(default=None, max_length=MAX_SECRET_LENGTH)

    @model_validator(mode="after")
    def _check(self) -> "SourceCreate":
        _check_settings(self.kind, self.settings)
        if self.secret is not None:
            if self.kind not in SECRET_KINDS:
                raise ValueError("this kind takes no secret")
            validate_secret(self.secret.get_secret_value())
        return self


class SourceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NameStr | None = None
    settings: dict[str, Any] | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def _check(self) -> "SourceUpdate":
        if self.name is None and self.settings is None and self.active is None:
            raise ValueError("nothing to change")
        return self


class SecretBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: SecretStr = Field(max_length=MAX_SECRET_LENGTH)

    @model_validator(mode="after")
    def _check(self) -> "SecretBody":
        validate_secret(self.secret.get_secret_value())
        return self


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


class CheckResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    message: str = Field(max_length=200)


class LoginUrlResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2000)
    expires_in: int


def _check_settings(kind: str, settings: dict[str, Any]) -> None:
    validate_settings(kind, settings)  # raises ValueError, which Pydantic turns into 422


def _status(item: SourceStatus) -> SourceState:
    config = item.config
    if not config.active:
        return "inactive"
    if config.kind in SECRET_KINDS and not item.has_secret:
        return "needs_secret"
    if config.kind == "whoop" and not item.connected:
        return "not_connected"
    if item.last_attempt_at is None:
        return "pending"
    return "error" if item.last_error else "ok"


def _out(item: SourceStatus) -> SourceOut:
    config = item.config
    return SourceOut(
        kind=config.kind,  # type: ignore[arg-type]
        key=config.source_key,
        name=config.display_name,
        active=config.active,
        settings=config.settings,
        status=_status(item),
        has_secret=item.has_secret,
        last_success_at=item.last_success_at,
        last_error=item.last_error,
    )


async def _one(session: AsyncSession, user_id: int, key: str) -> SourceOut:
    for item in await list_sources(session, user_id=user_id):
        if item.config.source_key == key:
            return _out(item)
    raise HTTPException(status_code=404, detail="not found")


class RateLimiter:
    """Sliding window per user, in memory (one API process). Connection tests reach out to
    other servers, so they are limited."""

    def __init__(self, limit: int, window: float) -> None:
        self._limit = limit
        self._window = window
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        hits = self._hits[user_id]
        while hits and hits[0] <= current - self._window:
            hits.popleft()
        if len(hits) >= self._limit:
            return False
        hits.append(current)
        return True

    def reset(self) -> None:
        self._hits.clear()


test_limiter = RateLimiter(TEST_LIMIT, TEST_WINDOW_SECONDS)


def get_source_checker() -> SourceChecker:
    return DefaultChecker(get_settings())


@router.get("", response_model=SourceListResponse)
async def list_all(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SourceListResponse:
    """Own sources with status, last run and last error (no secrets)."""
    return SourceListResponse(
        sources=[_out(i) for i in await list_sources(session, user_id=device.user_id)]
    )


@router.post("", response_model=SourceOut, status_code=201)
async def create(
    body: SourceCreate,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> SourceOut:
    if len(await list_sources(session, user_id=device.user_id)) >= MAX_SOURCES:
        raise HTTPException(status_code=409, detail="too many sources")
    try:
        row = await create_source(
            session,
            user_id=device.user_id,
            kind=body.kind,
            source_key=body.key,
            display_name=body.name,
            settings=body.settings,
            active=body.active,
        )
    except SourceExistsError:
        raise HTTPException(status_code=409, detail="source exists") from None
    if body.secret is not None:
        await _store_secret(session, encryptor, device.user_id, row.id, body.secret)
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="create",
        kind=body.kind,
        source_key=body.key,
    )
    await session.commit()
    return await _one(session, device.user_id, body.key)


async def _store_secret(
    session: AsyncSession, encryptor: Encryptor, user_id: int, source_id: int, secret: SecretStr
) -> None:
    try:
        await set_secret(
            session, encryptor, user_id=user_id, source_id=source_id,
            secret=secret.get_secret_value(),
        )  # fmt: skip
    except CryptoError:
        await session.rollback()
        # No detail: the key setup is an operator matter.
        raise HTTPException(status_code=503, detail="unavailable") from None


@router.patch("/{key}", response_model=SourceOut)
async def change(
    key: KeyStr,
    body: SourceUpdate,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SourceOut:
    try:
        row = await update_source(
            session,
            user_id=device.user_id,
            source_key=key,
            display_name=body.name,
            settings=body.settings,
            active=body.active,
        )
    except SourceNotFoundError:
        raise HTTPException(status_code=404, detail="not found") from None
    except ValueError:
        await session.rollback()
        raise HTTPException(status_code=422, detail="invalid settings") from None
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="update",
        kind=row.kind,
        source_key=key,
    )
    await session.commit()
    return await _one(session, device.user_id, key)


@router.put("/{key}/secret", response_model=StatusResponse)
async def put_secret(
    key: KeyStr,
    body: SecretBody,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> StatusResponse:
    """Set or replace the secret. The answer never contains it."""
    try:
        row = await get_source(session, user_id=device.user_id, source_key=key)
    except SourceNotFoundError:
        raise HTTPException(status_code=404, detail="not found") from None
    if row.kind not in SECRET_KINDS:
        raise HTTPException(status_code=422, detail="this kind takes no secret")
    await _store_secret(session, encryptor, device.user_id, row.id, body.secret)
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="set_secret",
        kind=row.kind,
        source_key=key,
    )
    await session.commit()
    return StatusResponse()


@router.delete("/{key}", response_model=StatusResponse)
async def remove(
    key: KeyStr,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    delete_data: Annotated[bool, Query()] = False,
) -> StatusResponse:
    """Remove the source and its secret. Stored data stays unless ``delete_data=true``."""
    try:
        row = await get_source(session, user_id=device.user_id, source_key=key)
        kind = row.kind
        await delete_source(
            session, user_id=device.user_id, source_key=key, delete_data=delete_data
        )
    except SourceNotFoundError:
        raise HTTPException(status_code=404, detail="not found") from None
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="delete_with_data" if delete_data else "delete",
        kind=kind,
        source_key=key,
    )
    await session.commit()
    return StatusResponse()


@router.post("/{key}/test", response_model=CheckResponse)
async def check_connection(
    key: KeyStr,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    checker: Annotated[SourceChecker, Depends(get_source_checker)],
) -> CheckResponse:
    """Test the stored settings and secret once (time limit, rate limit per user)."""
    try:
        row = await get_source(session, user_id=device.user_id, source_key=key)
    except SourceNotFoundError:
        raise HTTPException(status_code=404, detail="not found") from None
    if not test_limiter.allow(device.user_id):
        raise HTTPException(status_code=429, detail="too many tests")
    try:
        secret = await load_secret(session, encryptor, user_id=device.user_id, source_id=row.id)
    except CryptoError:
        secret = None
    result: CheckResult = await checker(row.kind, dict(row.settings), secret)
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="test",
        kind=row.kind,
        source_key=key,
    )
    await session.commit()
    return CheckResponse(ok=result.ok, message=result.message)


@router.post("/oauth/whoop/start", response_model=LoginUrlResponse)
async def whoop_start(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> LoginUrlResponse:
    """Login address of WHOOP with a signed, one time ``state`` bound to this user."""
    state = await oauth_state.create_state(session, encryptor, user_id=device.user_id)
    try:
        url = whoop.build_login_url(get_settings(), state)
    except whoop.WhoopConfigError:
        await session.rollback()
        raise HTTPException(status_code=503, detail="unavailable") from None
    await audit(
        session,
        user_id=device.user_id,
        device_id=device.device_id,
        action="oauth_start",
        kind="whoop",
        source_key="whoop",
    )
    await session.commit()
    return LoginUrlResponse(url=url, expires_in=int(oauth_state.STATE_TTL.total_seconds()))
