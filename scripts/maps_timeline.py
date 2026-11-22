#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Analyze Google Maps location history (both export formats) -> Obsidian notes.

Sources:
  • OLD  : extracted `Semantic Location History/<year>/<month>.json` (2014-2024,
           rich: place name + address + semanticType).
  • NEW  : `Timeline.json` device export (semanticSegments; recent months; coords +
           placeId + semanticType, NO names) — countries resolved by nearest OLD place.

Read-only over the exports; writes only the vault under Maps/Timeline/.
"""
import json, glob, collections, datetime as dt, os, re, math

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
BASE = os.path.join(settings.get("DATA_DIR"), "maps-takeout")
SEM_GLOB = f"{BASE}/extracted/**/Semantic Location History/**/*.json"
NEW_FILE = f"{BASE}/Timeline.json"
VAULT = os.path.join(settings.get("VAULT_HOST_DIR"), "Maps/Timeline")

# ─── country detection from a local-language address string ────────────────────
_POSTAL = re.compile(r"^(?:[A-Z]{0,3}[-\s]?\d{3,6}[A-Z]?|[A-Z]{1,2}\d[A-Z]?\s?\d[A-Z]{2}|〒[\d-]+.*)$")
_CNAME = {
    "россия": "Russia", "российская федерация": "Russia", "україна": "Ukraine",
    "беларусь": "Belarus", "қазақстан": "Kazakhstan", "france": "France",
    "espanya": "Spain", "españa": "Spain", "spain": "Spain", "schweiz": "Switzerland",
    "suisse": "Switzerland", "svizzera": "Switzerland", "switzerland": "Switzerland",
    "italia": "Italy", "italy": "Italy", "deutschland": "Germany", "germany": "Germany",
    "latvija": "Latvia", "eesti": "Estonia", "lietuva": "Lithuania", "malta": "Malta",
    "united kingdom": "United Kingdom", "uk": "United Kingdom", "usa": "United States",
    "united states": "United States", "andorra": "Andorra", "日本": "Japan",
    "nederland": "Netherlands", "netherlands": "Netherlands", "belgië": "Belgium",
    "belgique": "Belgium", "österreich": "Austria", "polska": "Poland",
    "česko": "Czechia", "suomi": "Finland", "sverige": "Sweden", "norge": "Norway",
    "danmark": "Denmark", "türkiye": "Turkey", "portugal": "Portugal",
    "hrvatska": "Croatia", "ελλάδα": "Greece", "العربية المتحدة": "UAE",
    "الإمارات العربية المتحدة": "UAE", "monaco": "Monaco", "luxembourg": "Luxembourg",
    "ireland": "Ireland", "ísland": "Iceland", "magyarország": "Hungary",
    "中国": "China", "中华人民共和国": "China", "china": "China", "香港": "Hong Kong",
    "대한민국": "South Korea", "한국": "South Korea", "south korea": "South Korea",
    "ประเทศไทย": "Thailand", "thailand": "Thailand", "việt nam": "Vietnam", "vietnam": "Vietnam",
    "méxico": "Mexico", "mexico": "Mexico", "भारत": "India", "india": "India",
    "brasil": "Brazil", "brazil": "Brazil", "canada": "Canada", "australia": "Australia",
    "singapore": "Singapore", "新加坡": "Singapore", "indonesia": "Indonesia",
    "المغرب": "Morocco", "مصر": "Egypt", "قطر": "Qatar", "türkiye ": "Turkey",
    "србија": "Serbia", "црна гора": "Montenegro", "cyprus": "Cyprus", "κύπρος": "Cyprus",
    "საქართველო": "Georgia", "հայաստан": "Armenia", "azərbaycan": "Azerbaijan",
    "slovensko": "Slovakia", "slovenija": "Slovenia", "românia": "Romania", "българия": "Bulgaria",
}

def country_of(address):
    if not address:
        return None
    a = address.replace("\n", ", ").strip()
    if a.startswith("日本") or a.startswith("〒"):
        return "Japan"
    parts = [p.strip() for p in re.split(r"\s*[,،]\s*|\s+-\s+", a) if p.strip()]
    for p in reversed(parts):
        if _POSTAL.match(p):
            continue
        low = p.lower()
        if low in _CNAME:
            return _CNAME[low]
        for key, val in _CNAME.items():
            if key in low:
                return val
        if re.search(r"[а-яё]", low) and not re.search(r"[іїєґ]", low):
            return "Russia"
        return p[:24]
    return None

def ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

def latlng(s):  # "48.8606111°, 2.337644°" -> (48.85, 2.34)
    m = re.findall(r"-?\d+\.?\d*", s or "")
    return (float(m[0]), float(m[1])) if len(m) >= 2 else None

def haversine(a, b):
    (la1, lo1), (la2, lo2) = a, b
    r = 6371.0
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = math.radians(la2 - la1), math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))

# ─── spatial resolver (coords -> country/name) built from OLD labeled places ────
class Resolver:
    def __init__(self):
        self.grid = collections.defaultdict(list)   # 0.2° cell -> [(lat,lng,country,name)]
    def add(self, lat, lng, country, name):
        if lat is None or country is None:
            return
        self.grid[(round(lat, 1), round(lng, 1))].append((lat, lng, country, name))
    def lookup(self, lat, lng):
        best = None; bestd = 1e9
        for dla in (-0.1, 0, 0.1):
            for dlo in (-0.1, 0, 0.1):
                for (la, lo, c, n) in self.grid.get((round(lat + dla, 1), round(lng + dlo, 1)), ()):
                    d = haversine((lat, lng), (la, lo))
                    if d < bestd:
                        bestd, best = d, (c, n)
        if best and bestd <= 30:
            return best[0], (best[1] if bestd <= 0.4 else None)
        return None, None

# ─── aggregate both sources ────────────────────────────────────────────────────
def analyze():
    P = lambda: {"n": 0, "secs": 0.0, "name": "?", "country": None, "type": None,
                 "first": None, "last": None}
    places = collections.defaultdict(P)
    countries = collections.defaultdict(lambda: {"visits": 0, "secs": 0.0, "places": set(), "years": set()})
    years = collections.defaultdict(lambda: {"visits": 0, "km": 0.0, "countries": set(),
                                             "flights": 0, "places": collections.Counter()})
    flights = []
    tot = {"visits": 0, "segs": 0, "km": 0.0, "min": None, "max": None}
    resolver = Resolver()

    def record_visit(pid, name, country, secs, when, ttype):
        pl = places[pid]
        pl["n"] += 1; pl["secs"] += secs
        if name and pl["name"] == "?":
            pl["name"] = name
        pl["country"] = country or pl["country"]; pl["type"] = ttype or pl["type"]
        if when:
            pl["first"] = min(pl["first"], when) if pl["first"] else when
            pl["last"] = max(pl["last"], when) if pl["last"] else when
            y = when.year; years[y]["visits"] += 1; years[y]["places"][pl["name"]] += 1
            if country:
                years[y]["countries"].add(country)
            tot["min"] = min(tot["min"], when) if tot["min"] else when
            tot["max"] = max(tot["max"], when) if tot["max"] else when
        tot["visits"] += 1
        if country:
            c = countries[country]; c["visits"] += 1; c["secs"] += secs; c["places"].add(pid)
            if when:
                c["years"].add(when.year)

    def record_activity(at, km, when, sc, ec):
        tot["segs"] += 1; tot["km"] += km
        if when:
            years[when.year]["km"] += km
            if at == "FLYING":
                years[when.year]["flights"] += 1
        if at == "FLYING":
            flights.append({"date": when.date().isoformat() if when else "?", "km": round(km),
                            "sc": sc, "ec": ec, "from": None, "to": None})

    # OLD format
    for f in sorted(glob.glob(SEM_GLOB, recursive=True)):
        try:
            obj = json.load(open(f))
        except Exception:
            continue
        for o in obj.get("timelineObjects", []):
            if "placeVisit" in o:
                pv = o["placeVisit"]; loc = pv.get("location", {})
                pid = loc.get("placeId") or loc.get("name") or loc.get("address") or "?"
                d = pv.get("duration", {}); a, b = ts(d.get("startTimestamp", "")), ts(d.get("endTimestamp", ""))
                secs = (b - a).total_seconds() if a and b else 0
                cty = country_of(loc.get("address", ""))
                nm = loc.get("name") or (loc.get("address", "").split(",")[0] if loc.get("address") else "?")
                record_visit(pid, nm, cty, secs, a, loc.get("semanticType"))
                lat, lng = (loc.get("latitudeE7"), loc.get("longitudeE7"))
                if lat and lng:
                    resolver.add(lat / 1e7, lng / 1e7, cty, nm)
            elif "activitySegment" in o:
                seg = o["activitySegment"]; at = seg.get("activityType", "?")
                km = (seg.get("distance", 0) or 0) / 1000
                a = ts(seg.get("duration", {}).get("startTimestamp", ""))
                sl = seg.get("startLocation", {}); el = seg.get("endLocation", {})
                sc = (sl["latitudeE7"] / 1e7, sl["longitudeE7"] / 1e7) if sl.get("latitudeE7") else None
                ec = (el["latitudeE7"] / 1e7, el["longitudeE7"] / 1e7) if el.get("latitudeE7") else None
                record_activity(at, km, a, sc, ec)

    # NEW format (resolve countries against the OLD-built resolver)
    if os.path.exists(NEW_FILE):
        d = json.load(open(NEW_FILE))
        seen_new = collections.defaultdict(set)   # per-day (start,end) -> dedup nested-place visits
        for s in d.get("semanticSegments", []):
            a = ts(s.get("startTime", "")); b = ts(s.get("endTime", ""))
            if "visit" in s:
                vkey = (s.get("startTime"), s.get("endTime"))
                dk = a.date() if a else None
                if vkey in seen_new[dk]:
                    continue
                seen_new[dk].add(vkey)
                tc = s["visit"].get("topCandidate", {})
                ll = latlng(tc.get("placeLocation", {}).get("latLng", ""))
                pid = tc.get("placeId") or (f"{ll}" if ll else "?")
                secs = (b - a).total_seconds() if a and b else 0
                cty, nm = (None, None)
                if ll:
                    cty, nm = resolver.lookup(*ll)
                st = tc.get("semanticType", "")
                ttype = "TYPE_HOME" if "HOME" in st else ("TYPE_WORK" if "WORK" in st else None)
                record_visit(pid, nm or (f"≈place {ll[0]:.3f},{ll[1]:.3f}" if ll else "?"),
                             cty, secs, a, ttype)
            elif "activity" in s:
                act = s["activity"]; at = act.get("topCandidate", {}).get("type", "?")
                km = (act.get("distanceMeters", 0) or 0) / 1000
                fll = latlng(act.get("start", {}).get("latLng", ""))
                tll = latlng(act.get("end", {}).get("latLng", ""))
                # F-008: latlng() returns None (not a tuple) on <2 numbers — guard before indexing.
                record_activity(at, km, a,
                                fll if (fll and fll[0] is not None) else None,
                                tll if (tll and tll[0] is not None) else None)

    # resolve flight endpoints -> country (the place-resolver is now fully built)
    for fl in flights:
        if fl.get("sc"):
            fl["from"] = resolver.lookup(*fl["sc"])[0]
        if fl.get("ec"):
            fl["to"] = resolver.lookup(*fl["ec"])[0]

    return dict(places=places, countries=countries, years=years, flights=flights, tot=tot)


def h(secs):
    d = secs / 86400
    return f"{d:,.0f}d" if d >= 1.5 else f"{secs/3600:,.0f}h"


def render(R):
    os.makedirs(VAULT, exist_ok=True)
    tot = R["tot"]
    span = f"{tot['min'].date()} → {tot['max'].date()}" if tot["min"] else "?"
    yrs = sorted(R["years"])
    places = sorted(R["places"].items(), key=lambda kv: -kv[1]["secs"])
    countries = sorted(R["countries"].items(), key=lambda kv: -kv[1]["secs"])
    nflights = len(R["flights"])
    home = places[0][1] if places else {}

    L = [f"---\ntags: [maps, location-history]\n---\n", "# Location History",
         f"\n> Google Maps Timeline · **{span}** · {len(R['places']):,} places",
         f"\n> ⚠️ Coverage gap **2024-05 → 2026-02** (between the archived export and the recent device export).\n",
         "## At a glance",
         f"- **{tot['visits']:,}** visits across **{len(R['places']):,}** places",
         f"- **{tot['km']:,.0f} km** (~{tot['km']/40075:.0f}× around Earth), {tot['segs']:,} trips, **{nflights}** flights",
         f"- **{len(R['countries'])}** countries",
         f"- All-time home: **{home.get('name','?')}** — {h(home.get('secs',0))}, {home.get('n',0):,} visits\n",
         "## Most-lived places (all-time)"]
    for pid, p in places[:20]:
        flag = " · 🏠" if p["type"] == "TYPE_HOME" else (" · 💼" if p["type"] == "TYPE_WORK" else "")
        L.append(f"- **{p['name']}** — {h(p['secs'])}, {p['n']:,} visits ({p.get('country') or '?'}){flag}")
    L += ["\n## Countries", "| Country | Time | Visits | Places | Years |", "|---|--:|--:|--:|---|"]
    for cty, c in countries[:25]:
        L.append(f"| {cty} | {h(c['secs'])} | {c['visits']:,} | {len(c['places']):,} | {min(c['years'])}–{max(c['years'])} |")
    L += ["\n## Years", ""]
    for y in yrs:
        Y = R["years"][y]
        L.append(f"- [[{y} — Location]] — {Y['visits']:,} visits, {Y['km']:,.0f} km, "
                 f"{len(Y['countries'])} countries, {Y['flights']} flights")
    L.append(f"\n## Travel\n- [[Flights]] — {nflights} flights logged")
    open(f"{VAULT}/Location History.md", "w").write("\n".join(L))

    for y in yrs:
        Y = R["years"][y]
        note = [f"---\ntags: [maps, location-history]\nyear: {y}\n---\n", f"# {y} — Location",
                f"\n> {Y['visits']:,} visits · {Y['km']:,.0f} km · {Y['flights']} flights · "
                f"{len(Y['countries'])} countries: {', '.join(sorted(Y['countries']))}\n",
                "## Most-visited this year"]
        for nm, c in Y["places"].most_common(15):
            note.append(f"- {nm} — {c} visits")
        note.append("\n[[Location History]]")
        open(f"{VAULT}/{y} — Location.md", "w").write("\n".join(note))

    fl = sorted(R["flights"], key=lambda x: x["date"])
    by_year = collections.defaultdict(list)
    for f in fl:
        by_year[f["date"][:4]].append(f)
    L = [f"---\ntags: [maps, travel, flights]\n---\n", "# Flights",
         f"\n> {len(fl)} flights, {sum(x['km'] for x in fl):,} km in the air\n"]
    for y in sorted(by_year):
        L.append(f"\n## {y} — {len(by_year[y])} flights")
        for f in by_year[y]:
            fr, to = f.get("from"), f.get("to")
            if fr and to and fr != to:
                route = f" · {fr}→{to}"
            elif fr or to:
                route = f" · {fr or '?'}→{to or '?'}"
            else:
                route = ""
            L.append(f"- {f['date']} · {f['km']:,} km{route}")
    L.append("\n[[Location History]]")
    open(f"{VAULT}/Flights.md", "w").write("\n".join(L))
    return len(yrs) + 2


if __name__ == "__main__":
    R = analyze()
    n = render(R)
    t = R["tot"]
    print(f"date range: {t['min'].date()} → {t['max'].date()}  (gap 2024-05→2026-02)")
    print(f"visits {t['visits']:,} | places {len(R['places']):,} | {t['km']:,.0f} km | "
          f"{len(R['countries'])} countries | {len(R['flights'])} flights")
    print(f"rendered {n} notes -> {VAULT}\n")
    print("countries by time:")
    for cty, c in sorted(R["countries"].items(), key=lambda kv: -kv[1]["secs"])[:12]:
        print(f"  {h(c['secs']):>6}  {c['visits']:5,}v  {cty}")
    if 2026 in R["years"]:
        Y = R["years"][2026]
        print(f"\n2026 (recent device export): {Y['visits']} visits, {Y['km']:,.0f} km, "
              f"{Y['flights']} flights, countries: {', '.join(sorted(Y['countries']))}")
