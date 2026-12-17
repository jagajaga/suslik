# SPDX-License-Identifier: AGPL-3.0-only
"""Work out when (and in which time zone) a meeting happened.

Order of trust:
1. A timestamp in the file name ("Voice_261005_152926"): the phone's local wall-clock start.
2. The creation_time embedded in the audio by the recorder: UTC, written when the recording ends.
   Start = that minus the duration; local time via where the owner was (Google Timeline), else the
   phone's offset when the phone's file date agrees, else MEETING_TZ.
   (Phone file dates can be the day a file was *copied* to a new phone - years off.)
3. The phone's file modification time (also the end of the recording): minus the duration.
4. Now, in MEETING_TZ.

A call recording (`starts`) is simpler: the recorder says when the call started, to the second.

A time in UTC ("…Z") says when, not where: the Mac app sends the start of its call recordings that way, with the local
time in the file name. The zone is then what lies between the two (offset_between), never UTC itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

# 2026-10-05 15.29.26 | 20261005_152926 | Recording_2026-10-05-15-29 | 2026_10_05T15:29
_LONG = re.compile(
    r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[ _T.-]?(\d{2})[-_.:h]?(\d{2})(?:[-_.:m]?(\d{2}))?(?!\d)"
)
# Samsung Voice Recorder: Voice_261005_152926 (YYMMDD_HHMMSS)
_SHORT = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})(?!\d)")
# MP4 creation_time placeholders that mean "unset"
_BOGUS_YEARS = (1904, 1970)
AGREE = timedelta(days=2)  # phone date and embedded date this close: same trip, phone offset applies


def _build(y: int, mo: int, d: int, h: int, mi: int, s: int) -> datetime | None:
    try:
        return datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


def from_filename(name: str) -> datetime | None:
    m = _LONG.search(name)
    if m:
        y, mo, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
        dt = _build(y, mo, d, h, mi, s)
        if dt:
            return dt
    m = _SHORT.search(name)
    if m:
        yy, mo, d, h, mi, s = (int(g) for g in m.groups())
        return _build(2000 + yy, mo, d, h, mi, s)
    return None


def parse_embedded(value: str | None) -> datetime | None:
    """ffprobe's creation_time ("2018-09-11T12:27:49.000000Z") as aware UTC, or None if unset."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.year in _BOGUS_YEARS:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


@dataclass
class When:
    local: datetime            # naive wall-clock start, as the owner lived it
    utc: datetime | None       # aware UTC start, when known
    source: str                # filename | embedded | recorded_at | received
    tz: str | None = None      # IANA zone or "+02:00"-style offset used


def _offset(local: datetime, instant: datetime) -> timedelta | None:
    """The UTC offset (a whole quarter of an hour) at which `instant` reads `local`, up to a minute cut off the name."""
    gap = (local - instant.astimezone(timezone.utc).replace(tzinfo=None)).total_seconds()
    offset = round((gap + 30) / 900) * 900
    return timedelta(seconds=offset) if -62 <= gap - offset <= 2 and abs(offset) <= 14 * 3600 else None


def offset_between(local: datetime, utc: datetime, dur: timedelta, default_tz: str) -> timezone | ZoneInfo | None:
    """The zone in which `local` (a name's wall-clock start, often without seconds) is the instant `utc`, which is when
    the recording ended or when it started. None when no UTC offset there is fits. Where several do (a call of exactly
    an hour), UTC itself, then MEETING_TZ, then the one that takes `utc` as the start."""
    fits = [o for instant in (utc, utc - dur) if (o := _offset(local, instant)) is not None]
    if not fits:
        return None
    if timedelta(0) in fits:
        return timezone.utc
    home = ZoneInfo(default_tz)
    if local.replace(tzinfo=home).utcoffset() in fits:
        return home
    return timezone(fits[0])


def resolve(filename: str, recorded_at: str | None, default_tz: str, *, embedded_end: datetime | None = None,
            duration_s: float = 0.0, tz_at: Callable[[datetime], str | None] | None = None,
            now: datetime | None = None, starts: bool = False) -> When:
    """starts: `recorded_at` is when the recording started (a call recording), not when it ended."""
    dur = timedelta(seconds=duration_s or 0)
    phone = None
    if recorded_at:
        try:
            phone = datetime.fromisoformat(recorded_at)
        except ValueError:
            phone = None
    if phone is not None and phone.tzinfo is None:
        phone = phone.replace(tzinfo=ZoneInfo(default_tz))

    fn = from_filename(filename)
    utc_only = phone is not None and not phone.utcoffset()
    if starts and phone is not None:
        zone = phone.tzinfo
        if utc_only:
            name = tz_at(phone) if tz_at else None
            zone = (offset_between(fn, phone, timedelta(0), default_tz) if fn else None) or ZoneInfo(name or default_tz)
        return When(phone.astimezone(zone).replace(tzinfo=None, microsecond=0), phone.astimezone(timezone.utc),
                    "recorded_at", str(zone))
    if fn:
        zone = None
        if utc_only and (zone := offset_between(fn, phone, dur, default_tz)) is not None:
            if _offset(fn, phone) == fn.replace(tzinfo=zone).utcoffset():  # it is the start, to the second
                start = phone.astimezone(zone)
                return When(start.replace(tzinfo=None, microsecond=0), phone.astimezone(timezone.utc), "filename", str(zone))
        elif phone is not None and abs(phone.replace(tzinfo=None) - dur - fn) <= AGREE:
            zone = phone.tzinfo
        elif tz_at is not None:
            name = tz_at(fn.replace(tzinfo=timezone.utc))
            zone = ZoneInfo(name) if name else None
        zone = zone or ZoneInfo(default_tz)
        return When(fn, fn.replace(tzinfo=zone).astimezone(timezone.utc), "filename", str(zone))

    if embedded_end is not None:
        start_utc = embedded_end - dur
        name = tz_at(start_utc) if tz_at else None
        if name:
            zone = ZoneInfo(name)
        elif phone is not None and abs(phone.astimezone(timezone.utc) - embedded_end) <= AGREE:
            zone = phone.tzinfo
        else:
            zone = ZoneInfo(default_tz)
        local = start_utc.astimezone(zone).replace(tzinfo=None, microsecond=0)
        return When(local, start_utc, "embedded", str(zone))

    if phone is not None:
        start = phone - dur
        return When(start.replace(tzinfo=None, microsecond=0), start.astimezone(timezone.utc), "recorded_at",
                    str(phone.tzinfo))

    current = now or datetime.now(ZoneInfo(default_tz))
    if current.tzinfo is None:
        current = current.replace(tzinfo=ZoneInfo(default_tz))
    start = current - dur
    return When(start.replace(tzinfo=None, microsecond=0), start.astimezone(timezone.utc), "received", default_tz)
