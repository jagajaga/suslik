#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""What an experimental instance's front desk needs of the main instance (docs/CHANNELS.md "Circles: the scheduled
jobs"). It runs only as the one-off container `desk-inputs` (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml), where
both of the main instance's inputs are read-only mounts and there is no network. Standard library only.

    desk-inputs.py calendar [--accept]   /main/calendar-upcoming.jsonl and calendar-settings.json (the main instance's
                              calendar export) -> /circles/calendar/, in scripts/calendar-export.py --horizon's shape
    desk-inputs.py names      /main/people-registry/people.db -> /circles/registry/names.json (registry-snapshot.py)

Exit 0: written; 1: not; 4: not now, the last copy stays (the reason on stdout as `<job>: ...`, frontdesk/job_status.py).

That export goes on when an account or a calendar of it cannot be read, and then looks whole: an event only it knew would
be missing, and its day would look free. So each copy is compared with the last one (calendar/last-copy.json):
- an account that answered then and does not now: nothing is copied. The day signer takes no copy older than 3 hours, so
  nothing is drafted after that;
- a calendar that had events still to come and is gone with all of them: nothing is copied for the 3 hours the last copy
  is good. After that the new one is taken with the missing calendar's known events in it and `missing` in
  calendars.json, and the day signer flags every day, until the calendar is back or the last of those events is over;
- --accept (scripts/experimental.py accept-calendars): the owner removed it on purpose; nothing is compared.
What is missing is in calendar/incomplete.json, for `./install doctor circles` on the host only."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone

MAIN, OUT = "/main", "/circles"
EXPORT_DAYS = 7                        # scripts/calendar-export.py --upcoming-days
STALE_S = 3 * 3600                     # frontdesk/daysign.py FETCH_MAX_AGE_MS: the day signer takes nothing older
COPY_TRIES = 5


SAME_RUN_S = 60                        # the export writes its events and then, at once, calendar-settings.json


class Refused(Exception):
    code = 1


class Waits(Refused):
    code = 4


def roles_of(text: str) -> tuple[dict, dict]:
    """({"account/name": {access_role, primary, data_owner}}, {account: his address}) from calendar-settings.json, what
    the day signer decides whose each calendar is from (frontdesk/daysign.py calendar_class). An export from before it
    named them, a malformed entry, or two calendars of one account under one name: not there, so that calendar stays
    unclassified (its events plain busy, every range flagged)."""
    try:
        got = json.loads(text)
    except ValueError:
        return {}, {}
    got = got if isinstance(got, dict) else {}
    roles, twice = {}, set()
    for c in got.get("calendars") if isinstance(got.get("calendars"), list) else []:
        if not isinstance(c, dict):
            continue
        role = {"access_role": c.get("access_role"), "primary": c.get("primary"), "data_owner": c.get("data_owner")}
        if not (isinstance(c.get("account"), str) and isinstance(c.get("calendar"), str)
                and isinstance(role["access_role"], str) and isinstance(role["primary"], bool)
                and isinstance(role["data_owner"], str)):
            continue
        cid = f"{c['account']}/{c['calendar']}"
        if cid in roles:
            twice.add(cid)
        roles[cid] = role
    addresses = got.get("addresses") if isinstance(got.get("addresses"), dict) else {}
    return ({k: v for k, v in roles.items() if k not in twice},
            {str(a): v for a, v in addresses.items() if isinstance(v, str) and v})


def horizon_from_upcoming(lines: list[str], mtime_ms: int, roles: dict | None = None,
                          addresses: dict | None = None) -> tuple[dict, list[dict]]:
    """calendars.json and events.jsonl (scripts/calendar-export.py --horizon's shape) from the main instance's
    calendar-upcoming.jsonl records. What that export lacks is filled in the strict direction; each calendar's access
    role, primary and data owner, and his address in its account, come from calendar-settings.json (roles_of)."""
    roles, addresses = roles or {}, addresses or {}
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
        if cal_id not in cals:
            role = roles.get(cal_id) or {"access_role": "", "primary": False, "data_owner": ""}
            cals[cal_id] = {"account": r.get("account", ""), "id": cal_id, "name": r.get("calendar", ""),
                            "generated": False, **role}
            if addresses.get(r.get("account", "")):
                cals[cal_id]["account_address"] = addresses[r.get("account", "")]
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
            "summary": r.get("summary", ""), "location": r.get("location", ""), "time_zone": r.get("time_zone", ""),
            # him by his addresses, where the main export names them (an older one does not: then nothing on a
            # calendar not his own reads as his, frontdesk/daysign.py by_him)
            **{k: r[k] for k in ("organizer_me", "creator_me") if isinstance(r.get(k), bool)},
            **({"my_response": r["my_response"]} if isinstance(r.get("my_response"), str) else {})})
    # that export ends 7 days after its start, in the middle of a day, and its file is written some minutes later: an
    # hour less, and the day signer stops at the last day that is whole in the owner's home zone
    covers_to = mtime_ms + (EXPORT_DAYS * 86400 - 3600) * 1000
    return {"calendars": sorted(cals.values(), key=lambda c: c["id"]), "fetched_at": mtime_ms, "covers_to": covers_to,
            "missing": [], "until": time.strftime("%Y-%m-%d", time.gmtime(covers_to / 1000))}, events


def write(out: str, name: str, text: str) -> None:
    os.makedirs(out, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, os.path.join(out, name))


def read_main(path: str, what: str) -> tuple[str, float]:
    """A regular file of the main instance's and its time. /dev/null stands where the setting is empty."""
    try:
        with open(path, encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise Refused(f"{what} is not there (EXPERIMENTAL_OF_CALENDAR)")
            return f.read(), st.st_mtime
    except OSError as e:
        raise Refused(f"{what} cannot be read ({e.strerror})") from e


def accounts_of(text: str, events_mtime: float) -> list[str]:
    """The accounts that answered in the export the events are from (calendar-settings.json)."""
    try:
        got = json.loads(text)
        at = datetime.fromisoformat(got["exported_at"]).timestamp()
        accounts = sorted(str(a) for a in got["time_zones"])
    except (ValueError, KeyError, TypeError) as e:
        raise Refused("the main instance's list of calendar accounts cannot be read") from e
    if abs(at - events_mtime) > SAME_RUN_S:
        raise Waits("the main instance's calendar export was being written")
    if not accounts:
        raise Refused("no account answered in the main instance's calendar export")
    return accounts


def load(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def end_ms(e: dict) -> int:
    """When an event is over, rather late than early: an all-day one ends with its day in the last time zone."""
    if e["all_day"]:
        return int((datetime.fromisoformat(e["end"][:10]).replace(tzinfo=timezone.utc).timestamp() + 12 * 3600) * 1000)
    t = datetime.fromisoformat(e["end"].replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp() * 1000)


def gone(last: dict, events: list[dict], now_ms: int) -> dict[str, list[dict]]:
    """{calendar: its events still to come in the last copy}, for each the new export has nothing of."""
    here, out = {e["calendar_id"] for e in events}, {}
    for e in last["events"]:
        if e["calendar_id"] not in here and end_ms(e) > now_ms:
            out.setdefault(e["calendar_id"], []).append(e)
    return out


def whole(last: dict, meta: dict, events: list[dict], accounts: list[str], now_ms: int, note) -> list[dict]:
    """The events to copy, the missing calendars' known ones with them, and `missing` in meta; or Refused."""
    known = {c["id"]: c for c in last["calendars"]}
    lost = gone(last, events, now_ms)
    before = {m["id"]: m for m in last["missing"]}
    since = {m["id"]: m["since"] for m in [*(note.get("calendars") or []), *last["missing"]]}
    missing = [{"id": c, "account": known[c]["account"], "name": known[c]["name"], "since": since.get(c, now_ms),
                "until": max(end_ms(e) for e in evs)} for c, evs in sorted(lost.items())]
    away = sorted(set(last["accounts"]) - set(accounts))
    note.update(accounts=away, calendars=missing)
    if away:
        raise Refused("an account did not answer in the main instance's calendar export, so the last copy stays; it is "
                      "good for 3 hours")
    if set(lost) - set(before) and now_ms - last["at"] <= STALE_S * 1000:
        raise Waits("a calendar that had events ahead is missing from the main instance's export, so the last copy stays "
                    "while it is good, for 3 hours")
    meta["missing"] = missing
    meta["calendars"] = sorted(meta["calendars"] + [known[c] for c in lost], key=lambda c: c["id"])
    return events + [e for evs in lost.values() for e in evs]


def calendar(main_dir: str, circles: str, now: float, accept: bool = False) -> str:
    text, mtime = read_main(os.path.join(main_dir, "calendar-upcoming.jsonl"), "the main instance's calendar export")
    if now - mtime > STALE_S:
        raise Refused(f"the main instance's calendar export is {int((now - mtime) // 3600)} h old")
    settings = read_main(os.path.join(main_dir, "calendar-settings.json"),
                         "the main instance's list of calendar accounts")[0]
    accounts = accounts_of(settings, mtime)
    meta, events = horizon_from_upcoming(text.splitlines(), int(mtime * 1000), *roles_of(settings))
    out = os.path.join(circles, "calendar")
    last, said = load(os.path.join(out, "last-copy.json")), ""
    note = load(os.path.join(out, "incomplete.json")) or {}
    if last is None or accept:
        per = {c["id"]: 0 for c in meta["calendars"]}
        for e in events:
            per[e["calendar_id"]] += 1
        said = (f"; {'accepted' if accept else 'the first copy'}, to compare with the main instance: {len(accounts)} "
                f"accounts, events per calendar {sorted(per.values(), reverse=True)}")
        note = {"accounts": [], "calendars": []}
    else:
        try:
            events = whole(last, meta, events, accounts, int(now * 1000), note)
        finally:
            write(out, "incomplete.json", json.dumps(note, ensure_ascii=False) + "\n")
    write(out, "events.jsonl", "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))
    write(out, "calendars.json", json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
    # last, so that a stop in between leaves the copy before to compare with
    write(out, "last-copy.json", json.dumps({"at": meta["fetched_at"], "accounts": accounts, "events": events, "calendars":
                                             meta["calendars"], "missing": meta["missing"]}, ensure_ascii=False) + "\n")
    write(out, "incomplete.json", json.dumps(note, ensure_ascii=False) + "\n")
    return f"{len(meta['calendars'])} calendars, {len(events)} events{said}"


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
    accept = argv == ["calendar", "--accept"]
    if argv == ["names"]:
        job = "registry-names"
    elif argv == ["calendar"] or accept:
        job = "calendar-horizon"
    else:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(f"{job}: " + (calendar(MAIN, OUT, time.time(), accept) if argv[0] == "calendar" else names(MAIN, OUT)))
        return 0
    except Refused as e:
        print(f"{job}: {e}")
        return e.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
