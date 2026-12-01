# Wissensbasis und Kreuzverweise (Teil 1: Erkennung)

VANTA erkennt Personen, Orte, Organisationen, Themen und Ereignisse in Mails, Nachrichten, Kalender und Stundenplan, führt gleiche Dinge zusammen und findet Zusammenhänge zwischen den Quellen, jeweils mit einer lesbaren Begründung. Die Nutzung in Briefing, Feed und Langzeittrends folgt im zweiten Teil.

## Was erkannt wird

| Quelle | Wie | Was |
|---|---|---|
| Mail | aus der KI-Einordnung (docs/EINORDNUNG.md), kein zusätzlicher Aufruf | Absender (Name und Adresse zusammen), Personen, Orte, Organisationen, Themen, Ereignisse mit Datum |
| Nachrichten | aus der KI-Einordnung | Personen, Orte, Organisationen, Themen, Ereignisse mit Datum |
| Kalender | nach Regeln, keine KI | Titel als Ereignis (mit Tag), Ort als Ort. Teilnehmer gibt es nur als Anzahl, Namen sind in der App-Schnittstelle nicht vorgesehen |
| Stundenplan (Untis) | nach Regeln, keine KI | Fach als Thema, Lehrer als Person |

Die Einordnung bekommt dafür ein weiteres Feld `events` (Titel und optional ein Datum). Es steht im selben Aufruf wie die übrige Einordnung. Die Version der Anweisung bleibt gleich, weil ältere Ergebnisse gültig bleiben (sie haben einfach keine Ereignisse); es kostet also kein zusätzliches Kontingent.

**Gesundheit (Stufe 3)** wird nie gelesen und nie an die KI gegeben. Jede Abfrage der Erkennung lässt Stufe 3 aus, und `process_batches` lehnt Erwähnungen der Stufe 3 zusätzlich ab (gezählt, nie gespeichert). Die Verknüpfung von Gesundheitsdaten mit Terminen ("Schlaf schlechter in Wochen mit vielen späten Terminen") ist rein zeitlich und lokal und kommt mit den Langzeittrends im zweiten Teil.

Nicht Teil dieses Teils: Interessenprofil, Wichtig-Liste und Briefings als eigene Quellen. Das Interessenprofil wird aber für die Regel "verfolgtes Thema" gelesen.

## Zusammenführung

Von sicher zu unsicher:

1. **Gleiche Adresse** (Personen) oder **gleiche Schreibweise** (ohne Groß- und Kleinschreibung, Akzente und Satzzeichen, "Straße" gleich "Strasse"): dieselbe Entität. Eine Mail, die Name und Adresse zusammen nennt, führt auch zwei vorher getrennte Entitäten zusammen.
2. **Familienname gleich, Vorname ein Anfangsbuchstabe** ("M. Mustermann" und "Max Mustermann"): dieselbe Person, wenn es genau einen Kandidaten gibt, sonst ein **Vorschlag**.
3. **Ähnlichkeit** (lokales Embedding): bei Orten, Organisationen und Themen ab 0,93 dieselbe Entität; ab 0,8 nur ein **Vorschlag**. Personen und Ereignisse führen nie allein wegen Ähnlichkeit zusammen. Ereignisse an verschiedenen Tagen sind verschiedene Ereignisse.

Vorschläge entscheidet der Nutzer in der App ("Zusammenführen" oder "Getrennt lassen"). Eine Trennung (auch "Trennen" einer Schreibweise) gilt dauerhaft: die beiden werden nie wieder zusammengeführt.

### Warum dieses Embedding

Lokal berechnete Zeichen-Trigramme (Vektor mit 256 Dimensionen, CRC32, normiert), Kosinus-Ähnlichkeit:

- Nichts verlässt den Server, es gibt kein Kontingent und keine Kosten, auch nicht für Stufe 2.
- Keine neue Abhängigkeit, deterministisch (gleicher Text, gleicher Vektor, auch nach einem Neustart).
- Für Schreibweisen reicht es: verschiedene Schreibweisen unterscheiden sich in Buchstaben, nicht in der Bedeutung.
- Bei einem Nutzer sind es einige Tausend Entitäten, der Vergleich läuft im Speicher. Ein pgvector-Index und ein semantisches Modell lassen sich später an einer Stelle (`knowledge.embed`) einsetzen, ohne den Rest zu ändern.

## Speicherung

Alle Tabellen tragen die Nutzer-ID, jede Abfrage filtert danach, Verweise sind zusammengesetzte Schlüssel (Migration 0023).

| Tabelle | Inhalt |
|---|---|
| `kg_entities` | Entität: Art, Zustand (`active`, `muted`, `deleted`), erstes und letztes Auftreten lesbar; Name, Schreibweisen, Adressen und Tag verschlüsselt (Stufe 2, eigener Schlüsselzweck `knowledge`) |
| `kg_mentions` | Erwähnung: Quelle, Eintrag, Beziehung (`sender`, `mentioned`, `event`, `location`, `subject`, `teacher`, `topic`), Zeitpunkt lesbar; Schreibweise und Kontext (Betreff, Titel) verschlüsselt. Eindeutig je Entität, Quelle, Eintrag und Beziehung |
| `kg_processed` | bereits gelesene Einträge (Version der Erkennung), Wiederholen ändert nichts |
| `kg_suggestions` | unsichere Zusammenführungen (`open`), `rejected` heißt "nie zusammenführen" |
| `kg_links`, `kg_link_entities` | Verknüpfungen mit der Begründung (verschlüsselt) und den betroffenen Entitäten, mit Ablauftag |

Beziehungen "gemeinsam erwähnt" ergeben sich aus gemeinsamen Quellen der Erwähnungen, "Absender von" und "Teilnehmer" aus der Beziehung der Erwähnung, "betrifft Termin" aus den Verknüpfungen.

**Halbwertszeit:** das Gewicht einer Entität ist die Summe ihrer Erwähnungen, jede halbiert sich nach `VANTA_KNOWLEDGE_HALF_LIFE_DAYS` Tagen (Startwert 90). Erwähnungen werden dadurch nicht gelöscht, nur leiser gewichtet; Verknüpfungen verfallen einen Tag nach dem Tag, um den es geht. Das Entfernen sehr alter Erwähnungen gehört zu den Halbwertszeiten pro Datenkategorie (ROADMAP M8).

## Verknüpfungsregeln

Jede Verknüpfung trägt eine Begründung als deutschen Satz.

| Regel | Auslöser | Beispiel der Begründung |
|---|---|---|
| `mail_event` | Eine Mail der letzten 14 Tage nennt eine Person, einen Ort oder eine Organisation, die auch im Titel oder Ort eines Termins der nächsten 7 Tage steht | Die Mail «Unterlagen» nennt Erika Beispiel, das auch in deinem Termin «Besprechung» am 05.03.2030 vorkommt. |
| `news_topic_event` | Ein Artikel zu einem verfolgten Thema (festgelegt oder gelernt mit Gewicht ab 1) nennt ein Ereignis mit Datum in den nächsten 60 Tagen | Der Artikel «...» nennt das Ereignis «Urteil» am 08.03.2030 zu deinem verfolgten Thema «klimapolitik». |
| `untis_event_day` | Eine Stunde fällt aus, wird vertreten oder ändert sich an einem Tag mit Termin | Am 05.03.2030 fällt im Stundenplan «Mathematik» aus, und du hast den Termin «Zahnarzt». |
| `deadline_full_day` | Die Frist aus einer Mail (nächste 14 Tage) fällt auf einen Tag mit ganztägigem Termin oder mindestens 6 Stunden Terminen | Die Frist aus der Mail «Antrag» endet am 06.03.2030. An dem Tag ist dein Kalender voll: ... |

Stummgeschaltete Entitäten nehmen an keiner Regel teil. Jede Regel liefert höchstens 50 Verknüpfungen, dieselbe Verknüpfung wird nur einmal gespeichert.

## Entscheidungen des Nutzers

- **Trennen:** eine Schreibweise oder Adresse wird eine eigene Entität, die Erwähnungen in dieser Schreibweise ziehen mit um, die beiden werden nie wieder zusammengeführt.
- **Stummschalten:** die Entität bleibt, wird aber nicht mehr für Verknüpfungen genutzt; ihre Verknüpfungen werden entfernt. Wieder nutzen ist jederzeit möglich.
- **Löschen:** Erwähnungen, Verknüpfungen und Vorschläge werden gelöscht. Es bleibt ein Grabstein mit den Namen (ohne Tag, Kontext und Erwähnungen), damit die Erkennung die Entität nicht neu anlegt. Auch ein Zusammenführungsvorschlag mit einem Grabstein wird abgelehnt.

## Lauf und Betrieb

Dienst `knowledge` (Docker Compose, kein KI-Aufruf, kein offener Port), alle 30 Minuten (`VANTA_KNOWLEDGE_INTERVAL_MINUTES`). Er liest neue Einordnungen, neue oder geänderte Termine und Stunden, führt zusammen, findet Verknüpfungen und meldet den Lauf unter `knowledge` an die Selbstüberwachung (Ausbleiben nach 2 Stunden ist ein Fehler). Ein fehlgeschlagener Lauf meldet nur einen festen Text, nichts geht verloren, der nächste Lauf macht weiter.

```
python -m server.processing.knowledge_cli once      # jetzt ausführen
python -m server.processing.knowledge_cli status    # Größen, ohne Namen
```

Termine und Stunden, die sich ändern oder gelöscht werden, ersetzen ihre alten Erwähnungen. Ältere Mails und Artikel, die schon vor diesem Stand eingeordnet wurden, haben keine Ereignisse (nur Namen und Themen); ihre Namen werden beim ersten Lauf nachgelesen.

## Einrichtung nach dem Zusammenführen

```
cd /srv/vanta && git pull
docker compose -f deploy/docker-compose.yml up -d --build
```

Die Migration 0023 läuft dabei im Dienst `migrate`, der neue Dienst `knowledge` startet von selbst. Die App mit `vanta-app-update` aktualisieren. Neue Einstellungen (Vorlage `.env.example`) sind optional.

## Schnittstelle (signiert)

Alle Endpunkte brauchen die Signatur (docs/SIGNATUR.md), der Nutzer kommt immer vom geprüften Gerät. Schemas mit `extra="forbid"`, fremde und unbekannte IDs geben 404, kaputte IDs 422.

| Methode und Pfad | Zweck |
|---|---|
| `GET /v1/knowledge/entities?q=&kind=&limit=` | Entitäten, schwerste zuerst. `q` sucht in Namen, Schreibweisen und Adressen (höchstens 100 Zeichen), `kind` = `person`, `place`, `organization`, `topic`, `event`, `limit` 1 bis 100 |
| `GET /v1/knowledge/entities/{id}` | "Was weiß VANTA über X": Schreibweisen, Adressen, Erwähnungen (neueste 50), Verknüpfungen mit Begründung, verwandte Entitäten, offene Vorschläge |
| `POST /v1/knowledge/entities/{id}/state` | Body `{"state": "active" oder "muted"}`, wiederholbar |
| `DELETE /v1/knowledge/entities/{id}` | Entität löschen (siehe oben) |
| `POST /v1/knowledge/entities/{id}/separate` | Body `{"spelling": "..."}`: Schreibweise abtrennen, Antwort `entity_id` der neuen Entität. 409 bei unbekannter oder einziger Schreibweise |
| `GET /v1/knowledge/suggestions` | offene Vorschläge |
| `POST /v1/knowledge/suggestions/{id}` | Body `{"decision": "merge" oder "reject"}`. 404, wenn schon entschieden |

Die Namen stehen in Stufe 2 verschlüsselt in der Datenbank und werden erst im Server entschlüsselt und nur an das geprüfte Gerät geliefert. Der Suchtext `q` steht in der Adresse (GET) und kann damit in einem Zugriffsprotokoll des Servers landen; das Protokoll bleibt im eigenen Netz.

## App

Menü "Wissen" > "Wissensbasis": Suche, Filter nach Art, Liste mit Zähler, Karte "Gehören diese zusammen?" für Vorschläge. Detailseite "Was VANTA weiß": Zusammenhänge mit Begründung, Schreibweisen (Wischen trennt ab), Verwandtes, Erwähnungen, Stummschalten und Löschen. Die App wurde nicht auf einem Mac gebaut und nicht auf dem Gerät getestet.

## Tests

`server/tests/test_knowledge.py`: Normalisierung, Zusammenführung (Adresse, Anfangsbuchstabe, mehrdeutig, Ähnlichkeit, Ereignisse an verschiedenen Tagen, getrennte Paare), Halbwertszeit, Schema der Einordnung (alte Ergebnisse, abgelehnte Felder), jede Verknüpfungsregel mit Begründung und Gegenfällen, Lauf über alle Quellen mit künstlichen Daten, zweiter Lauf ändert nichts, geänderte und gelöschte Termine, Stufe 3 nie gelesen, Nutzertrennung, Stummschalten und Löschen wirken (auch beim nächsten Lauf), Trennen, Vorschläge, Schnittstelle mit abgelehnten Eingaben und Signatur, Verschlüsselung. Offen: Lauf mit echtem Modell und echten Daten, Verhalten bei sehr vielen Entitäten.
