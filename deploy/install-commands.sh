#!/usr/bin/env bash
# Makes the VANTA commands available everywhere on the server (run once, and again after
# new commands were added): vanta-server-update, vanta-diagnose, vanta-netcheck,
# vanta-app-update, vanta-app-refresh.
set -euo pipefail
VANTA_DIR="${VANTA_DIR:-/srv/vanta}"
for name in server-update diagnose netcheck app-update app-refresh; do
  src="$VANTA_DIR/deploy/vanta-$name.sh"
  [ -f "$src" ] || continue
  sudo ln -sf "$src" "/usr/local/bin/vanta-$name"
  echo "vanta-$name -> $src"
done
