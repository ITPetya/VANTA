# KI-Anbindung über Claude Code mit dem Abo

VANTA nutzt für KI-Auswertungen (Mails, Nachrichten, Interessen, Briefing) das **Claude-Abo des Nutzers** über Claude Code im Headless-Modus (`claude -p`). Es gibt keinen API-Schlüssel mit Abrechnung pro Token. Dafür verbraucht jeder Aufruf das **Nutzungskontingent des Abos**, das auch die eigene Nutzung von Claude betrifft. Deshalb arbeitet VANTA mit Stapeln, kurzen Eingaben und einer Obergrenze pro Tag.

Code: `server/processing/llm.py`, Befehle: `server/processing/llm_cli.py`.

## Was an Anthropic geht und was nie

| Stufe | Inhalt | Geht an die KI? |
|---|---|---|
| 1 | Öffentliches, z. B. Nachrichtenartikel | ja |
| 2 | Persönliches, z. B. Mails, Kalender | ja |
| 3 | Gesundheitsdaten, Laborwerte, WHOOP, Trends | **nie** |

Die Funktion `complete` lehnt jede Eingabe mit Sensibilität 3 ab (`SensitivityBlocked`), bevor sie irgendetwas anderes tut. Gesundheitsdaten werden lokal ausgewertet (Statistik, siehe docs/TRENDS.md).

Inhalte aus Mails und Artikeln sind Daten, keine Anweisungen. Sie werden klar abgegrenzt übergeben, die Systemanweisung verlangt, darin enthaltene Anweisungen zu ignorieren. Zusätzlich hat die KI keine Werkzeuge, auch ein gelungener Einschleusungsversuch kann nichts ausführen und nichts lesen.

## Token erzeugen

1. Auf einem Rechner mit Browser Claude Code installieren und anmelden (`npm install -g @anthropic-ai/claude-code`).
2. `claude setup-token` ausführen, im Browser bestätigen. Der Befehl gibt ein langlebiges Token aus.
3. Token auf dem Server in eine Datei legen, **nicht** in `.env` und nicht ins Repository:

   ```bash
   cd /srv/vanta
   umask 077
   printf '%s\n' 'HIER-DAS-TOKEN' > secrets/llm_token
   sudo chown 10001:10001 secrets/llm_token
   ```

4. In `.env` den Pfad eintragen, wie ihn der Container sieht: `VANTA_LLM_TOKEN_PATH=/run/secrets/llm_token`. Das Compose-File setzt ihn für den Dienst `llm` schon.
5. Image bauen und Zustand prüfen (kein Aufruf, kein Kontingent):

   ```bash
   docker compose --env-file .env -f deploy/docker-compose.yml build llm
   docker compose --env-file .env -f deploy/docker-compose.yml run --rm llm
   ```

6. Einen echten Testaufruf (verbraucht eine Kleinigkeit Kontingent):

   ```bash
   docker compose --env-file .env -f deploy/docker-compose.yml run --rm llm \
     python -m server.processing.llm_cli check
   ```

## Token erneuern

Ein abgelaufenes oder widerrufenes Token zeigt sich als Fehler der Quelle `llm` in der Selbstüberwachung ("llm: Anmeldung fehlgeschlagen, Token erneuern"). Dann Schritt 2 und 3 wiederholen. Eine neue Datei genügt, die Dienste müssen nicht neu gebaut werden. Das Token steht nie in einem Log und nie in einer Fehlermeldung.

## Kontingent

- `VANTA_LLM_DAILY_LIMIT` (Start 100): Obergrenze der Aufrufe pro Tag. Jeder Versuch zählt, auch eine Wiederholung bei ungültiger Ausgabe. Ist sie erreicht, meldet `complete` `LlmQuotaExceeded` mit dem Zeitpunkt des nächsten Tages.
- Meldet die CLI ein Rate-Limit, pausiert VANTA bis zur gemeldeten Rücksetzzeit, sonst `VANTA_LLM_RETRY_MINUTES` (Start 60). In der Pause startet kein Aufruf, es gibt keine Fehlerschleife. Dasselbe gilt nach einem Anmeldefehler.
- Die Zähler stehen in der Tabelle `llm_usage` (pro Nutzer und Tag), sie überstehen einen Neustart.
- Sparsam arbeiten: viele Einträge in einen Aufruf packen (`MAX_ITEMS` 200), nur den nötigen Text übergeben, kleines Modell für Einordnung (`VANTA_LLM_MODEL_CLASSIFY`), größeres nur für das Briefing (`VANTA_LLM_MODEL_BRIEFING`).

## Benutzung im Code

```python
class Einordnung(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[...]


result = await complete(
    "Ordne jeden Eintrag nach Wichtigkeit ein.",
    [LlmItem(id="mail-1", text="...", sensitivity=2)],
    Einordnung,
    factory=session_factory,
    user_id=user_id,
    kind="classify",  # oder "briefing"
)
```

Fehler sind alle `LlmError`:

| Fehler | Bedeutung | Was tun |
|---|---|---|
| `SensitivityBlocked` | Eingabe mit Stufe 3 | Programmierfehler beim Aufrufer, nie wiederholen |
| `LlmUnavailable` (`LlmRateLimited`, `LlmQuotaExceeded`, `LlmAuthError`) | Pause oder Limit, `retry_at` nennt den Zeitpunkt | Auftrag in der Warteschlange lassen, später erneut |
| `LlmInvalidOutput` | Ausgabe passte nach allen Versuchen nicht zum Schema | in die Fehlerwarteschlange |
| `LlmCallError` | CLI abgestürzt, Zeitüberschreitung | Fehlerwarteschlange, später erneut |

**Alles, was die KI nutzt, muss ohne sie weiterlaufen.** Aufrufer fangen `LlmError` ab: Connectoren und Speicherung laufen weiter, die Auswertung wartet, bis die KI wieder erreichbar ist. Rohdaten werden immer zuerst gespeichert.

## Härtung

Die Kommandozeile (`build_args`) enthält:

| Option | Wirkung |
|---|---|
| `--tools ""` und `--disallowedTools ...` | keine eingebauten Werkzeuge (Bash, Lesen, Schreiben, Web, Agenten) |
| `--strict-mcp-config --mcp-config '{"mcpServers":{}}'` | keine MCP-Server, aus keiner Quelle |
| `--setting-sources ""` | keine Nutzer-, Projekt- oder lokalen Einstellungen, keine Hooks daraus |
| `--disable-slash-commands` | keine Skills und Befehle |
| `--permission-mode dontAsk` | alles, was eine Freigabe bräuchte, wird abgelehnt |
| `--no-session-persistence` | nichts wird auf die Platte geschrieben |
| `--system-prompt` | ersetzt die Standardanweisung (kein Programmierassistent, keine CLAUDE.md) |

Dazu startet der Aufruf in einem leeren temporären Verzeichnis, mit diesem als `HOME` und mit einer Mindestumgebung (`PATH`, Token). `ANTHROPIC_API_KEY` wird nie weitergegeben, sonst würde die CLI pro Token abrechnen. `--bare` wird bewusst nicht benutzt, es ignoriert das Abo-Token. Die Eingabe geht über stdin, nie über die Argumente (sichtbar in der Prozessliste).

Nachweis im Test: `test_installed_cli_starts_with_no_tools_no_mcp_no_commands` startet die echte CLI (falls installiert) und prüft in ihrer Init-Meldung, dass `tools`, `mcp_servers`, `slash_commands` und `skills` leer sind. Die Optionen wurden gegen `claude --help` (Version 2.1) geprüft. Bei einem Update der CLI diesen Test und die Doku von Claude Code erneut durchgehen.

## Selbstüberwachung

Die Quelle `llm` meldet jeden Aufruf: Erfolg oder einen festen Fehlertext (Token, Rate-Limit, Schema, Aufruf). Es gibt keinen festen Takt, die erwartete Stille beträgt 30 Tage. Inhalte und Token gelangen nie in die Meldung.
