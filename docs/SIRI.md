# Siri-Befehle

VANTA beantwortet kurze Fragen per Siri, ohne dass die App geöffnet werden muss. Technik: App Intents mit `AppShortcutsProvider` (`app/VANTA/SiriIntents.swift`). Dafür ist kein Siri-Entitlement nötig, es funktioniert mit dem kostenlosen Apple-Konto. Siri kennt die Sätze nach der Installation, die Kurzbefehle-App ist nicht nötig.

Server: `GET /v1/assistant/{intent}` (signiert, `server/api/assistant.py`, Antworten in `server/processing/assistant.py`). Die Antwort wird aus vorhandenen Daten zusammengesetzt (Briefing, Feed, Kalender, Stundenplan, Trendtexte, Status), **ohne zusätzlichen KI-Aufruf**.

## Antwortformat

| Feld | Inhalt |
|---|---|
| `speech` | gesprochene Antwort, höchstens 400 Zeichen, ganze Sätze, Uhrzeiten und Daten ausgeschrieben ("14 Uhr 30", "9. März"), keine Abkürzungen, keine Sonderzeichen |
| `more` | längere Folgeantwort (bis 1500 Zeichen) oder leer, z. B. die Abschnitte des Briefings |
| `card` | Titel, bis zu 8 Zeilen und die Seite, die zur Karte gehört |
| `protected` | Befehl mit persönlichem Inhalt (Gesundheit, Mails, Fristen) |
| `generated_at` | Stand der Antwort |

Fehlt eine Quelle (Mail, Kalender, Stundenplan), sagt die Antwort das ausdrücklich ("Nicht erreichbar war der Kalender."), statt zu schweigen oder zu raten. Unbekannte Befehle und Parameter werden mit 422 abgelehnt, ohne die Eingabe zu wiederholen.

## Befehle

Die mit **S** haben mitgelieferte Sätze (Apple erlaubt höchstens 10 App Shortcuts mit Sätzen pro App, alle Sätze müssen den App-Namen enthalten). Alle Befehle gibt es zusätzlich als Aktionen in der Kurzbefehle-App.

| | Befehl | Sätze | Parameter | Antwort |
|---|---|---|---|---|
| **S** | Was ist wichtig (`important`) | "Was ist wichtig in VANTA", "VANTA, was muss ich wissen" | | die 3 wichtigsten ungelesenen Karten in der Reihenfolge des Newsfeeds (Dringlichkeit, Wichtig-Liste, Fristen) |
| **S** | Tagesüberblick heute (`today`) | "Was steht heute an in VANTA", "Wie sieht mein Tag aus mit VANTA" | | erste Stunde bzw. Termin, Ausfälle, Termine, Fristen, Mails mit Handlung |
| | Tagesüberblick morgen (`tomorrow`) | | | Vorschau auf morgen |
| **S** | Wie war mein Tag (`review`) | "Wie war mein Tag mit VANTA", "VANTA Tagesrückblick" | | Kurzfassung des Abendbriefings, sonst Rückblick aus den Tagesdaten |
| **S** | Gibt es Neues (`whats_new`) | "Gibt es was Neues in VANTA" | | Anzahl und Titel der neuesten ungelesenen Karten |
| **S** | Briefing vorlesen (`briefing`) | "Lies mein Briefing vor mit VANTA", "VANTA Briefing" | `kind`: `latest`, `morning`, `break`, `evening` | Übersicht des Briefings; die Aktion "Briefing im Detail" liest die Abschnitte (`more`). Der Gesundheitsteil wird nie vorgelesen |
| **S** | Nachrichten (`news`) | "Nachrichten von VANTA", "Was gibt es Neues in der Welt mit VANTA" | `topic` (höchstens 60 Zeichen, optional) | bis zu 5 Schlagzeilen nach Interessenprofil, mit Thema nur passende |
| **S** | Stundenplan (`timetable`) | "Wie ist mein Stundenplan in VANTA", "Fällt heute was aus in VANTA" | `day`: `today`, `tomorrow` | Stunden, Ausfälle und Vertretungen |
| | Nächster Termin (`next_event`) | | | nächster Termin bzw. nächste Stunde in den kommenden 7 Tagen, mit Ort und Zeit bis dahin |
| | Fristen (`deadlines`) | | | Fristen aus Mails der nächsten 7 Tage |
| **S** | Wichtige Mails (`important_mails`) | "Habe ich wichtige Mails in VANTA" | | Mails mit Handlung und von der Wichtig-Liste |
| | Aussortiert (`sorted_out`) | | | heute aussortierte Mails (Anzahl) und offene Fragen |
| **S** | Wie fit bin ich (`fitness`) | "Wie fit bin ich laut VANTA", "Wie habe ich geschlafen mit VANTA" | | die Erkenntnisse der letzten 3 Tage aus der Trendlogik, ohne Diagnose |
| | Gesundheit diese Woche (`health_week`) | | | Erkenntnisse der letzten 7 Tage |
| **S** | Status (`status`) | "VANTA Status", "Läuft VANTA" | | "Alles in Ordnung" bzw. welche Quelle seit wann ausfällt; die App ergänzt die Gültigkeit der App-Signatur |

Noch nicht enthalten, weil die Grundlage fehlt oder in einem eigenen Issue folgt: Fortsetzungen verfolgter Themen (#130), "Was weiß VANTA über ..." (#121, Aktion), "Thema verfolgen" und "Absender als wichtig markieren" (Aktionen mit Bestätigung), Suche "Frag VANTA ..." (#129). Das Thema bei den Nachrichten ist ein Freitextfeld; eine Auswahl aus dem Interessenprofil (`AppEntity`) folgt später.

## Eigene Sätze

Sätze ohne den App-Namen legst du in der Kurzbefehle-App an: Kurzbefehle, "+", Aktion "VANTA" wählen, den Befehl auswählen, oben den Namen festlegen (z. B. "Was liegt an"). Der Name ist dann der Satz für Siri ("Hey Siri, Was liegt an"). So lassen sich auch die Befehle ohne mitgelieferte Sätze (Morgen, Fristen, Aussortiert, Gesundheit diese Woche, Nächster Termin) per Stimme nutzen.

## Datenschutz

- Siri spricht laut. Befehle mit Gesundheit, Mails, Fristen und Aussortiertem antworten **standardmäßig nur bei entsperrtem iPhone**. Pro Befehl umschaltbar in den Einstellungen unter "Siri: nur bei entsperrtem iPhone". Technik: Die App prüft vor der Antwort, ob die geschützten Daten des Geräts verfügbar sind (das iPhone also entsperrt war); sonst sagt Siri nur, dass das iPhone zuerst entsperrt werden soll.
- Gesundheitsantworten bestehen ausschließlich aus den gespeicherten Trendtexten (Stufe 3), ohne eigene Deutung und ohne Diagnose. Sie verlassen den Server nur zum geprüften Gerät und gehen nie an eine externe API.
- Gesundheit erscheint in keiner anderen Antwort (Wichtig, Neues, Briefing).
- Nichts davon geht an Apple außer dem gesprochenen Befehl.
- Zwischenspeicher: Antworten ohne persönlichen Inhalt (Wichtig, Überblick, Briefing, Nachrichten, Stundenplan, Status) werden bis zu 6 Stunden auf dem iPhone gehalten. Dauert die Antwort länger als 6 Sekunden oder ist der Server nicht erreichbar, sagt Siri die gespeicherte Antwort mit Hinweis auf ihr Alter. Antworten mit Gesundheit, Mails und Fristen werden nie auf dem Gerät zwischengespeichert; dann sagt Siri, dass der Server nicht erreichbar ist.
- Die Anfragen sind wie alle anderen signiert (docs/SIGNATUR.md), der Nutzer ergibt sich aus dem Gerät.

## Bekannte Grenzen

- Die App-Änderungen sind nicht auf einem Mac gebaut und nicht auf dem Gerät erprobt. Die Sätze müssen mit Siri auf dem iPhone geprüft werden (Siri erkennt neue App Shortcuts erst nach dem ersten Start der App).
- Das Antippen der Karte öffnet die App, nicht gezielt die Seite (Snippets sind vor iOS 26 nicht interaktiv). Das Feld `card.target` ist dafür vorbereitet.
