#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""What an experimental instance's front desk needs of the main instance (docs/CHANNELS.md "Circles: the scheduled
jobs"). It runs only as the one-off container `desk-inputs` (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml), where
both of the main instance's inputs are read-only mounts and there is no network. Standard library only.

    desk-inputs.py calendar   /main/calendar-upcoming.jsonl (the main instance's calendar export) -> /circles/calendar/,
                              in scripts/calendar-export.py --horizon's shape
    desk-inputs.py names      /main/people-registry/people.db -> /circles/registry/names.json (registry-snapshot.py)

Exit 0: written; 1: not (the reason on stdout as `<job>: ...`, frontdesk/job_status.py)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

MAIN, OUT = "/main", "/circles"
EXPORT_DAYS = 7                        # scripts/calendar-export.py --upcoming-days
STALE_S = 3 * 3600                     # frontdesk/daysign.py FETCH_MAX_AGE_MS: the day signer takes nothing older
COPY_TRIES = 5


class Refused(Exception):
    pass


def horizon_from_upcoming(lines: list[str], mtime_ms: int) -> tuple[dict, list[dict]]:
    """calendars.json and events.jsonl (scripts/calendar-export.py --horizon's shape) from the main instance's
    calendar-upcoming.jsonl records. What that export lacks is filled in the strict direction."""
    cals: dict = {}
    events = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or not r.get("id") or not r.get("start") or not r.get("end"):
            continue
        cal_id = f"{r.get('account', '')}/{r.get('calendar', '')}"
        cals.setdefault(cal_id, {"account": r.get("account", ""), "id": cal_id, "name": r.get("calendar", ""),
                                 "access_role": "", "primary": False, "generated": False})
        me = r.get("self_email") or ""
        attendees = [a for a in r.get("attendees") or [] if isinstance(a, str)]
        events.append({
            "account": r.get("account", ""), "calendar_id": cal_id, "id": str(r["id"]), "uid": r.get("uid", ""),
            "recurring_id": "", "start": r["start"], "end": r["end"], "all_day": bool(r.get("all_day")),
            "status": "confirmed", "organizer_self": bool(me) and r.get("organizer") == me,
            "organizer": r.get("organizer", ""), "event_type": "", "transparency": "opaque",
            "self_response": r.get("self_response", ""),
            # no `updated` in that export: any change to the record is a new version, unseen until the owner looks
            "updated": hashlib.sha256(json.dumps(r, sort_keys=True).encode()).hexdigest()[:16],
            "assistant": True, "others": len([a for a in attendees if a != me]),
            "summary": r.get("summary", ""), "location": r.get("location", ""), "time_zone": r.get("time_zone", "")})
    # that export ends 7 days after its start, in the middle of a day, and its file is written some minutes later: an
    # hour less, and the day signer stops at the last day that is whole in the owner's home zone
    covers_to = mtime_ms + (EXPORT_DAYS * 86400 - 3600) * 1000
    return {"calendars": sorted(cals.values(), key=lambda c: c["id"]), "fetched_at": mtime_ms, "covers_to": covers_to,
            "until": time.strftime("%Y-%m-%d", time.gmtime(covers_to / 1000))}, events


def write(out: str, name: str, text: str) -> None:
    os.makedirs(out, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, os.path.join(out, name))


def calendar(main_dir: str, circles: str, now: float) -> str:
    src = os.path.join(main_dir, "calendar-upcoming.jsonl")
    try:
        with open(src, encoding="utf-8") as f:
            mtime = os.fstat(f.fileno()).st_mtime
            lines = f.read().splitlines()
    except OSError as e:
        raise Refused(f"the main instance's calendar export cannot be read ({e.strerror})") from e
    if now - mtime > STALE_S:
        raise Refused(f"the main instance's calendar export is {int((now - mtime) // 3600)} h old")
    meta, events = horizon_from_upcoming(lines, int(mtime * 1000))
    out = os.path.join(circles, "calendar")
    write(out, "events.jsonl", "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))
    write(out, "calendars.json", json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
    return f"{len(meta['calendars'])} calendars, {len(events)} events"


def still_copy(db: str, dest: str) -> str:
    """A copy of the registry and its write-ahead log, taken while neither moved. SQLite never opens the original: even
    a read-only connection to a database in WAL mode makes -shm and -wal files beside it, which here are the main
    instance's and not ours to make (the mount refuses it), and without its log the newest names would be missing."""
    def seen() -> list:
        out = []
        for p in (db, db + "-wal"):
            try:
                st = os.stat(p)
                out.append((st.st_ino, st.st_size, st.st_mtime_ns))
            except FileNotFoundError:
                out.append(None)
        return out
    for _ in range(COPY_TRIES):
        before = seen()
        if before[0] is None:
            raise Refused("the main instance's people registry is not there")
        for p, there in zip((db, db + "-wal"), before):
            to = os.path.join(dest, os.path.basename(p))
            if os.path.exists(to):
                os.unlink(to)
            if there:
                try:
                    shutil.copyfile(p, to)
                except FileNotFoundError:          # its log was folded in meanwhile: seen() differs, again
                    pass
        if seen() == before:
            return os.path.join(dest, os.path.basename(db))
        time.sleep(1)
    raise Refused("the main instance's people registry kept changing while it was copied")


def names(main_dir: str, circles: str) -> str:
    spec = importlib.util.spec_from_file_location(
        "registry_snapshot", os.path.join(os.path.dirname(os.path.abspath(__file__)), "registry-snapshot.py"))
    snap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(snap)
    with tempfile.TemporaryDirectory(prefix="names-") as tmp:
        got = snap.snapshot(still_copy(os.path.join(main_dir, "people-registry", "people.db"), tmp))
    if not got["others"]:
        raise Refused("the main instance's people registry names nobody")    # it would let every name pass
    snap.write(os.path.join(circles, "registry"), got)
    return f"{len(got['others'])} names"


def main(argv: list[str]) -> int:
    job = {"calendar": "calendar-horizon", "names": "registry-names"}.get(argv[0] if len(argv) == 1 else "")
    if not job:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(f"{job}: " + (calendar(MAIN, OUT, time.time()) if argv[0] == "calendar" else names(MAIN, OUT)))
        return 0
    except Refused as e:
        print(f"{job}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
