#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DONOVIAN MILITARY ATC SYSTEM  -  v3 (Offline / Debian 9.3 / Firefox 52)
=============================================================

A fully self-contained, air-gapped tactical air-traffic-control display.

  * NO external Python dependencies  (standard library only)
  * NO internet access required      (Leaflet + map tiles served locally)
  * Python 3.5+                       (no f-strings, no async)
  * Firefox 52 compatible            (ES5 client JS, no SVG-CSS transforms)

INJECTION  --------------------------------------------------------------
Fake air traffic is injected over TCP on port 30001 (configurable).
Two line-delimited wire formats are accepted on the SAME port and are
auto-detected per line:

  1. JSON  (recommended for scenarios - simple and exact)
       {"icao":"AE1101","callsign":"VIPER01","lat":33.75,"lon":-84.39,
        "altitude":25000,"speed":420,"heading":270,"type":"military"}\n
     Aliases accepted: hex=icao, flight=callsign, alt=altitude,
                       gs=speed, track=heading.
     Send {"icao":"AE1101","delete":true} to drop a track immediately.

  2. ADS-B AVR  (Mode-S DF17, for radio-realism / dump1090 compatibility)
       *8D4840D6202CC371C32CE0576098;\n
     Compatible with the repo's send_traffic.py / adsbsend.py senders.

A turnkey injector is provided in inject_traffic.py.
"""

import socket
import threading
import json
import time
import random
import math
import os
import sys
import argparse

try:
    # Python 3
    from http.server import HTTPServer, BaseHTTPRequestHandler
    from socketserver import ThreadingMixIn
except ImportError:  # pragma: no cover - py2 guard, not expected
    from BaseHTTPServer import HTTPServer, BaseHTTPRequestHandler
    from SocketServer import ThreadingMixIn


# --------------------------------------------------------------------------
# Global state
# --------------------------------------------------------------------------
aircraft_list = []          # simulated background aircraft (objects)
received_aircraft = {}      # injected/received tracks: {icao: {...}}
removed_icaos = {}          # icao -> ts of removal (kill memory; suppresses re-add)
aircraft_lock = threading.Lock()

CONFIG = {
    "center_lat": 33.7490,
    "center_lon": -84.3880,
    "zoom": 11,
    "http_port": 8888,
    "adsb_port": 30001,
    "timeout": 30,          # seconds before a track goes stale and is dropped
    "kill_memory": 900,     # seconds to remember an eliminated track (suppress re-add)
    "title": "DONOVIAN MILITARY ATC",
    "subtitle": "TACTICAL AIR CONTROL",
    "site": "DONOVIA AOR",
    "rings_nm": [10, 20, 40],
}

message_count = 0           # total injected lines accepted (link-activity)
last_inject_time = 0.0      # wall-clock of most recent accepted injection


# --------------------------------------------------------------------------
# Simulated background aircraft (optional ambient traffic)
# --------------------------------------------------------------------------
STD_TURN_RATE = 3.0   # deg/sec  (standard rate turn, 2 min / 360 deg)


def geo_project(lat, lon, bearing_deg, dist_nm):
    """Great-circle destination point from lat/lon, bearing, distance(nm)."""
    br = math.radians(bearing_deg)
    d = dist_nm / 3440.065
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(d) +
                     math.cos(lat1) * math.sin(d) * math.cos(br))
    lon2 = lon1 + math.atan2(math.sin(br) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180


def geo_bearing(lat1, lon1, lat2, lon2):
    """Initial great-circle bearing from point 1 to point 2 (degrees)."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def geo_dist_nm(lat1, lon1, lat2, lon2):
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2) ** 2 +
         math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 3440.065 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def angle_diff(target, current):
    """Signed shortest angular difference target-current in [-180, 180]."""
    return (target - current + 540) % 360 - 180


class Aircraft(object):
    """Ambient aircraft that flies real-world straight legs with occasional
    standard-rate turns, vectoring back toward the site when it drifts out
    of range. Heading stays constant during a leg (no per-step jitter)."""

    def __init__(self, icao, callsign, center_lat, center_lon,
                 altitude, speed, ac_type='civilian'):
        self.icao = icao
        self.callsign = callsign
        self.center_lat = center_lat
        self.center_lon = center_lon
        self.altitude = altitude
        self.speed_knots = speed
        self.ac_type = ac_type
        self.max_range_nm = 45.0
        brg = random.uniform(0, 360)
        rng = random.uniform(3.0, self.max_range_nm * 0.6)
        self.lat, self.lon = geo_project(center_lat, center_lon, brg, rng)
        self.heading = random.uniform(0, 360)
        self.target_heading = self.heading
        self.turning = False
        self.next_turn_in = random.uniform(25, 90)   # seconds of straight flight
        self.clock = 0.0

    def _begin_turn(self, target):
        self.target_heading = target % 360
        self.turning = True

    def update(self, dt):
        if dt <= 0:
            return
        self.clock += dt

        rng = geo_dist_nm(self.center_lat, self.center_lon, self.lat, self.lon)
        if rng > self.max_range_nm and not self.turning:
            # gently vector back toward the site (a normal turn, not a reverse)
            back = geo_bearing(self.lat, self.lon,
                               self.center_lat, self.center_lon)
            self._begin_turn(back + random.uniform(-25, 25))
        elif (not self.turning) and self.clock >= self.next_turn_in:
            self.next_turn_in = self.clock + random.uniform(40, 120)
            if random.random() < 0.6:
                self._begin_turn(self.heading + random.uniform(-50, 50))

        if self.turning:
            diff = angle_diff(self.target_heading, self.heading)
            step = STD_TURN_RATE * dt
            if abs(diff) <= step:
                self.heading = self.target_heading
                self.turning = False
            else:
                self.heading = (self.heading +
                                (step if diff > 0 else -step)) % 360

        dist_nm = self.speed_knots * (dt / 3600.0)
        self.lat, self.lon = geo_project(self.lat, self.lon,
                                         self.heading, dist_nm)

    def get_position(self):
        return self.lat, self.lon

    def get_heading(self):
        return self.heading


# --------------------------------------------------------------------------
# Injection / ADS-B receiver on port 30001
# --------------------------------------------------------------------------
class ADSBReceiver(object):
    """Accepts injected traffic (JSON or ADS-B AVR) on a TCP port."""

    CHARSET = ("#ABCDEFGHIJKLMNOPQRSTUVWXYZ#####"
               " ###############0123456789######")

    def __init__(self, port):
        self.port = port
        self.running = False

    def start(self):
        self.running = True
        t = threading.Thread(target=self._serve)
        t.daemon = True
        t.start()

    def _serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('0.0.0.0', self.port))
        srv.listen(8)
        print("[INJECT] Listening on tcp/{0} (JSON + ADS-B AVR)".format(self.port))
        while self.running:
            try:
                cli, addr = srv.accept()
            except Exception:
                continue
            t = threading.Thread(target=self._handle, args=(cli, addr))
            t.daemon = True
            t.start()

    def _handle(self, cli, addr):
        print("[INJECT] Connect from {0}".format(addr))
        buf = ""
        try:
            cli.settimeout(120)
            while self.running:
                data = cli.recv(8192)
                if not data:
                    break
                buf += data.decode('ascii', 'ignore')
                while '\n' in buf:
                    line, buf = buf.split('\n', 1)
                    self._dispatch(line.strip())
        except Exception:
            pass
        finally:
            try:
                cli.close()
            except Exception:
                pass
        print("[INJECT] Disconnect {0}".format(addr))

    def _dispatch(self, line):
        if not line:
            return
        if line[0] == '{':
            self._handle_json(line)
        elif line[0] == '*' and line[-1] == ';':
            self._handle_avr(line[1:-1])

    # ---- JSON injection ---------------------------------------------------
    def _handle_json(self, line):
        global message_count, last_inject_time
        try:
            obj = json.loads(line)
        except Exception:
            return

        icao = obj.get('icao') or obj.get('hex')
        if not icao:
            return
        icao = str(icao).upper()

        with aircraft_lock:
            if obj.get('delete'):
                received_aircraft.pop(icao, None)
                # also remove a matching simulated aircraft, if any
                for i in range(len(aircraft_list) - 1, -1, -1):
                    if aircraft_list[i].icao == icao:
                        del aircraft_list[i]
                removed_icaos[icao] = time.time()   # remember the kill
                return

            # suppress re-creation of a recently eliminated track
            if _is_removed(icao):
                return

            ac = received_aircraft.get(icao)
            if ac is None:
                ac = _new_track(icao)
                received_aircraft[icao] = ac

            cs = obj.get('callsign', obj.get('flight'))
            if cs is not None:
                ac['callsign'] = str(cs).strip()
            for src, dst in (('lat', 'lat'), ('lon', 'lon'),
                             ('altitude', 'altitude'), ('alt', 'altitude'),
                             ('speed', 'speed'), ('gs', 'speed'),
                             ('heading', 'heading'), ('track', 'heading')):
                if src in obj and obj[src] is not None:
                    try:
                        ac[dst] = float(obj[src])
                    except (TypeError, ValueError):
                        pass
            t = obj.get('type')
            if t:
                t = str(t).lower()
                ac['type'] = t if t in ('civilian', 'military', 'unknown') else 'unknown'
            if 'squawk' in obj:
                ac['squawk'] = str(obj['squawk'])
            ac['last_seen'] = time.time()
            ac['source'] = 'inject'

        message_count += 1
        last_inject_time = time.time()

    # ---- ADS-B AVR injection (Mode-S DF17) --------------------------------
    def _handle_avr(self, msg_hex):
        global message_count, last_inject_time
        if len(msg_hex) != 28:
            return
        try:
            icao = msg_hex[2:8].upper()
            with aircraft_lock:
                if _is_removed(icao):
                    return
                ac = received_aircraft.get(icao)
                if ac is None:
                    ac = _new_track(icao)
                    received_aircraft[icao] = ac
                ac['last_seen'] = time.time()
                ac['source'] = 'adsb'

            me_bin = format(int(msg_hex[8:22], 16), '056b')
            tc = int(me_bin[0:5], 2)

            if 1 <= tc <= 4:
                cs = self._decode_callsign(msg_hex)
                if cs:
                    with aircraft_lock:
                        ac['callsign'] = cs
            elif 9 <= tc <= 18:
                lat, lon, alt = self._decode_position(me_bin, ac)
                with aircraft_lock:
                    if lat is not None and lon is not None:
                        ac['lat'] = lat
                        ac['lon'] = lon
                    if alt is not None:
                        ac['altitude'] = alt
            elif tc == 19:
                spd, hdg = self._decode_velocity(me_bin)
                with aircraft_lock:
                    if spd is not None:
                        ac['speed'] = spd
                    if hdg is not None:
                        ac['heading'] = hdg

            message_count += 1
            last_inject_time = time.time()
        except Exception:
            pass

    def _decode_callsign(self, msg_hex):
        try:
            me_bin = format(int(msg_hex[8:22], 16), '056b')
            cs = ""
            for i in range(8):
                code = int(me_bin[8 + i * 6:8 + i * 6 + 6], 2)
                cs += self.CHARSET[code]
            return cs.replace('#', '').strip()
        except Exception:
            return None

    def _decode_position(self, me_bin, ac):
        try:
            alt_bin = me_bin[8:20]
            alt_int = int(alt_bin, 2)
            q_bit = (alt_int >> 4) & 1
            if q_bit == 1:
                code = ((alt_int >> 5) << 4) | (alt_int & 0x0F)
                altitude = code * 25 - 1000
            else:
                altitude = None

            parity = int(me_bin[21])
            lat_cpr = int(me_bin[22:39], 2)
            lon_cpr = int(me_bin[39:56], 2)

            if parity == 0:
                ac['lat_e'] = lat_cpr
                ac['lon_e'] = lon_cpr
            else:
                ac['lat_o'] = lat_cpr
                ac['lon_o'] = lon_cpr

            if None in (ac['lat_e'], ac['lon_e'], ac['lat_o'], ac['lon_o']):
                return None, None, altitude

            return self._cpr_global(ac, parity) + (altitude,)
        except Exception:
            return None, None, None

    def _cpr_global(self, ac, parity):
        lat_e, lon_e = ac['lat_e'], ac['lon_e']
        lat_o, lon_o = ac['lat_o'], ac['lon_o']

        j = int(math.floor((59 * lat_e - 60 * lat_o) / 131072.0 + 0.5))
        lat_even = (360.0 / 60) * ((j % 60) + lat_e / 131072.0)
        lat_odd = (360.0 / 59) * ((j % 59) + lat_o / 131072.0)
        if lat_even >= 270:
            lat_even -= 360
        if lat_odd >= 270:
            lat_odd -= 360

        if self._nl(lat_even) != self._nl(lat_odd):
            return None, None

        if parity == 0:
            lat = lat_even
            nl = self._nl(lat)
            ni = max(nl, 1)
            cpr = lon_e
        else:
            lat = lat_odd
            nl = self._nl(lat)
            ni = max(nl - 1, 1)
            cpr = lon_o

        m = int(math.floor((lon_e * (nl - 1) - lon_o * nl) / 131072.0 + 0.5))
        lon = (360.0 / ni) * ((m % ni) + cpr / 131072.0)
        while lon >= 180:
            lon -= 360
        while lon < -180:
            lon += 360

        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
        return None, None

    @staticmethod
    def _nl(lat):
        if abs(lat) >= 87.0:
            return 1
        nz = 15.0
        a = 1.0 - math.cos(math.pi / (2.0 * nz))
        b = math.cos(math.pi * abs(lat) / 180.0) ** 2
        if b == 0 or 1.0 - a / b <= -1.0 or 1.0 - a / b >= 1.0:
            return 1
        return int(2.0 * math.pi / math.acos(1.0 - a / b))

    def _decode_velocity(self, me_bin):
        try:
            if int(me_bin[0:5], 2) != 19:
                return None, None
            ew_sign = int(me_bin[13])
            ew = int(me_bin[14:24], 2) - 1
            if ew_sign:
                ew = -ew
            ns_sign = int(me_bin[24])
            ns = int(me_bin[25:35], 2) - 1
            if ns_sign:
                ns = -ns
            spd = math.sqrt(ew * ew + ns * ns)
            hdg = math.degrees(math.atan2(ew, ns)) % 360
            return spd, hdg
        except Exception:
            return None, None


def _is_removed(icao):
    """True if icao was recently eliminated; also purges expired entries.
    Caller holds aircraft_lock."""
    if not removed_icaos:
        return False
    now = time.time()
    ttl = CONFIG['kill_memory']
    expired = [k for k, ts in removed_icaos.items() if now - ts > ttl]
    for k in expired:
        del removed_icaos[k]
    return icao in removed_icaos


def _new_track(icao):
    return {
        'icao': icao, 'callsign': None, 'lat': None, 'lon': None,
        'altitude': None, 'speed': None, 'heading': None, 'type': 'unknown',
        'squawk': None, 'last_seen': time.time(), 'source': 'inject',
        'lat_e': None, 'lon_e': None, 'lat_o': None, 'lon_o': None,
    }


# --------------------------------------------------------------------------
# Threaded HTTP server  (tile requests must not block the 1 Hz JSON poll)
# --------------------------------------------------------------------------
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# 1x1 transparent PNG used when a tile is missing
_BLANK_PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00'
              b'\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\n'
              b'IDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00'
              b'\x00IEND\xaeB`\x82')

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class WebHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass  # silence per-request logging

    # -- helpers ------------------------------------------------------------
    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if body is not None:
            if isinstance(body, str):
                body = body.encode('utf-8')
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/data/aircraft.json':
            self.serve_aircraft_json()
        elif path == '/' or path == '/index.html':
            self.serve_map_page()
        elif path == '/leaflet.css':
            self.serve_file(os.path.join('leaflet', 'leaflet.css'), 'text/css')
        elif path == '/leaflet.js':
            self.serve_file(os.path.join('leaflet', 'leaflet.js'),
                            'application/javascript')
        elif path.startswith('/tiles/'):
            self.serve_tile(path)
        elif path.startswith('/images/'):
            self.serve_file(os.path.join('leaflet', path[len('/images/'):]),
                            'image/png')
        elif path == '/health':
            self._send(200, 'text/plain', 'OK')
        else:
            try:
                self.send_error(404)
            except Exception:
                pass

    # -- tiles --------------------------------------------------------------
    def serve_tile(self, path):
        try:
            _, _, z, x, y = path.split('/')
            y = y.replace('.png', '')
            tile = os.path.join(SCRIPT_DIR, 'offline_maps', z, x, y + '.png')
            if os.path.isfile(tile):
                with open(tile, 'rb') as f:
                    data = f.read()
                self._send(200, 'image/png', data,
                           {'Cache-Control': 'max-age=604800'})
            else:
                self._send(200, 'image/png', _BLANK_PNG)
        except Exception:
            self._send(200, 'image/png', _BLANK_PNG)

    def serve_file(self, rel, ctype):
        full = os.path.join(SCRIPT_DIR, rel)
        try:
            if os.path.isfile(full):
                with open(full, 'rb') as f:
                    data = f.read()
                self._send(200, ctype, data, {'Cache-Control': 'max-age=604800'})
            else:
                self.send_error(404)
        except Exception:
            try:
                self.send_error(500)
            except Exception:
                pass

    # -- aircraft JSON ------------------------------------------------------
    def serve_aircraft_json(self):
        now = time.time()
        out = []
        with aircraft_lock:
            for ac in aircraft_list:
                lat, lon = ac.get_position()
                out.append({
                    "hex": ac.icao, "flight": ac.callsign,
                    "lat": lat, "lon": lon, "altitude": ac.altitude,
                    "track": ac.get_heading(), "speed": ac.speed_knots,
                    "type": ac.ac_type, "seen": 0, "source": "simulated",
                })
            stale = [k for k, v in received_aircraft.items()
                     if now - v['last_seen'] > CONFIG['timeout']]
            for k in stale:
                del received_aircraft[k]
            for icao, ac in received_aircraft.items():
                if ac['lat'] is None or ac['lon'] is None:
                    continue
                out.append({
                    "hex": ac['icao'], "flight": ac['callsign'] or icao,
                    "lat": ac['lat'], "lon": ac['lon'],
                    "altitude": ac['altitude'], "track": ac['heading'],
                    "speed": ac['speed'], "type": ac['type'],
                    "squawk": ac.get('squawk'),
                    "seen": int(now - ac['last_seen']), "source": ac['source'],
                })
        link = (now - last_inject_time) < 5.0 if last_inject_time else False
        body = json.dumps({
            "now": now, "messages": message_count,
            "link": link, "aircraft": out,
        })
        self._send(200, 'application/json', body,
                   {'Access-Control-Allow-Origin': '*',
                    'Cache-Control': 'no-cache'})

    # -- main page ----------------------------------------------------------
    def serve_map_page(self):
        html = PAGE_TEMPLATE
        rings = ",".join(str(r) for r in CONFIG['rings_nm'])
        for key, val in (
            ("__LAT__", repr(CONFIG['center_lat'])),
            ("__LON__", repr(CONFIG['center_lon'])),
            ("__ZOOM__", str(CONFIG['zoom'])),
            ("__TITLE__", CONFIG['title']),
            ("__SUBTITLE__", CONFIG['subtitle']),
            ("__SITE__", CONFIG['site']),
            ("__RINGS__", rings),
        ):
            html = html.replace(key, val)
        self._send(200, 'text/html', html)


# --------------------------------------------------------------------------
# Background-traffic update loop
# --------------------------------------------------------------------------
def update_loop():
    last = time.time()
    while True:
        now = time.time()
        dt = now - last
        last = now
        with aircraft_lock:
            for ac in aircraft_list:
                ac.update(dt)
        time.sleep(0.1)


# --------------------------------------------------------------------------
# Client page  (Firefox 52 / ES5 / offline)
# --------------------------------------------------------------------------
PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__ - TACTICAL AIR CONTROL</title>
<link rel="stylesheet" href="/leaflet.css"/>
<script src="/leaflet.js"></script>
<style>
  * { margin:0; padding:0; box-sizing:border-box; }
  html, body { height:100%; }
  body {
    font-family:'Courier New', Courier, monospace;
    background:#0d0d0d; color:#00ff66; overflow:hidden;
  }
  #map {
    position:absolute; top:0; left:0; right:420px; bottom:0;
    background:#0a0f0a;
  }
  .leaflet-container { background:#0a0f0a; }
  .grid-overlay {
    position:fixed; top:0; left:0; right:420px; bottom:0;
    pointer-events:none; z-index:450;
    background:
      repeating-linear-gradient(0deg, rgba(0,255,90,0.05) 0px, transparent 1px, transparent 44px),
      repeating-linear-gradient(90deg, rgba(0,255,90,0.05) 0px, transparent 1px, transparent 44px);
  }
  .scan-vignette {
    position:fixed; top:0; left:0; right:420px; bottom:0;
    pointer-events:none; z-index:451;
    box-shadow: inset 0 0 220px rgba(0,0,0,0.85);
  }
  .sidebar {
    position:fixed; right:0; top:0; bottom:0; width:420px;
    background:linear-gradient(180deg,#202420 0%,#0d0d0d 100%);
    border-left:3px solid #3a4a3a; overflow-y:auto; z-index:2000;
    box-shadow:-5px 0 18px rgba(0,0,0,0.6);
  }
  .classification {
    background:#8b7355; color:#0d0d0d; padding:7px; text-align:center;
    font-size:9px; font-weight:bold; letter-spacing:2px;
  }
  .header {
    background:linear-gradient(180deg,#2c322c 0%,#1c201c 100%);
    padding:16px; text-align:center; border-bottom:3px solid #3a4a3a;
  }
  .header .star { font-size:26px; color:#c4a86a; }
  .header h1 { color:#dfe5df; font-size:18px; letter-spacing:3px; margin-top:4px; }
  .header .sub { color:#c4a86a; font-size:11px; letter-spacing:2px; margin-top:3px; }
  .header .site { color:#7a8a7a; font-size:10px; letter-spacing:1px; margin-top:3px; }
  .status-bar {
    display:flex; padding:12px; gap:8px;
    background:rgba(40,46,40,0.5); border-bottom:2px solid #3a4a3a;
  }
  .status-item { flex:1; text-align:center; }
  .status-label { display:block; font-size:9px; color:#7a8a7a; letter-spacing:1px; }
  .status-value {
    display:block; font-size:16px; color:#00ff66; font-weight:bold; margin-top:4px;
    text-shadow:0 0 8px rgba(0,255,90,0.5);
  }
  #link.up { color:#00ff66; } #link.down { color:#ff5b5b; text-shadow:0 0 8px rgba(255,80,80,0.5); }
  .list-title {
    padding:10px 14px; font-size:10px; letter-spacing:2px; color:#7a8a7a;
    border-bottom:1px solid #2a302a;
  }
  .aircraft-list { padding:12px; }
  .aircraft-item {
    background:linear-gradient(90deg,rgba(40,46,40,0.85),rgba(20,24,20,0.6));
    border:1px solid #3a4a3a; border-left:3px solid #00ff66;
    padding:10px 12px; margin-bottom:9px; cursor:pointer;
  }
  .aircraft-item.mil  { border-left-color:#ffb000; }
  .aircraft-item.unk  { border-left-color:#27c4d4; }
  .aircraft-item.sel  { background:linear-gradient(90deg,rgba(60,66,60,0.95),rgba(36,40,36,0.8)); }
  .ac-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:7px; }
  .ac-call { font-size:14px; font-weight:bold; color:#00ff66; }
  .aircraft-item.mil .ac-call { color:#ffb000; }
  .ac-tag {
    font-size:9px; padding:2px 7px; background:#3a4a3a; color:#cfe5cf;
    letter-spacing:1px; border-radius:2px;
  }
  .ac-tag.rcv { background:#27c4d4; color:#04222a; }
  .ac-tag.mil { background:#ffb000; color:#241800; }
  .ac-data { display:grid; grid-template-columns:1fr 1fr; gap:5px 10px; font-size:11px; }
  .d-row { display:flex; justify-content:space-between; }
  .d-k { color:#7a8a7a; } .d-v { color:#cfe5cf; font-weight:bold; }
  .empty { color:#5a6a5a; padding:20px; text-align:center; font-size:12px; }
  .notice {
    position:fixed; bottom:10px; left:10px; z-index:1000;
    background:rgba(13,13,13,0.9); border:1px solid #8b7355; color:#c4a86a;
    padding:8px 12px; font-size:10px; letter-spacing:1px;
  }
  ::-webkit-scrollbar { width:9px; }
  ::-webkit-scrollbar-track { background:#0d0d0d; }
  ::-webkit-scrollbar-thumb { background:#3a4a3a; }
  .ac-glyph { width:26px; height:26px; }
  .leaflet-popup-content-wrapper, .leaflet-popup-tip {
    background:#161a16; color:#cfe5cf; border:1px solid #3a4a3a;
  }
  .leaflet-popup-content { font-family:'Courier New',monospace; font-size:12px; }
</style>
</head>
<body>
<div id="map"></div>
<div class="grid-overlay"></div>
<div class="scan-vignette"></div>

<div class="sidebar">
  <div class="classification">UNCLASSIFIED // FOR TRAINING USE ONLY</div>
  <div class="header">
    <div class="star">&#9733;</div>
    <h1>__TITLE__</h1>
    <div class="sub">__SUBTITLE__</div>
    <div class="site">SITE: __SITE__</div>
  </div>
  <div class="status-bar">
    <div class="status-item"><span class="status-label">TRACKS</span><span class="status-value" id="count">0</span></div>
    <div class="status-item"><span class="status-label">LINK 30001</span><span class="status-value down" id="link">--</span></div>
    <div class="status-item"><span class="status-label">ZULU</span><span class="status-value" id="zulu">00:00:00Z</span></div>
  </div>
  <div class="list-title">CONTACT LIST</div>
  <div class="aircraft-list" id="list"><div class="empty">NO CONTACTS</div></div>
</div>
<div class="notice">TACTICAL AIR CONTROL v3 | OFFLINE | DEBIAN 9 / FIREFOX 52</div>

<script>
/* ---- ES5 only: no arrow fns, no template strings, no SVG-CSS transforms ---- */
var CENTER = [__LAT__, __LON__];
var ZOOM = __ZOOM__;
var RING_NM = [__RINGS__];
var markers = {};      /* icao -> L.marker (with _from/_to/_course/_actype) */
var lastPoll = 0;      /* ms timestamp of previous poll, for interp interval */
var selected = null;
var map = null;
var lastZoom = ZOOM;          /* tracks zoom level to detect user zoom-out */
var suppressZoomClose = false;/* set during programmatic zoom-to-plane */
var FOCUS_ZOOM = 12;          /* zoom level when focusing a contact */

function colorFor(t) {
  if (t === 'military') return '#ffb000';
  if (t === 'unknown')  return '#27c4d4';
  return '#00ff66';
}

/* Initial great-circle bearing from (la1,lo1) to (la2,lo2), degrees 0..360. */
function jbearing(la1, lo1, la2, lo2) {
  var p1 = la1 * Math.PI / 180, p2 = la2 * Math.PI / 180;
  var dl = (lo2 - lo1) * Math.PI / 180;
  var y = Math.sin(dl) * Math.cos(p2);
  var x = Math.cos(p1) * Math.sin(p2) -
          Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
  return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
}

/* Approx distance between two close points in metres (good enough for gating). */
function jdist(la1, lo1, la2, lo2) {
  var dLat = (la2 - la1) * 111320.0;
  var dLon = (lo2 - lo1) * 111320.0 * Math.cos(la1 * Math.PI / 180);
  return Math.sqrt(dLat * dLat + dLon * dLon);
}

/* Aircraft glyph as an HTML div. The art points NORTH (up) at 0 deg; CSS
   rotate() is clockwise, so rotating by the compass course points the nose
   along the actual direction of travel. CSS transform on a DIV works in
   FF52 (it does NOT work on an <svg> element until FF55). */
function glyphHTML(color, course) {
  var deg = (course === null || course === undefined) ? 0 : course;
  return '<div class="ac-glyph" style="transform:rotate(' + deg + 'deg);' +
         '-webkit-transform:rotate(' + deg + 'deg);">' +
         '<svg width="26" height="26" viewBox="0 0 24 24">' +
         '<path fill="' + color + '" stroke="#06210f" stroke-width="1" ' +
         'd="M12 2 L14 11 L22 15 L22 17 L13 14 L13 20 L16 22 L16 23 L12 22 ' +
         'L8 23 L8 22 L11 20 L11 14 L2 17 L2 15 L10 11 Z"/></svg></div>';
}

function makeIcon(type, course) {
  return L.divIcon({
    html: glyphHTML(colorFor(type), course),
    iconSize: [26, 26], iconAnchor: [13, 13], className: 'ac-divicon'
  });
}

function initMap() {
  if (typeof L === 'undefined') {
    document.getElementById('map').innerHTML =
      '<div style="color:#ff5b5b;padding:24px;font-family:monospace">' +
      'LEAFLET NOT FOUND. Ensure leaflet/leaflet.js and leaflet/leaflet.css exist.' +
      '</div>';
    return;
  }
  map = L.map('map', { zoomControl: true, attributionControl: false })
         .setView(CENTER, ZOOM);
  lastZoom = map.getZoom();

  /* Dismiss any open contact popup when the operator drags the map... */
  map.on('dragstart', function () { map.closePopup(); });
  /* ...or zooms out (a programmatic zoom-to-plane is exempted via the flag). */
  map.on('zoomend', function () {
    var z = map.getZoom();
    if (suppressZoomClose) { suppressZoomClose = false; lastZoom = z; return; }
    if (z < lastZoom) { map.closePopup(); }
    lastZoom = z;
  });
  L.tileLayer('/tiles/{z}/{x}/{y}.png', {
    maxZoom: 13, minZoom: 8, tileSize: 256,
    errorTileUrl: '/tiles/0/0/0.png'
  }).addTo(map);

  /* Site marker */
  L.circleMarker(CENTER, {
    radius: 5, color: '#c4a86a', weight: 2, fillColor: '#c4a86a', fillOpacity: 0.9
  }).addTo(map);

  /* Range rings (nm -> metres) and bearing spokes */
  var i, r, j, ang, pt;
  for (i = 0; i < RING_NM.length; i++) {
    r = RING_NM[i] * 1852.0;
    L.circle(CENTER, {
      radius: r, color: '#1f8f4a', weight: 1, opacity: 0.5,
      fill: false, dashArray: '4,6'
    }).addTo(map);
  }
  var maxR = (RING_NM.length ? RING_NM[RING_NM.length - 1] : 40) * 1852.0;
  for (j = 0; j < 360; j += 45) {
    ang = j * Math.PI / 180.0;
    /* approximate offset in degrees for a short spoke */
    var dLat = (maxR * Math.cos(ang)) / 111320.0;
    var dLon = (maxR * Math.sin(ang)) /
               (111320.0 * Math.cos(CENTER[0] * Math.PI / 180.0));
    L.polyline([CENTER, [CENTER[0] + dLat, CENTER[1] + dLon]], {
      color: '#1f8f4a', weight: 1, opacity: 0.3
    }).addTo(map);
  }
}

function fmt(v, suffix, round) {
  if (v === null || v === undefined) return 'N/A';
  var n = round ? Math.round(v) : v;
  return n + (suffix || '');
}

function rebuildIcon(icao, m) {
  m.setIcon(makeIcon(m._actype, m._course));
}

function applyCourse(m) {
  var el = m.getElement();
  if (!el) return;
  var g = el.getElementsByClassName('ac-glyph')[0];
  if (g && m._course !== null && m._course !== undefined) {
    g.style.transform = 'rotate(' + m._course + 'deg)';
    g.style.webkitTransform = 'rotate(' + m._course + 'deg)';
  }
}

/* Smooth animation: every marker eases from its last shown position (_from)
   to the latest reported position (_to) over the poll interval, so tracks
   glide instead of stepping. Orientation is the bearing of that segment
   (course over ground) -> the nose always points where it is actually
   moving, regardless of what heading the source reported. */
function animate() {
  var now = Date.now(), icao, m, f, lat, lon;
  for (icao in markers) {
    if (!markers.hasOwnProperty(icao)) continue;
    m = markers[icao];
    if (!m._to) continue;
    f = m._dur > 0 ? (now - m._t0) / m._dur : 1;
    if (f > 1) f = 1; if (f < 0) f = 0;
    lat = m._from[0] + (m._to[0] - m._from[0]) * f;
    lon = m._from[1] + (m._to[1] - m._from[1]) * f;
    m.setLatLng([lat, lon]);
  }
  if (window.requestAnimationFrame) { requestAnimationFrame(animate); }
}

/* Feed a marker a fresh target position and update its course over ground. */
function feed(m, lat, lon, interval) {
  var ll = m.getLatLng();
  m._from = [ll.lat, ll.lng];
  m._to = [lat, lon];
  m._t0 = Date.now();
  m._dur = interval;
  /* only re-aim when the aircraft actually moved (avoids jitter when idle) */
  if (jdist(m._from[0], m._from[1], lat, lon) > 8) {
    var c = jbearing(m._from[0], m._from[1], lat, lon);
    if (m._course === undefined || m._course === null) {
      m._course = c;
    } else {
      /* small low-pass so the nose turns smoothly through a maneuver */
      var d = ((c - m._course + 540) % 360) - 180;
      m._course = (m._course + d * 0.5 + 360) % 360;
    }
    applyCourse(m);
  }
}

function popupHTML(ac) {
  return '<b>' + (ac.flight || ac.hex) + '</b><br>' +
    'ICAO: ' + ac.hex + '<br>' +
    'ALT: ' + fmt(ac.altitude, ' ft', true) + '<br>' +
    'SPD: ' + fmt(ac.speed, ' kts', true) + '<br>' +
    'HDG: ' + fmt(ac.track, ' deg', true) + '<br>' +
    'SRC: ' + (ac.source || '').toUpperCase();
}

function update() {
  if (!map) return;
  fetch('/data/aircraft.json', { cache: 'no-store' })
    .then(function (r) { return r.json(); })
    .then(function (data) {
      var seen = {}, list = data.aircraft, i, ac, icao;
      var nowt = Date.now();
      var interval = lastPoll ? (nowt - lastPoll) : 1000;
      if (interval < 200) interval = 200;
      if (interval > 4000) interval = 4000;
      lastPoll = nowt;

      var link = document.getElementById('link');
      if (data.link) { link.textContent = 'UP'; link.className = 'status-value up'; }
      else { link.textContent = 'IDLE'; link.className = 'status-value down'; }
      document.getElementById('count').textContent = list.length;

      for (i = 0; i < list.length; i++) {
        ac = list[i]; icao = ac.hex;
        if (ac.lat === null || ac.lon === null) continue;
        seen[icao] = true;
        if (markers[icao]) {
          var m = markers[icao];
          if (m._actype !== ac.type) { m._actype = ac.type; rebuildIcon(icao, m); applyCourse(m); }
          feed(m, ac.lat, ac.lon, interval);
          m._acpopup = popupHTML(ac);
          if (m.isPopupOpen && m.isPopupOpen()) { m.setPopupContent(m._acpopup); }
        } else {
          var mk = L.marker([ac.lat, ac.lon], {
            icon: makeIcon(ac.type, ac.track),
            title: ac.flight || ac.hex
          }).addTo(map);
          mk._acicao = icao;
          mk._actype = ac.type;
          mk._acpopup = popupHTML(ac);
          mk._course = (ac.track === null || ac.track === undefined) ? null : ac.track;
          mk._from = [ac.lat, ac.lon];
          mk._to = [ac.lat, ac.lon];
          mk._t0 = Date.now();
          mk._dur = interval;
          mk.on('click', (function (mm) {
            return function () { mm.bindPopup(mm._acpopup).openPopup(); selectRow(mm._acicao); };
          })(mk));
          markers[icao] = mk;
          applyCourse(mk);
        }
      }
      for (icao in markers) {
        if (markers.hasOwnProperty(icao) && !seen[icao]) {
          map.removeLayer(markers[icao]);
          delete markers[icao];
        }
      }
      renderList(list);
    })
    ['catch'](function () {
      var link = document.getElementById('link');
      link.textContent = 'ERR'; link.className = 'status-value down';
    });
}

function classFor(t) { return t === 'military' ? 'mil' : (t === 'unknown' ? 'unk' : ''); }

function renderList(list) {
  var box = document.getElementById('list'), i, ac, html = '';
  if (!list.length) { box.innerHTML = '<div class="empty">NO CONTACTS</div>'; return; }
  for (i = 0; i < list.length; i++) {
    ac = list[i];
    var cls = classFor(ac.type);
    var tag = ac.source === 'simulated' ? 'SIM' : 'RCV';
    var tagcls = ac.type === 'military' ? 'mil' : (ac.source === 'simulated' ? '' : 'rcv');
    html += '<div class="aircraft-item ' + cls + (ac.hex === selected ? ' sel' : '') +
            '" data-icao="' + ac.hex + '">' +
      '<div class="ac-head"><span class="ac-call">' + (ac.flight || ac.hex) +
      '</span><span class="ac-tag ' + tagcls + '">' + tag + '</span></div>' +
      '<div class="ac-data">' +
        row('LAT', ac.lat === null ? 'N/A' : ac.lat.toFixed(4)) +
        row('LON', ac.lon === null ? 'N/A' : ac.lon.toFixed(4)) +
        row('ALT', fmt(ac.altitude, ' ft', true)) +
        row('HDG', fmt(ac.track, '', true)) +
        row('SPD', fmt(ac.speed, ' kt', true)) +
        row('ICAO', ac.hex) +
      '</div></div>';
  }
  box.innerHTML = html;
  var items = box.getElementsByClassName('aircraft-item');
  for (i = 0; i < items.length; i++) {
    items[i].onclick = (function (ic) {
      return function () {
        selectRow(ic);
        var m = markers[ic];
        if (m) {
          suppressZoomClose = true;   /* this zoom must not close the popup */
          map.setView(m.getLatLng(), Math.max(map.getZoom(), FOCUS_ZOOM),
                      { animate: false });
          lastZoom = map.getZoom();
          suppressZoomClose = false;
          m.bindPopup(m._acpopup).openPopup();
        }
      };
    })(items[i].getAttribute('data-icao'));
  }
}

function row(k, v) {
  return '<div class="d-row"><span class="d-k">' + k +
         '</span><span class="d-v">' + v + '</span></div>';
}

function selectRow(icao) { selected = icao; }

function tick() {
  var d = new Date();
  function p(n) { n = '' + n; return n.length < 2 ? '0' + n : n; }
  document.getElementById('zulu').textContent =
    p(d.getUTCHours()) + ':' + p(d.getUTCMinutes()) + ':' + p(d.getUTCSeconds()) + 'Z';
}

initMap();
update();
tick();
setInterval(update, 1000);
setInterval(tick, 1000);
if (window.requestAnimationFrame) { requestAnimationFrame(animate); }
else { setInterval(animate, 60); }
</script>
</body>
</html>"""


# --------------------------------------------------------------------------
# Startup
# --------------------------------------------------------------------------
def spawn_background(n):
    mil = ["VIPER", "SNAKE", "EAGLE", "HAWK", "RAVEN", "GHOST", "SABER"]
    civ = ["AAL", "DAL", "UAL", "SWA", "JBU"]
    for _ in range(n):
        if random.random() < 0.35:
            cs = random.choice(mil) + str(random.randint(1, 99)).zfill(2)
            t = "military"
        else:
            cs = random.choice(civ) + str(random.randint(1000, 9999))
            t = "civilian"
        icao = "{0:06X}".format(random.randint(0xA00000, 0xAFFFFF))
        alt = random.randint(80, 400) * 100
        spd = random.randint(220, 540)
        aircraft_list.append(Aircraft(icao, cs, CONFIG['center_lat'],
                                      CONFIG['center_lon'], alt, spd, t))


def main():
    ap = argparse.ArgumentParser(description="Offline tactical ATC display")
    ap.add_argument('--lat', type=float, default=CONFIG['center_lat'])
    ap.add_argument('--lon', type=float, default=CONFIG['center_lon'])
    ap.add_argument('--zoom', type=int, default=CONFIG['zoom'])
    ap.add_argument('--http-port', type=int, default=CONFIG['http_port'])
    ap.add_argument('--adsb-port', type=int, default=CONFIG['adsb_port'])
    ap.add_argument('--timeout', type=int, default=CONFIG['timeout'],
                    help="seconds before a stale track is dropped")
    ap.add_argument('--kill-memory', type=int, default=CONFIG['kill_memory'],
                    help="seconds to remember an eliminated track (suppress re-add)")
    ap.add_argument('--sim', type=int, default=0,
                    help="number of ambient simulated aircraft (0 = injected only)")
    ap.add_argument('--title', default=CONFIG['title'])
    ap.add_argument('--subtitle', default=CONFIG['subtitle'])
    ap.add_argument('--site', default=CONFIG['site'])
    args = ap.parse_args()

    CONFIG['center_lat'] = args.lat
    CONFIG['center_lon'] = args.lon
    CONFIG['zoom'] = args.zoom
    CONFIG['http_port'] = args.http_port
    CONFIG['adsb_port'] = args.adsb_port
    CONFIG['timeout'] = args.timeout
    CONFIG['kill_memory'] = args.kill_memory
    CONFIG['title'] = args.title
    CONFIG['subtitle'] = args.subtitle
    CONFIG['site'] = args.site

    if args.sim > 0:
        spawn_background(args.sim)

    ADSBReceiver(CONFIG['adsb_port']).start()
    t = threading.Thread(target=update_loop)
    t.daemon = True
    t.start()

    bar = "=" * 70
    print(bar)
    print(" DONOVIAN MILITARY ATC SYSTEM v3  -  OFFLINE / DEBIAN 9 / FIREFOX 52")
    print(bar)
    print(" Center      : {0}, {1}  (zoom {2})".format(
        CONFIG['center_lat'], CONFIG['center_lon'], CONFIG['zoom']))
    print(" Web display : http://0.0.0.0:{0}/".format(CONFIG['http_port']))
    print(" Inject port : tcp/{0}  (JSON + ADS-B AVR)".format(CONFIG['adsb_port']))
    print(" Ambient sim : {0} aircraft".format(args.sim))
    print(" Stale drop  : {0}s".format(CONFIG['timeout']))
    print(bar)
    print(" Ctrl+C to stop")
    print(bar)

    srv = ThreadingHTTPServer(('0.0.0.0', CONFIG['http_port']), WebHandler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        srv.shutdown()


if __name__ == "__main__":
    main()
