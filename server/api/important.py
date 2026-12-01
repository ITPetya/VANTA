"""Public endpoints of the important list (signed requests only, see docs/SIGNATUR.md and
docs/WICHTIG.md).

Level 2: the list is decrypted here and only delivered to the verified device. The user always
comes from the verified device, never from the request. Every body has a strict schema
(``extra="forbid"``, fixed types and lengths).
"""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import Settings, get_settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.processing import important
from server.processing.important import (
    MAX_ADDRESS_LENGTH,
    MAX_ADDRESSES,
    MAX_ENTRIES,
    MAX_NAME_LENGTH,
    MAX_OPEN_ALERTS,
    MAX_PENDING_SUGGESTIONS,
    EntryBody,
    EntryLimitError,
)

router = APIRouter(prefix="/v1/important", tags=["public"])

Kind = Literal["address", "domain", "person"]
Level = Literal["immediate", "highlight"]
Reason = Literal["written", "quick_reply", "useful"]


class EntryOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: Kind
    level: Level
    name: str = Field(max_length=MAX_NAME_LENGTH)
    addresses: list[str] = Field(max_length=MAX_ADDRESSES)
    domain: str = Field(max_length=253)


class ListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[EntryOut] = Field(max_length=MAX_ENTRIES + 1)


class EntryRequest(BaseModel):
    """Create an entry. An address needs one address, a domain a domain, a person a name and
    one to ten addresses."""

    model_config = ConfigDict(extra="forbid")

    kind: Kind
    level: Level
    name: str = Field(default="", max_length=MAX_NAME_LENGTH)
    addresses: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    domain: str = Field(default="", max_length=253)

    @model_validator(mode="after")
    def _shape(self) -> "EntryRequest":
        if any(len(a) > MAX_ADDRESS_LENGTH for a in self.addresses):
            raise ValueError("address too long")
        try:
            important.body_for(
                self.kind, name=self.name, addresses=self.addresses, domain=self.domain
            )
        except ValueError:
            raise ValueError("entry does not fit its kind") from None
        return self


class EntryChange(BaseModel):
    """Change an entry: the kind stays, the content is replaced as a whole."""

    model_config = ConfigDict(extra="forbid")

    level: Level
    name: str = Field(default="", max_length=MAX_NAME_LENGTH)
    addresses: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    domain: str = Field(default="", max_length=253)


class EntryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


class SuggestionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str = Field(max_length=MAX_NAME_LENGTH)
    address: str = Field(max_length=MAX_ADDRESS_LENGTH)
    reasons: list[Reason] = Field(max_length=3)


class SuggestionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suggestions: list[SuggestionOut] = Field(max_length=MAX_PENDING_SUGGESTIONS)


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Level


class FromMailRequest(BaseModel):
    """Mark the sender of a mail as important (the server knows the address)."""

    model_config = ConfigDict(extra="forbid")

    level: Level


class AlertOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The mail id; the card id in the feed is ``mail:<id>``. No content: the notice is neutral.
    mail_id: UUID
    at: datetime


class AlertsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alerts: list[AlertOut] = Field(max_length=MAX_OPEN_ALERTS)


class AckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mail_ids: list[UUID] = Field(min_length=1, max_length=MAX_OPEN_ALERTS)


def _out(entry: important.StoredEntry) -> EntryOut:
    return EntryOut(
        id=entry.id,
        kind=entry.kind,
        level=entry.level,
        name=entry.body.label,
        addresses=entry.body.addresses,
        domain=entry.body.domain,
    )


@router.get("", response_model=ListResponse)
async def read_list(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> ListResponse:
    """Own important list."""
    entries = await important.load_entries(session, encryptor, user_id=device.user_id)
    return ListResponse(entries=[_out(e) for e in entries])


@router.post("/entries", response_model=EntryResponse)
async def create_entry(
    body: EntryRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> EntryResponse:
    """Add an entry. The same target again only sets the level of the existing one."""
    entry = important.body_for(
        body.kind, name=body.name, addresses=body.addresses, domain=body.domain
    )
    try:
        entry_id = await important.add_entry(
            session,
            encryptor,
            user_id=device.user_id,
            kind=body.kind,
            level=body.level,
            body=entry,
        )
    except EntryLimitError:
        raise HTTPException(status_code=409, detail="too many entries") from None
    await session.commit()
    return EntryResponse(id=entry_id)


@router.put("/entries/{entry_id}", response_model=StatusResponse)
async def change_entry(
    entry_id: UUID,
    body: EntryChange,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> StatusResponse:
    """Change level, name and addresses. Foreign and unknown ids both give 404."""
    entries = await important.load_entries(session, encryptor, user_id=device.user_id)
    current = next((e for e in entries if e.id == entry_id), None)
    if current is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        new = important.body_for(
            current.kind, name=body.name, addresses=body.addresses, domain=body.domain
        )
    except ValueError:
        raise HTTPException(status_code=422, detail="entry does not fit its kind") from None
    await important.change_entry(
        session, encryptor, user_id=device.user_id, entry_id=entry_id, level=body.level, body=new
    )
    await session.commit()
    return StatusResponse()


@router.delete("/entries/{entry_id}", response_model=StatusResponse)
async def remove_entry(
    entry_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Remove an entry. Foreign and unknown ids both give 404."""
    if not await important.delete_entry(session, user_id=device.user_id, entry_id=entry_id):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.post("/from-mail/{mail_id}", response_model=EntryResponse)
async def from_mail(
    mail_id: UUID,
    body: FromMailRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> EntryResponse:
    """"Mark sender as important" in the detail view of a mail. A mail of another user and an
    unknown one both give 404."""
    sender = await important.sender_of_mail(
        session, encryptor, user_id=device.user_id, mail_id=mail_id
    )
    if sender is None:
        raise HTTPException(status_code=404, detail="not found")
    name, address = sender
    kind: Kind = "person" if name else "address"
    entry = important.body_for(kind, name=name, addresses=[address], domain="")
    try:
        entry_id = await important.add_entry(
            session,
            encryptor,
            user_id=device.user_id,
            kind=kind,
            level=body.level,
            body=entry,
        )
    except EntryLimitError:
        raise HTTPException(status_code=409, detail="too many entries") from None
    await session.commit()
    return EntryResponse(id=entry_id)


@router.get("/suggestions", response_model=SuggestionsResponse)
async def read_suggestions(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> SuggestionsResponse:
    """Proposals from the behaviour of the user. They are only proposals: nothing is active
    before the user confirms it."""
    await important.refresh_suggestions(
        session, encryptor, settings, user_id=device.user_id, now=datetime.now(UTC)
    )
    await session.commit()
    pending = await important.load_pending(session, encryptor, user_id=device.user_id)
    return SuggestionsResponse(
        suggestions=[
            SuggestionOut(
                id=s.id,
                name=s.body.label if s.body.label != s.body.address else "",
                address=s.body.address,
                reasons=s.body.reasons,
            )
            for s in pending
        ]
    )


@router.post("/suggestions/{suggestion_id}/confirm", response_model=StatusResponse)
async def confirm_suggestion(
    suggestion_id: UUID,
    body: ConfirmRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> StatusResponse:
    """Take a proposal into the list. Foreign, unknown and already decided ids give 404."""
    try:
        found = await important.decide_suggestion(
            session,
            encryptor,
            user_id=device.user_id,
            suggestion_id=suggestion_id,
            level=body.level,
            now=datetime.now(UTC),
        )
    except EntryLimitError:
        raise HTTPException(status_code=409, detail="too many entries") from None
    if not found:
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.post("/suggestions/{suggestion_id}/dismiss", response_model=StatusResponse)
async def dismiss_suggestion(
    suggestion_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> StatusResponse:
    """Reject a proposal; it is not proposed again."""
    found = await important.decide_suggestion(
        session,
        encryptor,
        user_id=device.user_id,
        suggestion_id=suggestion_id,
        level=None,
        now=datetime.now(UTC),
    )
    if not found:
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.get("/alerts", response_model=AlertsResponse)
async def read_alerts(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AlertsResponse:
    """Reports the app has not confirmed yet. Ids and times only, no content: the app shows a
    neutral notice ("Neue wichtige Mail") and then confirms with ``POST /alerts/ack``."""
    rows = await important.open_alerts(
        session, settings, user_id=device.user_id, now=datetime.now(UTC)
    )
    return AlertsResponse(alerts=[AlertOut(mail_id=m, at=at) for m, at in rows])


@router.post("/alerts/ack", response_model=StatusResponse)
async def acknowledge(
    body: AckRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """The app showed the notice. Repeating (or unknown ids) changes nothing."""
    await important.acknowledge_alerts(
        session, user_id=device.user_id, mail_ids=body.mail_ids, now=datetime.now(UTC)
    )
    await session.commit()
    return StatusResponse()
