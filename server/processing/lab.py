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
from server.db.models import LabCustomParameter, LabDocument, LabSynonym, RawItem
from server.ingest.lab import (
    LAB_SENSITIVITY,
    MAX_UNRECOGNIZED,
    MAX_VALUES,
    LabProposal,
    ProposedPage,
    ProposedUnrecognized,
    ProposedValue,
)
from server.processing.lab_parameters import PARAMETERS, Parameter
from server.processing.lab_parser import (
    ParsedReport,
    UnreadableDocumentError,
    UserCatalog,
    read_document,
)

# Own parameters have no known range: everything is plausible.
CUSTOM_RANGE = (0.0, 1_000_000.0)


async def load_catalog(session: AsyncSession, user_id: int) -> UserCatalog:
    """The spellings and own parameters this user taught the reader."""
    synonyms = {
        row.text: row.parameter
        for row in await session.scalars(select(LabSynonym).where(LabSynonym.user_id == user_id))
    }
    custom = {
        row.parameter: Parameter(row.label, row.unit, CUSTOM_RANGE, (), "Eigene")
        for row in await session.scalars(
            select(LabCustomParameter).where(LabCustomParameter.user_id == user_id)
        )
    }
    # A spelling pointing to a parameter that no longer exists is not used.
    usable = {t: k for t, k in synonyms.items() if k in PARAMETERS or k in custom}
    return UserCatalog(synonyms=usable, custom=custom)


def to_proposal(report: ParsedReport) -> LabProposal:
    values = report.values[:MAX_VALUES]
    unrecognized = report.unrecognized[:MAX_UNRECOGNIZED]
    return LabProposal(
        method=report.method,
        collected_on=report.collected_on,
        values=[
            ProposedValue(
                parameter=v.parameter,
                label=v.label,
                value=v.value,
                unit=v.unit,
                reference_low=v.reference_low,
                reference_high=v.reference_high,
                uncertain=v.uncertain,
                note=v.note,
            )
            for v in values
        ],
        unrecognized=[
            ProposedUnrecognized(
                text=u.text,
                label=u.label,
                value=u.value,
                unit=u.unit,
                reference_low=u.reference_low,
                reference_high=u.reference_high,
                qualifier=u.qualifier,
                page=u.page,
                suggested_key=u.suggested_key,
            )
            for u in unrecognized
        ],
        pages=[
            ProposedPage(
                number=p.number,
                method=p.method,
                lines=p.lines,
                recognized=p.recognized,
                unrecognized=p.unrecognized,
                scan_app=p.scan_app,
            )
            for p in report.pages
        ],
        pages_total=report.pages_total,
        truncated=len(values) < len(report.values) or len(unrecognized) < len(report.unrecognized),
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
    catalog = await load_catalog(session, user_id)
    try:
        # Text recognition is CPU heavy and blocking: keep it off the event loop.
        report = await asyncio.to_thread(
            read_document, data, raw.content_type, get_settings().vanta_ocr_language, catalog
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
