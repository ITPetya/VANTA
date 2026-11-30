#!/usr/bin/env bash
# Collects a redacted status report of the VANTA server for a bug issue.
# Usage: vanta-diagnose [service]   (service optional, e.g. mail; default: all)
# Writes /tmp/vanta-diagnose.txt. READ IT BEFORE POSTING: the repository is public.
set -uo pipefail

VANTA_DIR="${VANTA_DIR:-/srv/vanta}"
OUT="/tmp/vanta-diagnose.txt"
SERVICE="${1:-}"
cd "$VANTA_DIR" || { echo "Verzeichnis $VANTA_DIR nicht gefunden"; exit 1; }
DC=(docker compose --env-file .env -f deploy/docker-compose.yml)

redact() {
  sed -E \
    -e 's/sk-ant-[A-Za-z0-9_-]+/[TOKEN]/g' \
    -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/[MAIL]/g' \
    -e 's/[A-Za-z0-9-]+\.ts\.net/[TAILNET]/g' \
    -e 's/(password|passwort|secret|token)([=: ]+)[^ ,;]+/\1\2[ENTFERNT]/Ig' \
    -e 's/\b(10|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.[0-9]+\.[0-9]+(\.[0-9]+)?\b/[LAN-IP]/g'
}

psql_q() {
  "${DC[@]}" exec -T db psql -U vanta -d vanta -A -F ' | ' -c "$1" 2>&1
}

{
  echo "## VANTA Diagnose"
  echo "Zeit: $(date -Iseconds)"
  echo "Commit: $(git rev-parse --short HEAD 2>/dev/null) ($(git log -1 --format=%cs 2>/dev/null))"
  echo
  echo "### Dienste"
  "${DC[@]}" ps --format 'table {{.Service}}\t{{.Status}}' 2>&1
  echo
  echo "### Datenbank-Migration"
  psql_q "SELECT version_num FROM alembic_version;"
  echo
  echo "### Quellen (letzter Erfolg, letzter Fehler)"
  psql_q "SELECT source_key, last_success_at, last_attempt_at, left(coalesce(last_error,''), 200) AS fehler FROM data_sources ORDER BY source_key;"
  echo
  echo "### Letzte Verarbeitungsfehler"
  psql_q "SELECT failed_at, attempt, left(error, 300) FROM job_failures ORDER BY id DESC LIMIT 5;"
  echo
  echo "### Logs (nur Warnungen und Fehler, letzte Stunde)"
  services="${SERVICE:-$("${DC[@]}" config --services 2>/dev/null | grep -v '^db$' | tr '\n' ' ')}"
  for s in $services; do
    lines=$("${DC[@]}" logs --since 1h --no-color "$s" 2>&1 \
      | grep -E -i -A8 'error|exception|traceback|warning|fehler| 5[0-9][0-9] ' | tail -n 60)
    if [ -n "$lines" ]; then
      echo "#### $s"
      echo "$lines"
      echo
    fi
  done
} | redact > "$OUT"

echo "Bericht: $OUT ($(wc -l < "$OUT") Zeilen)"
echo "WICHTIG: Das Repository ist öffentlich. Vor dem Einfügen ins Issue lesen (z. B. mit 'less $OUT')"
echo "und alles Persönliche entfernen (Namen, Betreffzeilen, Gesundheitswerte)."
