# Untis (Stundenplan und Vertretungen)

Der Server holt den eigenen Stundenplan aus WebUntis. Ausfälle, Vertretungen sowie Raum- oder Lehrerwechsel für heute und morgen sind die "kurzfristig geänderten Termine" der ROADMAP und ergeben eine dringende Meldung. Stufe 2 (SECURITY.md): verschlüsselt gespeichert, nur lokal verarbeitet.

## Zugang

Der Dienst nutzt die JSON-RPC-Schnittstelle von WebUntis (`/WebUntis/jsonrpc.do`) mit dem Schülerkonto und nur drei Methoden:

1. `authenticate` (Benutzer, Passwort), liefert Sitzung, Personentyp und Personen-ID
2. `getTimetable` für die eigene Person (Personentyp 5 = Schüler), Felder `id`, `name`, `longname` für Klasse, Raum, Fach und Lehrer, mit Vertretungstext
3. `logout`, läuft immer, auch nach einem Fehler

Es werden keine Stammdaten-Methoden (`getTeachers`, `getRooms`, `getSubjects` usw.) und keine Methoden für andere Personen benutzt, weil Schülerkonten diese oft nicht nutzen dürfen. Schränkt die Schule den Zugang ein (WebUntis meldet "kein Recht", Fehlercode -8509), meldet die Selbstüberwachung genau das ("Das Schülerkonto darf getTimetable nicht nutzen"). Dann bitte im Issue #72 nachfragen, statt einen anderen Zugang zu bauen. Ob das Konto der Schule `getTimetable` darf, ist mit echten Zugangsdaten noch nicht geprüft.

## Einrichtung

Der Nutzer richtet Untis **in der App** ein (Quelle der Art `untis`, einmal pro Nutzer, Endpunkte: docs/QUELLEN.md):

| Feld | Bedeutung |
|---|---|
| `server` | Hostname des WebUntis-Servers, nur Namen unter `webuntis.com` (z. B. `<name>.webuntis.com`), ohne `https://` und Pfad. Andere Domänen, IP-Adressen und Ports werden abgelehnt |
| `school` | Schulname, wie er in der WebUntis-Adresse steht (`?school=...`) |
| `user` | Benutzername des Schülerkontos |
| Passwort | Geheimnis, nur schreibbar, verschlüsselt gespeichert (Stufe 2), nie wieder ausgegeben |

"Verbindung testen" führt `authenticate` und `logout` aus (Zeitlimit, höchstens 5 Tests pro Minute und Nutzer).

Globale Werte bleiben in `.env` (Vorlage `.env.example`), sie gelten für alle Nutzer:

| Einstellung | Bedeutung |
|---|---|
| `UNTIS_DAYS_AHEAD` | Zeitraum: heute bis so viele Tage voraus, Standard 14 |
| `UNTIS_SCHOOL_INTERVAL_SECONDS` | Abstand der Abrufe an Schultagen (Montag bis Freitag) zwischen Start- und Endstunde, 300 bis 3600, Standard 900 |
| `UNTIS_IDLE_INTERVAL_SECONDS` | Abstand sonst (abends, nachts, Wochenende), 900 bis 3600, Standard 3600 |
| `UNTIS_SCHOOL_START_HOUR`, `UNTIS_SCHOOL_END_HOUR` | Schulzeit in Ortszeit, Standard 6 bis 15 Uhr |
| `UNTIS_TIMEOUT_SECONDS` | Zeitlimit pro Anfrage, Standard 30 |

`UNTIS_SERVER`, `UNTIS_SCHOOL`, `UNTIS_USER` und `UNTIS_PASSWORD_FILE` in `.env` und die Passwortdatei werden **nicht mehr gelesen**. Wer sie bisher benutzt hat, übernimmt sie einmalig mit `python -m server.sources_cli import` (docs/QUELLEN.md) und kann sie danach löschen.

Der Dienst `untis` in `deploy/docker-compose.yml` läuft mit dem übrigen Stack und durchläuft alle Nutzer mit aktiver Untis-Quelle. Einzelner Abruf von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm untis python -m server.ingest.untis_cli sync`.

## Was gespeichert wird

Pro Stunde: Datum, Beginn, Ende, Fach, Lehrer, Raum, Klasse, Status und Vertretungstext. Der Status ist:

| Status | Bedeutung |
|---|---|
| `normal` | Stunde findet wie geplant statt |
| `cancelled` | entfällt (WebUntis-Code `cancelled`) |
| `substitution` | Vertretung: ein Lehrer wurde ersetzt (WebUntis liefert den ursprünglichen Lehrer mit) |
| `changed` | geändert: anderer Raum oder anderes Fach, oder als unregelmäßig markiert (`irregular`) |

Datum, Zeiten und Status stehen lesbar in `untis_lessons` (für Abfragen), alles andere verschlüsselt in `details`. Die Zeiten gelten in der Zeitzone `VANTA_TIMEZONE`.

## Ablauf und Eigenschaften

1. Abruf: anmelden, Stundenplan von heute bis `UNTIS_DAYS_AHEAD` Tage voraus holen, abmelden.
2. Rohdaten zuerst: Die unveränderte Antwort wird verschlüsselt als Rohdatum gespeichert, mit Job in der Warteschlange (gleiche Transaktion). Ist die Antwort gleich der zuletzt gespeicherten, entsteht nichts Neues (nur die Meldung an die Selbstüberwachung).
3. Der Job vergleicht mit dem gespeicherten Stand des Zeitraums:
   - neue Stunde: nur eine Meldung (`new` bzw. `cancelled`), wenn sie nicht normal ist (der Zeitraum wandert täglich, neue normale Stunden sind keine Nachricht)
   - Stunde mit anderem Status oder Inhalt: `cancelled` (neu ausgefallen) oder `changed`
   - Stunde im Zeitraum nicht mehr in der Antwort: `deleted`
4. Änderungen an Stunden von heute und morgen sind `urgent`. Die Meldungen stehen in `untis_changes` (ohne Inhalt, mit Stunden-ID), jede Änderung genau einmal, weil sie nur aus dem Vergleich entsteht. Für das Briefing: `lessons_for_period` und `changes_since` in `server/processing/untis.py`.
5. Der erste Abruf füllt nur den Stand, ohne Meldungen. Eine ältere Antwort (späte Wiederholung) ändert den Stand nicht.
6. Selbstüberwachung: Quelle `untis` pro Nutzer, erwartet stündlich. Ein Fehler bei einem Nutzer stoppt die anderen nicht. Anmeldefehler, fehlende Rechte, Verbindungsfehler und ein fehlendes Passwort werden mit verständlichem Text gemeldet (ohne Passwort, ohne Serverantwort).

## Offen

- Test mit dem echten Schülerkonto (Rechte, Felder, Form der Vertretungen). Die Status-Ableitung folgt dem dokumentierten Format von WebUntis und kann nach dem ersten echten Abruf angepasst werden.
- Zustellung der dringenden Meldung (Push) gehört zum Zustellplaner und folgt separat; hier ist die Erkennung und das Protokoll.
- "Abends einmal": Der Abstand außerhalb der Schulzeit ist höchstens eine Stunde, weil die Selbstüberwachung die Quelle sonst als still meldet.
- Der Server-Test mit echter Migration (`alembic upgrade head`) lief in der Entwicklungsumgebung nicht (kein TimescaleDB), die Tabellen wurden dort aus den Modellen erzeugt.
