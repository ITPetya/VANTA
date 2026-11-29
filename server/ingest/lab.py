"""Lab reports: upload, confirmation and lookup (level 3, everything stays on this server).

Flow: the app uploads a document (PDF or photo). The original is stored encrypted first
(raw item), a job reads it locally (``server/processing/lab.py``) and keeps the recognised
values as a proposal. Only after the user confirmed (and possibly corrected) the values are
stored as measurements with source "lab" and the date of the sample. Documents and
confirmations are identified by an ID from the app, so repeating a request changes nothing.

Nothing is evaluated here: a value outside the reference range is only marked, as the
report itself does.
"""

import base64
import binascii
from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import LabDocument, LabResult, Measurement, QueueJob
from server.ingest.uploads import ensure_source, entry_hash
from server.monitoring.reporting import report_success
from server.processing.lab_parser import PARAMETERS, Method, Note
from server.processing.queue import ingest_raw_item

LAB_SOURCE = "lab"
LAB_JOB = "lab.parse"
LAB_SENSITIVITY = 3
# Stored on the measurement as origin, so values of one document never overwrite another.
ORIGIN_PREFIX = "doc-"
METRIC_PREFIX = "lab_"

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
# Base64 grows the data by a third (plus padding).
MAX_DOCUMENT_BASE64 = (MAX_DOCUMENT_BYTES + 2) // 3 * 4
MAX_VALUES = 60
MAX_RESULTS = 2000
MIN_DATE = date(1950, 1, 1)

DocumentType = Literal["application/pdf", "image/jpeg", "image/png"]
_MAGIC: dict[str, tuple[bytes, ...]] = {
    "application/pdf": (b"%PDF-",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
}
DocumentStatus = Literal["pending", "parsed", "unreadable", "confirmed", "failed"]
RangeFlag = Literal["below", "above"]


def _check_date(value: date) -> date:
    if not MIN_DATE <= value <= datetime.now(UTC).date():
        raise ValueError("date out of range")
    return value


class LabDocumentUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    content_type: DocumentType
    # Base64 (standard alphabet) of the file, at most 8 MiB decoded.
    data: Annotated[str, StringConstraints(min_length=8, max_length=MAX_DOCUMENT_BASE64)]

    @model_validator(mode="after")
    def _check(self) -> Self:
        try:
            raw = base64.b64decode(self.data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("data is not valid base64") from exc
        if not 0 < len(raw) <= MAX_DOCUMENT_BYTES:
            raise ValueError("document too large")
        # The declared type has to match the content: no arbitrary files via this endpoint.
        if not raw.startswith(_MAGIC[self.content_type]):
            raise ValueError("content does not match content_type")
        return self

    def decoded(self) -> bytes:
        return base64.b64decode(self.data, validate=True)


class LabValue(BaseModel):
    """One value to confirm: what the user saw and possibly corrected."""

    model_config = ConfigDict(extra="forbid")

    parameter: Annotated[str, StringConstraints(max_length=50)]
    value: float = Field(ge=0, le=1_000_000, allow_inf_nan=False)
    unit: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    reference_low: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    reference_high: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.parameter not in PARAMETERS:
            raise ValueError("unknown parameter")
        if (
            self.reference_low is not None
            and self.reference_high is not None
            and self.reference_low > self.reference_high
        ):
            raise ValueError("reference_low must not exceed reference_high")
        return self


class LabConfirm(BaseModel):
    """Confirmation of a document or a manual entry (new ID, no document)."""

    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    collected_on: date
    values: list[LabValue] = Field(min_length=1, max_length=MAX_VALUES)

    @model_validator(mode="after")
    def _check(self) -> Self:
        _check_date(self.collected_on)
        names = [v.parameter for v in self.values]
        if len(set(names)) != len(names):
            raise ValueError("a parameter may appear only once")
        return self


class ProposedValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parameter: str = Field(max_length=50)
    label: str = Field(max_length=100)
    value: float
    unit: str = Field(max_length=32)
    reference_low: float | None
    reference_high: float | None
    # The recognition is not sure about this value: the app marks it for a second look.
    uncertain: bool
    note: Note | None


class LabProposal(BaseModel):
    """Result of the local reading; stored encrypted until the user confirms."""

    model_config = ConfigDict(extra="forbid")

    method: Method
    collected_on: date | None
    values: list[ProposedValue] = Field(max_length=MAX_VALUES)


class LabDocumentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: DocumentStatus
    # Only with status "parsed". An empty list means: nothing recognised, enter by hand.
    proposal: LabProposal | None


class LabConfirmResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    # False if this document had been confirmed before (nothing was changed then).
    stored: bool


class LabParameterInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parameter: str = Field(max_length=50)
    label: str = Field(max_length=100)
    unit: str = Field(max_length=32)


class LabParametersResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parameters: list[LabParameterInfo] = Field(max_length=200)


class LabResultItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    parameter: str = Field(max_length=50)
    label: str = Field(max_length=100)
    value: float
    unit: str = Field(max_length=32)
    reference_low: float | None
    reference_high: float | None
    collected_on: date
    # Only marks the position relative to the reference range of the report, no rating.
    flag: RangeFlag | None


class LabResultsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[LabResultItem] = Field(max_length=MAX_RESULTS)


def range_flag(value: float, low: float | None, high: float | None) -> RangeFlag | None:
    if low is not None and value < low:
        return "below"
    if high is not None and value > high:
        return "above"
    return None


async def store_document(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, upload: LabDocumentUpload
) -> UUID:
    """Store the original encrypted and enqueue reading. Safe to repeat. Caller commits."""
    source_id = await ensure_source(session, user_id=user_id, source_key=LAB_SOURCE)
    result = await ingest_raw_item(
        session,
        user_id=user_id,
        source_id=source_id,
        content_type=upload.content_type,
        payload=encryptor.encrypt(user_id, LAB_SENSITIVITY, upload.decoded()),
        sensitivity=LAB_SENSITIVITY,
        job_type=LAB_JOB,
        content_hash=entry_hash("lab-document", upload.id),
    )
    await session.execute(
        insert(LabDocument)
        .values(user_id=user_id, id=upload.id, raw_item_id=result.raw_item_id)
        .on_conflict_do_nothing(index_elements=["user_id", "id"])
    )
    await report_success(session, user_id=user_id, source_key=LAB_SOURCE)
    return upload.id


async def get_document(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, document_id: UUID
) -> LabDocumentResponse | None:
    doc = await session.scalar(
        select(LabDocument).where(LabDocument.user_id == user_id, LabDocument.id == document_id)
    )
    if doc is None:
        return None
    status: DocumentStatus = doc.status  # type: ignore[assignment]
    if status == "pending" and doc.raw_item_id is not None:
        # A reading job in the error queue will not finish by itself: say so.
        dead = await session.scalar(
            select(QueueJob.id).where(
                QueueJob.user_id == user_id,
                QueueJob.raw_item_id == doc.raw_item_id,
                QueueJob.job_type == LAB_JOB,
                QueueJob.status == "dead",
            )
        )
        if dead is not None:
            status = "failed"
    proposal = None
    if status == "parsed" and doc.proposal is not None:
        plain = encryptor.decrypt(user_id, LAB_SENSITIVITY, doc.proposal)
        proposal = LabProposal.model_validate_json(plain)
    return LabDocumentResponse(id=doc.id, status=status, proposal=proposal)


async def confirm_results(session: AsyncSession, *, user_id: int, body: LabConfirm) -> bool:
    """Store confirmed values as lab results and measurements. Caller commits.

    Returns False if the document had been confirmed before; nothing changes then.
    """
    now = datetime.now(UTC)
    raw_item_id: int | None = None
    created = await session.scalar(
        # Manual entry: no document exists yet, so the confirmation creates it.
        insert(LabDocument)
        .values(user_id=user_id, id=body.document_id, status="confirmed", confirmed_at=now)
        .on_conflict_do_nothing(index_elements=["user_id", "id"])
        .returning(LabDocument.id)
    )
    if created is None:
        # Atomic: of several concurrent confirmations only one gets the row.
        claimed = await session.execute(
            update(LabDocument)
            .where(
                LabDocument.user_id == user_id,
                LabDocument.id == body.document_id,
                LabDocument.status != "confirmed",
            )
            .values(status="confirmed", confirmed_at=now, proposal=None)
            .returning(LabDocument.raw_item_id)
        )
        row = claimed.first()
        if row is None:
            return False
        raw_item_id = row[0]

    source_id = await ensure_source(session, user_id=user_id, source_key=LAB_SOURCE)
    sample_time = datetime(
        body.collected_on.year, body.collected_on.month, body.collected_on.day, tzinfo=UTC
    )
    for item in body.values:
        await session.execute(
            insert(LabResult)
            .values(
                user_id=user_id,
                document_id=body.document_id,
                parameter=item.parameter,
                value=item.value,
                unit=item.unit,
                reference_low=item.reference_low,
                reference_high=item.reference_high,
                collected_on=body.collected_on,
            )
            .on_conflict_do_nothing()
        )
        await session.execute(
            insert(Measurement)
            .values(
                user_id=user_id,
                source_id=source_id,
                metric_type=f"{METRIC_PREFIX}{item.parameter}",
                origin=f"{ORIGIN_PREFIX}{body.document_id}",
                time=sample_time,
                value=item.value,
                unit=item.unit,
                sensitivity=LAB_SENSITIVITY,
                raw_item_id=raw_item_id,
            )
            .on_conflict_do_nothing()
        )
    await report_success(session, user_id=user_id, source_key=LAB_SOURCE)
    return True


async def list_results(
    session: AsyncSession, *, user_id: int, parameter: str | None = None
) -> list[LabResultItem]:
    """Confirmed values over the years, newest first, optionally for one parameter."""
    stmt = select(LabResult).where(LabResult.user_id == user_id)
    if parameter is not None:
        stmt = stmt.where(LabResult.parameter == parameter)
    stmt = stmt.order_by(LabResult.collected_on.desc(), LabResult.parameter).limit(MAX_RESULTS)
    rows = (await session.scalars(stmt)).all()
    return [
        LabResultItem(
            document_id=r.document_id,
            parameter=r.parameter,
            label=PARAMETERS[r.parameter].label if r.parameter in PARAMETERS else r.parameter,
            value=r.value,
            unit=r.unit,
            reference_low=r.reference_low,
            reference_high=r.reference_high,
            collected_on=r.collected_on,
            flag=range_flag(r.value, r.reference_low, r.reference_high),
        )
        for r in rows
    ]
