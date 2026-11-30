# Laborwerte (Blutbild)

Jährliche Blutbilder werden für Langzeittrends aufgenommen. Laborwerte sind Stufe 3: Auslesen und Speichern geschehen ausschließlich auf dem eigenen Server, es gibt keine externe KI und keinen externen Dienst.

## Ablauf

1. In der App (Reiter "Labor") ein Dokument wählen (PDF aus Dateien oder Foto aus der Mediathek) oder aufnehmen. Ein mehrseitiger Befund aus Fotos wird als **ein** Dokument gesendet (Mehrfachauswahl in der Mediathek oder Seite für Seite mit der Kamera; die App verkleinert jede Seite auf höchstens 2400 Pixel Kantenlänge und teilt die 8 MiB gleichmäßig auf).
2. `POST /v1/lab/documents`: Die App sendet die Datei als Base64 in einer signierten Anfrage (bis 8 MiB, Format siehe unten). Der Server speichert das Original verschlüsselt (Stufe 3) als Rohdatum und legt einen Auslese-Auftrag an. Dieselbe Dokument-ID noch einmal zu senden ändert nichts.
3. Auslesen auf dem Server (`server/processing/lab_parser.py`, `lab_layout.py`, `lab_parameters.py`):
   - **Pro Seite** wird entschieden. Hat die Seite eine Textebene (mindestens 40 Zeichen), werden die Wörter mit Koordinaten über pdfplumber gelesen. Sonst liest Tesseract (deutsches Sprachpaket) diese Seite, mit Wortkästen (`image_to_data`). Vorher wird das Bild nach EXIF gedreht, in Graustufen gewandelt, im Kontrast verbessert, über ein Zeilenprofil geradegerichtet (bis etwa 5 Grad) und bei kleiner Auflösung vergrößert. PDF-Seiten werden mit 300 dpi gerendert. Höchstens 30 Seiten.
   - **Scan-App-PDFs** (zum Beispiel Adobe Scan: ganzseitiges Bild mit unsichtbarer, oft durcheinander gespeicherter Textebene) werden daran erkannt, dass ein Bild mindestens 80 % der Seite deckt. Dann werden beide Wege gerechnet (Textebene und Tesseract), und pro Seite gewinnt der Weg mit mehr erkannten Werten (bei Gleichstand die Textebene).
   - **Layout:** Die Zeilen werden aus den Wortpositionen neu zusammengesetzt, nicht aus der gespeicherten Reihenfolge. Stehen auf einer Seite zwei Tabellen nebeneinander, wird erst die linke, dann die rechte Spalte gelesen (nur wenn in mindestens drei Zeilen links und rechts vollständige Werte stehen, damit die Spalten einer normalen Tabelle nicht verwechselt werden). Eine Bezeichnung, die über zwei Zeilen umbrochen ist (Name in der einen, Wert in der nächsten Zeile), wird mit der Folgezeile verbunden.
   - Aus den Zeilen werden Parameter, Wert, Einheit, Referenzbereich und Abnahmedatum erkannt. Bekannte Schreibweisen werden auf einheitliche Namen abgebildet (`GET /v1/lab/parameters` listet rund 130 Parameter in 15 Bereichen). Beim Differentialblutbild entscheidet die Einheit (`%` oder `/nl`), ob der relative oder der absolute Wert gemeint ist.
   - **Befunde aus Praxissoftware:** Ein oder zwei verirrte Zeichen vor dem Namen (Pfeile, Markierungen, die die Texterkennung als "v" oder "©" liest) werden übersprungen. Zeilen wie "Normwert: Wertebereich: 136 - 145 mmol/l" sind kein eigener Wert, sondern liefern den Referenzbereich des Werts darüber (vollständiger als die oft abgeschnittene Spalte). Typische Lesefehler in Einheiten ("mmoljl", "mg/di") werden korrigiert. Verliert die Texterkennung den Dezimalpunkt ("45" statt 4.5) und passt genau eine Verschiebung um eine Zehnerpotenz in den Referenzbereich, wird dieser Wert vorgeschlagen und zur Prüfung markiert.
   - **Nichts wird still verworfen.** Jede Zeile der Form "Bezeichnung, Zahl, Einheit", die keinem Parameter zugeordnet werden kann, kommt als nicht erkannter Wert (`unrecognized`) mit Originaltext, Seite und gelesenem Wert in den Vorschlag. Überschriften und Kopfzeilen ohne Zahl mit Einheit bleiben unberücksichtigt, sie sind keine Werte.
4. `GET /v1/lab/documents/{id}` liefert den Status (`pending`, `parsed`, `unreadable`, `failed`, `confirmed`) und bei `parsed` den Vorschlag. Die App fragt im Abstand weniger Sekunden nach, bis der Status nicht mehr `pending` ist.
5. Die App zeigt die erkannten Werte als Liste. Jeder Wert ist korrigierbar, unsichere Erkennungen sind markiert. Daneben stehen die nicht erkannten Werte. Der Nutzer kann jeden **übernehmen** (mit eigener Bezeichnung und Einheit), einem **bekannten Parameter zuordnen** oder **verwerfen**. Übernahme und Zuordnung merken sich die Schreibweise (Synonym pro Nutzer), sodass sie im nächsten Befund automatisch greift. In der App steht unter "Wie gelesen" pro Dokument: Dokument-ID, Seiten gelesen, Methode und pro Seite der Weg samt erkannten und nicht erkannten Zeilen (aus `proposal.pages`). Die Kamera braucht die Erlaubnis `NSCameraUsageDescription` (wird beim ersten Aufnehmen erfragt). Pro Dokument zeigt `proposal.pages` für jede Seite die gelesene Methode (`text_layer` oder `ocr`), ob es eine Scan-App-Seite war, und die Zahl der erkannten und nicht erkannten Zeilen. Gründe (`note`): `unit_missing`, `unit_differs`, `implausible`, `qualifier` (Wert mit `<` oder `>`), `no_reference` (nur bei Texterkennung ohne Referenzbereich).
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
{"id": "<UUID>", "content_type": "application/pdf|image/jpeg|image/png", "data": "<Base64>", "more_pages": [{"content_type": "image/jpeg|image/png", "data": "<Base64>"}]}
```

`more_pages` ist optional (höchstens 29 weitere Fotos, nur zusammen mit einem Foto als erster Seite) und ergibt **ein** Dokument aus mehreren Seiten. Alle Seiten zusammen sind höchstens 8 MiB entpackt, die Anfrage höchstens 12 MiB (die App verkleinert Fotos vor dem Senden). Die Seiten werden in der Reihenfolge der Liste gelesen. Wiederholen ändert nichts.

Der Dateityp wird am Inhalt geprüft (PDF-Kopf, JPEG- oder PNG-Signatur). Antwort: `{"id": ..., "status": "pending", "proposal": null}`.

`GET /v1/lab/documents/<UUID>`: `{"id", "status", "proposal": {"method": "text_layer|ocr|mixed|none", "collected_on": "<Datum oder null>", "values": [{"parameter", "label", "value", "unit", "reference_low", "reference_high", "uncertain", "note"}], "unrecognized": [{"label", "value", "unit", "reference_low", "reference_high", "raw_text", "page"}], "pages": [{"page", "method", "scan_app", "recognized", "unrecognized", "other_recognized"}]}}`. Unbekannte ID: `404`.

`POST /v1/lab/results`

```json
{"document_id": "<UUID>", "collected_on": "JJJJ-MM-TT", "values": [{"parameter": "hemoglobin", "value": 14.8, "unit": "g/dL", "reference_low": 13.5, "reference_high": 17.5}, {"parameter": "custom", "label": "Eigene Bezeichnung", "value": 12.5, "unit": "U/L", "remember_as": "Text aus dem Befund"}]}
```

Höchstens 200 Werte, jeder Parameter nur einmal. Erlaubt sind bekannte Parameter oder `custom` mit `label` (wird als `custom_<name>` gespeichert, der Name steht in `lab_results.label`). `remember_as` ist optional und merkt die Schreibweise aus dem Befund für diesen Nutzer (Tabelle `lab_synonyms`). Abnahmedatum nicht in der Zukunft und nicht vor 1950. Antwort: `{"document_id", "stored": true|false}`.

`GET /v1/lab/results[?parameter=hemoglobin]`: bestätigte Werte, neueste zuerst, mit `flag`. `GET /v1/lab/parameters`: bekannte Parameter mit Anzeigename, üblicher Einheit und Bereich (`group`, `group_label`).

## Einrichtung auf dem Server

Das Docker-Image enthält Tesseract und das deutsche Sprachpaket (`tesseract-ocr`, `tesseract-ocr-deu`); nach einem Update der Dateien einmal neu bauen (`docker compose build`). `VANTA_OCR_LANGUAGE` (Standard `deu`) wählt das Sprachpaket. Fehlt Tesseract, wird der Auftrag wiederholt und landet danach in der Fehlerwarteschlange (die App zeigt `failed` und bietet die manuelle Eingabe an).

Ohne Docker: `sudo apt install tesseract-ocr tesseract-ocr-deu`.

## Nachvollziehen, wie ein Dokument gelesen wurde

```bash
cd /srv/vanta
docker compose -f deploy/docker-compose.yml run --rm api python -m server.processing.lab_cli explain <dokument-id>
```

Der Befehl liest das gespeicherte Original (alle Seiten) noch einmal und zeigt pro Seite den gewählten Weg (Textebene oder Texterkennung, bei Scan-App-PDFs mit der Zahl erkannter Werte des anderen Wegs), jede gelesene Zeile und was daraus wurde (`erkannt -> parameter`, `NICHT ERKANNT`, `ignoriert`). Der Klartext erscheint nur in der Konsole, er wird nicht gespeichert und nicht protokolliert. Die Dokument-ID steht in der App beim Dokument bzw. in `lab_documents`.

## Grenzen

- Die Texterkennung ist nicht fehlerfrei, deshalb gibt es die Bestätigung. Kein Wert wird ohne sie gespeichert.
- Zeilen ohne Einheit (zum Beispiel "Ergebnis: negativ") sind keine Werte und erscheinen nicht als nicht erkannt. Fehlt etwas, kann es in der App von Hand ergänzt werden. Neue Parameter und Schreibweisen kommen in `server/processing/lab_parameters.py`, Schreibweisen einzelner Nutzer über die Zuordnung in der App.
- Höchstens 30 Seiten pro Dokument, 200 Werte pro Bestätigung.
- Referenzbereiche mit anderen Formen als `a - b`, `< a` und `> a` werden nicht erkannt und können von Hand ergänzt werden.

## Offen

- Test mit echtem Tesseract und echten Scan-App-PDFs auf dem Server.
