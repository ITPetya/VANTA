# Semantische Suche ("Frag VANTA")

Freie Suche über die eigenen Daten, zum Beispiel "Was hat die Messe Essen mir geschrieben?" oder "Artikel über Wasserstoff letzte Woche". Umgesetzt mit #129 (M2). Die App-Oberfläche und die optionale KI-Antwort stehen noch aus (siehe unten).

## Was durchsucht wird

| Quelle | Inhalt im Index | Detailansicht |
|---|---|---|
| Mails | Betreff, Absender, Anfang des Textes | `GET /v1/feed/cards/mail:<id>` |
| Artikel | Titel, Quelle, Anreißer | `news:<id>` |
| Termine | Titel, Ort, Notiz (abgesagte mit "Abgesagt:") | `event:<id>` |
| Briefings | Überblick und Einträge, nie der Gesundheitsteil | `briefing:<id>` |
| Entitäten | Name, Schreibweisen, Adressen (Wissensbasis, docs/WISSENSBASIS.md) | `GET /v1/knowledge/entities/<id>` |

Nur Stufe 1 und 2. Gesundheitsdaten (Stufe 3) kommen nie in den Index: jede Abfrage der Indexierung schließt Stufe 3 aus, `to_chunk` lehnt sie als zweite Sperre ab, und die Tabelle hat eine Prüfregel `sensitivity BETWEEN 1 AND 2`.

## Einbettungsmodell

Das Modell läuft **lokal** auf dem Server, ohne bezahlte API und ohne dass Texte das Gerät verlassen.

- Standard: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` über das Paket `fastembed` (ONNX, kein PyTorch).
- Gründe: mehrsprachig mit Deutsch, 384 Dimensionen, rund 120 MB groß, läuft auf der CPU des i5-8400T in einigen Dutzend Millisekunden pro Text. Größere Modelle (z. B. `multilingual-e5-large`, 1024 Dimensionen) bringen bessere Treffer, brauchen aber ein Vielfaches an Zeit und Speicher und eine Änderung der Spaltengröße.
- Grenze: das Modell liest nur etwa 128 Wortstücke, also den Anfang des Textes. Deshalb gilt der Stichwortteil (siehe unten) für den ganzen gespeicherten Text, der Vektorteil für den Anfang.
- Das Modell wird beim ersten Lauf in den Ordner `VANTA_EMBED_CACHE_DIR` (im Container das Volume `vanta_models`) geladen. Danach braucht die Suche kein Netz.
- `VANTA_EMBED_MODEL=hash` schaltet einen Ersatz ohne Download ein (Wörter und Wortteile als Vektor). Er findet ähnliche Schreibweisen und gemeinsame Wörter, versteht aber keine Bedeutung. Er dient Tests und Installationen ohne Modell.
- Fehlt das Modell, antwortet die Suche nur mit dem Stichwortteil (`mode: "keyword"`), und die Indexierung meldet den Fehler an die Selbstüberwachung (Quelle `search`).
- Ein anderes Modell mit anderer Größe braucht eine Migration der Spalte `embedding`. Bei gleicher Größe wird nach einem Modellwechsel automatisch neu eingebettet (Spalte `model`).

## Verschlüsselung: Abwägung

- Titel, Text und Ausschnitt eines Eintrags liegen **verschlüsselt** (`payload`, Schlüssel der Stufe 2, Zweck `search`).
- Der **Vektor** liegt **unverschlüsselt** in der Spalte `embedding`, weil die Datenbank ihn vergleichen muss. Vektoren erlauben Rückschlüsse auf den Inhalt (ähnliche Themen erkennt man, den Text nicht ohne Weiteres wiederherstellen). Das Risiko gilt nur für jemanden, der die Datenbank direkt lesen kann; dieselbe Person könnte aber auch die unverschlüsselten technischen Felder (Zeiten, Quelle) sehen. Eine verschlüsselte Vektorsuche (Entschlüsseln aller Vektoren bei jeder Frage) wäre mit der Datenmenge zu langsam und brächte gegen einen Angreifer mit Zugriff auf den laufenden Server nichts.
- Deshalb gibt es **keinen** Volltextindex in der Datenbank (ein `tsvector` wäre Klartext). Der Stichwortteil entschlüsselt beim Suchen die neuesten bis zu 5000 passenden Einträge im Speicher und bewertet sie dort. Für die Daten einer Person ist das schnell genug.
- Nutzertrennung: `user_id` ist Teil des Schlüssels, jede Abfrage filtert danach.
- Löschung: jeder Lauf löscht zuerst Einträge, deren Quelle nicht mehr existiert (gelöschte oder abgelaufene Mails und Artikel, gelöschte Termine, Briefings, stumm geschaltete oder gelöschte Entitäten). Der Eintrag verschwindet also spätestens im nächsten Lauf (Standard alle 15 Minuten) mit dem Quelleintrag.

## Indexierung

- Eigener Dienst `search` (`python -m server.processing.search_cli run`), Abstand `VANTA_SEARCH_INTERVAL_MINUTES` (Standard 15).
- Rohdaten bleiben unverändert, der Index ist abgeleitet und jederzeit neu aufbaubar.
- Idempotent: ein Eintrag je (Nutzer, Quelle, Id), geänderter Text (Hash) oder anderes Modell führt zu neuer Einbettung, sonst nichts.
- Etappen: je Quelle 50 Einträge pro Runde, höchstens 10 Runden pro Lauf. Der vorhandene Bestand wird so über mehrere Läufe nachgetragen, neueste zuerst.
- Befehle: `once` (jetzt), `status` (Anzahl je Quelle, ohne Inhalt), `run`.
- Selbstüberwachung: Quelle `search`, erwartet alle 2 Stunden. Ausbleibende Läufe fallen auf.

## Endpunkt

`GET /v1/search`, signiert (docs/SIGNATUR.md), nur lesend.

| Parameter | Bedeutung |
|---|---|
| `q` | Frage, 1 bis 200 Zeichen |
| `source` | wiederholbar: `mail`, `news`, `calendar`, `briefing`, `entity`; ohne Angabe alle |
| `since`, `until` | Zeitraum (Zeitpunkt der Quelle, ISO 8601) |
| `limit` | 1 bis 30, Standard 10 |

Antwort: `mode` (`hybrid` oder `keyword`) und `hits` mit `source_type`, `title`, `snippet` (Ausschnitt um die Fundstelle), `occurred_at`, `score` (0 bis 1, relativ zum besten Treffer), `card_id` (Detailansicht im Feed) bzw. `entity_id`. Unbekannte Werte gehen mit 422 zurück. Die Frage steht in der Adresse; ein Zugriffsprotokoll des Servers könnte sie enthalten, deshalb den Zugriff nicht an Dritte weitergeben.

### Ablauf der Suche

1. Stichwortteil: Wörter der Frage ohne Füllwörter, Treffer am Wortanfang ("Wasserstoff" findet "Wasserstoffzug"), Titel zählt dreifach.
2. Vektorteil: die Frage wird lokal eingebettet, pgvector sortiert nach Kosinusabstand (nur Treffer ab Ähnlichkeit 0,3).
3. Beide Listen werden per Rangfusion (Reciprocal Rank Fusion) zusammengeführt. Treffer in beiden Listen stehen oben.

Eine Frage wie "letzte Woche" wird nicht im Text erkannt; den Zeitraum setzt die App über `since` und `until`.

## Einstellungen

Siehe `.env.example`: `VANTA_EMBED_MODEL`, `VANTA_EMBED_CACHE_DIR`, `VANTA_SEARCH_INTERVAL_MINUTES`.

## Nach dem Zusammenführen

1. Server aktualisieren (`vanta-server-update`): baut das Image neu (neues Paket `fastembed`), führt die Migration 0031 aus (Erweiterung `vector`, Tabelle `search_chunks`) und startet den Dienst `search`.
2. Der erste Lauf lädt das Modell (rund 120 MB, braucht Netz) und trägt den Bestand in Etappen nach. Fortschritt: `docker compose --env-file .env -f deploy/docker-compose.yml exec search python -m server.processing.search_cli status`.

## Noch offen

- App: Suchfeld und Trefferliste (SwiftUI, Treffer öffnen die Detailansicht über `card_id` bzw. `entity_id`).
- Optionale KI-Antwort auf Basis der Treffer mit Quellenangabe, abschaltbar. Sie braucht die Claude-Code-Anbindung (docs/KI.md), die nur in den Diensten mit dem `llm`-Image läuft, nicht im öffentlichen Server. Der Weg dorthin (Warteschlange mit Abruf) ist eine eigene Entscheidung.
- Zusammenführung von Entitäten (#121) kann `search_chunks` mit `source_type = 'entity'` als Grundlage nutzen.
