# Changelog

Alle wichtigen Änderungen an VANTA werden hier festgehalten.
Format angelehnt an [Keep a Changelog](https://keepachangelog.com/de/1.1.0/), Versionierung nach [Semantic Versioning](https://semver.org/lang/de/).

## [Unveröffentlicht]

### Hinzugefügt
- Zugang der App per tailscale serve mit HTTPS-Zertifikat, öffentlicher Listener nur noch auf 127.0.0.1 (iOS blockiert unverschlüsseltes HTTP)
- Registrierung neuer Geräte über den Tailscale-Listener, nur solange VANTA_ALLOW_REGISTRATION=true (vorher war sie nur über 127.0.0.1 erreichbar und damit vom iPhone aus gar nicht)
- Zugang der App über Tailscale (Server): getrennte App-Instanzen `internal_app` (nur `/internal/...`, auf 127.0.0.1) und `public_app` (nur signierte `/v1/...`-Endpunkte), neuer Compose-Dienst `api_public`, veröffentlicht nur auf `VANTA_PUBLIC_BIND_HOST` und `VANTA_PUBLIC_PORT` aus der `.env` (Tailscale-Adresse, keine feste IP im Code), Anleitung samt Firewall in docs/SERVER-SETUP.md (Schritt 13a), Tests, dass interne Pfade über den öffentlichen Listener nicht erreichbar sind
- App: Verbindung zum Server. Schlüsselpaar P-256 in der Secure Enclave, Registrierung mit dem einmaligen Code (Einstellungen), Anfragen nach docs/SIGNATUR.md signiert, Upload von Gesundheitswerten und Feedback in Stapeln zu 500, Wiederholung mit steigender Wartezeit (15 Sekunden bis 15 Minuten), Upload beim Öffnen der App, bei Hintergrundzustellung und nach neuem Feedback. HealthKit ist der Zwischenspeicher: der Lesestand (Anchor) wird erst nach Bestätigung durch den Server weitergesetzt, Werte außerhalb des Serverschemas werden übersprungen. Feedback wird nur für bestätigte IDs als hochgeladen markiert. Der Statusbildschirm zeigt echte Daten vom Status-Endpunkt und die Anzahl noch nicht hochgeladener Einträge. Der lokale Zwischenspeicher für Gesundheitswerte entfällt. Löschungen aus HealthKit werden lokal vorgemerkt, weil der Server dafür noch keinen Endpunkt hat (offen). Der neue Lesestand führt dazu, dass die letzten 14 Tage einmal erneut gelesen werden (folgenlos, IDs sind stabil)
- Status-Endpunkt für die App (Server): `GET /v1/status`, nur mit Gerätesignatur und nur mit Daten des eigenen Nutzers, reduzierte Fassung des internen Status (Server erreichbar, pro Quelle online/offline und letzter Sync, letztes Backup), ohne Fehlertexte, Warteschlangenlängen, Intervalle, Pfade oder Versionen, strenges Antwortschema, Format in docs/SIGNATUR.md und Tests
- Upload-Endpunkte (Server): `POST /v1/health/samples` (Schlaf, Herzfrequenz, HRV, Ruhepuls, Gewicht, Schritte) und `POST /v1/feedback`, nur mit Gerätesignatur, strenge Schemas (Wertebereiche, höchstens 500 Einträge pro Stapel, unbekannte Felder abgelehnt), Idempotenz über die App-ID, Rohdaten verschlüsselt (Stufe 3 bzw. 2), dann Warteschlange und Verarbeitung in Zeitreihe bzw. Feedback-Tabelle (`server/processing/handlers.py`), Antwort mit den angenommenen IDs, Meldung an die Selbstüberwachung, Migration 0005 (Feedback-Ereignis `delivered`, Spalte `seconds_to_open`), Format in docs/SIGNATUR.md und Tests; `ingest_raw_item` nimmt optional einen eigenen `content_hash` (nötig bei verschlüsselten Inhalten)
- App: Serverstatus zeigt "Noch keine Serververbindung eingerichtet" statt Beispieldaten (Online, letzter Sync), die wie echte Werte wirkten
- App: Import immer auf die letzten 14 Tage begrenzt, Anzeige erst nach abgeschlossenem Import aktualisiert (kein Flackern, flüssiges Scrollen), Schritte als Tagessumme von HealthKit
- App: VANTA-Schriftzug als Vektorgrafik in der Kopfzeile statt des einfachen Titels
- App: HealthKit-Import in Stapeln zu 500, erster Import nur die letzten 14 Tage, Anzeige und Testbriefing laden nicht mehr den ganzen Zwischenspeicher (App fror nach der Berechtigung ein)
- App: HealthKit-Abfragen starten erst nach der Berechtigung (vorher "Authorization not determined"), Werte werden beim Öffnen der App aktualisiert, fehlende Hintergrundzustellung als Hinweis statt Fehler
- App-Build: Ad-hoc-Signatur mit eingebetteten Entitlements; ohne sie fehlte HealthKit nach dem Sideloading ("Missing com.apple.developer.healthkit entitlement")
- App per USB über den Server installieren (deploy/vanta-app-update.sh, docs/APP-PER-USB.md) mit xtool und kostenlosem Apple-Account
- Geräte-Authentifizierung (Server): Tabellen `devices`, `registration_codes`, `request_nonces` und `rejected_requests` (Migration 0004), Registrierung nur über den internen Endpunkt `/internal/devices/register` mit einmaligem Code (nur als Hash gespeichert, per `python -m server.api.devices_cli create-code` erzeugt, dort auch `list` und `revoke`), Prüfung signierter Anfragen (ECDSA P-256 über Methode, Pfad, Zeitstempel, Nonce und Hash des Inhalts) als Abhängigkeit `require_device`, Schutz vor Wiederholung durch Zeitfenster und gespeicherte Nonces, Protokoll abgelehnter Anfragen, Test-Endpunkt `GET /v1/ping`, Format in docs/SIGNATUR.md, neue Einstellungen in .env.example und Tests; Abweichung von der Projektstruktur: Dateien liegen in `server/api/`, weil keine eigene Schicht nötig ist
- M0 abgeschlossen: Server auf dem Mini-PC eingerichtet, Backup und erste Wiederherstellung erfolgreich getestet
- docs/SERVER-SETUP.md: Einrichtung des Servers von der Debian-Installation bis zu Backup und Überwachung
- Docker Compose: Dienst `migrate` bringt das Schema vor dem Start der API automatisch auf den neuesten Stand; Schlüssel und Backup-Ordner werden in die API eingebunden; Container-Benutzer mit fester ID 10001
- App: lokale Benachrichtigungen (kein Apple Push) mit Berechtigungsanfrage, Testbriefing mit den letzten HealthKit-Werten zu Startzeiten 07:00, 12:30 und 21:00 (in den Einstellungen änderbar, 7 Tage vorab terminiert), Ruhezeiten (Startwert 22:00 bis 06:30), Feedback-Erfassung (zugestellt, geöffnet mit Zeit bis zum Öffnen, weggewischt über customDismissAction) im lokalen Zwischenspeicher mit eindeutiger ID und Status "nicht hochgeladen", Ansicht der letzten Feedback-Einträge
- App: HealthKit lesen (Schlaf, Herzfrequenz, HRV, Ruhepuls, Gewicht, Schritte, nur Lesezugriff) mit Hintergrundzustellung, lokaler SwiftData-Zwischenspeicher mit eindeutiger ID und Status "nicht hochgeladen", Ansicht mit letzten Werten, Anzahl im Zwischenspeicher, letzter Hintergrundzustellung und Hinweis bei fehlender Berechtigung; Entitlements in docs/APP.md
- Backup (server/backup): verschlüsselter Datenbank-Dump (AES-256 über openssl, Passphrase aus Schlüsseldatei), atomares Schreiben, Aufbewahrungsregel (neueste N), Meldung des Erfolgs über die Marker-Datei an die Selbstüberwachung (bei Fehler weder Meldung noch Löschen alter Backups), Entschlüsselung per `python -m server.backup decrypt`, neue Einstellungen in .env.example, Anleitung zur Wiederherstellung in docs/BACKUP.md und Tests
- Pre-Commit-Konfiguration mit gitleaks (.pre-commit-config.yaml)
- Selbstüberwachung (server/monitoring): Quellen melden ihren letzten erfolgreichen Lauf, Quelle länger still als erwartet (Intervall mal 1,5) oder nie gemeldet gilt als offline, interner Status-Endpunkt `/internal/status` (Quellen, letzter Sync, Länge von Warteschlange und Fehlerwarteschlange, letztes Backup über eine Marker-Datei), optionaler Push an Uptime Kuma pro Quelle (URLs aus .env), neue Einstellungen in .env.example und Tests; httpx ist jetzt Laufzeitabhängigkeit (Kuma-Push)
- App-Build veröffentlicht bei jedem Merge auf main ein Release mit .ipa und SideStore-Quelle (source.json), Updates direkt in SideStore; Test für den Quellen-Generator
- Verschlüsselung nach Sensibilitätsstufen (server/crypto.py): Stufe 1 unverschlüsselt, Stufe 2 und 3 mit AES-256-GCM und getrennten Schlüsseldateien, Schlüsselversion im Wert gespeichert, Schlüssel pro Nutzer abgeleitet, klare Fehlermeldung bei fehlendem Schlüssel, Anleitung in docs/VERSCHLUESSELUNG.md; neue Abhängigkeit cryptography
- CI: Datenbank-Service (TimescaleDB) für die Datenbanktests, Lauf auch bei Pushes auf Claude-Branches
- Workflow, der für Claude-Branches automatisch einen Pull Request erstellt; läuft nach jedem Lauf von Claude Code und startet die Prüfungen per workflow_dispatch, weil Claudes Commits selbst keine Workflows auslösen
- Projektkonzept und Projektleitfaden (ROADMAP.md)
- README.md, SECURITY.md, CHANGELOG.md
- .gitignore und .env.example
- LICENSE (AGPL-3.0)
- config.example/ als Vorlage für die private Konfiguration
- CLAUDE.md mit Arbeitsanweisungen für Claude
- GitHub-Workflow für Claude Code (Auslösen per @claude, nur durch den Repository-Besitzer)
- Entscheidungen: Mini-PC mit Debian und Docker Compose, Cloudflare Tunnel mit Geräte-Authentifizierung, App-Build über GitHub Actions, Installation über SideStore, lokale Benachrichtigungen bis M4
- Server-Grundgerüst: Ordnerstruktur, FastAPI mit internem Health-Endpunkt, Konfiguration über .env
- deploy/docker-compose.yml mit PostgreSQL (TimescaleDB, pgvector) und API-Dienst
- Alembic mit erster leerer Migration
- pyproject.toml mit ruff, mypy und pytest
- ROADMAP: Betriebsmodell (eigene Hardware, ein bis zwei Nutzer) und Regeln für einen späteren Umzug in die Cloud, Hardware-Abschnitt aktualisiert
- CLAUDE.md: Regeln für Nutzertrennung und Portabilität
- Datenmodell Version 1 (Nutzer, Datenquellen, Rohdaten, Zeitreihen als TimescaleDB-Hypertable, Feedback, Protokoll) mit Alembic-Migration 0002 und Tests; Datenbanktests laufen nur mit VANTA_TEST_DATABASE_URL (neue Dev-Abhängigkeit psycopg, nur für diese Tests)
- Warteschlange auf PostgreSQL-Basis (FOR UPDATE SKIP LOCKED) mit Fehlerwarteschlange, Wiederholung mit steigender Wartezeit, Fehlerzähler und Fehlerverlauf, idempotenter Aufnahme (erst Rohdaten, dann Auftrag in einer Transaktion), Migration 0003 und Tests
- docs/SETUP.md und Vorlage für den CI-Workflow (docs/ci-workflow.yml)
- App-Grundgerüst (SwiftUI) mit Startbildschirm und Beispieldaten, Serveradresse als Einstellung, xcconfig-Vorlage, App-Icon, Build-Workflow (.github/workflows/app-build.yml) und Anleitung für SideStore (docs/APP.md); neue Build-Abhängigkeit XcodeGen, damit kein Xcode-Projekt von Hand gepflegt werden muss
