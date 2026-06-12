# AerialPanic

**An offline, air-gapped tactical ATC + air-defense training stack for cyber-range exercises.**

AerialPanic is a self-contained simulation environment built for a fictional
OPFOR ("Donovian") cyber-defense scenario. It pairs an offline air-traffic-control
display with a downstream S-300-style air-defense console, and is designed to
teach how a compromised or flooded air picture degrades downstream targeting —
the **saturation** problem — in a fully isolated lab.

It runs on legacy, locked-down infrastructure: **Debian 9**, **Firefox 52**,
**standard-library Python 3.5+**, **no internet**, and **no third-party packages**.

> ### Training use only
> "Donovia" is a fictional OPFOR training construct. The air-defense component is
> a **simulation / visualization** — every engagement value (channels, range,
> salvo, reaction delay, Pk, flyout, inventory) is a notional game parameter
> chosen to teach the saturation concept. It is **not** a real weapon model,
> doctrine, or specification, and nothing here transmits over RF. For classroom
> and cyber-range use in an isolated network.

---

## What it does

- **ATC display** — a Leaflet map (tiles served locally) showing live aircraft
  tracks, range rings, and bearing spokes, with a tactical sidebar contact list.
- **Traffic injection** — fake air traffic is pushed into the ATC over TCP, with
  realistic flight paths, arrival waves, and aircraft that age out of the sector.
- **Air-defense simulation** — a Soviet-style PVO console with a canvas radar
  scope (PPI), three notional S-300PMU-2 "Favorit" sites, animated detection /
  launch / intercept sequences, and a **student CLI** to modify the firing
  sequence live.
- **Closed-loop feedback** — when a site eliminates a target, it signals the ATC
  to remove that track; the ATC drops it and the injector stops re-simulating it,
  so destroyed aircraft stay gone and the incoming raid is attrited.

## Architecture

```
   ATC host (/opt/atc)                         AD host (/opt/ads)
  +----------------------+    air picture     +----------------------+
  | atc_debian9_v3.py    |  HTTP  ----------> | air_defense_sim.py   |
  |  web display  :8888   |  /data/aircraft    |  PVO console  :9090  |
  |  inject port  :30001  | <---------------+  |  S-300 x3 sites      |
  | inject_traffic.py     |  kill feedback  |  |  Columbia/Orangeburg/|
  |  (training raids)     |  {delete:true}  +--|  Aiken, SC           |
  +----------------------+   tcp/30001          +----------------------+
```

The two roles normally run on two VMs on the same isolated network; a single-box
mode is supported for self-contained demos.

## Components

| File | Role |
|---|---|
| `atc_debian9_v3.py` | ATC web display + injection server (JSON + ADS-B AVR), kill memory |
| `inject_traffic.py` | Fake-traffic generator: realistic flight, arrival waves, lifecycle, kill-aware |
| `air_defense_sim.py` | PVO air-defense console: PPI scope, 3 sites, engagement sim, fire-control CLI |
| `deploy.sh` | Idempotent installer — `/opt` layout + systemd services |
| `scenario_example.jsonl` | Sample scripted injection scenario |
| `leaflet/` | Leaflet JS/CSS, served locally (no CDN) |
| `offline_maps.tar` | Map tiles (z8-13), extracted to `/opt/atc/offline_maps` |
| `DEPLOYMENT.md` | Deployment guide (hosts, services, config, troubleshooting) |
| `ATC_V3_SETUP.md` | Operation reference (wire formats, AD CLI, walkthroughs) |

## Requirements

- Debian 9 with `python3` (3.5+, ships by default) and `systemd`
- Firefox 52 on the viewing workstation
- No internet, no pip installs, no external assets

## Quick start

Extract the package on each host and run the installer as root with the role.
It creates the `/opt` directory, installs files, extracts map tiles, writes the
systemd unit(s), and enables + starts the service.

```bash
# ATC host
sudo ATC_LAT=33.5557 ATC_LON=-81.7194 ATC_SITE="AIKEN, DONOVIA" ./deploy.sh atc

# Air-defense host (point at the ATC's IP)
sudo ATC_IP=172.17.4.105 ./deploy.sh ads

# or both on one box
sudo ./deploy.sh all
```

Then open Firefox 52:

- **ATC display:** `http://<atc-ip>:8888/`
- **AD console:** `http://<ad-ip>:9090/` (header `LINK: ATC FEED` should read **UP**)

To run without installing, just launch the scripts directly from a working copy:

```bash
python3 atc_debian9_v3.py --lat 33.5557 --lon -81.7194 --site "AIKEN, DONOVIA"
python3 air_defense_sim.py --atc http://<atc-ip>:8888 --demo   # --demo = self-contained
```

## Injecting traffic

Two newline-delimited wire formats are accepted on tcp/30001, auto-detected per line:

**JSON** (simple, exact):
```json
{"icao":"AE1101","callsign":"VIPER01","lat":33.75,"lon":-81.7,"altitude":25000,"speed":420,"heading":270,"type":"military"}
```
`{"icao":"AE1101","delete":true}` removes a track.

**ADS-B AVR** (Mode-S DF17, dump1090-compatible):
```
*8D4840D6202CC371C32CE0576098;
```

Or use the generator for a continuous, realistic raid (waves of 3-12 arrivals
every 2-4 minutes, aircraft aging out at ~10 minutes):

```bash
python3 inject_traffic.py --host 127.0.0.1 --port 30001 --http-port 8888 \
  --lat 33.5557 --lon -81.7194 --count 8
```

## Air-defense fire-control CLI

Type into the console's terminal panel. Site keys: `KOL` Columbia, `ORG`
Orangeburg, `EYK` Aiken (or `all`).

```
status                         overall picture
mode  <site|all> <hold|tight|free>     ROE: none / military only / all
channels <site|all> <n>        engagement channels  (the saturation knob)
salvo <site|all> <n>           missiles per target
reaction <site|all> <sec>      detect -> commit firing delay
pk <site|all> <0..1>           kill probability (game)
priority <site|all> <nearest|military|fastest|highest>
arm|safe, free|tight|hold, reload, reset, help
```

Saturation demo: `channels all 1`, `free all`, then start a heavy injection
wave and watch the sites flip to `SATURATED` (PEREGRUZKA) as targets leak through.

## Design notes

- **Offline by construction** — Leaflet and map tiles are served from disk;
  the air-defense scope is drawn entirely on `<canvas>` (no tiles needed). No
  runtime request ever leaves the host.
- **Firefox 52 compatible** — client JS is ES5 only (no arrow functions,
  template literals, object spread, optional chaining); rotation/animation use
  HTML/canvas, not CSS transforms on SVG (unsupported before FF55).
- **Zero dependencies** — pure Python standard library; single-file services;
  threaded HTTP so map-tile loads never block the track poll.

## Repository layout

```
AerialPanic/
|-- atc_debian9_v3.py
|-- inject_traffic.py
|-- air_defense_sim.py
|-- deploy.sh
|-- scenario_example.jsonl
|-- leaflet/
|   |-- leaflet.js
|   `-- leaflet.css
|-- offline_maps.tar
|-- DEPLOYMENT.md
|-- ATC_V3_SETUP.md
`-- README.md
```

## License

Provided as training material for isolated cyber-range / classroom use. See the
repository for license terms.
