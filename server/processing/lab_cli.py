"""Server command to see how a lab report was read (see docs/LABOR.md).

python -m server.processing.lab_cli explain <document-id>

Per page: which way was used (text layer or text recognition), the lines that were read and
what became of each. Console only: the text of a report is level 3 and stays on this server,
the command prints nothing to any other place and the app never gets these lines.
"""

import argparse
import asyncio
import sys
from uuid import UUID

from sqlalchemy import select

from server.config import get_settings
from server.crypto import get_encryptor
from server.db.models import LabDocument, RawItem
from server.db.session import get_session_factory
from server.processing.lab import load_catalog
from server.processing.lab_parser import DocumentRead, read_pages

_MARKS = {"known": "Wert", "unrecognized": "NICHT ERKANNT", "ignored": "-"}
_WAYS = {"text_layer": "Textebene", "ocr": "Texterkennung (OCR)"}


def format_explanation(document: DocumentRead) -> str:
    """Plain text: per page the way, the counts and every line with its outcome."""
    out: list[str] = [f"Seiten im Dokument: {document.pages_total}, gelesen: {len(document.pages)}"]
    for page in document.pages:
        report = page.report
        out.append("")
        out.append(
            f"Seite {report.number}: {_WAYS[report.method]}, {report.lines} Zeilen, "
            f"{report.recognized} Werte, {report.unrecognized} nicht erkannt"
        )
        if report.scan_app:
            tried = ", ".join(f"{_WAYS[way]}: {count}" for way, count in page.alternatives.items())
            out.append(
                "  Scan mit Textebene erkannt, beide Wege gerechnet"
                + (
                    f" ({tried}), der mit mehr Werten gilt"
                    if tried
                    else " (Texterkennung nicht verfügbar)"
                )
            )
        for outcome in page.parse.outcomes:
            detail = f" [{outcome.parameter}]" if outcome.parameter else ""
            out.append(f"  {_MARKS[outcome.kind]:<14}{detail} {outcome.text}")
    return "\n".join(out)


async def explain(document_id: UUID) -> int:
    factory = get_session_factory()
    encryptor = get_encryptor()
    language = get_settings().vanta_ocr_language
    async with factory() as session:
        docs = (
            await session.scalars(select(LabDocument).where(LabDocument.id == document_id))
        ).all()
        if not docs:
            print("Kein Dokument mit dieser ID.", file=sys.stderr)
            return 1
        for doc in docs:
            if doc.raw_item_id is None:
                print("Dieses Dokument ist eine manuelle Eingabe, es gibt nichts zu lesen.")
                continue
            raw = await session.scalar(
                select(RawItem).where(RawItem.user_id == doc.user_id, RawItem.id == doc.raw_item_id)
            )
            if raw is None:
                print("Das Original fehlt.", file=sys.stderr)
                return 1
            data = encryptor.decrypt(doc.user_id, raw.sensitivity, raw.payload)
            catalog = await load_catalog(session, doc.user_id)
            document = await asyncio.to_thread(
                read_pages, data, raw.content_type, language, catalog
            )
            print(f"Nutzer {doc.user_id}, Dokument {doc.id}, Status {doc.status}")
            print(format_explanation(document))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.lab_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("explain", help="show how a document was read")
    one.add_argument("document_id", type=UUID)
    args = parser.parse_args()
    return asyncio.run(explain(args.document_id))


if __name__ == "__main__":
    raise SystemExit(main())
