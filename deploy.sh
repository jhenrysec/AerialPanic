#!/usr/bin/env bash
#
# deploy.sh - install the Donovian ATC / Air-Defense training stack into /opt
#             and create + enable + start the relevant systemd services.
#
# Roles:
#   atc   ATC display + injection (atc_debian9_v3.py, inject_traffic.py, assets)
#   ads   Air-defense simulation console (air_defense_sim.py)
#   all   Both on one box (single-VM demo)
#
# Usage (run as root, from the extracted package directory):
#   sudo ./deploy.sh atc
#   sudo ATC_IP=172.17.4.105 ./deploy.sh ads
#   sudo ./deploy.sh all
#
# All settings below can be overridden with environment variables, e.g.:
#   sudo ATC_LAT=33.55 ATC_LON=-81.72 ATC_SITE="AIKEN, DONOVIA" ./deploy.sh atc
#
set -euo pipefail

# ------------------------------------------------------------------ config ---
ATC_DIR="${ATC_DIR:-/opt/atc}"
ADS_DIR="${ADS_DIR:-/opt/ads}"
SVC_USER="${SVC_USER:-donovia}"          # unprivileged service account

# ATC scope / display
ATC_LAT="${ATC_LAT:-33.5557}"            # Aiken, SC area
ATC_LON="${ATC_LON:--81.7194}"
ATC_ZOOM="${ATC_ZOOM:-11}"
ATC_SITE="${ATC_SITE:-AIKEN, DONOVIA}"
ATC_SIM="${ATC_SIM:-20}"                  # ambient sim aircraft (0 = injected only)
ATC_HTTP_PORT="${ATC_HTTP_PORT:-8888}"
ATC_INJECT_PORT="${ATC_INJECT_PORT:-30001}"
ATC_KILL_MEMORY="${ATC_KILL_MEMORY:-900}"

# Air-defense console
ATC_IP="${ATC_IP:-127.0.0.1}"            # where the ADS host reaches the ATC
ADS_HTTP_PORT="${ADS_HTTP_PORT:-9090}"

# Optional continuous traffic generator service (instructor usually runs by hand)
WITH_TRAFFIC="${WITH_TRAFFIC:-0}"
TRAFFIC_COUNT="${TRAFFIC_COUNT:-8}"

PY="$(command -v python3 || true)"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ------------------------------------------------------------------ helpers --
say()  { printf '\033[1;36m[deploy]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[deploy]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[deploy] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

require_root() { [ "$(id -u)" -eq 0 ] || die "run as root (sudo $0 $*)"; }

ensure_user() {
  if ! id -u "$SVC_USER" >/dev/null 2>&1; then
    say "creating service user '$SVC_USER'"
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER" \
      || useradd --system --shell /bin/false "$SVC_USER"
  fi
}

copy_in() {  # copy_in <src> <dst>
  install -D -m 0644 "$1" "$2"
}

# ------------------------------------------------------------------ ATC -------
deploy_atc() {
  say "deploying ATC into $ATC_DIR"
  mkdir -p "$ATC_DIR/leaflet"
  [ -f "$SRC/atc_debian9_v3.py" ] || die "atc_debian9_v3.py not found next to deploy.sh"
  copy_in "$SRC/atc_debian9_v3.py" "$ATC_DIR/atc_debian9_v3.py"
  copy_in "$SRC/inject_traffic.py" "$ATC_DIR/inject_traffic.py"
  [ -f "$SRC/scenario_example.jsonl" ] && copy_in "$SRC/scenario_example.jsonl" "$ATC_DIR/scenario_example.jsonl" || true
  copy_in "$SRC/leaflet/leaflet.js"  "$ATC_DIR/leaflet/leaflet.js"
  copy_in "$SRC/leaflet/leaflet.css" "$ATC_DIR/leaflet/leaflet.css"

  if [ ! -d "$ATC_DIR/offline_maps" ]; then
    if [ -f "$SRC/offline_maps.tar" ]; then
      say "extracting offline map tiles"
      tar -xf "$SRC/offline_maps.tar" -C "$ATC_DIR"
    else
      warn "offline_maps.tar not found - map will use the blank-tile fallback"
    fi
  fi

  chown -R "$SVC_USER":"$SVC_USER" "$ATC_DIR"

  say "writing /etc/systemd/system/atc.service"
  cat > /etc/systemd/system/atc.service <<EOF
[Unit]
Description=Donovian ATC display (LazyTortus)
After=network.target

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=$ATC_DIR
ExecStart=$PY $ATC_DIR/atc_debian9_v3.py \\
  --http-port $ATC_HTTP_PORT --adsb-port $ATC_INJECT_PORT \\
  --lat $ATC_LAT --lon $ATC_LON --zoom $ATC_ZOOM \\
  --site "$ATC_SITE" --sim $ATC_SIM --kill-memory $ATC_KILL_MEMORY
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  # optional continuous-traffic service (installed; enabled only if requested)
  say "writing /etc/systemd/system/atc-traffic.service"
  cat > /etc/systemd/system/atc-traffic.service <<EOF
[Unit]
Description=Donovian ATC traffic generator (training raids)
After=atc.service
Requires=atc.service

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=$ATC_DIR
ExecStart=$PY $ATC_DIR/inject_traffic.py \\
  --host 127.0.0.1 --port $ATC_INJECT_PORT --http-port $ATC_HTTP_PORT \\
  --lat $ATC_LAT --lon $ATC_LON --count $TRAFFIC_COUNT
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable --now atc.service
  if [ "$WITH_TRAFFIC" = "1" ]; then
    systemctl enable --now atc-traffic.service
  else
    say "atc-traffic.service installed but NOT started (set WITH_TRAFFIC=1 to auto-start,"
    say "  or run it by hand:  systemctl start atc-traffic)"
  fi
}

# ------------------------------------------------------------------ ADS -------
deploy_ads() {
  say "deploying Air-Defense sim into $ADS_DIR"
  mkdir -p "$ADS_DIR"
  [ -f "$SRC/air_defense_sim.py" ] || die "air_defense_sim.py not found next to deploy.sh"
  copy_in "$SRC/air_defense_sim.py" "$ADS_DIR/air_defense_sim.py"
  chown -R "$SVC_USER":"$SVC_USER" "$ADS_DIR"

  say "writing /etc/systemd/system/ads.service"
  cat > /etc/systemd/system/ads.service <<EOF
[Unit]
Description=Donovian PVO Air-Defense Sim (S-300PMU-2 Favorit)
After=network.target

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=$ADS_DIR
ExecStart=$PY $ADS_DIR/air_defense_sim.py \\
  --atc http://$ATC_IP:$ATC_HTTP_PORT --port $ADS_HTTP_PORT \\
  --inject-port $ATC_INJECT_PORT
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable --now ads.service
}

# ------------------------------------------------------------------ main ------
ROLE="${1:-}"
require_root "$ROLE"
[ -n "$PY" ] || die "python3 not found (Debian 9 ships 3.5; install python3)"

case "$ROLE" in
  atc) ensure_user; deploy_atc ;;
  ads) ensure_user; deploy_ads ;;
  all) ensure_user; deploy_atc; deploy_ads ;;
  *)   die "usage: $0 {atc|ads|all}" ;;
esac

echo
say "done. status:"
for s in atc atc-traffic ads; do
  if systemctl list-unit-files | grep -q "^${s}.service"; then
    state="$(systemctl is-active "${s}.service" 2>/dev/null || true)"
    printf '   %-14s %s\n' "${s}.service" "$state"
  fi
done
echo
IP_HINT="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -n "${IP_HINT:-}" ] || IP_HINT="<this-host-ip>"
case "$ROLE" in
  atc|all) say "ATC display : http://$IP_HINT:$ATC_HTTP_PORT/   (inject on tcp/$ATC_INJECT_PORT)";;
esac
case "$ROLE" in
  ads|all) say "AD console  : http://$IP_HINT:$ADS_HTTP_PORT/   (feed from http://$ATC_IP:$ATC_HTTP_PORT)";;
esac
say "logs: journalctl -u atc -f   |   journalctl -u ads -f"
