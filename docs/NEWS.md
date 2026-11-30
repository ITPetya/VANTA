# Nachrichten (RSS)

Der Server holt Nachrichten aus RSS- und Atom-Feeds. Sie sind die Grundlage für das Interessenprofil und die Briefings (ROADMAP, Meilenstein M2). Erste Quelle ist die FAZ.

## Was gespeichert wird

Nur, was der Feed selbst liefert: Titel, Anreißer, Link, Veröffentlichungszeit, Quelle, Rubrik und ein Kennzeichen für Bezahlinhalte. Der Server ruft **nie** die Artikelseite ab, meldet sich nie mit dem Abo an und umgeht keine Bezahlschranke. Der Nutzer öffnet den Link in der App mit seinem eigenen Abo (Safari oder FAZ-App). Stufe 1 (SECURITY.md): nicht verschlüsselt, darf an externe APIs gehen.

Das Bezahl-Kennzeichen setzt der Server nur, wenn eine Kategorie des Eintrags oder der Anfang des Titels zu einem der `paywall_markers` der Feed-Konfiguration passt. Stand der Prüfung der FAZ-Feeds (30.11.2026): sie enthalten keine solche Kennzeichnung, das Kennzeichen bleibt dort also `false`. Der Titel-Anfang `FAZ+` bzw. `F+` ist als mögliche Markierung vorgesehen und wird erst wirksam, wenn die FAZ sie tatsächlich in die Feeds schreibt.

## Feed-Liste

```bash
mkdir -p config && cp config.example/news.json config/news.json
```

Die Vorlage enthält die öffentlichen FAZ-Feeds (Aktuell, Politik, Wirtschaft, Technik und Motor, Wissen). Eintrag pro Feed:

| Feld | Bedeutung |
|---|---|
| `key` | stabiler Name, nur `a-z`, `0-9`, `_`, bis 40 Zeichen, eindeutig. Wird zum Überwachungsschlüssel `news.<key>` |
| `name` | Quelle, wie sie in der App steht (z. B. `FAZ`) |
| `section` | Rubrik (optional) |
| `url` | Feed-Adresse, nur `https` |
| `enabled` | `false` schaltet den Feed ab (Standard `true`) |
| `paywall_markers` | Kategorien oder Titel-Anfänge, die einen Bezahlinhalt kennzeichnen (Standard leer) |

Weitere Feeds ergänzt man in dieser Datei, ohne Codeänderung. Eine fehlende oder fehlerhafte Datei lässt den Lauf scheitern (Meldung an die Selbstüberwachung), statt still nichts zu tun.

## Einstellungen (`.env`)

- `VANTA_NEWS_CONFIG_PATH`: Pfad der Feed-Liste. Im Docker-Betrieb setzt `deploy/docker-compose.yml` ihn auf `/run/config/news.json` (Ordner `config/` ist eingebunden).
- `NEWS_FETCH_INTERVAL_SECONDS`: Abstand zwischen zwei Abrufen, 600 bis 3600, Standard 1800.
- `NEWS_RETENTION_DAYS`: Aufbewahrung in Tagen, Standard 30.

Der Dienst `news` läuft mit dem übrigen Stack. Einzelner Abruf von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm news python -m server.ingest.news_cli sync`.

## Ablauf und Eigenschaften

1. Pro Feed ein höflicher Abruf: eigener User-Agent, `If-None-Match` und `If-Modified-Since` aus der letzten Antwort (Antwort 304 gilt als erfolgreicher Lauf), Zeitlimit, höchstens 5 MiB, Dokumente mit DOCTYPE oder ENTITY werden abgelehnt.
2. Jeder Eintrag wird unverändert als Rohdatum gespeichert, mit einem Job in der Warteschlange. Identität ist der normalisierte Link (ohne Tracking-Parameter und Fragment, ohne Groß- und Kleinschreibung beim Host), ohne Link die GUID. Ein wiederholter Abruf und derselbe Artikel in zwei Feeds erzeugen genau einen Artikel (die Rubrik des zuerst abgerufenen Feeds gilt).
3. Der Job macht daraus eine Zeile in `news_articles` (Markup entfernt, Längen begrenzt). Hat der Feed keine Zeit, gilt die Abrufzeit. Nur http- und https-Links werden angenommen.
4. Jeder Feed meldet seinen letzten erfolgreichen Lauf unter `news.<key>` an die Selbstüberwachung, die Gesamtquelle `news` ist in Ordnung, solange mindestens ein Feed läuft. Ein kaputter Feed (Netzwerkfehler, Status, kein XML) wird mit dem Fehlertext gemeldet und hält die anderen nicht auf. ETag und Last-Modified werden erst gespeichert, nachdem die Einträge gespeichert sind.
5. Aufbewahrung: Artikel, die älter als `NEWS_RETENTION_DAYS` sind und weder geöffnet noch ausgeblendet wurden, werden nach jedem Lauf gelöscht. Artikel mit Interaktion bleiben (Grundlage des Interessenprofils). Rohdaten bleiben, deshalb entsteht ein gelöschter Artikel nicht neu, solange er im Feed steht. Einträge, die schon beim Abruf älter als die Aufbewahrung sind, werden übersprungen.

## App

Der Reiter "Nachrichten" zeigt `GET /v1/news`. Antippen öffnet den Link (Safari oder, wenn installiert, die FAZ-App über Universal Links) und meldet `opened`, Wischen blendet aus und meldet `dismissed`, Sichtbarwerden meldet `shown`. Die Ereignisse liegen zuerst in der App und werden nachgeliefert, bis der Server sie bestätigt (wie das Feedback). Format: docs/SIGNATUR.md, Abschnitt "Nachrichten".

## Offen

- Lesedauer (eigener Punkt in M2) und Teilen-Erweiterung folgen separat.
- Ausgeblendete Artikel bleiben als Signal für das Profil erhalten, eine spätere Frist dafür ist noch nicht festgelegt.
