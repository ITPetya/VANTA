# WHOOP anbinden

WHOOP schreibt nur einen Teil seiner Daten in Apple Health (keine HRV, kein Recovery, kein Strain, keine Schlafphasen). Deshalb holt der Server die Daten direkt über die offizielle WHOOP-API v2. Der Server fragt WHOOP stündlich ab (Webhooks gibt es nicht). Einen öffentlichen Endpunkt gibt es nur für die Weiterleitung nach der Anmeldung (`/whoop/callback`). Jeder Nutzer meldet sich selbst in der App bei WHOOP an (docs/QUELLEN.md).

Alle WHOOP-Daten sind Stufe 3 (Gesundheit): verschlüsselt gespeichert, nur lokal ausgewertet.

## 1. Entwickler-App anlegen (einmalig, Betreiber)

1. Auf <https://developer-dashboard.whoop.com> mit dem WHOOP-Konto anmelden und eine App anlegen.
2. **Redirect URI** eintragen: `https://<server>/whoop/callback`, genau so wie später in der `.env`. Diese Adresse muss über die öffentliche Schnittstelle erreichbar sein (nur diese Route, nur GET, siehe docs/SIGNATUR.md).
3. **Scopes** auswählen: `read:recovery`, `read:cycles`, `read:sleep`, `read:workout`, `read:profile`, `read:body_measurement`. Der Scope `offline` wird beim Anmelden mit angefordert, er liefert den Refresh-Token.
4. Client-ID und Client-Secret notieren (das Secret nie einchecken).

Hinweis: Die Endpunkte und Felder sind nach der WHOOP-Dokumentation (v2) umgesetzt, aber noch nicht gegen die echte API getestet. Bei Abweichungen im Dashboard bzw. in der Dokumentation nachsehen.

## 2. Konfiguration (einmalig, Betreiber)

In der `.env` auf dem Server (gilt für alle Nutzer, eine Entwickler-App für den Betrieb):

```
WHOOP_CLIENT_ID=<Client-ID>
WHOOP_CLIENT_SECRET=<Client-Secret>
WHOOP_REDIRECT_URI=https://<server>/whoop/callback
```

Optional: `WHOOP_SYNC_INTERVAL_SECONDS` (Standard 3600) und `WHOOP_INITIAL_DAYS` (so weit reicht der erste Abruf zurück, Standard 30). Danach den Dienst neu starten, damit er die Werte liest:

```bash
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
```

## 3. Anmeldung des Nutzers über die App

1. In der App die Quelle `whoop` anlegen (`POST /v1/sources`, Art `whoop`, ohne Einstellungen) und die Anmeldung starten (`POST /v1/sources/oauth/whoop/start`). Der Server liefert die Anmelde-Adresse mit einem signierten, 10 Minuten gültigen `state`, der an den Nutzer gebunden und nur einmal verwendbar ist.
2. Die App öffnet die Adresse im Browser. Der Nutzer meldet sich bei WHOOP an und stimmt zu.
3. WHOOP leitet auf `https://<server>/whoop/callback` weiter. Der Server prüft den `state`, tauscht den Code gegen Tokens und zeigt "Verbunden, zurück zur App". Die Tokens liegen verschlüsselt pro Nutzer in der Datenbank.
4. Die Liste der Quellen zeigt danach den Status `ok` bzw. `pending` (bis zum ersten Lauf) statt `not_connected`.

Ein abgelaufener, schon benutzter oder fremder `state` wird abgelehnt, ein nacktes `code` ohne `state` ebenfalls. Der Anmeldebefehl im Terminal (`python -m server.ingest.whoop_cli login`) bleibt als Notweg für den Betreiber bestehen. Testlauf: `... run --rm whoop python -m server.ingest.whoop_cli sync`.

## 4. Betrieb

- Der Dienst `whoop` ruft stündlich ab, für alle Nutzer mit verbundener WHOOP-Quelle. Ein Fehler bei einem Nutzer stoppt die anderen nicht. Jeder Lauf reicht 3 Tage zurück, weil WHOOP Einträge nachträglich bewertet. Wiederholte Abrufe ändern nichts, ein aktualisierter Eintrag aktualisiert die Werte.
- WHOOP rotiert Refresh-Tokens: jede Erneuerung macht den alten ungültig. Der Server erneuert unter Sperre und speichert sofort. Läuft trotzdem etwas schief (z. B. Zugriff in der WHOOP-App widerrufen), meldet die Quelle `whoop` dieses Nutzers einen Fehler an die Selbstüberwachung, und der Nutzer muss sich in der App neu anmelden.
- Löscht der Nutzer die Quelle `whoop`, werden die Tokens gelöscht; bereits gespeicherte Messwerte bleiben, außer er verlangt ausdrücklich auch die Daten zu löschen (`delete_data`).
- Bleibt die Quelle länger als 1,5 Stunden still, gilt sie im Status als offline.

## Gespeicherte Messwerte (Herkunft `whoop`)

| Quelle | Messwerte |
|---|---|
| Recovery | `recovery_score`, `hrv_rmssd` (RMSSD, nicht mit `hrv` von Apple, SDNN, vergleichbar), `resting_heart_rate`, `oxygen_saturation`, `skin_temperature` |
| Zyklus | `day_strain`, `day_energy` (kcal), `day_average_heart_rate`, `day_max_heart_rate` |
| Schlaf | `sleep_in_bed`, `sleep_awake`, `sleep_light`, `sleep_deep`, `sleep_rem` (Sekunden), `sleep_performance`, `sleep_consistency`, `sleep_efficiency`, `respiratory_rate`, Zähler für Zyklen und Störungen |
| Workout | `workout_<Sportart>` (Dauer), `workout_energy_<Sportart>`, `workout_strain`, Herzfrequenzen |
| Körpermaße | `height`, `body_mass`, `max_heart_rate` |

Nur von WHOOP bewertete Einträge ergeben Messwerte; Nickerchen und noch nicht bewertete Einträge bleiben zunächst nur als Rohdaten gespeichert.
