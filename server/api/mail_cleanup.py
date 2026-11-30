"""Public endpoints of the one-time tidy-up of the older inbox (signed requests only).

Start and stop the tidy-up of an account, read the progress, see the groups of old mails by
sender domain and answer per group (or per mail). The user always comes from the verified
device; foreign and unknown ids give 404, unknown fields 422. Nothing here talks to the mail
server: reading and moving happen in the background stages of the ``mail`` service (a few
minutes after the request), see docs/MAIL-SORTIEREN.md.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.auth import AuthenticatedDevice, require_device
from server.api.mail_sort import get_api_settings
from server.api.uploads import get_upload_encryptor
from server.config import Settings
from server.crypto import Encryptor
from server.db.session import get_session
from server.ingest import mail_backfill
from server.ingest.mail import MailAccount
from server.ingest.user_sources import mail_accounts
from server.processing import mail_cleanup

router = APIRouter(prefix="/v1/mail-cleanup", tags=["public"])

KEY_PATTERN = r"^[a-z0-9_]{1,40}$"


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=KEY_PATTERN)
    # Window in days; ``None`` takes the setting MAIL_CLEANUP_DEFAULT_DAYS (365).
    days: int | None = Field(default=None, ge=1, le=mail_backfill.MAX_DAYS)


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(pattern=KEY_PATTERN)


class JobOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(max_length=40)
    status: Literal["running", "done", "cancelled"]
    phase: Literal["reading", "rating", "waiting_ai", "done", "cancelled"]
    days: int = Field(ge=1, le=mail_backfill.MAX_DAYS)
    started_at: datetime
    updated_at: datetime
    # Mails in the window and read so far (inbox and sent folders).
    total: int = Field(ge=0)
    fetched: int = Field(ge=0)
    # Waiting for the answer of the user, confirmed but not moved yet, moved.
    proposed: int = Field(ge=0)
    to_move: int = Field(ge=0)
    moved: int = Field(ge=0)
    # Unsure mails that wait for the language model (daily limit).
    waiting_ai: int = Field(ge=0)
    error: str | None = Field(default=None, max_length=300)


class JobsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobs: list[JobOut] = Field(max_length=50)


class GroupOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    account_key: str = Field(max_length=40)
    domain: str = Field(max_length=253)
    name: str = Field(max_length=100)
    count: int = Field(ge=1)
    # Average and lowest confidence of the mails of the group (0 to 100).
    confidence: int = Field(ge=0, le=100)
    min_confidence: int = Field(ge=0, le=100)


class GroupsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: list[GroupOut] = Field(max_length=mail_cleanup.MAX_GROUPS)


class GroupMailOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    sender: str = Field(max_length=300)
    subject: str = Field(max_length=500)
    sent_at: datetime | None
    confidence: int = Field(ge=0, le=100)


class GroupMailsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mails: list[GroupMailOut] = Field(max_length=mail_cleanup.MAX_GROUP_MAILS)


class GroupAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: Literal["sort", "keep"]
    # Remember the domain: always sort out (with ``sort``) or never (with ``keep``).
    remember: bool = False


class ItemAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: Literal["sort", "keep"]


class AnswerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Always ``pending`` for ``sort``: the mails are moved in the next stages (a few minutes,
    # a hundred per stage); ``done`` for ``keep``.
    status: Literal["done", "pending"]
    # How many mails this answer decided.
    count: int = Field(ge=0)


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


def _job_out(job: mail_cleanup.JobInfo) -> JobOut:
    return JobOut(
        account_key=job.account_key,
        status=job.status,
        phase=job.phase,
        days=job.days,
        started_at=job.started_at,
        updated_at=job.updated_at,
        total=job.total,
        fetched=job.fetched,
        proposed=job.proposed,
        to_move=job.to_move,
        moved=job.moved,
        waiting_ai=job.waiting_ai,
        error=job.error,
    )


@router.get("/jobs", response_model=JobsResponse)
async def read_jobs(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JobsResponse:
    """Progress of the tidy-up per account (own user)."""
    jobs = await mail_cleanup.job_overview(session, user_id=device.user_id)
    return JobsResponse(jobs=[_job_out(job) for job in jobs])


async def _account(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, key: str
) -> MailAccount:
    for account in await mail_accounts(session, encryptor, user_id=user_id):
        if account.key == key:
            return account
    raise HTTPException(status_code=404, detail="not found")


@router.post("/start", response_model=JobsResponse)
async def start(
    body: StartRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_api_settings)],
) -> JobsResponse:
    """Start (or start again) the tidy-up of an own account. The sorting must be switched on
    for the account (confirmed mails are moved by it). Reading starts with the next stage of
    the ``mail`` service."""
    account = await _account(session, encryptor, user_id=device.user_id, key=body.account_key)
    if not account.sort_enabled:
        raise HTTPException(status_code=409, detail="sorting is not switched on for the account")
    await mail_backfill.start_job(
        session,
        user_id=device.user_id,
        account_key=account.key,
        days=body.days or settings.mail_cleanup_default_days,
        per_run=settings.mail_cleanup_per_run,
        now=datetime.now(UTC),
    )
    await session.commit()
    jobs = await mail_cleanup.job_overview(session, user_id=device.user_id, account_key=account.key)
    return JobsResponse(jobs=[_job_out(job) for job in jobs])


@router.post("/cancel", response_model=StatusResponse)
async def cancel(
    body: CancelRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Stop a running tidy-up. What was read and proposed stays and can still be answered.
    Foreign and unknown accounts, and accounts without a running job, give 404."""
    if not await mail_backfill.cancel_job(
        session, user_id=device.user_id, account_key=body.account_key, now=datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()


@router.get("/groups", response_model=GroupsResponse)
async def read_groups(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> GroupsResponse:
    """Groups of old mails by sender domain that wait for an answer, the biggest first."""
    groups = await mail_cleanup.list_groups(session, encryptor, user_id=device.user_id)
    return GroupsResponse(
        groups=[
            GroupOut(
                id=g.id,
                account_key=g.account_key,
                domain=g.domain,
                name=g.name,
                count=g.count,
                confidence=g.confidence,
                min_confidence=g.min_confidence,
            )
            for g in groups
        ]
    )


@router.get("/groups/{group_id}/mails", response_model=GroupMailsResponse)
async def read_group_mails(
    group_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> GroupMailsResponse:
    """The mails of a group that wait for an answer (newest first, at most 100)."""
    mails = await mail_cleanup.group_mails(
        session, encryptor, user_id=device.user_id, group_id=group_id
    )
    if mails is None:
        raise HTTPException(status_code=404, detail="not found")
    return GroupMailsResponse(
        mails=[
            GroupMailOut(
                id=m.mail_id,
                sender=m.sender,
                subject=m.subject,
                sent_at=m.sent_at,
                confidence=m.confidence,
            )
            for m in mails
        ]
    )


@router.post("/groups/{group_id}/answer", response_model=AnswerResponse)
async def answer_group(
    group_id: UUID,
    body: GroupAnswerRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> AnswerResponse:
    """Answer for every waiting mail of the group: ``sort`` (moved in the next stages) or
    ``keep``. Trains the model; ``remember`` sets a rule for the domain. Only this group is
    touched. Repeating the answer changes nothing."""
    result = await mail_cleanup.answer_group(
        session,
        encryptor,
        user_id=device.user_id,
        group_id=group_id,
        answer=body.answer,
        remember=body.remember,
        now=datetime.now(UTC),
    )
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return AnswerResponse(status="pending" if body.answer == "sort" else "done", count=result.count)


@router.post("/groups/{group_id}/mails/{mail_id}/answer", response_model=AnswerResponse)
async def answer_mail(
    group_id: UUID,
    mail_id: UUID,
    body: ItemAnswerRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> AnswerResponse:
    """Answer for one mail of a group. The other answer to a decided mail gives 409."""
    result = await mail_cleanup.answer_item(
        session,
        encryptor,
        user_id=device.user_id,
        group_id=group_id,
        mail_id=mail_id,
        answer=body.answer,
        now=datetime.now(UTC),
    )
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="not found")
    if result.outcome == "conflict":
        raise HTTPException(status_code=409, detail="already answered differently")
    await session.commit()
    return AnswerResponse(status="pending" if body.answer == "sort" else "done", count=result.count)
