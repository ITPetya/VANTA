#!/usr/bin/env bash
# Updates the VANTA server in one step: fetch code, rebuild the images (only changed layers),
# restart what changed, check health. Usage: vanta-server-update
set -euo pipefail

VANTA_DIR="${VANTA_DIR:-/srv/vanta}"
cd "$VANTA_DIR"
DC=(docker compose --env-file .env -f deploy/docker-compose.yml)
start=$(date +%s)

before=$(git rev-parse HEAD)
git pull --ff-only
after=$(git rev-parse HEAD)
if [ "$before" = "$after" ] && [ "${1:-}" != "--force" ]; then
  echo "Schon aktuell ($(git rev-parse --short HEAD)). Mit --force trotzdem neu bauen."
  exit 0
fi
echo "Änderungen: $(git log --oneline "$before..$after" | wc -l) Commits"
git diff --stat "$before" "$after" -- pyproject.toml deploy/ | tail -1 || true

# BuildKit reuses unchanged layers: a code change only rebuilds the last small layer.
DOCKER_BUILDKIT=1 "${DC[@]}" build
# Only containers whose image or configuration changed are recreated.
"${DC[@]}" up -d --remove-orphans

echo "Warte auf die Schnittstelle ..."
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/internal/health >/dev/null 2>&1; then
    echo "Fertig in $(( $(date +%s) - start )) s. Stand: $(git log -1 --format='%h %s')"
    exit 0
  fi
  sleep 2
done
echo "Die Schnittstelle antwortet nicht. Logs: ${DC[*]} logs --tail 50 api"
exit 1
