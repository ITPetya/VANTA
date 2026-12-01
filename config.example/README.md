# Private Konfiguration (Vorlagen)

Dieser Ordner enthält nur Vorlagen. Für den Betrieb wird er nach `config/` kopiert und dort angepasst. `config/` ist in `.gitignore` eingetragen und wird nie eingecheckt.

In `config/` gehören zum Beispiel:

- Wichtig-Liste für Personen und Absender
- Themen
- Schwellwerte für Gesundheitswarnungen
- Zeitfenster, Push-Budget, Ruhezeiten
- Registrierte Geräte

Vorhandene Vorlagen:

- `sensors.json`: erwartete Frequenz pro Messart (docs/SENSOREN.md)
- `ntfy/server.yml`: Einstellungen des Push-Servers ntfy (docs/PUSH.md)

Mail, Untis, Nachrichten und WHOOP stehen nicht mehr hier: Jeder Nutzer richtet sie in der App ein (docs/QUELLEN.md).

Weitere Vorlagen folgen mit den jeweiligen Meilensteinen.
