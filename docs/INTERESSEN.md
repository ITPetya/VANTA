# Interessenprofil

VANTA lernt, welche Themen den Nutzer interessieren, und nutzt das für Auswahl und Reihenfolge im Briefing. Code: `server/processing/interests.py`, Befehle: `server/processing/interests_cli.py`, Schnittstelle: `server/api/interests.py`, Dienst `interests` in `deploy/docker-compose.yml`. Voraussetzung ist die Einordnung von Mails und Artikeln (docs/EINORDNUNG.md), denn die Themen kommen von dort.

## Signale

Jedes Signal gehört zu einem Thema und hat eine Stärke. Das Gewicht eines Themas ist die Summe aller Signale, jedes davon halbiert sich nach der Halbwertszeit (`VANTA_INTEREST_HALF_LIFE_DAYS`, Start 30 Tage).

| Quelle | Signal | Stärke |
|---|---|---|
| Artikel | geöffnet | +1,0 |
| Artikel | gelesen (Lesedauer im Verhältnis zur Länge, siehe unten) | bis +1,0 zusätzlich zum Öffnen |
| Artikel | nur angetippt und sofort wieder verlassen (Abbruch) | -0,3 |
| Artikel | "später lesen" | +0,7 |
| Artikel | geteilt | +1,0 |
| Artikel | aktiv an VANTA geteilt (Kurzbefehle-Aktion "An VANTA senden", docs/NEWS.md) | +1,5 |
| Artikel | ausgeblendet | -1,0 |
| Artikel | angezeigt, aber länger als einen Tag weder geöffnet noch ausgeblendet (ignoriert) | -0,2 |
| Mails | gesendet (Ordnername enthält ein Wort aus `VANTA_INTEREST_SENT_FOLDERS`, Start `sent,gesendet`) | +1,0 |
| Mails | empfangen | +0,3 |
| Termine | Titel und Ort des Termins (vergangen oder in den nächsten 14 Tagen) | +0,5 für den Titel und +0,5 für den Ort |
| Feedback zu Briefing-Punkten | "nützlich" | +1,0 |
| Feedback zu Briefing-Punkten | "nicht nützlich" | -1,0 |
| ausdrücklich gesetzte Themen | festgelegt (`pinned`) | immer maximal, verfällt nie |

Hinweise:

- Von einem Artikel zählt nur, was der Nutzer zuletzt damit getan hat: geöffnet vor ausgeblendet vor ignoriert.
- **Lesedauer** (Nachrichtenleser der App, `POST /v1/news/events` mit Ereignis `read`): Die App meldet pro Lesesitzung Verweildauer im Vordergrund (Sekunden), Scrolltiefe (0 bis 100), ob das Ende erreicht wurde und die Länge als Wortzahl, nie den Text. Mehrere Sitzungen zu einem Artikel werden zusammengezählt (Zeit addiert, Tiefe und Länge der größte Wert, Ende erreicht, wenn eine Sitzung es erreicht hat). Erwartete Lesezeit = Wortzahl / 200 pro Minute (ohne Wortzahl 120 Sekunden, mindestens 20 Sekunden). Qualität = kleinerer Wert aus Zeit / erwarteter Zeit und Scrolltiefe (Ende erreicht zählt als 100), höchstens 1. Ein liegen gelassener Artikel ohne Scrollen zählt deshalb kaum. Stärke des Signals: +1,0 mal Qualität. Wer das Ende nicht erreicht und weniger als 15 Prozent der erwarteten Zeit liest, hat abgebrochen (-0,3). Lesen ohne vorheriges Öffnen zählt wie Öffnen.
- Werbung und Newsletter (Einordnung `promotional`) sagen nichts über Interessen und zählen nicht.
- Ein Thema kommt nur ins Profil, wenn sein Gewicht positiv ist. Mehrere Signale zum selben Thema addieren sich.
- Feedback wird über die `message_id` zugeordnet: `news:<Artikel-ID>` bzw. `mail:<Mail-ID>`. Das Morgenbriefing (docs/BRIEFING.md) verwendet diese Form für Artikel und Mails. Andere Kennungen werden ignoriert.
- "Beantwortet" als eigenes Signal gibt es noch nicht (der Mail-Connector liest keine IMAP-Markierungen); gesendete Mails sind das stärkere Signal.
- Termine liefern ihren Titel und ihren Ort ungeändert als Thema (klein geschrieben, höchstens 60 Zeichen). Eine Themenerkennung für Termine gibt es nicht, das bleibt eine spätere Verbesserung.
- Das Profil wird bei jedem Lauf aus den gespeicherten Signalen neu berechnet. Wiederholung ergibt dasselbe Profil (idempotent), und es geht nichts verloren, wenn ein Lauf ausfällt. Gelesen werden höchstens vier Halbwertszeiten (Obergrenze 365 Tage), ältere Signale wiegen weniger als ein Sechzehntel.
- Es bleiben die 100 schwersten Themen.

## Vom Nutzer gesetzte Themen

- **Hinzufügen** (`pinned`): Das Thema wiegt immer maximal und verfällt nie.
- **Stummschalten** (`muted`): Das Thema bleibt im Profil sichtbar, wird aber weder für die Relevanz noch für den Text benutzt. Auch ein gelerntes Thema lässt sich so stummschalten. Dringende Einträge bleiben trotzdem sichtbar, weil die Dringlichkeit eigenständig zählt.
- **Entfernen**: löscht die Einstellung. Ein festgelegtes Thema verschwindet (ein gelerntes Gewicht bleibt), ein stummgeschaltetes wird wieder benutzt. Gelernte Themen selbst lassen sich nur stummschalten, nicht löschen, weil sie sonst beim nächsten Lauf zurückkämen.
- Höchstens 200 solche Einstellungen pro Nutzer.

## Nächtlicher Lauf

`python -m server.processing.interests_cli run` (Dienst `interests`) rechnet einmal pro Nacht (`VANTA_INTEREST_RUN_TIME`, Start 03:00 Ortszeit):

1. Gewichte aus allen Signalen neu berechnen und speichern. Das klappt auch ohne KI. Meldung an die Selbstüberwachung: Quelle `interests` (erwartet täglich).
2. Die KI fasst die stärksten Themen (bis zu 25, festgelegte zuerst, stummgeschaltete nie) in einem kurzen lesbaren Text zusammen (zwei bis vier Sätze, Deutsch). Der Text wird nur neu geschrieben, wenn sich die 15 stärksten Themen ändern, das spart Kontingent. Quelle `interests_summary`.
   - Die KI bekommt nur Themen und Gewichte, nie Mailtexte, Betreffs oder Termine im Wortlaut. Die Themen stammen aus Stufe-1- und Stufe-2-Daten; Gesundheitsdaten (Stufe 3) fließen nirgends ein, und `llm.complete` lehnt Stufe 3 zusätzlich ab.
   - Ohne KI-Verfügbarkeit bleibt der alte Text, die Quelle `interests_summary` meldet "KI nicht verfügbar", und der Dienst versucht es nach der Pause erneut, die die KI-Anbindung nennt.

```bash
docker compose --env-file .env -f deploy/docker-compose.yml up -d interests
docker compose --env-file .env -f deploy/docker-compose.yml run --rm interests \
  python -m server.processing.interests_cli status   # Anzahl der Themen, kein KI-Aufruf
docker compose --env-file .env -f deploy/docker-compose.yml run --rm interests \
  python -m server.processing.interests_cli once     # sofort ein Lauf (kann Kontingent verbrauchen)
```

Die Ausgabe der Befehle enthält nur Zahlen, nie Themen.

## Speicherung

Tabellen `interest_profiles` (ein Profil pro Nutzer) und `interest_choices` (Einstellungen des Nutzers), Migration 0018. Beides ist Stufe 2 und liegt verschlüsselt im Feld `payload` (Schlüsselzweck `interests`). Es gibt bewusst keinen Hash der Themen, weil kurze Themen daraus erratbar wären. Jede Abfrage filtert nach der Nutzer-ID.

## Relevanz für das Briefing

`relevance(profile, topics, urgency)` in `server/processing/interests.py` gibt eine Zahl von 0 bis 1 zurück:

- **Übereinstimmung**: Jedes Thema des Eintrags, das das Profil kennt, zählt mit seiner Stärke `Gewicht / (Gewicht + 1)` (festgelegte Themen: 1). Mehrere Themen addieren sich als `1 - Produkt(1 - Stärke)` und erreichen nie mehr als 1. Stummgeschaltete Themen zählen nicht.
- **Dringlichkeit**: `now` = 1, `next_window` = 0,4, `background` = 0.
- **Relevanz** = 0,6 * Übereinstimmung + 0,4 * Dringlichkeit.

Das Profil lädt das Briefing mit `load_profile(session, encryptor, user_id=...)`; Themen und Dringlichkeit eines Eintrags liefert `load_analysis` aus `server/processing/classify.py`. Die Gewichte sind die vom letzten Lauf, ohne weiteren Zerfall bis zum Abruf.

## Schnittstelle (signiert)

Alle Endpunkte brauchen die Signatur (docs/SIGNATUR.md), der Nutzer kommt immer vom geprüften Gerät. Schemas mit `extra="forbid"`, Thema 1 bis 60 Zeichen.

| Methode und Pfad | Zweck |
|---|---|
| `GET /v1/interests` | Profil: `summary`, `computed_at`, `half_life_days`, `topics` (je `topic`, `weight`, `state` = `learned`, `pinned` oder `muted`, `last_signal`, `choice_id`) |
| `PUT /v1/interests/topics` | Body `{"topic": "...", "state": "pinned" oder "muted"}`: Thema hinzufügen oder stummschalten, wiederholbar, Antwort `choice_id`. 409 bei mehr als 200 Einstellungen |
| `DELETE /v1/interests/topics/{choice_id}` | Einstellung entfernen. 404 bei unbekannter oder fremder ID |

Das Thema steht bewusst im Body und nicht im Pfad, damit es in keinem Zugriffsprotokoll auftaucht.

## App

Unter "Interessen" (Statusseite): Zusammenfassung, Thema hinzufügen, Listen "Festgelegt", "Gelernt" und "Stummgeschaltet". Wischen: gelernte Themen stummschalten, festgelegte stummschalten oder entfernen, stummgeschaltete wieder benutzen. Das ist die erste Fassung des Nutzerprofils aus ROADMAP M5.

## Tests

`server/tests/test_interests.py`: Lesequalität nach Zeit, Länge und Tiefe, Abbruch, Merken und Teilen, mehrere Lesesitzungen, Lesen ohne Öffnen, Zerfall und Summen, Obergrenzen, festgelegt und stumm, Relevanz, jedes Signal einzeln, Werbung zählt nicht, wiederholter Lauf ohne neuen KI-Aufruf, Ausfall der KI, ungültige KI-Antwort, Stufe 3, Nutzertrennung, Schnittstelle mit abgelehnten Eingaben, Signatur, Verschlüsselung. Offen: Lauf mit echtem Modell und echten Daten, die App wurde nicht gebaut und nicht auf dem Gerät getestet.
