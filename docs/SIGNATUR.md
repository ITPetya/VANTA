# Signierte Anfragen und Geräte-Registrierung

Dieses Dokument legt das Format fest, das die App exakt nachbauen muss. Umsetzung auf dem Server: `server/api/signing.py` und `server/api/auth.py`.

## Schlüssel

- Die App erzeugt in der Secure Enclave einen Schlüssel auf der Kurve P-256 (`kSecAttrKeyTypeECSECPrimeRandom`, 256 Bit, `kSecAttrTokenIDSecureEnclave`). Der private Schlüssel verlässt das Gerät nie.
- Der öffentliche Schlüssel wird mit `SecKeyCopyExternalRepresentation` ausgelesen. Das ergibt den unkomprimierten Punkt nach X9.62: 65 Bytes (`0x04 || X || Y`). Er wird als Base64 (Standardalphabet, mit Padding, 88 Zeichen) übertragen.

## Registrierung (einmalig, nur intern)

Die Registrierung läuft nie über eine aus dem Internet erreichbare Schnittstelle. Auf dem Tailscale-Listener wird sie nur freigeschaltet, solange `VANTA_ALLOW_REGISTRATION=true` gesetzt ist (Ablauf siehe docs/APP.md).

1. Auf dem Server einen Code erzeugen: `python -m server.api.devices_cli create-code` (im Container: `docker compose exec api python -m server.api.devices_cli create-code`). Der Code ist einmalig und standardmäßig 10 Minuten gültig (`VANTA_REGISTRATION_CODE_TTL_SECONDS`). In der Datenbank steht nur sein Hash. Format: vier Gruppen zu je 5 Zeichen, getrennt durch Bindestriche. Groß- und Kleinschreibung und Bindestriche werden ignoriert.
2. Die App sendet an den internen Endpunkt:

```
POST /internal/devices/register
Content-Type: application/json

{"code": "<Code>", "name": "<Gerätename, 1 bis 100 Zeichen>", "public_key": "<Base64, 88 Zeichen>"}
```

Antwort `200`: `{"device_id": <Zahl>}`. Die App speichert die `device_id`. Ungültiger, benutzter oder abgelaufener Code: `403`. Fehlerhafte Eingaben (unbekannte Felder, ungültiger Schlüssel): `422`.

Weitere Befehle: `python -m server.api.devices_cli list` zeigt die Geräte, `python -m server.api.devices_cli revoke <device_id>` sperrt ein Gerät.

## Signierte Anfrage

Jede Anfrage an einen öffentlichen Endpunkt (Pfad `/v1/...`) trägt vier Header:

| Header | Inhalt |
|---|---|
| `X-Vanta-Device` | `device_id` aus der Registrierung, Dezimalzahl |
| `X-Vanta-Timestamp` | Unix-Zeit in ganzen Sekunden (UTC), Dezimalzahl |
| `X-Vanta-Nonce` | 16 Zufallsbytes als 32 Zeichen Kleinbuchstaben-Hex, pro Anfrage neu |
| `X-Vanta-Signature` | Base64 (Standardalphabet) der Signatur |

### Signierte Nachricht

Eine UTF-8-Zeichenkette aus sechs Zeilen, getrennt durch ein einzelnes `\n` (ohne abschließendes `\n`):

```
VANTA-SIG-1
<METHODE in Großbuchstaben>
<Pfad inklusive Query-String, z. B. /v1/ping oder /v1/x?a=1>
<Zeitstempel, exakt wie im Header>
<Nonce, exakt wie im Header>
<SHA-256 des rohen Anfrage-Inhalts als Kleinbuchstaben-Hex>
```

- Pfad und Query-String stehen so, wie sie in der Anfrage gesendet werden (kein erneutes Kodieren).
- Bei Anfragen ohne Inhalt wird der Hash der leeren Eingabe verwendet: `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.
- Maximale Größe des Inhalts: 1 MiB. Einzige Ausnahme ist `POST /v1/lab/documents` (Laborbefunde, bis 12 MiB, siehe docs/LABOR.md).

### Signatur

ECDSA über P-256 mit SHA-256 über die oben beschriebenen Bytes. In Swift: `SecKeyCreateSignature(key, .ecdsaSignatureMessageX962SHA256, message, &error)`. Das Ergebnis ist die DER-kodierte Signatur (ASN.1 `SEQUENCE { r, s }`, höchstens 72 Bytes), die Base64-kodiert in den Header kommt.

## Prüfung auf dem Server

Reihenfolge: Header-Format, Gerät bekannt und nicht gesperrt, Signatur, Zeitstempel, Nonce.

- Zeitstempel: Abweichung von der Serveruhr höchstens `VANTA_AUTH_TOLERANCE_SECONDS` (Standard 60 Sekunden, in beide Richtungen). Die iPhone-Uhr sollte automatisch gestellt sein.
- Nonce: Wird pro Gerät gespeichert, eine zweite Anfrage mit derselben Nonce wird abgelehnt. Gespeichert werden nur Nonces authentischer Anfragen. Nonces, die älter als das doppelte Toleranzfenster sind, werden gelöscht, weil ihr Zeitstempel ohnehin nicht mehr gilt.
- Jede Ablehnung antwortet mit `401` und dem festen Text `unauthorized`, ohne den Grund zu nennen. Der Grund (`bad_signature`, `replayed_nonce`, `timestamp_out_of_range`, `unknown_device`, `device_revoked`, `body_too_large` oder ein Fehler im Header-Format) steht nur im Protokoll (Tabelle `rejected_requests`, mit Methode, Pfad und Zeit, nie mit Inhalt).
- Bei Erfolg wird `last_seen_at` des Geräts aktualisiert.

Wiederholung einer Anfrage nach einem Verbindungsabbruch: neue Nonce und neuer Zeitstempel erzeugen und neu signieren. Die Verarbeitung der Daten selbst bleibt über ihre eindeutige ID idempotent.

## Test der Verbindung

`GET /v1/ping` liefert bei gültiger Signatur `200` mit `{"status": "ok"}`.

## Hinweise für das Gateway

- Der Pfad, den der Server sieht, muss dem signierten Pfad entsprechen. Das Gateway darf Pfad und Query-String nicht umschreiben.
- Das Gateway reicht nur Pfade unter `/v1/` durch. `/internal/` bleibt unerreichbar.
- **Einzige Ausnahme ohne Signatur:** `GET /whoop/callback` (Weiterleitung nach der WHOOP-Anmeldung, der Browser des Nutzers kann nicht signieren). Nur GET, nur die Parameter `code` und `state`. Geschützt durch einen signierten, 10 Minuten gültigen, einmal verwendbaren und an den Nutzer gebundenen `state` (docs/QUELLEN.md).

## Upload-Endpunkte

Alle Upload-Endpunkte verlangen eine gültige Signatur und nehmen einen Stapel von höchstens 500 Einträgen. Unbekannte Felder, falsche Typen oder Werte außerhalb des Bereichs führen zu `422`, und es wird nichts gespeichert. Die Antwort enthält die IDs, die der Server hat (neu oder schon vorher); die App markiert genau diese als hochgeladen. Doppelt gesendete IDs bleiben folgenlos und werden trotzdem bestätigt.

`POST /v1/health/samples`

```json
{"entries": [{"id": "<UUID>", "metric": "heartRate", "value": 62, "start": "<ISO 8601 mit Zeitzone>", "end": "<ISO 8601 mit Zeitzone>", "source": "<optional, max. 100 Zeichen>", "energy_kcal": 300}]}
```

`source` ist die Quelle des Werts (HKSource, z. B. Gerät oder App) und wird pro Wert gespeichert (Spalte `origin` der Zeitreihe, Teil des Schlüssels: mehrere Quellen für denselben Typ und Zeitpunkt überschreiben sich nicht; fehlt sie, gilt `unknown`). Auswertungen wählen pro Typ eine Quelle, damit nichts doppelt gezählt wird. `energy_kcal` (0 bis 20000) ist nur bei `workout` erlaubt. `steps` und `activeEnergy` sendet die App als Tagessummen aus HealthKit (Überschneidungen zwischen Quellen bereinigt), ein Eintrag pro abgeschlossenem Tag mit stabiler ID.

Werte pro `metric`: `heartRate` und `restingHeartRate` 20 bis 250 (Schläge/min), `hrv` 0,1 bis 500 (ms), `bodyMass` 20 bis 500 (kg), `steps` 0 bis 100000, `sleep` ganze Zahl 0 bis 5 (HealthKit-Schlafkategorie, Dauer aus `start` und `end`), `bloodGlucose` 10 bis 800 (mg/dl), `bodyFatPercentage` 1 bis 80 (%), `leanBodyMass` 10 bis 300 (kg), `bmi` 8 bis 100, `respiratoryRate` 1 bis 100 (Atemzüge/min), `oxygenSaturation` 30 bis 100 (%), `activeEnergy` 0 bis 20000 (kcal), `workout` ganze Zahl 0 bis 3000 (HKWorkoutActivityType, Dauer aus `start` und `end`, braucht eine Dauer). `end` liegt nicht vor `start`, höchstens 24 Stunden danach.

`POST /v1/health/daily`

Einmaliger Import der Health-Historie als Tageswerte (getrennt von Einzelwerten, Stufe 3):

```json
{"entries": [{"id": "<UUID>", "metric": "bodyMass", "stat": "avg", "day": "2026-01-31", "value": 70.5, "source": "<optional, max. 100 Zeichen>"}]}
```

Erlaubt sind `metric` und `stat` nur in diesen Kombinationen: `bodyMass`, `bodyFatPercentage`, `restingHeartRate`, `hrv`, `respiratoryRate`, `oxygenSaturation` mit `avg`; `steps`, `activeEnergy` und `sleepDuration` (Schlafdauer in Sekunden, Zeit im Schlaf, dem Tag des Aufwachens zugeordnet) mit `sum`; `bloodGlucose` mit `avg`, `min` und `max` (je ein Eintrag). Wertebereiche wie bei Einzelwerten, `sleepDuration` 0 bis 86400. `day` ist der Kalendertag des Geräts (`JJJJ-MM-TT`, nicht in der Zukunft). Gespeichert wird in der Zeitreihe als Typ `daily_...` (z. B. `daily_body_mass`, `daily_blood_glucose_mean`), Zeit ist der Tag um 00:00 UTC, `origin` ist `source`. Pro Tag, Typ und Quelle gibt es genau einen Wert, ein erneuter Import ändert nichts.

`POST /v1/feedback`

```json
{"entries": [{"id": "<UUID>", "notification_id": "<max. 100 Zeichen>", "event": "delivered|opened|dismissed", "event_date": "<ISO 8601 mit Zeitzone>", "seconds_to_open": 12.5}]}
```

`seconds_to_open` ist optional und nur bei `opened` erlaubt.

Antwort beider Endpunkte: `{"accepted_ids": ["<UUID>", ...]}`.

Ablauf auf dem Server: Eintrag verschlüsselt als Rohdatum speichern (Gesundheit Stufe 3, Feedback Stufe 2), Job in die Warteschlange, danach Messwert in die Zeitreihe bzw. Feedback-Zeile. Jeder erfolgreiche Upload meldet die Quelle (`healthkit` bzw. `app_feedback`) an die Selbstüberwachung.

## Status-Endpunkt

`GET /v1/status` verlangt eine gültige Signatur und liefert nur Daten des Nutzers, dem das Gerät gehört.

```json
{"server": "ok", "generated_at": "<ISO 8601>", "sources": [{"source_key": "<max. 100 Zeichen>", "online": true, "last_sync": "<ISO 8601 oder null>"}], "sensors": [{"metric": "<max. 50 Zeichen>", "origin": "<max. 100 Zeichen>", "online": true}], "last_backup": "<ISO 8601 oder null>"}
```

`sensors` zeigt pro Messart und Herkunft online/offline (nur Messarten, die schon einmal geliefert wurden, siehe docs/SENSOREN.md). Eine Quelle gilt als offline, wenn sie länger als erwartet still war oder nie gemeldet hat. Fehlertexte, Warteschlangenlängen, Intervalle, Pfade und Versionen sind bewusst nicht enthalten (der interne Status unter `/internal/status` bleibt über Tailscale erreichbar).

## Erkenntnisse der Trendlogik

Beide Endpunkte verlangen eine gültige Signatur und liefern oder ändern nur Daten des Nutzers, dem das Gerät gehört. Die Erkenntnisse entstehen auf dem Server (siehe docs/TRENDS.md), die Texte sind Stufe 3 und werden nur an das verifizierte Gerät ausgeliefert.

`GET /v1/insights?status=new|seen&limit=1..100`

Beide Parameter sind optional (ohne `status` alle, `limit` Standard 50, höchstens 100), neueste zuerst. Unbekannte Werte führen zu `422`.

```json
{"insights": [{"id": "<UUID>", "kind": "spike|streak|trend|sensor_missing", "metric": "<max. 50 Zeichen>", "origin": "<max. 100 Zeichen>", "period_start": "JJJJ-MM-TT", "period_end": "JJJJ-MM-TT", "severity": 1, "text": "<deutsche Begründung, max. 500 Zeichen>", "created_at": "<ISO 8601>", "status": "new|seen", "resolved_at": "<ISO 8601 oder null>"}]}
```

`severity` ist 1 (Hinweis), 2 (deutlich) oder 3 (stark).

`POST /v1/insights/seen`

```json
{"ids": ["<UUID>", "..."]}
```

Höchstens 100 IDs (mindestens eine), unbekannte Felder werden mit `422` abgelehnt. Die Antwort enthält die IDs, die dem Nutzer gehören (jetzt oder schon vorher quittiert); fremde oder unbekannte IDs werden ignoriert und nicht bestätigt. Wiederholen ändert nichts.

```json
{"seen_ids": ["<UUID>", "..."]}
```

## Nachrichten

Beide Endpunkte verlangen eine gültige Signatur. Die Artikel sind Stufe 1 (nur Überschrift, Anreißer und Link aus dem Feed, nie Volltexte). Die Ereignisse sind Stufe 2 und liegen verschlüsselt. Hintergrund: docs/NEWS.md.

`GET /v1/news?limit=1..100`

`limit` ist optional (Standard 50, höchstens 100), neueste zuerst. Ausgeblendete Artikel fehlen. Unbekannte oder ungültige Werte führen zu `422`.

```json
{"news": [{"id": "<UUID>", "title": "<max. 500 Zeichen>", "summary": "<Anreißer, max. 2000 Zeichen, oder null>", "link": "<https- oder http-Adresse, max. 2000 Zeichen>", "published_at": "<ISO 8601>", "source": "<max. 100 Zeichen>", "section": "<Rubrik, max. 100 Zeichen, oder null>", "paywall": false, "opened": false, "saved": false}]}
```

`paywall` ist nur `true`, wenn der Feed den Artikel als Bezahlinhalt kennzeichnet. `opened` ist `true`, wenn der Nutzer den Artikel schon geöffnet hat, `saved`, wenn er ihn für später gemerkt hat.

`POST /v1/news/events`

```json
{"entries": [{"id": "<UUID, von der App vergeben>", "article_id": "<UUID des Artikels>", "event": "shown|opened|dismissed|read|saved|shared", "event_date": "<ISO 8601 mit Zeitzone>", "dwell_seconds": 95, "scroll_percent": 80, "finished": false, "word_count": 700}]}
```

Die vier Lesefelder gehören nur zum Ereignis `read` (eine Lesesitzung im Leser). Dort sind `dwell_seconds` (0 bis 86400), `scroll_percent` (0 bis 100) und `finished` Pflicht, `word_count` (0 bis 100000, nur die Länge, nie der Text) ist optional. Bei allen anderen Ereignissen führt jedes Lesefeld zu `422`.

Höchstens 500 Einträge, mindestens einer. `event_date` liegt höchstens einen Tag in der Zukunft und höchstens 366 Tage zurück. Unbekannte Felder, falsche Typen oder unbekannte Ereignisse führen zu `422`, und es wird nichts gespeichert. Antwort wie bei den anderen Uploads: `{"accepted_ids": ["<UUID>", ...]}`. Doppelt gesendete IDs bleiben folgenlos und werden bestätigt. Ein Ereignis für einen Artikel, den der Server nicht (mehr) kennt, wird trotzdem gespeichert.

`POST /v1/news/shared`

```json
{"id": "<UUID, von der App vergeben>", "url": "<https-Adresse, max. 2000 Zeichen>", "title": "<max. 300 Zeichen, optional>", "shared_at": "<ISO 8601 mit Zeitzone>"}
```

Ein geteilter Link aus einer anderen App (Kurzbefehle-Aktion "An VANTA senden"). Nur `https` (Port 443 oder keiner, keine Zugangsdaten in der Adresse, keine Leer- oder Steuerzeichen), sonst `422`. `shared_at` höchstens einen Tag in der Zukunft und 366 Tage zurück. Unbekannte Felder führen zu `422`, und es wird nichts gespeichert. Antwort `{"accepted_id": "<UUID>"}`. Dieselbe ID noch einmal gesendet bleibt folgenlos.

`GET /v1/news/shared?limit=1..100`

Eigene geteilte Links, zuletzt geteilte zuerst, im selben Format wie `GET /v1/news`.

## Suche

`GET /v1/search?q=<Frage>&source=<Quelle>&since=<ISO 8601>&until=<ISO 8601>&limit=1..30`

Signatur Pflicht. Nur lesend. `q` 1 bis 200 Zeichen. `source` ist wiederholbar (`mail`, `news`, `calendar`, `briefing`, `entity`), `since` und `until` brauchen eine Zeitzone, sonst und bei allen anderen Werten `422`. Antwort `{"mode": "hybrid"|"keyword", "hits": [...]}`, je Treffer `source_type`, `title`, `snippet`, `occurred_at`, `score`, `card_id` (Detailansicht über `GET /v1/feed/cards/{card_id}`) oder `entity_id`. Nur Stufe 1 und 2, nur eigene Daten. Hintergrund: docs/SUCHE.md.

## Newsfeed

Beide Endpunkte verlangen eine gültige Signatur. Der Server wählt aus und sortiert, die App stellt nur dar. Die Karten sind Stufe 2 und 3 (Erkenntnisse), der Server entschlüsselt sie nur für das geprüfte Gerät. Es gibt keinen KI-Aufruf. Hintergrund: docs/BRIEFING.md.

`GET /v1/feed?cursor=<ISO 8601>`

`cursor` ist optional und kommt aus `next_cursor` der vorigen Antwort (Zeitzone nötig, nicht in der Zukunft, höchstens 30 Tage zurück), sonst `422`. Unbekannte Parameter werden ignoriert.

```json
{"cards": [{"id": "<Art>:<UUID>", "kind": "briefing|insight|today|mail|news", "title": "<max. 200 Zeichen>", "text": "<max. 600 Zeichen>", "at": "<ISO 8601>", "priority": 1, "reason": "<Warum sehe ich das?, max. 200 Zeichen>", "target": {"type": "briefing|insight|lesson|event|mail|article", "id": "<UUID>", "link": "<https- oder http-Adresse oder null>"}, "read": false, "feedback": "useful|not_useful|null"}], "next_cursor": "<ISO 8601 oder null>", "unavailable": ["mail"]}
```

- `id` ist `news:`, `mail:`, `insight:`, `lesson:`, `event:` oder `briefing:` plus UUID, dieselbe Kennung wie im Briefing und im Feedback.
- `priority` ist 1 (Hinweis), 2 (wichtig) oder 3 (dringend). `link` gibt es nur bei Artikeln, alle anderen Ziele löst die App selbst auf.
- Reihenfolge: ungelesene vor gelesenen, das Briefing zuerst, dann Dringlichkeit, Relevanz (Interessenprofil), Zeit. Weggewischte Karten fehlen.
- Eine Seite deckt zwei Tage ab. `next_cursor` ist der Beginn dieses Fensters und der `cursor` der nächsten, älteren Seite; `null`, wenn 30 Tage erreicht sind.
- `unavailable` nennt die Arten, deren Quelle gerade nicht gelesen werden konnte (ihre Karten fehlen, das ist etwas anderes als "nichts zu melden").
- Mails zeigen nur Absender (`title`) und Kurzfassung (`text`), nie den Betreff.
- `feedback` ist die jeweils letzte Bewertung (`useful` oder `not_useful`) aus den Ereignissen der Karte (gleiche Quelle wie `read`), `null` ohne Bewertung. Wechselt der Nutzer von hoch auf runter und zurück, gilt die zuletzt gegebene.

`GET /v1/feed/cards/{card_id}`

Details einer Karte, nur eigene Daten. `card_id` ist die Kennung der Karte (`<Art>:<UUID>`, sonst `422`, bevor etwas gelesen wird). Unbekannte Karten und Karten anderer Nutzer geben `404`. Gültige Signatur nötig.

```json
{"id": "<Art>:<UUID>", "kind": "briefing|insight|today|mail|news", "title": "<max. 300 Zeichen>", "at": "<ISO 8601>", "fields": [{"label": "<max. 100 Zeichen>", "value": "<max. 1000 Zeichen>"}], "body": "<max. 3000 Zeichen oder null>", "link": "<https- oder http-Adresse oder null>", "feedback": "useful|not_useful|null", "read": false}
```

- Höchstens 20 Felder, unbekannte Felder gibt es nicht. Leere Werte werden weggelassen.
- **Mail** (Stufe 2, geht nur an das geprüfte Gerät): Absender (Name und Adresse), Betreff, Empfangszeit, Konto, Ordner, Einordnung (Zusammenfassung, Handlung nötig, Frist, Dringlichkeit, Themen), `body` ist der Anfang der Textfassung, auf 3000 Zeichen gekürzt. Fehlt die Einordnung oder ist sie leer (z. B. Briefing ohne KI), steht das Feld "Einordnung: Keine KI-Einordnung vorhanden".
- **Artikel:** Titel, Quelle, Rubrik, Zeit, Anreißer, Zusammenfassung und Themen der Einordnung, `link`.
- **Erkenntnis** (Stufe 3, nur Trendlogik, nichts an die KI): `body` ist der volle Text, Felder Zeitraum, Messart, Herkunft, Schweregrad.
- **Heute:** Stundenplan mit Fach, Zeit, Status, Lehrkräften, Räumen, Klassen, Vertretungstext und Zeitpunkt der erkannten Änderung; Termin mit Titel, Zeit, Ort, Kalender, Teilnehmerzahl, Status, `body` sind die Notizen. Der alte Stand vor einer Änderung wird nicht gespeichert und deshalb nicht angezeigt.
- **Briefing:** nur ein Verweis (keine Felder), die App öffnet das Briefing wie bisher.
- Es gibt keinen KI-Aufruf. Texte aus Mails, Artikeln und Terminen sind Daten und werden nur gekürzt weitergereicht.

`POST /v1/feed/events`

```json
{"entries": [{"id": "<UUID, von der App vergeben>", "card_id": "<Art>:<UUID>", "event": "seen|opened|dismissed|useful|not_useful", "event_date": "<ISO 8601 mit Zeitzone>"}]}
```

Höchstens 500 Einträge, mindestens einer. `event_date` liegt höchstens einen Tag in der Zukunft und höchstens 366 Tage zurück. Unbekannte Felder, ein `card_id` ohne bekannte Art und UUID oder unbekannte Ereignisse führen zu `422`, und es wird nichts gespeichert. Antwort wie bei den anderen Uploads: `{"accepted_ids": ["<UUID>", ...]}`. Doppelt gesendete IDs bleiben folgenlos.

Bewertungen (`useful`, `not_useful`) dürfen sich ändern: bei erneutem Senden derselben Bewertung gilt der spätere Zeitpunkt, so bleibt "zuletzt bewertet" richtig.

`seen` wird als Feedback `delivered` gespeichert, die anderen Ereignisse unter ihrem Namen. Bei `news:`-Karten entsteht zusätzlich ein Nachrichten-Ereignis (`shown`, `opened`, `dismissed`), damit das Interessenprofil lernt und ein weggewischter Artikel auch in der Nachrichtenliste fehlt.

## Kalender

Der Endpunkt verlangt eine gültige Signatur. Die App liest alle Kalender des iPhones über EventKit (nur lesend) und sendet eine Momentaufnahme ihres Zeitfensters (Start: 7 Tage zurück bis 60 Tage voraus, in der App einstellbar). Der Server erkennt neue, geänderte und gelöschte Termine durch Vergleich der Momentaufnahmen. Alles Persönliche ist Stufe 2 und liegt verschlüsselt. Hintergrund: docs/KALENDER.md.

`POST /v1/calendar/snapshot`

```json
{"snapshot_id": "<UUID, pro Upload von der App vergeben>", "generated_at": "<ISO 8601 mit Zeitzone>", "window_start": "<ISO 8601 mit Zeitzone>", "window_end": "<ISO 8601 mit Zeitzone>", "events": [{"id": "<1 bis 300 Zeichen>", "title": "<max. 200 Zeichen>", "start": "<ISO 8601 mit Zeitzone>", "end": "<ISO 8601 mit Zeitzone>", "all_day": false, "location": "<optional, max. 200 Zeichen>", "notes": "<optional, max. 300 Zeichen>", "calendar": "<max. 100 Zeichen>", "attendee_count": 2, "status": "none|confirmed|tentative|canceled", "last_modified": "<optional, ISO 8601 mit Zeitzone>"}]}
```

- `id` ist die stabile ID des Termins: Kalender-Termin-ID, bei Serien plus Beginn des Vorkommens (`<ID>|<Beginn>`). Für den Server ist sie undurchsichtig.
- `events` enthält alle Termine, die das Fenster berühren, höchstens 800 (sonst `422`; die App sendet dann nichts und zeigt einen Hinweis, damit nie ein abgeschnittener Stand als Löschung gilt). Doppelte IDs, Termine außerhalb des Fensters, `end` vor `start` oder mehr als 366 Tage Dauer, unbekannte Felder und Zeiten ohne Zeitzone führen zu `422`, und es wird nichts gespeichert.
- `generated_at` liegt höchstens einen Tag in der Zukunft und höchstens 366 Tage zurück, das Fenster ist höchstens 800 Tage lang. Eine ältere Momentaufnahme (später erneut gesendet) ändert den Stand nicht mehr.
- Antwort: `{"accepted_ids": ["<snapshot_id>"]}`. Die App merkt sich den Stand erst nach dieser Bestätigung. Dieselbe `snapshot_id` erneut zu senden bleibt folgenlos und wird bestätigt.

Ablauf auf dem Server: Momentaufnahme verschlüsselt als Rohdatum speichern (Stufe 2), Job in die Warteschlange, dann Vergleich mit dem gespeicherten Stand des Fensters: neu (`new`), anders (`changed`) oder im Fenster nicht mehr enthalten (`deleted`). Änderungen an Terminen, die in den nächsten 24 Stunden beginnen oder laufen, sind `urgent`. Jeder erfolgreiche Upload meldet die Quelle `calendar` an die Selbstüberwachung (erwartet: täglich).

## Quellen

Alle Endpunkte verlangen eine gültige Signatur und gelten nur für den Nutzer, dem das Gerät gehört. Hintergrund, Arten und Regeln für Adressen: docs/QUELLEN.md. **Geheimnisse sind nur schreibbar:** keine Antwort enthält je ein Passwort, auch nicht teilweise. Unbekannte Felder, falsche Typen, Werte außerhalb der Bereiche und nicht erlaubte Adressen (private oder lokale Adressen, IP-Adressen, falscher Port, `http`, fremde Untis-Domäne) führen zu `422`, und es wird nichts gespeichert. Fremde oder unbekannte Schlüssel ergeben `404`.

`GET /v1/sources`

```json
{"sources": [{"kind": "mail_imap|untis|rss|whoop", "key": "<a-z, 0-9, _, max. 40 Zeichen>", "name": "<max. 100 Zeichen>", "active": true, "settings": {}, "status": "ok|error|pending|inactive|needs_secret|not_connected", "has_secret": false, "last_success_at": "<ISO 8601 oder null>", "last_error": "<max. 500 Zeichen oder null, ohne Geheimnisse>"}]}
```

`POST /v1/sources` (Antwort `201` mit der Quelle wie oben, `409` bei vorhandenem Schlüssel, bei einer Art, die nur einmal erlaubt ist, oder ab 50 Quellen)

```json
{"kind": "mail_imap|untis|rss|whoop", "key": "<a-z, 0-9, _, max. 40 Zeichen>", "name": "<1 bis 100 Zeichen>", "settings": {}, "active": true, "secret": "<optional, 1 bis 200 Zeichen, eine Zeile>"}
```

`settings` hängt von der Art ab (`extra="forbid"`):

- `mail_imap`: `{"host": "<öffentlicher Hostname>", "port": 993, "user": "<max. 254 Zeichen>", "folders": ["INBOX"]}`
- `untis`: `{"server": "<name>.webuntis.com", "school": "<max. 100 Zeichen>", "user": "<max. 100 Zeichen>"}`
- `rss`: `{"feeds": [{"key": "<wie oben>", "name": "<1 bis 100 Zeichen>", "section": "<optional>", "url": "<https-Adresse, max. 2000 Zeichen>", "enabled": true, "paywall_markers": ["<1 bis 50 Zeichen>"]}]}` (höchstens 50 Feeds)
- `whoop`: `{}`

`secret` ist nur bei `mail_imap` und `untis` erlaubt.

`PATCH /v1/sources/{key}`

```json
{"name": "<optional>", "settings": {}, "active": true}
```

Mindestens ein Feld. Antwort: die Quelle. Art und Schlüssel ändern sich nie.

`PUT /v1/sources/{key}/secret`

```json
{"secret": "<1 bis 200 Zeichen, eine Zeile, ohne Steuerzeichen>"}
```

Antwort: `{"status": "ok"}` (ohne das Geheimnis).

`DELETE /v1/sources/{key}?delete_data=false`

`delete_data` ist optional und Standard `false`: gespeicherte Daten bleiben. Nur mit `true` werden auch die zugehörigen Rohdaten und abgeleiteten Zeilen gelöscht. Antwort: `{"status": "ok"}`.

`POST /v1/sources/{key}/test` (kein Inhalt)

Antwort: `{"ok": true, "message": "<max. 200 Zeichen, ohne Geheimnisse>"}`. Zeitlimit 20 Sekunden, höchstens 5 Tests pro Minute und Nutzer (danach `429`).

`POST /v1/sources/oauth/whoop/start` (kein Inhalt)

Antwort: `{"url": "<Anmelde-Adresse von WHOOP mit state>", "expires_in": 600}`. Die App öffnet die Adresse im Browser. Danach landet der Nutzer auf `/whoop/callback` (siehe Hinweise für das Gateway) und kehrt zur App zurück. Den Erfolg zeigt `GET /v1/sources` (Status von `ok` oder `pending` statt `not_connected`).

Jede Änderung wird im Prüfprotokoll festgehalten (Zeit, Gerät, Art, ohne Inhalt).
