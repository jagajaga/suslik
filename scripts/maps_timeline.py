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
import json, glob, collections, datetime as dt, functools, os, re, math

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
BASE = os.path.join(settings.get("DATA_DIR"), "maps-takeout")
SEM_GLOB = f"{BASE}/extracted/**/Semantic Location History/**/*.json"
NEW_FILE = f"{BASE}/Timeline.json"
VAULT = os.path.join(settings.get("VAULT_HOST_DIR"), "Maps/Timeline")

# ─── country detection from a local-language address string ────────────────────
# No country list: the names come from CLDR (babel). A Google address ends (or, in East Asian
# order, starts) with the country, written in the language of the place or of the owner, so a
# name is recognised in the owner's languages (OWNER_LANGUAGES) and in each country's own official
# languages. Labels CLDR does not know ("USA", "UK", a long official form) are settled by the
# coordinates of the visits that carry them (Resolver.settle).
_POSTAL = re.compile(r"^(?:[A-Z]{0,3}[-\s]?\d{3,6}[A-Z]?|[A-Z]{1,2}\d[A-Z]?\s?\d[A-Z]{2}|〒[\d-]+.*)$")


def _languages():
    return settings.get_list("OWNER_LANGUAGES") or ["en"]


@functools.lru_cache(maxsize=None)
def _country_names(langs: tuple) -> dict:
    """casefolded country name -> ISO 3166 code."""
    from babel import Locale, UnknownLocaleError
    from babel.languages import get_official_languages
    out = {}

    def put(name, code):
        out.setdefault(name.casefold(), code)

    def territories(lang):
        try:
            return Locale.parse(lang).territories
        except (UnknownLocaleError, ValueError):
            return {}

    for lang in langs:
        for code, name in territories(lang).items():
            if code.isalpha():
                put(name, code)
    for code in territories("en"):
        if code.isalpha():
            for lang in get_official_languages(code, regional=True, de_facto=True):
                name = territories(lang).get(code)
                if name:
                    put(name, code)
    return out


@functools.lru_cache(maxsize=None)
def _english():
    from babel import Locale
    return Locale("en").territories


@functools.lru_cache(maxsize=None)
def _english_names():
    return frozenset(_english().values())


def is_country(name) -> bool:
    """True for a name country_of resolved (CLDR's English name), False for a raw address label."""
    return bool(name) and name in _english_names()


def _spaceless(ch):
    return ord(ch) >= 0x2E80      # CJK, kana, hangul: scripts that run the country into the address


def _match(part, names, from_end):
    p = part.casefold()
    if p in names:
        return names[p]
    words = p.split()
    for k in range(min(3, len(words) - 1), 0, -1):
        seq = " ".join(words[-k:] if from_end else words[:k])
        if seq in names:
            return names[seq]
    if not from_end and _spaceless(p[0]):
        best = max((n for n in names if p.startswith(n) and _spaceless(n[-1])), key=len, default=None)
        if best:
            return names[best]
    return None


def country_of(address):
    """The country of a postal address in any language: CLDR's English name, or, when no part of
    the address is a country name CLDR knows, the address's last part as written (a label)."""
    if not address:
        return None
    a = address.replace("\n", ", ").strip()
    parts = [p.strip() for p in re.split(r"\s*[,،、]\s*|\s+-\s+", a) if p.strip()]
    cands = [" ".join(w for w in p.split() if not _POSTAL.match(w)) for p in parts if not _POSTAL.match(p)]
    cands = [p for p in cands if p]
    if not cands:
        return None
    names = _country_names(tuple(_languages()))
    for p in reversed(cands):
        code = _match(p, names, from_end=True)
        if code:
            return _english()[code]
    code = _match(cands[0], names, from_end=False)
    return _english()[code] if code else cands[-1][:24]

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

    def _nearest(self, lat, lng, keep):
        best, bestd = None, 30.0
        for dla in (-0.1, 0, 0.1):
            for dlo in (-0.1, 0, 0.1):
                for (la, lo, c, _n) in self.grid.get((round(lat + dla, 1), round(lng + dlo, 1)), ()):
                    if keep(c):
                        d = haversine((lat, lng), (la, lo))
                        if d <= bestd:
                            bestd, best = d, c
        return best

    def _around(self, lat, lng, km=30.0):
        """Labels of the places within km."""
        return {c for dla in (-0.1, 0, 0.1) for dlo in (-0.1, 0, 0.1)
                for (la, lo, c, _n) in self.grid.get((round(lat + dla, 1), round(lng + dlo, 1)), ())
                if haversine((lat, lng), (la, lo)) <= km}

    def settle(self) -> dict:
        """Give the places whose address named no country CLDR knows ("USA", "UK", a long official
        form, an address in a script with no separators) the country of the places around them:
        the country most of their visits have a resolved place within 30 km of; failing that, the
        commonest unresolved label within 30 km, when it is commoner than their own. Relabels the resolver; returns {label: country}."""
        points = collections.defaultdict(list)
        size = collections.Counter()
        for cell in self.grid.values():
            for (la, lo, c, _n) in cell:
                if not is_country(c):
                    points[c].append((la, lo))
                    size[c] += 1
        out = {}
        for label, pts in points.items():
            votes = collections.Counter(self._nearest(la, lo, is_country) for la, lo in pts)
            votes.pop(None, None)
            if votes:
                top, n = votes.most_common(1)[0]
                if 2 * n >= sum(votes.values()):
                    out[label] = top
        rest = {lb for lb in points if lb not in out}
        for label in sorted(rest):
            around = {c for la, lo in points[label] for c in self._around(la, lo) if c in rest and c != label}
            top = max(around, key=lambda c: (size[c], c), default=None)
            if top and size[top] > size[label]:
                out[label] = top
        for cell in self.grid.values():
            cell[:] = [(la, lo, out.get(c, c), n) for (la, lo, c, n) in cell]
        return out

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

    # OLD format (visits are recorded once the resolver has settled the address labels)
    old_visits = []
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
                old_visits.append((pid, nm, cty, secs, a, loc.get("semanticType")))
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

    settled = resolver.settle()
    for pid, nm, cty, secs, a, st in old_visits:
        record_visit(pid, nm, settled.get(cty, cty), secs, a, st)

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
