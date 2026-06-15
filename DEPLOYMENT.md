# Donovian ATC + Air-Defense — Deployment Guide

Offline training stack for the cyber-range. Two roles, normally on two VMs on
the same isolated network:

```
   ATC host (/opt/atc)                         AD host (/opt/ads)
  ┌──────────────────────┐    air picture     ┌──────────────────────┐
  │ atc_debian9_v3.py     │  HTTP  ───────────▶│ air_defense_sim.py    │
  │  web display  :8888    │  /data/aircraft    │  PVO console  :9090    │
  │  inject port  :30001   │◀───────────────┐   │  S-300 x3 sites        │
  │ inject_traffic.py      │  kill feedback  │   │  (Columbia/Orangeburg/ │
  │  (training raids)       │  {delete:true}  └───│   Aiken)               │
  └──────────────────────┘   tcp/30001           └──────────────────────┘
```

Data flow: the injector pushes fake tracks into the ATC → the AD sim pulls the
ATC picture → when a site eliminates a target it signals the ATC to remove it →
the ATC drops it and the injector stops resimulating it. Everything is offline,
standard-library Python, and Firefox-52 compatible.

> **Training use only.** Donovia is a fictional OPFOR construct. The air-defense
> sim uses notional game values to teach engagement *saturation*; it is not a
> real weapon model.

## Package contents

```
deploy.sh                 installer (creates /opt dirs + systemd services)
atc_debian9_v3.py         ATC display + injection server
inject_traffic.py         fake-traffic generator (waves, lifecycle, kill-aware)
air_defense_sim.py        S-300 air-defense console + CLI
scenario_example.jsonl    sample scripted scenario for the injector
leaflet/                  Leaflet JS/CSS (served locally)
offline_maps.tar          map tiles z8-13 (extracted to /opt/atc/offline_maps)
DEPLOYMENT.md             this guide
ATC_V3_SETUP.md           detailed operation reference (CLI, wire formats, etc.)
```

## Prerequisites

Debian 9 with `python3` (3.5+, ships by default) and `systemd`. Firefox 52 on
whatever workstation views the consoles. No packages to install, no internet.

## Deploy

Copy the extracted package to each host, then run `deploy.sh` as root with the
role. It creates the `/opt` directory, installs files, extracts the map tiles,
writes the systemd unit(s), and enables + starts the service.

**ATC host:**
```bash
sudo ATC_LAT=33.5557 ATC_LON=-81.7194 ATC_SITE="AIKEN, DONOVIA" ./deploy.sh atc
```

**Air-defense host** (point it at the ATC's IP):
```bash
sudo ATC_IP=172.17.4.105 ./deploy.sh ads
```

**Single box (both roles, for a self-contained demo):**
```bash
sudo ./deploy.sh all
```

After it runs it prints the console URLs and the service status.

### Configuration variables

Override any of these by setting them in front of the command (as above):

| Variable | Default | Used by | Meaning |
|---|---|---|---|
| `ATC_LAT` / `ATC_LON` | 33.5557 / -81.7194 | atc | scope center |
| `ATC_ZOOM` | 11 | atc | initial map zoom |
| `ATC_SITE` | AIKEN, DONOVIA | atc | header site label |
| `ATC_SIM` | 0 | atc | ambient sim aircraft (0 = injected only) |
| `ATC_HTTP_PORT` | 8888 | both | ATC web port |
| `ATC_INJECT_PORT` | 30001 | both | ATC injection + kill-feedback port |
| `ATC_KILL_MEMORY` | 900 | atc | seconds to keep an eliminated track removed |
| `ATC_IP` | 127.0.0.1 | ads | ATC address the AD host connects to |
| `ADS_HTTP_PORT` | 9090 | ads | AD console web port |
| `WITH_TRAFFIC` | 0 | atc | `1` = also enable the traffic-generator service |
| `TRAFFIC_COUNT` | 8 | atc | seed aircraft for that service |
| `SVC_USER` | donovia | both | unprivileged service account |
| `ATC_DIR` / `ADS_DIR` | /opt/atc, /opt/ads | both | install locations |

## Verify

```bash
systemctl status atc        # on the ATC host
systemctl status ads        # on the AD host
curl http://localhost:8888/data/aircraft.json     # ATC feed (on ATC host)
curl http://localhost:9090/health                 # AD console (on AD host)
```

Then open Firefox 52:

- ATC display: `http://<atc-ip>:8888/`
- AD console:  `http://<ad-ip>:9090/` — the header `LINK: ATC FEED` should show **UP**.

Tip: for a better fit, set Firefox's per-site zoom to ~80% (Ctrl `-`); FF52
remembers it per site.

## Run an exercise

The two services run continuously. Drive the scenario from the ATC host:

```bash
cd /opt/atc
# launch a raid: 8 to start, waves of 3-12 every 2-4 min, aging out at ~10 min
sudo -u donovia python3 inject_traffic.py \
  --host 127.0.0.1 --port 30001 --http-port 8888 \
  --lat 33.5557 --lon -81.7194 --count 8
```

(or enable the bundled service: `sudo systemctl start atc-traffic`).

On the AD console, type into the fire-control terminal — e.g. `status`,
`free all`, `channels all 1` to force saturation, `reload all`, `hold EYK`.
See ATC_V3_SETUP.md for the full command list and the saturation/kill-feedback
walkthrough.

## Manage services

```bash
systemctl restart atc | ads | atc-traffic
systemctl stop    atc | ads | atc-traffic
systemctl disable atc | ads
journalctl -u atc -f        # live logs
journalctl -u ads -f
```

Re-running `deploy.sh` is safe (idempotent): it refreshes files and unit
definitions and restarts the service.

## Uninstall

```bash
sudo systemctl disable --now atc atc-traffic ads 2>/dev/null
sudo rm -f /etc/systemd/system/atc.service \
           /etc/systemd/system/atc-traffic.service \
           /etc/systemd/system/ads.service
sudo systemctl daemon-reload
sudo rm -rf /opt/atc /opt/ads
sudo userdel donovia 2>/dev/null
```

## Troubleshooting

- **AD console `LINK: DOWN`** — the AD host can't reach the ATC. From the AD
  host: `curl http://<atc-ip>:8888/data/aircraft.json`. Check `ATC_IP` and any
  firewall on tcp/8888.
- **Kills don't disappear from the ATC** — confirm the AD service points
  `--inject-port` at the ATC's injection port (30001) and that port is
  reachable from the AD host.
- **Map area dark / few tiles** — the bundled tiles cover the Augusta/Aiken
  region (z8-13); elsewhere the blank-tile fallback is used (rings + tracks
  still render). Add tiles under `/opt/atc/offline_maps/{z}/{x}/{y}.png`.
- **Service won't start** — `journalctl -u atc -e` (or `-u ads`). A common
  cause is a port already in use; change `ATC_HTTP_PORT` / `ADS_HTTP_PORT` and
  re-run `deploy.sh`.
- **Won't bind low ports** — all defaults are >1024, so the unprivileged
  `donovia` user is sufficient; no root needed at runtime.
