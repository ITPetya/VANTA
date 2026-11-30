"""Local reading of lab reports (level 3: runs only on this server, no external API).

Two ways to get words out of a page:

* Text layer (PDF created digitally by the lab): words with positions via pdfplumber.
* Photo or scan: local text recognition with Tesseract (German language pack), words with
  boxes. The image is straightened and its contrast improved first.

The decision is made **per page**. A page with too little text layer is read by Tesseract.
A page that consists of one full-page picture (scan apps such as Adobe Scan add an invisible
and often scrambled text layer) is read both ways, and the way with more recognised values
wins. Lines are rebuilt from word positions (``lab_layout``), so scrambled order, two
columns and wrapped names are handled.

Nothing is silently dropped: a line that looks like "name, number, unit" but matches no
known parameter is returned as an unrecognised value with its original text. Nothing here
judges a value: whether it lies outside the reference range is only marked later, as the
report itself does.
"""

import io
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, Literal

import pdfplumber
import pytesseract
from PIL import Image, ImageOps

from server.processing.lab_layout import Word, group_lines, order_lines
from server.processing.lab_parameters import GROUP_LABELS, PARAMETERS, UNIT_SWITCH, Parameter

__all__ = ["GROUP_LABELS", "PARAMETERS", "Parameter"]

# Defense against decompression bombs and oversized scans.
MAX_IMAGE_PIXELS = 60_000_000
MAX_PAGES = 30
OCR_TIMEOUT_SECONDS = 90
OCR_RESOLUTION_DPI = 300
# A page with a text layer of fewer characters than this counts as "no text layer" (scan).
MIN_PAGE_TEXT_CHARS = 40
# Share of the page a picture has to cover to count as a full-page scan.
SCAN_COVERAGE = 0.8
# Custom parameters (adopted by the user) carry this prefix in their key.
CUSTOM_PREFIX = "custom_"
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

PageMethod = Literal["text_layer", "ocr"]
Method = Literal["text_layer", "ocr", "mixed", "none"]
Note = Literal["unit_missing", "unit_differs", "implausible", "no_reference", "qualifier"]
Outcome = Literal["recognized", "unrecognized", "ignored"]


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
    "µg/ml": "µg/mL",
    "ng/ml": "ng/mL",
    "ng/dl": "ng/dL",
    "ng/l": "ng/L",
    "pg/ml": "pg/mL",
    "mmol/l": "mmol/L",
    "µmol/l": "µmol/L",
    "nmol/l": "nmol/L",
    "pmol/l": "pmol/L",
    "mmol/mol": "mmol/mol",
    "u/l": "U/L",
    "iu/l": "U/L",
    "iu/ml": "IU/mL",
    "ku/l": "kU/L",
    "miu/l": "mIU/L",
    "mu/l": "mIU/L",
    "miu/ml": "mIU/mL",
    "µiu/ml": "µIU/mL",
    "µu/ml": "µIU/mL",
    "mio/µl": "Mio/µL",
    "mio/ul": "Mio/µL",
    "/pl": "Mio/µL",
    "tsd/µl": "Tsd/µL",
    "tsd/ul": "Tsd/µL",
    "/nl": "Tsd/µL",
    "g/nl": "Tsd/µL",
    "mm/h": "mm/h",
    "mosm/kg": "mosm/kg",
    "fl": "fL",
    "pg": "pg",
    "%": "%",
    "s": "s",
    "sek": "s",
    "sec": "s",
    "ph": "pH",
    "inr": "INR",
    "ml/min/1,73m²": "mL/min/1,73m²",
    "ml/min/1.73m²": "mL/min/1,73m²",
    "ml/min": "mL/min/1,73m²",
}

_NUMBER = r"\d+(?:[.,]\d+)?"
_VALUE_RE = re.compile(rf"(?P<q>[<>≤≥]\s*)?(?P<num>{_NUMBER})")
_NUMBER_TOKEN_RE = re.compile(rf"(?P<q>[<>≤≥])?(?P<num>{_NUMBER})")
_RANGE_RE = re.compile(rf"(?P<lo>{_NUMBER})\s*[-–—]\s*(?P<hi>{_NUMBER})")
_UPPER_RE = re.compile(rf"[<≤]\s*(?P<hi>{_NUMBER})")
_LOWER_RE = re.compile(rf"[>≥]\s*(?P<lo>{_NUMBER})")
_TOKEN_RE = re.compile(r"[^\s]+")
# Lines that only restate the reference of the record above (e.g. "Normwert: Wertebereich:
# 136 - 145 mmol/l" in reports from practice software). They are not values of their own.
_REFERENCE_LINE_RE = re.compile(
    r"^(?:normwert|normbereich|referenz\w*|wertebereich)\b\s*:?", re.IGNORECASE
)
# Text recognition reads the slash of "mmol/l" often as "j" and the "l" of "dl" as "i".
_OCR_SLASH_RE = re.compile(r"^([a-zµ]{1,4})j([a-z]{1,3})$")
_LETTERS_RE = re.compile(r"[^\W\d_]")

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
class UserSynonym:
    """A spelling the user assigned earlier: to a known parameter or to an own one."""

    parameter: str
    # For own parameters (key starts with ``custom_``): name and unit chosen by the user.
    label: str | None = None
    unit: str | None = None


@dataclass(frozen=True)
class ParsedValue:
    parameter: str
    value: float
    unit: str
    reference_low: float | None
    reference_high: float | None
    uncertain: bool
    note: Note | None
    # Display name for own parameters; known ones take it from PARAMETERS.
    label: str | None = None


@dataclass(frozen=True)
class UnrecognizedValue:
    """A line shaped like "name, number, unit" without a known parameter."""

    label: str
    value: float
    unit: str
    reference_low: float | None
    reference_high: float | None
    raw_text: str
    page: int


@dataclass(frozen=True)
class LineOutcome:
    text: str
    outcome: Outcome
    parameter: str | None = None


@dataclass(frozen=True)
class PageReading:
    """How one page was read and what came out. Lines stay on the server (explain command)."""

    page: int
    method: PageMethod
    # Characters of the text layer (0 for photos).
    layer_chars: int
    # The page is one full-page picture (scan app): both ways were tried.
    scan_app: bool
    recognized: int
    unrecognized: int
    # Recognised values of the way not taken, if both were tried.
    other_recognized: int | None = None
    lines: list[LineOutcome] = field(default_factory=list)


@dataclass(frozen=True)
class ParsedReport:
    method: Method
    collected_on: date | None
    values: list[ParsedValue] = field(default_factory=list)
    unrecognized: list[UnrecognizedValue] = field(default_factory=list)
    pages: list[PageReading] = field(default_factory=list)


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("μ", "µ")).strip()


def custom_key(label: str) -> str:
    """Stable key for an own parameter, derived from its name (ASCII, at most 50 characters)."""
    folded = (
        label.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    )
    slug = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")[: 50 - len(CUSTOM_PREFIX)].strip("_")
    return f"{CUSTOM_PREFIX}{slug or 'wert'}"


@dataclass(frozen=True)
class _Table:
    """Names to look for, longest first (user spellings win over built-in ones)."""

    entries: list[tuple[str, str]]
    custom: dict[str, Parameter]


def _build_table(user: dict[str, UserSynonym] | None) -> _Table:
    entries: list[tuple[str, str]] = []
    custom: dict[str, Parameter] = {}
    for synonym, mapped in (user or {}).items():
        key = mapped.parameter
        if key in PARAMETERS:
            entries.append((synonym, key))
        elif key.startswith(CUSTOM_PREFIX):
            custom[key] = Parameter(
                mapped.label or key, mapped.unit or "", (0.0, 1e9), (), "custom"
            )
            entries.append((synonym, key))
    seen = {s for s, _ in entries}
    entries += [
        (syn, key) for key, p in PARAMETERS.items() for syn in p.synonyms if syn not in seen
    ]
    # Longest first: "hdl-cholesterin" must win over "hdl", "cholesterin gesamt" over "cholesterin".
    entries.sort(key=lambda pair: len(pair[0]), reverse=True)
    return _Table(entries, custom)


def _match_parameter(line: str, table: _Table) -> tuple[str, str] | None:
    """Parameter key and the rest of the line, if the line starts with a known name.

    Report software puts symbols in front of a name (expand arrows, flags, bullets) that text
    recognition reads as one or two stray characters ("v Natrium", "© Kalium"). If the line
    does not start with a name, one such short leading token is skipped.
    """
    found = _match_at_start(line, table)
    if found is not None:
        return found
    head, _, tail = line.partition(" ")
    if tail and (len(head) <= 2 or not any(c.isalnum() for c in head)):
        return _match_at_start(tail, table)
    return None


def _match_at_start(line: str, table: _Table) -> tuple[str, str] | None:
    lowered = line.lower()
    for synonym, key in table.entries:
        if lowered.startswith(synonym):
            rest = line[len(synonym) :]
            # Whole word only: "Hb" must not match the start of "HbA1c" or "Hbx".
            if rest[:1].isalnum():
                continue
            return key, rest
    return None


def _ocr_unit_fix(raw: str) -> str:
    lowered = raw.lower()
    slash = _OCR_SLASH_RE.match(lowered)
    if slash is not None:
        lowered = f"{slash.group(1)}/{slash.group(2)}"
    if lowered.endswith("/di"):
        lowered = lowered[:-1] + "l"
    return lowered


def _canonical_unit(token: str) -> str | None:
    raw = token.strip("()[];:")
    canonical = _UNIT_SPELLINGS.get(raw.lower()) or _UNIT_SPELLINGS.get(_ocr_unit_fix(raw))
    if canonical is not None:
        return canonical
    if "/" in raw and re.search(r"[A-Za-zµ]", raw) and not _RANGE_RE.fullmatch(raw):
        return raw[:32]
    return None


def _find_unit(rest: str) -> tuple[str | None, str]:
    """Unit after the value (known spelling, or anything with a slash) and the text behind it."""
    for token in _TOKEN_RE.finditer(rest):
        unit = _canonical_unit(token.group(0))
        if unit is not None:
            return unit, rest[token.end() :]
    return None, rest


def _reference(search_in: str) -> tuple[float | None, float | None]:
    range_match = _RANGE_RE.search(search_in)
    if range_match is not None:
        low, high = _number(range_match.group("lo")), _number(range_match.group("hi"))
        return (None, None) if low > high else (low, high)
    upper = _UPPER_RE.search(search_in)
    lower = _LOWER_RE.search(search_in)
    return (
        _number(lower.group("lo")) if lower else None,
        _number(upper.group("hi")) if upper else None,
    )


def _parse_known(line: str, source: PageMethod, table: _Table) -> ParsedValue | None:
    matched = _match_parameter(line, table)
    if matched is None:
        return None
    key, rest = matched
    value_match = _VALUE_RE.search(rest)
    if value_match is None:
        return None
    value = _number(value_match.group("num"))
    after = rest[value_match.end() :]
    unit, tail = _find_unit(after)
    # Reference range stands behind the unit (or behind the value if the unit is missing).
    low, high = _reference(tail if unit is not None else after)

    # Relative and absolute counts share their names: the unit tells which one it is.
    switched = UNIT_SWITCH.get(key)
    if switched is not None and unit == PARAMETERS[switched].unit != PARAMETERS[key].unit:
        key = switched
    parameter = PARAMETERS.get(key) or table.custom[key]
    note: Note | None = None
    if unit is None:
        note = "unit_missing" if parameter.unit else None
    elif parameter.unit and unit != parameter.unit:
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
        label=parameter.label if key in table.custom else None,
    )


def _parse_generic(line: str, page: int) -> UnrecognizedValue | None:
    """A line shaped like "name number unit" whose name is not known."""
    tokens = re.sub(r"([<>≤≥])\s+(?=\d)", r"\1", line).split(" ")
    for i in range(1, len(tokens) - 1):
        number = _NUMBER_TOKEN_RE.fullmatch(tokens[i])
        unit = _canonical_unit(tokens[i + 1]) if number else None
        if number is None or unit is None:
            continue
        label = " ".join(tokens[:i]).strip(" :.")
        if not 2 <= len(label) <= 80 or len(_LETTERS_RE.findall(label)) < 2:
            return None
        low, high = _reference(" ".join(tokens[i + 2 :]))
        return UnrecognizedValue(
            label=label,
            value=_number(number.group("num")),
            unit=unit,
            reference_low=low,
            reference_high=high,
            raw_text=line[:300],
            page=page,
        )
    return None


Record = ParsedValue | UnrecognizedValue


def _read_record(line: str, source: PageMethod, table: _Table, page: int) -> Record | None:
    line = _normalize(line)
    if not line:
        return None
    return _parse_known(line, source, table) or _parse_generic(line, page)


@dataclass
class _PageParse:
    values: list[ParsedValue] = field(default_factory=list)
    unrecognized: list[UnrecognizedValue] = field(default_factory=list)
    outcomes: list[LineOutcome] = field(default_factory=list)


def _interpret_lines(lines: list[str], source: PageMethod, table: _Table, page: int) -> _PageParse:
    """Records from text lines. A name wrapped over two lines is joined with the next line."""
    result = _PageParse()
    cleaned = [_normalize(line) for line in lines]
    i = 0
    while i < len(cleaned):
        line = cleaned[i]
        i += 1
        if not line:
            continue
        if _REFERENCE_LINE_RE.match(line):
            # Belongs to the record above: take its range (it is written out in full here,
            # while the table column is often cut off or misread).
            last = result.values[-1] if result.values else None
            low, high = _reference(_REFERENCE_LINE_RE.sub("", line))
            if last is not None and low is not None and high is not None:
                updated = replace(last, reference_low=low, reference_high=high)
                if updated.note == "no_reference":
                    updated = replace(updated, note=None, uncertain=False)
                result.values[-1] = updated
            result.outcomes.append(LineOutcome(line, "ignored"))
            continue
        record = _read_record(line, source, table, page)
        text = line
        if record is None and i < len(cleaned) and cleaned[i] and len(line) <= 80:
            following = cleaned[i]
            starts_known = _match_parameter(line, table) is not None
            # The next line is a record of its own unless the name before it is waiting.
            if _match_parameter(following, table) is not None and not starts_known:
                # A heading above a known parameter ("Elektrolyte" / "Natrium 141 ..."):
                # the next line stands on its own.
                pass
            elif (
                starts_known
                or following[0] in "(["
                or following[0].islower()
                or _read_record(following, source, table, page) is None
            ):
                if starts_known or not any(c.isdigit() for c in line):
                    joined = _read_record(f"{line} {following}", source, table, page)
                    if joined is not None:
                        record, text = joined, f"{line} {following}"
                        i += 1
        if isinstance(record, ParsedValue):
            result.outcomes.append(LineOutcome(text, "recognized", record.parameter))
            result.values.append(record)
        elif record is not None:
            result.outcomes.append(LineOutcome(text, "unrecognized"))
            result.unrecognized.append(record)
        else:
            result.outcomes.append(LineOutcome(text, "ignored"))
    if source == "ocr":
        result.values = [_fix_lost_decimal(v) for v in result.values]
    return result


def _fix_lost_decimal(value: ParsedValue) -> ParsedValue:
    """Text recognition drops decimal points ("45" for 4.5, "531" for 53.1).

    If the value lies far outside its reference and exactly one shift by a power of ten
    puts it inside, that value is proposed instead and marked for checking.
    """
    low, high = value.reference_low, value.reference_high
    if low is None or high is None or low <= value.value <= high or value.value <= high:
        return value
    fits = [
        value.value / factor for factor in (10, 100, 1000) if low <= value.value / factor <= high
    ]
    if len(fits) != 1:
        return value
    return replace(value, value=round(fits[0], 6), uncertain=True, note="implausible")


def _interpret_words(
    words: list[Word], source: PageMethod, table: _Table, page: int
) -> tuple[_PageParse, list[str]]:
    def is_record(text: str) -> bool:
        return _read_record(text, source, table, page) is not None

    texts = order_lines(group_lines(words), is_record)
    return _interpret_lines(texts, source, table, page), texts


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


def _find_date(text: str) -> date | None:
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


def _assemble(
    pages: Sequence[tuple[PageReading, _PageParse, list[str]]], method_hint: Method | None = None
) -> ParsedReport:
    """Merge pages: first occurrence of a parameter wins (a later page may repeat a summary)."""
    values: list[ParsedValue] = []
    unrecognized: list[UnrecognizedValue] = []
    seen: set[str] = set()
    seen_unknown: set[tuple[str, float]] = set()
    for _reading, parse, _texts in pages:
        for value in parse.values:
            if value.parameter not in seen:
                seen.add(value.parameter)
                values.append(value)
        for unknown in parse.unrecognized:
            key = (unknown.label.lower(), unknown.value)
            if key not in seen_unknown:
                seen_unknown.add(key)
                unrecognized.append(unknown)
    methods = {reading.method for reading, _, _ in pages}
    method: Method
    if not methods:
        method = "none"
    elif len(methods) == 1:
        method = next(iter(methods))
    else:
        method = "mixed"
    text = "\n".join(line for _, _, texts in pages for line in texts)
    return ParsedReport(
        method=method_hint or method,
        collected_on=_find_date(text),
        values=values,
        unrecognized=unrecognized,
        pages=[reading for reading, _, _ in pages],
    )


def _reading(
    page: int,
    method: PageMethod,
    parse: _PageParse,
    *,
    layer_chars: int,
    scan_app: bool,
    other: int | None = None,
) -> PageReading:
    return PageReading(
        page=page,
        method=method,
        layer_chars=layer_chars,
        scan_app=scan_app,
        recognized=len(parse.values),
        unrecognized=len(parse.unrecognized),
        other_recognized=other,
        lines=parse.outcomes,
    )


def parse_text(
    text: str, method: PageMethod, synonyms: dict[str, UserSynonym] | None = None
) -> ParsedReport:
    """Values and sample date from plain text (one page). Unknown lines are returned, too."""
    table = _build_table(synonyms)
    lines = text.splitlines()
    parse = _interpret_lines(lines, method, table, 1)
    chars = len(text.strip()) if method == "text_layer" else 0
    reading = _reading(1, method, parse, layer_chars=chars, scan_app=False)
    report = _assemble([(reading, parse, lines)])
    return report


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


def ocr_page(image: Image.Image, language: str) -> list[Word]:
    """Local text recognition (Tesseract) with word boxes. Needs the language pack, e.g. ``deu``."""
    try:
        data: dict[str, Any] = pytesseract.image_to_data(
            preprocess_image(image),
            lang=language,
            config="--psm 6",
            output_type=pytesseract.Output.DICT,
            timeout=OCR_TIMEOUT_SECONDS,
        )
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError) as exc:
        # Missing binary or language pack: an installation problem, not a bad document.
        raise OcrUnavailableError(type(exc).__name__) from exc
    words: list[Word] = []
    for i, raw in enumerate(data["text"]):
        text = str(raw).strip()
        if not text or float(data["conf"][i]) < 0:
            continue
        left, top = float(data["left"][i]), float(data["top"][i])
        words.append(
            Word(left, left + float(data["width"][i]), top, top + float(data["height"][i]), text)
        )
    return words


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


def _covers_page(page: Any) -> bool:
    """The page is (nearly) one picture: typical for scan apps with an invisible text layer."""
    area = float(page.width) * float(page.height)
    if area <= 0:
        return False
    for image in page.images:
        width = min(float(image["x1"]), float(page.width)) - max(float(image["x0"]), 0.0)
        height = min(float(image["bottom"]), float(page.height)) - max(float(image["top"]), 0.0)
        if width > 0 and height > 0 and width * height >= SCAN_COVERAGE * area:
            return True
    return False


def _read_pdf_pages(
    data: bytes, language: str, table: _Table, first_page: int, limit: int
) -> list[tuple[PageReading, _PageParse, list[str]]]:
    results: list[tuple[PageReading, _PageParse, list[str]]] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for offset, page in enumerate(pdf.pages[:limit]):
                number = first_page + offset
                words = [
                    Word(
                        float(w["x0"]),
                        float(w["x1"]),
                        float(w["top"]),
                        float(w["bottom"]),
                        w["text"],
                    )
                    for w in page.extract_words(x_tolerance=2, y_tolerance=3)
                ]
                chars = sum(len(w.text) for w in words)
                has_layer = chars >= MIN_PAGE_TEXT_CHARS
                scan_app = has_layer and _covers_page(page)
                layer: tuple[_PageParse, list[str]] | None = None
                if has_layer:
                    layer = _interpret_words(words, "text_layer", table, number)
                if layer is not None and not scan_app:
                    results.append(
                        (
                            _reading(
                                number, "text_layer", layer[0], layer_chars=chars, scan_app=False
                            ),
                            *layer,
                        )
                    )
                    continue
                image = page.to_image(resolution=OCR_RESOLUTION_DPI).original
                scanned = _interpret_words(ocr_page(image, language), "ocr", table, number)
                if layer is None:
                    results.append(
                        (
                            _reading(number, "ocr", scanned[0], layer_chars=chars, scan_app=False),
                            *scanned,
                        )
                    )
                    continue
                # Scan app: both ways, the one with more recognised values wins. A tie goes
                # to the text layer (no recognition errors in the digits).
                score = (len(layer[0].values), len(layer[0].values) + len(layer[0].unrecognized))
                score_ocr = (
                    len(scanned[0].values),
                    len(scanned[0].values) + len(scanned[0].unrecognized),
                )
                if score_ocr > score:
                    reading = _reading(
                        number, "ocr", scanned[0], layer_chars=chars, scan_app=True, other=score[0]
                    )
                    results.append((reading, *scanned))
                else:
                    reading = _reading(
                        number,
                        "text_layer",
                        layer[0],
                        layer_chars=chars,
                        scan_app=True,
                        other=score_ocr[0],
                    )
                    results.append((reading, *layer))
    except (OcrUnavailableError, UnreadableDocumentError):
        raise
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many types for broken files
        raise UnreadableDocumentError(type(exc).__name__) from exc
    return results


def read_documents(
    parts: Sequence[tuple[bytes, str]],
    language: str = "deu",
    synonyms: dict[str, UserSynonym] | None = None,
) -> ParsedReport:
    """Read one document made of one or several files (PDF, or one photo per page).

    Completely local. At most ``MAX_PAGES`` pages in total; more are not read.
    """
    table = _build_table(synonyms)
    pages: list[tuple[PageReading, _PageParse, list[str]]] = []
    for data, content_type in parts:
        room = MAX_PAGES - len(pages)
        if room <= 0:
            break
        number = len(pages) + 1
        if content_type == "application/pdf":
            pages.extend(_read_pdf_pages(data, language, table, number, room))
        else:
            words = ocr_page(_open_image(data), language)
            parse, texts = _interpret_words(words, "ocr", table, number)
            reading = _reading(number, "ocr", parse, layer_chars=0, scan_app=False)
            pages.append((reading, parse, texts))
    return _assemble(pages)


def read_document(
    data: bytes,
    content_type: str,
    language: str = "deu",
    synonyms: dict[str, UserSynonym] | None = None,
) -> ParsedReport:
    """Read a document completely locally and return the recognised values."""
    return read_documents([(data, content_type)], language, synonyms)
