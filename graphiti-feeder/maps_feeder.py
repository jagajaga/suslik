# SPDX-License-Identifier: AGPL-3.0-only
"""maps_feeder.py — ingest Google Maps location TRIPS/STAYS into Graphiti (group_id `location`).

Reuses scripts/maps_timeline.py's parsing helpers (country resolver, coord/time parsers) to read the
OLD (Semantic Location History, name-rich) + NEW (Timeline.json, coords) exports, then clusters the
per-visit stream into contiguous place-stays ("trips") by coordinate proximity + country + date
contiguity. Emits ONE `text` episode per trip with reference_time = trip start, so it merges with
dated email/message episodes via shared place entities + Graphiti's bi-temporal model — answering
"where was I when X happened".

SAFETY: `--dry-run` is the DEFAULT. It builds + reports the episode count and a cost estimate and
sends NOTHING. Real ingestion requires the explicit `--ingest` flag. `--since` bounds dates (pilot:
2024-01-01). Own watermark + group_id; never touches the message/gmail/notes feeders or their state.

  # dry-run (default), pilot window:
  python graphiti-feeder/maps_feeder.py --since 2024-01-01
  # real ingest (only when approved):
  python graphiti-feeder/maps_feeder.py --since 2024-01-01 --ingest

INCREMENTAL: a new phone export (merged in by scripts/maps_upload.py) extends the data. Days already
inside an ingested trip (the watermark keys are `<start>_<end>`) are left out before clustering, so a
stay that runs on past the old end becomes a new trip from the next day, never a second episode for the
days the graph has. maps-graph-incremental.sh runs this after every upload.
"""
import argparse
import collections
import datetime as dt
import glob
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import maps_timeline as M  # country_of, ts, latlng, haversine, Resolver, SEM_GLOB, NEW_FILE

STATE_FILE = os.environ.get("MAPS_STATE_FILE", "/state/maps-feeder-state.json")
GROUP_ID = os.environ.get("MAPS_GROUP_ID", "location")
# The COMPLETE recent export (2014–2026, semanticSegments schema). Timeline.json is only the latest
# device slice (~3 months) and undercounts; merged-timeline is the full span. OLD Semantic Location
# History (M.SEM_GLOB) is used ONLY to build the coord→name resolver, not as a second visit stream.
TIMELINE_FILE = os.environ.get(
    "MAPS_TIMELINE_FILE", os.path.join(os.path.dirname(M.NEW_FILE), "merged-timeline.json"))
# cell ("48.9,2.3") -> country for places the OLD history never labelled (scripts/maps_upload.py fills it).
COUNTRIES_FILE = os.environ.get(
    "MAPS_COUNTRIES_FILE", os.path.join(os.path.dirname(TIMELINE_FILE), "countries.json"))
JUMP_KM = 75.0          # coords > this apart => a different place/city => new trip
GAP_DAYS = 5            # a data gap larger than this in the same area => new trip
# Extraction model (FEEDER_LLM_MODEL, DeepSeek-V4-Flash like the other feeders) + the graph's own embedder:
# ~$0.02/episode measured on Telegram; a location episode is one sentence, so this is an upper bound.
COST_PER_EPISODE_USD = float(os.environ.get("FEEDER_COST_PER_EPISODE") or 0.02)
MAX_FAILED_IN_A_ROW = 5


def _settings_first_name() -> str:
    sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
    import instance_settings
    return instance_settings.get("OWNER_FIRST_NAME")


def _self_name() -> str:
    try:
        import feeder as F
        return F.SELF_NAME
    except Exception:
        return os.environ.get("SELF_NAME") or _settings_first_name()


# ─── per-visit iterator (reuses M's helpers; collects coords, unlike M.analyze's aggregation) ──────
def iter_visits():
    """Yield {when, name, country, secs, coords, ttype} for every place visit across both exports.

    Builds the OLD-labeled coordinate resolver first, then resolves NEW coords-only visits against it
    (identical logic to maps_timeline.analyze, but keeping the temporal + coordinate stream)."""
    resolver = M.Resolver()
    visits = []

    # OLD format: names + address (country) + coords
    for f in sorted(glob.glob(M.SEM_GLOB, recursive=True)):
        try:
            obj = json.load(open(f))
        except Exception:
            continue
        for o in obj.get("timelineObjects", []):
            if "placeVisit" not in o:
                continue
            pv = o["placeVisit"]; loc = pv.get("location", {})
            d = pv.get("duration", {})
            a, b = M.ts(d.get("startTimestamp", "")), M.ts(d.get("endTimestamp", ""))
            secs = (b - a).total_seconds() if a and b else 0.0
            cty = M.country_of(loc.get("address", ""))
            nm = loc.get("name") or (loc.get("address", "").split(",")[0] if loc.get("address") else None)
            lat, lng = loc.get("latitudeE7"), loc.get("longitudeE7")
            coords = (lat / 1e7, lng / 1e7) if lat and lng else None
            if coords:
                resolver.add(coords[0], coords[1], cty, nm)   # OLD builds the resolver only (not the stream)

    resolver.settle()   # address labels CLDR does not name get the country of the places around them

    try:
        with open(COUNTRIES_FILE) as f:
            countries = json.load(f)
    except (OSError, ValueError):
        countries = {}

    # Visit stream: the COMPLETE merged timeline (coords -> name/country via the OLD-built resolver,
    # the country alone from countries.json where the OLD history has no place within 30 km).
    if os.path.exists(TIMELINE_FILE):
        d = json.load(open(TIMELINE_FILE))
        seen = collections.defaultdict(set)
        for s in d.get("semanticSegments", []):
            if "visit" not in s:
                continue
            a, b = M.ts(s.get("startTime", "")), M.ts(s.get("endTime", ""))
            if not a:
                continue
            vkey = (s.get("startTime"), s.get("endTime"))
            if vkey in seen[a.date()]:
                continue
            seen[a.date()].add(vkey)
            tc = s["visit"].get("topCandidate", {})
            ll = M.latlng(tc.get("placeLocation", {}).get("latLng", ""))
            secs = (b - a).total_seconds() if a and b else 0.0
            cty, nm = (resolver.lookup(*ll) if ll else (None, None))
            if not cty and ll:
                cty = countries.get(f"{ll[0]:.1f},{ll[1]:.1f}")
            visits.append({"when": a, "name": nm or (f"≈{ll[0]:.3f},{ll[1]:.3f}" if ll else None),
                           "country": cty, "secs": secs, "coords": ll, "ttype": None})
    return visits


# ─── cluster the per-day dominant location into contiguous trips ───────────────────────────────────
def _day_dominant(visits):
    byday = collections.defaultdict(list)
    for v in visits:
        if v["when"] and v["coords"]:
            byday[v["when"].date()].append(v)
    days = []
    for d in sorted(byday):
        vs = byday[d]
        dom = max(vs, key=lambda v: v["secs"])
        days.append({"date": d, "coords": dom["coords"], "country": dom["country"], "visits": vs})
    return days


def covered_days(done_keys) -> set:
    """Every day inside an already-ingested trip (watermark keys `YYYY-MM-DD_YYYY-MM-DD`)."""
    out = set()
    for key in done_keys:
        try:
            a, b = (dt.date.fromisoformat(x) for x in key.split("_"))
        except ValueError:
            continue
        while a <= b:
            out.add(a)
            a += dt.timedelta(days=1)
    return out


def cluster_trips(visits, jump_km=JUMP_KM, gap_days=GAP_DAYS, skip_days=frozenset()):
    """Contiguous stays. A day in `skip_days` (already in the graph) is left out and ends the trip
    before it, so no new trip spans days the graph already has."""
    days = _day_dominant(visits)
    trips = []
    cur = None

    def _new(day):
        t = {"start": day["date"], "end": day["date"], "country": day["country"],
             "anchor": day["coords"], "anchor_secs": 0.0, "days": 0,
             "place_secs": collections.Counter(), "countries": collections.Counter()}
        _absorb(t, day)
        return t

    def _absorb(t, day):
        t["end"] = day["date"]
        t["days"] += 1
        if day["country"]:
            t["countries"][day["country"]] += 1
        for v in day["visits"]:
            if v["name"]:
                t["place_secs"][v["name"]] += v["secs"]
            if v["secs"] > t["anchor_secs"] and v["coords"]:
                t["anchor_secs"], t["anchor"] = v["secs"], v["coords"]

    for day in days:
        if day["date"] in skip_days:
            if cur:
                trips.append(cur)
            cur = None
            continue
        if cur is None:
            cur = _new(day)
            continue
        far = cur["anchor"] and day["coords"] and M.haversine(cur["anchor"], day["coords"]) > jump_km
        diff_country = day["country"] and cur["country"] and day["country"] != cur["country"]
        gap = (day["date"] - cur["end"]).days > gap_days
        if far or diff_country or gap:
            trips.append(cur)
            cur = _new(day)
        else:
            _absorb(cur, day)
    if cur:
        trips.append(cur)
    return trips


def build_episode(trip, self_name):
    country = (trip["countries"].most_common(1)[0][0] if trip["countries"] else None) or "unknown location"
    top = [n for n, _ in trip["place_secs"].most_common(4) if not n.startswith("≈")][:3]
    around = f", mostly around {', '.join(top)}" if top else ""
    start, end = trip["start"], trip["end"]
    span = f"on {start:%Y-%m-%d}" if start == end else f"from {start:%Y-%m-%d} to {end:%Y-%m-%d}"
    primary = top[0] if top else country
    name = f"Location: {primary} ({start:%Y-%m-%d}" + ("" if start == end else f"–{end:%Y-%m-%d}") + ")"
    body = (f"{self_name} was physically in {country} {span} "
            f"({trip['days']} day{'s' if trip['days'] != 1 else ''} of location data){around}.")
    sd = (f"Location history (Google Maps Timeline) for {self_name}: where {self_name} actually was "
          f"during this period. All names here are PLACES/locations, not people.")
    when = dt.datetime(start.year, start.month, start.day, 12, 0, tzinfo=dt.timezone.utc)
    return GROUP_ID, name, body, sd, when


def _parse_date(s):
    return dt.date.fromisoformat(s) if s else None


def main(argv=None):
    p = argparse.ArgumentParser(prog="maps-feeder", description="Ingest Maps location trips into Graphiti.")
    p.add_argument("--since", help="Only trips starting on/after YYYY-MM-DD (pilot: 2024-01-01).")
    p.add_argument("--until", help="Only trips starting on/before YYYY-MM-DD.")
    p.add_argument("--jump-km", type=float, default=JUMP_KM, help="Distance that splits a trip.")
    p.add_argument("--gap-days", type=int, default=GAP_DAYS, help="Data-gap that splits a trip.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--max-cost", type=float, default=None,
                   help="Cap this run's estimated cost in USD (at FEEDER_COST_PER_EPISODE).")
    p.add_argument("--ingest", action="store_true", help="ACTUALLY send to Graphiti. Default is dry-run.")
    args = p.parse_args(argv)
    since, until = _parse_date(args.since), _parse_date(args.until)
    dry = not args.ingest
    self_name = _self_name()

    print(f"maps-feeder: reading exports…  ({'DRY-RUN — sends nothing' if dry else 'INGEST'})", flush=True)
    # The watermark (read-only in a dry run): days already in the graph are not clustered again.
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    done = state.setdefault("maps_done", {})
    skip = covered_days(done.get(GROUP_ID, {}))
    visits = iter_visits()
    trips = cluster_trips(visits, args.jump_km, args.gap_days, skip)
    trips = [t for t in trips if (not since or t["start"] >= since) and (not until or t["start"] <= until)]
    before = len(trips)
    trips = [t for t in trips if t["countries"]]   # skip trips whose coords didn't resolve to any country
    skipped_unknown = before - len(trips)
    trips.sort(key=lambda t: t["start"])

    print(f"  parsed {len(visits):,} visits across "
          f"{min((v['when'].date() for v in visits if v['when']), default='?')}"
          f" … {max((v['when'].date() for v in visits if v['when']), default='?')}")
    print(f"  {len(trips)} new trips in window "
          f"[{since or 'all'} … {until or 'now'}]  (jump={args.jump_km}km, gap={args.gap_days}d; "
          f"{len(skip)} days already in the graph; skipped {skipped_unknown} unknown-location)\n")

    cap = args.max_episodes
    if args.max_cost is not None:
        cap = min(cap if cap is not None else 10 ** 9, int(args.max_cost / COST_PER_EPISODE_USD + 1e-9))
    sink = None
    if not dry:
        import feeder as F
        sink = F._make_sink(os.environ)

    sent = failed = in_a_row = 0
    todo = [t for t in trips if f"{t['start']}_{t['end']}" not in done.get(GROUP_ID, {})]
    aborted = None
    for t in todo:
        if cap is not None and sent + failed >= cap:
            break
        gid, name, body, sd, when = build_episode(t, self_name)
        key = f"{t['start']}_{t['end']}"
        if dry:
            print(f"  [{when:%Y-%m-%d}] {name}\n       {body}")
            sent += 1
            continue
        try:
            sink.add(name, body, sd, when, gid, source_type="text")
        except Exception as exc:  # noqa: BLE001 — one bad episode must not lose the rest; it is retried next run
            failed += 1
            in_a_row += 1
            print(f"  ! failed {name}: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr, flush=True)
            if in_a_row >= MAX_FAILED_IN_A_ROW:
                aborted = f"{in_a_row} episodes failed in a row"
                break
            continue
        in_a_row = 0
        done.setdefault(gid, {})[key] = int(when.timestamp())
        sent += 1
        if sent % 10 == 0:
            F.save_state(STATE_FILE, state)

    if not dry:
        F.save_state(STATE_FILE, state)
        sink.close()

    left = len(todo) - sent
    cost = sent * COST_PER_EPISODE_USD
    model = os.environ.get("FEEDER_LLM_MODEL") or "the feeder's default model"
    more = f", {left} more to send" if left else ""
    if aborted:
        print(f"aborted: {aborted}; {sent} episode(s) ingested, estimated ${cost:.2f}{more}")
        return 1
    if dry:
        print(f"done: {sent} episode(s) (dry-run) into '{GROUP_ID}', estimated ${cost:.2f} at "
              f"${COST_PER_EPISODE_USD}/episode ({model}){more}. Nothing was sent.")
    else:
        print(f"done: {sent} episode(s) ingested into '{GROUP_ID}', {failed} failed, "
              f"estimated ${cost:.2f}{more}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
