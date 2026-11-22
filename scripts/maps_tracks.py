#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fold EXACT GPS movement tracks into the per-year files.

The per-year files hold visits + simplified routes (the meaningful layer). This adds
the dense ping-by-ping track per day from the RAW sources, so the map shows the actual
path travelled — not a straight line between stops:

  • Records.json (the raw firehose of older accounts, often over 1 GB) -> streamed with
    ijson when that package is installed (low memory); without it the file is read whole
    with the standard library, which needs about ten times its size in memory. An export
    without Records.json simply gets no tracks for those years.
  • Timeline2.json rawSignals (2024 tail) / Timeline.json rawSignals (2026)

Each day's raw points are simplified with Douglas-Peucker (~13 m tolerance, lng scaled
by cos(lat)) so the path SHAPE is exact but files stay small. Track source per day follows
the same single-owner rule as maps_days.py (old / timeline2 / timeline1) — no duplicates.
"""
import json, glob, os, math, datetime as dt
try:
    import ijson
except ImportError:
    ijson = None

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
BASE = os.path.join(settings.get("DATA_DIR"), "maps-takeout")
RECORDS = f"{BASE}/extracted/Location History (Timeline)/Records.json"
T2 = f"{BASE}/Timeline2.json"
T1 = f"{BASE}/Timeline.json"
VAULT_DATA = os.path.join(settings.get("VAULT_HOST_DIR"), "Maps/Timeline/data")
EPS = 0.00012          # ~13 m simplification tolerance (degrees)
MAX_RAW = 6000         # pre-downsample a day above this before DP (bounds runtime)

def perp(p, a, b):
    cl = math.cos(math.radians(a[0]))
    px, py = p[1] * cl, p[0]; ax, ay = a[1] * cl, a[0]; bx, by = b[1] * cl, b[0]
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

def dp(pts, eps=EPS):
    if len(pts) < 3:
        return pts
    if len(pts) > MAX_RAW:
        step = len(pts) // MAX_RAW + 1
        pts = pts[::step]
    keep = [False] * len(pts); keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        s, e = stack.pop()
        dmax, idx = 0.0, -1
        for i in range(s + 1, e):
            d = perp(pts[i], pts[s], pts[e])
            if d > dmax:
                dmax, idx = d, i
        if dmax > eps and idx != -1:
            keep[idx] = True; stack.append((s, idx)); stack.append((idx, e))
    return [pts[i] for i in range(len(pts)) if keep[i]]

def rnd(latlng):
    return [round(latlng[0], 5), round(latlng[1], 5)]

# ─── which day belongs to which source (from the per-year files) ───────────────
def load_owners():
    owner = {}; years = {}
    for p in sorted(glob.glob(f"{VAULT_DATA}/2*.json")):
        y = json.load(open(p)); years[p] = y
        for date, rec in y["days"].items():
            owner[date] = rec.get("source")
    return owner, years

def records_file():
    """Where this export keeps Records.json ('' when it has none). Takeout archives differ in
    how many folders they wrap it in."""
    if os.path.exists(RECORDS):
        return RECORDS
    found = sorted(glob.glob(f"{BASE}/extracted/**/Records.json", recursive=True))
    return found[0] if found else ""

def record_items(f):
    if ijson is not None:
        return ijson.items(f, "locations.item")
    return json.load(f).get("locations", [])

def tracks_from_records(want_days, path=None):
    """Stream the firehose; build a simplified track per wanted day. Chronological
    flush -> only one day's points are ever in memory."""
    out = {}; cur = None; buf = []; n = 0
    with open(path or RECORDS, "rb") as f:
        for loc in record_items(f):
            n += 1
            t = loc.get("timestamp")
            if not t:
                continue
            day = t[:10]
            if day != cur:
                if buf and cur in want_days:
                    out[cur] = [rnd(p) for p in dp(buf)]
                buf = []; cur = day
            la, lo = loc.get("latitudeE7"), loc.get("longitudeE7")
            if la is not None and lo is not None:
                buf.append((la / 1e7, lo / 1e7))
    if buf and cur in want_days:
        out[cur] = [rnd(p) for p in dp(buf)]
    return out, n

def tracks_from_rawsignals(path, want_days):
    out = {}
    if not os.path.exists(path):
        return out
    d = json.load(open(path))
    byday = {}
    for s in d.get("rawSignals", []):
        pos = s.get("position")
        if not pos:
            continue
        t = pos.get("timestamp", ""); day = t[:10]
        if day not in want_days:
            continue
        m = pos.get("LatLng", "")
        import re
        g = re.findall(r"-?\d+\.\d+", m)
        if len(g) >= 2:
            byday.setdefault(day, []).append((float(g[0]), float(g[1])))
    for day, pts in byday.items():
        out[day] = [rnd(p) for p in dp(pts)]
    return out

def main():
    owner, years = load_owners()
    old_days = {d for d, s in owner.items() if s == "old"}
    t2_days = {d for d, s in owner.items() if s == "timeline2"}
    t1_days = {d for d, s in owner.items() if s == "timeline1"}
    print(f"days by owner: old={len(old_days)}, timeline2={len(t2_days)}, timeline1={len(t1_days)}")

    records = records_file()
    if records:
        print(f"reading Records.json ({os.path.getsize(records) / 1e6:.0f} MB"
              f"{'' if ijson else ', whole file in memory: pip install ijson to stream it'})…", flush=True)
        rec_tracks, npts = tracks_from_records(old_days, records)
    else:
        print("no Records.json in this export: no tracks for the days of the older format", flush=True)
        rec_tracks, npts = {}, 0
    print(f"  processed {npts:,} raw points -> {len(rec_tracks):,} day-tracks", flush=True)
    t2_tracks = tracks_from_rawsignals(T2, t2_days)
    t1_tracks = tracks_from_rawsignals(T1, t1_days)
    print(f"  timeline2 tracks: {len(t2_tracks)} | timeline1 tracks: {len(t1_tracks)}")

    all_tracks = {**rec_tracks, **t2_tracks, **t1_tracks}
    tot_pts = sum(len(v) for v in all_tracks.values())
    attached = 0
    for p, y in years.items():
        for date, rec in y["days"].items():
            tr = all_tracks.get(date)
            if tr:
                rec["track"] = tr; attached += 1
        json.dump(y, open(p, "w"), ensure_ascii=False)

    print(f"attached tracks to {attached:,} days; {tot_pts:,} simplified track points total")
    for p in sorted(glob.glob(f"{VAULT_DATA}/2*.json")):
        print(f"  {os.path.basename(p)}: {os.path.getsize(p)/1e6:.1f} MB")

if __name__ == "__main__":
    main()
