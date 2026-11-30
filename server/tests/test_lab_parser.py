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
from server.processing.lab_parser import (
    OcrUnavailableError,
    UnreadableDocumentError,
    parse_text,
    preprocess_image,
    read_document,
)
from server.tests.lab_samples import (
    EXPECTED_VALUES,
    REPORT_LINES,
    ocr_data,
    scan_image,
    scan_pdf,
    scan_png,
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
    assert [(p.number, p.method, p.scan_app) for p in report.pages] == [(1, "text_layer", False)]


def _fake_ocr(monkeypatch: pytest.MonkeyPatch, pages: list[list[str]]) -> list[tuple[str, str]]:
    """Stand-in for Tesseract: the n-th call returns the n-th page (the last one repeats)."""
    calls: list[tuple[str, str]] = []

    def fake(image: Image.Image, lang: str, config: str, timeout: int, output_type: str) -> object:
        assert image.mode == "L" and image.width >= 1600  # prepared before recognition
        assert output_type == pytesseract.Output.DICT
        calls.append((lang, config))
        return ocr_data(pages[min(len(calls), len(pages)) - 1])

    monkeypatch.setattr(pytesseract, "image_to_data", fake)
    return calls


def test_scanned_pdf_and_photo_use_text_recognition(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_ocr(monkeypatch, [REPORT_LINES])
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
