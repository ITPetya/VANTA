# Push-Mitteilungen über ntfy

Mit dem kostenlosen Apple-Konto gibt es kein Apple Push (ROADMAP, M4). Damit Dringendes trotzdem sofort ankommt, auch bei geschlossener App, betreibt VANTA einen eigenen **ntfy**-Server. Auf dem iPhone läuft dazu die kostenlose App "ntfy" aus dem App Store.

Ohne Einrichtung bleibt alles wie bisher: VANTA zeigt Meldungen als lokale Benachrichtigung, sobald iOS die App aufweckt oder du sie öffnest (docs/WICHTIG.md).

## Was ankommt

Der Text ist immer neutral und fest, nie mit Inhalt:

| Anlass | Text |
|---|---|
| Neue Mail einer Person aus der Wichtig-Liste mit Stufe "sofort melden" | Neue wichtige Mail |
| Kurzfristige Untis-Änderung | Stundenplan geändert |
| Starker Gesundheitsausreißer | Neue Auffälligkeit |
| Testknopf | Testmitteilung |

Kein Betreff, kein Absender, keine Gesundheitswerte, auch nicht im Titel. Ein Tipp auf die Mitteilung öffnet VANTA (`vanta://open`), die Details stehen erst dort.

Stand der Anbindung: Fest verdrahtet ist die Wichtig-Liste (#120). Der Dienst `server/delivery/push.py` (`deliver`) ist für Stundenplanänderungen und Gesundheitsausreißer vorbereitet, deren Auslöser werden separat angeschlossen.

## Budget, Ruhezeiten, Dringendes

- **Push-Budget:** höchstens `PUSH_BUDGET_PER_DAY` Pushes pro Nutzer und lokalem Tag (Start: 3).
- **Ruhezeiten:** zwischen `QUIET_HOURS_START` und `QUIET_HOURS_END` (Start: 22:30 bis 06:30) geht kein Push hinaus.
- **Echte Dringlichkeit** (Parameter `urgent`) und die **Testmitteilung** ignorieren Budget und Ruhezeiten. Dringendes geht mit höchster Priorität hinaus.
- Ein nicht gesendeter Push geht nicht verloren: Die Meldung bleibt in der App, die weiter lokal benachrichtigt (Wichtig-Liste) und im Briefing steht.
- Fehlgeschlagene Zustellungen zählen nicht zum Budget.

Jede Entscheidung steht in der Tabelle `push_deliveries` (Art, Dringlichkeit, Ergebnis `sent`, `failed`, `skipped_budget`, `skipped_quiet`, `not_configured`), ohne Text. Wiederholte Läufe senden nichts doppelt: Ein behandelter Alarm der Wichtig-Liste trägt `pushed_at`. Schlägt die Zustellung fehl, bleibt der Alarm offen und wird beim nächsten Lauf (alle 5 Minuten im Dienst `mail`) erneut versucht, aber nur eine Stunde lang.

Ein Fehler von ntfy (nicht erreichbar, falsches Token) blockiert nichts: Er wird protokolliert, Mailabruf und alles andere laufen weiter.

## Einrichtung auf dem Server

Pfade wie in docs/SERVER-SETUP.md (`/srv/vanta`).

1. Vorlage kopieren und `base-url` auf die Tailscale-Adresse des Servers setzen (`tailscale ip -4`):

   ```
   mkdir -p config/ntfy
   cp config.example/ntfy/server.yml config/ntfy/server.yml
   ```

2. In der `.env` eintragen (die Tokens folgen in Schritt 4):

   ```
   NTFY_BIND_HOST=<Tailscale-Adresse>
   NTFY_PORT=8080
   NTFY_URL=http://ntfy:80
   NTFY_PUBLIC_URL=http://<Tailscale-Adresse>:8080
   ```

   Alternativ einen eigenen Pfad per `tailscale serve` veröffentlichen und dessen Adresse als `NTFY_PUBLIC_URL` und `base-url` verwenden. Der Dienst darf nie auf `0.0.0.0` lauschen und ist nie öffentlich erreichbar.

3. Dienst starten (Profil `push`):

   ```
   docker compose --env-file .env -f deploy/docker-compose.yml --profile push up -d ntfy
   ```

4. Zugang anlegen. Die Befehle fragen nach einem Passwort, das nur du siehst; es kommt nie ins Repository:

   ```
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy user add --role=user vanta-server
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy user add --role=user vanta-app
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy access vanta-server 'vanta-*' write-only
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy access vanta-app 'vanta-*' read-only
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy token add vanta-server
   docker compose -f deploy/docker-compose.yml exec ntfy ntfy token add vanta-app
   ```

   Die zwei Tokens (`tk_...`) in die `.env` eintragen: das des Nutzers `vanta-server` als `NTFY_PUBLISH_TOKEN`, das des Nutzers `vanta-app` als `NTFY_SUBSCRIBE_TOKEN`. Der Server schreibt nur, die App liest nur.

5. Server aktualisieren und neu starten (Migration 0028 legt die Tabellen an):

   ```
   docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
   ```

Ohne `NTFY_URL` und `NTFY_PUBLISH_TOKEN` ist Push aus, alle Läufe vermerken dann `not_configured`.

## Einrichtung auf dem iPhone

1. Die App **ntfy** aus dem App Store installieren (kostenlos).
2. In VANTA unter Einstellungen den Abschnitt "Push (ntfy)" öffnen. Er zeigt Serveradresse, Topic und Token und einen QR-Code mit Serveradresse und Topic. Die Token werden nur auf Wunsch eingeblendet.
3. In der ntfy-App eigenen Server eintragen (Einstellungen, "Default server" bzw. beim Abonnieren "Use another server"), das Topic abonnieren und die Zugangsdaten eintragen. Je nach Version der ntfy-App ist das ein Token oder Benutzername und Passwort des Nutzers `vanta-app`; der Stand der iOS-App ist bei der Einrichtung zu prüfen.
4. In VANTA "Testmitteilung senden". Es kommt "Testmitteilung" an, auch bei geschlossener App.

Das Topic ist ein zufälliger Name (`vanta-` plus 32 Zeichen) pro Nutzer. Er steht nur in der Datenbank und wird nur dem signierten Gerät des Nutzers gezeigt.

## Was über ntfy.sh läuft, ehrlich beschrieben

iOS erlaubt Hintergrundzustellung nur über Apples Push-Dienst, und den kann nur der Betreiber der ntfy-App (ntfy.sh) ansprechen. Deshalb steht in der Vorlage `upstream-base-url: https://ntfy.sh`. Das heißt:

- Dein Server meldet ntfy.sh nur einen **inhaltslosen Anstoß** (eine Nachrichten-ID, kein Titel, kein Text). ntfy.sh gibt den Anstoß an Apple weiter, die ntfy-App wacht auf und **holt den Inhalt von deinem eigenen Server**.
- Titel und Text liegen nie bei ntfy.sh oder Apple, und sie sind ohnehin neutral.
- ntfy.sh und Apple sehen trotzdem, **dass** und **wann** eine Mitteilung kam. Welche Daten der Anstoß genau enthält, hängt von der ntfy-Version ab; bitte bei Updates die ntfy-Dokumentation zu `upstream-base-url` lesen.
- Wer diesen Hinweis nicht will, lässt `upstream-base-url` weg. Dann kommen Mitteilungen auf dem iPhone nur noch verzögert, wenn iOS die ntfy-App aufweckt.

## Sicherheit

- Zugriff nur mit Token (`auth-default-access: deny-all`), Dienst nur im Tailnet.
- Der Server nutzt ein Token nur zum Schreiben, die App eines nur zum Lesen. Das lesende Token gilt für alle Topics `vanta-*`; bei einem einzigen Nutzer ist das unkritisch, bei mehreren Nutzern pro Nutzer eigene Zugänge mit Zugriff nur auf das eigene Topic anlegen.
- Der Endpunkt `/v1/push` ist signiert, hat ein festes Schema und zeigt nie das Schreib-Token. `POST /v1/push/test` ist auf eine Mitteilung pro 30 Sekunden begrenzt.
- Gesundheitswerte (Stufe 3) stehen nie in einem Push-Text.
