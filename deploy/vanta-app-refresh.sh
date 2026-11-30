#!/usr/bin/env bash
# Re-signs and reinstalls VANTA over Wi-Fi before the 7-day signature of the free Apple ID
# runs out. Runs hourly from a systemd timer (deploy/systemd/vanta-app-refresh@.timer) and
# only acts when a refresh is due and the iPhone is reachable in the home network.
#
# Needs: xtool (set up with "xtool auth" for this user), netmuxd as service on
# 127.0.0.1:27015 (deploy/systemd/netmuxd.service), Wi-Fi connections enabled on the iPhone
# (docs/APP-PER-WLAN.md).
#
# Usage:
#   vanta-app-refresh.sh            # refresh if due
#   vanta-app-refresh.sh --force    # refresh now
#   vanta-app-refresh.sh --status   # show last refresh
set -uo pipefail

REPO="${VANTA_REPO:-ITPetya/VANTA}"
MUX="${VANTA_NETMUXD_ADDRESS:-127.0.0.1:27015}"
# A free signature is valid for 7 days. Refreshing after 4 leaves 3 days of retries.
AFTER_DAYS="${VANTA_REFRESH_AFTER_DAYS:-4}"
STATE_DIR="${VANTA_REFRESH_STATE_DIR:-$HOME/.local/state/vanta}"
STAMP="$STATE_DIR/app_refreshed_at"

mkdir -p "$STATE_DIR"
log() { echo "[vanta-app-refresh] $*"; }

last_epoch() { [ -f "$STAMP" ] && date -d "$(cat "$STAMP")" +%s 2>/dev/null || echo 0; }

if [ "${1:-}" = "--status" ]; then
  if [ -f "$STAMP" ]; then
    log "Letzte Erneuerung: $(cat "$STAMP"), gültig bis etwa $(date -d "$(cat "$STAMP") + 7 days" '+%Y-%m-%d %H:%M')"
  else
    log "Noch keine Erneuerung über WLAN."
  fi
  exit 0
fi

if [ "${1:-}" != "--force" ]; then
  age_days=$(( ($(date +%s) - $(last_epoch)) / 86400 ))
  if [ "$age_days" -lt "$AFTER_DAYS" ]; then
    exit 0
  fi
fi

command -v xtool >/dev/null 2>&1 || { log "xtool fehlt"; exit 1; }

if ! USBMUXD_SOCKET_ADDRESS="$MUX" timeout 30 xtool devices 2>/dev/null | grep -q '\[network\]'; then
  log "iPhone nicht im Heimnetz erreichbar, nächster Versuch in einer Stunde."
  exit 0
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
IPA="$WORK/VANTA.ipa"
if ! curl -fsSL -o "$IPA" "https://github.com/$REPO/releases/latest/download/VANTA.ipa"; then
  log "Download der App fehlgeschlagen."
  exit 1
fi

log "Signiere und installiere über WLAN ..."
if USBMUXD_SOCKET_ADDRESS="$MUX" timeout 900 xtool install --network "$IPA"; then
  date -Iseconds > "$STAMP"
  log "Fertig. Gültig bis etwa $(date -d '+7 days' '+%Y-%m-%d %H:%M')."
else
  log "Installation fehlgeschlagen, nächster Versuch in einer Stunde."
  exit 1
fi
