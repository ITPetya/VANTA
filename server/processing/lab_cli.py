"""Server command to see how a lab report was read (see docs/LABOR.md).

python -m server.processing.lab_cli explain <document-id>

Reads the stored original again and prints per page which way was taken (text layer or text
recognition), every line that was read and what became of it. The plain text only goes to
this console; it is never logged, stored or sent anywhere.
"""

import argparse
import asyncio
import sys
from uuid import UUID

from sqlalchemy import select

from server.config import get_settings
from server.crypto import get_encryptor
from server.db.models import LabDocument, LabDocumentPage, RawItem
from server.db.session import get_session_factory
from server.ingest.lab import load_synonyms
from server.processing.lab_parser import ParsedReport, read_documents

METHOD_NAMES = {"text_layer": "Textebene", "ocr": "Texterkennung (OCR)"}
OUTCOME_NAMES = {"recognized": "erkannt", "unrecognized": "NICHT ERKANNT", "ignored": "ignoriert"}


def format_report(report: ParsedReport) -> str:
    """Console text for a reading: one block per page."""
    out: list[str] = []
    for page in report.pages:
        way = METHOD_NAMES[page.method]
        extra = ""
        if page.scan_app:
            extra = (
                f", Scan-App-PDF: beide Wege gerechnet, der andere Weg erkannte "
                f"{page.other_recognized} Werte"
            )
        out.append(
            f"=== Seite {page.page}: {way}{extra} "
            f"(Zeichen der Textebene: {page.layer_chars}, erkannt: {page.recognized}, "
            f"nicht erkannt: {page.unrecognized}) ==="
        )
        for line in page.lines:
            detail = f" -> {line.parameter}" if line.parameter else ""
            out.append(f"[{OUTCOME_NAMES[line.outcome]}{detail}] {line.text}")
    out.append(f"Abnahmedatum: {report.collected_on or 'nicht gefunden'}")
    return "\n".join(out)


async def explain(document_id: UUID) -> int:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        docs = (
            await session.scalars(select(LabDocument).where(LabDocument.id == document_id))
        ).all()
        if not docs:
            print("Dokument nicht gefunden.")
            return 1
        for doc in docs:
            if doc.raw_item_id is None:
                print("Dieses Dokument ist eine manuelle Eingabe, es gibt keine Datei.")
                continue
            first = await session.scalar(
                select(RawItem).where(RawItem.user_id == doc.user_id, RawItem.id == doc.raw_item_id)
            )
            more = (
                await session.scalars(
                    select(RawItem)
                    .join(
                        LabDocumentPage,
                        (LabDocumentPage.user_id == RawItem.user_id)
                        & (LabDocumentPage.raw_item_id == RawItem.id),
                    )
                    .where(
                        LabDocumentPage.user_id == doc.user_id,
                        LabDocumentPage.document_id == doc.id,
                    )
                    .order_by(LabDocumentPage.page)
                )
            ).all()
            if first is None:
                print("Original fehlt.")
                return 1
            parts = [
                (encryptor.decrypt(doc.user_id, item.sensitivity, item.payload), item.content_type)
                for item in (first, *more)
            ]
            synonyms = await load_synonyms(session, user_id=doc.user_id)
            report = await asyncio.to_thread(
                read_documents, parts, get_settings().vanta_ocr_language, synonyms
            )
            print(f"Status: {doc.status}, Seiten: {len(parts)} Datei(en)")
            print(format_report(report))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.lab_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("explain", help="show how a document was read, page by page")
    one.add_argument("document_id", type=UUID)
    args = parser.parse_args(argv)
    return asyncio.run(explain(args.document_id))


if __name__ == "__main__":
    sys.exit(main())
