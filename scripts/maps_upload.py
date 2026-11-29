#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Google Maps Timeline uploads -> the knowledge graph's location input (merged-timeline.json).

Google Takeout no longer carries Timeline: the owner exports it on the phone (Timeline.json) and sends
it to the assistant, which drops it in the bot's inbound media (`openclaw/media/inbound/<channel>/<date>/`,
or `inbound/` for Telegram). This script finds such uploads, merges each new one into
`DATA_DIR/maps-takeout/merged-timeline.json` (what graphiti-feeder/maps_feeder.py reads), keeps a gzipped
copy of the raw export under `maps-takeout/device-exports/`, and writes a small status file for the
Data Health card. maps-graph-incremental.sh runs it, then the feeder.

    maps_upload.py scan [--dry-run]     merge every upload not merged yet; prints "settling: N" (files
                                        still being written) and "pending-ingest: N" (merged, not in the graph)
    maps_upload.py ingested             the feeder caught up: mark every merged upload as in the graph
    maps_upload.py status               rewrite the status file only

Merging is by instant, not by the time string: a phone export renders every time in the phone's
current zone (one export may say +02:00 and a later one -07:00 for the same visits). A segment
already present (same kind, same start and end instant) is skipped; one with the same start but a later
end replaces the old one (the earlier export was cut mid-visit); one that overlaps an existing segment
of its kind by more than half is skipped (no visit twice). Only data merged before counts: within one
export Google nests visits (a shop inside a mall visit), and those stay. New segments are written in their own
local time (the export's per-segment UTC offset), so a visit counts for the day it happened there.

Countries: the feeder names places from the older Takeout, which knows nothing of a city first
visited later. For every new visit's 0.1° cell the merge records the country in
`maps-takeout/countries.json` (the feeder's fallback), from the bot's own Nominatim cache when it has
geocoded the export (maps-timeline-vault-update skill), else from Nominatim (1 request/s, capped).
Stdlib only: also imported by scripts/healthcheck.py.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KINDS = ("visit", "activity", "timelinePath")
OVERLAP = 0.5            # a new segment overlapping one of its kind by more than this share is the same one
UNPROCESSED_H = 6        # an upload not merged + ingested after this many hours is a health problem
SETTLE_S = 120          # a file written to in the last 2 minutes may still be uploading: look again later
GEOCODE_BUDGET = 300     # Nominatim requests per run at most (1/s); the rest are asked on the next run


def base_dir() -> str:
    return os.path.join(settings.get("DATA_DIR"), "maps-takeout")


def bot_geocode_cache() -> str:
    live = settings.get("PROJECT_ROOT") or ROOT
    return settings.get("MAPS_GEOCODE_CACHE") or os.path.join(settings.openclaw_home(live), "workspace", "maps_geocode_cache.json")


def upload_dirs() -> list[str]:
    """Where Timeline uploads land: the bot's inbound media (every channel) and a drop folder."""
    live = settings.get("PROJECT_ROOT") or ROOT
    extra = settings.get_list("MAPS_UPLOAD_DIRS")
    return extra or [os.path.join(settings.openclaw_home(live), "media", "inbound"), os.path.join(base_dir(), "inbox")]


# ─── merge (pure) ────────────────────────────────────────────────────────────────────────────────
def utc(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except (AttributeError, ValueError):
        return None


def kind(seg: dict) -> str | None:
    return next((k for k in KINDS if k in seg), None)


def _render(s: str, off: int | None) -> str:
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if off is not None:
        t = t.astimezone(dt.timezone(dt.timedelta(minutes=off)))
    return t.isoformat(timespec="milliseconds")


def localize(segments: list[dict]) -> list[dict]:
    """Each segment's times rendered in its own local offset (startTimeTimezoneUtcOffsetMinutes, else the
    previous segment's), instead of the phone's zone at export time. Same instants, local dates."""
    out, last = [], None
    for s in segments:
        off = s.get("startTimeTimezoneUtcOffsetMinutes", last)
        if off is not None:
            last = off
        end_off = s.get("endTimeTimezoneUtcOffsetMinutes", off)
        try:
            s2 = dict(s, startTime=_render(s["startTime"], off), endTime=_render(s["endTime"], end_off))
            if "timelinePath" in s:
                s2["timelinePath"] = [dict(p, time=_render(p["time"], off)) if "time" in p else p
                                      for p in s["timelinePath"]]
        except (KeyError, TypeError, ValueError):
            continue                       # no usable times: nothing the feeder could date
        out.append(s2)
    return out


def merge(old: list[dict], new: list[dict]) -> tuple[list[dict], dict]:
    """Old segments plus the new ones that are not already there (see the module doc). Pure."""
    segs = [s for s in old if kind(s) and utc(s.get("startTime", "")) and utc(s.get("endTime", ""))]
    by_start: dict = {}          # (kind, start instant) -> indexes (a visit and one nested in it may share a start)
    spans: dict = {k: [] for k in KINDS}          # kind -> sorted [(start, end)]
    longest: dict = {k: dt.timedelta(0) for k in KINDS}
    for i, s in enumerate(segs):
        k, a, b = kind(s), utc(s["startTime"]), utc(s["endTime"])
        by_start.setdefault((k, a), []).append(i)
        spans[k].append((a, b))
        longest[k] = max(longest[k], b - a)
    for k in KINDS:
        spans[k].sort()
    stats = {"added": 0, "already": 0, "extended": 0, "overlapping": 0, "ignored": 0}

    def overlaps(k, a, b) -> bool:
        lst = spans[k]
        i = bisect.bisect_left(lst, (b, b))
        while i > 0:
            i -= 1
            oa, ob = lst[i]
            if oa < a - longest[k]:
                break
            shared = (min(b, ob) - max(a, oa)).total_seconds()
            shortest = min((b - a).total_seconds(), (ob - oa).total_seconds())
            if shared > 0 and shared > OVERLAP * shortest:
                return True
        return False

    for s in localize(new):
        k, a, b = kind(s), utc(s["startTime"]), utc(s["endTime"])
        if not k or not a or not b:
            stats["ignored"] += 1                 # timelineMemory etc.: the merged file never had them
            continue
        same = by_start.get((k, a))
        if same:
            ends = {i: utc(segs[i]["endTime"]) for i in same}
            longest_i = max(same, key=ends.get)
            if b > ends[longest_i]:               # the older export stopped in the middle of it
                segs[longest_i] = s
                stats["extended"] += 1
            else:
                stats["already"] += 1             # the same one, or one nested in it
            continue
        if overlaps(k, a, b):
            stats["overlapping"] += 1
            continue
        segs.append(s)                            # the indexes stay the old data's (see the module doc)
        stats["added"] += 1
    segs.sort(key=lambda s: utc(s["startTime"]))
    return segs, stats


def cell(latlng: str) -> str | None:
    """'48.8606111°, 2.337644°' -> '48.9,2.3' (the 0.1° cell; same key shape as the bot's cache)."""
    try:
        a, b = (float(x.strip().rstrip("°")) for x in latlng.split(","))
    except (AttributeError, ValueError):
        return None
    return f"{a:.1f},{b:.1f}"


def visit_cells(segments: list[dict]) -> set[str]:
    out = set()
    for s in segments:
        c = cell(((s.get("visit") or {}).get("topCandidate") or {}).get("placeLocation", {}).get("latLng", ""))
        if c:
            out.add(c)
    return out


def nominatim_country(c: str) -> str | None:
    lat, lng = c.split(",")
    q = urllib.parse.urlencode({"lat": lat, "lon": lng, "format": "json", "zoom": 3, "accept-language": "en",
                                "addressdetails": 1})
    req = urllib.request.Request("https://nominatim.openstreetmap.org/reverse?" + q,
                                 headers={"User-Agent": "suslik-maps-graph/1.0 (personal)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return (json.load(r).get("address") or {}).get("country")


def fill_countries(cells, countries: dict, bot_cache: dict, geocode=nominatim_country,
                   budget: int = GEOCODE_BUDGET, pause: float = 1.0) -> dict:
    """Add a country for every cell `countries` lacks: the bot's cache first, then `geocode`.
    Returns {"cache": n, "geocoded": n, "missing": n}; a failed or over-budget cell stays missing."""
    st = {"cache": 0, "geocoded": 0, "missing": 0}
    for c in sorted(set(cells) - set(countries)):
        hit = bot_cache.get(f"3:{c}")
        name = ((hit or {}).get("address") or {}).get("country") if isinstance(hit, dict) else None
        if name:
            countries[c] = name
            st["cache"] += 1
            continue
        if geocode is None or budget <= 0:
            st["missing"] += 1
            continue
        budget -= 1
        try:
            name = geocode(c)
        except Exception:  # noqa: BLE001 — offline / rate-limited: asked again next run
            name = None
        time.sleep(pause)
        if name:
            countries[c] = name
            st["geocoded"] += 1
        else:
            st["missing"] += 1
    return st


def span_of(segments: list[dict]) -> tuple[str, str]:
    """(first, last) local date of the data, '' when empty."""
    days = [s["startTime"][:10] for s in segments if s.get("startTime")]
    ends = [s["endTime"][:10] for s in segments if s.get("endTime")]
    return (min(days) if days else ""), (max(ends) if ends else "")


def newest_instant(segments: list[dict]) -> str:
    """The latest moment the data covers, as UTC ISO ('' when empty)."""
    t = max((u for u in (utc(s.get("endTime", "")) for s in segments) if u), default=None)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


# ─── uploads + ledger ────────────────────────────────────────────────────────────────────────────
def is_candidate(name: str) -> bool:
    n = name.lower()
    return n.endswith(".json") and "timeline" in n


def find_uploads(dirs: list[str]) -> list[dict]:
    """Every Timeline-looking .json under `dirs`: [{"path", "size", "mtime"}], oldest first."""
    out = []
    for d in dirs:
        for root, _, files in os.walk(d):
            for f in files:
                if is_candidate(f):
                    p = os.path.join(root, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.append({"path": p, "size": st.st_size, "mtime": st.st_mtime})
    return sorted(out, key=lambda u: (u["mtime"], u["path"]))


def load_ledger(path: str) -> dict:
    try:
        with open(path) as f:
            led = json.load(f)
    except (OSError, ValueError):
        led = {}
    led.setdefault("files", {})       # path -> {"size", "mtime", "sha"}: a seen file is not hashed again
    led.setdefault("uploads", {})     # sha -> {"name", "at", "first", "last", "state", "mergedAt", ...}
    return led


def _read_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path: str, obj, indent=None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def known(led: dict, u: dict) -> dict | None:
    """The ledger's record for this file if it is the same file seen before (path, size, mtime)."""
    f = led["files"].get(u["path"])
    if f and f["size"] == u["size"] and abs(f["mtime"] - u["mtime"]) < 1e-3:
        return led["uploads"].get(f["sha"])
    return None


def unprocessed(uploads: list[dict], led: dict, now: float, hours: float = UNPROCESSED_H) -> list[dict]:
    """Uploads older than `hours` that are not yet in the graph: never seen, or merged but not ingested.
    A file the merge rejected (not a Timeline export) is done with. Pure: the health check's rule."""
    out = []
    for u in uploads:
        rec = known(led, u)
        state = rec.get("state") if rec else None
        if state in ("ingested", "rejected"):
            continue
        since = u["mtime"]
        if now - since > hours * 3600:
            out.append(dict(u, state=state or "new"))
    return out


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_doc(led: dict, merged_span: tuple[str, str], now: float, newest: str = "") -> dict:
    """What the Data Health card shows: the data's real span, the last upload, merge and ingest."""
    ups = sorted(led["uploads"].values(), key=lambda r: r.get("at", ""))
    good = [r for r in ups if r.get("state") in ("merged", "ingested")]
    last = good[-1] if good else None
    return {
        "updatedAt": _iso(now),
        "oldestData": merged_span[0], "newestData": merged_span[1], "newestAt": newest,
        "lastUpload": ({"name": last["name"], "at": last["at"], "first": last.get("first", ""),
                        "last": last.get("last", "")} if last else None),
        "lastMerge": max((r.get("mergedAt", "") for r in good), default="") or None,
        "lastIngest": max((r.get("ingestedAt", "") for r in good), default="") or None,
        "pending": [{"name": r["name"], "at": r["at"]} for r in good if r.get("state") == "merged"],
    }


def scan(dirs, base, ledger_path, status_path, now=None, dry=False, log=print, geocode=nominatim_country,
         bot_cache_path=None) -> tuple[int, int]:
    """Merge every settled upload not merged yet. Returns (merged uploads still waiting for the feeder,
    files left for later because they were written to in the last SETTLE_S seconds)."""
    now = time.time() if now is None else now
    led = load_ledger(ledger_path)
    merged_path = os.path.join(base, "merged-timeline.json")
    countries_path = os.path.join(base, "countries.json")
    doc = None
    cells: set = set()
    settling = 0
    for u in find_uploads(dirs):
        if known(led, u):
            continue
        if now - u["mtime"] < SETTLE_S:
            settling += 1
            continue
        sha = sha256(u["path"])
        led["files"][u["path"]] = {"size": u["size"], "mtime": u["mtime"], "sha": sha}
        if sha in led["uploads"]:
            log(f"same export as {led['uploads'][sha]['name']}: {u['path']}")
            continue
        rec = {"name": os.path.basename(u["path"]), "path": u["path"], "at": _iso(u["mtime"]), "size": u["size"]}
        try:
            with open(u["path"]) as f:
                export = json.load(f)
            new = export.get("semanticSegments") if isinstance(export, dict) else None
            if not isinstance(new, list):
                raise ValueError("no semanticSegments: not a phone Timeline export")
        except (OSError, ValueError) as exc:
            led["uploads"][sha] = dict(rec, state="rejected", error=str(exc)[:200])
            log(f"REJECTED {u['path']}: {exc}")
            continue
        del export
        if doc is None:
            try:
                with open(merged_path) as f:
                    doc = json.load(f)
            except FileNotFoundError:
                doc = {"semanticSegments": []}
        first, last = span_of(localize(new))
        cells |= visit_cells(new)
        segs, st = merge(doc["semanticSegments"], new)
        del new
        doc["semanticSegments"] = segs
        log(f"merged {rec['name']} ({first} .. {last}): " + ", ".join(f"{k} {v}" for k, v in st.items()))
        rec.update(state="merged", mergedAt=_iso(now), first=first, last=last, sha=sha, stats=st)
        if not dry:
            arch = os.path.join(base, "device-exports", f"{first}_{last}-{sha[:8]}.json.gz")
            os.makedirs(os.path.dirname(arch), exist_ok=True)
            if not os.path.exists(arch):
                with open(u["path"], "rb") as src, gzip.open(arch + ".tmp", "wb", compresslevel=6) as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(arch + ".tmp", arch)
            rec["archived"] = arch
        led["uploads"][sha] = rec
    if doc is not None and not dry:
        if os.path.exists(merged_path):
            stamp = dt.datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
            shutil.copy2(merged_path, f"{merged_path}.bak-{stamp}")
        _write_json(merged_path, doc)
        log(f"wrote {merged_path}: {len(doc['semanticSegments']):,} segments, "
            f"{' .. '.join(span_of(doc['semanticSegments']))}")
    if not dry:
        # Countries for the new visits (and any cell an earlier run could not geocode).
        countries = _read_json(countries_path, {})
        if doc is None and countries.get("_missing"):
            cells = set(countries["_missing"])
        if cells:
            countries.pop("_missing", None)
            cst = fill_countries(cells, countries, _read_json(bot_cache_path or bot_geocode_cache(), {}), geocode)
            missing = sorted(c for c in cells if c not in countries)
            if missing:
                countries["_missing"] = missing
            _write_json(countries_path, countries, indent=0)
            log("countries: " + ", ".join(f"{k} {v}" for k, v in cst.items()))
    pending = sum(1 for r in led["uploads"].values() if r.get("state") == "merged")
    if not dry:
        _write_json(ledger_path, led, indent=1)
        write_status(led, merged_path, status_path, now, doc)
    return pending, settling


def write_status(led, merged_path, status_path, now, doc=None) -> None:
    if not status_path:
        return
    if doc is None:
        try:
            with open(merged_path) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            doc = {"semanticSegments": []}
    segs = doc["semanticSegments"]
    _write_json(status_path, status_doc(led, span_of(segs), now, newest_instant(segs)), indent=1)


def mark_ingested(ledger_path, status_path, merged_path, now=None) -> int:
    now = time.time() if now is None else now
    led = load_ledger(ledger_path)
    n = 0
    for r in led["uploads"].values():
        if r.get("state") == "merged":
            r.update(state="ingested", ingestedAt=_iso(now))
            n += 1
    _write_json(ledger_path, led, indent=1)
    write_status(led, merged_path, status_path, now)
    return n


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="maps_upload", description=__doc__.split("\n")[0])
    p.add_argument("cmd", choices=("scan", "ingested", "status"))
    p.add_argument("--dry-run", action="store_true", help="scan: merge in memory only, write nothing")
    p.add_argument("--status", default=os.path.join(ROOT, "data", "maps-graph", "status.json"),
                   help="status file the Data Health card reads")
    args = p.parse_args(argv)
    base = base_dir()
    ledger = os.path.join(base, "uploads.json")
    merged = os.path.join(base, "merged-timeline.json")
    if args.cmd == "scan":
        pending, settling = scan(upload_dirs(), base, ledger, args.status, dry=args.dry_run)
        print(f"settling: {settling}")
        print(f"pending-ingest: {pending}")
    elif args.cmd == "ingested":
        print(f"marked {mark_ingested(ledger, args.status, merged)} upload(s) as in the graph")
    else:
        write_status(load_ledger(ledger), merged, args.status, time.time())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
