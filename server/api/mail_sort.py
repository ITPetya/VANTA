"""Public endpoints of the mail sorting for the app (signed requests only, docs/SIGNATUR.md).

Questions of the briefing ("Aussortieren?"), the answers, the list of sorted out mails with
"bring back", and the rules the user made. Strict schemas, the user always comes from the
verified device. A foreign or unknown id is a 404. Moving a mail on the mail server is done by
``sort_account`` right after an answer; if the mail server cannot be reached then, the answer
is kept and the next scheduled run does the move (the response says ``pending``).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.api.auth import AuthenticatedDevice, require_device
from server.api.uploads import get_upload_encryptor
from server.config import Settings, get_settings
from server.crypto import Encryptor
from server.db.models import MailSortLog, MailSortState
from server.db.session import get_session, get_session_factory
from server.ingest.user_sources import mail_accounts
from server.processing import mail_sort
from server.processing.mail_sort import SortConnector
from server.processing.mail_sort_model import RuleKind, RuleVerdict

logger = logging.getLogger("vanta.mail.sort")

router = APIRouter(prefix="/v1/mail-sort", tags=["public"])

MAX_QUESTIONS = 50
LIST_DAYS = 30


class QuestionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    account_key: str = Field(max_length=40)
    sender: str = Field(max_length=300)
    subject: str = Field(max_length=500)
    summary: str = Field(max_length=600)
    confidence: int = Field(ge=0, le=100)
    created_at: datetime


class QuestionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: list[QuestionOut] = Field(max_length=MAX_QUESTIONS)


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: Literal["sort", "keep"]
    # Remember the sender (or the whole domain, see ``scope``): always sort out ...
    always_sender: bool = False
    # ... or never sort out.
    never_sender: bool = False
    scope: Literal["sender", "domain"] = "sender"

    @model_validator(mode="after")
    def _consistent(self) -> "AnswerRequest":
        if self.always_sender and self.never_sender:
            raise ValueError("always_sender and never_sender exclude each other")
        if self.always_sender and self.answer != "sort":
            raise ValueError("always_sender needs the answer sort")
        if self.never_sender and self.answer != "keep":
            raise ValueError("never_sender needs the answer keep")
        return self


class MoveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``done``: moved on the mail server; ``pending``: recorded, the next run does it (server
    # not reachable, sorting switched off for the account, or nothing to move for "keep").
    status: Literal["done", "pending"]
    # Other questions answered at the same time by a new sender or domain rule.
    also_answered: list[UUID] = Field(default_factory=list, max_length=MAX_QUESTIONS * 10)


class SortedOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    account_key: str = Field(max_length=40)
    sender: str = Field(max_length=300)
    subject: str = Field(max_length=500)
    reason: Literal["auto", "answer"]
    confidence: int = Field(ge=0, le=100)
    moved_at: datetime
    status: Literal["moved", "restore", "restored"]


class SortedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sorted: list[SortedOut] = Field(max_length=mail_sort.MAX_LISTED)


class RuleOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: RuleKind
    verdict: RuleVerdict
    value: str = Field(max_length=320)
    created_at: datetime


class RulesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[RuleOut] = Field(max_length=mail_sort.MAX_RULES)


class TrialOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(max_length=40)
    # When the sorting of the account was first seen switched on: start of the trial mode.
    started_at: datetime


class TrialsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trials: list[TrialOut] = Field(max_length=50)


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


def get_sort_connector() -> SortConnector | None:
    """The connection to the mail server; ``None`` is the real one. Tests replace it."""
    return None


def get_api_settings() -> Settings:
    return get_settings()


def get_sort_factory() -> async_sessionmaker[AsyncSession]:
    """Own sessions for the run on the mail server (it commits on its own). Tests replace it."""
    return get_session_factory()


async def _run_account(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    connector: SortConnector | None,
    *,
    user_id: int,
    account_key: str,
) -> mail_sort.SortResult | None:
    """Do what the user just asked on the mail server, right away. Never raises: the answer
    is already stored and the scheduled run repeats it."""
    try:
        async with factory() as session:
            accounts = await mail_accounts(session, encryptor, user_id=user_id)
        for account in accounts:
            if account.key == account_key:
                return await mail_sort.sort_account(
                    factory,
                    encryptor,
                    settings,
                    account,
                    user_id=user_id,
                    connector=connector,
                    evaluate=False,
                )
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.error("sort: immediate move failed: %s", type(exc).__name__)
    return None


@router.get("/questions", response_model=QuestionsResponse)
async def read_questions(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> QuestionsResponse:
    """Open questions of the own user, the surest first."""
    questions = await mail_sort.open_questions(
        session, encryptor, user_id=device.user_id, limit=MAX_QUESTIONS
    )
    return QuestionsResponse(
        questions=[
            QuestionOut(
                id=q.mail_id,
                account_key=q.account_key,
                sender=q.sender,
                subject=q.subject,
                summary=q.summary,
                confidence=q.confidence,
                created_at=q.created_at,
            )
            for q in questions
        ]
    )


@router.post("/questions/{mail_id}/answer", response_model=MoveResponse)
async def answer(
    mail_id: UUID,
    body: AnswerRequest,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_api_settings)],
    connector: Annotated[SortConnector | None, Depends(get_sort_connector)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_sort_factory)],
) -> MoveResponse:
    """Answer a question: ``sort`` moves the mail now (if the account is switched on) and
    trains the model, ``keep`` leaves it. Repeating the same answer changes nothing."""
    rule: tuple[RuleKind, RuleVerdict] | None = None
    if body.always_sender:
        rule = (body.scope, "always")
    elif body.never_sender:
        rule = (body.scope, "never")
    result = await mail_sort.answer_question(
        session,
        encryptor,
        user_id=device.user_id,
        mail_id=mail_id,
        answer=body.answer,
        rule=rule,
        now=datetime.now(UTC),
    )
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="not found")
    if result.outcome == "conflict":
        raise HTTPException(status_code=409, detail="already answered differently")
    await session.commit()
    also = list(result.also_answered)
    if body.answer == "keep" or result.account_key is None:
        return MoveResponse(status="done", also_answered=also)
    run = await _run_account(
        factory,
        encryptor,
        settings,
        connector,
        user_id=device.user_id,
        account_key=result.account_key,
    )
    for account_key in result.also_accounts:
        await _run_account(
            factory, encryptor, settings, connector, user_id=device.user_id, account_key=account_key
        )
    moved = await _is_moved(session, device.user_id, mail_id, run)
    return MoveResponse(status="done" if moved else "pending", also_answered=also)


async def _is_moved(
    session: AsyncSession, user_id: int, mail_id: UUID, run: mail_sort.SortResult | None
) -> bool:
    if run is None or not run.ok:
        return False
    status = await session.scalar(
        select(MailSortLog.status).where(
            MailSortLog.user_id == user_id, MailSortLog.mail_id == mail_id
        )
    )
    return status in ("moved", "restore", "restored")


@router.get("/sorted", response_model=SortedResponse)
async def read_sorted(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> SortedResponse:
    """Mails sorted out in the last 30 days (own user), newest first."""
    rows = await mail_sort.list_sorted(
        session,
        encryptor,
        user_id=device.user_id,
        since=datetime.now(UTC) - timedelta(days=LIST_DAYS),
    )
    return SortedResponse(
        sorted=[
            SortedOut(
                id=r.mail_id,
                account_key=r.account_key,
                sender=r.sender,
                subject=r.subject,
                reason="answer" if r.reason == "answer" else "auto",
                confidence=r.confidence,
                moved_at=r.moved_at,
                status="restored"
                if r.status == "restored"
                else ("restore" if r.status == "restore" else "moved"),
            )
            for r in rows
        ]
    )


@router.post("/sorted/{mail_id}/restore", response_model=MoveResponse)
async def restore(
    mail_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    settings: Annotated[Settings, Depends(get_api_settings)],
    connector: Annotated[SortConnector | None, Depends(get_sort_connector)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_sort_factory)],
) -> MoveResponse:
    """Bring a sorted out mail back into the inbox. It counts as "not advertising" for the
    model and is never moved automatically again."""
    result = await mail_sort.request_restore(
        session, encryptor, user_id=device.user_id, mail_id=mail_id, now=datetime.now(UTC)
    )
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="not found")
    if result.outcome == "conflict":
        raise HTTPException(status_code=409, detail="not moved yet")
    await session.commit()
    if result.account_key is not None:
        await _run_account(
            factory,
            encryptor,
            settings,
            connector,
            user_id=device.user_id,
            account_key=result.account_key,
        )
    status = await session.scalar(
        select(MailSortLog.status).where(
            MailSortLog.user_id == device.user_id, MailSortLog.mail_id == mail_id
        )
    )
    await session.rollback()  # read only: end the snapshot, the run committed on its own
    return MoveResponse(status="done" if status == "restored" else "pending")


@router.get("/trials", response_model=TrialsResponse)
async def read_trials(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TrialsResponse:
    """Start of the trial mode per account (own user), so the app can show the days left.
    The length comes from the setting ``sort_trial_days`` of the source."""
    rows = await session.execute(
        select(MailSortState.account_key, MailSortState.started_at)
        .where(MailSortState.user_id == device.user_id)
        .order_by(MailSortState.account_key)
        .limit(50)
    )
    return TrialsResponse(
        trials=[TrialOut(account_key=key, started_at=started) for key, started in rows.all()]
    )


@router.get("/rules", response_model=RulesResponse)
async def read_rules(
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
) -> RulesResponse:
    """Own rules (always or never sort out a sender or domain)."""
    rules = await mail_sort.load_rules(session, encryptor, user_id=device.user_id)
    return RulesResponse(
        rules=[
            RuleOut(
                id=r.id,
                kind=r.rule.kind,
                verdict=r.rule.verdict,
                value=r.rule.value,
                created_at=r.created_at,
            )
            for r in rules
        ]
    )


@router.delete("/rules/{rule_id}", response_model=StatusResponse)
async def remove_rule(
    rule_id: UUID,
    device: Annotated[AuthenticatedDevice, Depends(require_device)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StatusResponse:
    """Delete a rule. Foreign and unknown ids both give 404."""
    if not await mail_sort.delete_rule(session, user_id=device.user_id, rule_id=rule_id):
        raise HTTPException(status_code=404, detail="not found")
    await session.commit()
    return StatusResponse()
