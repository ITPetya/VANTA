# Briefings: Morgen, Pause und Abend

Einmal am Morgen alles Wichtige für den Tag, ausgewählt nach Interessen. Code: `server/processing/briefing.py`, Befehle: `server/processing/briefing_cli.py`, Schnittstelle: `server/api/briefings.py`, Dienst `briefing` in `deploy/docker-compose.yml`. App: Ansicht "Briefing" (`app/VANTA/BriefingView.swift`).

## Inhalt

Jeder Teil erscheint nur, wenn seine Quelle etwas liefert. Fehlt eine Quelle oder schlägt ein Teil fehl, fällt nur dieser Teil weg, das Briefing entsteht trotzdem.

| Teil | Inhalt | Quelle |
|---|---|---|
| Heute | Termine des Tages (geänderte markiert), Stundenplan als eine Zeile (Unterricht von bis, Anzahl Stunden) plus ein Eintrag je Ausfall und Vertretung, Fristen aus Mails (bis 7 Tage voraus, heute und morgen als dringend) | Kalender, Untis, Einordnung der Mails |
| Aussortieren? | Mails, bei denen das Modell zum Aussortieren unsicher ist (höchstens 10), mit Sicherheit, plus "Heute aussortiert: n" (docs/MAIL-SORTIEREN.md). Geht nicht an das Modell für die Kurzfassung | Mail, Aussortier-Modell |
| Wichtige Mails | Mails der letzten Tage, die eine Handlung verlangen oder dringend sind (höchstens 8, dringende zuerst), alle anderen neuen Mails nur als Anzahl. Werbung und gesendete Mails zählen nicht | Mail, Einordnung |
| Nachrichten | Die relevantesten Artikel der letzten 36 Stunden (Standard 5) nach Interessenprofil, jeder mit kurzem Grund ("Warum sehe ich das?"). Geöffnete und ausgeblendete Artikel fehlen, Artikel ohne Einordnung oder ohne Bezug zum Profil auch | Nachrichten, Einordnung, Interessenprofil |
| Gesundheit | Erkenntnisse der Trendlogik der letzten 2 Tage und Sensor-Meldungen, solange der Sensor still ist | Trendlogik, Selbstüberwachung |

Nicht enthalten:

- **Wichtig-Liste für Personen und Absender:** gibt es noch nicht (eigener Punkt in M3). Bis dahin zählt für Mails nur die Einordnung (Handlung nötig oder dringend).
- **Fortsetzungen zu verfolgten Themen:** eigener Abschnitt "Fortsetzungen" (höchstens 4 Einträge mit Rückblick, nur Morgen- und Pausenbriefing), siehe docs/THEMEN.md.
- **Wetter:** kommt in keinem Briefing vor.

## Pausen- und Abendbriefing

Gleiche Technik wie das Morgenbriefing (Spalte `briefings.kind` mit `morning`, `break`, `evening`, ein Briefing pro Nutzer, Art und Tag), eigener Inhalt. Beide entstehen nur, wenn es etwas zu sagen gibt: ohne Inhalt wird nichts gespeichert und es gibt keine Mitteilung (Status `skipped`).

| Art | Startwert Fenster | Zusammenstellung (Annahmeschluss) | Inhalt |
|---|---|---|---|
| Pause (`break`) | 12:30 | 10:30 | **Nur Neues seit dem Morgenbriefing:** neue oder geänderte Termine und Stundenplan-Änderungen für den Rest des Tages, neue Mails mit Handlung (ohne Zählung der übrigen), neue relevante Nachrichten, neue Erkenntnisse. Was das Morgenbriefing schon enthielt, fehlt. Ohne Morgenbriefing zählt alles seit Tagesbeginn. Ist nichts neu, entfällt das Briefing. |
| Abend (`evening`) | 21:00 | 18:00 | **Rückblick:** Fristen von heute, Mails von heute mit Handlung (dringende zuerst, höchstens 6 Punkte) und eine Zeile mit den Zahlen; Gesundheit des Tages als Erkenntnisse der Trendlogik (relativ zum Normalwert, ohne Diagnose). **Vorschau auf morgen:** erster Termin, ganztägige Termine, erste Stunde, Ausfälle und Vertretungen, Fristen von morgen. Kurz, ohne Wetter. |

Hinweise:

- Die Zusammenstellung läuft zum Annahmeschluss, der Aktualitätscheck wie beim Morgenbriefing `VANTA_BRIEFING_CHECK_MINUTES` vor dem Fenster. Bis dahin sieht der Dienst alle 5 Minuten nach, ob es etwas Neues gibt. Nach dem Fenster wird nichts mehr zusammengestellt (anders als beim Morgenbriefing).
- Der Gesundheitsteil entsteht wie beim Morgenbriefing ohne KI und wird erst nach dem KI-Aufruf angefügt (gleiche Speicherung mit Stufe 3).
- **Ein KI-Aufruf pro Briefing**, mit kurzen Eingaben (je Punkt höchstens 150 Zeichen). Ohne KI entsteht eine Liste.
- "Erledigte" Mails zeigt der Rückblick nicht: VANTA weiß nicht, welche Mail beantwortet wurde. Er nennt, was noch Handlung verlangt.

### Zeiten pro Nutzer

Die Zeiten kommen aus den Einstellungen (`VANTA_BRIEFING_*`). Jeder Nutzer kann sie überschreiben (Tabelle `briefing_schedules`, Spalten `window_time` und `cutoff_time` je Art, `NULL` heißt Einstellung). Eine eigene Fensterzeit hat Vorrang vor allem Gelernten und schaltet das Lernen dieser Art aus (Spalte `auto_adjust`). Ein eigener Annahmeschluss hinter dem Fenster wird ignoriert.

## Gelernte Zustellzeiten

Die Zeiten passen sich an, wann der Nutzer das Briefing wirklich liest (ROADMAP M5). Code: `server/processing/delivery_times.py`, Befehl `briefing_cli learn`. Der Dienst `briefing` startet den Lauf einmal pro Nacht (ab `VANTA_DELIVERY_RUN_HOUR`, Startwert 3 Uhr); ein zweiter Lauf am selben Tag ändert nichts.

**Daten.** Lesezeit ist die erste Öffnung nach der Zustellung, aus der Feedback-Tabelle (Ereignis `opened`): `briefing-<art>-<jjjjMMddHHmm>` (lokale Mitteilung, enthält die Zustellzeit) oder `briefing-view-<art>-<jjjjMMdd>` (erster Blick in der App ohne Mitteilung). Öffnungen später als acht Stunden nach der Zustellung zählen nicht.

**Verfahren** pro Nutzer, Art und Wochentagstyp (Werktag, Wochenende; Schultag aus Untis folgt später):

- Gleitendes Fenster (`VANTA_DELIVERY_LEARNING_DAYS`, 21 Tage), mindestens `VANTA_DELIVERY_MIN_OBSERVATIONS` (7) Lesezeiten, sonst bleibt der Startwert.
- Ziel: Median der Lesezeiten minus `VANTA_DELIVERY_LEAD_MINUTES` (10), auf 5 Minuten gerundet.
- Schritte von höchstens `VANTA_DELIVERY_MAX_STEP_MINUTES` (15) und höchstens einmal pro Woche, im Korridor `VANTA_DELIVERY_CORRIDOR_MINUTES` (120) um den Startwert, nie in die Ruhezeit (`QUIET_HOURS_START`, `QUIET_HOURS_END`).
- Tage, an denen zur Zustellzeit ein Termin (nicht ganztägig) oder Unterricht (nicht entfallen) lief, fließen nicht in den Median ein: spätes Lesen dort heißt "keine Zeit", nicht "kein Interesse". Es werden nur Zeiten verglichen, nie Inhalte gelesen. Ungelesene Briefings zählen nie als Desinteresse.
- Ausprobieren: an einem Anteil der Tage (`VANTA_DELIVERY_EXPLORE_SHARE`, 10 %) weicht die Zeit um `VANTA_DELIVERY_EXPLORE_MINUTES` (20) ab. Die Auswahl ist ein Hash aus Nutzer, Art und Tag, also wiederholbar. Der Plan steht in `delivery_days` mit `explored` und `offset_minutes`.
- Der Annahmeschluss (Pause, Abend) wandert um denselben Abstand wie das Fenster, die Zusammenstellung folgt ihm.
- Der Lauf ändert nur die Zeiten der Briefings. Dringendes (Gesundheit, Wichtig-Liste, kurzfristige Änderungen) läuft nicht über diese Zeiten und wird nie verzögert.

**Vorrang.** Eigene Zeit (`PUT /v1/briefings/schedule` mit `window`) gewinnt, löscht das Gelernte dieser Art und schaltet `auto_adjust` aus. Der Schalter "Zeit automatisch anpassen" (`PUT /v1/briefings/auto-adjust`) pausiert das Lernen; Einschalten nimmt die eigene Fensterzeit zurück. Beide `null` bei `schedule` nimmt die eigenen Zeiten zurück und lässt das Lernen wieder laufen.

**"Warum jetzt?"** `GET /v1/briefings/delivery` liefert pro Art `current` (Zeit heute), `start_value`, `auto_adjust`, `manual`, `explored` und `reason` (z. B. "Du liest das Morgenbriefing meist gegen 07:40, die Zeit wandert von 07:15 zu 07:30."). Die Quelle `delivery_learning` meldet jede Nacht an die Selbstüberwachung.

Tabellen: `delivery_times` (gelernte Zeit je Nutzer, Art und Tagestyp), `delivery_days` (Plan je Tag), Spalte `briefing_schedules.auto_adjust` (Migration 0025).

## Gesundheitsteil ohne KI

Der Gesundheitsteil ist Stufe 3 und wird getrennt behandelt:

- Er wird aus den Erkenntnissen zusammengesetzt, die Texte stammen fertig aus der Trendlogik (docs/TRENDS.md). Es gibt keinen KI-Aufruf dafür.
- Er wird **nach** dem KI-Aufruf angefügt. Die Eingabe der KI wird nur aus den anderen Teilen gebaut, `overview_input` weigert sich, einen Gesundheitsteil anzunehmen (Test).
- Er wird in einer eigenen Spalte mit dem Schlüssel für Stufe 3 gespeichert (`briefings.health`, Zweck `briefing-health`). Die übrigen Teile liegen verschlüsselt mit Stufe 2 in `briefings.content`.
- Die Übersicht, die die KI schreibt, bekommt die Anweisung, Gesundheit nicht zu erwähnen. Die KI bekommt nur Stufe-2-Teile (Termine, Stundenplan, Mails, Nachrichten), nie Gesundheitsdaten.

## Ablauf

Alle Zeiten sind Ortszeit (`VANTA_TIMEZONE`).

| Zeit (Startwert) | Schritt |
|---|---|
| 06:30 (`VANTA_BRIEFING_WINDOW` minus `VANTA_BRIEFING_COMPOSE_MINUTES`) | Zusammenstellen. Ist der Dienst später dran, wird bis zum Ende des Tages nachgeholt. |
| 06:55 (Fenster minus `VANTA_BRIEFING_CHECK_MINUTES`) | Aktualitätscheck: alle Teile werden neu gebaut und mit dem gespeicherten Briefing verglichen. Gleich: nichts ändert sich, nur `checked_at`. Anders: das Briefing wird ersetzt und die Übersicht neu erfragt. Ist die KI dann nicht erreichbar, entfällt die Übersicht (ein veralteter Text ist schlechter als keiner). |
| 07:00 (`VANTA_BRIEFING_WINDOW`) | Zeitfenster. Die App benachrichtigt lokal und holt das Briefing. |

**Vorschau:** `python -m server.processing.briefing_cli preview` zeigt auf der Konsole, wie das Morgenbriefing von morgen nach jetzigem Stand aussähe (Termine, Stundenplan, Mails, Nachrichten, Erkenntnisse, berechnet für die Zusammenstellungszeit). Es wird nichts gespeichert. `--day JJJJ-MM-TT` für einen anderen Tag, `--no-ai` ohne KI-Übersicht (spart Kontingent).

Der Dienst prüft jede Minute, was fällig ist (`briefing_cli run`). Ohne KI (Limit, Anmeldung, Zeitüberschreitung) entsteht das Briefing als strukturierte Liste ohne Fließtext (`composed_with = list`) statt gar keines. Die Quelle `briefing_ai` in der Selbstüberwachung meldet dann den Fehler.

**Idempotenz:** Pro Nutzer, Art und Tag gibt es genau ein Briefing (eindeutiger Schlüssel, feste ID). Wiederholtes Zusammenstellen ändert nichts und fragt die KI nicht noch einmal.

**Selbstüberwachung:** `briefing` meldet jeden erfolgreichen Lauf (erwartet täglich). Teile, die nicht gelesen werden konnten, stehen als Fehlermeldung mit Teilnamen (nie Inhalt) im Status. `briefing_ai` meldet die Übersicht der KI.

## Auswahl und Gründe

- **Termine und Stundenplan:** wie sie die Connectors liefern (docs/KALENDER.md, docs/UNTIS.md). Ein Termin gilt als geändert, wenn in den letzten 24 Stunden eine Änderung erkannt wurde.
- **Nachrichten:** Relevanz aus dem Interessenprofil (docs/INTERESSEN.md): Übereinstimmung mit den Themen des Artikels plus Dringlichkeit. Stummgeschaltete Themen zählen nicht. Der Grund nennt das stärkste passende Thema ("Passt zu deinem Interesse: ..." bzw. "Von dir festgelegtes Thema: ...") oder "Wichtige Meldung" bei dringenden Artikeln. Ohne Grund wird kein Artikel gezeigt.
- **Mails:** Grundlage ist die Einordnung (docs/EINORDNUNG.md): `action_required`, Dringlichkeit `now`, `promotional`, `deadline`. Der Text unter dem Betreff ist die Zusammenfassung der Einordnung, nie der Mailtext.

## Einstellungen (`.env`)

| Einstellung | Start | Bedeutung |
|---|---|---|
| `VANTA_BRIEFING_WINDOW` | `07:00` | Zeitfenster der Zustellung |
| `VANTA_BRIEFING_COMPOSE_MINUTES` | `30` | Zusammenstellen so viele Minuten vorher (nur Morgen) |
| `VANTA_BRIEFING_BREAK_WINDOW` | `12:30` | Zeitfenster des Pausenbriefings |
| `VANTA_BRIEFING_BREAK_CUTOFF` | `10:30` | Annahmeschluss und Zusammenstellung Pause (vor dem Fenster) |
| `VANTA_BRIEFING_EVENING_WINDOW` | `21:00` | Zeitfenster des Abendbriefings |
| `VANTA_BRIEFING_EVENING_CUTOFF` | `18:00` | Annahmeschluss und Zusammenstellung Abend (vor dem Fenster) |
| `VANTA_BRIEFING_CHECK_MINUTES` | `5` | Aktualitätscheck so viele Minuten vorher (kleiner als die Zusammenstellung) |
| `VANTA_BRIEFING_NEWS_COUNT` | `5` | Anzahl Artikel |
| `VANTA_BRIEFING_NEWS_MAX_AGE_HOURS` | `36` | Höchstalter der Artikel |
| `VANTA_BRIEFING_MAIL_COUNT` | `8` | wichtige Mails einzeln |
| `VANTA_BRIEFING_MAIL_DAYS` | `3` | Zeitraum "neu" für Mails |
| `VANTA_BRIEFING_DEADLINE_DAYS` | `7` | Fristen so weit voraus |
| `VANTA_BRIEFING_HEALTH_DAYS` | `2` | Zeitraum für Erkenntnisse |
| `VANTA_DELIVERY_LEARNING_DAYS` | `21` | Fenster der gelernten Zustellzeiten, Tage |
| `VANTA_DELIVERY_MIN_OBSERVATIONS` | `7` | Mindestzahl Lesezeiten, sonst bleibt der Startwert |
| `VANTA_DELIVERY_LEAD_MINUTES` | `10` | Zustellung so viele Minuten vor der mittleren Lesezeit |
| `VANTA_DELIVERY_MAX_STEP_MINUTES` | `15` | größter Schritt, höchstens einmal pro Woche |
| `VANTA_DELIVERY_CORRIDOR_MINUTES` | `120` | größte Abweichung vom Startwert |
| `VANTA_DELIVERY_EXPLORE_SHARE` | `0.10` | Anteil der Tage mit abweichender Zeit (0 schaltet aus) |
| `VANTA_DELIVERY_EXPLORE_MINUTES` | `20` | Abweichung an diesen Tagen |
| `VANTA_DELIVERY_RUN_HOUR` | `3` | Stunde des nächtlichen Laufs |
| `QUIET_HOURS_START` / `QUIET_HOURS_END` | `22:30` / `06:30` | Ruhezeit, in die nie gelernt wird |

Das Modell für das Briefing ist `VANTA_LLM_MODEL_BRIEFING` (docs/KI.md).

## Schnittstelle

Alle signiert (docs/SIGNATUR.md), strenge Schemas (unbekannte Felder und Parameter werden abgelehnt).

- `GET /v1/briefings/latest`, optional `?kind=morning|break|evening`. Ohne `kind` das aktuelle: das Briefing des jüngsten Fensters, das schon erreicht ist (ein Pausenbriefing, das um 10:30 entsteht, verdrängt das Morgenbriefing erst um 12:30; das Morgenbriefing zählt, sobald es existiert). Mit `kind` das neueste dieser Art. Der Newsfeed zeigt das aktuelle oben.
- `GET /v1/briefings/archive`, optional `?kind=` und `?limit=` (1 bis 30, Standard 14): frühere Briefings, neueste zuerst.
- `GET /v1/briefings/schedule`: die Fenster von heute mit `kind`, `window`, `cutoff` und `has_content`. `has_content` ist wahr, wenn das Briefing existiert oder (Morgen) noch kommt; bei Pause und Abend nach einem Probelauf der Auswahl ohne KI (nichts Neues: falsch). Die App plant nur Mitteilungen für Fenster mit `has_content`.
- `PUT /v1/briefings/schedule` mit `kind`, `window` und `cutoff` (`HH:MM` oder `null`): eigene Zeiten des Nutzers setzen (idempotent). Beide `null` nimmt sie zurück. Ein eigenes `window` schaltet das Lernen dieser Art aus. Der Morgen hat keinen Annahmeschluss, der Annahmeschluss muss vor dem Fenster liegen.

Antwort von `latest`: `{"briefing": null}` oder das Briefing des Nutzers mit `id`, `kind`, `day`, `composed_with` (`ai` oder `list`), `generated_at`, `updated_at`, `overview` und `sections` (jeweils `key`, `title`, `summary`, `items`). Ein Punkt hat `id`, `text`, `detail`, `at`, `flag` (`normal`, `changed`, `canceled`, `urgent`), `reason` und `link` (nur `http` oder `https`). Alle Schemas lehnen unbekannte Felder ab. Der Nutzer ergibt sich aus dem Gerät.

Der Gesundheitsteil wird erst hier mit dem Schlüssel für Stufe 3 entschlüsselt und nur an das geprüfte Gerät ausgeliefert.

### Feedback pro Punkt

Die App meldet "nützlich" oder "nicht nützlich" über den vorhandenen Feedback-Endpunkt `POST /v1/feedback` mit `event` gleich `useful` oder `not_useful`. `notification_id` ist die Punkt-ID:

| Punkt | ID |
|---|---|
| Artikel | `news:<Artikel-ID>` |
| Mail (auch Frist) | `mail:<Mail-ID>` |
| Termin | `event:<Termin-ID>` |
| Stunde | `lesson:<Stunden-ID>` |
| Erkenntnis | `insight:<ID>` |

Das Interessenprofil lernt aus den `news:`- und `mail:`-Bewertungen (docs/INTERESSEN.md), die anderen werden nur gespeichert.

## App

- Ansicht "Briefing" in der Startliste. Sie holt das Briefing beim Öffnen, beim Vordergrund und im Hintergrundlauf (`BGAppRefreshTask`, iOS entscheidet, wann er läuft). Das Briefing wird nicht auf dem Gerät gespeichert.
- **Startseite am Morgen:** Ab 30 Minuten vor der eingestellten Briefingzeit bis 12:00 öffnet die App einmal pro Tag direkt das Briefing, sobald das von heute da ist.
- **Benachrichtigung:** Einstellungen: Zeitwähler und Schalter für Morgen (Start 07:00), Pause (12:30) und Abend (21:00). Eine neue Zeit meldet die App dem Server (`PUT /v1/briefings/schedule`). Das Morgenbriefing plant die App vorab für 7 Tage. Pause und Abend nur für heute und nur, wenn der Server sie beim letzten Abruf mit `has_content` angekündigt hat (`GET /v1/briefings/schedule`, bei jedem Abruf des Briefings); die Mitteilung wird dann neu geplant. Der Text auf dem Sperrbildschirm ist neutral ("VANTA", "Dein Briefing ist bereit", "Dein Pausenbriefing ist bereit", "Dein Abendbriefing ist bereit"), nie ein Inhalt. Die Inhalte stehen erst in der App.
- **Ansicht:** zeigt Art und Zeit des Briefings. "Archiv" listet frühere Briefings mit Filter nach Art (Alle, Morgen, Pause, Abend).
- Pro Punkt gibt es Daumen hoch und runter. Gemerkt werden nur die Punkt-IDs (Bewertungsanzeige), nie Texte.
- Die App wurde nicht auf einem Mac gebaut und nicht auf dem Gerät getestet.

## Nach dem Zusammenführen

1. Server aktualisieren (docs/SERVER-SETUP.md), die Migration `0019` legt die Tabelle `briefings` an, `0024` erlaubt die Arten `break` und `evening` und legt `briefing_schedules` an: `docker compose -f deploy/docker-compose.yml up -d --build`.
2. Der Dienst `briefing` startet mit. Zum Ausprobieren ohne Warten: `docker compose -f deploy/docker-compose.yml run --rm briefing python -m server.processing.briefing_cli once`, Stand: `... briefing_cli status`.
3. App neu bauen (`vanta-app-update`).

## Grenzen

- Gelernte Zustellzeiten (#119): die App sendet den ersten Blick auf ein Briefing (`briefing-view-...`) und zeigt "Warum jetzt?" samt Schalter noch nicht, das folgt in einem eigenen Schritt. Bis dahin zählen die Öffnungen der Mitteilungen.
- Test mit dem echten Modell und App auf dem Gerät stehen aus. Die Änderungen der App für Pause und Abend (#118) sind nicht auf einem Mac gebaut.
- `briefing_cli once|status|preview` nehmen `--kind morning|break|evening` (Standard `morning`).
- Eine Wichtig-Liste für Absender fehlt (siehe oben).
- Ein Termin, der heute abgesagt wurde, erscheint nicht mehr (abgesagte Termine werden nicht angezeigt).

## Newsfeed

Die Startseite der App ("Newsfeed") wird auf dem Server ausgewählt und sortiert, die App stellt nur dar. Code: `server/processing/feed.py`, Schnittstelle: `server/api/feed.py` (`GET /v1/feed`, `GET /v1/feed/cards/{id}` mit den Details einer Karte aus `server/processing/feed_detail.py`, `POST /v1/feed/events`, Format in docs/SIGNATUR.md). Der Feed wird bei jedem Abruf aus den vorhandenen Quellen zusammengestellt, es gibt keine eigene Tabelle und keinen KI-Aufruf.

| Karte | Inhalt | Obergrenze je Seite |
|---|---|---|
| Briefing | das neueste Briefing, oberste Karte, solange es von heute ist (ohne Gesundheitsteil im Text) | 1 |
| Erkenntnisse | Trends und Sensor-Meldungen, Text fertig aus der Trendlogik, ohne KI | 10 |
| Heute | Stundenplan-Änderungen und Ausfälle, kurzfristig geänderte Termine | 15 |
| Mails | Mails mit Handlung oder Dringlichkeit, nur Absender und Kurzfassung, keine Werbung | 10 |
| Relevantes aus der Welt | Artikel mit hoher Übereinstimmung zum Interessenprofil, die keine Benachrichtigung wert waren (nicht "dringend") | 5 |

- **Reihenfolge:** ungelesen vor gelesen, Briefing zuerst, dann Dringlichkeit, Relevanz, Zeit. Gesehene und geöffnete Karten rutschen nach unten, weggewischte verschwinden.
- **Fehlende Quellen:** fällt eine Quelle aus, fehlen nur ihre Karten, und `unavailable` nennt die Art.
- **Warum sehe ich das?:** jede Karte hat eine Begründung (`reason`).
- **Ereignisse:** gesehen, geöffnet, weggewischt, nützlich, nicht nützlich laufen über die vorhandene Feedback-Verarbeitung. `useful` und `not_useful` zu Artikeln und Mails fließen ins Interessenprofil (docs/INTERESSEN.md).
- **Gesundheitsdaten:** Erkenntnisse sind Stufe 3 und gehen nur an das geprüfte Gerät, nie an die KI.
