# SPDX-License-Identifier: AGPL-3.0-only
"""Template bodies (docs/CIRCLES.md §6.3, §7.1 step 9, §7.7; frontdesk/PROTOCOL.md §11).

desk-core renders a card's body with this, and every sender (desk-gate, later fed-signer) renders it again from the
signed rows and refuses any byte of difference, so neither desk-core nor desk-export can pass data off as a template
answer. Federation ports it to Rust against frontdesk/vectors/render.json.

    render(parts, rows, lang, wording, owner_name, asker_tz, owner_lang) -> (body, preview)

- `parts`: the resolved parts, in order: {n, intent, range: {from, to} | None, slot: {start, minutes} | None,
  precision, where, meeting: None | "accept" | "suggest", quotes: [row ids]}. `precision` is the part's (after the
  person's policy and the owner's Adjust); `where` is the person's whereabouts precision, which decides whether trips
  are named (plans) and whether the asker's clock times stand beside segments.
- `rows`: the signed rows' objects (day, trip and quote rows of PROTOCOL.md §9), by id.
- `lang`: the body's language (the asker's, when a pack exists, else the owner's); `owner_lang` the preview's.
- `wording`: the owner's `wording.set` overrides, {lang: {key: text}}.

The body never echoes the question or its topic spans, never says "free" alone, and never shows anything finer than
a segment, titles, places of events or attendees: it is made only from the rows' states, dates, the owner-confirmed
trips and the owner-confirmed quotes. A row that is missing, of another person or coarser than the part raises
RenderError; the caller then has no draft (desk-core) or refuses (the sender).
"""
from __future__ import annotations

import datetime as dt
import functools
import glob
import json
import os
import re

import proto as P

HERE = os.path.dirname(os.path.abspath(__file__))
INTENTS = ("availability", "whereabouts", "plans", "recommendation", "preference", "status", "meeting_request",
           "other")
QUOTE_INTENTS = ("recommendation", "preference", "status")
DAY_INTENTS = ("availability", "plans", "meeting_request")
AVAIL = ("none", "free_busy_day", "free_busy_travel_day", "segments")     # coarsest first (§6.3)
WHERE = ("none", "country", "city")
QUOTE = ("none", "quotable")
SEGMENTS = ("morning", "afternoon", "evening")
HORIZON_DAYS = 366       # the days the day signer releases and a sender answers: today .. today + 365, home zone
STATES = ("free", "busy", "travel")
LADDER = {**{i: AVAIL for i in DAY_INTENTS}, "whereabouts": WHERE, **{i: QUOTE for i in QUOTE_INTENTS},
          "other": ("none",)}
MAX_QUOTES = 3
MAX_DAYS = 367
_PH = re.compile(r"\{([a-z_]+)\}")


class RenderError(ValueError):
    """The inputs cannot make a body. Fail closed: no draft, or a refused send."""


def languages() -> list[str]:
    """The languages there is a pack for, in order."""
    return sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(HERE, "lang", "*.json")))


@functools.lru_cache(maxsize=32)
def pack(lang: str) -> dict:
    if not isinstance(lang, str) or not re.fullmatch(r"[a-z]{2,3}", lang):
        raise RenderError("no language pack")
    path = os.path.join(HERE, "lang", f"{lang}.json")
    if not os.path.exists(path):
        raise RenderError("no language pack")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def has_pack(lang) -> bool:
    try:
        pack(lang)
        return True
    except RenderError:
        return False


def body_lang(asked: str | None, owner_lang: str) -> str:
    """The asker's language when a pack has it (also its base, "pt" for "pt-BR"), else the owner's."""
    for cand in (asked, (asked or "").split("-")[0]):
        if cand and has_pack(cand):
            return cand
    return owner_lang


def rank(intent: str, precision: str) -> int:
    ladder = LADDER.get(intent)
    if ladder is None or precision not in ladder:
        raise RenderError("unknown intent or precision")
    return ladder.index(precision)


def granted(intents: dict, intent: str) -> bool:
    """A policy's `intents` ({intent: precision}) share something of `intent`: a known level above `none`."""
    x = intents.get(intent, "none") if isinstance(intents, dict) else "none"
    return isinstance(x, str) and x in LADDER.get(intent, ()) and rank(intent, x) > 0


class _T:
    """One language's templates with the owner's overrides. An override that names a placeholder the code does not
    supply for that key is ignored (both sides ignore it the same way)."""

    def __init__(self, lang: str, wording: dict | None):
        self.lang = lang
        self.p = pack(lang)
        self.over = (wording or {}).get(lang) or {}

    def __call__(self, key: str, /, **vals) -> str:     # a template may name {key} itself
        base = self.p["t"][key]
        tpl = self.over.get(key)
        if not isinstance(tpl, str) or any(m not in vals for m in _PH.findall(tpl)):
            tpl = base
        return _PH.sub(lambda m: str(vals[m.group(1)]) if m.group(1) in vals else m.group(0), tpl)

    def date(self, d: dt.date, year: bool = False, place=None) -> str:
        """`place`: a day row's place, named in brackets after the date (place_name): "Fri 18 Dec (Germany)"."""
        vals = {"weekday": self.p["weekdays"][d.weekday()], "day": d.day, "month": self.p["months"][d.month - 1]}
        out = self("date_year", year=d.year, **vals) if year else self("date", **vals)
        return out if place is None else self("date_place", date=out, place=place_name(self.lang, place))

    def runs(self, dates: list[dt.date], year: bool, places: dict | None = None) -> str:
        """Consecutive dates joined into ranges: "Mon 12 Jan–Wed 14 Jan, Fri 16 Jan". `places` (date -> place) names
        each run's place once, after it, and a run never joins dates of two places or of a place and none."""
        places = places or {}
        out, i = [], 0
        while i < len(dates):
            j = i
            while j + 1 < len(dates) and dates[j + 1] - dates[j] == dt.timedelta(days=1) \
                    and places.get(dates[j + 1]) == places.get(dates[i]):
                j += 1
            a = self.date(dates[i], year)
            run = a if i == j else self("range", **{"from": a, "to": self.date(dates[j], year)})
            place = places.get(dates[i])
            out.append(run if place is None else self("date_place", date=run, place=place_name(self.lang, place)))
            i = j + 1
        return self("list_sep").join(out)


@functools.lru_cache(maxsize=1)
def _territories() -> dict:
    """CLDR's territory names per language (territories.json, written by make_territories.py)."""
    with open(os.path.join(HERE, "territories.json"), encoding="utf-8") as f:
        return json.load(f)["names"]


def _address_names() -> dict:
    """The other ways an address may end in a territory: its name in its own official languages and its alpha-3 code
    (territories.json "address", make_territories.py). Read, never shown."""
    with open(os.path.join(HERE, "territories.json"), encoding="utf-8") as f:
        return json.load(f)["address"]


def place_name(lang: str, place) -> str:
    """The name a day row's `place` ({"country": ISO 3166-1 alpha-2}) goes by in `lang`. A place without a name there
    raises: no draft, and never an empty bracket."""
    if not isinstance(place, dict) or set(place) != {"country"} or not isinstance(place["country"], str) \
            or not re.fullmatch(r"[A-Z]{2}", place["country"]):
        raise RenderError("a place is a country")
    name = _territories().get(lang, {}).get(place["country"])
    if not isinstance(name, str) or not name.strip():
        raise RenderError("the place has no name in this language")
    return name


# The years a question's dates may lie in. Nobody asks a calendar about others, and the his-days arithmetic (a day either
# side, his zone 14 hours away) must never run off the dates Python can hold: a reading of 9999-12-31 stopped the day
# signer for good. The proxy refuses such a reading (parse_schema), and the senders and the day signer refuse one signed
# before.
YEARS = (1900, 2999)


def in_years(d: dt.date) -> bool:
    return YEARS[0] <= d.year <= YEARS[1]


def _date(s) -> dt.date:
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise RenderError("not a date")
    try:
        d = dt.date.fromisoformat(s)
    except ValueError as e:
        raise RenderError("not a date") from e
    if not in_years(d):
        raise RenderError("a date outside the years a calendar is asked about")
    return d


def dates_of(rng: dict) -> list[dt.date]:
    if not isinstance(rng, dict) or set(rng) != {"from", "to"}:
        raise RenderError("a range is {from, to}")
    a, b = _date(rng["from"]), _date(rng["to"])
    if b < a or (b - a).days >= MAX_DAYS:
        raise RenderError("a range runs forward, at most a year")
    return [a + dt.timedelta(days=i) for i in range((b - a).days + 1)]


def told_days(parts: list) -> list[str]:
    """The days an answer of these parts tells something about, in order: free or busy, plans, a meeting, and where he
    is. The one rule for the flag statement: desk-core asks for it over these days (core_desk.told_range), and the
    senders and the day signer's co-signature let no answer go without it (sender._check_flag)."""
    return sorted({d.isoformat() for p in parts if p.get("range") and p["intent"] in (*DAY_INTENTS, "whereabouts")
                   for d in dates_of(p["range"])})


def hours_ok(where: str) -> bool:
    """Whether someone told `where` he is may be told clock hours of his day. Beside the asker's own clock they tell
    his time zone, and in a country with several zones that is finer than the country: so only with "city". The one
    rule for the day signer (which rows carry hours), the senders (which rows they take) and the words here."""
    return rank("whereabouts", where) >= rank("whereabouts", "city")


def _hm(ms: int, tz) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, tz)
    return f"{t.hour:02d}:{t.minute:02d}"


def day_row(rows: dict, person: str, d: dt.date) -> dict:
    r = rows.get(f"d:{person}:{d.isoformat()}")
    if not isinstance(r, dict) or r.get("k") != "day" or r.get("person") != person or r.get("date") != d.isoformat():
        raise RenderError("a day row is missing")
    return r


def _coarse_state(row: dict, precision: str) -> str:
    s = row.get("state")
    if s not in STATES:
        raise RenderError("a day row has no state")
    if s == "travel" and rank("availability", precision) < rank("availability", "free_busy_travel_day"):
        return "busy"
    return s


def _seg_states(row: dict) -> dict:
    segs = row.get("segs")
    if not isinstance(segs, dict) or set(segs) != set(SEGMENTS) or any(segs[s] not in STATES for s in SEGMENTS):
        raise RenderError("a day row has no segments")
    return segs


def _places(part: dict, rows: dict, person: str, dates: list[dt.date]) -> dict:
    """{date: place} for a part whose dates must say whose they are (the his-days statement's `name_place`), from
    each date's day row; {} for every other part. A date with no place: no answer, never an empty bracket."""
    if not part.get("name_place"):
        return {}
    out = {d: day_row(rows, person, d).get("place") for d in dates}
    if any(p is None for p in out.values()):
        raise RenderError("a date that must say whose it is has no place")
    return out


def told_segments(part: dict, d: dt.date) -> tuple[str, ...]:
    """His parts of date `d` a by-segment answer tells: the his-days statement's `cut` for that date, first to last
    (what is still running, what the asked stretch reaches), else all three. A coarse answer says the day's own
    state: his whole date by nature."""
    c = (part.get("cut") or {}).get(d.isoformat())
    if c is None:
        return SEGMENTS
    if not isinstance(c, list) or len(c) != 2 or any(s not in SEGMENTS for s in c) \
            or SEGMENTS.index(c[0]) > SEGMENTS.index(c[1]):
        raise RenderError("parts of a day are [first, last] of morning, afternoon and evening")
    return SEGMENTS[SEGMENTS.index(c[0]):SEGMENTS.index(c[1]) + 1]


def _availability(t: _T, part: dict, rows: dict, person: str, owner: str, asker_tz, preview: bool) -> list[str]:
    p = part["precision"]
    if rank("availability", p) == 0:
        raise RenderError("availability is not allowed at this precision")
    dates = dates_of(part["range"])
    year = dates[0].year != dates[-1].year
    rs = [day_row(rows, person, d) for d in dates]
    for r in rs:
        if rank("availability", r.get("precision", "none")) < rank("availability", p):
            raise RenderError("a day row is coarser than the part")
    places = _places(part, rows, person, dates)
    if p != "segments":                  # the day's own state, also on a day half over (D12)
        by = {s: [d for d, r in zip(dates, rs) if _coarse_state(r, p) == s] for s in STATES}
        return [t(f"avail.{s}", owner=owner, dates=t.runs(by[s], year, places)) for s in STATES if by[s]]
    times_ok = hours_ok(part.get("where", "none")) and asker_tz
    out = []
    for d, r in zip(dates, rs):
        segs = _seg_states(r)
        date = t.date(d, year, place=places.get(d))
        shown = told_segments(part, d)
        if shown == SEGMENTS and len(set(segs.values())) == 1:
            out.append(t("seg.allday", date=date, state=t(f"state.{segs['morning']}")))
            continue
        times = r.get("times") if times_ok else None
        times = times if isinstance(times, dict) else {}
        local = (r.get("local") or {}) if preview else {}
        items = []
        for group in _seg_groups(shown, segs, times):
            first, last = group[0], group[-1]
            segment = t(f"seg.{first}")
            for s in group[1:]:
                segment = t("seg.and", a=segment, b=t(f"seg.{s}"))
            label = t("seg.label", owner=owner, segment=segment)
            if _span(times, first) and _span(times, last):
                start, end = _hm(int(times[first][0]), asker_tz), _hm(int(times[last][1]), asker_tz)
                if _span(local, first) and _span(local, last):
                    label = t("seg.label_times_preview", owner=owner, segment=segment, start=start, end=end,
                              local_start=local[first][0], local_end=local[last][1])
                else:
                    label = t("seg.label_times", owner=owner, segment=segment, start=start, end=end)
            if not items:                          # his name once per date, on its first part: his day, not hers
                label = t("seg.whose", owner=owner, label=label)
            items.append(t("seg.item", label=label, state=t(f"state.{segs[first]}")))
        out.append(t("seg.day", date=date, items=t("item_sep").join(items)))
    return out


def _span(times: dict, s: str) -> bool:
    v = times.get(s)
    return isinstance(v, list) and len(v) == 2


def _seg_groups(shown: tuple, segs: dict, times: dict) -> list[list[str]]:
    """Neighbouring parts of one date with the same state, joined ("afternoon and evening mostly free"); with hours,
    only where one part's hours end as the next one's begin, so a joined span is one stretch of time."""
    out: list[list[str]] = []
    for s in shown:
        prev = out[-1][-1] if out else None
        if prev is not None and segs[prev] == segs[s] and (
                (not _span(times, prev) and not _span(times, s))
                or (_span(times, prev) and _span(times, s) and int(times[prev][1]) == int(times[s][0]))):
            out[-1].append(s)
        else:
            out.append([s])
    return out


def trips_in(rows: dict, person: str, rng: dict) -> list[dict]:
    dates = dates_of(rng)
    a, b = dates[0], dates[-1]
    out = []
    for r in rows.values():
        if isinstance(r, dict) and r.get("k") == "trip" and r.get("person") == person:
            f, to = _date(r.get("from")), _date(r.get("to"))
            if f <= b and to >= a:
                out.append(r)
    return sorted(out, key=lambda r: (r["from"], r["to"], r["id"]))


def _trips(t: _T, part: dict, rows: dict, person: str, owner: str, say_none: bool) -> list[str]:
    where = part.get("where", "none") if part["intent"] == "plans" else part["precision"]
    if rank("whereabouts", where) == 0:
        return []
    dates = dates_of(part["range"])
    year = dates[0].year != dates[-1].year
    out = []
    for r in trips_in(rows, person, part["range"]):
        if rank("whereabouts", r.get("precision", "none")) < rank("whereabouts", where):
            raise RenderError("a trip row is coarser than the part")
        if not isinstance(r.get("country"), str) or not r["country"]:
            raise RenderError("a trip row has no country")
        # a found trip names its country by code (graph-tools/trip_detect.py): CLDR's name in the body's language
        country = place_name(t.lang, {"country": r["country"]}) if r.get("detected") is not None else r["country"]
        vals = {"owner": owner, "country": country, "from": t.date(_date(r["from"]), year),
                "to": t.date(_date(r["to"]), year)}
        if where == "city" and isinstance(r.get("city"), str) and r["city"]:
            out.append(t("trip.city", city=r["city"], **vals))
        else:
            out.append(t("trip.country", **vals))
    if not out and say_none:
        places = _places(part, rows, person, [dates[0], dates[-1]])
        a, b = places.get(dates[0]), places.get(dates[-1])       # one bracket after both when they share it
        out.append(t("trip.none", owner=owner, **{"from": t.date(dates[0], year, None if a == b else a),
                                                  "to": t.date(dates[-1], year, b)}))
    return out


def _quotes(t: _T, part: dict, rows: dict, person: str, owner: str) -> list[str]:
    if rank(part["intent"], part["precision"]) == 0:
        raise RenderError("quotes are not allowed")
    ids = part.get("quotes") or []
    if not 1 <= len(ids) <= MAX_QUOTES or len(set(ids)) != len(ids):
        raise RenderError("one to three quotes")
    out = []
    for qid in ids:
        r = rows.get(qid)
        if not isinstance(r, dict) or r.get("k") != "quote" or r.get("person") != person \
                or r.get("kind") not in ("statement", "fact") or not isinstance(r.get("text"), str):
            raise RenderError("a quote row is missing")
        out.append(t(f"quote.{r['kind']}", owner=owner, text=r["text"]))
    return out


def _slot(part: dict):
    s = part.get("slot")
    if not isinstance(s, dict) or set(s) != {"start", "minutes"} or not isinstance(s["minutes"], int) \
            or not 5 <= s["minutes"] <= 24 * 60 or not isinstance(s["start"], str) \
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s["start"]):
        raise RenderError("a meeting has a slot")
    try:
        start = dt.datetime.fromisoformat(s["start"])
    except ValueError as e:
        raise RenderError("a meeting has a slot") from e
    if not in_years(start.date()):
        raise RenderError("a meeting outside the years a calendar is asked about")
    return start, s["minutes"]


def week_of(slot_start: str) -> dict:
    """The ISO week (Monday to Sunday) of the slot's day: the range "Suggest another time" looks in."""
    d = dt.date.fromisoformat(slot_start[:10])
    mon = d - dt.timedelta(days=d.weekday())
    return {"from": mon.isoformat(), "to": (mon + dt.timedelta(days=6)).isoformat()}


def _meeting(t: _T, part: dict, rows: dict, person: str, owner: str, asker_tz, preview: bool) -> list[str]:
    start, minutes = _slot(part)
    end = start + dt.timedelta(minutes=minutes)
    year = False
    slot_text = t("meet.slot", date=t.date(start.date(), year), start=f"{start.hour:02d}:{start.minute:02d}",
                  end=f"{end.hour:02d}:{end.minute:02d}")
    mode = part.get("meeting")
    if mode == "accept":
        if rank("availability", part["precision"]) == 0:
            raise RenderError("availability is not allowed")
        return [t("meet.accept", slot=slot_text)]
    if mode != "suggest":
        return _availability(t, part, rows, person, owner, asker_tz, preview)
    p = part["precision"]
    if rank("availability", p) == 0:
        raise RenderError("availability is not allowed")
    dates = dates_of(part["range"])
    if part["range"] != _clip(week_of(part["slot"]["start"]), dates[0]):
        raise RenderError("a suggestion looks in the slot's week")
    rs = {d: day_row(rows, person, d) for d in dates}
    times_ok = p == "segments" and hours_ok(part.get("where", "none")) and asker_tz
    if times_ok:
        found = []
        for d in dates:
            r = rs[d]
            segs, times = _seg_states(r), r.get("times")
            if not isinstance(times, dict):
                continue
            for i, s in enumerate(SEGMENTS):
                if segs[s] != "free" or not isinstance(times.get(s), list):
                    continue
                a = int(times[s][0])
                need = a + minutes * 60_000
                j, ok = i, False
                while j < len(SEGMENTS) and segs[SEGMENTS[j]] == "free" and isinstance(times.get(SEGMENTS[j]), list):
                    if int(times[SEGMENTS[j]][1]) >= need:
                        ok = True
                        break
                    j += 1
                if not ok:
                    continue
                st = dt.datetime.fromtimestamp(a / 1000, asker_tz).replace(tzinfo=None)
                if st == start:
                    continue
                en = st + dt.timedelta(minutes=minutes)
                found.append((a, t("meet.slot", date=t.date(st.date()), start=f"{st.hour:02d}:{st.minute:02d}",
                                   end=f"{en.hour:02d}:{en.minute:02d}")))
        found = sorted(set(found))
        if not found:
            return [t("meet.suggest_none", owner=owner)]
        return [t("meet.suggest", owner=owner, slots=t("alt_sep").join(x for _, x in found[:3]))]
    days = [d for d in dates if d != start.date() and _coarse_state(rs[d], p) == "free"
            and (p != "segments" or all(v == "free" for v in _seg_states(rs[d]).values()))][:3]
    if not days:
        return [t("meet.suggest_none", owner=owner)]
    return [t("meet.suggest_days", owner=owner, time=f"{start.hour:02d}:{start.minute:02d}",
              dates=t("list_sep").join(t.date(d) for d in days))]


def _clip(rng: dict, first: dt.date) -> dict:
    """A week clipped to start no earlier than `first` (no past days)."""
    a = max(_date(rng["from"]), first)
    return {"from": a.isoformat(), "to": rng["to"]}


def _part(t: _T, part: dict, rows: dict, person: str, owner: str, asker_tz, preview: bool) -> list[str]:
    intent = part.get("intent")
    if intent not in INTENTS or intent == "other":
        raise RenderError("no template answers this intent")
    rank(intent, part.get("precision"))
    if intent == "availability":
        return _availability(t, part, rows, person, owner, asker_tz, preview)
    if intent == "whereabouts":
        if rank("whereabouts", part["precision"]) == 0:
            raise RenderError("whereabouts is not allowed")
        return _trips(t, part, rows, person, owner, say_none=True)
    if intent == "plans":
        return _trips(t, part, rows, person, owner, say_none=False) + \
            _availability(t, part, rows, person, owner, asker_tz, preview)
    if intent == "meeting_request":
        return _meeting(t, part, rows, person, owner, asker_tz, preview)
    return _quotes(t, part, rows, person, owner)


def render_one(parts: list, rows: dict, lang: str, wording: dict | None, owner_name: str, person: str,
               asker_tz: str | None, preview: bool = False) -> str:
    if not isinstance(owner_name, str) or not owner_name:
        raise RenderError("the owner has no display name")
    if not isinstance(parts, list) or not parts:
        raise RenderError("no parts")
    t = _T(lang, wording)
    tz = P.zone(asker_tz)
    lines: list[str] = []
    for part in parts:
        lines.extend(_part(t, part, rows, person, owner_name, tz, preview))
    return "\n".join(lines)


def render(parts: list, rows: dict, lang: str, wording: dict | None, owner_name: str, asker_tz: str | None,
           owner_lang: str, person: str) -> tuple[str, str]:
    """(body in `lang`, preview in `owner_lang`), both from the same parts and rows."""
    body = render_one(parts, rows, lang, wording, owner_name, person, asker_tz)
    preview = render_one(parts, rows, owner_lang, wording, owner_name, person, asker_tz, preview=True)
    return body, preview


def render_refusal(lang: str, wording: dict | None, owner_name: str, owner_lang: str) -> tuple[str, str]:
    """The polite no: a fixed sentence with no data in it."""
    if not owner_name:
        raise RenderError("the owner has no display name")
    return _T(lang, wording)("refusal", owner=owner_name), _T(owner_lang, wording)("refusal", owner=owner_name)


def render_holding(lang: str, wording: dict | None, owner_name: str) -> str:
    """The holding reply: "I'll check with <owner>", from the signed wording and display name."""
    if not owner_name:
        raise RenderError("the owner has no display name")
    return _T(lang, wording)("holding", owner=owner_name)


def with_sentence(body: str, sentence: str) -> str:
    """"Add a sentence": the template body, a blank line, then the owner's own canonical sentence."""
    return f"{body}\n\n{sentence}"
