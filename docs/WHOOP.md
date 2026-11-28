# WHOOP anbinden

WHOOP schreibt nur einen Teil seiner Daten in Apple Health (keine HRV, kein Recovery, kein Strain, keine Schlafphasen). Deshalb holt der Server die Daten direkt über die offizielle WHOOP-API v2. Es gibt keinen öffentlichen Endpunkt: der Server fragt WHOOP stündlich ab (Webhooks sind ohne öffentlichen Endpunkt nicht möglich).

Alle WHOOP-Daten sind Stufe 3 (Gesundheit): verschlüsselt gespeichert, nur lokal ausgewertet.

## 1. Entwickler-App anlegen

1. Auf <https://developer-dashboard.whoop.com> mit dem WHOOP-Konto anmelden und eine App anlegen.
2. **Redirect URI** eintragen, genau so wie später in der `.env`. Dahinter muss nichts erreichbar sein.
3. **Scopes** auswählen: `read:recovery`, `read:cycles`, `read:sleep`, `read:workout`, `read:profile`, `read:body_measurement`. Der Scope `offline` wird beim Anmelden mit angefordert, er liefert den Refresh-Token.
4. Client-ID und Client-Secret notieren (das Secret nie einchecken).

Hinweis: Die Endpunkte und Felder sind nach der WHOOP-Dokumentation (v2) umgesetzt, aber noch nicht gegen die echte API getestet. Bei Abweichungen im Dashboard bzw. in der Dokumentation nachsehen.

## 2. Konfiguration

In der `.env` auf dem Server:

```
WHOOP_CLIENT_ID=<Client-ID>
WHOOP_CLIENT_SECRET=<Client-Secret>
WHOOP_REDIRECT_URI=<die eingetragene Redirect-URI>
```

Optional: `WHOOP_SYNC_INTERVAL_SECONDS` (Standard 3600) und `WHOOP_INITIAL_DAYS` (so weit reicht der erste Abruf zurück, Standard 30). Danach den Dienst neu starten, damit er die Werte liest:

```bash
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
```

## 3. Einmalige Anmeldung

```bash
docker compose --env-file .env -f deploy/docker-compose.yml run --rm whoop \
  python -m server.ingest.whoop_cli login
```

1. Der Befehl gibt eine Anmelde-URL aus. Im Browser öffnen und bei WHOOP anmelden und zustimmen.
2. WHOOP leitet auf die Redirect-URI weiter. Die Seite darf einen Fehler zeigen, das ist normal.
3. Die **komplette Adresse** aus der Adressleiste (mit `code` und `state`) in den Befehl einfügen.

Der Befehl prüft `state` und lehnt eine Adresse ohne passenden `state` ab (ein nacktes `code` wird nicht angenommen). Der Code ist nur kurz gültig und einmal verwendbar. Danach liegen die Tokens verschlüsselt in der Datenbank.

Testlauf: `... run --rm whoop python -m server.ingest.whoop_cli sync`.

## 4. Betrieb

- Der Dienst `whoop` ruft stündlich ab. Jeder Lauf reicht 3 Tage zurück, weil WHOOP Einträge nachträglich bewertet. Wiederholte Abrufe ändern nichts, ein aktualisierter Eintrag aktualisiert die Werte.
- WHOOP rotiert Refresh-Tokens: jede Erneuerung macht den alten ungültig. Der Server erneuert unter Sperre und speichert sofort. Läuft trotzdem etwas schief (z. B. Zugriff in der WHOOP-App widerrufen), meldet die Quelle `whoop` einen Fehler an die Selbstüberwachung, und der Anmeldebefehl muss neu ausgeführt werden.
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
