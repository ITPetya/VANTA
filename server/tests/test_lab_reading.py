"""Tests for the complete reading of lab reports (issue 77): many parameters, nothing dropped
silently, layout, page by page decisions, remembered names, several photos as one document.

All reports are artificial (lab_samples.py): invented names and values.
"""

import io

import pdfplumber
import pytesseract
import pytest
from PIL import Image

from server.processing import lab_parser
from server.processing.lab_layout import Word, build_lines
from server.processing.lab_parameters import PARAMETERS, Parameter
from server.processing.lab_parser import (
    MAX_PAGES,
    UserCatalog,
    combine_images,
    custom_key,
    parse_lines,
    parse_text,
    read_document,
)
from server.tests.lab_samples import (
    REPORT_LINES,
    ocr_data,
    scan_app_pdf,
    scan_png,
    text_pdf,
    text_pdf_pages,
    two_column_pdf,
)


def _by_name(report: lab_parser.ParsedReport) -> dict[str, float]:
    return {v.parameter: v.value for v in report.values}


def _fake_ocr(monkeypatch: pytest.MonkeyPatch, pages: list[list[str]]) -> list[int]:
    calls: list[int] = []

    def fake(*_args: object, **_kwargs: object) -> object:
        calls.append(1)
        return ocr_data(pages[min(len(calls), len(pages)) - 1])

    monkeypatch.setattr(pytesseract, "image_to_data", fake)
    return calls


# Catalogue.
def test_catalogue_is_large_grouped_and_consistent() -> None:
    assert len(PARAMETERS) >= 140
    assert all(p.group for p in PARAMETERS.values())
    assert all(p.synonyms and p.plausible[0] < p.plausible[1] for p in PARAMETERS.values())
    # Every spelling reads back to its own parameter (the unit decides between shared ones).
    for key, parameter in PARAMETERS.items():
        for synonym in parameter.synonyms:
            report = parse_text(f"{synonym} 5 {parameter.unit}", "text_layer")
            assert [v.parameter for v in report.values] == [key], (key, synonym)


def test_unit_decides_between_percent_and_absolute_value() -> None:
    text = "Neutrophile Granulozyten 62,1 % 40 - 75\nNeutrophile Granulozyten 3,8 /nl 1,8 - 7,7"
    values = {v.parameter: v for v in parse_text(text, "text_layer").values}
    assert values["neutrophils_pct"].value == 62.1
    assert values["neutrophils_abs"].value == 3.8
    assert values["neutrophils_abs"].unit == "Tsd/µL"
    hba1c = {
        v.parameter: v.value
        for v in parse_text("HbA1c 5,4 %\nHbA1c 36 mmol/mol", "text_layer").values
    }
    assert hba1c == {"hba1c": 5.4, "hba1c_ifcc": 36.0}


def test_giga_per_litre_is_not_grams() -> None:
    text = "Leukozyten 6,2 G/l 3,9 - 10,5\nAlbumin 4,4 g/dl"
    values = {v.parameter: v for v in parse_text(text, "text_layer").values}
    assert values["leukocytes"].unit == "Tsd/µL" and values["leukocytes"].note is None


# Nothing is dropped silently.
def test_unknown_parameter_is_kept_as_unrecognised() -> None:
    text = "\n".join(
        [
            "Probenentnahme: 14.03.2026",
            "Hämoglobin 14,8 g/dl 13,5 - 17,5",
            "Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0",
            "Seite 1 von 3",
            "Teststraße 5, 12345 Beispielstadt",
        ]
    )
    report = parse_text(text, "text_layer")
    assert _by_name(report) == {"hemoglobin": 14.8}
    assert len(report.unrecognized) == 1
    unknown = report.unrecognized[0]
    assert (unknown.label, unknown.value, unknown.unit) == ("Fantasiewert Alpha", 7.5, "mg/dL")
    assert (unknown.reference_low, unknown.reference_high) == (1.0, 9.0)
    assert unknown.text == "Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0"
    assert unknown.suggested_key == "custom_fantasiewert_alpha"
    assert not unknown.qualifier


def test_unrecognised_with_qualifier_and_repeated_line() -> None:
    page = parse_lines(["Testmarker X < 0,5 ng/ml", "Testmarker X < 0,5 ng/ml"], "text_layer")
    assert len(page.unrecognized) == 1 and page.unrecognized[0].qualifier
    assert [o.kind for o in page.outcomes] == ["unrecognized", "ignored"]


def test_outcome_of_every_line_is_reported() -> None:
    page = parse_lines(["Titel", "Kalium 4,1 mmol/l 3,5 - 5,1", "Fantasiewert 3 U/l"], "text_layer")
    assert [(o.kind, o.parameter) for o in page.outcomes] == [
        ("ignored", None),
        ("known", "potassium"),
        ("unrecognized", None),
    ]


# Layout.
def test_wrapped_name_is_joined_with_the_next_line() -> None:
    lines = [
        "Glomeruläre",
        "Filtrationsrate 95 mL/min/1,73m² > 60",
        "Neutrophile Granulozyten absolut",
        "3,8 /nl 1,8 - 7,7",
        "Fantasiewert Beta",
        "12 U/l 5 - 20",
        "Kalium 4,1 mmol/l",
    ]
    page = parse_lines(lines, "text_layer")
    assert {v.parameter: v.value for v in page.values} == {
        "egfr": 95.0,
        "neutrophils_abs": 3.8,
        "potassium": 4.1,
    }
    assert [(u.label, u.value) for u in page.unrecognized] == [("Fantasiewert Beta", 12.0)]


def test_heading_is_not_glued_to_the_next_record() -> None:
    page = parse_lines(["Differentialblutbild", "Lymphozyten 30 % 20 - 45"], "text_layer")
    assert [v.parameter for v in page.values] == ["lymphocytes_pct"]
    assert page.unrecognized == []


def _row(y: float, *cells: tuple[float, str]) -> list[Word]:
    return [Word(t, x, x + 6 * len(t), y, y + 10) for x, t in cells]


def test_two_columns_are_read_column_by_column() -> None:
    words: list[Word] = []
    for i, (left, right) in enumerate(
        [("Hämoglobin", "Kalium"), ("Hämatokrit", "Natrium"), ("Ferritin", "Chlorid")]
    ):
        y = 100 + 20 * i
        words += _row(y, (40, left), (130, "14,8"), (170, "g/dl"), (330, right), (420, "4,1"))
    lines = build_lines(words, 595)
    assert lines[:3] == [
        "Hämoglobin 14,8 g/dl",
        "Hämatokrit 14,8 g/dl",
        "Ferritin 14,8 g/dl",
    ]
    assert lines[3:] == ["Kalium 4,1", "Natrium 4,1", "Chlorid 4,1"]


def test_single_column_table_is_not_split() -> None:
    words: list[Word] = []
    for i, name in enumerate(["Hämoglobin", "Hämatokrit", "Ferritin", "Kalium"]):
        y = 100 + 20 * i
        words += _row(
            y, (40, name), (200, "14,8"), (260, "g/dl"), (400, "13,5"), (430, "-"), (440, "17,5")
        )
    assert build_lines(words, 595) == [
        f"{name} 14,8 g/dl 13,5 - 17,5"
        for name in ["Hämoglobin", "Hämatokrit", "Ferritin", "Kalium"]
    ]


def test_shuffled_words_are_put_in_reading_order() -> None:
    row_a = _row(100, (40, "Hämoglobin"), (200, "14,8"), (260, "g/dl"))
    row_b = _row(120, (40, "Ferritin"), (200, "55"), (260, "ng/ml"))
    assert build_lines([*reversed(row_b), *reversed(row_a)], 595) == [
        "Hämoglobin 14,8 g/dl",
        "Ferritin 55 ng/ml",
    ]


def test_two_column_pdf_gives_all_values() -> None:
    rows = [
        ("Hämoglobin 14,8 g/dl 13,5-17,5", "Kalium 4,1 mmol/l 3,5-5,1"),
        ("Hämatokrit 44 % 40-52", "Natrium 140 mmol/l 135-145"),
        ("Ferritin 55 ng/ml 30-400", "Fantasiewert Gamma 8,2 mg/dl 1-9"),
        ("Kreatinin 0,9 mg/dl 0,7-1,2", "Chlorid 102 mmol/l 98-107"),
    ]
    report = read_document(two_column_pdf(rows), "application/pdf")
    assert _by_name(report) == {
        "hemoglobin": 14.8,
        "hematocrit": 44.0,
        "ferritin": 55.0,
        "creatinine": 0.9,
        "potassium": 4.1,
        "sodium": 140.0,
        "chloride": 102.0,
    }
    assert [(u.label, u.value) for u in report.unrecognized] == [("Fantasiewert Gamma", 8.2)]
    assert report.collected_on is not None


# Pages.
def test_every_page_of_a_long_document_is_read() -> None:
    pages = [
        ["Probenentnahme: 14.03.2026", "Hämoglobin 14,8 g/dl 13,5 - 17,5"],
        ["Seite 2", "Kalium 4,1 mmol/l 3,5 - 5,1", "Fantasiewert Delta 3 U/l"],
        ["Seite 3", "Ferritin 55 ng/ml 30 - 400"],
    ]
    report = read_document(text_pdf_pages(pages), "application/pdf")
    assert _by_name(report) == {"hemoglobin": 14.8, "potassium": 4.1, "ferritin": 55.0}
    assert report.collected_on is not None and report.collected_on.year == 2026
    assert [(p.number, p.recognized, p.unrecognized) for p in report.pages] == [
        (1, 1, 0),
        (2, 1, 1),
        (3, 1, 0),
    ]
    assert report.pages_total == 3
    assert [u.page for u in report.unrecognized] == [2]


def test_page_limit_is_thirty_and_reported() -> None:
    assert MAX_PAGES == 30
    pdf = text_pdf_pages([[f"Kalium {i % 5 + 3},1 mmol/l 3,5 - 5,1"] for i in range(33)])
    report = read_document(pdf, "application/pdf")
    assert len(report.pages) == 30 and report.pages_total == 33


def test_method_is_chosen_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Page 1 has a text layer, page 2 is only a picture: only page 2 needs Tesseract."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    from server.tests.lab_samples import scan_image

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setFont("Helvetica", 11)
    for i, line in enumerate(REPORT_LINES):
        pdf.drawString(50, 800 - 18 * i, line)
    pdf.showPage()
    pdf.drawImage(ImageReader(scan_image(["Kalium 4,1 mmol/l 3,5 - 5,1"])), 0, 0, 595, 842)
    pdf.save()
    calls = _fake_ocr(monkeypatch, [["Kalium 4,1 mmol/l 3,5 - 5,1"]])
    report = read_document(buffer.getvalue(), "application/pdf")
    assert len(calls) == 1
    assert report.method == "mixed"
    assert [(p.number, p.method) for p in report.pages] == [(1, "text_layer"), (2, "ocr")]
    assert "potassium" in _by_name(report) and "hemoglobin" in _by_name(report)


def test_scan_app_page_uses_the_way_with_more_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Picture with a thin, badly sorted invisible text layer: Tesseract finds more."""
    visible = [*REPORT_LINES]
    layer = list(reversed(REPORT_LINES[:6]))  # incomplete and in reverse order
    _fake_ocr(monkeypatch, [visible])
    report = read_document(scan_app_pdf(visible, layer), "application/pdf")
    page = report.pages[0]
    assert page.scan_app and page.method == "ocr"
    assert len(report.values) == 10
    # Which way found how many is part of the explanation.
    document = lab_parser.read_pages(scan_app_pdf(visible, layer), "application/pdf")
    assert document.pages[0].alternatives["ocr"] > document.pages[0].alternatives["text_layer"]


def test_scan_app_page_keeps_the_text_layer_when_it_is_as_good(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ocr(monkeypatch, [REPORT_LINES])
    report = read_document(scan_app_pdf(REPORT_LINES, REPORT_LINES), "application/pdf")
    assert report.pages[0].scan_app and report.pages[0].method == "text_layer"
    assert len(report.values) == 10


def test_scan_app_page_without_tesseract_falls_back_to_the_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*_args: object, **_kwargs: object) -> object:
        raise pytesseract.TesseractNotFoundError

    monkeypatch.setattr(pytesseract, "image_to_data", missing)
    report = read_document(scan_app_pdf(REPORT_LINES, REPORT_LINES), "application/pdf")
    assert report.pages[0].method == "text_layer" and len(report.values) == 10


def test_plain_text_pdf_is_not_a_scan() -> None:
    assert not read_document(text_pdf(), "application/pdf").pages[0].scan_app


# Several photos.
def test_photos_become_one_document(monkeypatch: pytest.MonkeyPatch) -> None:
    first = scan_png(["Probenentnahme: 14.03.2026", "Hämoglobin 14,8 g/dl 13,5 - 17,5"])
    second = scan_png(["Kalium 4,1 mmol/l 3,5 - 5,1", "Fantasiewert Eta 2 U/l"])
    combined = combine_images([first, second])
    assert combined.startswith(b"%PDF-")
    with pdfplumber.open(io.BytesIO(combined)) as opened:
        assert len(opened.pages) == 2
    _fake_ocr(
        monkeypatch,
        [
            ["Probenentnahme: 14.03.2026", "Hämoglobin 14,8 g/dl 13,5 - 17,5"],
            ["Kalium 4,1 mmol/l 3,5 - 5,1", "Fantasiewert Eta 2 U/l"],
        ],
    )
    report = read_document(combined, "application/pdf")
    assert _by_name(report) == {"hemoglobin": 14.8, "potassium": 4.1}
    # The date stands on page 1 only and still applies to the document.
    assert report.collected_on is not None and report.collected_on.day == 14
    assert [p.method for p in report.pages] == ["ocr", "ocr"]
    assert [u.page for u in report.unrecognized] == [2]


def test_combine_images_refuses_broken_input() -> None:
    with pytest.raises(lab_parser.UnreadableDocumentError):
        combine_images([scan_png(), b"not an image"])


def test_combine_images_applies_exif_rotation() -> None:
    image = Image.new("L", (300, 200), 255)
    exif = Image.Exif()
    exif[274] = 6  # rotated by 90 degrees
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    with pdfplumber.open(io.BytesIO(combine_images([buffer.getvalue()]))) as opened:
        assert opened.pages[0].height > opened.pages[0].width


# Remembered names.
def test_remembered_spelling_is_applied_to_the_next_report() -> None:
    line = "Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0"
    assert parse_text(line, "text_layer").values == []
    catalog = UserCatalog(synonyms={"fantasiewert alpha": "ferritin"})
    report = parse_text(line, "text_layer", catalog)
    assert [(v.parameter, v.value) for v in report.values] == [("ferritin", 7.5)]
    assert report.unrecognized == []


def test_own_parameter_is_read_with_its_name_and_unit() -> None:
    key = custom_key("Fantasiewert Alpha")
    own = Parameter("Fantasiewert Alpha", "mg/dL", (0, 1_000_000), (), "Eigene")
    catalog = UserCatalog(synonyms={"fantasiewert alpha": key}, custom={key: own})
    value = parse_text("Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0", "text_layer", catalog).values[0]
    assert (value.parameter, value.label, value.unit, value.note) == (
        "custom_fantasiewert_alpha",
        "Fantasiewert Alpha",
        "mg/dL",
        None,
    )


def test_own_spelling_wins_over_a_built_in_one() -> None:
    catalog = UserCatalog(synonyms={"kalium": "sodium"})
    assert parse_text("Kalium 140 mmol/l", "text_layer", catalog).values[0].parameter == "sodium"


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("Fantasiewert Alpha", "custom_fantasiewert_alpha"),
        ("Größe (µm) №1", "custom_groe_m_no1"),
        ("???", "custom_wert"),
    ],
)
def test_custom_key_is_a_safe_slug(label: str, key: str) -> None:
    assert custom_key(label) == key


# Explanation for the server console.
def test_explain_shows_way_lines_and_outcome_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.processing.lab_cli import format_explanation

    lines = [*REPORT_LINES[:6], "Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0"]
    _fake_ocr(monkeypatch, [lines])
    document = lab_parser.read_pages(scan_app_pdf(lines, lines[:3]), "application/pdf")
    text = format_explanation(document)
    assert "Seiten im Dokument: 1, gelesen: 1" in text
    assert "Seite 1: Texterkennung (OCR)" in text
    assert "Scan mit Textebene erkannt, beide Wege gerechnet" in text
    assert "Textebene: 0" in text and "Texterkennung (OCR): 2" in text
    assert "Wert           [hemoglobin] Hämoglobin 14,8 g/dl 13,5 - 17,5" in text
    assert "NICHT ERKANNT  Fantasiewert Alpha 7,5 mg/dl 1,0 - 9,0" in text
    assert "-              Probenentnahme: 14.03.2026" in text
