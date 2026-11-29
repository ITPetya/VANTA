# Laborwerte (Blutbild)

Jährliche Blutbilder werden für Langzeittrends aufgenommen. Laborwerte sind Stufe 3: Auslesen und Speichern geschehen ausschließlich auf dem eigenen Server, es gibt keine externe KI und keinen externen Dienst.

## Ablauf

1. In der App (Reiter "Labor") ein Dokument wählen (PDF aus Dateien oder Foto aus der Mediathek) oder aufnehmen.
2. `POST /v1/lab/documents`: Die App sendet die Datei als Base64 in einer signierten Anfrage (bis 8 MiB, Format siehe unten). Der Server speichert das Original verschlüsselt (Stufe 3) als Rohdatum und legt einen Auslese-Auftrag an. Dieselbe Dokument-ID noch einmal zu senden ändert nichts.
3. Auslesen auf dem Server (`server/processing/lab_parser.py`):
   - PDF mit Textebene (mindestens 80 Zeichen Text): Text direkt über pdfplumber.
   - Foto oder gescanntes PDF: Tesseract mit dem deutschen Sprachpaket. Vorher wird das Bild nach EXIF gedreht, in Graustufen gewandelt, im Kontrast verbessert, über ein Zeilenprofil geradegerichtet (bis etwa 5 Grad) und bei kleiner Auflösung vergrößert. Gescannte PDFs werden mit 300 dpi gerendert, höchstens 10 Seiten.
   - Aus dem Text werden Parameter, Wert, Einheit, Referenzbereich und Abnahmedatum erkannt. Bekannte Schreibweisen werden auf einheitliche Namen abgebildet (`GET /v1/lab/parameters` listet sie). Unbekannte Zeilen werden ignoriert.
4. `GET /v1/lab/documents/{id}` liefert den Status (`pending`, `parsed`, `unreadable`, `failed`, `confirmed`) und bei `parsed` den Vorschlag. Die App fragt im Abstand weniger Sekunden nach, bis der Status nicht mehr `pending` ist.
5. Die App zeigt die erkannten Werte als Liste. Jeder Wert ist korrigierbar, unsichere Erkennungen sind markiert. Gründe (`note`): `unit_missing`, `unit_differs`, `implausible`, `qualifier` (Wert mit `<` oder `>`), `no_reference` (nur bei Texterkennung ohne Referenzbereich).
6. `POST /v1/lab/results`: Erst nach der Bestätigung werden die Werte gespeichert. Der Rückfall bei `unreadable`, `failed` oder leerer Liste ist die manuelle Eingabe, dieselbe Anfrage mit einer neuen ID (ohne Dokument) oder mit der ID des Dokuments.

## Speicherung

- Original: `raw_items` (Quelle `lab`, Stufe 3, verschlüsselt). Der Vorschlag steht verschlüsselt in `lab_documents.proposal` und wird nach der Bestätigung gelöscht.
- Bestätigte Werte: Tabelle `lab_results` (Nutzer, Dokument, Parameter, Wert, Einheit, Referenzbereich, Abnahmedatum) und als Messwerte `lab_<parameter>` in der Zeitreihe (Quelle `lab`, Zeit = Abnahmetag 00:00 UTC, Herkunft `doc-<Dokument-ID>`).
- Idempotent pro Dokument: Ist ein Dokument bestätigt, ändert jede weitere Bestätigung mit derselben ID nichts (Antwort `stored: false`).
- Keine Bewertung und keine Diagnose. Ein Wert außerhalb des Referenzbereichs wird nur gekennzeichnet (`flag`: `below` oder `above`), wie es der Befund selbst tut.

## Schnittstellen

Alle verlangen die Gerätesignatur (docs/SIGNATUR.md), strenge Schemas, unbekannte Felder werden mit `422` abgelehnt.

`POST /v1/lab/documents` (Anfrage bis 12 MiB, als einziger Endpunkt über 1 MiB)

```json
{"id": "<UUID>", "content_type": "application/pdf|image/jpeg|image/png", "data": "<Base64, höchstens 8 MiB entpackt>"}
```

Der Dateityp wird am Inhalt geprüft (PDF-Kopf, JPEG- oder PNG-Signatur). Antwort: `{"id": ..., "status": "pending", "proposal": null}`.

`GET /v1/lab/documents/<UUID>`: `{"id", "status", "proposal": {"method": "text_layer|ocr|none", "collected_on": "<Datum oder null>", "values": [{"parameter", "label", "value", "unit", "reference_low", "reference_high", "uncertain", "note"}]}}`. Unbekannte ID: `404`.

`POST /v1/lab/results`

```json
{"document_id": "<UUID>", "collected_on": "JJJJ-MM-TT", "values": [{"parameter": "hemoglobin", "value": 14.8, "unit": "g/dL", "reference_low": 13.5, "reference_high": 17.5}]}
```

Höchstens 60 Werte, jeder Parameter nur einmal, nur bekannte Parameter, Abnahmedatum nicht in der Zukunft und nicht vor 1950. Antwort: `{"document_id", "stored": true|false}`.

`GET /v1/lab/results[?parameter=hemoglobin]`: bestätigte Werte, neueste zuerst, mit `flag`. `GET /v1/lab/parameters`: bekannte Parameter mit Anzeigename und üblicher Einheit.

## Einrichtung auf dem Server

Das Docker-Image enthält Tesseract und das deutsche Sprachpaket (`tesseract-ocr`, `tesseract-ocr-deu`); nach einem Update der Dateien einmal neu bauen (`docker compose build`). `VANTA_OCR_LANGUAGE` (Standard `deu`) wählt das Sprachpaket. Fehlt Tesseract, wird der Auftrag wiederholt und landet danach in der Fehlerwarteschlange (die App zeigt `failed` und bietet die manuelle Eingabe an).

Ohne Docker: `sudo apt install tesseract-ocr tesseract-ocr-deu`.

## Grenzen

- Die Texterkennung ist nicht fehlerfrei, deshalb gibt es die Bestätigung. Kein Wert wird ohne sie gespeichert.
- Es werden nur bekannte Parameter erkannt. Fehlt einer, kann er in der App von Hand ergänzt werden. Neue Parameter und Schreibweisen kommen in `PARAMETERS` in `server/processing/lab_parser.py`.
- Referenzbereiche mit anderen Formen als `a - b`, `< a` und `> a` werden nicht erkannt und können von Hand ergänzt werden.
