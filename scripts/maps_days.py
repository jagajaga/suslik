#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Consolidate ALL Google Maps location sources into one deduplicated per-day dataset.

Sources (parsing adapted from kurupted/google-maps-timeline-viewer):
  • OLD Semantic   `extracted/**/Semantic Location History/**/*.json`  (named, waypointPath)
  • Timeline2.json (semanticSegments, 2014→2024-12, OVERLAPS old)
  • Timeline.json  (semanticSegments, 2026-03→2026-06)

DEDUP (critical — sources overlap): each calendar day is owned by EXACTLY ONE source,
chosen by priority OLD > Timeline2 > Timeline1. Two sources never contribute to the same
day, so nothing is double-counted. Items within a day are additionally keyed by startTime.

Outputs (under maps-takeout/):
  • days/YYYY-MM-DD.json   normalized per-day (visits + activities + paths) — scriptable
  • merged-timeline.json   on-device semanticSegments, dedup'd — load into the viewer
"""
import json, glob, os, re, collections, datetime as dt

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
BASE = os.path.join(settings.get("DATA_DIR"), "maps-takeout")
SEM_GLOB = f"{BASE}/extracted/**/Semantic Location History/**/*.json"
NEW_FILES = [("timeline2", f"{BASE}/Timeline2.json"), ("timeline1", f"{BASE}/Timeline.json")]
DAYS_DIR = f"{BASE}/days"
MERGED = f"{BASE}/merged-timeline.json"
VAULT_DATA = os.path.join(settings.get("VAULT_HOST_DIR"), "Maps/Timeline/data")   # per-year, plugin reads these

def ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

def daykey(t):
    return t.date().isoformat() if t else None

def e7(v):
    return round(v / 1e7, 7) if isinstance(v, (int, float)) else None

def geo(s):  # "48.85°, 2.33°" -> (48.85, 2.33)
    m = re.findall(r"-?\d+\.\d+", s or "")
    return (float(m[0]), float(m[1])) if len(m) >= 2 else (None, None)

# ─── per-source parse into a flat list of (daykey, kind, item, raw_segment) ─────
def parse_old():
    """OLD Semantic -> normalized items + an on-device segment for the merged file."""
    out = collections.defaultdict(lambda: {"visits": [], "activities": [], "paths": []})
    segs = collections.defaultdict(list)
    for f in sorted(glob.glob(SEM_GLOB, recursive=True)):
        try:
            obj = json.load(open(f))
        except Exception:
            continue
        for o in obj.get("timelineObjects", []):
            if "placeVisit" in o:
                pv = o["placeVisit"]; loc = pv.get("location", {}); d = pv.get("duration", {})
                a, b = ts(d.get("startTimestamp", "")), ts(d.get("endTimestamp", ""))
                k = daykey(a)
                if not k:
                    continue
                lat, lng = e7(loc.get("latitudeE7")), e7(loc.get("longitudeE7"))
                out[k]["visits"].append({
                    "placeId": loc.get("placeId"), "name": loc.get("name"),
                    "address": (loc.get("address", "") or "").replace("\n", ", "),
                    "lat": lat, "lng": lng, "start": d.get("startTimestamp"),
                    "end": d.get("endTimestamp"),
                    "minutes": round((b - a).total_seconds() / 60) if a and b else None,
                    "semanticType": loc.get("semanticType")})
                segs[k].append({"startTime": d.get("startTimestamp"), "endTime": d.get("endTimestamp"),
                                "visit": {"topCandidate": {"placeId": loc.get("placeId") or "",
                                    "semanticType": loc.get("semanticType") or "UNKNOWN",
                                    "placeLocation": {"latLng": f"{lat}°, {lng}°"}}, "probability": 1.0}})
            elif "activitySegment" in o:
                seg = o["activitySegment"]; d = seg.get("duration", {})
                a, b = ts(d.get("startTimestamp", "")), ts(d.get("endTimestamp", ""))
                k = daykey(a)
                if not k:
                    continue
                # exact path: prefer simplifiedRawPath (timestamped), else waypointPath
                pts = []
                for p in seg.get("simplifiedRawPath", {}).get("points", []):
                    pts.append([e7(p.get("latE7")), e7(p.get("lngE7")), p.get("timestamp")])
                if not pts:
                    for w in seg.get("waypointPath", {}).get("waypoints", []):
                        pts.append([e7(w.get("latE7")), e7(w.get("lngE7")), None])
                sl, el = seg.get("startLocation", {}), seg.get("endLocation", {})
                out[k]["activities"].append({
                    "type": seg.get("activityType"), "km": round((seg.get("distance", 0) or 0) / 1000, 2),
                    "start": [e7(sl.get("latitudeE7")), e7(sl.get("longitudeE7"))],
                    "end": [e7(el.get("latitudeE7")), e7(el.get("longitudeE7"))],
                    "startTime": d.get("startTimestamp"), "endTime": d.get("endTimestamp"),
                    "path": pts})
                tlp = [{"point": f"{p[0]}°, {p[1]}°", "time": p[2]} for p in pts if p[0]]
                seg_obj = {"startTime": d.get("startTimestamp"), "endTime": d.get("endTimestamp"),
                           "activity": {"start": {"latLng": f"{e7(sl.get('latitudeE7'))}°, {e7(sl.get('longitudeE7'))}°"},
                                        "end": {"latLng": f"{e7(el.get('latitudeE7'))}°, {e7(el.get('longitudeE7'))}°"},
                                        "distanceMeters": seg.get("distance", 0) or 0,
                                        "topCandidate": {"type": seg.get("activityType") or "UNKNOWN"}}}
                if tlp:
                    seg_obj["timelinePath"] = tlp
                segs[k].append(seg_obj)
    return out, segs

def parse_new(path):
    """NEW semanticSegments -> normalized items; segments pass through (already on-device)."""
    out = collections.defaultdict(lambda: {"visits": [], "activities": [], "paths": []})
    segs = collections.defaultdict(list)
    seen = collections.defaultdict(set)   # per-day (start,end) -> drop nested-place visit duplicates
    if not os.path.exists(path):
        return out, segs
    d = json.load(open(path))
    for s in d.get("semanticSegments", []):
        a = ts(s.get("startTime", "")); b = ts(s.get("endTime", ""))
        k = daykey(a)
        if not k:
            continue
        if "visit" in s:
            vkey = (s.get("startTime"), s.get("endTime"))
            if vkey in seen[k]:
                continue          # the new format stores each visit at hierarchyLevel 0 AND 1 — keep one
            seen[k].add(vkey)
            tc = s["visit"].get("topCandidate", {}); lat, lng = geo(tc.get("placeLocation", {}).get("latLng", ""))
            out[k]["visits"].append({"placeId": tc.get("placeId"), "name": None, "address": None,
                "lat": lat, "lng": lng, "start": s.get("startTime"), "end": s.get("endTime"),
                "minutes": round((b - a).total_seconds() / 60) if a and b else None,
                "semanticType": tc.get("semanticType")})
            segs[k].append(s)
        elif "activity" in s:
            act = s["activity"]; sl, el = geo(act.get("start", {}).get("latLng", "")), geo(act.get("end", {}).get("latLng", ""))
            out[k]["activities"].append({"type": act.get("topCandidate", {}).get("type"),
                "km": round((act.get("distanceMeters", 0) or 0) / 1000, 2), "start": list(sl), "end": list(el),
                "startTime": s.get("startTime"), "endTime": s.get("endTime"), "path": []})
            segs[k].append(s)
        elif "timelinePath" in s:
            pts = [[*geo(p.get("point", "")), p.get("time")] for p in s["timelinePath"]]
            out[k]["paths"].append({"startTime": s.get("startTime"), "path": pts})
            segs[k].append(s)
    return out, segs

# ─── merge with per-day single-source ownership ────────────────────────────────
def main():
    old_items, old_segs = parse_old()
    t2_items, t2_segs = parse_new(NEW_FILES[0][1])
    t1_items, t1_segs = parse_new(NEW_FILES[1][1])

    owner = {}              # daykey -> source label
    all_days = set(old_items) | set(t2_items) | set(t1_items)
    for k in all_days:
        owner[k] = "old" if k in old_items else ("timeline2" if k in t2_items else "timeline1")

    items_by_src = {"old": old_items, "timeline2": t2_items, "timeline1": t1_items}
    segs_by_src = {"old": old_segs, "timeline2": t2_segs, "timeline1": t1_segs}

    os.makedirs(VAULT_DATA, exist_ok=True)
    merged_segs = []
    stats = collections.Counter()
    by_year = collections.defaultdict(dict)            # 'YYYY' -> {date: rec}
    tot_v = tot_a = tot_p = 0
    for k in sorted(all_days):
        src = owner[k]
        rec = items_by_src[src][k]
        by_year[k[:4]][k] = {"source": src, **rec}
        merged_segs.extend(segs_by_src[src][k])
        stats[src] += 1
        tot_v += len(rec["visits"]); tot_a += len(rec["activities"]); tot_p += len(rec["paths"])

    index = {}
    for y, days in by_year.items():
        path = f"{VAULT_DATA}/{y}.json"
        json.dump({"year": int(y), "days": days}, open(path, "w"), ensure_ascii=False)
        index[y] = {"days": len(days), "visits": sum(len(d["visits"]) for d in days.values()),
                    "first": min(days), "last": max(days), "mb": round(os.path.getsize(path)/1e6, 1)}
    json.dump(index, open(f"{VAULT_DATA}/index.json", "w"), ensure_ascii=False, indent=1)

    with open(MERGED, "w") as fh:
        json.dump({"semanticSegments": merged_segs}, fh, ensure_ascii=False)

    print(f"per-YEAR files written -> {VAULT_DATA}/  ({len(by_year)} years)")
    for y in sorted(index):
        print(f"  {y}.json: {index[y]['days']:3d} days, {index[y]['visits']:5,} visits, {index[y]['mb']} MB")
    print(f"  by source: " + ", ".join(f"{s}={n:,}" for s, n in stats.most_common()))
    print(f"  overlap days SKIPPED (in Timeline2 but owned by old): "
          f"{len(set(t2_items) & set(old_items)):,}")
    print(f"  total visits {tot_v:,} | activities {tot_a:,} | path-segs {tot_p:,}")
    print(f"merged on-device file: {MERGED} ({os.path.getsize(MERGED)//1024//1024} MB, {len(merged_segs):,} segments)")
    # sample a travel day
    sample = next((k for k in sorted(all_days) if k.startswith("2018-08")), sorted(all_days)[len(all_days)//2])
    sample_path = f"{DAYS_DIR}/{sample}.json"
    # F-007: per-day files are written by maps_timeline.py, not here — skip the diagnostic
    # sample gracefully instead of crashing with FileNotFoundError when they're absent.
    if os.path.exists(sample_path):
        print(f"\n--- sample day {sample} ({owner[sample]}) ---")
        r = json.load(open(sample_path))
        for v in r["visits"][:6]:
            print(f"  VISIT {v['start'][11:16] if v['start'] else '?'}  {(v['name'] or v.get('semanticType') or '?')[:40]}  ({v['minutes']}min)")
        for ac in r["activities"][:6]:
            print(f"  MOVE  {ac['type']}  {ac['km']}km  {len(ac['path'])} path-pts")
    else:
        print(f"\n--- sample day {sample}: no per-day file at {sample_path} (run maps_timeline.py to build them) ---")

if __name__ == "__main__":
    main()
