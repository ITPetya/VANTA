# Private Konfiguration (Vorlagen)

Dieser Ordner enthält nur Vorlagen. Für den Betrieb wird er nach `config/` kopiert und dort angepasst. `config/` ist in `.gitignore` eingetragen und wird nie eingecheckt.

In `config/` gehören zum Beispiel:

- Wichtig-Liste für Personen und Absender
- Nachrichtenquellen und Themen
- Schwellwerte für Gesundheitswarnungen
- Zeitfenster, Push-Budget, Ruhezeiten
- Registrierte Geräte

Vorhandene Vorlagen:

- `sensors.json`: erwartete Frequenz pro Messart (docs/SENSOREN.md)
- `news.json`: Feed-Liste des News-Connectors (docs/NEWS.md)
- `mail.json`: Postfächer des Mail-Connectors, ohne Passwörter (docs/MAIL.md)

Weitere Vorlagen folgen mit den jeweiligen Meilensteinen.
