"""Artificial lab reports for tests. Every name and value is made up."""

import io

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

REPORT_LINES = [
    "Beispiellabor Testhausen - Befund (kuenstliches Testdokument)",
    "Patient: Testperson Muster",
    "Probenentnahme: 14.03.2026",
    "Befunddatum: 16.03.2026",
    "Parameter Ergebnis Einheit Referenzbereich",
    "Hämoglobin 14,8 g/dl 13,5 - 17,5",
    "Hämatokrit 44 % 40 - 52",
    "Leukozyten 6,2 /nl 3,9 - 10,5",
    "Thrombozyten 250 /nl 150 - 380",
    "HbA1c 5,4 % < 5,7",
    "Cholesterin gesamt 231 mg/dl < 200",
    "HDL-Cholesterin 52 mg/dl > 40",
    "Kreatinin 0,9 mg/dl 0,7 - 1,2",
    "Ferritin 12 ng/ml 30 - 400",
    "TSH basal 2,1 mIU/l 0,4 - 4,0",
]

# What the lines above contain after reading (parameter -> value).
EXPECTED_VALUES = {
    "hemoglobin": 14.8,
    "hematocrit": 44.0,
    "leukocytes": 6.2,
    "platelets": 250.0,
    "hba1c": 5.4,
    "cholesterol_total": 231.0,
    "hdl": 52.0,
    "creatinine": 0.9,
    "ferritin": 12.0,
    "tsh": 2.1,
}


def text_pdf(lines: list[str] = REPORT_LINES) -> bytes:
    """PDF with a text layer, like a lab creates it digitally."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setFont("Helvetica", 11)
    y = 800
    for line in lines:
        pdf.drawString(50, y, line)
        y -= 18
    pdf.save()
    return buffer.getvalue()


def scan_image(lines: list[str] = REPORT_LINES, *, angle: float = 0.0) -> Image.Image:
    """Page as an image without any text layer, optionally slightly rotated like a photo."""
    page = Image.new("L", (1240, 900), 255)
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=30)
    y = 40
    for line in lines:
        draw.text((50, y), line, fill=0, font=font)
        y += 50
    if angle:
        page = page.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
    return page


def scan_png(lines: list[str] = REPORT_LINES, *, angle: float = 0.0) -> bytes:
    buffer = io.BytesIO()
    scan_image(lines, angle=angle).save(buffer, format="PNG")
    return buffer.getvalue()


def scan_pdf(lines: list[str] = REPORT_LINES) -> bytes:
    """PDF that only contains a picture of the page (scanned, no text layer)."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.drawImage(ImageReader(scan_image(lines)), 20, 300, width=550, height=400)
    pdf.save()
    return buffer.getvalue()
