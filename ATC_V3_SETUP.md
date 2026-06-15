# Offline Tactical ATC — v3 Setup & Operation

A fully air-gapped air-traffic-control display with fake-traffic injection on
**tcp/30001**. Standard-library Python only, Leaflet + map tiles served
locally, and a client page written to run in **Firefox 52** on **Debian 9**.
No part of this system contacts the internet at runtime.

## Files

Place these together in one directory on the offline host:

```
atc_debian9_v3.py        # the ATC server (web display + injection port)
inject_traffic.py        # turnkey fake-traffic generator/injector
scenario_example.jsonl   # optional canned scenario for the injector
leaflet/                 # leaflet.js + leaflet.css  (already in the repo)
offline_maps/            # {z}/{x}/{y}.png tiles  (extract from offline_maps.tar)
```

Extract the bundled tiles once:

```bash
tar xf offline_maps.tar      # creates ./offline_maps/  (zoom 8–13)
```

The bundled tile set covers the Atlanta/Augusta region. Tiles that are missing
are served as a transparent PNG, so the scope still works — range rings, grid,
and all tracks render with or without a basemap.

## Run the server

```bash
python3 atc_debian9_v3.py \
    --lat 33.4734 --lon -82.0105 --zoom 11 \
    --site "FORT GORDON" --sim 0
```

Useful flags:

- `--lat / --lon / --zoom` — scope center and initial zoom.
- `--sim N` — N ambient simulated aircraft orbiting the site (`0` = injected
  traffic only; best for controlled scenarios).
- `--http-port` (default `8888`) — web display port.
- `--adsb-port` (default `30001`) — injection port.
- `--timeout` (default `30`) — seconds before a silent track is dropped.
- `--title / --subtitle / --site` — header labels.

Then on the same VM open Firefox 52 to:

```
http://localhost:8888/
```

(or `http://<vm-ip>:8888/` from another host on the offline network).

## Inject fake traffic (tcp/30001)

Generated traffic that moves realistically (dead-reckoned from heading + speed):

```bash
# Continuous traffic: 8 to start, then waves of 3-12 new arrivals every
# 2-4 minutes; each aircraft loiters then departs and disappears at ~10 min.
python3 inject_traffic.py --host 127.0.0.1 --port 30001 \
    --lat 33.4734 --lon -82.0105 --count 8

# only military, faster, tighter dispersion
python3 inject_traffic.py --count 6 --type military --spread 0.25 --rate 0.5

# place tracks once and exit (no waves, no aging)
python3 inject_traffic.py --count 8 --once

# replay a canned scenario, looping
python3 inject_traffic.py --scenario scenario_example.jsonl --loop
```

Continuous-traffic controls (defaults shown):

- `--count 8` — aircraft present at startup.
- `--wave-min 3 --wave-max 12` — new arrivals per wave.
- `--wave-interval-min 120 --wave-interval-max 240` — seconds between waves (2-4 min).
- `--life 600` — total time (seconds) each aircraft is up before it departs the
  sector and disappears (~10 min; varies +/-15% per aircraft).
- `--max 60` — population cap so waves can't run away.

Ctrl+C on the injector cleanly removes the tracks it created.

### Wire format

The port accepts two newline-delimited formats on the **same socket**,
auto-detected per line:

**1. JSON (recommended).** One object per line, ending in `\n`:

```json
{"icao":"AE1101","callsign":"VIPER01","lat":33.75,"lon":-84.39,"altitude":25000,"speed":420,"heading":270,"type":"military"}
```

| Field | Aliases | Notes |
|---|---|---|
| `icao` | `hex` | 6-hex ID, required |
| `callsign` | `flight` | display label |
| `lat`, `lon` | | decimal degrees |
| `altitude` | `alt` | feet |
| `speed` | `gs` | knots |
| `heading` | `track` | degrees (icon rotates to this) |
| `type` | | `military` / `civilian` / `unknown` (sets color) |
| `squawk` | | optional |
| `delete` | | `{"icao":"AE1101","delete":true}` drops the track now |

Color coding on the scope: military = amber, civilian = green, unknown = cyan.

Inject a single track by hand with no extra tooling:

```bash
printf '{"icao":"AE2001","callsign":"SABER1","lat":33.5,"lon":-82.0,"altitude":12000,"speed":300,"heading":90,"type":"military"}\n' \
  | nc 127.0.0.1 30001
```

**2. ADS-B AVR (Mode-S DF17)** for radio-realism / `dump1090` compatibility:

```
*8D4840D6202CC371C32CE0576098;\n
```

This is the format the repo's `send_traffic.py` / `adsbsend.py` already emit, so
those still work unchanged. Note: a track only appears once a *position* frame
is received, and an ADS-B position needs a matched even/odd CPR frame pair —
that is normal ADS-B behavior. For scripted training, JSON is simpler and exact.

## Downstream air-defense simulation (`air_defense_sim.py`)

A companion console that **receives the air picture from the ATC** and drives a
notional three-site S-300PMU-2 "Favorit" engagement simulation — a Soviet-style
PPI radar scope with live sweep/track/missile/intercept animations, per-site
status panels, and a student **fire-control CLI**. Sites are Columbia,
Orangeburg, and Aiken, SC.

This is a **training simulation only** — all engagement values (channels, range,
salvo, reaction delay, Pk, flyout, inventory) are notional game parameters
chosen to teach the **saturation** concept, not a real weapon model. The
exercise point: flood the ATC with phantom tracks (via `inject_traffic.py`) and
watch the limited engagement channels saturate so targets "leak" through —
illustrating how a cyber attack on the upstream air picture degrades downstream
targeting.

Run it on a **separate device** on the same LAN, pointed at the ATC:

```bash
# on the air-defense host:
python3 air_defense_sim.py --atc http://172.17.4.105:8888 --port 9090
# then open Firefox 52 to  http://<ad-host>:9090/

# standalone demo (self-generated inbound raid, no ATC needed):
python3 air_defense_sim.py --demo --port 9090
```

It is self-contained (stdlib only, no external assets, no map tiles needed —
the scope is drawn on a canvas) and Firefox-52 safe.

### Fire-control CLI (type into the terminal panel)

Site keys: `KOL` Columbia, `ORG` Orangeburg, `EYK` Aiken (or `all`).

| Command | Effect |
|---|---|
| `status` / `site <KEY>` | overall picture / one site's detail |
| `mode <KEY\|all> <hold\|tight\|free>` | ROE: engage none / military only / all in range |
| `channels <KEY\|all> <n>` | engagement channels — **the saturation knob** |
| `salvo <KEY\|all> <n>` | missiles per target |
| `interval <KEY\|all> <sec>` | delay between salvo rounds |
| `reaction <KEY\|all> <sec>` | detect→commit firing delay |
| `range <KEY\|all> <nm>` | engagement envelope |
| `pk <KEY\|all> <0..1>` | kill probability (game roll) |
| `priority <KEY\|all> <nearest\|military\|fastest\|highest>` | target ordering |
| `flyout <KEY\|all> <nm/s>` | missile closure speed (animation) |
| `arm`/`safe`, `free`/`tight`/`hold`, `reload`, `reset`, `help` | quick controls |

A typical saturation demo: `channels all 1`, `free all`, then start a heavy
injection wave on the ATC and watch the sites flip to `SATURATED` (PEREGRUZKA)
and the leaker count climb.

### Kill feedback loop

When a site eliminates a target, the AD console signals the ATC to remove that
track, closing the loop so destroyed aircraft disappear from the ATC scope (and
therefore from the AD scope too):

1. The AD sim sends `{"icao":...,"delete":true}` to the ATC injection port
   (default tcp/30001; set with `--inject-port`, disable with `--no-feedback`).
2. The ATC removes the track (injected *and* matching `--sim` aircraft) and
   remembers the elimination for `--kill-memory` seconds (default 900) so the
   plane is not immediately re-created by an ongoing feed.
3. `inject_traffic.py` watches the ATC feed (`--http-port`, default 8888) and,
   when it sees one of its own aircraft removed, stops simulating it and frees
   the slot for fresh arrivals (disable with `--no-killcheck`).

The result: a destroyed raider vanishes and stays gone, and the incoming raid
is naturally attrited. No extra wiring is needed beyond pointing the AD sim's
`--inject-port` at the ATC's injection port.

## Hosting it as a service (optional)

`/etc/systemd/system/atc.service`:

```ini
[Unit]
Description=Offline Tactical ATC
After=network.target

[Service]
WorkingDirectory=/opt/atc
ExecStart=/usr/bin/python3 /opt/atc/atc_debian9_v3.py --lat 33.4734 --lon -82.0105 --site "FORT GORDON" --sim 0
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now atc
```

## What changed from the previous versions

Built on `atc_debian9.py` (the only self-contained, Debian-9-targeted variant)
with these fixes/improvements:

- **Realistic traffic patterns over time.** The injector starts with a seed
  group, then spawns waves of 3-12 new arrivals every 2-4 minutes. Each
  aircraft loiters in-sector, then departs and falls out of range, disappearing
  at roughly 10 minutes (configurable via `--life`, `--wave-*`, `--max`).
- **Contact focus.** Clicking an aircraft in the sidebar zooms the scope to it
  and opens its live info popup; the popup updates each second and is dismissed
  when the operator drags the map or zooms out.
- **Realistic flight paths.** Both the injector and the ambient sim now fly
  real-world straight legs at constant heading, with occasional **standard-rate
  turns** (3 deg/sec) to a new heading and roll-out — no per-step random
  jitter, no orbiting, no reversing. Aircraft that drift past max range are
  vectored back toward the site with a normal turn. Position is integrated by
  great-circle dead reckoning, so ground speed stays constant.
- **Icons orient to course over ground.** The nose direction is computed from
  the bearing between successive positions (the way real ATC derives ground
  track), so every icon points where it is actually moving regardless of the
  reported heading field. The glyph art points north at 0 deg and rotates
  clockwise by the course — no magic offset.
- **Smooth motion.** The browser interpolates each track between the 1 Hz
  polls with `requestAnimationFrame`, so aircraft glide instead of stepping.
- **Firefox 52 icon rotation fixed.** Rotation is applied to the HTML wrapper
  div (CSS transforms on `<svg>` elements did not ship until FF55).
- **Scope center honored.** Operator `--lat/--lon/--zoom/--site` are templated
  into the page instead of being hardcoded to Atlanta.
- **Simple JSON injection** added alongside ADS-B AVR, so traffic can be placed
  exactly and immediately without crafting CPR frame pairs; a `delete` command
  removes tracks.
- **Threaded HTTP server** so tile loads no longer block the track poll.
- **CPR longitude decode corrected** (added the `m mod ni` term and the NL
  even/odd consistency check) for accurate real-ADS-B positions.
- **Tactical scope overlay**: range rings (nm), bearing spokes, site marker,
  contact selection, and a `LINK 30001` activity indicator.
- **`--sim 0`** runs an injected-traffic-only scope; debug console spam removed.
- Header/branding read **DONOVIAN MILITARY ATC**; self-contained with no
  external URLs requested at runtime.

## Troubleshooting

- **Map area is dark / no basemap** — tiles for that lat/lon aren't in the
  bundled set. The scope still works (rings + tracks). To add coverage, place
  more `{z}/{x}/{y}.png` tiles under `offline_maps/` for zoom 8–13.
- **No tracks appear** — confirm the injector points at the same `--adsb-port`
  the server prints at startup, and that `LINK 30001` shows `UP`.
- **"LEAFLET NOT FOUND"** — ensure `leaflet/leaflet.js` and `leaflet/leaflet.css`
  sit next to the server script.
- **For training use only.** The Donovian theme is a fictional OPFOR scenario;
  nothing here transmits over RF.
```
