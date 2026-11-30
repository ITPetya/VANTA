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
from server.db.models import LabDocument, LabDocumentPage, RawItem
from server.ingest.lab import (
    LAB_SENSITIVITY,
    LabProposal,
    PageInfo,
    ProposedUnrecognized,
    ProposedValue,
    load_synonyms,
)
from server.processing.lab_parser import (
    PARAMETERS,
    ParsedReport,
    UnreadableDocumentError,
    read_documents,
)


def to_proposal(report: ParsedReport) -> LabProposal:
    return LabProposal(
        method=report.method,
        collected_on=report.collected_on,
        values=[
            ProposedValue(
                parameter=v.parameter,
                label=v.label or PARAMETERS[v.parameter].label,
                value=v.value,
                unit=v.unit,
                reference_low=v.reference_low,
                reference_high=v.reference_high,
                uncertain=v.uncertain,
                note=v.note,
            )
            for v in report.values
        ],
        unrecognized=[
            ProposedUnrecognized(
                label=u.label[:100],
                value=u.value,
                unit=u.unit,
                reference_low=u.reference_low,
                reference_high=u.reference_high,
                raw_text=u.raw_text,
                page=u.page,
            )
            for u in report.unrecognized
        ],
        pages=[
            PageInfo(
                page=p.page,
                method=p.method,
                scan_app=p.scan_app,
                recognized=p.recognized,
                unrecognized=p.unrecognized,
                other_recognized=p.other_recognized,
            )
            for p in report.pages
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
    parts = [(encryptor.decrypt(user_id, raw.sensitivity, raw.payload), raw.content_type)]
    # Further photos of the same document, in page order.
    extra = await session.execute(
        select(RawItem)
        .join(
            LabDocumentPage,
            (LabDocumentPage.user_id == RawItem.user_id)
            & (LabDocumentPage.raw_item_id == RawItem.id),
        )
        .where(LabDocumentPage.user_id == user_id, LabDocumentPage.document_id == doc.id)
        .order_by(LabDocumentPage.page)
    )
    for page in extra.scalars():
        parts.append(
            (encryptor.decrypt(user_id, page.sensitivity, page.payload), page.content_type)
        )
    synonyms = await load_synonyms(session, user_id=user_id)
    try:
        # Text recognition is CPU heavy and blocking: keep it off the event loop.
        report = await asyncio.to_thread(
            read_documents, parts, get_settings().vanta_ocr_language, synonyms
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
