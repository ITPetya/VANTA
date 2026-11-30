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


def positioned_pdf(
    pages: list[list[tuple[float, float, str]]], *, invisible: bool = False
) -> bytes:
    """PDF with text at given positions ``(x, y, text)``, one list per page (y from the bottom)."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    for items in pages:
        text = pdf.beginText()
        if invisible:
            text.setTextRenderMode(3)  # invisible, like the text layer of a scan app
        text.setFont("Helvetica", 11)
        for x, y, line in items:
            text.setTextOrigin(x, y)
            text.textOut(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def column_items(
    left: list[str], right: list[str], *, top: float = 780, step: float = 18
) -> list[tuple[float, float, str]]:
    """Two tables side by side, as on a wide lab report."""
    items = [(40.0, top + step, "Beispiellabor Testhausen (kuenstliches Testdokument)")]
    for i, line in enumerate(left):
        items.append((40.0, top - i * step, line))
    for i, line in enumerate(right):
        items.append((320.0, top - i * step, line))
    return items


def scan_app_pdf(hidden: list[tuple[float, float, str]], lines: list[str] = REPORT_LINES) -> bytes:
    """Full-page picture plus an invisible text layer, like a scan app (Adobe Scan) creates."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.drawImage(ImageReader(scan_image(lines)), 0, 0, width=595.27, height=841.89)
    text = pdf.beginText()
    text.setTextRenderMode(3)
    text.setFont("Helvetica", 11)
    for x, y, line in hidden:
        text.setTextOrigin(x, y)
        text.textOut(line)
    pdf.drawText(text)
    pdf.save()
    return buffer.getvalue()


def ocr_data(rows: list[list[tuple[int, str]]]) -> dict[str, list[object]]:
    """What ``pytesseract.image_to_data`` returns for rows of cells ``(x, text)``."""
    data: dict[str, list[object]] = {
        k: [] for k in ("text", "conf", "left", "top", "width", "height")
    }
    for index, cells in enumerate(rows):
        for x, cell in cells:
            for k, word in enumerate(cell.split()):
                data["text"].append(word)
                data["conf"].append(91)
                data["left"].append(x + k * 90)
                data["top"].append(40 + index * 50)
                data["width"].append(80)
                data["height"].append(30)
    # Tesseract also reports empty boxes for blocks and lines.
    data["text"].append("")
    data["conf"].append(-1)
    for key in ("left", "top", "width", "height"):
        data[key].append(0)
    return data


def single_column_rows(lines: list[str]) -> list[list[tuple[int, str]]]:
    return [[(50, line)] for line in lines]
