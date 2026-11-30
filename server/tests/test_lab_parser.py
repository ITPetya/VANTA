"""Tests for reading lab reports locally. All documents are artificial (lab_samples.py).

The Tesseract tests only run where Tesseract with the German language pack is installed;
everything else (text layer, parsing, straightening, error handling) always runs.
"""

import io
import shutil
import subprocess
from datetime import date

import pytesseract
import pytest
from PIL import Image

from server.processing import lab_parser
from server.processing.lab_cli import format_report
from server.processing.lab_layout import Word, group_lines, order_lines
from server.processing.lab_parameters import PARAMETERS
from server.processing.lab_parser import (
    OcrUnavailableError,
    UnreadableDocumentError,
    UserSynonym,
    custom_key,
    parse_text,
    preprocess_image,
    read_document,
    read_documents,
)
from server.tests.lab_samples import (
    EXPECTED_VALUES,
    REPORT_LINES,
    column_items,
    ocr_data,
    positioned_pdf,
    scan_app_pdf,
    scan_image,
    scan_pdf,
    scan_png,
    single_column_rows,
    text_pdf,
)


def _tesseract_german() -> bool:
    if shutil.which("tesseract") is None:
        return False
    out = subprocess.run(  # noqa: S603
        ["tesseract", "--list-langs"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return "deu" in out.stdout.split()


needs_tesseract = pytest.mark.skipif(not _tesseract_german(), reason="Tesseract (deu) missing")


def _values(report: lab_parser.ParsedReport) -> dict[str, float]:
    return {v.parameter: v.value for v in report.values}


def test_parse_text_values_units_and_reference() -> None:
    report = parse_text("\n".join(REPORT_LINES), "text_layer")
    assert _values(report) == EXPECTED_VALUES
    assert report.collected_on == date(2026, 3, 14)  # sample date wins over report date
    hb = next(v for v in report.values if v.parameter == "hemoglobin")
    assert (hb.unit, hb.reference_low, hb.reference_high) == ("g/dL", 13.5, 17.5)
    assert not hb.uncertain
    hba1c = next(v for v in report.values if v.parameter == "hba1c")
    assert (hba1c.reference_low, hba1c.reference_high) == (None, 5.7)
    hdl = next(v for v in report.values if v.parameter == "hdl")
    assert (hdl.reference_low, hdl.reference_high) == (40.0, None)


@pytest.mark.parametrize(
    ("line", "parameter"),
    [
        ("Hb 14,8 g/dl 13,5-17,5", "hemoglobin"),
        ("Haemoglobin 14,8 g/dl", "hemoglobin"),
        ("HbA1c 5,4 %", "hba1c"),  # not read as "Hb"
        ("GOT (AST) 25 U/l 10-50", "ast"),
        ("Gamma-GT 30 U/l", "ggt"),
        ("Gesamtcholesterin 190 mg/dl", "cholesterol_total"),
        ("LDL-Cholesterin 110 mg/dl", "ldl"),
        ("25-OH-Vitamin D 38 ng/ml", "vitamin_d"),
    ],
)
def test_parse_text_maps_spellings_to_one_name(line: str, parameter: str) -> None:
    assert [v.parameter for v in parse_text(line, "text_layer").values] == [parameter]


def test_parse_text_marks_uncertain_values() -> None:
    text = "\n".join(
        [
            "Hämoglobin 14,8",  # no unit
            "Hämatokrit 44 g/dl 40 - 52",  # wrong unit for this parameter
            "Kreatinin 90 mg/dl 0,7 - 1,2",  # implausible
            "CRP < 0,5 mg/l",  # qualifier
            "Ferritin 12 ng/ml",  # fine for a text layer
        ]
    )
    by_name = {v.parameter: v for v in parse_text(text, "text_layer").values}
    assert by_name["hemoglobin"].note == "unit_missing"
    assert by_name["hematocrit"].note == "unit_differs"
    assert by_name["creatinine"].note == "implausible"
    assert by_name["crp"].note == "qualifier"
    assert by_name["ferritin"].note is None and not by_name["ferritin"].uncertain
    # Text recognition: a value without a reference range is worth a second look.
    assert parse_text("Ferritin 12 ng/ml", "ocr").values[0].note == "no_reference"


def test_parse_text_ignores_unknown_lines_and_duplicates() -> None:
    text = "Irgendein Text 5 mg/dl\nca. 5 Tage\nHämoglobin 14,8 g/dl\nHämoglobin 9,9 g/dl"
    report = parse_text(text, "text_layer")
    assert _values(report) == {"hemoglobin": 14.8}
    assert report.collected_on is None
    assert parse_text("", "ocr").values == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Abnahme am 01.02.2025", date(2025, 2, 1)),
        ("Probendatum: 3.4.25", date(2025, 4, 3)),
        ("Entnahme 2024-12-31", date(2024, 12, 31)),
        ("Befunddatum 05.05.2023", date(2023, 5, 5)),
        ("Abnahme 31.02.2025", None),  # impossible date
        ("Abnahme 01.01.2999", None),  # future
        ("kein Datum", None),
    ],
)
def test_parse_text_date(text: str, expected: date | None) -> None:
    assert parse_text(text, "text_layer").collected_on == expected


def test_text_layer_pdf_is_read_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("text recognition must not run for a PDF with text layer")

    monkeypatch.setattr(pytesseract, "image_to_data", fail)
    report = read_document(text_pdf(), "application/pdf")
    assert report.method == "text_layer"
    assert _values(report) == EXPECTED_VALUES
    assert report.collected_on == date(2026, 3, 14)


def test_scanned_pdf_and_photo_use_text_recognition(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_ocr(
        image: Image.Image, lang: str, config: str, output_type: str, timeout: int
    ) -> dict[str, list[object]]:
        calls.append((lang, config))
        assert image.mode == "L" and image.width >= 1600  # prepared before recognition
        return ocr_data(single_column_rows(REPORT_LINES))

    monkeypatch.setattr(pytesseract, "image_to_data", fake_ocr)
    for data, content_type in ((scan_pdf(), "application/pdf"), (scan_png(), "image/png")):
        report = read_document(data, content_type, "deu")
        assert report.method == "ocr"
        assert _values(report) == EXPECTED_VALUES
    assert calls and all(lang == "deu" for lang, _ in calls)


def test_missing_tesseract_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_args: object, **_kwargs: object) -> str:
        raise pytesseract.TesseractNotFoundError

    monkeypatch.setattr(pytesseract, "image_to_data", missing)
    with pytest.raises(OcrUnavailableError):
        read_document(scan_png(), "image/png")


@pytest.mark.parametrize("content_type", ["application/pdf", "image/jpeg", "image/png"])
def test_broken_files_are_unreadable(content_type: str) -> None:
    with pytest.raises(UnreadableDocumentError):
        read_document(b"this is not a document", content_type)


def test_oversized_image_is_refused() -> None:
    buffer = io.BytesIO()
    Image.new("1", (9000, 9000)).save(buffer, format="PNG")  # 81 million pixels
    with pytest.raises(UnreadableDocumentError):
        read_document(buffer.getvalue(), "image/png")


@pytest.mark.parametrize("angle", [-4.0, -2.0, 3.0])
def test_preprocessing_straightens_a_tilted_page(angle: float) -> None:
    tilted = scan_image(angle=angle)
    guessed = lab_parser._guess_angle(tilted)
    # Rotating by the guess brings the lines back; allow half a degree of tolerance.
    assert abs(guessed - (-angle)) <= 0.5 or abs(guessed + angle) <= 0.5
    prepared = preprocess_image(tilted)
    assert prepared.mode == "L" and prepared.width >= 1600


@needs_tesseract
def test_photo_with_tesseract() -> None:
    report = read_document(scan_png(angle=2.0), "image/png")
    values = _values(report)
    assert values["hemoglobin"] == 14.8
    assert report.collected_on == date(2026, 3, 14)


@needs_tesseract
def test_scanned_pdf_with_tesseract() -> None:
    report = read_document(scan_pdf(), "application/pdf")
    assert report.method == "ocr"
    assert _values(report)["hemoglobin"] == 14.8


def _fake_ocr(monkeypatch: pytest.MonkeyPatch, *per_call: list[list[tuple[int, str]]]) -> list[int]:
    """Tesseract stand-in: returns the given rows, one result per call (last one repeats)."""
    calls: list[int] = []

    def fake(*_args: object, **_kwargs: object) -> dict[str, list[object]]:
        calls.append(1)
        return ocr_data(per_call[min(len(calls), len(per_call)) - 1])

    monkeypatch.setattr(pytesseract, "image_to_data", fake)
    return calls


LEFT = [
    "Hämoglobin 14,8 g/dl 13,5 - 17,5",
    "Hämatokrit 44 % 40 - 52",
    "Leukozyten 6,2 /nl 3,9 - 10,5",
    "Thrombozyten 250 /nl 150 - 380",
]
RIGHT = [
    "Natrium 140 mmol/l 135 - 145",
    "Kalium 4,1 mmol/l 3,5 - 5,1",
    "Fantasiewert Alpha 12,5 U/L 1 - 20",
    "Ferritin 55 ng/ml 30 - 400",
]


def test_catalogue_is_large_grouped_and_unambiguous() -> None:
    assert len(PARAMETERS) >= 120
    spellings: dict[str, str] = {}
    for key, parameter in PARAMETERS.items():
        assert parameter.group and parameter.unit and parameter.synonyms, key
        for synonym in parameter.synonyms:
            assert spellings.setdefault(synonym, key) == key, f"{synonym} belongs to two"


@pytest.mark.parametrize(
    ("line", "parameter", "value"),
    [
        ("Neutrophile 58,0 % 40 - 75", "neutrophils_pct", 58.0),
        ("Neutrophile 3,6 /nl 1,8 - 7,7", "neutrophils_abs", 3.6),
        ("Lymphozyten absolut 2,1 /nl 1,0 - 4,0", "lymphocytes_abs", 2.1),
        ("Natrium 140 mmol/l 135 - 145", "sodium", 140.0),
        ("Gesamteiweiß 7,1 g/dl 6,6 - 8,3", "total_protein", 7.1),
        ("Quick 98 % 70 - 130", "quick", 98.0),
        ("Fibrinogen 310 mg/dl 200 - 400", "fibrinogen", 310.0),
        ("Eisenbindungskapazität 320 µg/dl 250 - 450", "tibc", 320.0),
        ("Albumin im Urin 12 mg/l < 20", "urine_albumin", 12.0),
        ("Prolaktin 9,5 ng/ml 4 - 15", "prolactin", 9.5),
    ],
)
def test_extended_catalogue_lines(line: str, parameter: str, value: float) -> None:
    report = parse_text(line, "text_layer")
    assert [(v.parameter, v.value) for v in report.values] == [(parameter, value)]
    assert report.unrecognized == []


def test_unknown_line_is_returned_as_unrecognised_with_original_text() -> None:
    text = "\n".join(
        [
            "Hämoglobin 14,8 g/dl 13,5 - 17,5",
            "Fantasiewert Alpha 12,5 U/L 1 - 20",
            "Vitamin Q12 < 5 ng/ml",
            "Seite 1 von 3",
            "Probenentnahme: 14.03.2026",
        ]
    )
    report = parse_text(text, "text_layer")
    assert [v.parameter for v in report.values] == ["hemoglobin"]
    assert [(u.label, u.value, u.unit) for u in report.unrecognized] == [
        ("Fantasiewert Alpha", 12.5, "U/L"),
        ("Vitamin Q12", 5.0, "ng/mL"),
    ]
    assert report.unrecognized[0].raw_text == "Fantasiewert Alpha 12,5 U/L 1 - 20"
    assert (report.unrecognized[0].reference_low, report.unrecognized[0].reference_high) == (1, 20)
    # Nothing is lost: every line has an outcome.
    outcomes = [line.outcome for line in report.pages[0].lines]
    assert outcomes == ["recognized", "unrecognized", "unrecognized", "ignored", "ignored"]


def test_remembered_spelling_applies_to_the_next_document() -> None:
    text = "Fantasiewert Alpha 12,5 U/L 1 - 20\nEigener Marker 3,2 mg/l"
    first = parse_text(text, "text_layer")
    assert len(first.unrecognized) == 2 and first.values == []
    remembered = {
        "fantasiewert alpha": UserSynonym("alt"),
        "eigener marker": UserSynonym(custom_key("Eigener Marker"), "Eigener Marker", "mg/L"),
    }
    second = parse_text(text, "text_layer", remembered)
    assert second.unrecognized == []
    by_name = {v.parameter: v for v in second.values}
    assert by_name["alt"].value == 12.5
    own = by_name["custom_eigener_marker"]
    assert (own.label, own.unit, own.value, own.uncertain) == ("Eigener Marker", "mg/L", 3.2, False)


def test_custom_key_is_ascii_and_bounded() -> None:
    assert custom_key("Größe Ä/Ö") == "custom_groesse_ae_oe"
    assert custom_key("!!!") == "custom_wert"
    assert len(custom_key("x" * 200)) <= 50


def test_two_columns_are_read_column_by_column() -> None:
    report = read_document(positioned_pdf([column_items(LEFT, RIGHT)]), "application/pdf")
    assert {v.parameter for v in report.values} == {
        "hemoglobin",
        "hematocrit",
        "leukocytes",
        "platelets",
        "sodium",
        "potassium",
        "ferritin",
    }
    assert [u.label for u in report.unrecognized] == ["Fantasiewert Alpha"]


def test_ordinary_table_columns_are_not_mistaken_for_two_columns() -> None:
    def word(x: float, y: float, text: str) -> Word:
        return Word(x, x + 60, y, y + 10, text)

    rows = [
        [word(40, y, name), word(250, y, "14,8"), word(330, y, "g/dl"), word(420, y, "13,5-17,5")]
        for y, name in ((100, "Hämoglobin"), (120, "Hämatokrit"), (140, "Ferritin"), (160, "TSH"))
    ]
    texts = order_lines(group_lines([w for r in rows for w in r]), lambda t: "14,8" in t[:5])
    assert texts[0].startswith("Hämoglobin 14,8 g/dl")
    assert len(texts) == 4


def test_scrambled_word_order_is_sorted_by_position() -> None:
    words = [
        Word(300, 340, 100, 110, "14,8"),
        Word(40, 120, 100, 110, "Hämoglobin"),
        Word(40, 110, 130, 140, "Ferritin"),
        Word(360, 400, 100, 110, "g/dl"),
        Word(300, 330, 130, 140, "55"),
    ]
    assert [line_text for line_text in order_lines(group_lines(words), lambda _t: False)] == [
        "Hämoglobin 14,8 g/dl",
        "Ferritin 55",
    ]


def test_name_wrapped_over_two_lines_is_joined() -> None:
    lines = [
        "Glukose nüchtern",
        "92 mg/dl 70 - 99",
        "Fantasiewert Beta",
        "(Serum) 12,5 U/L 1 - 20",
        "Differentialblutbild",
        "Leukozyten 6,2 /nl 3,9 - 10,5",
    ]
    items = [(40.0, 780.0 - i * 18, line) for i, line in enumerate(lines)]
    report = read_document(positioned_pdf([items]), "application/pdf")
    assert {v.parameter: v.value for v in report.values} == {"glucose": 92.0, "leukocytes": 6.2}
    assert [(u.label, u.value) for u in report.unrecognized] == [
        ("Fantasiewert Beta (Serum)", 12.5)
    ]


def test_all_pages_are_read_and_date_comes_from_the_first() -> None:
    first = [(40.0, 780.0 - i * 18, line) for i, line in enumerate(REPORT_LINES)]
    second = [
        (40.0, 780.0 - i * 18, line)
        for i, line in enumerate(
            [
                "Seite 2 - Probenentnahme: 01.01.2020",
                "Natrium 140 mmol/l 135 - 145",
                "Kalium 4,1 mmol/l 3,5 - 5,1",
                "Hämoglobin 99 g/dl 1 - 2",
            ]
        )
    ]
    report = read_document(positioned_pdf([first, second]), "application/pdf")
    assert report.method == "text_layer"
    assert [p.page for p in report.pages] == [1, 2]
    assert _values(report) == {**EXPECTED_VALUES, "sodium": 140.0, "potassium": 4.1}
    assert report.collected_on == date(2026, 3, 14)


def test_page_limit_is_30() -> None:
    pages = [
        [(40.0, 780.0, f"Natrium {100 + i} mmol/l 135 - 145 Seite {i} im Testdokument")]
        for i in range(31)
    ]
    report = read_document(positioned_pdf(pages), "application/pdf")
    assert len(report.pages) == 30


def test_each_page_decides_for_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setFont("Helvetica", 11)
    for i, line in enumerate(REPORT_LINES):
        pdf.drawString(40, 780 - i * 18, line)
    pdf.showPage()  # page 1: text layer
    pdf.rect(100, 100, 50, 50)
    pdf.showPage()  # page 2: no text at all (a picture would be here)
    pdf.save()
    calls = _fake_ocr(monkeypatch, single_column_rows(["Natrium 140 mmol/l 135 - 145"]))
    report = read_document(buffer.getvalue(), "application/pdf")
    assert [p.method for p in report.pages] == ["text_layer", "ocr"]
    assert report.method == "mixed"
    assert len(calls) == 1  # only the page without text layer needed recognition
    assert _values(report)["sodium"] == 140.0 and _values(report)["hemoglobin"] == 14.8


GOOD_HIDDEN = [(40.0, 780.0 - i * 18, line) for i, line in enumerate(REPORT_LINES)]
# The invisible layer of a scan app: positions are fine, but most words are missing/garbled.
BAD_HIDDEN = [
    (40.0, 780.0, "Beispiellabor Testhausen Befund kuenstliches Testdokument seite eins"),
    (40.0, 760.0, "H4moglobin l4,8 gdl 135 175"),
    (40.0, 740.0, "Leuk0zyten 6,2"),
]


def test_scan_app_pdf_uses_ocr_when_the_text_layer_is_worse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_ocr(monkeypatch, single_column_rows(REPORT_LINES))
    report = read_document(scan_app_pdf(BAD_HIDDEN), "application/pdf")
    page = report.pages[0]
    assert page.scan_app and page.method == "ocr" and len(calls) == 1
    assert (
        page.recognized == len(EXPECTED_VALUES) and (page.other_recognized or 0) < page.recognized
    )
    assert _values(report) == EXPECTED_VALUES


def test_scan_app_pdf_keeps_a_good_text_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_ocr(monkeypatch, single_column_rows(["Hämoglobin 14,8 g/dl"]))
    report = read_document(scan_app_pdf(GOOD_HIDDEN), "application/pdf")
    page = report.pages[0]
    assert page.scan_app and page.method == "text_layer" and len(calls) == 1  # both ways ran
    assert page.other_recognized == 1
    assert _values(report) == EXPECTED_VALUES


def test_scan_app_text_in_scrambled_order_is_sorted_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ocr(monkeypatch, single_column_rows([]))
    shuffled = GOOD_HIDDEN[::-1]  # stored bottom to top
    assert _values(read_document(scan_app_pdf(shuffled), "application/pdf")) == EXPECTED_VALUES


def test_several_photos_make_one_document(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_ocr(
        monkeypatch,
        single_column_rows(REPORT_LINES),
        single_column_rows(["Natrium 140 mmol/l 135 - 145", "Fantasiewert Alpha 12,5 U/L"]),
    )
    parts = [(scan_png(), "image/png"), (scan_png(), "image/png")]
    report = read_documents(parts)
    assert len(calls) == 2 and [p.page for p in report.pages] == [1, 2]
    # Date and header stand on page 1 only; page 2 still belongs to the same document.
    assert report.collected_on == date(2026, 3, 14)
    assert _values(report) == {**EXPECTED_VALUES, "sodium": 140.0}
    assert [u.page for u in report.unrecognized] == [2]


def test_photo_limit_is_30_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_ocr(monkeypatch, single_column_rows(["Natrium 140 mmol/l"]))
    report = read_documents([(scan_png(), "image/png")] * 32)
    assert len(report.pages) == 30 and len(calls) == 30


def test_explain_shows_pages_ways_and_outcomes() -> None:
    items = [(40.0, 780.0 - i * 18, line) for i, line in enumerate(LEFT + RIGHT[2:3])]
    report = read_document(positioned_pdf([items]), "application/pdf")
    text = format_report(report)
    assert "Seite 1: Textebene" in text
    assert "[erkannt -> hemoglobin] Hämoglobin 14,8 g/dl 13,5 - 17,5" in text
    assert "[NICHT ERKANNT] Fantasiewert Alpha 12,5 U/L 1 - 20" in text


# Layout of practice software reports as read by text recognition (invented values): a stray
# symbol before the name, the method in brackets, "j" for "/" in units, lost decimal points,
# a cut-off reference column and a second line "Normwert: Wertebereich: ..." per value.
PRACTICE_OCR_LINES = [
    "Bezeichnung Wert Einheit Referenzbereich Normwertgrafik Verlauf",
    "Inflammation &",
    "wa CRP (Turbid.) <0.07 mgjdl Wertebereich: 0 -...",
    "Ergebnis Text: < 0.07",
    "Normwert: Wertebereich: 0 - 0.5 mg/di",
    "Elektrolyte &",
    "“ Natrium (ISE) 139 mmol/l 136 - 145 ı ws | 2",
    "Normwert: Wertebereich: 136 - 145 mmol/l",
    "© Kalium (ISE) 42 _ mmoljl 3.5 - 5.1 I Fe | ”",
    "Normwert: Wertebereich: 3.5 - 5.1 mmol/l",
    "v Calcium (Photom.) 2.31 mmoljl 215-25 RE | I",
    "Normwert: Wertebereich: 2.15 - 2.5 mmol/l",
    "v GROSSES BLUTBILD",
    "v Neutrophile (FCM) 552% 37.6 - 69.33 I m | =",
    "Normwert: Wertebereich: 37.6 - 69.33 %",
]


def test_practice_software_layout_from_ocr() -> None:
    report = parse_text("\n".join(PRACTICE_OCR_LINES), "ocr")
    by = {v.parameter: v for v in report.values}
    assert set(by) == {"crp", "sodium", "potassium", "calcium", "neutrophils_pct"}
    # Reference lines are no values of their own.
    assert report.unrecognized == []
    assert by["sodium"].value == 139 and not by["sodium"].uncertain
    # Lost decimal point: corrected with the reference, but marked for checking.
    assert by["potassium"].value == 4.2 and by["potassium"].note == "implausible"
    assert by["neutrophils_pct"].value == 55.2 and by["neutrophils_pct"].uncertain
    # Misread reference column replaced by the "Normwert" line.
    assert (by["calcium"].reference_low, by["calcium"].reference_high) == (2.15, 2.5)
    assert by["calcium"].value == 2.31 and not by["calcium"].uncertain
    assert by["crp"].unit == "mg/dL" and by["crp"].note == "unit_differs"
    assert (by["crp"].reference_low, by["crp"].reference_high) == (0, 0.5)


def test_decimal_fix_needs_exactly_one_fitting_shift() -> None:
    # 300 against 2 - 40: both 30 and 3 fit, so nothing is guessed.
    report = parse_text("Kalium 300 mmol/l 2 - 40", "ocr")
    assert report.values[0].value == 300
    # Text layers are not touched: their digits are exact.
    report = parse_text("Kalium 45 mmol/l 3.5 - 5.1", "text_layer")
    assert report.values[0].value == 45
