# SPDX-License-Identifier: AGPL-3.0-only
"""Which of HIS days a question is about (docs/CIRCLES.md §6.3, the his-days statement of frontdesk/PROTOCOL.md): the
asked time is a stretch of real time, from the asker's dates in the asker's zone; what of it lies in his parts of the
day, by his home zone, decides the dates an answer tells, what is left of them, whether it must say whose days they
are, or why there is no answer. The day signer computes it (it alone knows his zone); desk-core drafts from it and the
senders render exactly its dates. Pure: no files, no clock."""
import datetime as dt
from zoneinfo import ZoneInfo

SEGMENTS = ("morning", "afternoon", "evening")


def local_ms(day: dt.date, hour: float, tz: ZoneInfo) -> int:
    """The moment `hour` (hours after midnight, may be 24) of `day` in `tz`. An hour that comes twice is the first;
    one the clock jumps over is as far after the jump (02:30 on the spring day is 03:30)."""
    m = int(round(hour * 60))
    t = dt.datetime.combine(day, dt.time()) + dt.timedelta(minutes=m)
    return int(t.replace(tzinfo=tz, fold=0).timestamp() * 1000)


def slot_ms(start: str, minutes: int, tz: ZoneInfo) -> tuple[int, int]:
    """A meeting's local start ("YYYY-MM-DDTHH:MM") in the asker's zone and its length: [start, end) in ms."""
    t = dt.datetime.fromisoformat(start)
    a = local_ms(t.date(), t.hour + t.minute / 60, tz)
    return a, a + minutes * 60_000


def day_ms(first: dt.date, last: dt.date, tz: ZoneInfo) -> tuple[int, int]:
    """Whole dates `first` to `last` in `tz`: [their first midnight, the midnight after the last)."""
    return local_ms(first, 0, tz), local_ms(last + dt.timedelta(days=1), 0, tz)


def hours_on(hours, d: dt.date) -> dict:
    """His morning, afternoon and evening on `d`: `hours` is {part: [from, to]} in hours, the same every day, or
    {weekday (0 = Monday): [[from, to] x 3]}, as the day signer reads them from home.set."""
    if "morning" in hours:
        return hours
    return dict(zip(SEGMENTS, hours[d.weekday()]))


def his_parts(a: int, b: int, tz: ZoneInfo, hours: dict) -> list[tuple[str, str, int, int]]:
    """Every part of his day that meets [a, b): (date, part, start, end), in time order (`hours`: hours_on)."""
    d = dt.datetime.fromtimestamp(a / 1000, tz).date() - dt.timedelta(days=1)
    last = dt.datetime.fromtimestamp(b / 1000, tz).date() + dt.timedelta(days=1)
    out = []
    while d <= last:
        for s in SEGMENTS:
            x, y = (local_ms(d, h, tz) for h in hours_on(hours, d)[s])
            if x < b and a < y:
                out.append((d.isoformat(), s, x, y))
        d += dt.timedelta(days=1)
    return out


def _dates(first: str, last: str) -> list[str]:
    a, b = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
    return [(a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def part(kind: str, asked: dict, asker_tz: ZoneInfo, home_tz: ZoneInfo, hours: dict, now: int, place: bool,
         away: set) -> dict:
    """One part of a question, as of `now`.

    - kind: "day" or "range" (whole days; asked = {from, to}, the asker's dates), "part" (what is left of the asker's
      days now, asked = {from, to}; or hours of a day, asked = {start, minutes}, the asker's local start: what of
      them lies in his parts) or "meeting" (asked = {start, minutes}: all of it in his parts, or none).
    - place: whether this answer may say whose days they are ("in Germany"): the circle may know his country, his
      country has one clock, and the day signer knows it. away: his dates with a told or hidden trip.

    Returns {dates, parts: [(date, part)], name_place, reason}: reason None when there is a draft, else "past",
    "night", "two_days", "other_day" or "away"; dates and parts are then empty."""
    meeting, hours_asked = kind == "meeting", "start" in asked
    if hours_asked:
        a, b = slot_ms(asked["start"], asked["minutes"], asker_tz)
        days = [dt.datetime.fromtimestamp(a / 1000, asker_tz).date().isoformat()]
    else:
        days = _dates(asked["from"], asked["to"])
        a, b = day_ms(dt.date.fromisoformat(days[0]), dt.date.fromisoformat(days[-1]), asker_tz)
    a = max(a, now)

    def no(reason):
        return {"dates": [], "parts": [], "name_place": False, "reason": reason}
    if a >= b:
        return no("past")
    met = his_parts(a, b, home_tz, hours)
    if not met:
        return no("night")
    if meeting:
        covered = sum(min(y, b) - max(x, a) for _, _, x, y in met)
        if covered < b - a:                                  # any of a meeting at night: none of it
            return no("night")
    dates = sorted({d for d, _, _, _ in met})
    others = [d for d in dates if d not in days]
    if not others:
        return {"dates": dates, "parts": [(d, s) for d, s, _, _ in met], "name_place": False, "reason": None}
    if hours_asked:                                # his own date and hours, beside the asker's: no naming needed
        if not place:
            return no("other_day" if len(dates) == 1 else "two_days")
        return {"dates": dates, "parts": [(d, s) for d, s, _, _ in met], "name_place": False, "reason": None}
    # his days with the asked dates, told as his ("in Germany"): the edges that are not asked are left out
    mine = [d for d in days if d in dates or _his_day_left(d, home_tz, hours, now)]
    if not place:
        return no("other_day" if len(dates) == 1 else "two_days")
    if not mine:
        return no("other_day" if len(dates) == 1 else "two_days")
    if any(d in away for d in mine):
        return no("away")
    # his whole dates with the asked dates (decision 6), what is left of them now
    parts = [(d, s) for d in mine for s in SEGMENTS
             if local_ms(dt.date.fromisoformat(d), hours_on(hours, dt.date.fromisoformat(d))[s][1], home_tz) > now]
    return {"dates": mine, "parts": parts, "name_place": True, "reason": None}


def _his_day_left(d: str, tz: ZoneInfo, hours: dict, now: int) -> bool:
    day = dt.date.fromisoformat(d)
    return local_ms(day, hours_on(hours, day)["evening"][1], tz) > now


def entry(n: int, kind: str, asked: dict, asker_tz: ZoneInfo, home_tz: ZoneInfo, hours: dict, now: int,
          place: bool, away: set) -> dict:
    """The his-days statement's entry for part `n` (PROTOCOL.md §9): `part` in the statement's form. `cut` gives the
    first and last of his parts told on each date not told whole (none for a meeting, whose answer is its slot);
    `dropped`, his dates the asked stretch touches that the answer leaves out; `whole`, one asked day or slot that is
    told on two of his dates."""
    got = part(kind, asked, asker_tz, home_tz, hours, now, place, away)
    out = {"n": n, "dates": got["dates"], "cut": {}, "dropped": [], "name_place": got["name_place"],
           "whole": False, "reason": got["reason"]}
    if got["reason"] is not None:
        return out
    for d in got["dates"]:
        segs = [s for x, s in got["parts"] if x == d]
        if kind != "meeting" and segs != list(SEGMENTS):
            out["cut"][d] = [segs[0], segs[-1]]
    a, b = _stretch(kind, asked, asker_tz)
    a = max(a, now)
    first = dt.datetime.fromtimestamp(a / 1000, home_tz).date()
    last = dt.datetime.fromtimestamp((b - 1) / 1000, home_tz).date()
    touched = [(first + dt.timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    out["dropped"] = [d for d in touched if d not in got["dates"] and (d < got["dates"][0] or d > got["dates"][-1])]
    asked_days = 1 if "start" in asked else len(_dates(asked["from"], asked["to"]))
    out["whole"] = asked_days == 1 and len(got["dates"]) > 1
    return out


def _stretch(kind: str, asked: dict, asker_tz: ZoneInfo) -> tuple[int, int]:
    if "start" in asked:
        return slot_ms(asked["start"], asked["minutes"], asker_tz)
    return day_ms(dt.date.fromisoformat(asked["from"]), dt.date.fromisoformat(asked["to"]), asker_tz)


def may_name(country: str | None, kind: str, asked: dict, asker_tz: ZoneInfo, home_tz: ZoneInfo) -> bool:
    """Whether an answer about this part may say whose days they are: the circle may know his country (`country`
    is None otherwise) and it has one clock on every date of his the asked stretch touches, as the day rows' `place`
    says."""
    if country is None:
        return False
    a, b = _stretch(kind, asked, asker_tz)
    first = dt.datetime.fromtimestamp(a / 1000, home_tz).date()
    last = dt.datetime.fromtimestamp((b - 1) / 1000, home_tz).date()
    return all(one_clock(country, first + dt.timedelta(days=i)) for i in range((last - first).days + 1))


def one_clock(country: str, day: dt.date) -> bool:
    """Whether every zone of `country` in zone.tab shows the same time all through `day` (compared by UTC offset at
    each hour, not by name): naming the country beside his hours then tells no more than the country."""
    import proto as P
    tab, _ = P._zone_tab()
    zones = [ZoneInfo(z) for z, c in tab.items() if c == country]
    if not zones:
        return False
    base = dt.datetime.combine(day, dt.time(), dt.timezone.utc) - dt.timedelta(hours=14)
    for h in range(0, 24 + 28):
        t = base + dt.timedelta(hours=h)
        if len({t.astimezone(z).utcoffset() for z in zones}) > 1:
            return False
    return True
