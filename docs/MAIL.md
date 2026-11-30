# Mail (IMAP, lesend; Verschieben nur beim Aussortieren)

Der Server holt die Mails der Postfächer des Nutzers ab. Sie sind die Grundlage für Briefings und Dringlichkeitsprüfung (ROADMAP, Meilenstein M3). Start: zwei Postfächer bei IONOS und ein Gmail-Konto. Die Auswertung durch die KI ist ein eigener Baustein (docs/EINORDNUNG.md). Jede Aktion (Antworten, Löschen, Senden) ist **nicht** Teil dieses Bausteins und kommt nur mit Bestätigung des Nutzers. Die einzige Ausnahme ist das Verschieben aussortierter Werbung in einen eigenen Ordner (docs/MAIL-SORTIEREN.md).

## Der Abruf ist strikt nur lesend

Das ist an einer Stelle im Code erzwungen (`ReadOnlyImap` in `server/ingest/mail.py`), nicht nur Absicht:

- Ordner werden mit `EXAMINE` geöffnet (schreibgeschützt), nie mit `SELECT`.
- Inhalte werden mit `BODY.PEEK` geholt. Dadurch setzt der Server kein `\Seen`: **Gelesenes bleibt ungelesen**.
- Erlaubt sind nur `UID SEARCH` und `UID FETCH <uid> (BODY.PEEK[]...)`. Jeder andere Befehl (`STORE`, `COPY`, `MOVE`, `EXPUNGE`, `APPEND`, `FETCH` ohne PEEK, `RFC822`) wird vor dem Senden mit einem Fehler abgelehnt.
- Der Abruf löscht, verschiebt, markiert und sendet nichts. Es gibt auch keinen SMTP-Zugang.
- **Einzige schreibende Ausnahme:** `server/ingest/mail_sort.py` darf Mails zwischen Posteingang und dem VANTA-Ordner verschieben (`UID MOVE`), nur wenn der Nutzer das für das Konto eingeschaltet hat (Standard aus). Eigene, getrennte Verbindung mit eigener Erlaubnisliste; Löschen, Markieren (`STORE`), Kopieren und Anhängen bleiben verboten. Siehe docs/MAIL-SORTIEREN.md.
- Nur IMAP über TLS (Port 993, Zertifikatsprüfung). Unverschlüsselte Verbindungen gibt es nicht.

Tests (`server/tests/test_mail.py`) prüfen das mit einem IMAP-Ersatz, der jeden Befehl aufzeichnet und bei verbotenen Befehlen scheitert.

## Was gespeichert wird (Stufe 2, verschlüsselt)

Pro Mail: Absender, Empfänger (An und Cc), Betreff, Datum, Message-ID, Thread-Bezug (In-Reply-To, References) und der Textinhalt. HTML-Mails werden in Text umgewandelt (ohne Skripte und Stile), der Text wird nach `MAIL_MAX_BODY_CHARS` Zeichen (Standard 20000) abgeschnitten. **Anhänge nur als Name, Typ und Größe, nie ihr Inhalt.** Gelesen wird höchstens 5 MiB pro Mail; bei größeren Mails ist die Anhangsgröße ein Mindestwert und die Mail ist als gekürzt markiert.

Alles Persönliche liegt verschlüsselt im Rohdatum (`raw_items`, Stufe 2, Schlüssel getrennt, siehe docs/VERSCHLUESSELUNG.md). Die Tabelle `mail_messages` enthält nur technische Felder (Konto, Ordner, UIDVALIDITY, UID, Sendezeit, Anhang ja oder nein, Verweis auf das Rohdatum). Mailinhalte sind Daten, nie Anweisungen: sie werden nirgends als Befehl ausgeführt.

## Konten einrichten

Jeder Nutzer richtet seine Postfächer **in der App** ein (Einrichtung und Endpunkte: docs/QUELLEN.md). Pro Postfach eine Quelle der Art `mail_imap`:

| Feld | Bedeutung |
|---|---|
| Schlüssel (`key`) | stabiler Name, nur `a-z`, `0-9`, `_`, bis 40 Zeichen, pro Nutzer eindeutig. Wird zum Überwachungsschlüssel `mail.<key>` |
| Name | Anzeigename für Meldungen |
| `host` | IMAP-Server, nur ein öffentlicher Hostname (keine IP-Adresse, keine lokale oder private Adresse, kein Port im Namen) |
| `port` | nur `993` (IMAP über TLS), jeder andere Port wird abgelehnt |
| `user` | Benutzername, meist die Mailadresse |
| `folders` | Ordner, Standard `["INBOX"]`, höchstens 20. Nur ASCII-Namen ohne Anführungszeichen und Backslash, z. B. `"[Gmail]/Alle Nachrichten"` ist als Name des Servers einzutragen (Umlaute in Ordnernamen werden noch nicht unterstützt) |
| aktiv | `false` schaltet das Konto ab |
| `sort_enabled` | Aussortieren von Werbung, Standard `false` (docs/MAIL-SORTIEREN.md) |
| `sort_folder` | Name des Ordners für Aussortiertes, Standard `VANTA/Aussortiert` |
| `sort_trial_days` | Probemodus in Tagen, Standard 7 (0 bis 60) |
| `sort_daily_limit` | höchstens so viele automatische Verschiebungen pro Tag, Standard 50 (1 bis 500) |
| Passwort | Geheimnis, nur schreibbar: wird verschlüsselt gespeichert (Stufe 2) und nie wieder ausgegeben |

Unbekannte Felder werden abgelehnt. Mit "Verbindung testen" prüft der Server die Anmeldung einmal (Zeitlimit, höchstens 5 Tests pro Minute). Der Server verbindet sich nur, wenn der Hostname auf öffentliche Adressen zeigt.

Wer von der Dateikonfiguration (`config/mail.json`) kommt, übernimmt sie einmalig mit `python -m server.sources_cli import` (docs/QUELLEN.md). Danach werden diese Datei, die Passwortdateien und `VANTA_MAIL_CONFIG_PATH` nicht mehr gelesen.

### IONOS

- Server `imap.ionos.de`, Port `993`, Benutzer ist die vollständige Mailadresse, Passwort ist das Postfach-Passwort.
- Pro Postfach eine eigene Quelle mit eigenem Passwort (z. B. Schlüssel `ionos_a`, `ionos_b`).

### Gmail

1. Im Google-Konto die Bestätigung in zwei Schritten (2FA) aktivieren.
2. Unter "Sicherheit", "App-Passwörter" ein App-Passwort für VANTA erzeugen (16 Zeichen). Das normale Passwort funktioniert für IMAP nicht.
3. In Gmail unter "Einstellungen", "Weiterleitung und POP/IMAP" den IMAP-Zugriff aktivieren.
4. Server `imap.gmail.com`, Port `993`, Benutzer ist die Gmail-Adresse. Das App-Passwort wird in der App als Passwort der Quelle eingetragen.

Das App-Passwort kann jederzeit im Google-Konto widerrufen werden. Der Abruf kann damit nur lesen, weil er keine Schreibbefehle sendet (das Aussortieren verschiebt nur, wenn es eingeschaltet ist); Google selbst begrenzt das App-Passwort nicht auf "nur lesen", darum ist der Schutz im Code wichtig.

## Passwörter

Passwörter trägt der Nutzer in der App ein. Sie landen verschlüsselt (eigener Schlüsselzweck `source-secret`) in der Tabelle `source_secrets`, nie in `.env`, nie in einer Datei, nie im Log und nie in einer Fehlermeldung. Kein Endpunkt gibt ein Passwort zurück, auch nicht teilweise. Ersetzen geht jederzeit über "Passwort setzen". Dienstkonten und Schlüsselrechte des Servers: docs/VERSCHLUESSELUNG.md.

## Einstellungen (`.env`)

Hier stehen nur globale Werte (alle Nutzer):

- `MAIL_FETCH_INTERVAL_SECONDS`: Abstand zwischen zwei Abrufen, 60 bis 3600, Standard 300 (5 Minuten).
- `MAIL_INITIAL_DAYS`: Rückblick beim ersten Abruf eines Ordners, Standard 30 Tage.
- `MAIL_MAX_BODY_CHARS`: Obergrenze des gespeicherten Textes, Standard 20000.
- `MAIL_TIMEOUT_SECONDS`: Zeitlimit der Verbindung, Standard 30.

Der Dienst `mail` läuft mit dem übrigen Stack. Einzelner Abruf von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm mail python -m server.ingest.mail_cli sync`.

## Ablauf und Eigenschaften

1. Der Dienst durchläuft alle Nutzer mit aktiven Postfächern. Pro Konto eine Verbindung, nacheinander. Pro Ordner: öffnen (EXAMINE), UIDVALIDITY lesen, neue Mails suchen.
2. **Erster Abruf** eines Ordners: Mails der letzten `MAIL_INITIAL_DAYS` Tage. Danach nur Mails mit höherer UID als beim letzten Lauf (Tabelle `mail_folder_state`). Wird der Ordner vom Server neu nummeriert (andere UIDVALIDITY), beginnt er wieder mit dem Rückblick; Doppelte entstehen dabei nicht.
3. Jede Mail wird zuerst als verschlüsseltes Rohdatum gespeichert, mit einem Job in der Warteschlange. Der Job legt die Zeile in `mail_messages` an. Eine nicht lesbare Mail geht nicht verloren, sie wird als "nicht lesbar" mit ihrer Position gespeichert.
4. **Idempotent:** Identität ist Konto plus Message-ID, ohne Message-ID Ordner, UIDVALIDITY und UID. Dieselbe Mail in zwei Ordnern (z. B. Gmail "Alle Nachrichten") wird einmal ausgewertet, ein wiederholter Lauf ändert nichts. Dieselbe Message-ID in zwei verschiedenen Konten sind zwei Mails. Nutzer sind vollständig getrennt.
5. **Selbstüberwachung:** Jedes Konto meldet pro Nutzer seinen letzten erfolgreichen Lauf unter `mail.<key>` (still nach 15 Minuten gilt als Fehler), die Gesamtquelle `mail` ist in Ordnung, solange mindestens ein Konto läuft. Ein Fehler in einem Konto, Ordner oder bei einem Nutzer (Anmeldung, Verbindung, unbekannter Ordner) wird mit verständlicher Meldung eingetragen und stoppt die anderen nicht.

### Typische Meldungen

| Meldung | Ursache und Abhilfe |
|---|---|
| Anmeldung bei Konto X fehlgeschlagen | Benutzer oder Passwort falsch. Bei Gmail: App-Passwort verwenden, IMAP aktivieren |
| Verbindung zu host:port fehlgeschlagen | Server, Port oder Netz prüfen |
| Passwort für Konto X fehlt oder nicht lesbar | In der App das Passwort neu setzen |
| Ordner Y in Konto X nicht lesbar | Name des Ordners prüfen (genau wie beim Server, auch Groß- und Kleinschreibung) |

## Offen

- IMAP IDLE statt Abfrage alle 5 Minuten (optional, später).
- Aufbewahrungsfrist für Mails.
- Umlaute in Ordnernamen (modifiziertes UTF-7).
