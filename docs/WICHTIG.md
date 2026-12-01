# Wichtig-Liste für Personen und Absender

Mails von bestimmten Personen oder Absendern werden immer hervorgehoben, nie aussortiert und, wenn gewünscht, bei Eingang sofort gemeldet. Code: `server/processing/important.py`, Schnittstelle: `server/api/important.py`. App: Seite "Wichtige Personen" (Menü, Alltag, `app/VANTA/ImportantViews.swift`).

## Die Liste

Pro Nutzer, verschlüsselt (Stufe 2, Schlüsselzweck `important`). Lesbar bleiben nur Art und Stufe, nie Namen oder Adressen.

| Art | Inhalt | Trifft |
|---|---|---|
| `address` | eine Adresse | genau diese Adresse |
| `person` | Name mit einer bis zehn Adressen | jede der Adressen |
| `domain` | eine Domain | die Domain und ihre Unterdomains (`schule.example` trifft `mail.schule.example`, nicht `evilschule.example`) |

Stufe pro Eintrag:

- `highlight` ("nur hervorheben"): Mails erscheinen immer oben, auch ohne "Handlung nötig".
- `immediate` ("sofort melden"): zusätzlich Prioritätsklasse Sofort und eine Sofortmeldung bei Eingang.

Gilt für einen Absender beides, zählt `immediate`. Höchstens 200 Einträge. Derselbe Eintrag noch einmal ändert nur die Stufe.

## Wirkung

- **Einordnung:** Die Dringlichkeit der Mail ist mindestens `next_window`, sie gilt nie als Werbung, bei `immediate` ist sie `now`. Das wird beim Lesen angewendet (Feed und Briefing), die gespeicherte Einordnung der KI bleibt unverändert. Auch eine noch nicht eingeordnete Mail der Liste wird gezeigt.
- **Feed:** Karten der Liste stehen direkt unter dem Briefing, vor allen anderen ungelesenen Karten, auch ohne "Handlung nötig". `immediate` hat Priorität 3 (dringend), `highlight` mindestens 2. Begründung: "Absender steht auf deiner Wichtig-Liste".
- **Briefing:** Mails der Liste stehen im Abschnitt "Mails" immer oben und werden einzeln aufgeführt.
- **Aussortieren (#111, #116):** Einträge der Liste wirken wie die Nie-Liste (Schutzregel `important_list`), im laufenden Aussortieren, beim Altbestand und beim Verschieben nach einer Antwort. Auch eine "immer"-Regel hebt das nicht auf.

## Sofortmeldung

Kommt eine neue Mail eines `immediate`-Eintrags an, legt der Server genau eine Meldung dafür an (`important_alerts`, Schlüssel Nutzer und Mail, deshalb folgenlos bei Wiederholung). Mails, die älter als zwei Tage sind (Altbestand, Neustart nach langer Pause), melden nichts, Mails in einem Gesendet-Ordner ebenfalls nicht.

Die App holt offene Meldungen bei jedem Aufwecken und Öffnen (`GET /v1/important/alerts`), zeigt eine lokale Mitteilung mit dem neutralen Text "Neue wichtige Mail" (kein Absender, kein Betreff) und bestätigt mit `POST /v1/important/alerts/ack`. Danach kommt die Meldung nicht wieder. Die Meldung enthält nur Mail-Kennung und Zeit; Inhalte stehen in der Feed-Karte `mail:<id>`.

**Ehrlich zur Grenze:** Das ist keine echte Push-Zustellung. Mit ntfy (docs/PUSH.md) kommt die Sofortmeldung zusätzlich als Push an. Solange weder ntfy noch Apple Push eingerichtet sind (Apple Push braucht den bezahlten Entwickleraccount, ROADMAP M4), erscheint die Mitteilung erst, wenn iOS die App aufweckt oder der Nutzer sie öffnet. Wann iOS die App im Hintergrund aufweckt, bestimmt das System, es gibt keine Garantie für Minuten.

## Vorschläge

`GET /v1/important/suggestions` sucht bei jedem Aufruf neue Kandidaten aus dem Verhalten (Zeitraum 180 Tage) und legt sie als `pending` ab, höchstens 10 offene. Signale:

- **Häufig selbst angeschrieben:** mindestens 3 Mails des Nutzers an die Adresse (Gesendet-Ordner).
- **Schnell beantwortet:** mindestens 2 Mails des Absenders, auf die der Nutzer innerhalb von 4 Stunden geantwortet hat (Antwort über `In-Reply-To`).
- **Als nützlich bewertet:** mindestens 2 Mails des Absenders mit Daumen hoch im Feed.

Automatische Absender (`noreply`, Newsletter) und Massenmails (`List-Unsubscribe`, `Precedence: bulk`) sind nie Kandidaten.

**Kalender als Teilnehmer** (im Issue genannt) ist noch nicht umgesetzt: Der Kalender-Connector speichert nur die Zahl der Teilnehmer (`attendee_count`), keine Adressen. Das Signal kann erst folgen, wenn die App Teilnehmer überträgt.

Ein Vorschlag wird erst aktiv, wenn der Nutzer ihn bestätigt (`confirm` mit Stufe), `dismiss` lehnt ihn ab. Abgelehnte und bestätigte Adressen werden nie wieder vorgeschlagen. Ohne Bestätigung ändert sich nichts an der Wirkung.

## Schnittstelle

Alle Endpunkte sind signiert (docs/SIGNATUR.md), der Nutzer kommt immer vom geprüften Gerät, Schemas mit `extra="forbid"`, fremde Einträge geben 404.

| Endpunkt | Zweck |
|---|---|
| `GET /v1/important` | Liste lesen |
| `POST /v1/important/entries` | Eintrag anlegen (`kind`, `level`, `name`, `addresses`, `domain`) |
| `PUT /v1/important/entries/{id}` | Stufe, Name, Adressen ändern (Art bleibt) |
| `DELETE /v1/important/entries/{id}` | Eintrag löschen |
| `POST /v1/important/from-mail/{mail_id}` | Absender einer Mail als wichtig markieren (Server kennt die Adresse) |
| `GET /v1/important/suggestions` | Vorschläge lesen |
| `POST /v1/important/suggestions/{id}/confirm` | Vorschlag mit Stufe übernehmen |
| `POST /v1/important/suggestions/{id}/dismiss` | Vorschlag ablehnen |
| `GET /v1/important/alerts` | offene Sofortmeldungen (nur Kennung und Zeit) |
| `POST /v1/important/alerts/ack` | Meldungen als gezeigt bestätigen |

## Nach dem Einspielen

Server aktualisieren und Migration 0026 ausführen (`docker compose ... run --rm migrate` bzw. wie in docs/SERVER-SETUP.md), danach die Dienste `api` und `processing` neu starten. Neue Einstellungen gibt es nicht.
