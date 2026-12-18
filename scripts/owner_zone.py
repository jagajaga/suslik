#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's current time zone: the one place that says which zone his day is in.

He travels, so a fixed OWNER_TZ puts his morning jobs at the wrong hour. The zone is, in this order:

    manual     the override he chose in the apps' Settings (Settings ▸ Time zone)
    device     the newest zone an app of his reported (the X-Suslik-Time-Zone header), while that report is at
               most FRESH_DAYS old; among several devices the one that changed to its zone last wins, so a Mac
               left at home does not pull him back from a trip his phone made
    calendar   his Google Calendar's time-zone setting (scripts/calendar-export.py, data/calendar-settings.json)
    last       the last zone this decided (kept in current.json)
    server     OWNER_TZ, the zone the server was installed with

Files, in the Suslik server's data directory (owner-zone/, next to sources/; SUSLIK_OWNER_ZONE_DIR moves it):

    reports.json   written by the server (src/owner-zone.js): {"devices": {"<id>": {"zone", "name", "since",
                   "at"}}, "override": {"zone", "at", "by"} | null}
    current.json   written here: {"zone", "source", "device", "since", "checked_at", "automatic": {...}}; the
                   server answers GET /api/v1/settings/time-zone from it

    owner_zone.py            print the decision as JSON (and write current.json)
    owner_zone.py zone       print only the zone

Stdlib only: the scheduler, the proactive jobs and the host's scripts all call it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("MYBOT_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(ROOT / "config"))
import instance_settings as settings  # noqa: E402

FRESH_DAYS = 3
FRESH_S = FRESH_DAYS * 86400
# Zones a calendar or a device reports when nobody set one: no sign of where he is.
UNSET = {"UTC", "Etc/UTC", "GMT", "Etc/GMT", "Etc/Universal", "Universal", "Zulu", "Etc/Zulu", "UCT", "Etc/UCT"}


def valid(zone) -> bool:
    if not isinstance(zone, str) or "/" not in zone or zone in UNSET or zone.startswith("Etc/"):
        return False
    try:
        ZoneInfo(zone)
    except Exception:  # noqa: BLE001 - unknown, malformed or a path
        return False
    return True


def directory() -> Path:
    if os.environ.get("SUSLIK_OWNER_ZONE_DIR"):
        return Path(os.environ["SUSLIK_OWNER_ZONE_DIR"])
    if settings.get("SUSLIK_SOURCES_DIR"):
        return Path(settings.get("SUSLIK_SOURCES_DIR")).parent / "owner-zone"
    if settings.get("STACK_LAYOUT", "legacy") != "legacy" and settings.get("DATA_DIR"):
        return Path(settings.get("DATA_DIR")) / "suslik" / "data" / "owner-zone"
    return Path.home() / "suslik-gateway" / "data" / "owner-zone"


def _read(path: Path) -> dict:
    try:
        v = json.loads(Path(path).read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def calendar_zone(cal: dict, account: str = "") -> str | None:
    """His calendar's zone: the named account's, else the one most of his calendars agree on (ties: the first
    account by name). Calendars left on UTC say nothing."""
    zones = {a: z for a, z in (cal.get("time_zones") or {}).items() if valid(z)}
    if not zones:
        return None
    if account and account in zones:
        return zones[account]
    counts: dict[str, int] = {}
    for z in zones.values():
        counts[z] = counts.get(z, 0) + 1
    top = max(counts.values())
    return next(zones[a] for a in sorted(zones) if counts[zones[a]] == top)


def automatic(reports: dict, cal_zone: str | None, last: dict, fallback: str, now: float) -> dict:
    """The zone without his override. Pure."""
    fresh = []
    for dev_id, r in (reports.get("devices") or {}).items():
        if not isinstance(r, dict) or not valid(r.get("zone")):
            continue
        at = float(r.get("at") or 0)
        if now - at <= FRESH_S:
            fresh.append((float(r.get("since") or at), at, str(dev_id), r))
    if fresh:
        since, _at, dev_id, r = max(fresh)
        return {"zone": r["zone"], "source": "device", "since": int(since),
                "device": {"id": int(dev_id) if dev_id.isdigit() else dev_id, "name": str(r.get("name") or "")}}
    if cal_zone:
        return {"zone": cal_zone, "source": "calendar", "since": None, "device": None}
    if valid(last.get("zone")):
        return {"zone": last["zone"], "source": "last", "since": last.get("since"), "device": last.get("device")}
    return {"zone": fallback if valid(fallback) or fallback == "UTC" else "UTC", "source": "server", "since": None,
            "device": None}


def decide(reports: dict, cal_zone: str | None, last: dict, fallback: str, now: float) -> dict:
    """The owner's zone: his override, else automatic(). Pure."""
    auto = automatic(reports, cal_zone, last, fallback, now)
    ov = reports.get("override")
    if isinstance(ov, dict) and valid(ov.get("zone")):
        out = {"zone": ov["zone"], "source": "manual", "since": ov.get("at"), "device": None}
    else:
        out = dict(auto)
    out["automatic"] = auto
    return out


def current(write: bool = True, now: float | None = None, account: str = "", fallback: str = "",
            calendar_path: str | os.PathLike | None = None) -> dict:
    """Decide from the files; write current.json when the decision changed (and at least hourly, so the server
    can tell it is alive)."""
    now = time.time() if now is None else now
    d = directory()
    reports = _read(d / "reports.json")
    prev = _read(d / "current.json")
    last = prev.get("automatic") or {}             # the last automatic decision: "last known" when nothing says more
    cal = _read(Path(calendar_path) if calendar_path else ROOT / "data" / "calendar-settings.json")
    out = decide(reports, calendar_zone(cal, account), last, fallback or settings.get("OWNER_TZ", "UTC"), now)
    changed = {k: out.get(k) for k in ("zone", "source", "device", "automatic")} != \
              {k: prev.get(k) for k in ("zone", "source", "device", "automatic")}
    out["checked_at"] = int(now)
    if write and (changed or now - float(prev.get("checked_at") or 0) >= 3600):
        try:
            _write(d / "current.json", out)
        except OSError:
            pass                       # a read-only checkout (tests, a host script): the decision still stands
    return out


def zone() -> str:
    """Only the zone, for callers that need nothing else. Never raises: OWNER_TZ (else UTC) when anything fails."""
    try:
        return current(write=False)["zone"]
    except Exception:  # noqa: BLE001
        z = settings.get("OWNER_TZ", "UTC")
        return z if valid(z) else "UTC"


def main(argv: list[str]) -> int:
    if argv[:1] == ["zone"]:
        print(zone())
        return 0
    if argv:
        print(__doc__)
        return 2
    print(json.dumps(current(), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
