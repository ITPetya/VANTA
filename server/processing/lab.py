"""Job handler: read an uploaded lab report locally and keep the values as a proposal.

Idempotent: only a document that is still ``pending`` is changed. A file that cannot be
opened ends as ``unreadable`` (the app offers manual entry). A missing Tesseract installation
is raised so the job is retried or lands in the error queue instead of being lost.
"""

import asyncio

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import get_settings
from server.crypto import Encryptor
from server.db.models import LabDocument, RawItem
from server.ingest.lab import LAB_SENSITIVITY, LabProposal, ProposedValue
from server.processing.lab_parser import (
    PARAMETERS,
    ParsedReport,
    UnreadableDocumentError,
    read_document,
)


def to_proposal(report: ParsedReport) -> LabProposal:
    return LabProposal(
        method=report.method,
        collected_on=report.collected_on,
        values=[
            ProposedValue(
                parameter=v.parameter,
                label=PARAMETERS[v.parameter].label,
                value=v.value,
                unit=v.unit,
                reference_low=v.reference_low,
                reference_high=v.reference_high,
                uncertain=v.uncertain,
                note=v.note,
            )
            for v in report.values
        ],
    )


async def handle_lab(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_item_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_item_id} not found")
    doc = await session.scalar(
        select(LabDocument).where(
            LabDocument.user_id == user_id, LabDocument.raw_item_id == raw_item_id
        )
    )
    if doc is None:
        raise LookupError("lab document not found")
    if doc.status != "pending":
        return
    data = encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    try:
        # Text recognition is CPU heavy and blocking: keep it off the event loop.
        report = await asyncio.to_thread(
            read_document, data, raw.content_type, get_settings().vanta_ocr_language
        )
    except UnreadableDocumentError:
        await session.execute(
            update(LabDocument)
            .where(
                LabDocument.user_id == user_id,
                LabDocument.id == doc.id,
                LabDocument.status == "pending",
            )
            .values(status="unreadable")
        )
        return
    proposal = to_proposal(report)
    # The status condition keeps a confirmation that happened meanwhile (manual entry).
    await session.execute(
        update(LabDocument)
        .where(
            LabDocument.user_id == user_id,
            LabDocument.id == doc.id,
            LabDocument.status == "pending",
        )
        .values(
            status="parsed",
            proposal=encryptor.encrypt(
                user_id, LAB_SENSITIVITY, proposal.model_dump_json().encode()
            ),
        )
    )
