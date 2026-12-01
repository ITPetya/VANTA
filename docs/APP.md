# Aufbau der App

Die App ist ein ruhiger Assistent, keine Werteliste. Technische Werte stehen nicht mehr auf der Startseite.

## Kopfzeile

- **Mitte:** Schriftzug VANTA.
- **Oben links:** Menü (drei Striche), öffnet das Seitenmenü.
- **Oben rechts: Status-Kapsel** (Text "Status" und ein Ring im Stil des PR-Status auf GitHub, Datei `StatusCapsule.swift`). Der Ring hat ein Segment pro Dienst oder Quelle, die der Server meldet (`GET /v1/status`):
  - alles in Ordnung: Ring grün, grüner Haken,
  - einzelne Dienste ausgefallen: ausgefallene Segmente orange, oranges Ausrufezeichen,
  - Server nicht erreichbar, nicht verbunden oder alle Dienste ausgefallen: Ring rot, rotes Ausrufezeichen,
  - während der Prüfung: grau und dezent pulsierend (bei "Bewegung reduzieren" ohne Animation).
  - VoiceOver liest z. B. "Status: 2 von 9 Diensten gestört".
- **Antippen** öffnet ein Popover an der Kapsel (`.popover` mit `.presentationCompactAdaptation(.popover)`, auf dem iPhone kein Sheet) mit Serverzustand, letztem Sync, jedem Dienst (Name, Zustand, letzter Erfolg) und dem letzten Backup. Tippen daneben schließt es. Die genaue Fehlermeldung einer Quelle steht unter "Quellen" (Menü), weil `GET /v1/status` nur online/offline und den letzten Erfolg liefert.

## Seitenmenü

Fährt von links herein (80 % der Breite), der Rest ist abgedunkelt. Öffnen: Menü-Knopf oder Wischen vom linken Rand. Schließen: Tippen auf den abgedunkelten Bereich, Wischen nach links oder Wahl eines Eintrags. Das Menü folgt dem Finger und ist immer animiert (`SideMenu.swift`). Der Wechsel zwischen Menüeinträgen blendet weich über. Karten im Newsfeed, die zu Briefing, Erkenntnissen oder Terminen führen, öffnen die Seite per Navigation (mit Zurück-Knopf). Als gelesen (abgeblendet) gilt eine Karte erst, wenn sie geöffnet wurde, nicht schon beim Vorbeiscrollen.

Ab iOS 26 legt die Toolbar jeden Knopf auf eine eigene Glas-Kapsel. Für die Status-Kapsel ist dieser Hintergrund abgeschaltet (`sharedBackgroundVisibility(.hidden)`), sie zeichnet ihre eigene Glas-Kapsel. Der Ring sitzt konzentrisch im rechten Rund: gleicher Abstand nach oben, unten und rechts.

| Kategorie | Einträge |
|---|---|
| Überblick | Newsfeed (Startseite), Briefing |
| Gesundheit | Werte und Trends, Erkenntnisse, Labor |
| Alltag | Termine und Stundenplan, Mails mit Handlung, Aussortiert, Wichtige Personen (docs/WICHTIG.md) |
| Wissen | Nachrichten, Interessen |
| Verbindungen | Quellen |

Unten, immer sichtbar: Einstellungen, Hilfe, GitHub (öffnet das Repository im Browser) und die Version. Unter **Einstellungen** stehen die technischen Werte: Serveradresse, Gerät registrieren, letzter Sync, ausstehende Uploads, Verlaufsimport aus Health, Feedback-Verlauf und Benachrichtigungen. Das Briefing liegt nicht mehr als Startseite am Morgen: Es steht als oberste Karte im Newsfeed.

## Startseite "Newsfeed"

Karten aus `GET /v1/feed` (`FeedManager`, `FeedView.swift`), vom Server ausgewählt und sortiert: Briefing, Erkenntnisse, Heute, Mails mit Handlung, Relevantes aus der Welt.

- Jede Karte: Art, Titel, kurzer Text, Zeit. Antippen öffnet **immer** die Detailansicht (`FeedDetailView.swift`) per Navigation mit Zurück-Knopf, nur die Briefing-Karte öffnet wie bisher das Briefing.
- Detailansicht: baut sich aus `GET /v1/feed/cards/{id}` auf. Kopf mit Titel und Zeit, die Felder als Liste, darunter der Text (`body`), bei Artikeln der Knopf "Artikel öffnen", "Warum sehe ich das?" und Daumen hoch oder runter. Beim Öffnen geht das Ereignis `opened` raus (die Karte gilt als gelesen). Lässt sich die Detailansicht nicht laden, steht der Kartentext mit Hinweis und "Erneut versuchen" da.
- "Warum sehe ich das?" klappt die Begründung des Servers auf.
- Wischen nach links blendet die Karte aus (`dismissed`), Daumen hoch oder runter meldet `useful` bzw. `not_useful` (der Zustand kommt aus `feedback` des Servers und bleibt nach dem Neustart erhalten; eine eigene Bewertung, die der Server noch nicht zurückmeldet, hat Vorrang, bis er sie bestätigt; erneutes Tippen auf die gezeigte Bewertung tut nichts), sichtbar gewordene Karten melden `seen`.
- Reaktionen werden lokal gepuffert (SwiftData, `FeedEventRecord`) und erst gelöscht, wenn der Server ihre IDs bestätigt hat (`POST /v1/feed/events`). Ältere Reaktionen gehen vor dem nächsten Abruf raus, eine ausgeblendete Karte kommt also nicht zurück.
- Ziehen zum Aktualisieren, Ladezustand, freundliche leere Ansicht, Fehlerzustand mit Verweis auf die Status-Kapsel. Fällt eine Quelle des Servers aus (`unavailable`), steht ein Hinweis darüber, damit "nichts da" nicht mit "ausgefallen" verwechselt wird.

## Aussortieren (Mail)

Gegenstück zu docs/MAIL-SORTIEREN.md (Dateien `MailSortManager.swift`, `MailSortViews.swift`, `MailSortModels.swift`). Die App hält nichts davon lokal, der Server hat alles.

- **Quellen > Mail-Konto:** Abschnitt "Aussortieren" mit dem Schalter "Werbung aussortieren" (Standard aus), einem kurzen Hinweis (nur Verschieben in den Ordner "VANTA/Aussortiert", nie Löschen) und dem Probemodus mit Restdauer ("noch 5 Tage", Start per `GET /v1/mail-sort/trials`, Länge aus `sort_trial_days`). **Einschalten fragt Face ID oder den Code**, Ausschalten nicht. Die übrigen Einstellungen des Kontos bleiben beim Schalten und beim Ändern des Kontos erhalten.
- **Fragen:** im Briefing (Abschnitt "Aussortieren?") und als Karte oben im Newsfeed. Pro Mail Absender, Betreff, Kurzfassung und die Knöpfe "Aussortieren" und "Behalten", über das Menü (drei Punkte) "Absender immer aussortieren" und "Absender nie aussortieren". Die Fragen kommen live von `GET /v1/mail-sort/questions`; eine beantwortete verschwindet animiert, bei `pending` steht ein Hinweis, dass der nächste Lauf des Servers die Mail verschiebt. Antwortet ein anderes Gerät zuerst (409), wird die Liste neu geladen.
- **Seite "Aussortiert"** (Menü, Alltag): oben die Zähler "Heute" und "Diese Woche" (aus der Liste berechnet, zurückgeholte Mails zählen nicht), darunter die letzten 30 Tage mit Absender, Betreff, Grund (automatisch mit Sicherheit oder auf Antwort) und Datum. "Zurück in den Posteingang" als Knopf oder durch Wischen nach links. Ist der Mailserver gerade nicht erreichbar, steht "Kommt beim nächsten Lauf zurück".
- **Regeln ansehen** (unten auf der Seite "Aussortiert"): die gelernten Regeln, getrennt nach "Immer aussortieren" und "Nie aussortieren", Löschen durch Wischen.
- **Älteren Posteingang aufräumen** (Quellen > Mail-Konto, Abschnitt direkt unter "Aussortieren"): Zeitraum wählen (3 Monate bis 3 Jahre, Startwert 1 Jahr), "Älteren Posteingang aufräumen" mit Rückfrage starten. Der Server liest im Hintergrund in Etappen; die App zeigt Phase und Fortschritt (gelesen von gesamt, wartende Mails, zu verschiebende, verschobene), aktualisiert sich alle 20 Sekunden und hat "Abbrechen". Das Ergebnis erscheint als Liste von Gruppen nach Absender-Domain ("Shop X: 84 Mails, Sicherheit 96 Prozent") mit "Alle aussortieren", "Behalten" und "Einzeln ansehen" (Wischen pro Mail); ein Menü setzt dazu die Regel "Domain immer" bzw. "nie". Erst die Antwort lässt den Server verschieben (in Etappen, Hinweis `pending`); zurückholen geht unter "Aussortiert". Der Abschnitt ist nur bedienbar, wenn "Werbung aussortieren" für das Konto eingeschaltet ist. Schnittstelle: docs/MAIL-SORTIEREN.md. Nicht auf einem Mac gebaut.

## Gestaltung

Systemschrift, Hell- und Dunkelmodus über Systemfarben, Dynamic Type (nur Systemschriftgrößen), VoiceOver-Beschriftungen für Menü, Kapsel, Ring und Karten. Bestehende Ansichten (Briefing, Erkenntnisse, Labor, Kalender, Nachrichten, Interessen, Quellen) sind unverändert im neuen Menü eingehängt.

**Offen:** nicht auf einem Mac gebaut und nicht auf dem Gerät getestet (Build über GitHub Actions). Aussehen von Kapsel und Popover in der Navigationsleiste ist ungeprüft.

# App bauen und über SideStore installieren

Die App ist ein SwiftUI-Projekt in `app/`. Das Xcode-Projekt wird mit XcodeGen aus `app/project.yml` erzeugt und nicht eingecheckt.

## Lokale Konfiguration

```bash
cp app/Config/VANTA.local.xcconfig.example app/Config/VANTA.local.xcconfig
```

Dort Bundle-ID und Team-ID eintragen. Die Datei ist von Git ignoriert. Ohne sie gelten Platzhalterwerte.

Die Serveradresse steht nicht im Code: Sie wird in der App unter "Einstellungen" eingetragen.

## Build über GitHub Actions

1. Der Workflow liegt in `.github/workflows/app-build.yml` und läuft bei Änderungen in `app/` sowie manuell ("Run workflow").
2. Im Reiter "Actions" den Workflow "App Build" starten (oder auf Änderungen in `app/` warten).
3. Nach dem Lauf das Artefakt `VANTA-ipa` herunterladen und entpacken. Es enthält die unsignierte `VANTA.ipa`.

## Installation und Updates über SideStore

Der PC wird nur einmal gebraucht, für die Einrichtung von SideStore selbst. Danach läuft alles auf dem iPhone.

### Einmalig

1. SideStore auf dem iPhone einrichten (siehe Dokumentation von SideStore).
2. In SideStore unter "Sources" auf "+" tippen und diese Adresse hinzufügen:
   `https://github.com/ITPetya/VANTA/releases/latest/download/source.json`
3. VANTA erscheint in der Quelle. Dort auf "Free" bzw. "Install" tippen.

### Updates

Bei jedem Merge auf `main`, der `app/` betrifft, baut GitHub die App, erhöht die Build-Nummer und veröffentlicht ein Release mit `VANTA.ipa` und `source.json`. SideStore zeigt danach bei VANTA ein Update an, ein Tippen genügt.

SideStore erneuert außerdem die Signatur automatisch im Hintergrund, bevor sie nach sieben Tagen abläuft.

### Hinweise

- Die Adresse `releases/latest/download/...` zeigt immer auf das neueste Release. Spätere Releases für andere Teile von VANTA (z. B. Server) müssen deshalb mit `--latest=false` erstellt werden, sonst findet SideStore die Quelle nicht mehr.
- Die .ipa ist öffentlich herunterladbar. Das ist unkritisch, da sie keine Zugangsdaten enthält. Die Serveradresse wird erst in der App eingetragen.
- Alternativ lässt sich eine .ipa weiterhin manuell installieren: Artefakt `VANTA-ipa` aus dem Workflow-Lauf herunterladen, entpacken und in SideStore über "+" auswählen.

## HealthKit und Entitlements

Die App liest Schlaf (alle Phasen), Herzfrequenz, HRV, Ruhepuls, Gewicht, Blutzucker, Körperfett, fettfreie Masse, BMI, Atemfrequenz, Blutsauerstoff, Workouts sowie Schritte und aktive Energie (als Tagessummen von HealthKit, Überschneidungen zwischen Quellen bereinigt) aus HealthKit und sendet pro Wert die Quelle (HKSource) mit (nur Lesezugriff, es wird nichts geschrieben). HealthKit ist selbst der Zwischenspeicher: Die App liest Stapel (500) ab dem gespeicherten Lesestand (Anchor), lädt sie signiert hoch und setzt den Lesestand erst nach Bestätigung durch den Server weiter. Ist der Server nicht erreichbar, wird nichts gelesen. Die Upload-ID ist die HealthKit-UUID, Wiederholungen sind folgenlos. Löschungen (deletedObjects) werden lokal vorgemerkt, bis der Server einen Endpunkt dafür hat.

## Registrierung

Das iPhone erreicht nur den Tailscale-Listener (`api_public`), nicht die interne API auf `127.0.0.1`. Deshalb wird die Registrierung dort nur für die Dauer der Registrierung freigeschaltet. Geschützt ist sie durch den Einmalcode.

Auf dem Server:

```bash
cd /srv/vanta
# 1. Registrierung freischalten
sed -i 's/^VANTA_ALLOW_REGISTRATION=.*/VANTA_ALLOW_REGISTRATION=true/' .env
grep -q '^VANTA_ALLOW_REGISTRATION=' .env || echo 'VANTA_ALLOW_REGISTRATION=true' >> .env
docker compose --env-file .env -f deploy/docker-compose.yml up -d api_public

# Nur beim allerersten Mal: Nutzer anlegen (gibt id=1 aus)
docker compose --env-file .env -f deploy/docker-compose.yml exec api python -m server.api.devices_cli create-user "Dein Name"

# 2. Einmalcode erzeugen (10 Minuten gültig)
docker compose --env-file .env -f deploy/docker-compose.yml exec api python -m server.api.devices_cli create-code
```

In der App:

3. In den Einstellungen die Serveradresse eintragen: `http://<tailscale-name>:8443` (nur Schema, Host und Port, ohne Pfad).
4. Unter "Gerät registrieren" den Code eingeben. Der Schlüssel entsteht in der Secure Enclave, nur der öffentliche Teil geht an den Server.

Danach auf dem Server die Registrierung wieder schließen:

```bash
sed -i 's/^VANTA_ALLOW_REGISTRATION=.*/VANTA_ALLOW_REGISTRATION=false/' .env
docker compose --env-file .env -f deploy/docker-compose.yml up -d api_public
docker compose --env-file .env -f deploy/docker-compose.yml exec api python -m server.api.devices_cli list
```

`list` zeigt das neue Gerät.

Danach laufen alle Anfragen signiert über `/v1/...` (Format: docs/SIGNATUR.md). Die Secure Enclave gibt es nicht im Simulator.

Die App ist für einen kostenlosen Apple-Account (Personal Team, Signatur über SideStore) ausgelegt. Datei: `app/VANTA/VANTA.entitlements`.

| Entitlement | Zweck | Kostenloser Account |
|---|---|---|
| `com.apple.developer.healthkit` | HealthKit lesen | verfügbar |
| `com.apple.developer.healthkit.background-delivery` | Hintergrundzustellung neuer Werte | **ungetestet**, siehe unten |

Nicht verwendet (erfordern bezahlten Account): Push Notifications, Family Controls, App Groups, iCloud, Associated Domains.

Nutzungstext: `NSHealthShareUsageDescription` (in `project.yml`). Es ist keine Hintergrundmodus-Angabe (`UIBackgroundModes`) nötig.

### Offener Test über SideStore

Ob HealthKit und besonders die Hintergrundzustellung mit der SideStore-Signatur funktionieren, ist der Zweck dieses Schritts und wurde noch nicht auf einem Gerät geprüft (Build nur über GitHub Actions). Falls die Installation wegen des Eintrags `healthkit.background-delivery` scheitert, diesen Eintrag aus der Entitlements-Datei entfernen. Die App läuft dann weiter, Werte kommen aber nur bei geöffneter App an (die Statusanzeige zeigt dann einen Fehler bei der Hintergrundzustellung).

Hinweis: iOS verrät nicht, ob ein Lesezugriff abgelehnt wurde. Die App erkennt nur "noch nicht angefragt". Bei dauerhaft leeren Werten Zugriff unter Einstellungen > Gesundheit > Datenzugriff prüfen.

## Quellen einrichten

Unter "Quellen einrichten" (Seitenmenü, Kategorie "Verbindungen") richtet der Nutzer alle Datenquellen selbst ein. Die App nutzt dafür die signierten Endpunkte `/v1/sources` (docs/QUELLEN.md).

- **Übersicht:** jede Serverquelle mit Art, Name, Status (verbunden, Fehler, deaktiviert, Passwort fehlt, nicht angemeldet), letztem erfolgreichem Abruf und der Fehlermeldung des Servers. Darunter die Quellen der App selbst (Apple Health, Kalender) mit Berechtigungsstatus und einem Knopf zu den iOS-Einstellungen. Ziehen zum Aktualisieren.
- **Mail (IMAP):** Vorlagen für IONOS, Gmail, iCloud und Outlook (Host vorbelegt), Benutzer, Passwort, Ordner (durch Komma getrennt). Bei Gmail und iCloud steht der Hinweis auf das App-Passwort mit Link zur Anleitung des Anbieters.
- **Untis:** die WebUntis-Adresse aus dem Browser einfügen, die App liest Server (`*.webuntis.com`) und Schule aus `?school=...` (auch hinter dem `#`). Dazu Benutzer und Passwort.
- **Nachrichten:** Feeds der FAZ (Aktuell, Politik, Wirtschaft, Technik und Motor, Wissen) an- und abwählen, eigene Feed-Adressen (nur https) hinzufügen und per Wischen entfernen. Die Adressen der Vorschläge prüft "Speichern und testen" beim ersten Mal.
- **WHOOP:** "Mit WHOOP verbinden" holt die Anmelde-Adresse vom Server und öffnet sie im Browser. Die Seite des Servers nach der Anmeldung führt nicht in die App zurück, deshalb aktualisiert die App den Status, sobald sie wieder im Vordergrund ist.

### Testen vor dem Speichern

Der Server testet nur gespeicherte Quellen. Die App legt eine neue Quelle deshalb zuerst **deaktiviert** an, testet sie und schaltet sie nur bei Erfolg ein. Schlägt der Test fehl, wird die Quelle wieder gelöscht (es wurde noch nichts abgerufen) und die Meldung steht im Formular. Mit dem Schalter "Auch bei fehlgeschlagenem Test speichern" bleibt sie trotzdem bestehen und wird aktiviert (z. B. wenn der Anbieter nur kurz nicht erreichbar ist). Beim Ändern einer bestehenden Quelle wird zuerst gespeichert und dann getestet, das Ergebnis steht sofort im Formular. Der Server erlaubt 5 Tests pro Minute.

### Passwörter

- Passwortfelder zeigen nie einen gespeicherten Wert. Die Detailansicht zeigt nur "gesetzt" oder "nicht gesetzt", ein neues Passwort ersetzt das alte.
- Die App speichert **keine** Passwörter, auch nicht im Schlüsselbund. Das Passwort steht nur im Eingabefeld, geht einmal signiert an den Server und wird danach aus dem Feld gelöscht. Es gibt dafür keine Autofill-Zuordnung.
- Vor dem Speichern und Ersetzen von Zugangsdaten sowie vor dem Löschen einer Quelle fragt die App Face ID oder den Gerätecode ab (`LocalAuthentication`, kein Entitlement, nur `NSFaceIDUsageDescription` in `project.yml`). Ist auf dem Gerät kein Code eingerichtet, werden Zugangsdaten nicht geändert.

### Ändern, Deaktivieren, Löschen

Ändern (Name, Server, Benutzer, Ordner, neues Passwort), Deaktivieren (Schalter "Aktiv") und Löschen. Beim Löschen fragt die App, ob die bisherigen Daten bleiben ("Löschen, bisherige Daten behalten", Standard des Servers) oder mit entfernt werden (`delete_data=true`). Das Passwort wird in jedem Fall gelöscht.

### Offen

Nicht auf einem Mac gebaut und nicht auf dem Gerät getestet (Build über GitHub Actions). Die Feed-Adressen der FAZ-Vorschläge, die Anmeldung bei WHOOP und die Abfrage mit Face ID sind nicht mit echten Konten geprüft.

## Nachrichten

Unter "Nachrichten" (Seitenmenü, Kategorie "Wissen") zeigt die App die Nachrichtenliste des Servers (`GET /v1/news`, neueste zuerst): Quelle, Rubrik, Überschrift, Anreißer, bei Bezahlinhalten die Markierung "Abo". Antippen öffnet den Link (Safari, oder die FAZ-App, wenn sie Links der Seite übernimmt und das Abo dort angemeldet ist) und meldet `opened`. Wischen nach links blendet den Artikel aus und meldet `dismissed`. Sichtbar gewordene Artikel melden `shown`. Die Ereignisse werden lokal gepuffert (SwiftData) und erst gelöscht, wenn der Server ihre IDs bestätigt hat, ein Verbindungsabbruch verliert also nichts. Details und Format: [NEWS.md](NEWS.md), [SIGNATUR.md](SIGNATUR.md).

## Erkenntnisse und Benachrichtigung

Die App zeigt die Erkenntnisse des Servers (`GET /v1/insights`) unter "Erkenntnisse" (Seitenmenü, Kategorie "Gesundheit"): neueste zuerst, mit Schweregrad (Hinweis, deutlich, stark) und dem Begründungstext vom Server. Sensor-Meldungen (fehlende Gesundheitsdaten) stehen getrennt von Trends. Antippen markiert eine Erkenntnis als gesehen (`POST /v1/insights/seen`). Schlägt das fehl, erscheint sie beim nächsten Abruf wieder als neu, nichts geht verloren.

### Wann die App abruft

- beim Öffnen der App und beim Zurückkehren in den Vordergrund,
- per `BGAppRefreshTask` (Kennung `vanta.insights.refresh`). Dafür stehen `BGTaskSchedulerPermittedIdentifiers` und der Hintergrundmodus `fetch` in der Info.plist. XcodeGen erzeugt sie aus `app/project.yml` (`Config/Info.generated.plist`, nicht eingecheckt). Beides braucht kein bezahltes Konto und kein neues Entitlement.

Der Hintergrundlauf holt nur Erkenntnisse und lädt, falls das Gerät entsperrt ist, ausstehende Gesundheitswerte hoch (bei gesperrtem Gerät sind HealthKit-Daten nicht lesbar, der Abruf vom Server geht trotzdem).

**Ehrlicher Hinweis:** Es gibt keinen Apple Push. Meldungen kommen nur, wenn iOS die App im Hintergrund aufweckt oder du sie öffnest. Wann und wie oft das passiert, bestimmt iOS (je nach Nutzung, Akku, Energiesparmodus), der Zeitpunkt in der App ist nur der früheste. Der Hinweis steht auch in der App.

### Lokale Benachrichtigung

- Nur für neue Erkenntnisse ab dem eingestellten Schweregrad (Standard: deutlich, einstellbar bis "nie").
- Inhalt neutral: "Neue Erkenntnis in VANTA". Details erst in der App.
- Pro Abruf höchstens eine Meldung. Jede Erkenntnis wird nur einmal gemeldet (gemerkte IDs), ältere als 7 Tage werden nicht mehr gemeldet.
- Bei geöffneter App gibt es keine Meldung (die Liste ist sichtbar). In der Ruhezeit oder ohne Berechtigung wird beim nächsten Lauf erneut versucht.
- Feedback (zugestellt, geöffnet, weggewischt) läuft über den vorhandenen Mechanismus, die Benachrichtigungs-ID beginnt mit `insight-`.

Prüfung im CI-Build: Die Entitlements bleiben unverändert (nur HealthKit). Die Prüfung in `app-build.yml` auf neue, bezahlpflichtige Entitlements konnte nicht ergänzt werden (Änderungen an Workflows sind für den Bot nicht erlaubt). Ungetestet: Build und Lauf auf dem Gerät.
