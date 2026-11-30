# Laborwerte (Blutbild)

Jährliche Blutbilder werden für Langzeittrends aufgenommen. Laborwerte sind Stufe 3: Auslesen und Speichern geschehen ausschließlich auf dem eigenen Server, es gibt keine externe KI und keinen externen Dienst.

## Ablauf

1. In der App (Reiter "Labor") ein Dokument wählen: PDF aus Dateien, **mehrere Fotos** aus der Mediathek (Mehrfachauswahl, bis 30, Reihenfolge der Auswahl) oder **mehrere Seiten mit der Kamera** aufnehmen (Seite für Seite, dann "auslesen").
2. `POST /v1/lab/documents`: Die App sendet die Datei als Base64 in einer signierten Anfrage (insgesamt bis 8 MiB, Format siehe unten). Bei mehreren Fotos kommt das erste in `data`, die weiteren in `more_pages`. Der Server macht daraus **ein** Dokument (ein PDF mit einer Seite pro Foto, EXIF-Drehung angewendet), speichert es verschlüsselt (Stufe 3) als Rohdatum und legt einen Auslese-Auftrag an. Dieselbe Dokument-ID noch einmal zu senden ändert nichts.
3. Auslesen auf dem Server (`server/processing/lab_parser.py`, Layout in `lab_layout.py`, Parameterliste in `lab_parameters.py`), **Seite für Seite**, höchstens 30 Seiten:
   - Seite mit Textebene (mindestens 20 Zeichen): die Wörter samt Koordinaten über pdfplumber.
   - Seite ohne Textebene (Foto, gescannt): Tesseract mit dem deutschen Sprachpaket, ebenfalls mit Wortkoordinaten (`image_to_data`). Vorher wird das Bild nach EXIF gedreht, in Graustufen gewandelt, im Kontrast verbessert, geradegerichtet (bis etwa 5 Grad) und bei kleiner Auflösung vergrößert. Gescannte Seiten werden mit 300 dpi gerendert.
   - **Scan-Apps** (z. B. Adobe Scan: ganzseitiges Bild mit unsichtbarer Textebene): Die Textebene ist oft durcheinander oder unvollständig. Solche Seiten (ein Bild deckt mindestens 80 Prozent der Seite) werden mit **beiden Wegen** gelesen, pro Seite gilt der mit mehr gefundenen Werten (bei Gleichstand die Textebene). Ist Tesseract nicht verfügbar, gilt die Textebene.
   - **Layout:** Aus den Wörtern werden Zeilen nach der senkrechten Position gebildet (die Reihenfolge in der Datei ist egal). Stehen zwei Tabellen nebeneinander, wird die Lücke zwischen den Spalten erkannt (mindestens drei Zeilen müssen übereinstimmen, beide Hälften müssen wie ein Eintrag aussehen: Name vorn, eine Zahl darin) und Spalte für Spalte gelesen. Eine auf die nächste Zeile umgebrochene Bezeichnung wird mit der Folgezeile verbunden, wenn erst beide zusammen einen Wert ergeben.
   - Aus den Zeilen werden Parameter, Wert, Einheit, Referenzbereich und Abnahmedatum erkannt (Datum von irgendeiner Seite). Bekannte Schreibweisen werden auf einheitliche Namen abgebildet (`GET /v1/lab/parameters` listet etwa 150, gruppiert nach Bereichen). Teilen sich Parameter eine Schreibweise (Prozent und absoluter Wert bei den weißen Blutkörperchen, HbA1c in % und mmol/mol), entscheidet die Einheit im Befund.
   - **Nichts wird still verworfen:** Eine Zeile der Form "Bezeichnung, Zahl, Einheit" ohne bekannten Parameter kommt als **nicht erkannter Wert** mit Originaltext in die Vorschau. Die Einheit muss direkt hinter der Zahl stehen, damit Daten, Seitenzahlen und Adressen nicht darunter fallen.
4. `GET /v1/lab/documents/{id}` liefert den Status (`pending`, `parsed`, `unreadable`, `failed`, `confirmed`) und bei `parsed` den Vorschlag. Die App fragt im Abstand weniger Sekunden nach, bis der Status nicht mehr `pending` ist.
5. Die App zeigt die erkannten Werte als Liste. Jeder Wert ist korrigierbar, unsichere Erkennungen sind markiert. Gründe (`note`): `unit_missing`, `unit_differs`, `implausible`, `qualifier` (Wert mit `<` oder `>`), `no_reference` (nur bei Texterkennung ohne Referenzbereich). Darunter stehen die **nicht erkannten Werte**: Pro Zeile entscheidet der Nutzer, ob er sie **übernimmt** (eigene Bezeichnung und Einheit, gespeichert als eigener Parameter `custom_...`), einem **bekannten Parameter zuordnet** oder **verwirft**. Bestätigen geht erst, wenn alle entschieden sind. Übernommene und zugeordnete Schreibweisen werden **gemerkt** (pro Nutzer, Tabelle `lab_synonyms`) und beim nächsten Befund automatisch angewendet; eigene Parameter stehen in `lab_custom_parameters`.
6. **Transparenz:** Pro Dokument zeigt die App unter "Wie gelesen": Seiten gelesen (von wie vielen), Methode (Textebene, Texterkennung oder gemischt) und pro Seite den genommenen Weg, die Zahl der Zeilen, erkannte und nicht erkannte Werte, bei Scan-App-Seiten den Hinweis auf den Vergleich beider Wege.
7. `POST /v1/lab/results`: Erst nach der Bestätigung werden die Werte gespeichert. Der Rückfall bei `unreadable`, `failed` oder leerer Liste ist die manuelle Eingabe, dieselbe Anfrage mit einer neuen ID (ohne Dokument) oder mit der ID des Dokuments.

## Befund nachvollziehen (Server)

```
cd /srv/vanta
docker compose --env-file .env -f deploy/docker-compose.yml exec api python -m server.processing.lab_cli explain <dokument-id>
```

(Die Dokument-ID steht in der Datenbank in `lab_documents.id`; ohne Docker direkt `python -m server.processing.lab_cli explain <dokument-id>`. Der Dienst `api` hat Schlüssel, Datenbank und Tesseract.) Gibt pro Seite den genommenen Weg, bei Scan-Apps die Zahl der Werte je Weg und jede gelesene Zeile mit ihrem Schicksal aus (`Wert [parameter]`, `NICHT ERKANNT`, `-` für ignoriert). Nur Konsole: Der Klartext des Befunds steht in dieser Ausgabe, verlässt den Server aber nicht und ist nicht Teil der Schnittstelle. Die Ausgabe nicht in Issues oder öffentliche Kanäle kopieren.

## Speicherung

- Original: `raw_items` (Quelle `lab`, Stufe 3, verschlüsselt). Der Vorschlag steht verschlüsselt in `lab_documents.proposal` und wird nach der Bestätigung gelöscht.
- Gemerkte Zuordnungen und eigene Parameter: `lab_synonyms` (Nutzer, Schreibweise in Kleinbuchstaben, Parameter) und `lab_custom_parameters` (Nutzer, Schlüssel `custom_<name>`, Bezeichnung, Einheit). Ein Wiederholen der Bestätigung ändert sie nicht.
- Bestätigte Werte: Tabelle `lab_results` (Nutzer, Dokument, Parameter, Wert, Einheit, Referenzbereich, Abnahmedatum) und als Messwerte `lab_<parameter>` in der Zeitreihe (Quelle `lab`, Zeit = Abnahmetag 00:00 UTC, Herkunft `doc-<Dokument-ID>`).
- Idempotent pro Dokument: Ist ein Dokument bestätigt, ändert jede weitere Bestätigung mit derselben ID nichts (Antwort `stored: false`).
- Keine Bewertung und keine Diagnose. Ein Wert außerhalb des Referenzbereichs wird nur gekennzeichnet (`flag`: `below` oder `above`), wie es der Befund selbst tut.

## Schnittstellen

Alle verlangen die Gerätesignatur (docs/SIGNATUR.md), strenge Schemas, unbekannte Felder werden mit `422` abgelehnt.

`POST /v1/lab/documents` (Anfrage bis 12 MiB, als einziger Endpunkt über 1 MiB)

```json
{"id": "<UUID>", "content_type": "application/pdf|image/jpeg|image/png", "data": "<Base64>", "more_pages": ["<Base64>", "..."]}
```

`more_pages` ist optional (höchstens 29 weitere Fotos, nur bei JPEG und PNG, gleicher Typ, in Seitenreihenfolge). Alle Dateien zusammen höchstens 8 MiB entpackt. Der Dateityp jeder Datei wird am Inhalt geprüft (PDF-Kopf, JPEG- oder PNG-Signatur). Antwort: `{"id": ..., "status": "pending", "proposal": null}`.

`GET /v1/lab/documents/<UUID>`: `{"id", "status", "proposal": {"method": "text_layer|ocr|mixed|none", "collected_on": "<Datum oder null>", "values": [{"parameter", "label", "value", "unit", "reference_low", "reference_high", "uncertain", "note"}], "unrecognized": [{"text", "label", "value", "unit", "reference_low", "reference_high", "qualifier", "page", "suggested_key"}], "pages": [{"number", "method", "lines", "recognized", "unrecognized", "scan_app"}], "pages_total": <Zahl>, "truncated": <true|false>}}`. Unbekannte ID: `404`.

`POST /v1/lab/results`

```json
{"document_id": "<UUID>", "collected_on": "JJJJ-MM-TT", "values": [{"parameter": "hemoglobin", "value": 14.8, "unit": "g/dL", "reference_low": 13.5, "reference_high": 17.5}],
 "remember": [{"text": "Bezeichnung im Befund", "parameter": "hemoglobin"}]}
```

Höchstens 200 Werte, jeder Parameter nur einmal, nur bekannte Parameter oder eigene (`custom_` plus Kleinbuchstaben, Ziffern, Unterstrich, höchstens 40 Zeichen; dann ist `label` Pflicht, bei bekannten Parametern verboten). `remember` ist optional (höchstens 200 Einträge): Schreibweisen, die ab dem nächsten Befund automatisch dem Parameter zugeordnet werden. Abnahmedatum Abnahmedatum nicht in der Zukunft und nicht vor 1950. Antwort: `{"document_id", "stored": true|false}`.

`GET /v1/lab/results[?parameter=hemoglobin]`: bestätigte Werte, neueste zuerst, mit `flag`. `GET /v1/lab/parameters`: bekannte Parameter mit Anzeigename und üblicher Einheit.

## Einrichtung auf dem Server

Das Docker-Image enthält Tesseract und das deutsche Sprachpaket (`tesseract-ocr`, `tesseract-ocr-deu`); nach einem Update der Dateien einmal neu bauen (`docker compose build`). `VANTA_OCR_LANGUAGE` (Standard `deu`) wählt das Sprachpaket. Fehlt Tesseract, wird der Auftrag wiederholt und landet danach in der Fehlerwarteschlange (die App zeigt `failed` und bietet die manuelle Eingabe an).

Ohne Docker: `sudo apt install tesseract-ocr tesseract-ocr-deu`.

## Grenzen

- Die Texterkennung ist nicht fehlerfrei, deshalb gibt es die Bestätigung. Kein Wert wird ohne sie gespeichert.
- Höchstens 30 Seiten pro Dokument (hat ein Dokument mehr, zeigt die App "gelesen von"), höchstens 200 Werte pro Bestätigung, 8 MiB insgesamt.
- Bekannte Parameter stehen in `server/processing/lab_parameters.py` (nach Bereichen gruppiert, Schlüssel nie umbenennen). Neue Schreibweisen kann der Nutzer selbst in der App zuordnen; neue feste Parameter kommen in dieses Modul. Die plausiblen Bereiche dort sind weite Plausibilitätsgrenzen, keine Referenzbereiche.
- Rein beschreibende Werte ("negativ", "positiv", Farben im Urinstatus) haben keine Zahl und werden nicht erfasst.
- Referenzbereiche mit anderen Formen als `a - b`, `< a` und `> a` werden nicht erkannt und können von Hand ergänzt werden.
- Die Spaltenerkennung braucht mindestens drei Zeilen mit derselben Lücke. Ein Befund mit nur ein oder zwei Zeilen in einer zweiten Spalte wird als eine Spalte gelesen (die Werte kommen dann meist als nicht erkannt in die Vorschau, nichts geht verloren).
