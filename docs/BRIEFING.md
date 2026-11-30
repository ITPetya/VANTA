# Morgenbriefing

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
- **Fortsetzungen zu verfolgten Themen:** brauchen die Themenliste mit Folgesuche (M2, offen). Der Teil kommt, sobald es sie gibt.
- **Pausen- und Abendbriefing:** eigene Punkte der ROADMAP. Die Tabelle `briefings` hat dafür die Spalte `kind` (heute nur `morning`).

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
| `VANTA_BRIEFING_COMPOSE_MINUTES` | `30` | Zusammenstellen so viele Minuten vorher |
| `VANTA_BRIEFING_CHECK_MINUTES` | `5` | Aktualitätscheck so viele Minuten vorher (kleiner als die Zusammenstellung) |
| `VANTA_BRIEFING_NEWS_COUNT` | `5` | Anzahl Artikel |
| `VANTA_BRIEFING_NEWS_MAX_AGE_HOURS` | `36` | Höchstalter der Artikel |
| `VANTA_BRIEFING_MAIL_COUNT` | `8` | wichtige Mails einzeln |
| `VANTA_BRIEFING_MAIL_DAYS` | `3` | Zeitraum "neu" für Mails |
| `VANTA_BRIEFING_DEADLINE_DAYS` | `7` | Fristen so weit voraus |
| `VANTA_BRIEFING_HEALTH_DAYS` | `2` | Zeitraum für Erkenntnisse |

Das Modell für das Briefing ist `VANTA_LLM_MODEL_BRIEFING` (docs/KI.md).

## Schnittstelle

`GET /v1/briefings/latest`, signiert (docs/SIGNATUR.md), ohne Parameter. Antwort: `{"briefing": null}` oder das neueste Briefing des Nutzers mit `id`, `day`, `composed_with` (`ai` oder `list`), `generated_at`, `updated_at`, `overview` und `sections` (jeweils `key`, `title`, `summary`, `items`). Ein Punkt hat `id`, `text`, `detail`, `at`, `flag` (`normal`, `changed`, `canceled`, `urgent`), `reason` und `link` (nur `http` oder `https`). Alle Schemas lehnen unbekannte Felder ab. Der Nutzer ergibt sich aus dem Gerät.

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
- **Benachrichtigung:** Die App plant sie vorab zur Briefingzeit (Einstellungen, Start 07:00). Der Text auf dem Sperrbildschirm ist neutral ("VANTA", "Dein Briefing ist bereit"), nie ein Inhalt. Die Inhalte stehen erst in der App.
- Pro Punkt gibt es Daumen hoch und runter. Gemerkt werden nur die Punkt-IDs (Bewertungsanzeige), nie Texte.
- Die App wurde nicht auf einem Mac gebaut und nicht auf dem Gerät getestet.

## Nach dem Zusammenführen

1. Server aktualisieren (docs/SERVER-SETUP.md), die Migration `0019` legt die Tabelle `briefings` an: `docker compose -f deploy/docker-compose.yml up -d --build`.
2. Der Dienst `briefing` startet mit. Zum Ausprobieren ohne Warten: `docker compose -f deploy/docker-compose.yml run --rm briefing python -m server.processing.briefing_cli once`, Stand: `... briefing_cli status`.
3. App neu bauen (`vanta-app-update`).

## Grenzen

- Test mit dem echten Modell und App auf dem Gerät stehen aus.
- Eine Wichtig-Liste für Absender und die Fortsetzungen zu Themen fehlen (siehe oben).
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
