"""Tests for the lab report endpoints (schemas, upload, confirmation, lookup).

Schema tests need no database. The other tests need ``VANTA_TEST_DATABASE_URL`` (see
test_uploads.py) and use artificial reports (lab_samples.py).
"""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.api.auth import MAX_BODY_BYTES
from server.ingest.lab import LabConfirm, LabDocumentUpload, LabValue, range_flag
from server.processing import lab_parser
from server.tests.lab_samples import EXPECTED_VALUES, REPORT_LINES, text_pdf
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

PDF = text_pdf()


def _upload(**changes: Any) -> dict[str, Any]:
    body = {
        "id": str(uuid.uuid4()),
        "content_type": "application/pdf",
        "data": base64.b64encode(PDF).decode(),
    }
    return {**body, **changes}


def _value(**changes: Any) -> dict[str, Any]:
    value = {"parameter": "hemoglobin", "value": 14.8, "unit": "g/dL"}
    return {**value, **changes}


def _confirm(**changes: Any) -> dict[str, Any]:
    body = {
        "document_id": str(uuid.uuid4()),
        "collected_on": "2026-03-14",
        "values": [_value()],
    }
    return {**body, **changes}


def get(env: Env, device: int, path: str) -> Any:
    headers = env.signed(device, method="GET", path=path, body=b"")
    return env.client.get(path, headers=headers)


# Schema tests (no database).
@pytest.mark.parametrize(
    "changes",
    [
        {"content_type": "text/html"},
        {"content_type": "image/png"},  # content is a PDF
        {"data": base64.b64encode(b"not a pdf at all").decode()},
        {"data": "%%% not base64 %%%"},
        {"data": ""},
        {"data": base64.b64encode(b"%PDF-" + b"x" * (8 * 1024 * 1024)).decode()},  # too large
        {"id": "not-a-uuid"},
        {"extra": 1},
    ],
)
def test_upload_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LabDocumentUpload.model_validate(_upload(**changes))


def test_upload_schema_accepts_pdf_png_jpeg() -> None:
    LabDocumentUpload.model_validate(_upload())
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    LabDocumentUpload.model_validate(
        _upload(content_type="image/png", data=base64.b64encode(png).decode())
    )
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 20
    LabDocumentUpload.model_validate(
        _upload(content_type="image/jpeg", data=base64.b64encode(jpeg).decode())
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"parameter": "unknown_thing"},
        {"parameter": ""},
        {"value": -1},
        {"value": 1e9},
        {"value": float("nan")},
        {"unit": ""},
        {"unit": "x" * 33},
        {"reference_low": 5, "reference_high": 3},
        {"reference_low": -1},
        {"extra": 1},
    ],
)
def test_value_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LabValue.model_validate(_value(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"values": []},
        {"values": [_value(), _value(value=15)]},  # parameter twice
        {"values": [_value(parameter="ferritin")] * 61},  # twice
        {"values": [_value(parameter="custom", label=f"Eigener Wert {i}") for i in range(201)]},
        {"values": [_value(parameter="custom")]},  # own value without a name
        {"values": [_value(parameter="custom", label="123")]},  # no letters
        {
            "values": [
                _value(parameter="custom", label="Eigener Wert"),
                _value(parameter="custom", label="eigener-wert"),
            ]
        },
        {"values": [_value(remember_as="x")]},  # too short
        {"collected_on": "2999-01-01"},
        {"collected_on": "1900-01-01"},
        {"collected_on": "not-a-date"},
        {"document_id": "x"},
        {"extra": 1},
    ],
)
def test_confirm_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LabConfirm.model_validate(_confirm(**changes))


def test_upload_schema_more_pages() -> None:
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 20).decode()
    page = {"content_type": "image/png", "data": png}
    photo = {"content_type": "image/png", "data": png}
    ok = LabDocumentUpload.model_validate(_upload(**photo, more_pages=[page] * 29))
    assert len(ok.more_pages) == 29
    for bad in (
        {**photo, "more_pages": [page] * 30},  # 31 pages
        {"more_pages": [page]},  # first page is a PDF
        {**photo, "more_pages": [{**page, "content_type": "application/pdf"}]},
        {**photo, "more_pages": [{**page, "data": "%%%"}]},
        {**photo, "more_pages": [{**page, "extra": 1}]},
        {
            **photo,
            "more_pages": [
                {"content_type": "image/png", "data": base64.b64encode(b"nope nope").decode()}
            ],
        },
    ):
        with pytest.raises(ValidationError):
            LabDocumentUpload.model_validate(_upload(**bad))
    big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024)).decode()
    with pytest.raises(ValidationError):  # two of 5 MiB exceed the total of 8 MiB
        LabDocumentUpload.model_validate(
            _upload(
                content_type="image/png",
                data=big,
                more_pages=[{"content_type": "image/png", "data": big}],
            )
        )


def test_confirm_schema_accepts_200_values_and_custom_values() -> None:
    values = [_value(parameter="custom", label=f"Eigener Wert {i}") for i in range(200)]
    assert len(LabConfirm.model_validate(_confirm(values=values)).values) == 200
    own = LabValue.model_validate(_value(parameter="custom", label="Größe Ä"))
    assert own.key == "custom_groesse_ae"


def test_range_flag_only_marks_position() -> None:
    assert range_flag(10, 13.5, 17.5) == "below"
    assert range_flag(18, 13.5, 17.5) == "above"
    assert range_flag(15, 13.5, 17.5) is None
    assert range_flag(15, None, None) is None
    assert range_flag(5.7, None, 5.7) is None
    assert range_flag(6, None, 5.7) == "above"


# Database tests.
@db
def test_endpoints_require_signature(env: Env) -> None:
    assert env.client.post("/v1/lab/documents", json=_upload()).status_code == 401
    assert env.client.post("/v1/lab/results", json=_confirm()).status_code == 401
    for path in ("/v1/lab/results", "/v1/lab/parameters", f"/v1/lab/documents/{uuid.uuid4()}"):
        assert env.client.get(path).status_code == 401
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]


@db
def test_upload_stores_encrypted_reads_locally_and_waits_for_confirmation(
    env: Env,
) -> None:
    device = env.register()
    body = _upload()
    response = post(env, device, "/v1/lab/documents", body)
    assert response.status_code == 200, response.text

    # Original: level 3 and encrypted (neither the PDF header nor the text is visible).
    rows = env.sql("SELECT sensitivity, content_type, payload FROM raw_items")
    assert len(rows) == 1 and rows[0][0] == 3 and rows[0][1] == "application/pdf"
    stored = bytes(rows[0][2])  # type: ignore[call-overload]
    assert b"%PDF" not in stored and b"moglobin" not in stored
    assert env.sql("SELECT status, count(*) FROM queue_jobs GROUP BY status") == [("done", 1)]

    # The proposal is encrypted, too.
    proposal = env.sql("SELECT status, proposal FROM lab_documents")
    assert proposal[0][0] == "parsed" and b"hemoglobin" not in bytes(proposal[0][1])  # type: ignore[call-overload]

    status = get(env, device, f"/v1/lab/documents/{body['id']}")
    assert status.status_code == 200, status.text
    data = status.json()
    assert data["status"] == "parsed"
    assert data["proposal"]["method"] == "text_layer"
    assert data["proposal"]["collected_on"] == "2026-03-14"
    assert {v["parameter"]: v["value"] for v in data["proposal"]["values"]} == EXPECTED_VALUES

    # Nothing is stored as a value before the user confirms.
    assert env.sql("SELECT count(*) FROM lab_results") == [(0,)]
    assert env.sql("SELECT count(*) FROM measurements") == [(0,)]


@db
def test_upload_is_idempotent(env: Env) -> None:
    device = env.register()
    body = _upload()
    for _ in range(2):
        assert post(env, device, "/v1/lab/documents", body).status_code == 200
    assert env.sql("SELECT count(*) FROM raw_items") == [(1,)]
    assert env.sql("SELECT count(*) FROM lab_documents") == [(1,)]
    assert env.sql("SELECT count(*) FROM queue_jobs") == [(1,)]


@db
def test_unreadable_document_falls_back_to_manual_entry(env: Env) -> None:
    device = env.register()
    broken = _upload(data=base64.b64encode(b"%PDF-1.4 but nothing usable").decode())
    assert post(env, device, "/v1/lab/documents", broken).status_code == 200
    data = get(env, device, f"/v1/lab/documents/{broken['id']}").json()
    assert data["status"] == "unreadable" and data["proposal"] is None
    # The user can still enter values by hand under the same ID.
    manual = _confirm(document_id=broken["id"])
    assert post(env, device, "/v1/lab/results", manual).json()["stored"] is True
    assert get(env, device, f"/v1/lab/documents/{broken['id']}").json()["status"] == "confirmed"


@db
def test_nothing_recognised_gives_empty_proposal(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    device = env.register()
    empty = _upload(data=base64.b64encode(text_pdf(["Nur Text", "Keine Werte hier"])).decode())
    # Too little text for a text layer, so Tesseract would run: stand-in without text.
    monkeypatch.setattr(lab_parser, "ocr_page", lambda *_a, **_k: [])
    assert post(env, device, "/v1/lab/documents", empty).status_code == 200
    data = get(env, device, f"/v1/lab/documents/{empty['id']}").json()
    assert data["status"] == "parsed" and data["proposal"]["values"] == []


@db
def test_confirm_stores_values_once(env: Env) -> None:
    device = env.register()
    upload = _upload()
    post(env, device, "/v1/lab/documents", upload)
    # The user corrects one value and adds the reference range the report has.
    confirm = {
        "document_id": upload["id"],
        "collected_on": "2026-03-14",
        "values": [
            _value(value=14.2, reference_low=13.5, reference_high=17.5),
            _value(parameter="ferritin", value=12, unit="ng/mL", reference_low=30),
        ],
    }
    first = post(env, device, "/v1/lab/results", confirm)
    assert first.status_code == 200, first.text
    assert first.json() == {"document_id": upload["id"], "stored": True}

    results = env.sql("SELECT parameter, value, unit, collected_on FROM lab_results ORDER BY 1")
    assert [(r[0], r[1], r[2]) for r in results] == [
        ("ferritin", 12.0, "ng/mL"),
        ("hemoglobin", 14.2, "g/dL"),
    ]
    measurements = env.sql(
        "SELECT m.metric_type, m.origin, m.time, m.sensitivity, s.source_key "
        "FROM measurements m JOIN data_sources s ON s.id = m.source_id ORDER BY 1"
    )
    assert [(m[0], m[3], m[4]) for m in measurements] == [
        ("lab_ferritin", 3, "lab"),
        ("lab_hemoglobin", 3, "lab"),
    ]
    assert measurements[0][1] == f"doc-{upload['id']}"
    assert measurements[0][2] == datetime(2026, 3, 14, tzinfo=UTC)
    # Proposal is gone after confirmation.
    assert env.sql("SELECT status, proposal FROM lab_documents") == [("confirmed", None)]

    # Repeating (even with other numbers) changes nothing.
    changed = {**confirm, "values": [_value(value=99)]}
    again = post(env, device, "/v1/lab/results", changed)
    assert again.json()["stored"] is False
    assert env.sql("SELECT count(*), max(value) FROM lab_results") == [(2, 14.2)]
    assert env.sql("SELECT count(*) FROM measurements") == [(2,)]


@db
def test_manual_entry_without_document(env: Env) -> None:
    device = env.register()
    response = post(env, device, "/v1/lab/results", _confirm())
    assert response.status_code == 200, response.text
    assert env.sql("SELECT status, raw_item_id FROM lab_documents") == [("confirmed", None)]
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    assert env.sql("SELECT count(*) FROM lab_results") == [(1,)]


@db
def test_results_over_the_years_with_marks(env: Env) -> None:
    device = env.register()
    post(
        env,
        device,
        "/v1/lab/results",
        _confirm(
            collected_on="2024-02-01",
            values=[_value(value=12.9, reference_low=13.5, reference_high=17.5)],
        ),
    )
    post(
        env,
        device,
        "/v1/lab/results",
        _confirm(
            collected_on="2025-02-01",
            values=[
                _value(value=15.0, reference_low=13.5, reference_high=17.5),
                _value(parameter="ldl", value=170, unit="mg/dL", reference_high=160),
            ],
        ),
    )
    everything = get(env, device, "/v1/lab/results").json()["results"]
    assert [(r["collected_on"], r["parameter"], r["flag"]) for r in everything] == [
        ("2025-02-01", "hemoglobin", None),
        ("2025-02-01", "ldl", "above"),
        ("2024-02-01", "hemoglobin", "below"),
    ]
    only = get(env, device, "/v1/lab/results?parameter=hemoglobin").json()["results"]
    assert [r["collected_on"] for r in only] == ["2025-02-01", "2024-02-01"]
    assert only[0]["label"] == "Hämoglobin"
    assert get(env, device, "/v1/lab/results?parameter=nonsense").status_code == 422


@db
def test_parameter_catalog(env: Env) -> None:
    device = env.register()
    data = get(env, device, "/v1/lab/parameters").json()["parameters"]
    by_name = {p["parameter"]: p for p in data}
    assert by_name["hemoglobin"] == {
        "parameter": "hemoglobin",
        "label": "Hämoglobin",
        "unit": "g/dL",
        "group": "blood_count",
        "group_label": "Blutbild",
    }
    assert len(data) >= 120


@db
def test_rejected_inputs_store_nothing(env: Env) -> None:
    device = env.register()
    for path, payload in (
        ("/v1/lab/documents", _upload(content_type="text/html")),
        ("/v1/lab/documents", _upload(extra=1)),
        ("/v1/lab/results", _confirm(values=[_value(parameter="made_up")])),
        (
            "/v1/lab/results",
            _confirm(collected_on=(datetime.now(UTC) + timedelta(days=5)).date().isoformat()),
        ),
    ):
        assert post(env, device, path, payload).status_code == 422
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    assert env.sql("SELECT count(*) FROM lab_results") == [(0,)]
    assert get(env, device, f"/v1/lab/documents/{uuid.uuid4()}").status_code == 404


@db
def test_only_the_document_upload_may_be_large(env: Env) -> None:
    device = env.register()
    big = json.dumps(_confirm(note="x" * (MAX_BODY_BYTES + 1))).encode()
    assert post(env, device, "/v1/lab/results", big).status_code == 401
    # A document of a few MiB passes the body limit of the upload endpoint.
    large_pdf = b"%PDF-1.4\n" + b"0" * (3 * 1024 * 1024)
    large = _upload(data=base64.b64encode(large_pdf).decode())
    assert len(json.dumps(large)) > MAX_BODY_BYTES
    assert post(env, device, "/v1/lab/documents", large).status_code == 200


def _unknown_report(extra: str = "Fantasiewert Alpha 12,5 U/L 1 - 20") -> bytes:
    return text_pdf([*REPORT_LINES, "Natrium 140 mmol/l 135 - 145", extra])


@db
def test_unrecognised_value_is_offered_adopted_and_remembered(env: Env) -> None:
    device = env.register()
    first = _upload(data=base64.b64encode(_unknown_report()).decode())
    assert post(env, device, "/v1/lab/documents", first).status_code == 200
    proposal = get(env, device, f"/v1/lab/documents/{first['id']}").json()["proposal"]
    assert [(u["label"], u["value"], u["unit"], u["page"]) for u in proposal["unrecognized"]] == [
        ("Fantasiewert Alpha", 12.5, "U/L", 1)
    ]
    assert proposal["unrecognized"][0]["raw_text"] == "Fantasiewert Alpha 12,5 U/L 1 - 20"
    assert proposal["pages"][0]["method"] == "text_layer" and proposal["pages"][0]["page"] == 1
    assert env.sql("SELECT count(*) FROM lab_results") == [(0,)]

    # The user adopts it under an own name and assigns a second spelling to a known value.
    confirm = {
        "document_id": first["id"],
        "collected_on": "2026-03-14",
        "values": [
            _value(),
            _value(
                parameter="custom",
                label="Eigener Marker",
                value=12.5,
                unit="U/L",
                remember_as="Fantasiewert Alpha",
            ),
            _value(parameter="sodium", value=140, unit="mmol/L", remember_as="Na Serum"),
        ],
    }
    assert post(env, device, "/v1/lab/results", confirm).status_code == 200
    rows = env.sql("SELECT parameter, label FROM lab_results ORDER BY 1")
    assert rows == [
        ("custom_eigener_marker", "Eigener Marker"),
        ("hemoglobin", None),
        ("sodium", None),
    ]
    assert env.sql("SELECT synonym, parameter, label, unit FROM lab_synonyms ORDER BY 1") == [
        ("fantasiewert alpha", "custom_eigener_marker", "Eigener Marker", "U/L"),
        ("na serum", "sodium", None, None),
    ]

    # Second document: the remembered spelling applies without asking again.
    second = _upload(data=base64.b64encode(_unknown_report()).decode())
    assert post(env, device, "/v1/lab/documents", second).status_code == 200
    again = get(env, device, f"/v1/lab/documents/{second['id']}").json()["proposal"]
    assert again["unrecognized"] == []
    own = next(v for v in again["values"] if v["parameter"] == "custom_eigener_marker")
    assert (own["label"], own["value"], own["unit"]) == ("Eigener Marker", 12.5, "U/L")

    # The label shows in the results and the own parameter can be queried.
    items = get(env, device, "/v1/lab/results?parameter=custom_eigener_marker").json()["results"]
    assert [(i["label"], i["value"]) for i in items] == [("Eigener Marker", 12.5)]


@db
def test_synonyms_are_per_user(env: Env) -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from server.ingest.lab import load_synonyms

    device = env.register()
    body = _confirm(values=[_value(parameter="alt", unit="U/L", remember_as="Fantasiewert Alpha")])
    assert post(env, device, "/v1/lab/results", body).status_code == 200
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    other_id = env.sql("SELECT max(id) FROM users")[0][0]
    assert other_id != 1

    async def load(user_id: int) -> dict[str, Any]:
        engine = create_async_engine(env.sync_url.replace("+psycopg", "+asyncpg"))
        try:
            async with AsyncSession(engine) as session:
                return dict(await load_synonyms(session, user_id=user_id))
        finally:
            await engine.dispose()

    assert list(asyncio.run(load(1))) == ["fantasiewert alpha"]
    assert asyncio.run(load(int(other_id))) == {}  # type: ignore[call-overload]


@db
def test_several_photos_become_one_document(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import pytesseract

    from server.tests.lab_samples import ocr_data, scan_png, single_column_rows

    pages = iter(
        [
            single_column_rows(REPORT_LINES),
            single_column_rows(["Natrium 140 mmol/l 135 - 145"]),
            single_column_rows(["Kalium 4,1 mmol/l 3,5 - 5,1"]),
        ]
    )
    monkeypatch.setattr(pytesseract, "image_to_data", lambda *_a, **_k: ocr_data(next(pages)))
    device = env.register()
    photo = base64.b64encode(scan_png()).decode()
    body = _upload(
        content_type="image/png",
        data=photo,
        more_pages=[{"content_type": "image/png", "data": photo}] * 2,
    )
    assert post(env, device, "/v1/lab/documents", body).status_code == 200
    # One document, one reading job, three stored (encrypted) originals.
    assert env.sql("SELECT count(*) FROM lab_documents") == [(1,)]
    assert env.sql("SELECT count(*) FROM queue_jobs") == [(1,)]
    assert env.sql("SELECT count(*) FROM raw_items") == [(3,)]
    assert env.sql("SELECT page FROM lab_document_pages ORDER BY 1") == [(2,), (3,)]
    data = get(env, device, f"/v1/lab/documents/{body['id']}").json()["proposal"]
    assert data["method"] == "ocr" and [p["page"] for p in data["pages"]] == [1, 2, 3]
    names = {v["parameter"] for v in data["values"]}
    assert {"hemoglobin", "sodium", "potassium"} <= names
    assert data["collected_on"] == "2026-03-14"

    # Repeating the upload changes nothing.
    assert post(env, device, "/v1/lab/documents", body).status_code == 200
    assert env.sql("SELECT count(*) FROM raw_items") == [(3,)]
    assert env.sql("SELECT count(*) FROM lab_document_pages") == [(2,)]
