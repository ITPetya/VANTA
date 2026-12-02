# Verfolgte Themen mit automatischer Folgesuche

Ein gelesenes Thema löst Tage oder Wochen später ein Update aus, sobald es Neuigkeiten gibt (Beispiel: Artikel über einen Raub, Wochen später das Urteil). Umgesetzt mit #130 (M2, Server). Die App-Seite "Verfolgte Themen" ist noch offen (siehe unten).

## Ablauf

1. **Thema entsteht.** Entweder von Hand (`POST /v1/topics`, in der App "Thema verfolgen" in der Detailansicht eines Artikels, dann mit `article_id`) oder als Vorschlag: Artikel, die der Nutzer gründlich gelesen (Lesequalität ab 0,7), gemerkt, geteilt, an VANTA weitergeleitet oder mit "nützlich" bewertet hat (letzte 14 Tage), ergeben einen Vorschlag mit dem ersten Thema der Einordnung als Namen. Vorschläge (Zustand `suggested`) werden **nie ohne Bestätigung** verfolgt. Höchstens 5 Vorschläge liegen gleichzeitig offen, ein Thema, das es in irgendeinem Zustand gibt, wird nicht noch einmal vorgeschlagen. Unbeantwortete Vorschläge verfallen nach 30 Tagen.
2. **Folgesuche, ohne KI.** Alle 30 Minuten (`VANTA_TOPICS_INTERVAL_MINUTES`) werden die Artikel der letzten 30 Tage, die nach dem Start des Themas eingegangen sind, mit den Schlagworten des Themas verglichen (Titel, Anreißer, Themen, Personen, Organisationen, Orte der Einordnung). Ein Artikel passt, wenn mindestens zwei Wörter und mindestens 40 Prozent der Wörter des Themas vorkommen; ein einzelnes Wort wie ein Ortsname genügt nie. Treffer werden als `candidate` gemerkt (der Schlüssel Nutzer, Thema, Artikel macht den Lauf wiederholbar).
3. **Update erkennen, mit KI nur Stufe 1.** Pro Thema mit Kandidaten ein Aufruf (höchstens 10 Themen pro Lauf, höchstens 5 Artikel pro Aufruf): das Modell bekommt die bisherige Zusammenfassung des Themas und Titel und Anreißer der neuen Artikel und entscheidet je Artikel, ob es ein **echtes neues Ereignis** ist (Entwicklung, Entscheidung, Urteil, Festnahme, neue Fakten) oder nur Wiederholung, Kommentar oder Umformulierung. Mehrere Artikel über dasselbe neue Ereignis zählen einmal. Das Modell sieht nur öffentliche Artikeltexte (Stufe 1), keine Mails, keine Gesundheitsdaten und keine Angaben über den Nutzer; die Artikeltexte sind Daten, nie Anweisungen. Ist das Modell nicht erreichbar, bleiben die Kandidaten liegen und werden im nächsten Lauf beurteilt (Quelle `topics_ai` meldet es der Selbstüberwachung).
4. **Ergebnis.** Ein neues Ereignis wird als `update` gespeichert, mit Rückblick: "Am 03.11. berichtet: ..., jetzt: ...". Die laufende Zusammenfassung des Themas wird fortgeschrieben.
   - **Feed:** Karte mit dem Titel "Fortsetzung: <Thema>" (Art `news`, Karten-ID `news:<Artikel>`, Priorität 2, Text ist der Rückblick). Sie ersetzt die gewöhnliche Karte desselben Artikels.
   - **Briefing:** Abschnitt "Fortsetzungen" (Pausenbriefing: "Neues zu verfolgten Themen"), höchstens 4 Einträge, nach "Heute", "Wichtige Mails" und "Zusammenhänge". Das Abendbriefing enthält ihn nicht.
5. **Ablauf.** Ohne echte Neuigkeit läuft ein Thema nach `expire_days` ab (Startwert 90 Tage, pro Thema 7 bis 365 einstellbar) und wird `expired`. Eine echte Neuigkeit setzt die Frist zurück.

## Zustände

| Zustand | Bedeutung |
|---|---|
| `suggested` | Vorschlag, wartet auf Bestätigung, wird nicht gesucht |
| `active` | wird verfolgt, erscheint in Feed und Briefing |
| `muted` | stummgeschaltet: wird weiter verfolgt und der Verlauf wächst, aber keine Feed-Karte und kein Briefing-Eintrag |
| `ended` | vom Nutzer beendet |
| `expired` | nach `expire_days` ohne Neuigkeit abgelaufen |

Der Nutzer setzt `active` (bestätigen oder wieder starten), `muted` und `ended`; `suggested` und `expired` setzt nur der Server.

## Zusätzliche Websuche (öffentliche Feeds, standardmäßig aus)

`VANTA_TOPICS_WEB_SEARCH=true` schaltet eine gezielte Suche im öffentlichen Google-News-RSS ein (`https://news.google.com/rss/search?q=...`), höchstens alle 6 Stunden pro Thema, mit dem Namen und den ersten Schlagworten des Themas. Die Treffer laufen wie jeder andere Feedeintrag durch Rohspeicher, Warteschlange und Einordnung und werden dann von der normalen Folgesuche geprüft. Es werden nur öffentliche Feeds abgerufen, mit denselben Adressregeln wie bei eigenen Feeds (https, öffentlicher Hostname, Weiterleitungen werden geprüft), nie eine Artikelseite.

**Abwägung:** Die Suchwörter sind die Themen des Nutzers, also Stufe 2. Sie verlassen mit dieser Einstellung den Server in Richtung Google. Deshalb ist sie aus, bis der Nutzer sie bewusst einschaltet. Weitere RSS-Quellen richtet der Nutzer wie bisher in der App ein (docs/QUELLEN.md); die Folgesuche prüft alle Artikel, die dort eingehen.

## Was noch nicht gebaut ist

- **Embeddings:** Die Folgesuche gleicht über Schlagworte ab. Die semantische Suche (#129) könnte zusätzlich Artikel finden, die andere Wörter benutzen. Das ist ein möglicher nächster Schritt; die Schlagwortregel ist bewusst streng, damit nicht jeder Artikel mit "Raub" passt.
- **Die App-Seite "Verfolgte Themen"** (Liste, Verlauf, Stummschalten, Beenden, "Thema verfolgen" in der Detailansicht, Bestätigen von Vorschlägen). Die Schnittstelle dafür steht (unten). Die Seite ist nicht auf einem Mac baubar zu prüfen und folgt in einem eigenen Schritt.

## Schnittstelle (signierte Anfragen, `/v1/topics`)

| Anfrage | Zweck |
|---|---|
| `GET /v1/topics` | alle eigenen Themen mit Zustand, Herkunft (`auto`, `manual`), Schlagworten, Zusammenfassung, Frist, Anzahl Updates |
| `POST /v1/topics` | Thema anlegen (`name`, optional `keywords`, `article_id`, `expire_days`); derselbe Name existiert nur einmal, Wiederholen ändert nichts, ein beendetes oder abgelaufenes Thema wird wieder aktiv |
| `GET /v1/topics/{id}` | Thema mit Verlauf: jedes echte neue Ereignis mit Rückblick, Karten-ID und Link |
| `PATCH /v1/topics/{id}` | `state` (`active`, `muted`, `ended`) und optional `expire_days` |

Strenge Schemas (unbekannte Felder gehen mit 422 zurück), der Nutzer kommt immer vom geprüften Gerät, fremde und unbekannte IDs geben 404. Höchstens 100 Themen pro Nutzer (409 darüber).

## Betrieb

- Dienst `topics` in `deploy/docker-compose.yml` (Image mit KI-Zugang wie `interests`, kein veröffentlichter Port).
- `python -m server.processing.topics_cli once|run|status`, die Ausgabe enthält nie Themen oder Inhalte.
- Selbstüberwachung: Quelle `topics` (Lauf) und `topics_ai` (Beurteilung durch das Modell).
- Neue Tabellen `followed_topics` und `topic_updates` (Migration 0032). Name, Schlagworte, Zusammenfassung und Rückblick sind Stufe 2 und verschlüsselt.
- Nach dem Einspielen: `docker compose up -d --build` im Ordner `deploy`, die Migration läuft dabei von selbst.
