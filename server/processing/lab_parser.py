"""Local reading of lab reports (level 3: runs only on this server, no external API).

Per page there are two ways to get text out of a document:

* PDF page with a text layer (created digitally by the lab): the words with their positions
  are read with pdfplumber.
* Photo or scanned page without a (usable) text layer: local text recognition with Tesseract
  (German language pack), again with word positions. The image is straightened and its
  contrast improved first.

The way is chosen for each page, not for the whole document. Scan apps (a full-page picture
with an invisible text layer on top) often store the words in a mixed order or leave single
pages incomplete: for such pages both ways are computed and the one with more values wins.

From the words, text lines are put together by position (``lab_layout``: rows, two columns),
a name wrapped onto the next line is joined again, and every line is turned into a value
(known parameter, unit, reference range) or, if it looks like "name, number, unit" but no
parameter is known for it, into an unrecognised value that the user decides about. Nothing
is dropped silently. Nothing here judges a value: whether it lies outside the reference
range is only marked later, as the report itself does.
"""

import io
import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal

import pdfplumber
import pytesseract
from PIL import Image, ImageOps

from server.processing.lab_layout import Word, build_lines
from server.processing.lab_parameters import CUSTOM_PREFIX, PARAMETERS, Parameter

__all__ = ["PARAMETERS", "Parameter"]

# Defense against decompression bombs and oversized scans.
MAX_IMAGE_PIXELS = 60_000_000
MAX_PAGES = 30
OCR_TIMEOUT_SECONDS = 90
OCR_RESOLUTION_DPI = 300
# A page with fewer characters in its text layer counts as "no text layer" (scan).
MIN_TEXT_LAYER_CHARS = 20
# A picture covering this share of the page marks a scan (also with an invisible text layer).
SCAN_IMAGE_SHARE = 0.8
MAX_LABEL_LENGTH = 80
MAX_LABEL_WORDS = 8
MAX_UNRECOGNIZED_TEXT = 200
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

PageMethod = Literal["text_layer", "ocr"]
Method = Literal["text_layer", "ocr", "mixed", "none"]
Note = Literal["unit_missing", "unit_differs", "implausible", "no_reference", "qualifier"]
LineKind = Literal["known", "unrecognized", "ignored"]


class UnreadableDocumentError(Exception):
    """The file cannot be opened as PDF or image. Retrying does not help."""


class OcrUnavailableError(Exception):
    """Tesseract or its language pack is not installed. A retry may help after setup."""


# Units seen in reports, lower case and with "µ" for the micro sign, mapped to one spelling.
_UNIT_SPELLINGS = {
    "g/dl": "g/dL",
    "g/l": "g/L",
    "mg/dl": "mg/dL",
    "mg/l": "mg/L",
    "mg/g": "mg/g",
    "µg/dl": "µg/dL",
    "µg/l": "µg/L",
    "ug/dl": "µg/dL",
    "ug/l": "µg/L",
    "mcg/dl": "µg/dL",
    "ng/ml": "ng/mL",
    "ng/dl": "ng/dL",
    "ng/l": "ng/L",
    "pg/ml": "pg/mL",
    "µg/ml": "µg/mL",
    "mmol/l": "mmol/L",
    "mmol/mol": "mmol/mol",
    "µmol/l": "µmol/L",
    "umol/l": "µmol/L",
    "nmol/l": "nmol/L",
    "pmol/l": "pmol/L",
    "u/l": "U/L",
    "u/ml": "U/mL",
    "iu/l": "U/L",
    "iu/ml": "IU/mL",
    "ku/l": "kU/L",
    "miu/l": "mIU/L",
    "miu/ml": "mIU/mL",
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
    "10^3/µl": "Tsd/µL",
    "10^6/µl": "Mio/µL",
    "fl": "fL",
    "pg": "pg",
    "%": "%",
    "s": "s",
    "sek": "s",
    "sek.": "s",
    "mm/h": "mm/h",
    "mm/1h": "mm/h",
    "mosm/kg": "mOsm/kg",
    "ratio": "Ratio",
    "ml/min/1,73m²": "mL/min/1,73m²",
    "ml/min/1.73m²": "mL/min/1,73m²",
    "ml/min/1,73": "mL/min/1,73m²",
    "ml/min": "mL/min/1,73m²",
}
# Spellings that differ only by case from another unit ("G/l" giga per litre, "g/l" grams).
_CASE_UNITS = {
    "G/l": "Tsd/µL",
    "G/L": "Tsd/µL",
    "Gpt/l": "Tsd/µL",
    "T/l": "Mio/µL",
    "T/L": "Mio/µL",
    "Tpt/l": "Mio/µL",
}
# Reports of absolute white cell counts use mL/min only for the eGFR; the clearance keeps it.
_UNITS_KEEPING_ML_MIN = {"creatinine_clearance"}

_NUMBER = r"\d+(?:[.,]\d+)?"
_VALUE_RE = re.compile(rf"(?P<q>[<>≤≥]\s*)?(?P<num>{_NUMBER})")
_RANGE_RE = re.compile(rf"(?P<lo>{_NUMBER})\s*[-–—]\s*(?P<hi>{_NUMBER})")
_UPPER_RE = re.compile(rf"[<≤]\s*(?P<hi>{_NUMBER})")
_LOWER_RE = re.compile(rf"[>≥]\s*(?P<lo>{_NUMBER})")
_TOKEN_RE = re.compile(r"[^\s]+")
# Candidate for an unknown value: name, then a number that stands alone, then the unit.
_NUMBER_TOKEN_RE = re.compile(rf"(?<!\S)(?P<q>[<>≤≥]\s*)?(?P<num>{_NUMBER})(?!\S)")
_STARTS_WITH_NUMBER_RE = re.compile(rf"^\s*[<>≤≥]?\s*{_NUMBER}")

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
    label: str
    value: float
    unit: str
    reference_low: float | None
    reference_high: float | None
    uncertain: bool
    note: Note | None
    page: int = 0


@dataclass(frozen=True)
class UnrecognizedValue:
    """A line that looks like "name, number, unit" but matches no known parameter."""

    # The line as read (shortened), so the user can compare with the report.
    text: str
    label: str
    value: float
    unit: str
    reference_low: float | None
    reference_high: float | None
    qualifier: bool
    page: int
    # Key under which the value is stored if the user adopts it with its own name.
    suggested_key: str


@dataclass(frozen=True)
class LineOutcome:
    text: str
    kind: LineKind
    parameter: str | None = None


@dataclass(frozen=True)
class PageParse:
    values: list[ParsedValue]
    unrecognized: list[UnrecognizedValue]
    outcomes: list[LineOutcome]

    @property
    def found(self) -> int:
        return len(self.values) + len(self.unrecognized)


@dataclass(frozen=True)
class PageReport:
    number: int
    method: PageMethod
    lines: int
    recognized: int
    unrecognized: int
    # A full-page picture with a text layer on top (scan app): both ways were tried.
    scan_app: bool


@dataclass(frozen=True)
class ParsedReport:
    method: Method
    collected_on: date | None
    values: list[ParsedValue] = field(default_factory=list)
    unrecognized: list[UnrecognizedValue] = field(default_factory=list)
    pages: list[PageReport] = field(default_factory=list)
    pages_total: int = 0


@dataclass(frozen=True)
class UserCatalog:
    """What the user taught the parser: own spellings and own parameters."""

    # Normalised spelling (lower case) to parameter key.
    synonyms: Mapping[str, str] = field(default_factory=dict)
    custom: Mapping[str, Parameter] = field(default_factory=dict)


EMPTY_CATALOG = UserCatalog()


@dataclass(frozen=True)
class PageRead:
    """One page as read: the lines and what became of them (for the report and ``explain``)."""

    report: PageReport
    lines: list[str]
    parse: PageParse
    # Number of values found per way, for pages where both ways were tried.
    alternatives: dict[PageMethod, int]


@dataclass(frozen=True)
class DocumentRead:
    pages: list[PageRead]
    pages_total: int


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def normalize_label(text: str) -> str:
    """Spelling as stored for remembered names: one space, lower case, micro sign unified."""
    return re.sub(r"\s+", " ", text.replace("μ", "µ")).strip().lower()


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("μ", "µ")).strip()


def custom_key(label: str) -> str:
    """Storage key for a parameter the user names himself: ``custom_`` and an ASCII slug."""
    folded = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "_", folded.lower()).strip("_")[:40].strip("_")
    return f"{CUSTOM_PREFIX}{slug or 'wert'}"


class _Matcher:
    """Spellings of the built-in and the user's parameters, longest first."""

    def __init__(self, catalog: UserCatalog) -> None:
        table: dict[str, list[str]] = {}
        for key, p in PARAMETERS.items():
            for synonym in p.synonyms:
                table.setdefault(synonym, []).append(key)
        for text, key in catalog.synonyms.items():
            # The user's own spelling wins over a built-in one.
            table[normalize_label(text)] = [key]
        # Longest first: "hdl-cholesterin" must win over "hdl", "cholesterin gesamt" over
        # "cholesterin".
        self.table = sorted(table.items(), key=lambda item: len(item[0]), reverse=True)
        self.parameters: dict[str, Parameter] = {**PARAMETERS, **catalog.custom}

    def match(self, line: str) -> tuple[list[str], str] | None:
        """Parameter keys and the rest of the line, if the line starts with a known name."""
        lowered = line.lower()
        for synonym, keys in self.table:
            if not lowered.startswith(synonym):
                continue
            rest = line[len(synonym) :]
            # Whole word only: "Hb" must not match the start of "HbA1c" or "Hbx".
            if rest[:1].isalnum():
                continue
            # Very short names ("K", "Na") only when a space follows, not in "K-Wert".
            if len(synonym) <= 2 and rest[:1] not in {"", " "}:
                continue
            return keys, rest
        return None

    def choose(self, keys: list[str], unit: str | None) -> str:
        """Among parameters sharing a spelling the unit of the report decides."""
        if len(keys) > 1 and unit is not None:
            for key in keys:
                if self.parameters[key].unit == unit:
                    return key
        return keys[0]


def _find_unit(rest: str) -> tuple[str | None, str]:
    """Unit after the value (known spelling, or anything with a slash) and the text behind it."""
    for token in _TOKEN_RE.finditer(rest):
        unit = _token_unit(token.group(0))
        if unit is not None:
            return unit, rest[token.end() :]
    return None, rest


def _token_unit(token: str) -> str | None:
    raw = token.strip("()[];:")
    canonical = _CASE_UNITS.get(raw) or _UNIT_SPELLINGS.get(raw.lower())
    if canonical is not None:
        return canonical
    if "/" in raw and re.search(r"[A-Za-zµ]", raw) and not _RANGE_RE.fullmatch(raw):
        return raw[:32]
    return None


def _reference(text: str) -> tuple[float | None, float | None]:
    range_match = _RANGE_RE.search(text)
    if range_match is not None:
        low, high = _number(range_match.group("lo")), _number(range_match.group("hi"))
        return (None, None) if low > high else (low, high)
    upper = _UPPER_RE.search(text)
    lower = _LOWER_RE.search(text)
    return (
        _number(lower.group("lo")) if lower else None,
        _number(upper.group("hi")) if upper else None,
    )


def _parse_known(matcher: _Matcher, line: str, source: PageMethod, page: int) -> ParsedValue | None:
    matched = matcher.match(line)
    if matched is None:
        return None
    keys, rest = matched
    value_match = _VALUE_RE.search(rest)
    if value_match is None:
        return None
    value = _number(value_match.group("num"))
    after = rest[value_match.end() :]
    unit, tail = _find_unit(after)
    key = matcher.choose(keys, unit)
    # Reference range stands behind the unit (or behind the value if the unit is missing).
    low, high = _reference(tail if unit is not None else after)

    parameter = matcher.parameters[key]
    if unit is not None and unit == "mL/min/1,73m²" and key in _UNITS_KEEPING_ML_MIN:
        unit = "mL/min"
    note: Note | None = None
    if unit is None:
        # Ratios have no unit: nothing is missing there.
        note = None if parameter.unit == "Ratio" else "unit_missing"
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
        label=parameter.label,
        value=value,
        unit=unit or parameter.unit,
        reference_low=low,
        reference_high=high,
        uncertain=note is not None,
        note=note,
        page=page,
    )


def _parse_unrecognized(line: str, page: int) -> UnrecognizedValue | None:
    """ "Name number unit" without a known name. The unit has to follow the number directly,
    so dates, page numbers and addresses do not qualify."""
    for number in _NUMBER_TOKEN_RE.finditer(line):
        label = line[: number.start()].strip().rstrip(":;,.-– ").strip()
        if not 2 <= len(label) <= MAX_LABEL_LENGTH or len(label.split()) > MAX_LABEL_WORDS:
            continue
        if not unicodedata.category(label[0]).startswith("L"):
            continue
        after = line[number.end() :]
        first = _TOKEN_RE.match(after.lstrip())
        unit = _token_unit(first.group(0)) if first else None
        if unit is None:
            continue
        tail = after.lstrip()[first.end() :] if first else ""
        low, high = _reference(tail)
        return UnrecognizedValue(
            text=line[:MAX_UNRECOGNIZED_TEXT],
            label=label,
            value=_number(number.group("num")),
            unit=unit,
            reference_low=low,
            reference_high=high,
            qualifier=bool(number.group("q")),
            page=page,
            suggested_key=custom_key(label),
        )
    return None


def _classify(
    matcher: _Matcher, line: str, source: PageMethod, page: int
) -> ParsedValue | UnrecognizedValue | None:
    text = _normalize(line)
    return _parse_known(matcher, text, source, page) or _parse_unrecognized(text, page)


def _kind(result: ParsedValue | UnrecognizedValue | None) -> LineKind:
    if isinstance(result, ParsedValue):
        return "known"
    return "ignored" if result is None else "unrecognized"


def parse_lines(
    lines: list[str],
    source: PageMethod,
    catalog: UserCatalog = EMPTY_CATALOG,
    page: int = 1,
) -> PageParse:
    """Values of the text lines of one page. A name that is wrapped onto the next line is
    joined with it, if that gives a value the two lines do not give alone."""
    matcher = _Matcher(catalog)
    values: list[ParsedValue] = []
    unrecognized: list[UnrecognizedValue] = []
    outcomes: list[LineOutcome] = []
    seen_params: set[str] = set()
    seen_unknown: set[tuple[str, float, str]] = set()
    clean = [_normalize(line) for line in lines if line.strip()]
    i = 0
    while i < len(clean):
        text = clean[i]
        result = _classify(matcher, text, source, page)
        if (
            result is None
            and i + 1 < len(clean)
            and len(text) <= 60
            and not text.endswith(":")
            and not _STARTS_WITH_NUMBER_RE.match(text)
        ):
            following = clean[i + 1]
            joined = _classify(matcher, f"{text} {following}", source, page)
            alone = _kind(_classify(matcher, following, source, page))
            if (isinstance(joined, ParsedValue) and alone != "known") or (
                isinstance(joined, UnrecognizedValue) and alone == "ignored"
            ):
                text, result = f"{text} {following}", joined
                i += 1
        i += 1
        if isinstance(result, ParsedValue):
            # First occurrence wins (a second page often repeats a header or summary).
            if result.parameter in seen_params:
                outcomes.append(LineOutcome(text, "ignored", result.parameter))
                continue
            seen_params.add(result.parameter)
            values.append(result)
            outcomes.append(LineOutcome(text, "known", result.parameter))
        elif isinstance(result, UnrecognizedValue):
            marker = (result.label.lower(), result.value, result.unit)
            if marker in seen_unknown:
                outcomes.append(LineOutcome(text, "ignored"))
                continue
            seen_unknown.add(marker)
            unrecognized.append(result)
            outcomes.append(LineOutcome(text, "unrecognized"))
        else:
            outcomes.append(LineOutcome(text, "ignored"))
    return PageParse(values, unrecognized, outcomes)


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


def find_date(text: str) -> date | None:
    """Date of the sample (preferred) or of the report."""
    for pattern in _DATE_PATTERNS:
        for found in pattern.finditer(text):
            collected_on = _to_date(found.group("d"), found.group("m"), found.group("y"))
            if collected_on is not None:
                return collected_on
    for found in _DATE_ISO_RE.finditer(text):
        collected_on = _to_date(found.group("d"), found.group("m"), found.group("y"))
        if collected_on is not None:
            return collected_on
    return None


def assemble(pages: list[PageRead], pages_total: int) -> ParsedReport:
    """One report from the pages: first occurrence of a parameter wins, date from any page."""
    values: list[ParsedValue] = []
    unrecognized: list[UnrecognizedValue] = []
    seen_params: set[str] = set()
    seen_unknown: set[tuple[str, float, str]] = set()
    for page in pages:
        for value in page.parse.values:
            if value.parameter not in seen_params:
                seen_params.add(value.parameter)
                values.append(value)
        for unknown in page.parse.unrecognized:
            marker = (unknown.label.lower(), unknown.value, unknown.unit)
            if marker not in seen_unknown:
                seen_unknown.add(marker)
                unrecognized.append(unknown)
    methods = {p.report.method for p in pages}
    method: Method = "none"
    if len(methods) > 1:
        method = "mixed"
    elif methods:
        method = next(iter(methods))
    text = "\n".join(line for page in pages for line in page.lines)
    return ParsedReport(
        method=method,
        collected_on=find_date(text),
        values=values,
        unrecognized=unrecognized,
        pages=[p.report for p in pages],
        pages_total=pages_total,
    )


def _read_page(
    number: int,
    method: PageMethod,
    lines: list[str],
    catalog: UserCatalog,
    *,
    scan_app: bool = False,
    alternatives: dict[PageMethod, int] | None = None,
) -> PageRead:
    parse = parse_lines(lines, method, catalog, number)
    report = PageReport(
        number=number,
        method=method,
        lines=len([line for line in lines if line.strip()]),
        recognized=len(parse.values),
        unrecognized=len(parse.unrecognized),
        scan_app=scan_app,
    )
    return PageRead(report, lines, parse, alternatives or {})


def parse_text(text: str, method: PageMethod, catalog: UserCatalog = EMPTY_CATALOG) -> ParsedReport:
    """Values and sample date from the plain text of a report (one page)."""
    page = _read_page(1, method, text.splitlines(), catalog)
    return assemble([page], 1)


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


def _ocr_words(image: Image.Image, language: str) -> tuple[list[Word], float]:
    """Local text recognition (Tesseract) with word positions. Needs the language pack,
    e.g. ``deu``. Returns the words and the width of the prepared image."""
    prepared = preprocess_image(image)
    try:
        data = pytesseract.image_to_data(
            prepared,
            lang=language,
            config="--psm 6",
            timeout=OCR_TIMEOUT_SECONDS,
            output_type=pytesseract.Output.DICT,
        )
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError) as exc:
        # Missing binary or language pack: an installation problem, not a bad document.
        raise OcrUnavailableError(type(exc).__name__) from exc
    words: list[Word] = []
    for i, text in enumerate(data["text"]):
        if not str(text).strip() or float(data["conf"][i]) < 0:
            continue
        left, top = float(data["left"][i]), float(data["top"][i])
        words.append(
            Word(
                str(text), left, left + float(data["width"][i]), top, top + float(data["height"][i])
            )
        )
    return words, float(prepared.width)


def ocr_lines(image: Image.Image, language: str) -> list[str]:
    words, width = _ocr_words(image, language)
    return build_lines(words, width)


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


def combine_images(images: list[bytes]) -> bytes:
    """Photos of the pages of one report as one PDF (one page per photo, in order).

    The pages are then read like any scanned PDF. EXIF rotation is applied first, because a
    PDF does not carry it.
    """
    pages: list[Image.Image] = []
    for data in images:
        upright = ImageOps.exif_transpose(_open_image(data))
        pages.append(upright.convert("L" if upright.mode in {"L", "1"} else "RGB"))
    buffer = io.BytesIO()
    # Resolution equal to the rendering resolution of the reader: pixels stay pixels.
    pages[0].save(
        buffer,
        format="PDF",
        save_all=True,
        append_images=pages[1:],
        resolution=float(OCR_RESOLUTION_DPI),
    )
    return buffer.getvalue()


def _pdf_words(page: "pdfplumber.page.Page") -> list[Word]:
    return [
        Word(w["text"], float(w["x0"]), float(w["x1"]), float(w["top"]), float(w["bottom"]))
        for w in page.extract_words(x_tolerance=2, y_tolerance=2)
    ]


def _is_scan(page: "pdfplumber.page.Page") -> bool:
    """A picture covers (nearly) the whole page."""
    area = float(page.width) * float(page.height)
    if area <= 0:
        return False
    for image in page.images:
        width = min(float(image["x1"]), float(page.width)) - max(float(image["x0"]), 0.0)
        height = min(float(image["bottom"]), float(page.height)) - max(float(image["top"]), 0.0)
        if width > 0 and height > 0 and width * height >= SCAN_IMAGE_SHARE * area:
            return True
    return False


def _render(page: "pdfplumber.page.Page") -> Image.Image:
    # Large pages (posters) are rendered smaller to stay below the pixel limit.
    pixels_at_full = (float(page.width) / 72 * OCR_RESOLUTION_DPI) * (
        float(page.height) / 72 * OCR_RESOLUTION_DPI
    )
    dpi = OCR_RESOLUTION_DPI
    if pixels_at_full > MAX_IMAGE_PIXELS:
        dpi = max(72, int(OCR_RESOLUTION_DPI * math.sqrt(MAX_IMAGE_PIXELS / pixels_at_full)))
    return page.to_image(resolution=dpi).original.convert("RGB")


def _read_pdf_page(
    number: int, page: "pdfplumber.page.Page", language: str, catalog: UserCatalog
) -> PageRead:
    words = _pdf_words(page)
    text_lines = build_lines(words, float(page.width))
    has_layer = sum(len(w.text) for w in words) >= MIN_TEXT_LAYER_CHARS
    if has_layer and not _is_scan(page):
        return _read_page(number, "text_layer", text_lines, catalog)
    if not has_layer:
        return _read_page(number, "ocr", ocr_lines(_render(page), language), catalog)
    # Picture plus text layer (scan app): the layer is often shuffled or incomplete, so
    # both ways are computed and the one with more values wins (tie: the exact text layer).
    from_layer = parse_lines(text_lines, "text_layer", catalog, number)
    try:
        recognised_lines = ocr_lines(_render(page), language)
    except OcrUnavailableError:
        return _read_page(number, "text_layer", text_lines, catalog, scan_app=True)
    from_ocr = parse_lines(recognised_lines, "ocr", catalog, number)
    alternatives: dict[PageMethod, int] = {
        "text_layer": from_layer.found,
        "ocr": from_ocr.found,
    }
    if from_ocr.found > from_layer.found:
        return _read_page(
            number, "ocr", recognised_lines, catalog, scan_app=True, alternatives=alternatives
        )
    return _read_page(
        number, "text_layer", text_lines, catalog, scan_app=True, alternatives=alternatives
    )


def read_pages(
    data: bytes,
    content_type: str,
    language: str = "deu",
    catalog: UserCatalog = EMPTY_CATALOG,
) -> DocumentRead:
    """Read a document completely locally, page by page."""
    if content_type != "application/pdf":
        single = _read_page(1, "ocr", ocr_lines(_open_image(data), language), catalog)
        return DocumentRead([single], 1)
    pages: list[PageRead] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            total = len(pdf.pages)
            for number, page in enumerate(pdf.pages[:MAX_PAGES], start=1):
                pages.append(_read_pdf_page(number, page, language, catalog))
                page.flush_cache()
    except OcrUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many types for broken files
        raise UnreadableDocumentError(type(exc).__name__) from exc
    return DocumentRead(pages, total)


def read_document(
    data: bytes,
    content_type: str,
    language: str = "deu",
    catalog: UserCatalog = EMPTY_CATALOG,
) -> ParsedReport:
    """Read a document completely locally and return the recognised values."""
    document = read_pages(data, content_type, language, catalog)
    return assemble(document.pages, document.pages_total)
