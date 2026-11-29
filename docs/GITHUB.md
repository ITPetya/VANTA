# GitHub-Automatik

Ablauf: Issue mit `@claude bitte umsetzen` starten, Claude arbeitet auf einem Branch `claude/issue-<nummer>-...`, danach erstellt `auto-pr.yml` den Pull Request und startet die Prüfungen. Der Nutzer merged nur noch.

## Einstellungen im Repository

- Secret `CLAUDE_CODE_OAUTH_TOKEN`: Token aus `claude setup-token` (für `claude.yml`).
- Settings > Actions > General > Workflow permissions: "Allow GitHub Actions to create and approve pull requests" aktivieren.

## Pull Requests ohne Freigabe (Secret `PR_TOKEN`)

Erstellt `github-actions[bot]` einen Pull Request, verlangt GitHub für dessen `pull_request`-Läufe eine Freigabe ("Approve workflows to run"). Mit einem eigenen Token erstellt stattdessen der Inhaber den Pull Request, und die Prüfungen laufen sofort.

1. GitHub > Settings (des Kontos) > Developer settings > Personal access tokens > **Fine-grained tokens** > Generate new token.
2. Name `VANTA PR`, Ablauf nach Wunsch (z. B. 1 Jahr, Erinnerung im Kalender setzen).
3. Repository access: **Only select repositories**, nur `VANTA`.
4. Permissions: **Pull requests: Read and write**, **Contents: Read-only** (Metadata wird automatisch gesetzt). Nichts weiter.
5. Token kopieren, dann im Repository: Settings > Secrets and variables > Actions > New repository secret, Name `PR_TOKEN`.

Fehlt `PR_TOKEN` oder ist er abgelaufen, funktioniert alles wie vorher: die Prüfungen werden per `workflow_dispatch` gestartet und erscheinen grün im Pull Request; die zusätzlichen Läufe mit "Freigabe nötig" können ignoriert werden.
