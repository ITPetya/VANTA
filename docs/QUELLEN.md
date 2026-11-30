# Datenquellen pro Nutzer

Jeder Nutzer richtet seine Datenquellen (Mail, Untis, Nachrichten, WHOOP) **selbst in der App** ein. Dafür braucht niemand einen Shell-Zugang zum Server. Das ist die Voraussetzung dafür, dass später weitere Nutzer (Familie, Cloud, ROADMAP Abschnitt 13) ihre Quellen ohne Eingriff des Betreibers verbinden.

## Was im Terminal bleibt

Betriebsdinge des Servers, nicht des Nutzers:

- Verschlüsselungsschlüssel, Datenbank, Tailscale, Backup
- Nutzer anlegen und Registrierungscode
- das Token für Claude (ein Abo für den ganzen Betrieb, siehe docs/KI.md)
- globale Intervalle und Grenzen in `.env` (z. B. `MAIL_FETCH_INTERVAL_SECONDS`, `NEWS_FETCH_INTERVAL_SECONDS`, `UNTIS_*` für Zeiten, `WHOOP_CLIENT_ID` und `WHOOP_CLIENT_SECRET` der Entwickler-App)

Alles andere liegt in der Datenbank.

## Datenmodell

| Tabelle | Inhalt |
|---|---|
| `source_configs` | Nutzer-ID, Art, stabiler Schlüssel (`key`), Anzeigename, Einstellungen als JSON nach festem Schema pro Art, aktiv, erstellt, geändert |
| `source_secrets` | Nutzer-ID, Bezug zur Quelle, Geheimnis verschlüsselt (Stufe 2) mit dem eigenen Zweck `source-secret` im HKDF (siehe docs/VERSCHLUESSELUNG.md). Ein Wert, der für einen anderen Zweck verschlüsselt wurde, lässt sich hier nicht entschlüsseln |
| `source_audit` | Prüfprotokoll: Zeit, Nutzer, Gerät, Art der Änderung, Quellenart und Schlüssel, **nie ein Inhalt** |
| `oauth_states` | einmalige `state`-Werte der WHOOP-Anmeldung (nur der Hash) |

Jede Tabelle trägt die Nutzer-ID, jede Abfrage filtert danach. Nutzer A sieht und ändert nie eine Quelle von Nutzer B (fremde Schlüssel ergeben `404`).

## Geheimnisse sind nur schreibbar

Passwörter lassen sich setzen und ersetzen, **kein Endpunkt gibt sie je zurück, auch nicht teilweise** (keine letzten Zeichen, keine Länge). Die Liste zeigt nur `has_secret` (ja oder nein). Antworten, Fehlermeldungen, Log und Prüfprotokoll enthalten keine Geheimnisse. Verlorene Passwörter setzt man neu.

## Arten und Schemas

Alle Schemas sind streng (Pydantic, `extra="forbid"`): feste Typen, Längen und Wertebereiche, unbekannte Felder führen zu `422`, und es wird nichts gespeichert. Die Prüfung der Adressen verhindert, dass der Server als Sprungbrett ins Heimnetz dient (SECURITY.md).

| Art (`kind`) | Einstellungen | Geheimnis | Einmalig pro Nutzer |
|---|---|---|---|
| `mail_imap` | `host`, `port` (nur 993), `user`, `folders` (1 bis 20, Standard `["INBOX"]`), optional `sort_enabled`, `sort_folder`, `sort_trial_days`, `sort_daily_limit` (docs/MAIL-SORTIEREN.md) | Passwort | nein, ein Eintrag pro Postfach |
| `untis` | `server` (nur `*.webuntis.com`), `school`, `user` | Passwort | ja |
| `rss` | `feeds` (höchstens 50): `key`, `name`, `section`, `url`, `enabled`, `paywall_markers` | keines | ja |
| `whoop` | keine, Anmeldung per OAuth | keines (Tokens separat) | ja |

Regeln für Adressen:

- **Hostnamen** (Mail, Untis, Feeds): gültiger öffentlicher Name mit mindestens zwei Teilen. Abgelehnt werden IP-Adressen (auch öffentliche), Ports im Namen, Pfade und Namen, die nur lokal existieren (`.local`, `.lan`, `.internal`, `.home.arpa`, `.ts.net` und ähnliche).
- **Mail:** Port nur `993` (IMAP über TLS), kein anderer Port.
- **Untis:** nur Namen unter `webuntis.com`.
- **Feeds:** nur `https`, Port nur 443, keine Zugangsdaten in der Adresse, kein Fragment, höchstens 2000 Zeichen.
- **Beim Verbinden** wird der Name zusätzlich aufgelöst: zeigt er auf eine nicht öffentliche Adresse (privat, Loopback, Link-Local usw.), wird nicht verbunden. Das fängt Namen ab, die ins Heimnetz zeigen. Die Host-Firewall aus SECURITY.md bleibt die zweite Sperre.

Höchstens 50 Quellen pro Nutzer. Der Schlüssel (`key`) besteht aus `a-z`, `0-9` und `_`, bis 40 Zeichen, und ist pro Nutzer eindeutig. Er wird Teil des Überwachungsschlüssels (`mail.<key>`).

## Endpunkte

Alle unter `/v1/sources`, **signiert** (siehe docs/SIGNATUR.md). Der Nutzer ergibt sich aus dem Gerät, nie aus der Anfrage. Format im Einzelnen: docs/SIGNATUR.md, Abschnitt "Quellen".

| Methode und Pfad | Zweck |
|---|---|
| `GET /v1/sources` | Liste: Art, Schlüssel, Name, Einstellungen, Status, `has_secret`, letzter erfolgreicher Lauf, letzte Fehlermeldung (ohne Geheimnisse) |
| `POST /v1/sources` | anlegen, optional gleich mit Passwort (`secret`). `409`, wenn der Schlüssel schon existiert, die Art nur einmal erlaubt ist oder 50 Quellen erreicht sind |
| `PATCH /v1/sources/{key}` | Name, Einstellungen oder `active` ändern (mindestens eines). Art und Schlüssel ändern sich nie |
| `PUT /v1/sources/{key}/secret` | Passwort setzen oder ersetzen. Antwort enthält es nicht |
| `DELETE /v1/sources/{key}` | Quelle und Geheimnis löschen. **Standard: bereits gespeicherte Daten bleiben.** Mit `?delete_data=true` werden auch die zugehörigen Rohdaten und abgeleiteten Zeilen gelöscht |
| `POST /v1/sources/{key}/test` | Verbindung testen (siehe unten) |
| `POST /v1/sources/oauth/whoop/start` | liefert die Anmelde-Adresse für WHOOP |

Status in der Liste: `ok`, `error` (letzter Lauf fehlgeschlagen, mit Meldung), `pending` (noch kein Lauf), `inactive`, `needs_secret` (Passwort fehlt), `not_connected` (WHOOP noch nicht angemeldet).

### Verbindung testen

Je Art ein einmaliger Versuch mit den gespeicherten Einstellungen und dem gespeicherten Passwort:

- `mail_imap`: IMAP-Anmeldung und Ordner öffnen (nur lesend, wie im Betrieb)
- `untis`: `authenticate` und `logout`
- `rss`: jeden Feed einmal abrufen
- `whoop`: kein Verbindungstest, die Antwort verweist auf die Anmeldung (`ok` ist `false`). Ob WHOOP verbunden ist, zeigt der Status `not_connected` bzw. `ok`

Zeitlimit 20 Sekunden. Ratenbegrenzung: höchstens 5 Tests pro Minute und Nutzer (danach `429`). Die Antwort ist `{"ok": bool, "message": "<kurzer Text, ohne Geheimnisse und ohne Serverantwort>"}`.

## WHOOP über die App

1. Die App ruft `POST /v1/sources/oauth/whoop/start` und erhält die Anmelde-URL von WHOOP mit einem `state`. Der `state` ist signiert (AES-GCM mit eigenem Zweck `oauth-state`), enthält die Nutzer-ID, ist **10 Minuten gültig und einmal verwendbar** (gespeichert wird nur sein Hash, die Verwendung wird atomar markiert).
2. Die App öffnet die URL im Browser, der Nutzer meldet sich bei WHOOP an und stimmt zu.
3. WHOOP leitet auf `https://<server>/whoop/callback` weiter. Diese Route ist die **einzige ungesignierte öffentliche Route**: nur `GET`, nur die Parameter `code` und `state` (alles andere wird abgelehnt), der `state` muss gültig, unbenutzt und echt sein. Der Server tauscht den Code gegen Tokens, speichert sie verschlüsselt für den Nutzer aus dem `state` und zeigt eine schlichte Seite "Verbunden, zurück zur App". Die Seite zeigt nichts aus der Anfrage.
4. Ein zweiter Aufruf mit demselben `state`, ein abgelaufener, ein veränderter oder ein erfundener `state` wird abgelehnt, ohne zu sagen warum.

Die Redirect-URI in der WHOOP-Entwickler-App und in `WHOOP_REDIRECT_URI` ist `https://<server>/whoop/callback`. Das Gateway muss genau diese Route durchreichen (Allowlist, nur GET).

## Betrieb der Connectoren

Mail, Untis, Nachrichten, WHOOP, Trends und Sensoren laufen über **alle aktiven Nutzer** und deren aktive Quellen aus der Datenbank, nicht mehr über `VANTA_USER_ID`, `config/*.json` und Passwortdateien. Ein Fehler einer Quelle oder eines Nutzers stoppt die anderen nicht. Die Selbstüberwachung läuft pro Nutzer und Quelle; wird eine Quelle ausgeschaltet oder gelöscht, gilt ihre Stille nicht mehr als Fehler (die Zeile bleibt, weil Rohdaten auf sie zeigen können).

Überwachungsschlüssel: `mail.<key>` und Gesamtquelle `mail`, `untis`, `news.<feed>` und `news`, `whoop`.

## Übergang von der Dateikonfiguration

Einmalig und wiederholbar (idempotent: vorhandene Quellen werden übersprungen):

```bash
docker compose --env-file .env -f deploy/docker-compose.yml --profile tools run --rm sources-import \
  python -m server.sources_cli import \
  --mail-config /run/config/mail.json \
  --news-config /run/config/news.json \
  --untis-password-file /run/secrets/untis_password
```

Optional `--user-id <Nutzer-ID>` (Standard `VANTA_USER_ID`). Der Befehl liest `config/mail.json`, `config/news.json`, die Untis-Werte (`UNTIS_SERVER`, `UNTIS_SCHOOL`, `UNTIS_USER`) aus `.env` und die Passwortdateien und legt daraus Quellen für diesen Nutzer an (Passwörter verschlüsselt). Dateien, die der Befehl nicht findet oder nicht lesen kann, werden mit Hinweis übersprungen.

**Danach werden `config/mail.json`, `config/news.json`, die Passwortdateien und die `.env`-Werte `UNTIS_SERVER`, `UNTIS_SCHOOL`, `UNTIS_USER`, `UNTIS_PASSWORD_FILE`, `VANTA_MAIL_CONFIG_PATH` und `VANTA_NEWS_CONFIG_PATH` nicht mehr gelesen.** Sie können gelöscht werden, sobald die Quellen in der App richtig erscheinen. Die Vorlagen `config.example/mail.json` und `config.example/news.json` gibt es nicht mehr. WHOOP-Tokens liegen schon in der Datenbank und gelten weiter.

## Prüfprotokoll

Jede Änderung an Quellen und Geheimnissen wird mit Zeit, Gerät und Art festgehalten: `create`, `update`, `set_secret`, `delete`, `delete_with_data`, `test`, `oauth_start`. Gespeichert werden Art und Schlüssel der Quelle, nie Einstellungen, Passwörter oder Antworten.

## Offen

- Die Einrichtung in der App ist beschrieben in docs/APP.md (Abschnitt "Quellen einrichten", #87).
- Test mit echten Postfächern, dem echten Schülerkonto und der echten WHOOP-API steht aus.
