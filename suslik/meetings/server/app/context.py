# SPDX-License-Identifier: AGPL-3.0-only
"""Where the owner was at a given moment, from the Google Timeline export in the vault.

Data: Maps/Timeline/data/<year>.json -> {"days": {"YYYY-MM-DD": {visits, activities, paths, photos}}}
(visits carry place name/address, lat/lng and UTC or offset start/end). Used to
* name the place of a meeting ("Central Station, Moscow"),
* find the time zone of a recording whose only clock is UTC (embedded creation_time).
"""

from __future__ import annotations

import json
import re
import logging
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("suslik.meetings.context")

NEAR = timedelta(minutes=45)   # a path point / visit edge this close still says where we were


@dataclass
class Place:
    lat: float
    lng: float
    name: str | None = None
    address: str | None = None
    kind: str = "visit"          # visit | path | photo

    @property
    def label(self) -> str:
        return ", ".join(x for x in (self.name, self.address) if x) or f"{self.lat:.4f}, {self.lng:.4f}"


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else None  # naive times (photos) carry no zone: unusable for UTC lookups


class Timeline:
    def __init__(self, data_dir: Path | None):
        self.dir = data_dir
        self._years: dict[int, dict] = {}
        self._lock = threading.Lock()

    def _days(self, year: int) -> dict:
        with self._lock:
            if year not in self._years:
                p = self.dir / f"{year}.json" if self.dir else None
                try:
                    self._years[year] = json.loads(p.read_text()).get("days", {}) if p and p.exists() else {}
                except (OSError, ValueError):
                    log.warning("unreadable timeline file %s", p)
                    self._years[year] = {}
            return self._years[year]

    def _day(self, d) -> dict:
        return self._days(d.year).get(d.isoformat(), {})

    def place_at(self, when_utc: datetime) -> Place | None:
        """Best guess of where the owner was at this instant."""
        when_utc = when_utc.astimezone(timezone.utc)
        days = [self._day((when_utc + timedelta(days=k)).date()) for k in (0, -1, 1)]
        best: tuple[timedelta, Place] | None = None
        for day in days:
            for v in day.get("visits", []):
                start, end = _ts(v.get("start")), _ts(v.get("end"))
                if not start or not end or v.get("lat") is None:
                    continue
                gap = timedelta(0) if start <= when_utc <= end else min(abs(when_utc - start), abs(when_utc - end))
                if gap <= NEAR and (best is None or gap < best[0]):
                    best = (gap, Place(v["lat"], v["lng"], v.get("name"), v.get("address"), "visit"))
        if best and best[0] == timedelta(0):
            return best[1]
        for day in days:
            tracks = [p.get("path", []) for p in day.get("paths", [])] + [a.get("path", []) for a in day.get("activities", [])]
            for track in tracks:
                for pt in track:
                    if len(pt) < 3:
                        continue
                    t = _ts(pt[2])
                    if t is None:
                        continue
                    gap = abs(when_utc - t)
                    if gap <= NEAR and (best is None or gap < best[0]):
                        best = (gap, Place(pt[0], pt[1], None, None, "path"))
        return best[1] if best else None

    def day_place(self, d) -> Place | None:
        """Any located point of that calendar day (for its time zone when the exact time is unknown)."""
        day = self._day(d)
        for v in day.get("visits", []):
            if v.get("lat") is not None:
                return Place(v["lat"], v["lng"], v.get("name"), v.get("address"))
        for p in day.get("photos", []):
            if p.get("lat") is not None:
                return Place(p["lat"], p["lng"], kind="photo")
        return None


_tf = None


def tz_of(place: Place | None) -> str | None:
    global _tf
    if place is None:
        return None
    if _tf is None:
        from timezonefinder import TimezoneFinder  # ~40 MB of polygons: load on first use

        _tf = TimezoneFinder()
    return _tf.timezone_at(lat=place.lat, lng=place.lng)


class Geocoder:
    """Names for unnamed Timeline places via OpenStreetMap Nominatim (cached on disk, 1 request/s)."""

    def __init__(self, cache: Path, fetch: Callable[[str], dict] | None = None):
        self.cache_path = cache
        self.cache = json.loads(cache.read_text()) if cache.exists() else {}
        self.fetch = fetch or self._fetch
        self._last = 0.0

    def _fetch(self, url: str) -> dict:
        import time

        wait = 1.1 - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": "suslik-meetings/1 (self-hosted)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    def name(self, place: Place) -> Place:
        if place.name or place.address:
            return place
        key = f"{place.lat:.4f},{place.lng:.4f}"
        if key not in self.cache:
            q = urllib.parse.urlencode({"lat": place.lat, "lon": place.lng, "format": "jsonv2", "zoom": 18,
                                        "accept-language": "en,ru"})
            try:
                data = self.fetch(f"https://nominatim.openstreetmap.org/reverse?{q}")
            except Exception as exc:  # noqa: BLE001 - naming is cosmetic
                log.warning("reverse geocoding failed: %s", exc)
                return place
            a = data.get("address", {})
            city = a.get("city") or a.get("town") or a.get("village") or a.get("municipality")
            self.cache[key] = {"name": data.get("name") or a.get("road"),
                               "address": ", ".join(x for x in (a.get("road"), a.get("house_number"), city, a.get("country")) if x)}
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False))
        hit = self.cache[key]
        return Place(place.lat, place.lng, hit.get("name"), hit.get("address"), place.kind)


# --------------------------------------------------------------------------- calendar + people


def _pretty_email(email: str) -> str:
    """'tomas.becker@x.io' -> 'Tomas Becker' (last resort when no name is known)."""
    local = email.split("@")[0]
    parts = [p for p in re.split(r"[._\-+]+", local) if p and not p.isdigit()]
    return " ".join(p.capitalize() for p in parts) or email


class Contacts:
    """Google Contacts export (the bot's data/contacts.json): names by email + nicknames."""

    def __init__(self, path: Path | None):
        self.path = path
        self._mtime = None
        self.by_email: dict[str, str] = {}
        self.people: list[dict] = []

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        m = self.path.stat().st_mtime
        if m != self._mtime:
            data = json.loads(self.path.read_text())
            self.by_email = {k.lower(): v for k, v in data.get("by_email", {}).items()}
            self.people = data.get("people", [])
            self._mtime = m

    def name_for(self, email: str) -> str | None:
        self._load()
        return self.by_email.get(email.lower())


class Calendar:
    """Calendar export (the bot's data/calendar-events.jsonl, hourly, past events only)."""

    MIN_OVERLAP = 0.3   # an event must cover this share of the meeting (or 10 minutes) to count
    MAX_EVENT_HOURS = 8  # longer "events" are listings (a week-long pop-up, a conference), not meetings

    def __init__(self, path: Path | None, contacts: Contacts | None = None, owner_emails: tuple[str, ...] = ()):
        self.path = path
        self.contacts = contacts
        self.owner_emails = {e.lower() for e in owner_emails}
        self._mtime = None
        self._events: list[tuple[datetime, datetime, dict]] = []

    @property
    def mtime(self) -> float | None:
        return self.path.stat().st_mtime if self.path and self.path.exists() else None

    def _load(self) -> None:
        m = self.mtime
        if m is None or m == self._mtime:
            return
        events = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("all_day"):
                    continue
                s, e = _ts(r.get("start")), _ts(r.get("end"))
                if s and e and e > s:
                    events.append((s.astimezone(timezone.utc), e.astimezone(timezone.utc), r))
                    if r.get("self_email"):
                        self.owner_emails.add(r["self_email"].lower())
        events.sort(key=lambda x: x[0])
        self._events, self._mtime = events, m

    def event_for(self, start_utc: datetime, end_utc: datetime) -> dict | None:
        """The calendar event this meeting most likely is (largest overlap; with attendees preferred)."""
        self._load()
        length = max((end_utc - start_utc).total_seconds(), 60.0)
        best = None
        solo_fits: list[float] = []  # how tightly each qualifying no-one-else event fits (RSVPs, blocks)
        for s, e, r in self._events:
            if s >= end_utc:
                break
            overlap = (min(e, end_utc) - max(s, start_utc)).total_seconds()
            if overlap <= 0:
                continue
            if overlap / length < self.MIN_OVERLAP and overlap < 600:
                continue
            span = (e - s).total_seconds()
            if span > self.MAX_EVENT_HOURS * 3600:
                continue
            others = any(x.lower() not in self.owner_emails for x in r.get("attendees", []))
            # an event with other people beats a solo block ("Focus time"); then the tightest fit
            rank = (others, overlap / max(span, length))
            if not others:
                solo_fits.append(rank[1])
            if best is None or rank > best[0]:
                best = (rank, s, e, r)
        if best is None:
            return None
        if not best[0][0] and len(solo_fits) > 1 and sorted(solo_fits)[-2] >= 0.5 * best[0][1]:
            return None  # several comparable RSVPs/blocks and no one else invited: can't tell which it was
        _, s, e, r = best
        return {"title": r.get("summary", ""), "start": s.isoformat(), "end": e.isoformat(),
                "location": r.get("location", ""), "account": r.get("account", ""), "id": r.get("id"),
                "attendees": self.attendees(r)}

    def events_near(self, start_utc: datetime, end_utc: datetime, hours: float = 3.0, limit: int = 6) -> list[dict]:
        """Calendar events around a meeting (same rules for listings), nearest first - for 'what was on'."""
        self._load()
        lo, hi = start_utc - timedelta(hours=hours), end_utc + timedelta(hours=hours)
        out = []
        for s, e, r in self._events:
            if s >= hi:
                break
            if e <= lo or (e - s).total_seconds() > self.MAX_EVENT_HOURS * 3600:
                continue
            gap = 0.0 if (s < end_utc and e > start_utc) else min(abs((s - end_utc).total_seconds()),
                                                                   abs((start_utc - e).total_seconds()))
            out.append((gap, {"title": r.get("summary", ""), "start": s.isoformat(), "end": e.isoformat(),
                              "location": r.get("location", ""), "overlaps": gap == 0.0,
                              "attendees": [a["name"] for a in self.attendees(r)]}))
        out.sort(key=lambda x: x[0])
        return [x[1] for x in out[:limit]]

    def events_with(self, emails, limit: int = 20) -> list[dict]:
        """Events any of these addresses was invited to, newest first (times as the calendar wrote them)."""
        self._load()
        want = {e.lower() for e in emails if e} - self.owner_emails
        out = []
        if not want:
            return out
        for s, e, r in reversed(self._events):
            if want & {x.lower() for x in r.get("attendees", [])}:
                start, end = _ts(r.get("start")) or s, _ts(r.get("end")) or e
                out.append({"title": r.get("summary", ""), "start": start.isoformat(), "end": end.isoformat(),
                            "location": r.get("location", ""), "id": r.get("id"),
                            "attendees": [a["name"] for a in self.attendees(r)]})
                if len(out) >= limit:
                    break
        return out

    def attendees(self, r: dict) -> list[dict]:
        names = {k.lower(): v for k, v in (r.get("attendee_names") or {}).items()}
        out = []
        for email in r.get("attendees", []):
            em = email.lower()
            if em in self.owner_emails:
                continue
            name, source = names.get(em), "calendar"
            if not name and self.contacts:
                name, source = self.contacts.name_for(em), "contacts"
            if not name:
                name, source = _pretty_email(em), "email"
            out.append({"name": name, "email": em, "source": source})
        return out


class Upcoming(Calendar):
    """What is on the owner's calendar now: the bot's data/calendar-upcoming.jsonl (the hourly export's
    window from 24 h ago to 7 days ahead, same records as calendar-events.jsonl plus self_response and
    time_zone). For the live meeting assistant: GET /v1/calendar/current."""

    SOON = timedelta(minutes=10)    # an event starting this soon counts as the current one
    AHEAD = timedelta(hours=2)      # "upcoming": events starting within this

    def _view(self, s: datetime, e: datetime, r: dict) -> dict:
        start, end = _ts(r.get("start")) or s, _ts(r.get("end")) or e  # with the offset the calendar wrote
        return {"title": r.get("summary", ""), "start": start.isoformat(), "end": end.isoformat(),
                "location": r.get("location", ""),
                "attendees": [{"name": a["name"], "email": a["email"]} for a in self.attendees(r)]}

    def current(self, at: datetime) -> dict:
        """{"event": the event in progress at `at` (or starting within SOON) | None, "upcoming": [events
        starting within AHEAD, soonest first]}. All-day events, listings longer than MAX_EVENT_HOURS and
        events the owner declined are left out; one event in several calendars counts once. Among several
        candidates: one with other people beats a solo block; then one well under way beats one about to
        start, which beats one about to end; then the one that started last."""
        self._load()
        at = at.astimezone(timezone.utc)
        seen: set[tuple] = set()
        events = []
        for s, e, r in self._events:
            if s > at + self.AHEAD:
                break
            if e <= at or (e - s).total_seconds() > self.MAX_EVENT_HOURS * 3600:
                continue
            if (r.get("self_response") or "").lower() == "declined":
                continue
            key = (r.get("summary", ""), s, e)
            if key not in seen:
                seen.add(key)
                events.append((s, e, r))

        def rank(ev):
            s, e, r = ev
            others = any(x.lower() not in self.owner_emails for x in r.get("attendees", []))
            phase = 1 if s > at else (2 if e - at > self.SOON else 0)  # about to start / under way / about to end
            return others, phase, s

        now = [ev for ev in events if ev[0] <= at + self.SOON]
        best = max(now, key=rank) if now else None
        return {"event": self._view(*best) if best else None,
                "upcoming": [self._view(*ev) for ev in events if ev[0] > at and ev is not best]}


class Roster:
    """People the owner's bot already knows (the bot's graphiti-feeder/roster.json: Telegram names)."""

    def __init__(self, path: Path | None):
        self.path = path
        self._mtime = None
        self.names: list[tuple[str, list[str]]] = []

    def load(self) -> list[tuple[str, list[str]]]:
        if self.path and self.path.exists() and self.path.stat().st_mtime != self._mtime:
            data = json.loads(self.path.read_text())
            self.names = [(v["canonical"], list(v.get("aliases", []))) for v in data.values()
                          if isinstance(v, dict) and not v.get("is_group") and v.get("canonical")]
            self._mtime = self.path.stat().st_mtime
        return self.names
