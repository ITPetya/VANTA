# Sensor-Überwachung pro Messart

Grundsatz: Stille ist ein Fehler. Die Selbstüberwachung der Quellen (App-Upload, WHOOP) sieht nur, dass ein Lauf stattgefunden hat. Hier prüft der Server zusätzlich pro **Messart und Herkunft**, ob die erwarteten Werte wirklich ankommen (Uhr nicht getragen, Waage nicht synchronisiert, Sensor abgelaufen). Reine Zeitprüfung auf dem Server, Stufe 3, keine externe API.

## Regeln

- Pro Eintrag der Konfiguration (Messarten, erwartete Frequenz) wird für jede Herkunft der neueste Wert gesucht. Ist er älter als die erwartete Frequenz, gilt die Messart dieser Herkunft als offline.
- Überwacht wird nur, was **schon einmal geliefert** wurde. Eine Messart ohne Werte erzeugt nichts (kein Blutzuckersensor, keine Meldung).
- Herkunft `whoop` und alle anderen Herkünfte (Apple Health: jedes Gerät oder jede App einzeln) sind getrennt (`whoop` im Eintrag).
- Eine Herkunft, die länger als `SENSOR_GIVE_UP_DAYS` (Start 30) still ist, wird nicht mehr überwacht (z. B. ersetzte Uhr). Eine dann noch offene Meldung bleibt stehen.
- Werte mit Zeitstempel in der Zukunft zählen nicht.
- Pro Messart abschaltbar mit `"enabled": false`.

## Konfiguration

Startwerte stehen im Code (`DEFAULT_EXPECTATIONS` in `server/monitoring/sensors.py`) und in der Vorlage `config.example/sensors.json`. Für eigene Werte die Vorlage nach `config/sensors.json` kopieren, anpassen und den Pfad in `VANTA_SENSOR_CONFIG_PATH` eintragen. Die Datei ersetzt die Startwerte vollständig. Eine fehlerhafte Datei lässt den Lauf scheitern (wird als Fehler der Quelle `sensors` gemeldet), statt still auf Startwerte zurückzufallen.

| Feld | Bedeutung |
|---|---|
| `key` | Kennung, wird als `metric` der Erkenntnis gespeichert (Kleinbuchstaben, Ziffern, `_`) |
| `label` | deutscher Name für die Meldung, z. B. "Blutzuckerwerte" |
| `types` | Messtypen der Zeitreihe, der neueste Wert irgendeines Typs zählt |
| `whoop` | `true`: nur Herkunft `whoop`, `false`: alle anderen Herkünfte |
| `expected_hours` | erwartete Frequenz in Stunden (1 bis 8760) |
| `enabled` | `false` schaltet die Überwachung ab |
| `hint` | Ergänzung im Text, z. B. "Sensor prüfen" |

Startwerte: Herzfrequenz 6 Stunden, Schlaf 36 Stunden, Blutzucker 6 Stunden, Gewicht 7 Tage, WHOOP-Schlaf und WHOOP-Recovery 36 Stunden.

## Meldung

Ausbleiben erzeugt in der Tabelle `insights` eine Erkenntnis der Art `sensor_missing` (Schweregrad 2) mit verschlüsseltem Text, z. B. "Seit 2 Tagen keine Blutzuckerwerte, Sensor prüfen (Herkunft: Beispielgeraet)." Über `GET /v1/insights` sichtbar (siehe docs/SIGNATUR.md).

- **Idempotent:** Zeitraum von und bis ist der Tag des letzten Werts. Pro Ausfall gibt es eine Zeile, nicht pro Lauf. Solange eine Meldung für Messart und Herkunft offen ist, entsteht keine zweite.
- **Erledigt:** Kommen wieder Werte (Messart ist wieder online), setzt der nächste Lauf `resolved_at` an der Meldung. Ein neuer Ausfall ergibt später eine neue Meldung.
- Der Text wird beim Anlegen festgehalten und nicht fortgeschrieben.

## Status

- `GET /internal/status`: Liste `sensors` mit Messart, Herkunft, online, Zeit des letzten Werts und erwarteter Frequenz.
- `GET /v1/status` (signiert): reduziert auf Messart, Herkunft und online/offline, ohne Fehlertexte.

## Ablauf

Der Lauf gehört zum Compose-Dienst `trends` (`python -m server.processing.trends_cli run`, stündlich, einmalig mit `once`) und meldet sich als Quelle `sensors` (stündlich erwartet) an die Selbstüberwachung.
