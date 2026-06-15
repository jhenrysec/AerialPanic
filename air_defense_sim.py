#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PVO AIR DEFENSE SIMULATION  -  S-300PMU-2 "FAVORIT"  (training / OPFOR)
======================================================================

A fictional Donovian air-defense command console for the offline cyber-range.
It receives the air picture from the ATC system (LazyTortus) over the LAN and
drives a notional three-site S-300PMU-2 engagement simulation with a
Soviet-style PPI radar scope, live animations, and a student CLI for adjusting
the firing sequence.

  Sites (notional):  KOLUMBIA / COLUMBIA, SC
                     ORANZHBURG / ORANGEBURG, SC
                     EYKEN / AIKEN, SC

  * Standard-library Python only.  Python 3.5+ / Debian 9.3.
  * Self-contained: no external assets, no internet, Firefox-52-safe client.
  * Receives tracks from the ATC at  http://<atc-host>:<port>/data/aircraft.json
  * Runs on a SEPARATE device from the ATC (point --atc at the ATC's URL).

TRAINING NOTE
-------------
This is a *simulation / visualization* for a fictional OPFOR cyber-defense
exercise. Every parameter below (engagement channels, ranges, salvo, reaction
delay, Pk, flyout, inventory) is a notional game value chosen for teaching the
SATURATION concept -- not a real weapon model, doctrine, or specification.
The teaching point: if the upstream ATC picture is flooded (e.g. by a cyber
attack injecting phantom tracks), the limited engagement channels saturate and
targets "leak" through. Marked FOR TRAINING USE ONLY.
"""

import socket
import threading
import json
import time
import math
import random
import argparse
try:
    import queue
except ImportError:  # pragma: no cover
    import Queue as queue

try:
    from http.server import HTTPServer, BaseHTTPRequestHandler
    from socketserver import ThreadingMixIn
    from urllib.request import urlopen
    from urllib.parse import urlparse, parse_qs, unquote_plus
except ImportError:  # pragma: no cover
    raise SystemExit("Python 3.5+ required")


# --------------------------------------------------------------------------
# Notional configuration (TRAINING VALUES - not real specifications)
# --------------------------------------------------------------------------
SITE_DEFS = [
    # key, cyrillic, english, lat, lon
    ("KOL", "\u041a\u041e\u041b\u0423\u041c\u0411\u0418\u042f", "COLUMBIA",   34.0007, -81.0348),
    ("ORG", "\u041e\u0420\u0410\u041d\u0416\u0411\u0423\u0420\u0413", "ORANGEBURG", 33.4918, -80.8556),
    ("EYK", "\u042d\u0419\u041a\u0415\u041d", "AIKEN",      33.5557, -81.7194),
]

SCOPE_CLAT = 33.6827
SCOPE_CLON = -81.2033
VIEW_RADIUS_NM = 90.0

DEFAULTS = {
    "mode": "TIGHT",        # HOLD | TIGHT (military only) | FREE (all)
    "range_nm": 65.0,       # engagement envelope (notional)
    "channels": 6,          # concurrent engagement channels (saturation knob)
    "salvo": 2,             # missiles per target
    "salvo_interval": 1.5,  # seconds between missiles in a salvo
    "reaction": 4.0,        # seconds detect -> commit (firing-sequence delay)
    "flyout_nm_s": 3.0,     # notional missile closure (nm/sec) for animation
    "pk": 0.85,             # per-target kill probability (game roll)
    "inventory": 48,        # ready rounds
    "armed": True,
    "priority": "nearest",  # nearest | military | fastest | highest
}

MODE_RU = {"HOLD": "\u0421\u0422\u041e\u041f", "TIGHT": "\u041e\u0413\u0420\u0410\u041d", "FREE": "\u0421\u0412\u041e\u0411\u041e\u0414"}

state_lock = threading.Lock()
event_log = []          # list of (ts, text)
LINK = {"up": False, "last": 0.0, "src": ""}

# --- feedback loop: when a target is destroyed, tell the ATC to remove it ---
KILLED = {}             # icao -> kill ts (suppress re-engage until ATC drops it)
KILL_Q = queue.Queue()  # destroyed icaos awaiting transmit to the ATC
DEMO = None             # _DemoTraffic instance when running --demo
ATC_HOST = "127.0.0.1"  # parsed from --atc (delete is sent to its inject port)
INJECT_PORT = 30001     # ATC injection port that accepts the delete command
FEEDBACK = True


def signal_kill(icao):
    """Record a kill and feed it back so the eliminated track is removed."""
    KILLED[icao] = time.time()
    if DEMO is not None:
        DEMO.remove(icao)               # standalone demo: drop from local raid
        log("FEEDBACK: removed {0} (demo)".format(icao))
    elif FEEDBACK:
        KILL_Q.put(icao)                # live: signal the ATC to delete it
        log("FEEDBACK -> ATC: remove {0}".format(icao))


def feedback_sender():
    """Persistent connection to the ATC inject port; sends delete commands."""
    sock = None
    while True:
        icao = KILL_Q.get()
        line = (json.dumps({"icao": icao, "delete": True}) + "\n").encode("ascii")
        for _ in range(2):
            try:
                if sock is None:
                    sock = socket.create_connection((ATC_HOST, INJECT_PORT), timeout=3)
                sock.sendall(line)
                break
            except Exception:
                try:
                    if sock:
                        sock.close()
                except Exception:
                    pass
                sock = None
                time.sleep(0.5)


def log(text):
    with state_lock:
        event_log.append((time.time(), text))
        if len(event_log) > 200:
            del event_log[0:len(event_log) - 200]


def nm_between(lat1, lon1, lat2, lon2):
    dxnm = (lon2 - lon1) * 60.0 * math.cos(math.radians((lat1 + lat2) / 2.0))
    dynm = (lat2 - lat1) * 60.0
    return math.hypot(dxnm, dynm)


# --------------------------------------------------------------------------
# Engagement + Site models
# --------------------------------------------------------------------------
class Engagement(object):
    def __init__(self, icao, now):
        self.icao = icao
        self.state = "COMMIT"          # COMMIT -> ENGAGED -> DESTROYED/MISS
        self.t_commit = now            # set by site
        self.missiles = []             # list of dicts (animation + resolve)
        self.launched = 0
        self.next_launch = 0.0
        self.result = None


class Missile(object):
    _n = 0

    def __init__(self, site, aim_lat, aim_lon, launch, intercept):
        Missile._n += 1
        self.id = Missile._n
        self.site = site
        self.aim_lat = aim_lat
        self.aim_lon = aim_lon
        self.launch = launch
        self.intercept = intercept
        self.result = "pending"


class Site(object):
    def __init__(self, key, ru, en, lat, lon):
        self.key = key
        self.ru = ru
        self.en = en
        self.lat = lat
        self.lon = lon
        for k, v in DEFAULTS.items():
            setattr(self, k, v)
        self.engagements = {}      # icao -> Engagement
        self.shadow = set()        # engageable but unassigned (saturation)
        self.missiles = []         # active animation missiles
        self.destroyed = 0
        self.leaked = 0
        self.fired = 0
        self.saturated = False

    # -- ROE / targeting helpers ------------------------------------------
    def allows(self, trk):
        if self.mode == "HOLD":
            return False
        if self.mode == "TIGHT":
            return trk.get("type") == "military"
        return True   # FREE

    def prio_key(self, trk):
        d = nm_between(self.lat, self.lon, trk["lat"], trk["lon"])
        if self.priority == "military":
            return (0 if trk.get("type") == "military" else 1, d)
        if self.priority == "fastest":
            return (-(trk.get("speed") or 0),)
        if self.priority == "highest":
            return (-(trk.get("altitude") or 0),)
        return (d,)   # nearest

    def in_range(self, trk):
        return nm_between(self.lat, self.lon, trk["lat"], trk["lon"]) <= self.range_nm

    # -- per-tick update ---------------------------------------------------
    def update(self, tracks_by_icao, now):
        engageable = []
        for icao, trk in tracks_by_icao.items():
            if trk["lat"] is None or trk["lon"] is None:
                continue
            if icao in KILLED:
                continue
            if self.in_range(trk) and self.allows(trk):
                engageable.append(icao)

        eng_set = set(engageable)

        # retire engagements whose target left range / vanished
        for icao in list(self.engagements.keys()):
            if icao not in tracks_by_icao:
                self._drop(icao, leaked=(self.engagements[icao].result is None))
            elif not self.in_range(tracks_by_icao[icao]) and \
                    self.engagements[icao].result not in ("DESTROYED",):
                self._drop(icao, leaked=True)

        # leakers: tracks we were shadowing that left engageable set unkilled
        for icao in list(self.shadow):
            if icao not in eng_set and icao not in self.engagements:
                self.leaked += 1
                log("{0}: LEAKER {1} (no channel)".format(self.en, icao))
                self.shadow.discard(icao)

        # assign free channels by priority
        free = self.channels - len(self.engagements)
        candidates = [i for i in engageable if i not in self.engagements]
        candidates.sort(key=lambda i: self.prio_key(tracks_by_icao[i]))

        if self.armed and self.mode != "HOLD":
            for icao in candidates:
                if free <= 0 or self.inventory <= 0:
                    break
                e = Engagement(icao, now)
                e.t_commit = now + self.reaction
                self.engagements[icao] = e
                free -= 1
                self.shadow.discard(icao)
                log("{0}: COMMIT {1} (channel {2}/{3})".format(
                    self.en, icao, len(self.engagements), self.channels))

        # remaining engageable beyond capacity -> shadow (potential leakers)
        assigned = set(self.engagements.keys())
        self.shadow = set(i for i in engageable if i not in assigned)
        self.saturated = len(engageable) > self.channels

        # progress engagements
        for icao, e in list(self.engagements.items()):
            trk = tracks_by_icao.get(icao)
            if trk is None:
                continue
            self._progress(e, trk, now)

        # expire finished missiles from animation list
        self.missiles = [m for m in self.missiles if now <= m.intercept + 1.2]

    def _drop(self, icao, leaked):
        e = self.engagements.pop(icao, None)
        if e and leaked and e.result is None:
            self.leaked += 1
            log("{0}: target {1} departed unengaged (LEAKER)".format(self.en, icao))

    def _progress(self, e, trk, now):
        if e.state == "COMMIT" and now >= e.t_commit and self.inventory > 0:
            e.state = "ENGAGED"
            e.next_launch = now
        if e.state == "ENGAGED":
            # launch salvo, one round per salvo_interval
            if e.launched < self.salvo and now >= e.next_launch and self.inventory > 0:
                dist = nm_between(self.lat, self.lon, trk["lat"], trk["lon"])
                flyout = max(3.0, dist / max(0.5, self.flyout_nm_s))
                m = Missile(self.key, trk["lat"], trk["lon"], now, now + flyout)
                self.missiles.append(m)
                e.missiles.append(m)
                e.launched += 1
                self.inventory -= 1
                self.fired += 1
                e.next_launch = now + self.salvo_interval
                log("{0}: PUSK -> {1}  (round {2}/{3}, mag {4})".format(
                    self.en, e.icao, e.launched, self.salvo, self.inventory))
            # resolve intercepts
            for m in e.missiles:
                if m.result == "pending" and now >= m.intercept:
                    if random.random() < self.pk:
                        m.result = "hit"
                    else:
                        m.result = "miss"
            # outcome once all salvo rounds resolved
            if e.launched >= self.salvo and all(m.result != "pending" for m in e.missiles):
                if any(m.result == "hit" for m in e.missiles):
                    e.result = "DESTROYED"
                    e.state = "DESTROYED"
                    self.destroyed += 1
                    log("{0}: target {1} PORAZHENA (DESTROYED)".format(self.en, e.icao))
                    self.engagements.pop(e.icao, None)
                    signal_kill(e.icao)
                else:
                    e.result = "MISS"
                    e.state = "COMMIT"
                    e.launched = 0
                    e.missiles = []
                    e.t_commit = now + 1.0
                    log("{0}: target {1} MISS - re-engaging".format(self.en, e.icao))

    def status_word(self):
        if not self.armed:
            return "SAFE"
        if self.mode == "HOLD":
            return "HOLD"
        if self.inventory <= 0:
            return "WINCHESTER"
        if self.saturated:
            return "SATURATED"
        if self.engagements:
            return "ENGAGING"
        return "READY"

    def snapshot(self, now):
        ms = []
        for m in self.missiles:
            ms.append({"id": m.id, "slat": self.lat, "slon": self.lon,
                       "alat": m.aim_lat, "alon": m.aim_lon,
                       "launch": m.launch, "intercept": m.intercept,
                       "result": m.result})
        return {
            "key": self.key, "ru": self.ru, "en": self.en,
            "lat": self.lat, "lon": self.lon,
            "mode": self.mode, "armed": self.armed, "range_nm": self.range_nm,
            "channels": self.channels, "used": len(self.engagements),
            "salvo": self.salvo, "salvo_interval": self.salvo_interval,
            "reaction": self.reaction, "pk": self.pk, "priority": self.priority,
            "inventory": self.inventory, "flyout_nm_s": self.flyout_nm_s,
            "destroyed": self.destroyed, "leaked": self.leaked, "fired": self.fired,
            "saturated": self.saturated, "status": self.status_word(),
            "missiles": ms,
            "engaging": list(self.engagements.keys()),
        }


SITES = [Site(*d) for d in SITE_DEFS]
SITES_BY_KEY = dict((s.key, s) for s in SITES)
TRACKS = {}   # icao -> track dict


# --------------------------------------------------------------------------
# ATC feed poller  (receives the air picture from the ATC over the LAN)
# --------------------------------------------------------------------------
def atc_poller(atc_url, demo):
    global TRACKS, DEMO
    url = atc_url.rstrip("/") + "/data/aircraft.json"
    LINK["src"] = url
    sim = _DemoTraffic() if demo else None
    DEMO = sim
    while True:
        got = None
        if not demo:
            try:
                raw = urlopen(url, timeout=2).read().decode("utf-8", "ignore")
                data = json.loads(raw)
                got = {}
                for a in data.get("aircraft", []):
                    if a.get("lat") is None or a.get("lon") is None:
                        continue
                    got[a["hex"]] = {
                        "icao": a["hex"], "flight": a.get("flight"),
                        "lat": a["lat"], "lon": a["lon"],
                        "altitude": a.get("altitude"), "speed": a.get("speed"),
                        "track": a.get("track"), "type": a.get("type", "unknown"),
                    }
                LINK["up"] = True
                LINK["last"] = time.time()
            except Exception:
                LINK["up"] = False
        else:
            sim.advance(1.0)
            got = sim.tracks()
            LINK["up"] = True
            LINK["last"] = time.time()

        if got is not None:
            with state_lock:
                TRACKS = got
        time.sleep(1.0)


class _DemoTraffic(object):
    """Self-contained inbound raid generator for testing without the ATC."""
    def __init__(self):
        self._lock = threading.Lock()
        self.ac = []
        self._spawn(10)

    def remove(self, icao):
        with self._lock:
            self.ac = [a for a in self.ac if a["icao"] != icao]

    def _spawn(self, n):
        for _ in range(n):
            mil = random.random() < 0.6
            brg = random.uniform(0, 360)
            d = random.uniform(70, 95)
            la = SCOPE_CLAT + (d * math.cos(math.radians(brg))) / 60.0
            lo = SCOPE_CLON + (d * math.sin(math.radians(brg))) / \
                (60.0 * math.cos(math.radians(SCOPE_CLAT)))
            self.ac.append({
                "icao": "{0:06X}".format(random.randint(0xAE0000, 0xAEFFFF)),
                "flight": ("DAGGER" if mil else "CIV") + str(random.randint(10, 99)),
                "lat": la, "lon": lo,
                "altitude": random.randint(150, 380) * 100,
                "speed": random.randint(360, 540),
                "track": (brg + 180) % 360,   # heading inbound toward centroid
                "type": "military" if mil else "civilian",
            })

    def advance(self, dt):
        with self._lock:
            for a in self.ac:
                d_nm = a["speed"] * dt / 3600.0
                br = math.radians(a["track"])
                a["lat"] += (d_nm * math.cos(br)) / 60.0
                a["lon"] += (d_nm * math.sin(br)) / (60.0 * math.cos(math.radians(a["lat"])))
            self.ac = [a for a in self.ac
                       if nm_between(SCOPE_CLAT, SCOPE_CLON, a["lat"], a["lon"]) < 110]
            short = len(self.ac) < 4
        if random.random() < 0.05 or short:
            self._spawn(random.randint(2, 5))

    def tracks(self):
        with self._lock:
            return dict((a["icao"], dict(a)) for a in self.ac)


# --------------------------------------------------------------------------
# Simulation loop
# --------------------------------------------------------------------------
def sim_loop():
    last = time.time()
    while True:
        now = time.time()
        with state_lock:
            snapshot = dict(TRACKS)
        # forget kills once the ATC has actually removed the track (or after 30s)
        for icao in list(KILLED.keys()):
            if icao not in snapshot or (now - KILLED[icao] > 30):
                del KILLED[icao]
        for s in SITES:
            s.update(snapshot, now)
        last = now
        time.sleep(0.25)


# --------------------------------------------------------------------------
# CLI command processor (student firing-sequence controls)
# --------------------------------------------------------------------------
HELP = """COMMANDS (firing-sequence control)
  status                      overall picture
  site <KOL|ORG|EYK>          detail for one site
  mode  <site|all> <hold|tight|free>     ROE / weapons posture
  channels <site|all> <n>     engagement channels (saturation knob)
  salvo <site|all> <n>        missiles per target
  interval <site|all> <sec>   delay between salvo rounds
  reaction <site|all> <sec>   detect->commit firing delay
  range <site|all> <nm>       engagement envelope
  pk <site|all> <0..1>        kill probability (game)
  priority <site|all> <nearest|military|fastest|highest>
  flyout <site|all> <nm/s>    missile closure (animation speed)
  arm <site|all> / safe <site|all>
  free <site|all> / tight <site|all> / hold <site|all>
  reload <site|all>           replenish magazine
  reset                       reset stats + engagements
  help
site keys: KOL=Columbia  ORG=Orangeburg  EYK=Aiken"""


def _targets(tok):
    if tok in ("all", "ALL", "*"):
        return list(SITES)
    s = SITES_BY_KEY.get(tok.upper())
    return [s] if s else []


def process_cmd(line):
    parts = line.strip().split()
    if not parts:
        return ""
    c = parts[0].lower()
    a = parts[1:]
    try:
        if c == "help":
            return HELP
        if c == "status":
            return _status_text()
        if c == "reset":
            for s in SITES:
                s.engagements.clear(); s.shadow.clear(); s.missiles = []
                s.destroyed = s.leaked = s.fired = 0
            log("CLI: simulation reset")
            return "Simulation reset."
        if c == "site" and a:
            s = SITES_BY_KEY.get(a[0].upper())
            return _site_text(s) if s else "Unknown site."

        # quick ROE verbs
        if c in ("free", "tight", "hold", "arm", "safe", "reload") and a:
            tg = _targets(a[0])
            if not tg:
                return "Unknown site."
            for s in tg:
                if c in ("free", "tight", "hold"):
                    s.mode = c.upper()
                elif c == "arm":
                    s.armed = True
                elif c == "safe":
                    s.armed = False
                elif c == "reload":
                    s.inventory = DEFAULTS["inventory"]
            log("CLI: {0} {1}".format(c, a[0]))
            return "OK: {0} -> {1}".format(c.upper(), a[0].upper())

        # param setters: <cmd> <site|all> <value>
        setters = {
            "mode": ("mode", lambda v: v.upper() if v.upper() in MODE_RU else None),
            "channels": ("channels", lambda v: max(0, int(v))),
            "salvo": ("salvo", lambda v: max(1, int(v))),
            "interval": ("salvo_interval", lambda v: max(0.2, float(v))),
            "reaction": ("reaction", lambda v: max(0.0, float(v))),
            "range": ("range_nm", lambda v: max(1.0, float(v))),
            "pk": ("pk", lambda v: min(1.0, max(0.0, float(v)))),
            "flyout": ("flyout_nm_s", lambda v: max(0.5, float(v))),
            "priority": ("priority", lambda v: v.lower()
                         if v.lower() in ("nearest", "military", "fastest", "highest") else None),
        }
        if c in setters and len(a) >= 2:
            attr, conv = setters[c]
            val = conv(a[1])
            if val is None:
                return "Bad value."
            tg = _targets(a[0])
            if not tg:
                return "Unknown site."
            for s in tg:
                setattr(s, attr, val)
            log("CLI: {0} {1} {2}".format(c, a[0], a[1]))
            return "OK: {0} {1} = {2}".format(a[0].upper(), c, val)

        return "Unknown command. Type 'help'."
    except (ValueError, IndexError):
        return "Bad arguments. Type 'help'."


def _status_text():
    lines = ["AIR PICTURE: {0} tracks   LINK: {1}".format(
        len(TRACKS), "UP" if LINK["up"] else "DOWN")]
    for s in SITES:
        lines.append("  {0:<10} {1:<10} ch {2}/{3}  mag {4:<3} kills {5}  leak {6}".format(
            s.en, s.status_word(), s.used if hasattr(s, "used") else len(s.engagements),
            s.channels, s.inventory, s.destroyed, s.leaked))
    return "\n".join(lines)


def _site_text(s):
    return ("{0} / {1}\n  status {2}  mode {3}  armed {4}\n"
            "  channels {5}  used {6}  range {7}nm  salvo {8} @ {9}s\n"
            "  reaction {10}s  pk {11}  flyout {12}nm/s  priority {13}\n"
            "  magazine {14}  kills {15}  leakers {16}").format(
        s.en, s.ru, s.status_word(), s.mode, s.armed, s.channels,
        len(s.engagements), s.range_nm, s.salvo, s.salvo_interval, s.reaction,
        s.pk, s.flyout_nm_s, s.priority, s.inventory, s.destroyed, s.leaked)


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if body is not None:
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/" or u.path == "/index.html":
            self._send(200, "text/html", PAGE)
        elif u.path == "/state.json":
            self._send(200, "application/json", self._state())
        elif u.path == "/cmd":
            q = parse_qs(u.query)
            cmd = unquote_plus(q.get("c", [""])[0])
            out = process_cmd(cmd)
            self._send(200, "text/plain", out)
        elif u.path == "/health":
            self._send(200, "text/plain", "OK")
        else:
            self._send(404, "text/plain", "not found")

    def _state(self):
        now = time.time()
        with state_lock:
            sites = [s.snapshot(now) for s in SITES]
            tr = []
            for icao, t in TRACKS.items():
                eng = None
                for s in SITES:
                    if icao in s.engagements:
                        eng = s.engagements[icao].state
                        break
                tr.append({
                    "icao": icao, "flight": t.get("flight"),
                    "lat": t["lat"], "lon": t["lon"],
                    "altitude": t.get("altitude"), "speed": t.get("speed"),
                    "track": t.get("track"), "type": t.get("type"),
                    "eng": eng,
                })
            recent = [{"ts": ts, "t": txt} for ts, txt in event_log[-40:]]
        return json.dumps({
            "now": now, "link": LINK["up"], "src": LINK["src"],
            "scope": {"clat": SCOPE_CLAT, "clon": SCOPE_CLON, "view_nm": VIEW_RADIUS_NM},
            "sites": sites, "tracks": tr, "log": recent,
        })


# --------------------------------------------------------------------------
# Client page  (Soviet PVO console, canvas PPI, CLI - Firefox 52 / ES5)
# --------------------------------------------------------------------------
PAGE = u"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PVO :: S-300PMU-2 FAVORIT :: AIR DEFENSE COMMAND</title>
<style>
  * { margin:0; padding:0; box-sizing:border-box; }
  html,body { height:100%; }
  body {
    font-family:'Courier New',Courier,monospace; background:#0a0d0a; color:#34e36a;
    overflow:hidden;
  }
  .wrap { display:flex; height:100%; }
  #scopeWrap { position:relative; flex:1; min-width:0; background:#05080a; }
  #scope { display:block; width:100%; height:100%; }
  .scan {
    position:absolute; left:0; top:0; right:0; bottom:0; pointer-events:none;
    background:repeating-linear-gradient(0deg, rgba(0,0,0,0.18) 0px, rgba(0,0,0,0.18) 1px, transparent 2px, transparent 3px);
    z-index:5;
  }
  .stamp {
    position:absolute; top:8px; left:12px; z-index:6; color:#c9b27a;
    font-size:11px; letter-spacing:2px;
  }
  .cls {
    position:absolute; top:8px; right:12px; z-index:6; color:#ff5b4d;
    font-size:11px; letter-spacing:2px; border:1px solid #ff5b4d; padding:2px 8px;
  }
  .side { width:430px; background:linear-gradient(180deg,#13180f,#080a07);
          border-left:3px solid #3a4a2a; display:flex; flex-direction:column; }
  .hd { padding:12px 14px; text-align:center; border-bottom:2px solid #3a4a2a;
        background:linear-gradient(180deg,#1c2413,#10140c); }
  .star { color:#e2403a; font-size:24px; }
  .hd h1 { color:#e7e0c4; font-size:15px; letter-spacing:3px; margin-top:3px; }
  .hd .sys { color:#c9b27a; font-size:11px; letter-spacing:2px; margin-top:3px; }
  .hd .ru { color:#7d8a5a; font-size:10px; letter-spacing:3px; margin-top:2px; }
  .link { font-size:10px; margin-top:5px; letter-spacing:1px; }
  .up { color:#34e36a; } .down { color:#ff5b4d; }
  .sites { padding:8px 10px; overflow-y:auto; border-bottom:2px solid #3a4a2a; }
  .st { border:1px solid #3a4a2a; border-left:4px solid #34e36a; margin-bottom:7px;
        padding:7px 9px; background:rgba(30,38,20,0.6); }
  .st.sat { border-left-color:#ff5b4d; animation:none; background:rgba(60,20,16,0.55); }
  .st.eng { border-left-color:#ffb000; }
  .st.hold,.st.safe { border-left-color:#6a6a6a; opacity:0.8; }
  .st .row1 { display:flex; justify-content:space-between; align-items:baseline; }
  .st .nm { color:#e7e0c4; font-size:13px; font-weight:bold; letter-spacing:1px; }
  .st .ru2 { color:#7d8a5a; font-size:9px; letter-spacing:2px; }
  .st .sw { font-size:10px; padding:1px 7px; border:1px solid #34e36a; color:#34e36a; letter-spacing:1px; }
  .st.sat .sw { border-color:#ff5b4d; color:#ff5b4d; }
  .st.eng .sw { border-color:#ffb000; color:#ffb000; }
  .st .grid { display:grid; grid-template-columns:1fr 1fr 1fr; gap:2px 8px; margin-top:6px; font-size:10px; }
  .st .k { color:#6f7a52; } .st .v { color:#cfe0a8; font-weight:bold; }
  .bars { height:6px; background:#1a2012; margin-top:6px; position:relative; }
  .bars i { position:absolute; left:0; top:0; bottom:0; background:#34e36a; }
  .bars i.f { background:#ffb000; }
  .term { flex:1; display:flex; flex-direction:column; min-height:160px; }
  .termhd { padding:5px 10px; color:#c9b27a; font-size:10px; letter-spacing:2px;
            border-bottom:1px solid #3a4a2a; }
  #out { flex:1; overflow-y:auto; padding:8px 10px; font-size:11px; line-height:1.45;
         white-space:pre-wrap; color:#9fe07a; background:#070a06; }
  .ln-cmd { color:#e7e0c4; } .ln-sys { color:#7d8a5a; }
  .inrow { display:flex; border-top:1px solid #3a4a2a; background:#0c100a; }
  .inrow span { padding:7px 6px 7px 10px; color:#e2403a; }
  #in { flex:1; background:transparent; border:0; outline:none; color:#34e36a;
        font-family:inherit; font-size:12px; padding:7px 10px 7px 0; }
  ::-webkit-scrollbar{width:8px;} ::-webkit-scrollbar-thumb{background:#3a4a2a;}
</style></head>
<body>
<div class="wrap">
  <div id="scopeWrap">
    <canvas id="scope"></canvas>
    <div class="scan"></div>
    <div class="stamp">PVO-DON :: REGION SC :: S-300PMU-2</div>
    <div class="cls">FOR TRAINING USE ONLY</div>
  </div>
  <div class="side">
    <div class="hd">
      <div class="star">&#9733;</div>
      <h1>AIR DEFENSE COMMAND</h1>
      <div class="sys">S-300PMU-2 &laquo;FAVORIT&raquo;</div>
      <div class="ru">&#1047;&#1056;&#1050; &#1055;&#1042;&#1054; &#1044;&#1054;&#1053;&#1054;&#1042;&#1048;&#1071;</div>
      <div class="link" id="link">LINK: --</div>
    </div>
    <div class="sites" id="sites"></div>
    <div class="term">
      <div class="termhd">FIRE CONTROL TERMINAL &mdash; type 'help'</div>
      <div id="out"></div>
      <div class="inrow"><span>PVO&gt;</span><input id="in" autocomplete="off" spellcheck="false"></div>
    </div>
  </div>
</div>
<script>
var cv = document.getElementById('scope');
var ctx = cv.getContext('2d');
var W = 0, H = 0, cx = 0, cy = 0, pxpnm = 1;
var SCOPE = {clat:33.6827, clon:-81.2033, view:90};
var STATE = {sites:[], tracks:[], log:[]};
var blips = {};          /* icao -> {x,y,type,eng,flight} smoothed */
var lastLogTs = 0;

function resize() {
  W = cv.clientWidth; H = cv.clientHeight;
  cv.width = W; cv.height = H;
  cx = W/2; cy = H/2;
  pxpnm = (Math.min(W,H)/2 - 24) / SCOPE.view;
}
window.addEventListener('resize', resize);

function proj(lat, lon) {
  var dxnm = (lon - SCOPE.clon) * 60 * Math.cos(SCOPE.clat*Math.PI/180);
  var dynm = (lat - SCOPE.clat) * 60;
  return [cx + dxnm*pxpnm, cy - dynm*pxpnm];
}

function poll() {
  fetch('/state.json', {cache:'no-store'})
    .then(function(r){ return r.json(); })
    .then(function(d){
      STATE = d;
      SCOPE = d.scope ? {clat:d.scope.clat, clon:d.scope.clon, view:d.scope.view_nm} : SCOPE;
      var link = document.getElementById('link');
      if (d.link) { link.innerHTML = 'LINK: ATC FEED <span class="up">UP</span>'; }
      else { link.innerHTML = 'LINK: ATC FEED <span class="down">DOWN</span>'; }
      renderSites(d.sites);
      pushLog(d.log);
    })['catch'](function(){
      var link = document.getElementById('link');
      link.innerHTML = 'LINK: <span class="down">SERVER ERROR</span>';
    });
}

function pct(v, max) { var p = max>0 ? (100*v/max) : 0; return p>100?100:p; }

function renderSites(sites) {
  var box = document.getElementById('sites'), h = '', i, s, cls;
  for (i=0;i<sites.length;i++){
    s = sites[i];
    cls = 'st';
    if (!s.armed || s.mode==='HOLD') cls += ' '+(s.armed?'hold':'safe');
    else if (s.saturated) cls += ' sat';
    else if (s.used>0) cls += ' eng';
    h += '<div class="'+cls+'">'
      + '<div class="row1"><span><span class="nm">'+s.en+'</span> <span class="ru2">'+s.ru+'</span></span>'
      + '<span class="sw">'+s.status+'</span></div>'
      + '<div class="grid">'
      + kv('MODE', s.mode) + kv('CH', s.used+'/'+s.channels) + kv('MAG', s.inventory)
      + kv('RNG', Math.round(s.range_nm)+'nm') + kv('SALVO', s.salvo) + kv('PK', s.pk)
      + kv('KILL', s.destroyed) + kv('LEAK', s.leaked) + kv('PRIO', s.priority.slice(0,4).toUpperCase())
      + '</div>'
      + '<div class="bars"><i class="'+(s.used>=s.channels?'f':'')+'" style="width:'+pct(s.used,s.channels)+'%"></i></div>'
      + '<div class="bars"><i style="width:'+pct(s.inventory,48)+'%"></i></div>'
      + '</div>';
  }
  box.innerHTML = h;
}
function kv(k,v){ return '<div><span class="k">'+k+'</span> <span class="v">'+v+'</span></div>'; }

function pushLog(logArr){
  if (!logArr || !logArr.length) return;
  var out = document.getElementById('out'), i, e, added=false;
  for (i=0;i<logArr.length;i++){
    e = logArr[i];
    if (e.ts > lastLogTs){
      var div = document.createElement('div');
      div.className = 'ln-sys';
      div.textContent = '  '+e.t;
      out.appendChild(div);
      lastLogTs = e.ts; added = true;
    }
  }
  if (added){ while (out.childNodes.length>300) out.removeChild(out.firstChild); out.scrollTop = out.scrollHeight; }
}

/* ---- canvas PPI render loop ---- */
function draw(){
  var now = Date.now()/1000, i, s, t;
  ctx.clearRect(0,0,W,H);
  ctx.fillStyle = '#05080a'; ctx.fillRect(0,0,W,H);

  /* range rings + crosshair around scope centre */
  ctx.strokeStyle = 'rgba(40,120,60,0.35)'; ctx.lineWidth = 1;
  var rr;
  for (rr=30; rr<=SCOPE.view; rr+=30){
    ctx.beginPath(); ctx.arc(cx,cy,rr*pxpnm,0,2*Math.PI); ctx.stroke();
    ctx.fillStyle='rgba(80,150,90,0.5)'; ctx.font='9px Courier New';
    ctx.fillText(rr+'nm', cx+4, cy-rr*pxpnm+11);
  }
  ctx.strokeStyle='rgba(40,120,60,0.25)';
  ctx.beginPath(); ctx.moveTo(0,cy); ctx.lineTo(W,cy); ctx.moveTo(cx,0); ctx.lineTo(cx,H); ctx.stroke();

  /* sites: coverage + rotating sweep + label */
  for (i=0;i<STATE.sites.length;i++){
    s = STATE.sites[i];
    var p = proj(s.lat, s.lon), R = s.range_nm*pxpnm;
    var sat = s.saturated, color = sat?'#ff5b4d':(s.used>0?'#ffb000':'#34e36a');
    ctx.strokeStyle = sat?'rgba(255,91,77,0.55)':'rgba(52,227,106,0.4)';
    ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.arc(p[0],p[1],R,0,2*Math.PI); ctx.stroke();
    /* radar sweep */
    var sweep = (now*1.4 + i*2.1) % (2*Math.PI);
    var grad = ctx.createLinearGradient(p[0],p[1], p[0]+Math.cos(sweep)*R, p[1]+Math.sin(sweep)*R);
    grad.addColorStop(0,'rgba(52,227,106,0.55)'); grad.addColorStop(1,'rgba(52,227,106,0)');
    ctx.strokeStyle = sat?'rgba(255,91,77,0.6)':grad; ctx.lineWidth=2;
    ctx.beginPath(); ctx.moveTo(p[0],p[1]); ctx.lineTo(p[0]+Math.cos(sweep)*R, p[1]+Math.sin(sweep)*R); ctx.stroke();
    /* site marker */
    ctx.fillStyle = color;
    ctx.beginPath(); ctx.moveTo(p[0],p[1]-7); ctx.lineTo(p[0]+6,p[1]+5); ctx.lineTo(p[0]-6,p[1]+5); ctx.closePath(); ctx.fill();
    ctx.fillStyle = '#e7e0c4'; ctx.font='bold 11px Courier New';
    ctx.fillText(s.en, p[0]+9, p[1]+4);
    if (sat){ ctx.fillStyle='#ff5b4d'; ctx.font='bold 9px Courier New'; ctx.fillText('PEREGRUZKA', p[0]+9, p[1]+15); }
  }

  /* tracks */
  for (i=0;i<STATE.tracks.length;i++){
    t = STATE.tracks[i];
    if (t.lat===null||t.lon===null) continue;
    var q = proj(t.lat,t.lon);
    var mil = t.type==='military';
    var col = t.eng ? '#ff5b4d' : (mil ? '#ffb000' : '#34e36a');
    ctx.fillStyle = col;
    ctx.beginPath(); ctx.arc(q[0],q[1], mil?4:3, 0, 2*Math.PI); ctx.fill();
    if (t.eng){ ctx.strokeStyle='#ff5b4d'; ctx.lineWidth=1;
      ctx.beginPath(); ctx.arc(q[0],q[1],7+2*Math.sin(now*6),0,2*Math.PI); ctx.stroke(); }
    ctx.fillStyle='rgba(200,220,170,0.8)'; ctx.font='9px Courier New';
    ctx.fillText((t.flight||t.icao), q[0]+6, q[1]-5);
  }

  /* missiles + intercept flashes */
  for (i=0;i<STATE.sites.length;i++){
    var ms = STATE.sites[i].missiles, j;
    for (j=0;j<ms.length;j++){
      var m = ms[j];
      var a = proj(m.slat,m.slon), b = proj(m.alat,m.alon);
      var f = (m.intercept>m.launch) ? (now - m.launch)/(m.intercept-m.launch) : 1;
      if (f < 0) f = 0;
      if (f <= 1){
        var mx = a[0]+(b[0]-a[0])*f, my = a[1]+(b[1]-a[1])*f;
        /* trail */
        ctx.strokeStyle='rgba(255,180,0,0.5)'; ctx.lineWidth=1;
        ctx.beginPath(); ctx.moveTo(a[0],a[1]); ctx.lineTo(mx,my); ctx.stroke();
        ctx.fillStyle='#fff2a8';
        ctx.beginPath(); ctx.arc(mx,my,2.5,0,2*Math.PI); ctx.fill();
      } else {
        /* intercept flash */
        var ft = now - m.intercept;
        if (ft < 1.2){
          var rad = 4 + ft*26, al = 1 - ft/1.2;
          ctx.strokeStyle = 'rgba(255,'+(m.result==='hit'?'120':'60')+',40,'+al+')';
          ctx.lineWidth = 2;
          ctx.beginPath(); ctx.arc(b[0],b[1],rad,0,2*Math.PI); ctx.stroke();
          if (m.result==='hit'){ ctx.fillStyle='rgba(255,200,80,'+al+')';
            ctx.beginPath(); ctx.arc(b[0],b[1],rad*0.4,0,2*Math.PI); ctx.fill(); }
        }
      }
    }
  }
  requestAnimationFrame(draw);
}

/* ---- terminal ---- */
function termOut(text, cls){
  var out = document.getElementById('out');
  var lines = (''+text).split('\\n'), i;
  for (i=0;i<lines.length;i++){
    var d = document.createElement('div');
    d.className = cls||''; d.textContent = lines[i];
    out.appendChild(d);
  }
  out.scrollTop = out.scrollHeight;
}
var hist = [], hi = 0;
var input = document.getElementById('in');
input.addEventListener('keydown', function(ev){
  if (ev.keyCode === 13){
    var cmd = input.value; input.value='';
    if (!cmd.trim()) return;
    hist.push(cmd); hi = hist.length;
    termOut('PVO> '+cmd, 'ln-cmd');
    fetch('/cmd?c='+encodeURIComponent(cmd), {cache:'no-store'})
      .then(function(r){ return r.text(); })
      .then(function(t){ termOut(t); })['catch'](function(){ termOut('(command error)'); });
  } else if (ev.keyCode === 38){
    if (hi>0){ hi--; input.value = hist[hi]; } ev.preventDefault();
  } else if (ev.keyCode === 40){
    if (hi<hist.length-1){ hi++; input.value = hist[hi]; } else { hi=hist.length; input.value=''; }
    ev.preventDefault();
  }
});

resize();
termOut('PVO AIR DEFENSE :: S-300PMU-2 FAVORIT :: TRAINING SIM', 'ln-sys');
termOut("Type 'help' for fire-control commands.", 'ln-sys');
poll(); setInterval(poll, 1000);
requestAnimationFrame(draw);
window.focus(); input.focus();
</script>
</body></html>"""


# --------------------------------------------------------------------------
def main():
    global ATC_HOST, INJECT_PORT, FEEDBACK
    ap = argparse.ArgumentParser(description="S-300 air defense training simulation")
    ap.add_argument("--atc", default="http://127.0.0.1:8888",
                    help="ATC base URL to receive the air picture from")
    ap.add_argument("--port", type=int, default=9090, help="this console's web port")
    ap.add_argument("--inject-port", type=int, default=30001,
                    help="ATC injection port for the kill feedback loop")
    ap.add_argument("--no-feedback", action="store_true",
                    help="do not signal the ATC to remove eliminated tracks")
    ap.add_argument("--demo", action="store_true",
                    help="generate a self-contained inbound raid instead of polling the ATC")
    args = ap.parse_args()

    parsed = urlparse(args.atc)
    ATC_HOST = parsed.hostname or "127.0.0.1"
    INJECT_PORT = args.inject_port
    FEEDBACK = not args.no_feedback

    threading.Thread(target=atc_poller, args=(args.atc, args.demo), daemon=True).start()
    threading.Thread(target=sim_loop, daemon=True).start()
    if FEEDBACK and not args.demo:
        threading.Thread(target=feedback_sender, daemon=True).start()

    bar = "=" * 70
    print(bar)
    print(" PVO AIR DEFENSE SIM - S-300PMU-2 FAVORIT  (TRAINING / OPFOR)")
    print(bar)
    print(" Console  : http://0.0.0.0:{0}/".format(args.port))
    print(" ATC feed : {0}".format("DEMO (self-generated)" if args.demo else args.atc))
    if not args.demo:
        print(" Feedback : {0}".format(
            "remove kills -> {0}:{1}".format(ATC_HOST, INJECT_PORT)
            if FEEDBACK else "disabled"))
    print(" Sites    : Columbia / Orangeburg / Aiken, SC")
    print(bar)
    print(" Ctrl+C to stop")
    print(bar)
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        srv.shutdown()


if __name__ == "__main__":
    main()
