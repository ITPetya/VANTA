# Wissensbasis und Kreuzverweise (Teil 1: Erkennung, Teil 2: Nutzung)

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

## Teil 2: Nutzung der Verknüpfungen (#122)

Die Verknüpfungen aus Teil 1 werden in `server/processing/cross_refs.py` gelesen, gewichtet und überall genutzt. Es sind nur Daten der Stufe 2 (Namen und Betreffs), Gesundheit ist nie Teil einer Verknüpfung.

### Briefing

Jede Art (Morgen, Pause, Abend) bekommt den Abschnitt "Zusammenhänge" mit höchstens 3 Verknüpfungen und ihrer Begründung, nach "Heute" und "Wichtige Mails". Pause und Abend zeigen nur neue Verknüpfungen (seit dem Morgenbriefing bzw. seit Tagesbeginn, abends zusätzlich die für morgen), damit nie nur wegen einer alten Verknüpfung ein Briefing entsteht. Zwei Verknüpfungen zwischen denselben Einträgen zählen einmal. Dazu bekommen betroffene Punkte einen kurzen Hinweis (`hint`, z. B. "betrifft deinen Termin am 05.03.2030"). Der Abschnitt geht wie die übrigen Teile der Stufe 2 in den einen KI-Aufruf; ein Fehler beim Lesen lässt nur den Abschnitt entfallen.

### Reihenfolge und Lernen

Jede Verknüpfung startet bei 1. Dazu kommen 1,5 für eine Person der Wichtig-Liste (Adresse der Entität), 1 für ein verfolgtes Thema oder eine verfolgte Person (Interessenprofil, festgelegt oder gelernt). Das Feedback lernt je Regel mit: die Einträge heißen `link:<Regel>:<ID>`, jede Bewertung "nützlich" zählt +0,25, "nicht nützlich" -0,25, begrenzt auf plus minus 1.

### Feed und Detailansicht

Eine Karte, die zu einer Verknüpfung gehört, trägt `related` (Anzahl), etwas mehr Relevanz (stärker bei starken Verknüpfungen) und nennt die beste Verknüpfung in "Warum sehe ich das?". `GET /v1/feed/cards/{id}` liefert zusätzlich `related`: Mail, Termin, Unterricht, Artikel (mit `card_id`, zu öffnen wie eine Karte) und Personen (mit `entity_id`, Seite "Was VANTA weiß"), jeweils mit der Begründung, höchstens 10, nur eigene Einträge.

### Fortsetzung bei verfolgten Themen

Regel `news_follow_up`: ein Artikel der letzten 7 Tage setzt einen älteren fort (bis 45 Tage zurück, mindestens 12 Stunden älter), wenn beide dasselbe verfolgte Thema oder dieselbe verfolgte Person nennen und mindestens einen weiteren gemeinsamen Namen (Ort, Organisation, Person, Ereignis). Nur dasselbe Thema reicht nicht. Die Begründung nennt beide Artikel ("setzt fort, was in ... begann").

### Langzeittrends über Quellen

Wöchentlich, lokal, ohne KI (`server/processing/context_trends.py`, läuft mit den Trends nach neuen Werten, der Hinweis erscheint höchstens alle 28 Tage je Reihe und Zusammenhang). Pro Kalenderwoche (Montag bis Sonntag) wird der Mittelwert einer Gesundheitsreihe mit einer Kennzahl verglichen: Abendtermine (Beginn ab 18 Uhr), Terminstunden, Unterrichtstage, Mailaufkommen (Mails nach Sendedatum, UTC-Tag). Wochen über dem Median der Kennzahl gegen die übrigen. Ein Hinweis entsteht nur, wenn

- mindestens 8 Wochen beide Werte haben (je Woche mindestens 5 Tage Gesundheitsdaten, 26 Wochen Rückblick),
- jede Gruppe mindestens 3 Wochen hat,
- der Unterschied der Mittelwerte mindestens eine halbe Standardabweichung der Wochenwerte beträgt.

Text: "In Wochen mit vielen Abendterminen war dein HRV im Schnitt niedriger (...). Das ist nur ein Zusammenhang in deinen Daten, keine Ursache und keine Diagnose." Höchstens 2 Hinweise pro Lauf. Gespeichert wie jede Erkenntnis in `insights` (Art `context`, Stufe 3, verschlüsselt), Anzeige im Feed und im Gesundheitsteil des Briefings. Das Modul kennt keinen KI-Zugang.

### Einrichtung nach dem Zusammenführen

```
cd /srv/vanta && git pull
docker compose -f deploy/docker-compose.yml up -d --build
```

Die Migration 0027 läuft im Dienst `migrate`. App mit `vanta-app-update` aktualisieren.

### Offen

Navigation von der Detailansicht der App zum verknüpften Eintrag (die Liste wird angezeigt, ist aber noch nicht antippbar), Test auf dem Gerät, Wochenauswertung mit echten Daten.
