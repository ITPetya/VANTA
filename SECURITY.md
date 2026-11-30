# Sicherheit

VANTA verarbeitet Gesundheitsdaten, Mails, Termine und Nutzungsverhalten. Diese Regeln gelten für Entwicklung und Betrieb.

## Niemals ins Repository

- Zugangsdaten, API-Schlüssel, Passwörter, Tokens
- Die Datei `.env` (nur `.env.example` ohne echte Werte wird eingecheckt)
- Schlüssel für Verschlüsselung und Apple Push (`*.p8`, `*.pem`, `*.key`)
- Echte Daten, Datenbank-Dumps, Backups, Logs mit Inhalten
- Exporte aus HealthKit, Mailpostfächern oder Kalendern

Wurde trotzdem etwas eingecheckt: den betroffenen Schlüssel sofort widerrufen und neu erzeugen. Ein Entfernen aus der Git-Historie allein reicht nicht.

## Sensibilitätsstufen

| Stufe | Daten | Regel |
|---|---|---|
| 1 | Nachrichten, Trends | normal speichern, externe API erlaubt |
| 2 | Mails, Termine, Nutzungsverhalten | verschlüsselt speichern, Schlüssel getrennt, externe API erlaubt |
| 3 | Gesundheitsdaten | verschlüsselt und separat speichern, nur lokal verarbeiten |

## Verbindung zwischen App und Server

Ziel: Über die öffentliche Schnittstelle fließen ausschließlich definierte Daten zwischen App und Server. Niemand bekommt darüber Zugriff auf den Server oder auf das Heimnetz.

### Aufbau

```
iPhone-App  ->  Cloudflare Tunnel  ->  Gateway-Container  ->  API-Container  ->  Datenbank
                (kein offener Port     (Allowlist,            (Schema-Prüfung,    (nur intern
                 zu Hause)              Größenlimit,           Geräteprüfung)      erreichbar)
                                        Rate-Limit)
```

### Regeln

1. **Kein offener Port.** Der Server baut die Verbindung zu Cloudflare selbst nach außen auf. Im Router wird nichts freigegeben.
2. **Allowlist.** Nur fest definierte Endpunkte existieren öffentlich. Alles andere wird verworfen. Es gibt öffentlich keine Verwaltungs-, Datei- oder Debug-Endpunkte.
3. **Geräte-Authentifizierung.** Die App erzeugt einen Schlüssel in der Secure Enclave des iPhones, der das Gerät nie verlässt. Jede Anfrage wird damit signiert, inklusive Zeitstempel gegen Wiederholung. Das Gerät wird einmalig über Tailscale bzw. das lokale Netz registriert, nie über die öffentliche Schnittstelle.
4. **Strenge Schemas auf beiden Seiten.** Jeder Endpunkt hat ein festes Format mit Typen, Wertebereichen und Maximallängen. Unbekannte Felder führen zur Ablehnung. Die App prüft Antworten des Servers genauso.
5. **Dateien nach Inhalt prüfen, nie nach Endung.** Erlaubte Dateien werden neu kodiert, dadurch entfallen Metadaten, Kommentare und versteckte Inhalte.
6. **Abgeschottete Container.** Gateway und API laufen in eigenen Docker-Netzen. Die Datenbank ist nur aus dem internen Netz erreichbar.
7. **Kein Weg ins Heimnetz.** Der VANTA-Server steht in einem eigenen Netzsegment (VLAN), oder die Host-Firewall sperrt alle Verbindungen ins Heimnetz. Erlaubt sind nur ausgehende Verbindungen zu den benötigten Diensten (LLM-API, Mail, Nachrichtenquellen, Cloudflare).
8. **Alles Abgelehnte wird protokolliert** und erscheint im Status der App.
9. **Mail: genau eine schreibende Aktion.** Erlaubt ist nur das Verschieben (`UID MOVE`) zwischen Posteingang und dem VANTA-Ordner, pro Konto einzeln einschaltbar (Standard aus) und nur an einer Stelle im Code (`server/ingest/mail_sort.py`). Löschen, Markieren, Kopieren, Senden und Antworten bleiben verboten; der Abruf bleibt strikt lesend (`EXAMINE`, `BODY.PEEK`). Ohne MOVE-Fähigkeit des Servers ist das Aussortieren für das Konto aus. Jede Verschiebung wird verschlüsselt protokolliert und lässt sich zurücknehmen. Das einmalige Aufräumen des älteren Posteingangs liest nur (derselbe lesende Abruf, nur Posteingang und Gesendet) und verschiebt **ausschließlich nach Bestätigung einer Gruppe durch den Nutzer**, nie automatisch. Einzelheiten: docs/MAIL-SORTIEREN.md.

### Datenquellen und Geheimnisse

Nutzer richten ihre Quellen (Mail, Untis, Nachrichten, WHOOP) über signierte Endpunkte `/v1/sources` in der App ein (docs/QUELLEN.md). Dafür gelten zusätzlich:

1. **Geheimnisse sind nur schreibbar.** Passwörter werden verschlüsselt gespeichert (Stufe 2, eigener Schlüsselzweck `source-secret` im HKDF). Kein Endpunkt gibt sie zurück, auch nicht teilweise, und sie stehen nie in Log, Fehlermeldung oder Prüfprotokoll. Das Claude-Token bleibt Sache des Betreibers im Terminal.
2. **Der Server darf kein Sprungbrett ins Heimnetz sein.** Adressen, die Nutzer eintragen, werden streng geprüft: nur öffentliche Hostnamen (keine IP-Adressen, keine lokalen oder privaten Namen), Mail nur Port 993, Untis nur `*.webuntis.com`, Feeds nur `https`. Vor dem Verbinden wird der Name aufgelöst und abgelehnt, wenn er auf eine nicht öffentliche Adresse zeigt. Die Host-Firewall (Regel 7) bleibt die zweite Sperre.
3. **Verbindungstests sind begrenzt:** Zeitlimit und Ratenbegrenzung pro Nutzer.
4. **Nutzertrennung.** Der Nutzer ergibt sich aus dem signierten Gerät, jede Abfrage filtert danach. Nutzer A sieht und ändert keine Quelle von Nutzer B.
5. **Prüfprotokoll.** Jede Änderung an Quellen und Geheimnissen wird mit Zeit, Gerät und Art festgehalten, nie mit Inhalt.
6. **WHOOP-Weiterleitung `/whoop/callback`** ist die einzige öffentliche Route ohne Gerätesignatur (der Browser kann nicht signieren). Sie ist auf GET und die Parameter `code` und `state` beschränkt. Der `state` ist signiert, 10 Minuten gültig, einmal verwendbar und an den Nutzer gebunden. Die Seite zeigt nichts aus der Anfrage.
7. **Keine Dateien und `.env`-Werte für Nutzerquellen.** Konfigurationsdateien und Passwortdateien für Mail, Untis und Nachrichten werden nicht mehr gelesen, ein einmaliger Import (`python -m server.sources_cli import`) übernimmt sie.

## Betrieb

- Server: eigener Rechner nur für VANTA, Debian minimal, Docker Compose
- Verwaltung (SSH, Datenbank) ausschließlich über Tailscale
- SSH nur mit Schlüssel, Passwort-Login deaktiviert
- Automatische Sicherheitsupdates
- Tägliches verschlüsseltes Backup, zweite Kopie extern, Wiederherstellung regelmäßig testen
- Abhängigkeiten regelmäßig aktualisieren

## Repository

- GitHub Secret Scanning mit Push Protection ist aktiviert
- Lokaler Pre-Commit-Check auf Schlüssel (z. B. gitleaks)
- Private Konfiguration liegt in `config/` (ignoriert), Vorlagen in `config.example/`
- Team-ID und Bundle-ID der App stehen in einer lokalen, ignorierten `.xcconfig`
- Secrets für GitHub Actions nur über die verschlüsselten Repository-Secrets

## Sprachmodell und manipulierte Inhalte

Mails und Artikel können Anweisungen enthalten, die das Sprachmodell zu ungewollten Aktionen bringen sollen (Prompt Injection). Deshalb:

- Eingehende Inhalte werden als Daten behandelt, nie als Anweisungen.
- VANTA hat keine Aktionen mit Außenwirkung (Senden, Löschen, Antworten) ohne Bestätigung durch den Nutzer.
- Jede Aktion der KI wird protokolliert.
