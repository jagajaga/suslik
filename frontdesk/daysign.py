# SPDX-License-Identifier: AGPL-3.0-only
"""The day signer (docs/CIRCLES.md §7.4 points 2-3, §7.6): the only component that turns the owner's calendar into
released busy/free states. No graph, no network. It reads `calendar/` (the scheduler's raw horizon fetch),
`labels/`, `log/`, `anchor/` and desk-core's flag requests in `check-in/flags/`, verifies the chains itself, and
writes, signed with its own key (PROTOCOL.md §9):

  days/<person>/<YYYY-MM-DD>.json      a day row at that person's precision
  days/<person>/trips/<trip>.json      a trip row, only where the person may receive the trip
  days/<person>/manifest.json          the days and trips this person has rows for (a left-out row shows)
  days/flags/<person>_<from>_<to>.json a flag statement, for each range desk-core asked about
  days/head.json                       the signed head every sender checks freshness against, also written
                                       byte for byte to days-head/head.json (the only part desk-gate mounts)
  days/auto/<ask>.json                 its co-signature of desk-core's bind of an automatic answer (phase 3),
                                       for each `check-in/auto/<ask>.json` that passes every check (PROTOCOL.md §10)
  digest/horizon/<id>.cbor             calendar questions, sealed to the owner's audit key, and their head

The rules, each fail-closed:

- **Whose calendar it is, decided here** (calendar_class; the owner is never asked "Is this your calendar?" nor to
  look at what changed): his own word first where an older app signed one (`calendar.classify`); else "not mine" for
  a calendar Google generated (holidays, birthdays) or one he can only read; "mine" for his primary calendar and one
  whose data owner is he; "shared" for one he can write that someone else owns. Where the fetch does not tell (no
  access role, or no data owner for a calendar he can write) the calendar is unclassified: fail-closed, below. One
  calendar listed under two of his accounts is his if any listing proves it, else unclassified where the listings
  disagree (classes). Day states come from the calendar as it is now: an event counts from the run that first reads
  it, and a change he has not looked at holds no day.
- **Him, on each copy.** Google's `organizer.self` and `attendees[].self` mean "the calendar this copy is on", not the
  signed-in owner: they say who he is only on his own calendars. On any other calendar he is found by his addresses
  (scripts/calendar-export.py: `organizer_me`, `creator_me`, `my_response`, against each account's own address). A
  shared calendar any copy on which lacks them (an export older than them) is unclassified.
- **Which events count** (§7.4 point 2): none from "not mine" calendars; plain busy from unclassified ones (and then
  every range is flagged); on shared calendars only events he organised or made, or he is invited to (accepted,
  tentative or not answered yet), by his address; on his own every event (an invitation from anyone, one made from
  mail and the assistant's count at once: busy releases nothing about them, and a run of three such hidden days is
  flagged); declined events (his answer) never; a timed event shown as free never; an all-day event always;
  out-of-office always.
- **Busy.** A segment is busy when the owner's own events cover at least half of it, or when any event he did not
  organise overlaps it at all (so an invitation of tuned length measures nothing). An all-day event makes its day
  busy. Every counted event is busy whatever its contour. A day is busy when two of its three segments are.
- **Smoothing.** A weekday segment (or a day of the month) busy from hidden events (never_out, unsorted, about someone
  else) in three or more weeks of the ±8-week window around a day shows busy in every week of that window.
- **Trips** are the owner's `trip.confirm` records, and the trips Suslik found itself (`trips-found/candidates.json`,
  graph-tools/trip_detect.py; he is never asked "Is this a trip?"). Either is released to a person whose policy allows
  every contour of the trip and some whereabouts, not under way or inside the circle's lead time, and not overlapping
  a never_out or unsorted event; otherwise their days are plain busy. Travel shows only at `free_busy_travel_day` or
  finer. A found trip is signed with `detected: <id>`; his own word wins over it: a `trip.confirm` naming its id
  ("Not right?", edited or deleted), or the days a body names ("Not right?" signs them: the id changes with the
  evidence), or any trip he ever confirmed over the same days, moved or deleted since, drops it. It names its city
  only where the town part of the place (city_part: refused, never guessed) of one of his own events among its
  evidence, in its dates, is that city; from his notes alone, only the country. The dates a found trip had when he
  spoke about its id bind too, also once its id has changed (`day-signer/found-dates.json`). Its days never clear an
  automatic answer (flag statements say `auto: false` over them): it goes only in a draft he approves. Every found
  trip read and not dropped is listed in `days/found.json`, signed or held, for Settings' "Not right?".
- **Blocking flags** fire on a run of three or more fully busy days caused by hidden events, and while any
  calendar is unclassified.
- **Automatic answers** (phase 3) are co-signed only after the day signer renders the answer itself from its own
  fresh rows and the proxy-signed parse, and finds the owner's approval, the asker and the budgets in order. It
  never sees the ask or the asker's text, and it writes nothing for an answer it refuses.

`--serve` is how it runs (a service, the circles design §7.4): it looks at `check-in/auto/` every few seconds, signs
everything afresh every 15 minutes and at once when `log/` or `calendar/` changes, and touches the `--heartbeat`
file on every pass; `--check FILE` exits 0 while that file is younger than 120 seconds. Only `--serve` co-signs;
run with no arguments it signs the rows, flags and head once (for tests and by hand). Every pass that writes holds
`day-signer/.lock`, so two of them never interleave.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import functools
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
import unicodedata
from zoneinfo import ZoneInfo

import canonical as CN
import chains as CH
import compkey
import hisdays as HD
import proto as P
import reader as RD
import render as R
import sender as S

NAME = "day-signer"
HORIZON_DAYS = R.HORIZON_DAYS      # one constant with the senders' clamp: today .. today + 365
NOT_AFTER_MS = 2 * 3600 * 1000
DEFAULT_SEGMENTS = [[8, 13], [13, 18], [18, 23]]
SMOOTH_WEEKS = 8
SMOOTH_MIN = 3
RUN_DAYS = 3
SURE = 0.7
_SAFE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
POLL_S = 5                         # check-in/auto/ is read this often
RECOMPUTE_S = 15 * 60              # and every row, flag and head signed afresh this often, or at once on a change
HEARTBEAT_MAX_S = 120              # --check passes while the heartbeat is younger: a full recompute can take a while
FOUND_MAX_AGE_MS = 2 * 24 * 3600 * 1000   # trips-found/candidates.json older than this is not used (trip_detect runs
FOUND_MAX_DAYS = 62                       # daily); and a found trip longer than this is not a trip
# a found trip's city as trip_detect may give it: letters, and spaces, dots, hyphens and apostrophes between them, at
# most CITY_WORDS words and CITY_CHARS characters (no digits, no commas: no address, no sentence). Else none.
CITY = re.compile(r"[^\W\d_]+(?:[ .'’-]+[^\W\d_]+)*\.?")
CITY_WORDS, CITY_CHARS = 4, 40
AUTO_KEEP_MS = 24 * 3600 * 1000    # days/auto/<ask>.json goes a day after its release moment
KEPT_MS = 35 * 60 * 1000           # his yesterday's row stays this long after his midnight: one slot, and some
LEDGER_KEEP_MS = 31 * 24 * 3600 * 1000


# ------------------------------------------------------------------------------------------------ the owner's settings

def changes_state(st: CH.State, circles_dir: str) -> dict:
    """What the day signer takes from the `changes` chain: the home zone and segments, the calendar classes an older
    app signed (his word, which calendar_class takes first), and accepted meeting slots. `calendar.seen` is read by
    no one: a change holds no day."""
    out = {"home": None, "classes": {}, "slots": []}
    for rec in st.records["changes"]:
        b, op = rec.body, rec.op
        if rec.in_batch:
            continue                                  # signed in a batch of decisions: no reader applies it (§2)
        try:
            if op == "home.set":
                text = CH.load_content(circles_dir, b["sha"])
                out["home"] = json.loads(text) if text else None
            elif op == "calendar.classify" and b["class"] in ("mine", "shared", "not_mine"):
                out["classes"][str(b["calendar"])] = b["class"]
            elif op == "slot.accept":
                text = CH.load_content(circles_dir, b["sha"])
                if text:
                    out["slots"].append(json.loads(text))
        except (KeyError, TypeError, ValueError, CH.ChainError):
            continue
    return out


def home_of(ch: dict) -> tuple[ZoneInfo, dict]:
    """The owner's home zone (never a device's or a calendar's) and his segments per weekday."""
    h = ch.get("home") or {}
    try:
        tz = ZoneInfo(h["tz"])
    except Exception as e:                        # no home zone set: no rows (KeyError, ZoneInfoNotFoundError)
        raise RD.NotReady("the owner has not set his home time zone") from e
    days = h.get("days") or []                    # seven entries, Monday first: [[from, to] × 3], hours or "HH:MM"
    segs = {}
    for i in range(7):
        s = (days[i] if isinstance(days, list) and len(days) == 7 else None) or DEFAULT_SEGMENTS
        try:
            hours = [[_hour(a), _hour(b)] for a, b in s]
        except (TypeError, ValueError):
            hours = DEFAULT_SEGMENTS
        if len(hours) != 3 or any(not 0 <= a < b <= 24 for a, b in hours) or hours[0][1] > hours[1][0] \
                or hours[1][1] > hours[2][0]:
            hours = DEFAULT_SEGMENTS
        segs[i] = hours
    return tz, segs


def _hour(x) -> float:
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return float(x)
    hh, mm = str(x).split(":")
    return int(hh) + int(mm) / 60


# ------------------------------------------------------------------------------------------------ events

FETCH_MAX_AGE_MS = 3 * 3600 * 1000


def load_calendar(cal_dir: str, now: int | None = None) -> tuple[list, list, dict]:
    """calendar/calendars.json ({calendars, covers_to, until, fetched_at}) and calendar/events.jsonl, as
    scripts/calendar-export.py --horizon writes them (each calendar with its `access_role`, `primary`,
    `generated` and `data_owner`, calendar_class). A fetch older than three hours is not used: an event added since
    would be missed. `missing` (scripts/desk-inputs.py, an experimental instance): calendars that had
    events ahead and could not be read, each with the end of its last known one. While one of those is still to come the
    fetch is `incomplete`: an event only that calendar holds would not show, so every day is flagged."""
    try:
        with open(os.path.join(cal_dir, "calendars.json"), encoding="utf-8") as f:
            meta = json.load(f)
        cals = meta["calendars"]
        if now is not None and not now - FETCH_MAX_AGE_MS <= int(meta["fetched_at"]) <= now + 600_000:
            raise RD.NotReady("the calendar fetch is not fresh")
        meta["incomplete"] = any(int(m["until"]) > (now or 0) for m in meta.get("missing") or [])
        events = []
        with open(os.path.join(cal_dir, "events.jsonl"), encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    events.append(json.loads(line))
    except (FileNotFoundError, ValueError, KeyError, TypeError) as e:
        raise RD.NotReady("no calendar fetch") from e
    return cals, events, meta


def _ms(s: str, all_day: bool, tz: ZoneInfo) -> int:
    if all_day:
        d = dt.date.fromisoformat(s[:10])
        return int(dt.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=tz)
    return int(t.timestamp() * 1000)


def calendar_hash(cal_id: str) -> str:
    return hashlib.sha256(cal_id.encode("utf-8")).hexdigest()


WRITES = ("owner", "writer", "writerWithoutPrivateAccess")     # Google's access roles that let him change its events
READS = ("reader", "freeBusyReader")                            # and those that let him only read it
INVITED = ("accepted", "tentative", "needsAction")             # his answers as one of its attendees, declined aside


def calendar_class(c: dict, me: dict, said: dict) -> str | None:
    """Whose calendar this is: "mine", "shared", "not_mine", or None where the fetch does not tell (its events count as
    plain busy and every range is flagged). His own word first, where an older app signed a `calendar.classify`
    (`said`, by calendar_hash). Else: a calendar Google generated (holidays, birthdays) or one he can only read is not
    his; his primary calendar, and one whose data owner is he (`me`: each account's own address), is his; one he can
    write that someone else owns is shared. A calendar he can write with no data owner given, or with no access role
    at all, is the ambiguous case, and so is one with a data owner where his own address is not known."""
    if said.get(calendar_hash(c["id"])) in ("mine", "shared", "not_mine"):
        return said[calendar_hash(c["id"])]
    role, owner = c.get("access_role"), c.get("data_owner")
    if c.get("generated") is True or role in READS:
        return "not_mine"
    if role not in WRITES:
        return None
    mine = me.get(c.get("account"))
    if c.get("primary") is True or (isinstance(owner, str) and isinstance(mine, str) and owner
                                     and owner.casefold() == mine.casefold()):
        return "mine"
    return "shared" if isinstance(owner, str) and owner and isinstance(mine, str) and mine else None


def classes(cals: list, ch: dict, events: list | None = None) -> dict:
    """calendar id -> calendar_class, for every calendar of the fetch. His address in each account: its
    `account_address` where the fetch gives one (scripts/desk-inputs.py, whose calendar ids are "account/name"), else
    the id of its primary calendar (Google's is his address). With `events`: a shared calendar any copy on which does
    not name him by address (`organizer_me`, `creator_me`, `my_response`: an export from before them, as the host's
    script may be while the container is new) is unknown, since its self flags are someone else's."""
    me = {c.get("account"): c["id"] for c in cals if c.get("primary") is True}
    me.update({c.get("account"): c["account_address"] for c in cals
               if isinstance(c.get("account_address"), str) and c["account_address"]})
    out: dict = {}
    for c in cals:                       # one calendar may be listed under two of his accounts, each with its role
        k = calendar_class(c, me, ch["classes"])
        if c["id"] in out and out[c["id"]] != k:
            k = "mine" if "mine" in (k, out[c["id"]]) else None   # his if any listing proves it, else unknown
        out[c["id"]] = k
    for e in events or []:
        if out.get(e.get("calendar_id")) == "shared" and not named_him(e):
            out[e.get("calendar_id")] = None
    return out


def named_him(e: dict) -> bool:
    """The fetch says by address whether this copy is his (scripts/calendar-export.py horizon_record)."""
    return isinstance(e.get("organizer_me"), bool) and isinstance(e.get("creator_me"), bool) \
        and isinstance(e.get("my_response"), str)


def by_him(e: dict, cls: str | None) -> bool:
    """He organised this copy's event himself (not made from mail). On his own calendar Google's `organizer_self` says
    so; on any other its self flags are about that calendar (Kim's events on Kim's calendar are "self" there), so only
    his address does: he is the organizer, or he made it. On his own calendar an event someone he shares it with made
    there (`creator_me` false) is not his either."""
    if e.get("event_type") == "fromGmail":
        return False
    if cls == "mine":
        return e.get("organizer_self") is True and e.get("creator_me") is not False
    return e.get("organizer_me") is True or e.get("creator_me") is True


def his_answer(e: dict, cls: str | None) -> str:
    """His own answer to this copy's event: the self attendee's on his own calendar, else the attendee with his
    address (an older fetch names none: no answer of his)."""
    resp = e.get("self_response") if cls == "mine" else e.get("my_response")
    return resp if isinstance(resp, str) else ""


def counts(e: dict, cls: str | None) -> bool:
    """Does this copy of an event count as busy time (§7.4 point 2)?"""
    if cls == "not_mine" or e.get("status") == "cancelled":
        return False
    resp = his_answer(e, cls)
    if resp == "declined":
        return False
    if not e.get("all_day") and e.get("transparency") == "transparent" and e.get("event_type") != "outOfOffice":
        return False
    if cls == "shared":                                      # someone else's plans: only what he takes part in
        return by_him(e, cls) or resp in INVITED
    return True                                              # his own, or unclassified: plain busy


def hidden_by_label(e: dict, labels: dict, rel: S.ReleaseState) -> bool:
    """never_out, unsorted (no sure label of a live contour) or about someone else."""
    lab = labels.get(e.get("id"))
    return lab is None or bool(lab.get("mentions_others")) or blocks_trip(e, labels, rel)


def blocks_trip(e: dict, labels: dict, rel: S.ReleaseState) -> bool:
    """What holds a trip back (§7.4): a never_out, unsorted or still-labelling event. Other people on it, or a shared
    calendar, do not: the trip is the owner's own confirmed record."""
    lab = labels.get(e.get("id"))
    if lab is None:
        return True                                          # not labelled yet
    cs = lab.get("contours") or []
    if not cs or (lab.get("conf") is not None and lab["conf"] < SURE):
        return True
    for c in cs:
        d = rel.contours.get(c)
        if d is None or d.get("deleted") or d.get("never_out"):
            return True
    return False


def model_labelled(e: dict, labels: dict, rel: S.ReleaseState) -> bool:
    """Unsorted, or labelled by the floor or the model rather than by the owner himself: a pattern of these blocks
    automatic sending until he marks the series "may show" (§7.6, phase 3; no such mark exists yet, so it blocks)."""
    lab = labels.get(e.get("id"))
    return lab is None or lab.get("by") != "owner" or blocks_trip(e, labels, rel)


def load_labels(labels_dir: str) -> dict:
    """labels/labels.db rows of kind `event`, by event id (contour-label's snapshot, opened read-only)."""
    path = os.path.join(labels_dir, "labels.db")
    if not os.path.exists(path):
        return {}
    out = {}
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        db.execute("PRAGMA trusted_schema=OFF")
        for key, contours, conf, mo, by in db.execute(
                "SELECT key, contours, conf, mentions_others, by FROM label WHERE kind='event'"):
            try:
                cs = json.loads(contours or "[]")
            except ValueError:
                cs = []
            out[key] = {"contours": cs, "conf": conf, "mentions_others": bool(mo), "by": by}
        db.close()
    except sqlite3.Error:
        return {}
    return out


class Interval:
    __slots__ = ("a", "b", "own", "hidden", "all_day", "trip_block", "model")

    def __init__(self, a, b, own, hidden, all_day, trip_block=False, model=False):
        self.a, self.b, self.own, self.hidden, self.all_day = a, b, own, hidden, all_day
        self.trip_block, self.model = trip_block, model


def intervals(cals: list, events: list, ch: dict, labels: dict, rel: S.ReleaseState, tz: ZoneInfo) -> list[Interval]:
    """The counted busy intervals, one per event, as the calendar is now (an event counts if any copy counts; it is
    about someone else if any copy is on a shared or unclassified calendar or it has other attendees)."""
    cls_of = classes(cals, ch, events)
    by_id: dict = {}
    for e in events:
        by_id.setdefault(str(e.get("id")), []).append(e)
    out = []
    for copies in by_id.values():
        cnt = [c for c in copies if counts(c, cls_of.get(c.get("calendar_id")))]
        if not cnt:
            continue
        e = cnt[0]
        try:
            a, b = _ms(e["start"], bool(e.get("all_day")), tz), _ms(e["end"], bool(e.get("all_day")), tz)
        except (KeyError, ValueError):
            continue
        shared = any(cls_of.get(c.get("calendar_id")) in ("shared", None) for c in copies)
        own = all(by_him(c, cls_of.get(c.get("calendar_id"))) for c in cnt) \
            and not (e.get("others") or 0) and not shared
        hidden = not own or hidden_by_label(e, labels, rel)
        out.append(Interval(a, b, own, hidden, bool(e.get("all_day")), trip_block=blocks_trip(e, labels, rel),
                            model=model_labelled(e, labels, rel)))
    for s in ch["slots"]:
        try:
            start = dt.datetime.fromisoformat(s["start"]).replace(tzinfo=ZoneInfo(s.get("tz") or str(tz)))
            a = int(start.timestamp() * 1000)
            out.append(Interval(a, a + int(s["minutes"]) * 60_000, True, False, False))
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------------------------------------------ the day table

def seg_bounds(d: dt.date, tz: ZoneInfo, segs: dict) -> list[tuple[int, int]]:
    out = []
    for a, b in segs[d.weekday()]:
        base = dt.datetime(d.year, d.month, d.day, tzinfo=tz)
        out.append((int((base + dt.timedelta(hours=a)).timestamp() * 1000),
                    int((base + dt.timedelta(hours=b)).timestamp() * 1000)))
    return out


def table(ivs: list[Interval], days: list[dt.date], tz: ZoneInfo, segs: dict) -> dict:
    """date -> [(busy, hidden) per segment]."""
    out = {}
    ivs = sorted(ivs, key=lambda i: i.a)
    for d in days:
        bounds = seg_bounds(d, tz, segs)
        day_a, day_b = bounds[0][0], bounds[-1][1]
        rel = [i for i in ivs if i.a < day_b and i.b > day_a] if ivs else []
        allday = [i for i in rel if i.all_day]
        row = []
        for a, b in bounds:
            if allday:
                row.append((True, any(i.hidden for i in allday)))
                continue
            over = [i for i in rel if i.a < b and i.b > a]
            foreign = [i for i in over if not i.own]
            own_cover = _cover([(max(i.a, a), min(i.b, b)) for i in over if i.own])
            busy = bool(foreign) or own_cover * 2 >= (b - a)
            row.append((busy, busy and (bool(foreign) or any(i.hidden for i in over))))
        out[d] = row
    return out


def _cover(spans: list) -> int:
    total, end = 0, None
    for a, b in sorted(spans):
        if end is None or a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


def smooth(tab: dict) -> dict:
    """§7.6: a hidden pattern (by weekday and segment, or by day of the month) seen in three or more of the ±8 weeks
    around a day shows busy on that day too. Only ever adds busy."""
    days = sorted(tab)
    out = {d: list(r) for d, r in tab.items()}
    for d in days:
        for s in range(3):
            if out[d][s][0]:
                continue
            weekly = sum(1 for k in range(-SMOOTH_WEEKS, SMOOTH_WEEKS + 1) if k and
                         _hidden(tab, d + dt.timedelta(weeks=k), s))
            monthly = sum(1 for k in (-2, -1, 1, 2) if _hidden(tab, _month_shift(d, k), s))
            if weekly >= SMOOTH_MIN or monthly >= SMOOTH_MIN:
                out[d][s] = (True, True)
    return out


def _hidden(tab: dict, d, s: int) -> bool:
    r = tab.get(d)
    return bool(r and r[s][0] and r[s][1])


def _month_shift(d: dt.date, k: int):
    m = d.month - 1 + k
    y, m = d.year + m // 12, m % 12 + 1
    try:
        return dt.date(y, m, d.day)
    except ValueError:
        return None


def blocking_days(tab: dict) -> set:
    """Days in a run of three or more fully busy days that hidden events cause."""
    out: set = set()
    run: list = []
    for d in sorted(tab) + [None]:
        r = tab.get(d) if d else None
        if r and all(b for b, _ in r) and any(h for _, h in r) and (not run or run[-1] + dt.timedelta(days=1) == d):
            run.append(d)
            continue
        if len(run) >= RUN_DAYS:
            out.update(run)
        run = [d] if r and all(b for b, _ in r) and any(h for _, h in r) else []
    return out


# ------------------------------------------------------------------------------------------------ trips

def trips_for(rel: S.ReleaseState, circles_dir: str, ivs: list[Interval], tz: ZoneInfo) -> list[dict]:
    """The owner's confirmed trips, with content, and whether a never_out or unsorted event overlaps them."""
    out = []
    for h, t in rel.trips.items():
        text = CH.load_content(circles_dir, t["sha"]) if t.get("sha") else None
        if not text:
            continue
        try:
            c = json.loads(text)
            a, b = dt.date.fromisoformat(c["from"]), dt.date.fromisoformat(c["to"])
        except (ValueError, KeyError, TypeError):
            continue
        if b < a or not c.get("country"):
            continue
        lo = int(dt.datetime(a.year, a.month, a.day, tzinfo=tz).timestamp() * 1000)
        hi = int((dt.datetime(b.year, b.month, b.day, tzinfo=tz) + dt.timedelta(days=1)).timestamp() * 1000)
        blocked = any(i.trip_block and i.a < hi and i.b > lo for i in ivs)
        out.append({"record": h, "trip": t["trip"], "from": a, "to": b, "country": str(c["country"]),
                    "city": str(c.get("city") or "") or None, "contours": t["contours"], "receivers": t["receivers"],
                    "seq": t["seq"], "blocked": blocked, "sources": []})        # his own word: no evidence to name
    return out


def city_ok(city) -> bool:
    """A city name, not an address or a sentence: CITY, at most CITY_WORDS words and CITY_CHARS characters."""
    return isinstance(city, str) and len(city) <= CITY_CHARS and len(city.split()) <= CITY_WORDS \
        and CITY.fullmatch(city) is not None


@functools.cache
def _countries() -> frozenset:
    """The countries a time zone lies in (tzdata's zone.tab): CLDR also names regions that are none, "Unknown
    Region", "Pseudo-Accents", "European Union", "United Nations"."""
    return frozenset(P._zone_tab()[0].values())


def load_found(circles_dir: str, now: int) -> list[dict]:
    """`trips-found/candidates.json` (graph-tools/trip_detect.py): {v, at, trips: [{id, from, to, country, city,
    events, contours, held, sources}]}. Not fresh (older than two days, or dated ahead): none. A malformed entry is
    left out, never mended. `country` is an ISO 3166-1 alpha-2 code of a country with a CLDR name and a time zone;
    `city` is dropped unless city_ok; `events` are the calendar events among its evidence; `contours` and `held` are
    what its facts' labels add up to (held: one is unsorted, never_out or about someone else, or a fact on its days
    is); `sources` is what its evidence came from, of P.TRIP_SOURCES in that order: "calendar" exactly when it cites
    an event, "notes" when it rests on a fact of his memory (a file from before trip_detect named them: no trip)."""
    try:
        with open(os.path.join(circles_dir, "trips-found", "candidates.json"), encoding="utf-8") as f:
            raw = json.load(f)
        at = raw["at"]
        if not isinstance(at, int) or not now - FOUND_MAX_AGE_MS <= at <= now + 600_000:
            return []
        trips = raw["trips"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return []
    names = R._territories().get("en", {})
    out, seen = [], set()
    for c in trips if isinstance(trips, list) else []:
        try:
            a, b = dt.date.fromisoformat(c["from"]), dt.date.fromisoformat(c["to"])
            ok = (S.FOUND_TRIP.match(c["id"]) and c["id"] not in seen and a <= b <= a + dt.timedelta(FOUND_MAX_DAYS)
                  and isinstance(c["country"], str) and re.fullmatch(r"[A-Z]{2}", c["country"])
                  and c["country"] in names and c["country"] in _countries()
                  and (c.get("city") is None or isinstance(c["city"], str))
                  and all(isinstance(e, str) for e in c["events"]) and all(isinstance(x, str) for x in c["contours"])
                  and isinstance(c["held"], bool) and isinstance(c["sources"], list) and c["sources"]
                  and c["sources"] == [x for x in P.TRIP_SOURCES if x in c["sources"]]
                  and ("calendar" in c["sources"]) == bool(c["events"]))
        except (KeyError, TypeError, ValueError):
            continue
        if ok:
            seen.add(c["id"])
            out.append({"id": c["id"], "from": a, "to": b, "country": c["country"],
                        "city": c["city"] if city_ok(c.get("city")) else None, "events": list(c["events"]),
                        "contours": sorted(set(c["contours"])), "held": c["held"], "sources": list(c["sources"])})
    return out


def _folded(text) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


@functools.cache
def _country_names() -> frozenset:
    """Every territory's code and its name in every language there is a pack for, and the other ways an address may
    end in one (its name in its own official languages, its alpha-3 code), folded: CLDR through Babel
    (territories.json, make_territories.py). One missing costs only the city: the place then names no town."""
    return frozenset(_folded(x) for names in R._territories().values() for c, n in names.items() for x in (c, n)) \
        | frozenset(_folded(x) for names in R._address_names().values() for x in names)


def _postcode(word: str) -> bool:
    """A postcode-like word: 4 characters or more, 3 of them digits ("10117", "62701-1234"); a house number ("77")
    is none."""
    return len(word) >= 4 and sum(ch.isdigit() for ch in word) >= 3


def city_part(place) -> str | None:
    """The part of a place that says its town, folded, or None where the place does not plainly say one: refused,
    never guessed. Of its comma-separated parts, the town is the last one that is not a country's name or code, and
    never the first part (a lone part, or the first, is as likely a venue or a street: "Hotel Adlon", "Unter den
    Linden 77"). That part counts where it holds a postcode-like word (the postcode and any number left out:
    "Unter den Linden 77, 10117 Berlin, Germany"; a US state code and its ZIP say the part before them is the town:
    "5 Main St, Springfield, IL 62701, USA"), or where it has no digit and a country follows it ("Hotel Adlon,
    Berlin, Germany"). Anything else is no town: "Hotel Adlon, Unter den Linden 77" and "Hotel Adlon, Unter den
    Linden" name none."""
    parts = [" ".join(p.split()) for p in _folded(place).split(",")]
    parts = [p for p in parts if p]
    last = max((i for i, p in enumerate(parts) if p not in _country_names()), default=0)
    if last == 0:
        return None
    words = parts[last].split()
    if any(_postcode(w) for w in words):
        if len(words) == 2 and words[0].isalpha() and len(words[0]) == 2 and _postcode(words[1]):
            town = parts[last - 1]                         # "IL 62701": the town is the part before
            return town if last - 1 > 0 and not any(ch.isdigit() for ch in town) else None
        return " ".join(w for w in words if not any(ch.isdigit() for ch in w)) or None
    if any(ch.isdigit() for ch in parts[last]) or last == len(parts) - 1:
        return None                                        # a street, or nothing after it says it is a town
    return parts[last]


def names_city(e: dict, city: str) -> bool:
    """The event's place names the city: its town part (city_part) is the city's name, case and width aside. "New
    York" never names "York", nor "Paris office" "Paris", nor a venue or a street; a title names nothing."""
    return city_part(e.get("location")) == " ".join(_folded(city).split())


def city_named(city: str | None, ids: list, lo: int, hi: int, cals: list, events: list, ch: dict,
               tz: ZoneInfo) -> bool:
    """One of HIS OWN events among the trip's evidence (`ids`), in these days, names the city (the owner's rule for
    found trips): one he organised and made himself (`creator_me`: not one a delegate or anyone he shares the calendar
    with put on it; not made from mail, nor by the assistant), on a calendar that is his (calendar_class), counted (not
    declined or cancelled), and overlapping [lo, hi). Anyone can send him an invitation that names a city: that never
    counts; nor does an event of his that the trip does not rest on (his notes alone tell only the country)."""
    if not city:
        return False
    cls_of = classes(cals, ch)
    for e in events:
        if e.get("id") not in ids:
            continue
        cls = cls_of.get(e.get("calendar_id"))
        if cls != "mine" or e.get("organizer_self") is not True or e.get("creator_me") is not True \
                or e.get("event_type") == "fromGmail" or e.get("assistant") or not counts(e, cls):
            continue
        try:
            a, b = _ms(e["start"], bool(e.get("all_day")), tz), _ms(e["end"], bool(e.get("all_day")), tz)
        except (KeyError, ValueError):
            continue
        if a < hi and b > lo and names_city(e, city):
            return True
    return False


def owned_spans(rel: S.ReleaseState, circles_dir: str, remembered=()) -> list[tuple]:
    """Every stretch of days the owner has spoken about: the dates a `trip.confirm` body names ("Not right?" signs
    the found trip's), and those of every trip he ever confirmed, moved and deleted ones too: their content while it
    is there, and `remembered` (day-signer/trip-spans.json: what earlier runs read before a superseded record's
    content was deleted). A found trip's id is the hash of its evidence and changes with it; his word on those days
    does not."""
    dates = list(rel.trip_spans) + list(remembered)
    for sha in rel.trip_shas:
        try:
            text = CH.load_content(circles_dir, sha)
            c = json.loads(text) if text else None
            dates.append((c["from"], c["to"]))
        except (ValueError, KeyError, TypeError, CH.ChainError):
            continue
    out = []
    for a, b in dates:
        try:
            out.append((dt.date.fromisoformat(a), dt.date.fromisoformat(b)))
        except (ValueError, TypeError):
            continue
    return sorted(set(out))


def _load_spans(state_dir: str) -> list:
    try:
        with open(os.path.join(state_dir, "trip-spans.json"), encoding="utf-8") as f:
            return [(a, b) for a, b in json.load(f)["spans"]]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return []


def _remember_spans(state_dir: str, spans: list) -> None:
    """Keep the stretches of days he spoke about (owned_spans), dates only, so a found trip stays dropped over a trip
    he moved or deleted after its content is gone. Private to the day signer, backed up with day-signer/."""
    rows = sorted({(a.isoformat(), b.isoformat()) for a, b in spans})
    if rows != sorted(set(_load_spans(state_dir))):
        CH.write_atomic(os.path.join(state_dir, "trip-spans.json"), json.dumps({"v": 1, "spans": rows}).encode(),
                        mode=0o600)


FOUND_KEPT = 2000      # found ids whose dates the day signer keeps (found-dates.json), the latest-ending first


def _load_found_dates(state_dir: str) -> dict:
    try:
        with open(os.path.join(state_dir, "found-dates.json"), encoding="utf-8") as f:
            return {k: (a, b) for k, (a, b) in json.load(f)["trips"].items()}
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _remember_found_dates(state_dir: str, kept: dict, found: list, today: dt.date) -> None:
    """Keep the dates of every found trip read (id -> [from, to]), so his edit of one binds its old days even where
    trip_detect cited the same evidence anew (a new id) before the day signer's next run: Settings listed the id he
    spoke about, so a run read it. Forgotten once no found trip could reach its days (FOUND_MAX_DAYS past its end).
    Private to the day signer, backed up with day-signer/."""
    rows = dict(kept)
    rows.update({c["id"]: (c["from"].isoformat(), c["to"].isoformat()) for c in found})
    floor = (today - dt.timedelta(days=FOUND_MAX_DAYS)).isoformat()
    rows = dict(sorted(((k, v) for k, v in rows.items() if v[1] >= floor), key=lambda kv: kv[1][1],
                       reverse=True)[:FOUND_KEPT])
    if rows != kept:
        CH.write_atomic(os.path.join(state_dir, "found-dates.json"),
                        json.dumps({"v": 1, "trips": {k: list(v) for k, v in sorted(rows.items())}}).encode(),
                        mode=0o600)


def found_trips(rel: S.ReleaseState, found: list, spans: list, ivs: list[Interval], tz: ZoneInfo, cals: list,
                events: list, ch: dict, labels: dict) -> list[dict]:
    """The found trips this run may sign, in trips_for's shape with `detected` (its id) and no record. His own word
    comes first: a found trip whose id one of his `trip.confirm` records names (edited or deleted), or whose days
    meet days he spoke about (owned_spans: "Not right?", a trip he confirmed, moved or deleted, the dates a found
    trip had when he spoke about it), is left out. Its
    contours are its facts' (trip_detect's) and its calendar evidence's labels; it is held back (`blocked`) where
    trips_for's would be, where trip_detect held it (a fact of it, or on its days, unsorted, never_out or about
    someone else), and where an event among its evidence has no sure label of a live contour."""
    out = []
    for c in found:
        if c["id"] in rel.trips_owned or any(a <= c["to"] and b >= c["from"] for a, b in spans):
            continue
        a, b = c["from"], c["to"]
        lo = int(dt.datetime(a.year, a.month, a.day, tzinfo=tz).timestamp() * 1000)
        hi = int((dt.datetime(b.year, b.month, b.day, tzinfo=tz) + dt.timedelta(days=1)).timestamp() * 1000)
        contours = set(c["contours"])
        blocked = c["held"] or any(i.trip_block and i.a < hi and i.b > lo for i in ivs)
        for eid in c["events"]:
            if blocks_trip({"id": eid}, labels, rel):
                blocked = True
            else:
                contours |= set(labels[eid]["contours"])
        out.append({"record": None, "detected": c["id"], "trip": c["id"], "from": a, "to": b, "country": c["country"],
                    "city": c["city"] if city_named(c["city"], c["events"], lo, hi, cals, events, ch, tz) else None,
                    "contours": sorted(contours), "receivers": None, "seq": None, "blocked": blocked,
                    "sources": c["sources"]})
    return out


def midnight_after(now: int, tz) -> int:
    """The next midnight in the home zone after `now`, in ms."""
    d = dt.datetime.fromtimestamp(now / 1000, tz).date() + dt.timedelta(days=1)
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)


def trip_where(trip: dict, person: str, pol: dict, rel: S.ReleaseState, today: dt.date) -> str:
    """The finest whereabouts a trip goes at to this person: that of the finest of their circles that lets it go
    alone (trip_allowed, one circle at a time: a part never goes through a circle that has it off), "none" where
    none does. The senders check its row against each circle the same way (sender.any_circle)."""
    ok = [one["where"] for one in S.each(pol) if trip_allowed(trip, person, one, rel, today)]
    return max(ok, key=lambda w: R.rank("whereabouts", w)) if ok else "none"


def trip_allowed(trip: dict, person: str, pol: dict, rel: S.ReleaseState, today: dt.date) -> bool:
    """Whether ONE circle's policy (an item of policy_for's `each`) lets this trip go."""
    lead = pol.get("trip_lead_days")
    lead = 3 if lead is None else int(lead)
    # a trip of his parts goes only where every one of them is on (another job's trip is plain busy); a trip he
    # confirmed of no part goes with whereabouts alone only to a circle saved in the registry's form, which the owner
    # signed knowing it; a found trip always has a part; a never_out or unsorted event over it (`blocked`) and the
    # lead still hold it
    return (not trip["blocked"] and R.rank("whereabouts", pol["where"]) > 0
            and (bool(trip["contours"]) or (trip.get("detected") is None and pol.get("registry") is not None))
            and all(c in pol["contours"] and rel.contour_ok(c) for c in trip["contours"])
            and (trip.get("detected") is not None or rel.marks_hold(trip["contours"], trip["seq"]))
            and rel.receives(person, trip["receivers"], trip["seq"], trip["contours"], pol.get("circle"))
            and trip["from"] >= today + dt.timedelta(days=lead))


# ------------------------------------------------------------------------------------------------ the run

def people(rel: S.ReleaseState) -> dict:
    """Everyone in a circle whose policy lets some day or trip out: person -> policy (the union of their circles,
    with `each`)."""
    out = {}
    for circle, ppl in rel.members.items():
        for p in ppl:
            pol = rel.policy_for(p)
            day = S.day_precision(pol)
            if (R.rank("availability", day) > 0 or R.rank("whereabouts", pol["where"]) > 0) and _SAFE.match(p):
                out[p] = {**pol, "day": day, "hours": S.hours_allowed(pol)}
    return out


def last_whole_day(covers_to: int, tz: ZoneInfo) -> dt.date:
    """The last day, in the owner's home zone, whose every minute the calendar fetch covers: a fetch ends in the middle
    of a day, and an event after that moment is not in it, so that day would look free where it is not."""
    end = dt.datetime.fromtimestamp(covers_to / 1000, tz)
    return end.date() - dt.timedelta(days=1)


def compute(st: CH.State, circles_dir: str, cals: list, events: list, labels: dict, now: int,
            until: str | None = None, covers_to: int | None = None,
            found: list | None = None, spans: list | None = None, kept: dict | None = None) -> dict:
    """Everything this run signs, as plain objects: {person: {days: [obj], trips: [obj], manifest}}, the blocking
    days per person, and the digest questions' inputs."""
    rel = S.release_state(st)
    ch = changes_state(st, circles_dir)
    tz, segs = home_of(ch)
    today = dt.datetime.fromtimestamp(now / 1000, tz).date()
    last = today + dt.timedelta(days=HORIZON_DAYS - 1)
    if covers_to:
        last = min(last, last_whole_day(covers_to, tz))
    elif until:
        last = min(last, dt.date.fromisoformat(until))
    if last < today:
        raise RD.NotReady("the calendar fetch ends before today")
    days = [today + dt.timedelta(days=i) for i in range((last - today).days + 1)]
    ext = [today + dt.timedelta(days=i) for i in range(-7 * SMOOTH_WEEKS, 0)] + days
    ivs = intervals(cals, events, ch, labels, rel, tz)
    tab = smooth(table(ivs, ext, tz, segs))
    unclassified = any(c is None for c in classes(cals, ch, events).values())
    trips = trips_for(rel, circles_dir, ivs, tz)
    # a found trip he spoke about (an edit to his own dates, or "Not right?"): its own dates too, kept from now on,
    # where trip_detect still cites it or an earlier run read it (`kept`, found-dates.json)
    spoken = [(c["from"].isoformat(), c["to"].isoformat()) for c in found or [] if c["id"] in rel.trips_owned]
    spoken += [tuple(v) for k, v in (kept or {}).items() if k in rel.trips_owned]
    owned = owned_spans(rel, circles_dir, list(spans or []) + spoken)
    trips += found_trips(rel, found or [], owned, ivs, tz, cals, events, ch, labels)
    full_block = blocking_days(tab)                                  # a run may have started before today
    tab_model = smooth(table([Interval(i.a, i.b, False, True, i.all_day) for i in ivs if i.model],
                             ext, tz, segs))
    auto_block = {d for d in days if any(b for b, _ in tab_model[d])}
    auto_block |= {t["from"] + dt.timedelta(days=i) for t in trips if t.get("detected") is not None
                   for i in range((t["to"] - t["from"]).days + 1)}       # a found trip: only in drafts he approves
    country = P.zone_country(getattr(tz, "key", None))
    kept_until = int(dt.datetime(today.year, today.month, today.day, tzinfo=tz).timestamp() * 1000) + KEPT_MS
    yesterday = today - dt.timedelta(days=1) if now < kept_until else None
    out = {"people": {}, "tz": tz, "today": today, "last": last, "unclassified": unclassified, "segs": segs,
           "spans": owned,
           "kept": {"date": yesterday.isoformat(), "until": kept_until} if yesterday else None}
    for person, pol in people(rel).items():
        where = {id(t): trip_where(t, person, pol, rel, today) for t in trips}
        my_trips = [t for t in trips if where[id(t)] != "none"]
        travel = {t["from"] + dt.timedelta(days=i) for t in my_trips for i in range((t["to"] - t["from"]).days + 1)}
        withheld = {t["from"] + dt.timedelta(days=i) for t in trips if t not in my_trips
                    for i in range((t["to"] - t["from"]).days + 1)}
        block = (full_block & set(days)) | (withheld & set(days))
        rows = []
        for d in ([yesterday] if yesterday else []) + days:
            rows.append(_day_obj(person, d, tab[d], pol, d in travel, d in withheld, tz, segs, country))
        trip_objs = [_trip_obj(person, t, where[id(t)]) for t in my_trips if t["to"] >= today and t["from"] <= last]
        out["people"][person] = {"days": rows, "trips": trip_objs, "block": block, "pol": pol,
                                 "auto_block": auto_block, "away": {d.isoformat() for d in travel | withheld},
                                 "country": country if R.rank("whereabouts", pol["where"]) > 0 else None}
    signed = {o["trip"] for p in out["people"].values() for o in p["trips"]}
    out["found"] = [{"id": t["detected"], "from": t["from"].isoformat(), "to": t["to"].isoformat(),
                     "country": t["country"], "city": t["city"], "held": t["detected"] not in signed,
                     "sources": t["sources"]}
                    for t in trips if t.get("detected") is not None and t["to"] >= today]
    return out


def _day_obj(person, d, row, pol, travel, withheld, tz, segs, country=None) -> dict:
    precision = pol["day"]
    if R.rank("availability", precision) == 0:
        precision = "free_busy_day"          # trips only: the day table still bounds what plans may say
    travel_ok = travel and R.rank("availability", precision) >= R.rank("availability", "free_busy_travel_day")
    if travel or withheld:
        states = ["travel" if travel_ok else "busy"] * 3
    else:
        states = ["busy" if b else "free" for b, _ in row]
    state = "travel" if travel_ok else ("busy" if sum(s != "free" for s in states) >= 2 else "free")
    seg_on = precision == "segments"
    times = local = None
    if seg_on and pol["hours"]:                # one circle tells both the segments and where he is (S.hours_allowed)
        bounds = seg_bounds(d, tz, segs)
        times = {s: [a, b] for s, (a, b) in zip(R.SEGMENTS, bounds)}
        local = {s: [_hm(a), _hm(b)] for s, (a, b) in zip(R.SEGMENTS, segs[d.weekday()])}
    # where these days lie (PROTOCOL.md §9): never finer than the country, never on a day he is away, never where his
    # country has more than one clock that day
    place = {"country": country} if country and R.rank("whereabouts", pol["where"]) > 0 and not (travel or withheld) \
        and HD.one_clock(country, d) else None
    return {"v": 1, "k": "day", "id": f"d:{person}:{d.isoformat()}", "person": person, "precision": precision,
            "date": d.isoformat(), "state": state, "segs": dict(zip(R.SEGMENTS, states)) if seg_on else None,
            "times": times, "local": local, "place": place}


def _hm(h: float) -> str:
    m = int(round(h * 60))
    return f"{m // 60:02d}:{m % 60:02d}"


def _trip_obj(person, t, where: str) -> dict:
    found = {"detected": t["detected"], "contours": t["contours"]} if t.get("detected") is not None else {}
    return {"v": 1, "k": "trip", "id": f"t:{person}:{t['trip']}", "person": person, "precision": where,
            "trip": t["trip"], "from": t["from"].isoformat(), "to": t["to"].isoformat(), "country": t["country"],
            "city": t["city"] if where == "city" else None, "record": t["record"], "sources": t["sources"],
            **found}


def flag_requests(circles_dir: str) -> list[tuple[str, str, str]]:
    d = os.path.join(circles_dir, "check-in", "flags")
    out = []
    for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        m = re.fullmatch(r"([A-Za-z0-9_.:-]{1,80})_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})", n)
        if m and m.group(2) <= m.group(3):
            out.append(m.groups())
    return out


def hisdays_requests(circles_dir: str) -> list[tuple[str, str]]:
    """desk-core's requests for a his-days statement, `check-in/hisdays/<ask>.json`: (ask id, path)."""
    d = os.path.join(circles_dir, "check-in", "hisdays")
    return [(n[:-5], os.path.join(d, n)) for n in sorted(os.listdir(d)) if os.path.isdir(d) and n.endswith(".json")
            and _SAFE.match(n[:-5])] if os.path.isdir(d) else []


def his_statement(req: dict, ask: str, rel: S.ReleaseState, out: dict, now: int) -> dict:
    """The his-days statement for one request {person, ask, asked_at, reading: {parse}} (PROTOCOL.md §9). Everything
    it states about the question comes from the proxy-signed reading, which it verifies itself: the hash of the ask,
    the asker's zone, the time it was signed and the asked dates. desk-core gives only which question and person;
    a reading of the update's eve names no time, and desk-core's then counts only within A1's 5 minutes (the senders
    compare it with the one desk-gate received). A reading the owner substituted gets none in this version."""
    S._need(isinstance(req, dict) and req.get("ask") == ask and isinstance(req.get("reading"), dict), "malformed")
    person = req.get("person")
    p = out["people"].get(person)
    S._need(p is not None, "not_a_person")
    signed = req["reading"].get("parse")
    obj = S._signed(signed, "parse", rel, "desk-llm-proxy")
    S._need(obj.get("k") == "parse", "wrong_parse")
    asked_at = obj["asked_at"] if "asked_at" in obj else req.get("asked_at")
    S._need(S.read_for(obj, asked_at), "wrong_parse")
    asker_tz = P.zone(obj.get("ask_tz"))
    S._need(asker_tz is not None, "zone")
    parse = S.check_parse(obj.get("parse"))
    parts = []
    for n, a in enumerate(parse["asks"]):
        if not S.day_bound(a["intent"]):
            continue
        if a["intent"] == "meeting_request" and a.get("slot") is not None:
            kind, asked = "meeting", a["slot"]
        elif a.get("range") is not None:
            kind, asked = ("day" if a["range"]["from"] == a["range"]["to"] else "range"), a["range"]
        else:
            parts.append({"n": n, "dates": [], "cut": {}, "dropped": [], "name_place": False, "whole": False,
                          "reason": "no_range"})
            continue
        parts.append(HD.entry(n, kind, asked, asker_tz, out["tz"], out["segs"], now,
                              HD.may_name(p["country"], kind, asked, asker_tz, out["tz"]), p["away"]))
    return {"v": 1, "k": "hisdays", "id": f"h:{person}:{ask}", "ask": ask, "ask_sha256": obj["ask_sha256"],
            "asked_at": asked_at, "asker_tz": obj["ask_tz"], "reading": {"kind": "proxy", "sha256": P.dhash(obj)},
            "person": person, "parts": parts, "at": now}


def run(circles_dir: str, now: int | None = None, cal_dir: str | None = None, labels_dir: str | None = None,
        state_dir: str | None = None) -> dict:
    """One run, under `day-signer/.lock`: verify, compute, sign, write. Returns counts (no names, no dates)."""
    state_dir = state_dir or os.path.join(circles_dir, "day-signer")
    with _locked(state_dir):
        return _run(circles_dir, now, cal_dir, labels_dir, state_dir)


def _run(circles_dir: str, now: int | None, cal_dir: str | None, labels_dir: str | None, state_dir: str) -> dict:
    import desk_digest as DG
    now = now or RD.now_ms()
    cal_dir = cal_dir or os.path.join(circles_dir, "calendar")
    labels_dir = labels_dir or os.path.join(circles_dir, "labels")
    priv = compkey.load_or_make(circles_dir, NAME)
    st = RD.open_logs(circles_dir, NAME, now)
    if st.components.get(NAME) != P.pub_of(priv):
        raise RD.NotReady("the day signer's key is not enrolled")
    cals, events, meta = load_calendar(cal_dir, now)
    found, kept = load_found(circles_dir, now), _load_found_dates(state_dir)
    out = compute(st, circles_dir, cals, events, load_labels(labels_dir), now, meta.get("until"),
                  meta.get("covers_to"), found, _load_spans(state_dir), kept)
    _remember_spans(state_dir, out["spans"])
    _remember_found_dates(state_dir, kept, found, out["today"])
    out["unclassified"] = out["unclassified"] or meta["incomplete"]          # flags every range, and nothing is automatic
    seq = RD.Counter(os.path.join(state_dir, "export_seq.json")).next()
    not_after = min(now + NOT_AFTER_MS, midnight_after(now, out["tz"]))   # "today" never outlives the day
    fresh = {"export_seq": seq, "heads": dict(st.heads), "not_after": not_after}
    days_dir = os.path.join(circles_dir, "days")
    keep: set = set()

    def put(rel_path: str, kind: str, obj: dict) -> None:
        path = os.path.join(days_dir, rel_path)
        RD.write_json(path, compkey.sign_obj(priv, NAME, kind, {**obj, **fresh}))
        keep.add(path)

    for person, p in out["people"].items():
        for o in p["days"]:
            put(os.path.join(person, f"{o['date']}.json"), "row", o)
        for o in p["trips"]:
            put(os.path.join(person, "trips", f"{o['trip']}.json"), "row", o)
        put(os.path.join(person, "manifest.json"), "manifest", {
            "v": 1, "k": "manifest", "person": person, "from": out["today"].isoformat(),
            "to": out["last"].isoformat(), "trips": [o["id"] for o in p["trips"]],
            "quotes": [], "quote_stats": {}, "kept": out["kept"]})
    # every found trip this run read and did not drop, signed for someone or held (its days busy for everyone): what
    # Settings lists with "Not right?" (core_release.found_trips), so a trip that blanks his days is never invisible
    put("found.json", "found", {"v": 1, "k": "found", "trips": out["found"]})
    statements, told = 0, set()
    rel = S.release_state(st)
    for name, path in hisdays_requests(circles_dir):
        try:
            with open(path, encoding="utf-8") as f:
                req = json.load(f)
            obj = his_statement(req, name, rel, out, now)
        except (FileNotFoundError, S.Refusal, ValueError, KeyError, TypeError, AttributeError, ArithmeticError,
                CH.ChainError):            # one request never costs the run (dates at the calendar's end are refused
            continue                       # in check_parse already); P.ProtoError is a ValueError: no statement
        put(os.path.join("hisdays", f"{obj['person']}_{name}.json"), "hisdays", obj)
        statements += 1
        dates = sorted(d for e in obj["parts"] if e["reason"] is None for d in e["dates"])
        if dates:                          # the flag desk-core asks for next, for the days its card will tell: in
            told.add((obj["person"], dates[0], dates[-1]))      # this run, so a new question costs one run, not two
    flags = 0
    for person, a, b in sorted(set(flag_requests(circles_dir)) | told):
        p = out["people"].get(person)
        if p is None:
            continue
        lo, hi = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
        flag = out["unclassified"] or any(lo <= d <= hi for d in p["block"])
        auto = not flag and not any(lo <= d <= hi for d in p["auto_block"])
        put(os.path.join("flags", f"{person}_{a}_{b}.json"), "flags",
            {"v": 1, "k": "flags", "person": person, "from": a, "to": b, "flag": bool(flag), "auto": auto})
        flags += 1
    RD.prune(days_dir, keep | {os.path.join(days_dir, "head.json")} | _files(os.path.join(days_dir, "auto")))
    publish_head(circles_dir, compkey.sign_obj(priv, NAME, "head", {
        "v": 1, "k": "head", "signer": NAME, "export_seq": seq, "heads": dict(st.heads), "at": now,
        "not_after": not_after}))
    # it asks him nothing: the calendar and "Seen all" questions an older run left in his digest go
    DG.publish(circles_dir, NAME, "horizon", priv, st, [], state_dir, now)
    RD.sign_mark(circles_dir, NAME, priv, st, now)
    return {"people": len(out["people"]), "flags": flags, "statements": statements, "export_seq": seq}


@contextlib.contextmanager
def _locked(state_dir: str):
    """`day-signer/.lock`, held for a whole run or co-signing pass: the ledger is read and written whole, and a second
    process (a one-shot run beside the service) must wait rather than overwrite it."""
    os.makedirs(state_dir, exist_ok=True)
    fd = os.open(os.path.join(state_dir, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _files(d: str) -> set:
    return {os.path.join(d, n) for n in os.listdir(d)} if os.path.isdir(d) else set()


# ------------------------------------------------------------------------------------------------ automatic answers

class AutoLedger:
    """`day-signer/auto-ledger.json` (PROTOCOL.md §10): what this signer co-signed, its own budgets and replay set,
    so a gate that lies about its ledger cannot stretch automatic answers. `binds`: ask -> {h: hex H(dCBOR(obj)),
    slot_at, person, days, at}. Private to the day signer and backed up with the rest of day-signer/."""

    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, "auto-ledger.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            self.ledger, self.binds = S.Ledger.from_json(json.dumps(raw["ledger"])), dict(raw["binds"])
        except FileNotFoundError:
            self.ledger, self.binds = S.Ledger(), {}

    def save(self) -> None:
        CH.write_atomic(self.path, json.dumps({"ledger": json.loads(self.ledger.to_json()), "binds": self.binds},
                                              sort_keys=True).encode(), mode=0o600)


def bind_hash(obj: dict) -> str:
    return P.H(P.dcbor(obj)).hex()


def auto_requests(circles_dir: str) -> list[tuple[str, str]]:
    d = os.path.join(circles_dir, "check-in", "auto")
    out = []
    for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if n.endswith(".json") and _SAFE.match(n[:-5]):
            out.append((n[:-5], os.path.join(d, n)))
    return out


def cosign(circles_dir: str, now: int | None = None, state_dir: str | None = None) -> dict:
    """One pass over `check-in/auto/`, under `day-signer/.lock`: co-sign each bind that passes `sender.cosign_check`,
    against the chains and this signer's own head as they are now, and drop co-signatures a day past their release
    moment. Returns counts (no asks, no names): {signed, refused: {code: n}, expired}."""
    state_dir = state_dir or os.path.join(circles_dir, "day-signer")
    with _locked(state_dir):
        return _cosign(circles_dir, now or RD.now_ms(), state_dir)


def _refusal_code(e: Exception) -> str:
    if isinstance(e, S.Refusal):
        return e.code
    if isinstance(e, CN.Refused):
        return f"canonical_{e.code}"
    if isinstance(e, R.RenderError):
        return "render"
    return "io" if isinstance(e, OSError) else "malformed"


def _without(led: "AutoLedger", done: dict) -> S.Ledger:
    """The ledger as it was before this bind was counted: a re-sign is checked against the budgets once, not twice."""
    copy = S.Ledger.from_json(led.ledger.to_json())
    spent = {"person": done.get("person"), "days": done.get("days"), "at": done.get("at")}
    if spent in copy.released:
        copy.released.remove(spent)
    return copy


def _cosign(circles_dir: str, now: int, state_dir: str) -> dict:
    priv = compkey.load_or_make(circles_dir, NAME)
    st = RD.open_logs(circles_dir, NAME, now)
    if st.components.get(NAME) != P.pub_of(priv):
        raise RD.NotReady("the day signer's key is not enrolled")
    rel = S.release_state(st)
    out_dir = os.path.join(circles_dir, "days", "auto")
    led = AutoLedger(state_dir)
    signed, refused, changed = 0, {}, False
    try:
        with open(os.path.join(circles_dir, "days", "head.json"), encoding="utf-8") as f:
            head = S._signed(json.load(f), "head", rel, NAME)
    except (FileNotFoundError, ValueError, S.Refusal):
        head = None                                  # nothing signed yet: nothing can be fresh
    for name, path in auto_requests(circles_dir) if head is not None else []:
        target = os.path.join(out_dir, f"{name}.json")
        try:
            try:
                with open(path, encoding="utf-8") as f:
                    entry = json.load(f)
            except FileNotFoundError:
                continue                             # desk-core took it back between the listing and the read
            b = entry.get("bind") if isinstance(entry, dict) else None
            done = led.binds.get(name)
            if done is not None:
                # the same bind read again: counted once, and co-signed again only if its file is gone, within its
                # keep window and after every check again; another bind for the ask is a replay
                S._need(isinstance(b, dict) and isinstance(b.get("obj"), dict) and
                        bind_hash(b["obj"]) == done["h"], "replay")
                if os.path.exists(target) or now > done["slot_at"] + AUTO_KEEP_MS:
                    continue
                obj, _ = S.cosign_check(entry, rel, head, _without(led, done), name, now, resign=True)
                RD.write_json(target, compkey.sign_obj(priv, NAME, "bind", obj))
                continue
            obj, outcome = S.cosign_check(entry, rel, head, led.ledger, name, now)
            led.ledger.record(outcome, now)
            led.binds[name] = {"h": bind_hash(obj), "slot_at": entry["item"]["slot_at"], "person": outcome.person,
                               "days": outcome.released_days, "at": now}
            led.save()                               # the budget is spent before the co-signature exists
            RD.write_json(target, compkey.sign_obj(priv, NAME, "bind", obj))
            signed += 1
        except (S.Refusal, CN.Refused, R.RenderError, OSError, IndexError, CH.ChainError, ValueError, KeyError,
                TypeError, AttributeError, RecursionError) as e:   # P.ProtoError is a ValueError; one entry, not the pass
            code = _refusal_code(e)
            refused[code] = refused.get(code, 0) + 1
    expired = 0
    for path in sorted(_files(out_dir)):
        n = os.path.basename(path)[:-5] if path.endswith(".json") else None
        done = led.binds.get(n) if n else None
        if done is None or now > done["slot_at"] + AUTO_KEEP_MS:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            expired += 1
    for n in [n for n, v in led.binds.items() if now > v["slot_at"] + LEDGER_KEEP_MS]:
        del led.binds[n]
        changed = True
    if changed:
        led.save()
    return {"signed": signed, "refused": refused, "expired": expired}


# ------------------------------------------------------------------------------------------------ the service

def _watch_key(circles_dir: str, cal_dir: str | None = None) -> tuple:
    """What a change in `log/` or `calendar/`, or a new request of desk-core's for a flag or his-days statement (a
    question is waiting for it), changes: each file's name, size and mtime."""
    key = []
    for d in (os.path.join(circles_dir, "log"), cal_dir or os.path.join(circles_dir, "calendar"),
              os.path.join(circles_dir, "check-in", "flags")):
        key += _stats(d)
    key += _stats(os.path.join(circles_dir, "check-in", "hisdays"))
    return tuple(sorted(key))


def _stats(d: str) -> list:
    out = []
    for root, _dirs, files in os.walk(d):
        for n in files:
            try:
                s = os.stat(os.path.join(root, n))
            except FileNotFoundError:
                continue
            out.append((root, n, s.st_size, s.st_mtime_ns))
    return out


def beat(heartbeat: str | None) -> None:
    if heartbeat:
        with open(heartbeat, "w", encoding="ascii") as f:
            f.write(str(int(time.time())))


def heartbeat_ok(heartbeat: str, now_s: float | None = None) -> bool:
    try:
        age = (time.time() if now_s is None else now_s) - os.stat(heartbeat).st_mtime
    except FileNotFoundError:
        return False
    return age < HEARTBEAT_MAX_S


def serve(circles_dir: str, heartbeat: str | None = None, stop=None, sleep=time.sleep, clock=time.monotonic,
          poll_s: float = POLL_S, recompute_s: float = RECOMPUTE_S) -> None:
    """The day signer as a service: co-sign automatic answers every `poll_s`, and sign rows, flags and the head
    every `recompute_s` or at once when `log/` or `calendar/` changed or desk-core asks for a flag. A set-up dated a moment ahead of this clock is
    tried again at every poll: nothing changes when its time comes. `stop()` ends it (SIGTERM in main)."""
    stop = stop or (lambda: False)
    last_full, last_key, early = None, None, False
    while not stop():
        key = _watch_key(circles_dir)
        if last_full is None or clock() - last_full >= recompute_s or key != last_key or early:
            was, early = early, False
            try:
                r = run(circles_dir)
                print(f"day-signer: {r['people']} people, {r['flags']} flag statements, run {r['export_seq']}",
                      flush=True)
            except RD.TooEarly as e:
                early = True
                if not was:
                    print(f"day-signer: nothing signed: {e}", flush=True)
            except RD.NotReady as e:
                print(f"day-signer: nothing signed: {e}", flush=True)
            last_full, last_key = clock(), key
            if early:
                beat(heartbeat)
                sleep(poll_s)
                continue                             # and nothing to co-sign before the first look
        try:
            r = cosign(circles_dir)
            if r["signed"] or r["refused"] or r["expired"]:
                print(f"day-signer: co-signed {r['signed']}, refused {r['refused']}, expired {r['expired']}",
                      flush=True)
        except RD.NotReady as e:
            print(f"day-signer: nothing co-signed: {e}", flush=True)
        beat(heartbeat)
        sleep(poll_s)


def publish_head(circles_dir: str, head: dict) -> None:
    """One signed head, the same bytes in two places: `days/head.json` first, then `days-head/head.json`, each
    written atomically. desk-gate mounts only `days-head/` (it never sees the rows' directory), so a head written to
    `days/` alone would leave every answer refused with `no_head`."""
    raw = json.dumps(head, sort_keys=True, separators=(",", ":")).encode()
    for sub in ("days", "days-head"):
        CH.write_atomic(os.path.join(circles_dir, sub, "head.json"), raw)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="daysign", description="The day signer: sign the day table, trips and flags.")
    ap.add_argument("--circles", default=os.environ.get("CIRCLES_DIR", "/circles"))
    ap.add_argument("--serve", action="store_true", help="keep running: co-sign, recompute, beat")
    ap.add_argument("--heartbeat", help="the file --serve touches on every pass")
    ap.add_argument("--check", metavar="HEARTBEAT", help="exit 0 while HEARTBEAT is younger than 120 seconds")
    a = ap.parse_args(argv)
    if a.check:
        return 0 if heartbeat_ok(a.check) else 1
    if a.serve:
        stopping = []
        signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
        serve(a.circles, a.heartbeat, stop=lambda: bool(stopping))
        return 0
    try:
        r = run(a.circles)                            # only --serve co-signs
    except RD.NotReady as e:
        print(f"day-signer: nothing signed: {e}")
        return 0
    print(f"day-signer: {r['people']} people, {r['flags']} flag statements, run {r['export_seq']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
