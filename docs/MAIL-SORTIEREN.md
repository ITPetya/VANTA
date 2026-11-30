# Mail: Werbung aussortieren

VANTA sortiert Werbung, Newsletter und Spam aus dem Posteingang in einen eigenen Ordner, **ohne je etwas zu löschen**. Sicher erkannte Mails verschiebt es selbst, bei unsicheren fragt es im Briefing, und jede Antwort verbessert ein eigenes, lokales Modell pro Nutzer. Umsetzung: `server/ingest/mail_sort.py` (Verschieben), `server/processing/mail_sort_model.py` (Erkennung), `server/processing/mail_sort.py` (Ablauf), `server/api/mail_sort.py` (Schnittstelle).

## Die einzige schreibende Aktion

Bisher war der Mail-Zugriff strikt lesend. Neu ist **genau eine** schreibende Aktion erlaubt: **Verschieben zwischen Posteingang und dem VANTA-Ordner**, pro Konto einzeln einschaltbar (Standard aus). Löschen, Markieren, Kopieren, Senden und Antworten bleiben verboten (SECURITY.md, Regel 9).

Das ist an einer Stelle im Code erzwungen (`MailMover` in `server/ingest/mail_sort.py`), mit eigener Verbindung und eigener Erlaubnisliste. Auf der Leitung sind nur diese Befehle möglich:

| Befehl | wofür |
|---|---|
| `LOGIN`, `CAPABILITY`, `LOGOUT` | Anmelden, Fähigkeiten prüfen, abmelden |
| `LIST` | Ordner und Trennzeichen finden |
| `CREATE` | nur den eingestellten VANTA-Ordner, nur wenn er fehlt |
| `SELECT` | nur Posteingang (`INBOX`) und der VANTA-Ordner |
| `UID SEARCH` | eine Mail anhand von UID und Message-ID finden |
| `UID MOVE` (RFC 6851) | genau zwischen diesen beiden Ordnern, in beide Richtungen |

Alles andere (`STORE`, `COPY`, `EXPUNGE`, `APPEND`, `FETCH`, `MOVE` in einen anderen Ordner) wird vor dem Senden mit einem Fehler abgelehnt. Der Abruf der Mails bleibt unverändert bei `EXAMINE` und `BODY.PEEK` (docs/MAIL.md).

**Ohne MOVE-Fähigkeit des Servers ist das Aussortieren für das Konto aus.** Es gibt kein Kopieren und Löschen als Ersatz. Der Lauf meldet das dann als Fehler der Quelle `mail_sort.<Konto>` ("Der Server von Konto X kann kein MOVE").

Vor dem Verschieben prüft VANTA, dass die Mail (Message-ID, UID, UIDVALIDITY) noch im Posteingang liegt. Mails ohne einfache Message-ID werden nie angefasst, weil sie nicht wiedergefunden und damit nicht zurückgeholt werden könnten.

### Gmail

Bei Gmail sind Ordner per IMAP Labels. Das Verschieben nach `VANTA/Aussortiert` fügt das Label `VANTA/Aussortiert` hinzu und **entfernt das Label Posteingang**. Die Mail bleibt in "Alle Nachrichten" erhalten und ist nicht gelöscht. Das Zurückholen setzt das Label Posteingang wieder. Das Trennzeichen bei Gmail ist `/`.

## Einstellen (pro Konto, in der App)

Gesetzt werden die Werte an der Quelle `mail_imap` (docs/QUELLEN.md):

| Feld | Bedeutung |
|---|---|
| `sort_enabled` | Aussortieren einschalten, Standard `false` |
| `sort_folder` | Zielordner, Standard `VANTA/Aussortiert`. Das `/` steht für das Trennzeichen des Servers (per `LIST` ermittelt, bei Servern mit `.` wird daraus `VANTA.Aussortiert`). Darf nicht `INBOX` und nicht einer der gelesenen Ordner sein |
| `sort_trial_days` | Probemodus in Tagen, Standard 7 (0 bis 60) |
| `sort_daily_limit` | höchstens so viele automatische Verschiebungen pro 24 Stunden, Standard 50 (1 bis 500) |

Globale Werte in `.env` (alle Nutzer, Vorlage `.env.example`): `MAIL_SORT_MIN_AGE_MINUTES` (10), `MAIL_SORT_AUTO_THRESHOLD` (90), `MAIL_SORT_ASK_THRESHOLD` (60), `MAIL_SORT_MAX_QUESTIONS` (10), `MAIL_SORT_CANDIDATE_DAYS` (14). Der Schwellwert zum Fragen muss unter dem zum Verschieben liegen.

**Empfehlung:** Den Gesendet-Ordner in die Ordnerliste des Kontos aufnehmen (der Name muss `sent` oder `gesendet` enthalten, einstellbar mit `VANTA_INTEREST_SENT_FOLDERS`). Ohne synchronisierten Gesendet-Ordner können die Schutzregeln "Nutzer hat geschrieben" und "eigener Verlauf" nicht arbeiten; dann **verschiebt dieses Konto nie automatisch**, sondern fragt nur.

## Ablauf eines Laufs

Der Dienst `mail` führt nach jedem Abruf und der Verarbeitung die Sortierung aus (von Hand: `docker compose --env-file .env -f deploy/docker-compose.yml run --rm mail python -m server.ingest.mail_cli sort`). Pro Konto mit eingeschaltetem Aussortieren:

1. Mails des Posteingangs der letzten `MAIL_SORT_CANDIDATE_DAYS` Tage, die noch nicht entschieden sind (kein Protokolleintrag, keine Frage), werden bewertet.
2. **Schutzregeln** werden zuerst geprüft (unten).
3. Das Modell gibt eine Sicherheit von 0 bis 100 Prozent an. **Drei Stufen:** ab `MAIL_SORT_AUTO_THRESHOLD` automatisch verschieben, ab `MAIL_SORT_ASK_THRESHOLD` als Frage ins nächste Briefing, darunter nichts tun.
4. Verschieben: erst Protokollzeile `pending`, dann `UID MOVE`, dann `moved`. Bricht ein Lauf dazwischen ab, schließt der nächste Lauf die Zeile ab oder verwirft sie. Wiederholte Läufe ändern nichts (idempotent, ein Eintrag pro Mail).
5. Jede Verschiebung wird mit Zeit, Konto, Grund (`auto` oder `answer`) und Sicherheit protokolliert. Absender, Betreff und Message-ID stehen verschlüsselt (Stufe 2) im Protokoll.

Die Quelle `mail_sort.<Konto>` meldet jeden erfolgreichen Lauf an die Selbstüberwachung (Stille nach 15 Minuten gilt als Fehler). Ist das Aussortieren eines Kontos aus, wird die Quelle nicht überwacht.

### Schutzregeln (werden nie überschrieben)

Eine Mail wird **nie** verschoben und auch nicht als Frage gestellt, wenn:

- der Nutzer dem Absender schon geschrieben hat (Empfänger in einer Mail aus dem Gesendet-Ordner),
- die Mail zu einem Verlauf mit eigener Antwort gehört (In-Reply-To und References gegen die eigenen Mails),
- die Einordnung "Handlung nötig" lautet oder eine Frist genannt ist,
- der Absender (oder seine Domain) auf der Nie-Liste steht,
- sie jünger als `MAIL_SORT_MIN_AGE_MINUTES` ist (Zeit für die Einordnung).

Ein "immer aussortieren"-Eintrag hebt keine dieser Regeln auf. Ohne vorhandene KI-Einordnung wird nie automatisch verschoben (höchstens gefragt). Mails, die der Nutzer zurückgeholt oder mit "behalten" beantwortet hat, werden nie wieder automatisch verschoben und nie wieder gefragt.

### Probemodus und Tageslimit

In den ersten `sort_trial_days` Tagen (gezählt ab dem ersten Lauf mit eingeschaltetem Aussortieren) wird **nichts automatisch verschoben**: Mails, die sonst verschoben würden, werden Fragen, die Antworten trainieren das Modell. Danach gilt das Tageslimit: höchstens `sort_daily_limit` automatische Verschiebungen in 24 Stunden, der Rest wird zur Frage.

Eine ausdrückliche Antwort "aussortieren" des Nutzers verschiebt die Mail sofort, auch im Probemodus und über dem Tageslimit (der Nutzer hat entschieden). Voraussetzung ist, dass das Aussortieren für das Konto eingeschaltet ist; sonst bleibt die Antwort gespeichert und wird nach dem Einschalten ausgeführt.

## Erkennung (lokal, ohne KI-Aufruf)

Merkmale: die vorhandene KI-Einordnung (`promotional`), die Kopfzeilen (`List-Unsubscribe`, `List-Id`, `Precedence: bulk`), Absender wie `noreply`, Absenderadresse und Domain, Wörter aus Betreff und Textanfang (400 Zeichen), Anteil Links und Bilder.

Das Modell ist bewusst einfach und lesbar:

- Eine feste Startschätzung aus den Merkmalen. Die Einordnung allein reicht nie zum Verschieben, es braucht ein zweites Zeichen (z. B. List-Unsubscribe).
- Dazu das Gelernte aus den Antworten: eine Naive-Bayes-artige Summe über Absender, Domain und Wörter. Neu trainiert **nach jeder Antwort** und **nachts** (spätestens nach 20 Stunden) aus den gespeicherten Bewertungen. Das Modell ist eine reine Funktion der Bewertungen.
- Explizite Regeln aus den Antworten (Absender oder Domain "immer" oder "nie") schlagen das Modell; die Regel für die genaue Adresse schlägt die für die Domain, "nie" schlägt "immer".

Alles Persönliche (Regelwerte, Merkmale der bewerteten Mails, das Modell) liegt verschlüsselt (Stufe 2).

## Fragen im Briefing

Das Briefing bekommt einen Abschnitt **"Aussortieren?"** mit den unsicheren Mails (Absender, Betreff, Kurzfassung, Sicherheit), höchstens `MAIL_SORT_MAX_QUESTIONS`, die sichersten zuerst, plus die Zeile "Heute aussortiert: n. Die Liste steht in der App." Die Kennung eines Eintrags ist `mail:<Mail-ID>`, die App beantwortet damit die Frage. Der Abschnitt geht nie an das Modell für die Kurzfassung. Offene Fragen verfallen nach 14 Tagen.

## Schnittstelle (signiert, strenge Schemas)

Alle Endpunkte liegen unter `/v1/mail-sort`, der Nutzer kommt immer aus dem verifizierten Gerät, fremde und unbekannte Kennungen geben 404, unbekannte Felder 422.

| Endpunkt | Zweck |
|---|---|
| `GET /questions` | offene Fragen (höchstens 50) |
| `POST /questions/{mail_id}/answer` | Antwort: `answer` = `sort` oder `keep`, optional `always_sender` (nur mit `sort`) oder `never_sender` (nur mit `keep`), dazu `scope` = `sender` (Standard) oder `domain`. Antwort `{"status": "done"}` oder `{"status": "pending"}` (gespeichert, der nächste Lauf verschiebt, z. B. weil der Mailserver nicht erreichbar war). Dieselbe Antwort nochmal ändert nichts, die andere Antwort gibt 409 |
| `GET /trials` | Start des Probemodus je Konto (`started_at`), die Länge steht in `sort_trial_days` der Quelle |
| `GET /sorted` | aussortierte Mails der letzten 30 Tage |
| `POST /sorted/{mail_id}/restore` | zurückholen |
| `GET /rules` | die Regeln des Nutzers |
| `DELETE /rules/{rule_id}` | eine Regel löschen |

## Rückgängig

`POST /sorted/{mail_id}/restore` verschiebt die Mail zurück in den Posteingang. Sie zählt fürs Lernen als "keine Werbung" und wird **nie wieder automatisch verschoben** (ihr Protokolleintrag bleibt). Ist der Mailserver nicht erreichbar, bleibt die Bitte gespeichert und der nächste Lauf holt die Mail zurück. Hat der Nutzer die Mail schon selbst zurückgeschoben, gilt sie als erledigt.

## Typische Meldungen

| Meldung | Ursache und Abhilfe |
|---|---|
| Der Server von Konto X kann kein MOVE | Der Server meldet `MOVE` nicht in `CAPABILITY`. Das Aussortieren bleibt für dieses Konto aus |
| Ordner ... konnte nicht angelegt werden | Name des Ordners prüfen (`sort_folder`), manche Server verlangen z. B. `INBOX/VANTA` |
| Es wird nie automatisch verschoben | Gesendet-Ordner fehlt in der Ordnerliste, Probemodus läuft noch, oder die Einordnung durch die KI fehlt |

## Offen

- Ansicht in der App ist gebaut (docs/APP.md, Abschnitt "Aussortieren"), aber nicht auf einem Mac gebaut und nicht auf dem Gerät getestet.
- Umlaute in Ordnernamen (modifiziertes UTF-7).
- Test mit echten Postfächern (IONOS, Gmail).
