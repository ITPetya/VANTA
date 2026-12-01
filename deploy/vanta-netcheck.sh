#!/usr/bin/env bash
# Shows what the VANTA server can reach in the home network (SECURITY.md, rule 7).
# Expected result after docs/NETZ.md: nothing except the explicitly allowed connections.
#
# Usage: vanta-netcheck [host ...]
#   host            additional home network devices to probe (NAS, printer, ...)
# Environment:
#   VANTA_HOME_NET        home network as CIDR (default: derived from the default route)
#   VANTA_NETCHECK_ALLOW  allowed "host:port" pairs, space separated (default: <router>:53)
#   VANTA_NETCHECK_PORTS  ports to probe (default: common admin, file and web ports)
#   VANTA_DIR             project directory for the container check (default: /srv/vanta)
# Exit code: 0 = nothing unexpected reachable, 1 = unexpected connection found, 2 = no network found.
# Only opens plain TCP connections (no data is sent). Does not change anything.
set -uo pipefail

VANTA_DIR="${VANTA_DIR:-/srv/vanta}"
PORTS="${VANTA_NETCHECK_PORTS:-21 22 23 53 80 111 139 443 445 515 631 873 2049 3389 5000 5001 5900 8000 8080 8123 8443 9000 9100 62078}"
TIMEOUT_S=2

GW="$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="via"){print $(i+1); exit}}')"
IFACE="$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')"
if [ -z "$GW" ] || [ -z "$IFACE" ]; then
  echo "Keine Standardroute gefunden, Netz nicht ermittelbar." >&2
  exit 2
fi
NET="${VANTA_HOME_NET:-$(ip -4 route show dev "$IFACE" scope link 2>/dev/null | awk 'NR==1{print $1}')}"
ALLOW=" ${VANTA_NETCHECK_ALLOW:-$GW:53} "

# Targets: router, devices the server already knows (neighbour table), extra hosts from the command line.
mapfile -t TARGETS < <(
  {
    echo "$GW"
    ip -4 neigh show dev "$IFACE" 2>/dev/null | awk '$NF!="FAILED" && $NF!="INCOMPLETE"{print $1}'
    for h in "$@"; do echo "$h"; done
  } | sort -uV
)

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

probe() { # probe <host> <port> -> exit 0 if the TCP connection succeeds
  timeout "$TIMEOUT_S" bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null
}

echo "## VANTA Netzprüfung"
echo "Zeit: $(date -Iseconds)"
echo "Schnittstelle: $IFACE, Heimnetz: ${NET:-unbekannt}, Router: $GW"
echo "Erlaubt: ${ALLOW// /  }"
echo "Geprüfte Geräte: ${#TARGETS[@]}, Ports je Gerät: $(wc -w <<<"$PORTS")"
echo

echo "### Host (Server selbst)"
for t in "${TARGETS[@]}"; do
  for p in $PORTS; do
    ( if probe "$t" "$p"; then echo "$t:$p" >"$TMP/host.$t.$p"; fi ) &
  done
  wait
done

UNEXPECTED=0
report() { # report <label> <file-prefix>
  local found=0 f hp
  for f in "$TMP"/"$2".*; do
    [ -e "$f" ] || continue
    hp="$(cat "$f")"
    found=1
    if [[ "$ALLOW" == *" $hp "* ]]; then
      echo "  erlaubt:     $hp"
    else
      echo "  ERREICHBAR:  $hp"
      UNEXPECTED=1
    fi
  done
  [ "$found" -eq 0 ] && echo "  nichts erreichbar"
  return 0
}
report host host
echo

echo "### Container (Docker-Netz, Weg über DOCKER-USER)"
if [ -d "$VANTA_DIR" ] && command -v docker >/dev/null 2>&1; then
  cd "$VANTA_DIR" || exit 2
  DC=(docker compose --env-file .env -f deploy/docker-compose.yml)
  # Probe from inside a container of the VANTA network (the image already contains Python).
  CODE='
import socket, sys
for h in sys.argv[2].split(","):
    for p in sys.argv[1].split(","):
        s = socket.socket(); s.settimeout(2)
        try:
            s.connect((h, int(p))); print(h + ":" + p)
        except OSError:
            pass
        finally:
            s.close()
'
  OUT="$(timeout 600 "${DC[@]}" run --rm --no-deps -T --entrypoint python api -c "$CODE" \
    "${PORTS// /,}" "$(IFS=,; echo "${TARGETS[*]}")" 2>/dev/null)"
  RC=$?
  if [ $RC -ne 0 ] && [ -z "$OUT" ]; then
    echo "  Containerprüfung nicht möglich (Image nicht gebaut oder Docker nicht erreichbar)."
  else
    i=0
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      echo "$line" >"$TMP/cont.$i"
      i=$((i + 1))
    done <<<"$OUT"
    # Containers are only allowed to use the router for DNS.
    report container cont
  fi
else
  echo "  übersprungen ($VANTA_DIR oder docker nicht vorhanden)."
fi
echo

if [ "$UNEXPECTED" -eq 0 ]; then
  echo "Ergebnis: OK, nichts Unerwartetes erreichbar."
  echo "Hinweis: Geprüft werden nur der Router, bekannte Nachbargeräte und angegebene Hosts (z. B. vanta-netcheck 172.16.0.20)."
  exit 0
fi
echo "Ergebnis: ACHTUNG, der Server erreicht Geräte im Heimnetz. Regeln prüfen: docs/NETZ.md"
exit 1
