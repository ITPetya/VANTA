"""Local reading of lab reports (level 3: runs only on this server, no external API).

Two ways to get text out of a document:

* PDF with a text layer (created digitally by the lab): read directly with pdfplumber.
* Photo or scanned PDF without a text layer: local text recognition with Tesseract (German
  language pack). The image is straightened and its contrast improved first.

The text is then split into values (parameter, value, unit, reference range) and the date of
the sample. Nothing here judges a value: whether it lies outside the reference range is
only marked later, as the report itself does.
"""

import io
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal

import pdfplumber
import pytesseract
from PIL import Image, ImageOps

# Defense against decompression bombs and oversized scans.
MAX_IMAGE_PIXELS = 60_000_000
MAX_PAGES = 10
OCR_TIMEOUT_SECONDS = 90
OCR_RESOLUTION_DPI = 300
# A text layer with fewer characters than this counts as "no text layer" (scan).
MIN_TEXT_LAYER_CHARS = 80
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

Method = Literal["text_layer", "ocr", "none"]
Note = Literal["unit_missing", "unit_differs", "implausible", "no_reference", "qualifier"]


class UnreadableDocumentError(Exception):
    """The file cannot be opened as PDF or image. Retrying does not help."""


class OcrUnavailableError(Exception):
    """Tesseract or its language pack is not installed. A retry may help after setup."""


@dataclass(frozen=True)
class Parameter:
    label: str
    unit: str
    # Plausible range for the value in ``unit``: outside is marked uncertain, not dropped.
    plausible: tuple[float, float]
    synonyms: tuple[str, ...]


# Unified names. The key is what gets stored; synonyms are the spellings seen in reports.
PARAMETERS: dict[str, Parameter] = {
    "hemoglobin": Parameter("Hämoglobin", "g/dL", (3, 25), ("hämoglobin", "haemoglobin", "hb")),
    "hematocrit": Parameter("Hämatokrit", "%", (10, 70), ("hämatokrit", "haematokrit", "hkt")),
    "erythrocytes": Parameter(
        "Erythrozyten", "Mio/µL", (1, 9), ("erythrozyten", "erys", "rbc", "ery")
    ),
    "leukocytes": Parameter(
        "Leukozyten", "Tsd/µL", (0.5, 100), ("leukozyten", "leukos", "wbc", "leuko")
    ),
    "platelets": Parameter(
        "Thrombozyten", "Tsd/µL", (10, 1500), ("thrombozyten", "thrombos", "plt", "thrombo")
    ),
    "mcv": Parameter("MCV", "fL", (50, 150), ("mcv",)),
    "mch": Parameter("MCH", "pg", (10, 50), ("mch",)),
    "mchc": Parameter("MCHC", "g/dL", (20, 45), ("mchc",)),
    "glucose": Parameter(
        "Glukose", "mg/dL", (20, 800), ("glukose nüchtern", "glukose", "glucose", "blutzucker")
    ),
    "hba1c": Parameter("HbA1c", "%", (3, 20), ("hba1c", "hb a1c", "glykohämoglobin")),
    "cholesterol_total": Parameter(
        "Cholesterin gesamt",
        "mg/dL",
        (50, 600),
        ("cholesterin gesamt", "gesamtcholesterin", "gesamt-cholesterin", "cholesterin"),
    ),
    "ldl": Parameter(
        "LDL-Cholesterin", "mg/dL", (10, 500), ("ldl-cholesterin", "ldl cholesterin", "ldl")
    ),
    "hdl": Parameter(
        "HDL-Cholesterin", "mg/dL", (5, 200), ("hdl-cholesterin", "hdl cholesterin", "hdl")
    ),
    "triglycerides": Parameter(
        "Triglyceride", "mg/dL", (10, 3000), ("triglyceride", "triglyzeride")
    ),
    "creatinine": Parameter("Kreatinin", "mg/dL", (0.1, 15), ("kreatinin", "creatinin")),
    "egfr": Parameter(
        "eGFR", "mL/min/1,73m²", (3, 200), ("egfr", "gfr", "glomeruläre filtrationsrate")
    ),
    "urea": Parameter("Harnstoff", "mg/dL", (3, 300), ("harnstoff", "urea")),
    "uric_acid": Parameter("Harnsäure", "mg/dL", (0.5, 20), ("harnsäure", "urat")),
    "alt": Parameter("GPT (ALT)", "U/L", (1, 3000), ("gpt (alt)", "gpt", "alt", "alat")),
    "ast": Parameter("GOT (AST)", "U/L", (1, 3000), ("got (ast)", "got", "ast", "asat")),
    "ggt": Parameter("GGT", "U/L", (1, 3000), ("gamma-gt", "γ-gt", "ggt", "gamma gt")),
    "alp": Parameter("Alkalische Phosphatase", "U/L", (5, 2000), ("alkalische phosphatase", "alp")),
    "bilirubin": Parameter(
        "Bilirubin gesamt",
        "mg/dL",
        (0.05, 40),
        ("bilirubin gesamt", "gesamtbilirubin", "bilirubin"),
    ),
    "sodium": Parameter("Natrium", "mmol/L", (100, 180), ("natrium", "na")),
    "potassium": Parameter("Kalium", "mmol/L", (1.5, 9), ("kalium", "k")),
    "calcium": Parameter("Calcium", "mmol/L", (0.5, 5), ("calcium", "kalzium")),
    "magnesium": Parameter("Magnesium", "mmol/L", (0.2, 3), ("magnesium",)),
    "iron": Parameter("Eisen", "µg/dL", (5, 500), ("eisen", "fe")),
    "ferritin": Parameter("Ferritin", "ng/mL", (1, 5000), ("ferritin",)),
    "transferrin_saturation": Parameter(
        "Transferrinsättigung", "%", (1, 100), ("transferrinsättigung", "transferrin-sättigung")
    ),
    "tsh": Parameter("TSH", "mIU/L", (0.001, 150), ("tsh basal", "tsh")),
    "ft4": Parameter("fT4", "ng/dL", (0.1, 10), ("freies thyroxin", "ft4", "f-t4")),
    "ft3": Parameter("fT3", "pg/mL", (0.5, 20), ("freies trijodthyronin", "ft3", "f-t3")),
    "crp": Parameter("CRP", "mg/L", (0.01, 500), ("c-reaktives protein", "crp")),
    "vitamin_d": Parameter(
        "25-OH-Vitamin D", "ng/mL", (1, 200), ("25-oh-vitamin d", "25-oh vitamin d", "vitamin d")
    ),
    "vitamin_b12": Parameter(
        "Vitamin B12", "pg/mL", (50, 3000), ("vitamin b12", "cobalamin", "holotranscobalamin")
    ),
    "folate": Parameter("Folsäure", "ng/mL", (0.5, 100), ("folsäure", "folat")),
}

# Units seen in reports, lower case and with "µ" for the micro sign, mapped to one spelling.
_UNIT_SPELLINGS = {
    "g/dl": "g/dL",
    "g/l": "g/L",
    "mg/dl": "mg/dL",
    "mg/l": "mg/L",
    "µg/dl": "µg/dL",
    "µg/l": "µg/L",
    "ng/ml": "ng/mL",
    "ng/dl": "ng/dL",
    "pg/ml": "pg/mL",
    "mmol/l": "mmol/L",
    "µmol/l": "µmol/L",
    "u/l": "U/L",
    "iu/l": "U/L",
    "miu/l": "mIU/L",
    "mu/l": "mIU/L",
    "µiu/ml": "mIU/L",
    "µu/ml": "mIU/L",
    "mio/µl": "Mio/µL",
    "mio/ul": "Mio/µL",
    "/pl": "Mio/µL",
    "tsd/µl": "Tsd/µL",
    "tsd/ul": "Tsd/µL",
    "/nl": "Tsd/µL",
    "g/nl": "Tsd/µL",
    "fl": "fL",
    "pg": "pg",
    "%": "%",
    "ml/min/1,73m²": "mL/min/1,73m²",
    "ml/min/1.73m²": "mL/min/1,73m²",
    "ml/min": "mL/min/1,73m²",
}

_NUMBER = r"\d+(?:[.,]\d+)?"
_VALUE_RE = re.compile(rf"(?P<q>[<>≤≥]\s*)?(?P<num>{_NUMBER})")
_RANGE_RE = re.compile(rf"(?P<lo>{_NUMBER})\s*[-–—]\s*(?P<hi>{_NUMBER})")
_UPPER_RE = re.compile(rf"[<≤]\s*(?P<hi>{_NUMBER})")
_LOWER_RE = re.compile(rf"[>≥]\s*(?P<lo>{_NUMBER})")
_TOKEN_RE = re.compile(r"[^\s]+")

_DATE_KEYS = (
    r"(?:abnahme|entnahme|probenentnahme|probendatum|probenahme)",
    r"(?:eingang|eingangsdatum|auftragsdatum)",
    r"(?:befund|befunddatum|berichtsdatum|datum)",
)
_DATE_RE = r"\D{0,40}?(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{4}|\d{2})\b"
_DATE_PATTERNS = tuple(re.compile(key + _DATE_RE, re.IGNORECASE) for key in _DATE_KEYS)
_DATE_ISO_RE = re.compile(
    r"(?:" + "|".join(_DATE_KEYS) + r")\D{0,40}?(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedValue:
    parameter: str
    value: float
    unit: str
    reference_low: float | None
    reference_high: float | None
    uncertain: bool
    note: Note | None


@dataclass(frozen=True)
class ParsedReport:
    method: Method
    collected_on: date | None
    values: list[ParsedValue] = field(default_factory=list)


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("μ", "µ")).strip()


def _synonym_table() -> list[tuple[str, str]]:
    pairs = [(syn, key) for key, p in PARAMETERS.items() for syn in p.synonyms]
    # Longest first: "hdl-cholesterin" must win over "hdl", "cholesterin gesamt" over "cholesterin".
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


_SYNONYMS = _synonym_table()


def _match_parameter(line: str) -> tuple[str, str] | None:
    """Parameter key and the rest of the line, if the line starts with a known name."""
    lowered = line.lower()
    for synonym, key in _SYNONYMS:
        if lowered.startswith(synonym):
            rest = line[len(synonym) :]
            # Whole word only: "Hb" must not match the start of "HbA1c" or "Hbx".
            if rest[:1].isalnum():
                continue
            return key, rest
    return None


def _find_unit(rest: str) -> tuple[str | None, str]:
    """Unit after the value (known spelling, or anything with a slash) and the text behind it."""
    for token in _TOKEN_RE.finditer(rest):
        raw = token.group(0).strip("()[];:")
        canonical = _UNIT_SPELLINGS.get(raw.lower())
        if canonical is not None:
            return canonical, rest[token.end() :]
        if "/" in raw and re.search(r"[A-Za-zµ]", raw) and not _RANGE_RE.fullmatch(raw):
            return raw[:32], rest[token.end() :]
    return None, rest


def _parse_line(line: str, source: Method) -> ParsedValue | None:
    matched = _match_parameter(_normalize(line))
    if matched is None:
        return None
    key, rest = matched
    value_match = _VALUE_RE.search(rest)
    if value_match is None:
        return None
    value = _number(value_match.group("num"))
    after = rest[value_match.end() :]
    unit, tail = _find_unit(after)
    low: float | None = None
    high: float | None = None
    # Reference range stands behind the unit (or behind the value if the unit is missing).
    search_in = tail if unit is not None else after
    range_match = _RANGE_RE.search(search_in)
    if range_match is not None:
        low, high = _number(range_match.group("lo")), _number(range_match.group("hi"))
        if low > high:
            low = high = None
    else:
        upper = _UPPER_RE.search(search_in)
        lower = _LOWER_RE.search(search_in)
        high = _number(upper.group("hi")) if upper else None
        low = _number(lower.group("lo")) if lower else None

    parameter = PARAMETERS[key]
    note: Note | None = None
    if unit is None:
        note = "unit_missing"
    elif unit != parameter.unit:
        note = "unit_differs"
    elif not parameter.plausible[0] <= value <= parameter.plausible[1]:
        note = "implausible"
    elif value_match.group("q"):
        note = "qualifier"
    elif source == "ocr" and low is None and high is None:
        # Text recognition errs most often in the digits; without a reference to compare
        # the user should look at the value.
        note = "no_reference"
    return ParsedValue(
        parameter=key,
        value=value,
        unit=unit or parameter.unit,
        reference_low=low,
        reference_high=high,
        uncertain=note is not None,
        note=note,
    )


def _to_date(day: str, month: str, year: str) -> date | None:
    y = int(year)
    if y < 100:
        y += 2000
    try:
        found = date(y, int(month), int(day))
    except ValueError:
        return None
    today = datetime.now(UTC).date()
    return found if date(1950, 1, 1) <= found <= today else None


def parse_text(text: str, method: Method) -> ParsedReport:
    """Values and sample date from the text of a report. Unknown lines are ignored."""
    values: list[ParsedValue] = []
    seen: set[str] = set()
    for line in text.splitlines():
        parsed = _parse_line(line, method)
        # First occurrence wins (a second page often repeats a header or summary).
        if parsed is not None and parsed.parameter not in seen:
            seen.add(parsed.parameter)
            values.append(parsed)

    collected_on: date | None = None
    for pattern in _DATE_PATTERNS:
        for found in pattern.finditer(text):
            collected_on = _to_date(found.group("d"), found.group("m"), found.group("y"))
            if collected_on is not None:
                break
        if collected_on is not None:
            break
    if collected_on is None:
        for found in _DATE_ISO_RE.finditer(text):
            collected_on = _to_date(found.group("d"), found.group("m"), found.group("y"))
            if collected_on is not None:
                break
    return ParsedReport(method=method, collected_on=collected_on, values=values)


def _guess_angle(gray: Image.Image) -> float:
    """Rotation (degrees, counterclockwise) that makes the text lines horizontal.

    Projection profile: when lines are horizontal, the row sums of the ink pixels vary most.
    """
    small = gray.copy()
    small.thumbnail((500, 500))
    ink = small.point(lambda p: 255 if p < 128 else 0)
    best_angle, best_score = 0.0, -1.0
    for step in range(-10, 11):
        angle = step * 0.5
        rotated = ink.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        rows = rotated.resize((1, rotated.height), Image.Resampling.BOX).tobytes()
        mean = sum(rows) / len(rows)
        score = sum((v - mean) ** 2 for v in rows)
        if score > best_score:
            best_angle, best_score = angle, score
    return best_angle


def preprocess_image(image: Image.Image) -> Image.Image:
    """Straighten, convert to gray, improve contrast, enlarge small images."""
    upright = ImageOps.exif_transpose(image)
    gray = ImageOps.autocontrast(upright.convert("L"), cutoff=1)
    angle = _guess_angle(gray)
    if abs(angle) >= 0.5:
        gray = gray.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    if gray.width < 1600:
        factor = 1600 / gray.width
        gray = gray.resize((1600, round(gray.height * factor)), Image.Resampling.LANCZOS)
    return gray


def ocr_images(images: list[Image.Image], language: str) -> str:
    """Local text recognition (Tesseract). Needs the language pack, e.g. ``deu``."""
    pages: list[str] = []
    try:
        for image in images:
            pages.append(
                pytesseract.image_to_string(
                    preprocess_image(image),
                    lang=language,
                    config="--psm 6",
                    timeout=OCR_TIMEOUT_SECONDS,
                )
            )
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError) as exc:
        # Missing binary or language pack: an installation problem, not a bad document.
        raise OcrUnavailableError(type(exc).__name__) from exc
    return "\n".join(pages)


def _open_image(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise UnreadableDocumentError("image too large")
        image.load()
    except UnreadableDocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for broken files
        raise UnreadableDocumentError(type(exc).__name__) from exc
    return image


def _read_pdf(data: bytes, language: str) -> tuple[str, Method]:
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            pages = pdf.pages[:MAX_PAGES]
            text = "\n".join((page.extract_text() or "") for page in pages)
            if len(text.strip()) >= MIN_TEXT_LAYER_CHARS:
                return text, "text_layer"
            images = [page.to_image(resolution=OCR_RESOLUTION_DPI).original for page in pages]
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many types for broken files
        raise UnreadableDocumentError(type(exc).__name__) from exc
    return ocr_images(images, language), "ocr"


def read_document(data: bytes, content_type: str, language: str = "deu") -> ParsedReport:
    """Read a document completely locally and return the recognised values."""
    if content_type == "application/pdf":
        text, method = _read_pdf(data, language)
    else:
        text, method = ocr_images([_open_image(data)], language), "ocr"
    return parse_text(text, method)
