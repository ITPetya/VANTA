# Nachrichten (RSS)

Der Server holt Nachrichten aus RSS- und Atom-Feeds. Sie sind die Grundlage für das Interessenprofil und die Briefings (ROADMAP, Meilenstein M2). Erste Quelle ist die FAZ. Die Feeds richtet jeder Nutzer selbst in der App ein.

## Was gespeichert wird

Nur, was der Feed selbst liefert: Titel, Anreißer, Link, Veröffentlichungszeit, Quelle, Rubrik und ein Kennzeichen für Bezahlinhalte. Der Server ruft **nie** die Artikelseite ab, meldet sich nie mit dem Abo an und umgeht keine Bezahlschranke. Der Nutzer liest den Artikel im Leser der App: freie Artikel im Lesemodus, Bezahlartikel im eingebetteten Browser, in dem er sich selbst mit seinem Abo anmeldet. Der Text bleibt auf dem Gerät. Stufe 1 (SECURITY.md): nicht verschlüsselt, darf an externe APIs gehen.

Das Bezahl-Kennzeichen setzt der Server nur, wenn eine Kategorie des Eintrags oder der Anfang des Titels zu einem der `paywall_markers` des Feeds passt. Stand der Prüfung der FAZ-Feeds (30.11.2026): sie enthalten keine solche Kennzeichnung, das Kennzeichen bleibt dort also `false`. Der Titel-Anfang `FAZ+` bzw. `F+` ist als mögliche Markierung vorgesehen und wird erst wirksam, wenn die FAZ sie tatsächlich in die Feeds schreibt.

## Feed-Liste

Der Nutzer pflegt seine Feeds **in der App** (Quelle der Art `rss`, einmal pro Nutzer, Endpunkte: docs/QUELLEN.md). Die Einstellungen enthalten die Liste `feeds`, höchstens 50, pro Feed:

| Feld | Bedeutung |
|---|---|
| `key` | stabiler Name, nur `a-z`, `0-9`, `_`, bis 40 Zeichen, in der Liste eindeutig. Wird zum Überwachungsschlüssel `news.<key>` |
| `name` | Quelle, wie sie in der App steht (z. B. `FAZ`) |
| `section` | Rubrik (optional) |
| `url` | Feed-Adresse: nur `https`, Port 443, öffentlicher Hostname (keine IP-Adresse, keine lokale oder private Adresse), keine Zugangsdaten in der Adresse, kein Fragment |
| `enabled` | `false` schaltet den Feed ab (Standard `true`) |
| `paywall_markers` | Kategorien oder Titel-Anfänge, die einen Bezahlinhalt kennzeichnen (Standard leer, höchstens 20) |

Weitere Feeds ergänzt man in der App, ohne Codeänderung. "Verbindung testen" ruft jeden Feed einmal ab. Beispiele für öffentliche Feeds der FAZ (Aktuell, Politik, Wirtschaft, Technik und Motor, Wissen) standen in der früheren Vorlage `config.example/news.json`; diese Vorlage gibt es nicht mehr. Wer von der Datei `config/news.json` kommt, übernimmt sie einmalig mit `python -m server.sources_cli import` (docs/QUELLEN.md), danach wird sie nicht mehr gelesen.

## Teilen aus anderen Apps (#128)

**Entscheidung:** Umgesetzt ist die Alternative aus dem Issue, eine Kurzbefehle-Aktion "An VANTA senden" per App Intent (`app/VANTA/SharedLinks.swift`). Eine Share Extension braucht mit dem kostenlosen Apple-Konto eine zusätzliche App-ID (Grenze 10 neue App-IDs pro Woche) und muss vom Signierwerkzeug unterstützt werden. Ob xtool Erweiterungen mit dem kostenlosen Konto signiert, konnte in der Umgebung dieses Auftrags nicht geprüft werden (kein Mac, kein Gerät, kein Signieren). Der App Intent läuft im Prozess der App, nutzt denselben Schlüssel und dieselbe Signatur wie die App und braucht keine neue App-ID und keine App Group. Wer eine Erweiterung testen will, kann das später nachrüsten; der Server-Endpunkt bleibt derselbe.

**Einrichtung (einmalig, auf dem iPhone):** Kurzbefehle-App, neuer Kurzbefehl, Aktion "An VANTA senden" hinzufügen, Link als Eingabe des Kurzbefehls verwenden, in den Einstellungen des Kurzbefehls "Im Teilen-Menü anzeigen" einschalten (Eingabe: URLs, Safari-Webseiten). Danach erscheint der Kurzbefehl im Teilen-Menü von Safari und anderen Apps.

**Ablauf:**

1. Die App prüft den Link (nur `https`, ohne Zugangsdaten, Port 443 oder keiner, höchstens 2000 Zeichen) und legt ihn mit einer eigenen ID zuerst auf dem Gerät ab. Danach geht er signiert an `POST /v1/news/shared`. Ohne Verbindung bleibt er liegen und wird beim nächsten Abruf der Nachrichten oder der Liste "Geteilt" nachgeliefert, die ID macht eine Wiederholung folgenlos.
2. Der Server speichert die Anfrage unverändert (verschlüsselt, Stufe 2) und stellt einen Job ein. Der Job legt den Artikel an (Quelle ist der Hostname, Titel wie geliefert, sonst der Hostname) oder verknüpft einen vorhandenen mit demselben normalisierten Link (Tracking-Parameter und Fragment zählen nicht), und schreibt das Ereignis `forwarded`.
3. Die Einordnung erfolgt im nächsten Stapel wie bei jedem Artikel (Titel als Grundlage, die Seite selbst wird nicht abgerufen). Das Ereignis `forwarded` ist das stärkste Nachrichtensignal im Interessenprofil (+1,5, docs/INTERESSEN.md). Geteilte Artikel werden von der Aufbewahrung nicht gelöscht.
4. Die Quelle `app_shared` meldet ihren letzten Lauf an die Selbstüberwachung.

Die App zeigt die Liste im Menü unter "Geteilt" (`GET /v1/news/shared`).

## Einstellungen (`.env`)

Hier stehen nur globale Werte (alle Nutzer):

- `NEWS_FETCH_INTERVAL_SECONDS`: Abstand zwischen zwei Abrufen, 600 bis 3600, Standard 1800.
- `NEWS_RETENTION_DAYS`: Aufbewahrung in Tagen, Standard 30.

Der Dienst `news` läuft mit dem übrigen Stack und durchläuft alle Nutzer mit aktiver Nachrichtenquelle. Einzelner Abruf von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm news python -m server.ingest.news_cli sync`.

## Ablauf und Eigenschaften

1. Pro Feed ein höflicher Abruf (nur nach Auflösung des Namens auf öffentliche Adressen, Weiterleitungen, höchstens 5, nur zu Zielen, die dieselben Adressregeln erfüllen): eigener User-Agent, `If-None-Match` und `If-Modified-Since` aus der letzten Antwort (Antwort 304 gilt als erfolgreicher Lauf), Zeitlimit, höchstens 5 MiB, Dokumente mit DOCTYPE oder ENTITY werden abgelehnt.
2. Jeder Eintrag wird unverändert als Rohdatum gespeichert, mit einem Job in der Warteschlange. Identität ist der normalisierte Link (ohne Tracking-Parameter und Fragment, ohne Groß- und Kleinschreibung beim Host), ohne Link die GUID. Ein wiederholter Abruf und derselbe Artikel in zwei Feeds erzeugen genau einen Artikel (die Rubrik des zuerst abgerufenen Feeds gilt).
3. Der Job macht daraus eine Zeile in `news_articles` (Markup entfernt, Längen begrenzt). Hat der Feed keine Zeit, gilt die Abrufzeit. Nur http- und https-Links werden angenommen.
4. Jeder Feed meldet pro Nutzer seinen letzten erfolgreichen Lauf unter `news.<key>` an die Selbstüberwachung, die Gesamtquelle `news` ist in Ordnung, solange mindestens ein Feed läuft. Ein kaputter Feed (Netzwerkfehler, Status, kein XML) wird mit dem Fehlertext gemeldet und hält die anderen nicht auf. ETag und Last-Modified werden erst gespeichert, nachdem die Einträge gespeichert sind.
5. Aufbewahrung: Artikel, die älter als `NEWS_RETENTION_DAYS` sind und weder geöffnet noch ausgeblendet wurden, werden nach jedem Lauf gelöscht. Artikel mit Interaktion bleiben (Grundlage des Interessenprofils). Rohdaten bleiben, deshalb entsteht ein gelöschter Artikel nicht neu, solange er im Feed steht. Einträge, die schon beim Abruf älter als die Aufbewahrung sind, werden übersprungen.

## App

Der Reiter "Nachrichten" zeigt `GET /v1/news`. Antippen öffnet den Leser (Lesemodus für freie Artikel mit Text und Bildern der Seite, ohne deren Skripte; Bezahlartikel im eingebetteten Browser mit eigenem, dauerhaftem Cookie-Speicher, Anmeldung einmalig) und meldet `opened`. Beim Schließen meldet der Leser `read` mit Zeit im Vordergrund, Scrolltiefe, Ende erreicht und Wortzahl (nie Text), die Leiste bietet "Später lesen" (`saved`) und Teilen (`shared`). Auswertung: docs/INTERESSEN.md. Wischen blendet aus und meldet `dismissed`, Wischen blendet aus und meldet `dismissed`, Sichtbarwerden meldet `shown`. Die Ereignisse liegen zuerst in der App und werden nachgeliefert, bis der Server sie bestätigt (wie das Feedback). Format: docs/SIGNATUR.md, Abschnitt "Nachrichten".

## Offen

- Eine echte Teilen-Erweiterung (Share Extension) gibt es nicht, siehe Abschnitt "Teilen aus anderen Apps".
- Ausgeblendete Artikel bleiben als Signal für das Profil erhalten, eine spätere Frist dafür ist noch nicht festgelegt.
