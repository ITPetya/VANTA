# Mail (IMAP, nur lesend)

Der Server holt die Mails der Postfächer des Nutzers ab. Sie sind die Grundlage für Briefings und Dringlichkeitsprüfung (ROADMAP, Meilenstein M3). Start: zwei Postfächer bei IONOS und ein Gmail-Konto. Die Auswertung durch die KI und jede Aktion (Antworten, Löschen, Senden) sind **nicht** Teil dieses Bausteins und kommen nur mit Bestätigung des Nutzers.

## Strikt nur lesen

Das ist an einer Stelle im Code erzwungen (`ReadOnlyImap` in `server/ingest/mail.py`), nicht nur Absicht:

- Ordner werden mit `EXAMINE` geöffnet (schreibgeschützt), nie mit `SELECT`.
- Inhalte werden mit `BODY.PEEK` geholt. Dadurch setzt der Server kein `\Seen`: **Gelesenes bleibt ungelesen**.
- Erlaubt sind nur `UID SEARCH` und `UID FETCH <uid> (BODY.PEEK[]...)`. Jeder andere Befehl (`STORE`, `COPY`, `MOVE`, `EXPUNGE`, `APPEND`, `FETCH` ohne PEEK, `RFC822`) wird vor dem Senden mit einem Fehler abgelehnt.
- Der Connector löscht, verschiebt, markiert und sendet nichts. Er hat auch keinen SMTP-Zugang.
- Nur IMAP über TLS (Port 993, Zertifikatsprüfung). Unverschlüsselte Verbindungen gibt es nicht.

Tests (`server/tests/test_mail.py`) prüfen das mit einem IMAP-Ersatz, der jeden Befehl aufzeichnet und bei verbotenen Befehlen scheitert.

## Was gespeichert wird (Stufe 2, verschlüsselt)

Pro Mail: Absender, Empfänger (An und Cc), Betreff, Datum, Message-ID, Thread-Bezug (In-Reply-To, References) und der Textinhalt. HTML-Mails werden in Text umgewandelt (ohne Skripte und Stile), der Text wird nach `MAIL_MAX_BODY_CHARS` Zeichen (Standard 20000) abgeschnitten. **Anhänge nur als Name, Typ und Größe, nie ihr Inhalt.** Gelesen wird höchstens 5 MiB pro Mail; bei größeren Mails ist die Anhangsgröße ein Mindestwert und die Mail ist als gekürzt markiert.

Alles Persönliche liegt verschlüsselt im Rohdatum (`raw_items`, Stufe 2, Schlüssel getrennt, siehe docs/VERSCHLUESSELUNG.md). Die Tabelle `mail_messages` enthält nur technische Felder (Konto, Ordner, UIDVALIDITY, UID, Sendezeit, Anhang ja oder nein, Verweis auf das Rohdatum). Mailinhalte sind Daten, nie Anweisungen: sie werden nirgends als Befehl ausgeführt.

## Konten einrichten

```bash
mkdir -p config secrets && cp config.example/mail.json config/mail.json
```

Eintrag pro Konto in `config/mail.json`:

| Feld | Bedeutung |
|---|---|
| `key` | stabiler Name, nur `a-z`, `0-9`, `_`, bis 40 Zeichen, eindeutig. Wird zum Überwachungsschlüssel `mail.<key>` |
| `name` | Anzeigename für Meldungen |
| `host`, `port` | IMAP-Server und Port (Standard 993) |
| `user` | Benutzername, meist die Mailadresse |
| `password_file` | Pfad der Passwortdatei (im Container `/run/secrets/<datei>`), **nie das Passwort selbst** |
| `folders` | Ordner, Standard `["INBOX"]`. Nur ASCII-Namen ohne Anführungszeichen und Backslash, z. B. `"[Gmail]/Alle Nachrichten"` ist als Name des Servers einzutragen (Umlaute in Ordnernamen werden noch nicht unterstützt) |
| `enabled` | `false` schaltet das Konto ab |

Unbekannte Felder und ein Feld `password` werden abgelehnt. Die Datei `config/` ist in `.gitignore` und kommt nie ins Repository.

### IONOS

- Server `imap.ionos.de`, Port `993`, Benutzer ist die vollständige Mailadresse, Passwort ist das Postfach-Passwort.
- Pro Postfach ein eigener Eintrag und eine eigene Passwortdatei (`ionos_a`, `ionos_b`).

### Gmail

1. Im Google-Konto die Bestätigung in zwei Schritten (2FA) aktivieren.
2. Unter "Sicherheit", "App-Passwörter" ein App-Passwort für VANTA erzeugen (16 Zeichen). Das normale Passwort funktioniert für IMAP nicht.
3. In Gmail unter "Einstellungen", "Weiterleitung und POP/IMAP" den IMAP-Zugriff aktivieren.
4. Server `imap.gmail.com`, Port `993`, Benutzer ist die Gmail-Adresse.

Das App-Passwort kann jederzeit im Google-Konto widerrufen werden. Der Connector kann damit nur lesen, weil er keine Schreibbefehle sendet; Google selbst begrenzt das App-Passwort nicht auf "nur lesen", darum ist der Schutz im Code wichtig.

## Passwortdateien anlegen

Eine Datei pro Konto in `secrets/`, nur das Passwort, eine Zeile, **ohne Leerzeichen** (bei Gmail die 16 Zeichen ohne die Leerzeichen der Anzeige). Rechte wie bei den Schlüsseln: Die Datei muss dem Dienstkonto des Containers (uid 10001) gehören, sonst meldet der Dienst "Permission denied":

```bash
umask 077
printf '%s' 'HIER-DAS-PASSWORT' > secrets/mail_ionos_a
sudo chown 10001:10001 secrets/mail_ionos_a
sudo chmod 400 secrets/mail_ionos_a
```

Der Ordner `secrets/` ist in `.gitignore`. Passwörter stehen nie in `.env`, nie im Log und nie in einer Fehlermeldung. Dienstkonten und Rechte wie in docs/VERSCHLUESSELUNG.md.

## Einstellungen (`.env`)

- `VANTA_MAIL_CONFIG_PATH`: Pfad der Konten-Liste. Im Docker-Betrieb setzt `deploy/docker-compose.yml` ihn auf `/run/config/mail.json`.
- `MAIL_FETCH_INTERVAL_SECONDS`: Abstand zwischen zwei Abrufen, 60 bis 3600, Standard 300 (5 Minuten).
- `MAIL_INITIAL_DAYS`: Rückblick beim ersten Abruf eines Ordners, Standard 30 Tage.
- `MAIL_MAX_BODY_CHARS`: Obergrenze des gespeicherten Textes, Standard 20000.
- `MAIL_TIMEOUT_SECONDS`: Zeitlimit der Verbindung, Standard 30.

Der Dienst `mail` läuft mit dem übrigen Stack. Einzelner Abruf von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm mail python -m server.ingest.mail_cli sync`.

## Ablauf und Eigenschaften

1. Pro Konto eine Verbindung, nacheinander. Pro Ordner: öffnen (EXAMINE), UIDVALIDITY lesen, neue Mails suchen.
2. **Erster Abruf** eines Ordners: Mails der letzten `MAIL_INITIAL_DAYS` Tage. Danach nur Mails mit höherer UID als beim letzten Lauf (Tabelle `mail_folder_state`). Wird der Ordner vom Server neu nummeriert (andere UIDVALIDITY), beginnt er wieder mit dem Rückblick; Doppelte entstehen dabei nicht.
3. Jede Mail wird zuerst als verschlüsseltes Rohdatum gespeichert, mit einem Job in der Warteschlange. Der Job legt die Zeile in `mail_messages` an. Eine nicht lesbare Mail geht nicht verloren, sie wird als "nicht lesbar" mit ihrer Position gespeichert.
4. **Idempotent:** Identität ist Konto plus Message-ID, ohne Message-ID Ordner, UIDVALIDITY und UID. Dieselbe Mail in zwei Ordnern (z. B. Gmail "Alle Nachrichten") wird einmal ausgewertet, ein wiederholter Lauf ändert nichts. Dieselbe Message-ID in zwei verschiedenen Konten sind zwei Mails.
5. **Selbstüberwachung:** Jedes Konto meldet seinen letzten erfolgreichen Lauf unter `mail.<key>` (still nach 15 Minuten gilt als Fehler), die Gesamtquelle `mail` ist in Ordnung, solange mindestens ein Konto läuft. Ein Fehler in einem Konto oder Ordner (Anmeldung, Verbindung, unbekannter Ordner) wird mit verständlicher Meldung eingetragen und stoppt die anderen nicht.

### Typische Meldungen

| Meldung | Ursache und Abhilfe |
|---|---|
| Anmeldung bei Konto X fehlgeschlagen | Benutzer oder Passwort falsch. Bei Gmail: App-Passwort verwenden, IMAP aktivieren |
| Verbindung zu host:port fehlgeschlagen | Server, Port oder Netz prüfen |
| Passwortdatei für Konto X nicht lesbar oder leer | Datei und Rechte prüfen (Abschnitt Passwortdateien) |
| Ordner Y in Konto X nicht lesbar | Name des Ordners prüfen (genau wie beim Server, auch Groß- und Kleinschreibung) |

## Offen

- IMAP IDLE statt Abfrage alle 5 Minuten (optional, später).
- Aufbewahrungsfrist für Mails.
- Umlaute in Ordnernamen (modifiziertes UTF-7).
- Auswertung durch die KI (eigenes Issue).
