#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Export PAST Google Calendar events for every linked account into the Obsidian vault.

Accounts come from GOOGLE_REFRESH_TOKEN_<LABEL> entries in secrets.env (linked via the web
panel's "Connect Google account" flow): every linked account, unless --accounts names some. An event
shown in several calendars or accounts is written once (dedupe()). For each account: refresh an access token, list all
calendars, pull events with end < now (singleEvents=true → Google expands recurrences
server-side), then write:
  * vault:  Calendar/<YYYY>/<YYYY-MM-DD>.md   — one human-readable note per day with events
  * repo:   data/calendar-events.jsonl        — structured sidecar for the post-backfill
                                                Graphiti feeder (attendee EMAILS = stable ids)

Plus, separately (the past-events file above keeps its semantics):
  * repo:   data/calendar-upcoming.jsonl      — events from 24h ago to --upcoming-days ahead
                                                (same record schema + self_response), for the
                                                proactive morning brief; not written to the vault
  * repo:   data/calendar-settings.json       — each account's Google Calendar time zone setting, its
                                                own address ("addresses": the primary calendar's id),
                                                and each exported calendar's "access_role", "primary"
                                                and "data_owner" by account and name ("calendars"): an
                                                experimental instance's desk-inputs copies them, so its
                                                day signer can decide whose each calendar is

Read-only against Google (calendar.readonly); writes only Calendar/ in the vault + the sidecar.
Never touches the Telegram folder, the feeder, or the graph. Stdlib only. Idempotent: notes are
regenerated deterministically from the full event set on every run.

Horizon mode (circles, docs/CIRCLES.md §7.4 point 5; the scheduler's `calendar-horizon` fetch), into OUT only:
  * OUT/calendars.json   {calendars: [{account, id, name, access_role, primary, generated, data_owner}], until,
                         fetched_at} (data_owner: Google's `dataOwner`, the address of a secondary calendar's
                         owner; the day signer tells his calendars from shared ones by it):
                         the unfiltered calendar list (the day signer decides whose each one is)
  * OUT/events.jsonl     every copy of every event from 24 h ago to --horizon days ahead, not deduplicated, with
                         calendar_id, organizer_self, event_type, transparency, self_response, updated, the
                         assistant's tag, the organizer and the number of other attendees; and, since Google's
                         self flags are about the calendar a copy is on, organizer_me, creator_me and my_response:
                         him by his accounts' addresses
  * OUT/settings.json    this fetch's own copy of the accounts' time zones
  It implies --upcoming-only and never writes the vault, data/calendar-*.jsonl or data/calendar-settings.json. It only
  fetches: the day signer, which has no network, reads it and verifies the signed logs.

Usage: scripts/calendar-export.py [--accounts personal,work] [--exclude-calendar "<name regex>"]
                                  [--upcoming-days 7] [--upcoming-only] [--dry-run]
       scripts/calendar-export.py --horizon 366 --out DIR [--accounts …]
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ROOT = os.environ.get("BOT_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
VAULT_DIR = os.environ.get("VAULT_DIR") or settings.get("VAULT_HOST_DIR")
OUT_MD_DIR = os.path.join(VAULT_DIR, "Calendar")
OUT_JSONL = os.path.join(ROOT, "data", "calendar-events.jsonl")
OUT_UPCOMING = os.path.join(ROOT, "data", "calendar-upcoming.jsonl")
OUT_SETTINGS = os.path.join(ROOT, "data", "calendar-settings.json")

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1"
TOKEN_PREFIX = "GOOGLE_REFRESH_TOKEN_"
PAGE_SIZE = 2500
MAX_DESC = 400        # truncate huge descriptions in the sidecar


def read_secrets() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(SECRETS, encoding="utf-8") as f:
            for line in f.read().split("\n"):
                m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
                if m:
                    out[m.group(1)] = m.group(2)
    except FileNotFoundError:
        sys.exit("secrets.env not found")
    return out


def http_json(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} for {url.split('?')[0]}: "
                           f"{e.read()[:200].decode('utf-8', 'replace')}") from e


def access_token(sec: dict[str, str], refresh_token: str) -> str:
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": sec.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        "client_secret": sec.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
    }).encode()
    return str(http_json(TOKEN_URL, data=body)["access_token"])


def list_calendars(tok: str) -> list[dict]:
    items, page = [], None
    while True:
        q = {"maxResults": 250, **({"pageToken": page} if page else {})}
        resp = http_json(f"{API}/users/me/calendarList?{urllib.parse.urlencode(q)}",
                         headers={"Authorization": f"Bearer {tok}"})
        items += resp.get("items", [])
        page = resp.get("nextPageToken")
        if not page:
            return items


def past_events(tok: str, cal_id: str) -> list[dict]:
    """All events that END before now — recurrences pre-expanded by Google."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items, page = [], None
    while True:
        q = {"singleEvents": "true", "orderBy": "startTime", "timeMax": now_iso,
             "maxResults": PAGE_SIZE, "showDeleted": "false",
             **({"pageToken": page} if page else {})}
        resp = http_json(f"{API}/calendars/{urllib.parse.quote(cal_id)}/events?"
                         f"{urllib.parse.urlencode(q)}",
                         headers={"Authorization": f"Bearer {tok}"})
        items += [e for e in resp.get("items", []) if e.get("status") != "cancelled"]
        page = resp.get("nextPageToken")
        if not page:
            return items


def upcoming_events(tok: str, cal_id: str, days: int, now: datetime | None = None) -> list[dict]:
    """Events overlapping [now-24h, now+days] — recurrences pre-expanded, cancelled dropped."""
    now = now or datetime.now(timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    items, page = [], None
    while True:
        q = {"singleEvents": "true", "orderBy": "startTime",
             "timeMin": (now - timedelta(hours=24)).strftime(fmt),
             "timeMax": (now + timedelta(days=days)).strftime(fmt),
             "maxResults": PAGE_SIZE, "showDeleted": "false",
             **({"pageToken": page} if page else {})}
        resp = http_json(f"{API}/calendars/{urllib.parse.quote(cal_id)}/events?"
                         f"{urllib.parse.urlencode(q)}",
                         headers={"Authorization": f"Bearer {tok}"})
        items += [e for e in resp.get("items", []) if e.get("status") != "cancelled"]
        page = resp.get("nextPageToken")
        if not page:
            return items


def send_as(tok: str) -> list[str]:
    """The account's send-as aliases (Gmail's settings, which the link's gmail.modify scope reads): addresses of his
    too. Best effort: an account linked without that scope, or an error, gives none (then only fewer copies read as
    his, as before)."""
    try:
        got = http_json(f"{GMAIL}/users/me/settings/sendAs", headers={"Authorization": f"Bearer {tok}"})
    except (RuntimeError, OSError, ValueError):
        return []
    return [str(a["sendAsEmail"]) for a in got.get("sendAs") or [] if isinstance(a, dict) and a.get("sendAsEmail")]


def his_addresses(listed: list) -> frozenset:
    """Every address of his, casefolded: each account's primary calendar id (Google's is the account's address) and
    its send-as aliases, from every account before any event is read (him_by_address)."""
    out = {str(c["id"]) for _, _, cals in listed for c in cals if c.get("primary") is True and c.get("id")}
    out.update(a for _, tok, _ in listed for a in send_as(tok))
    return frozenset(a.casefold() for a in out)


def account_timezone(tok: str) -> str:
    """The account's Calendar time zone setting (follows the owner when they travel)."""
    try:
        return str(http_json(f"{API}/users/me/settings/timezone",
                             headers={"Authorization": f"Bearer {tok}"}).get("value") or "")
    except RuntimeError:
        return ""


def upcoming_record(account: str, cal_name: str, ev: dict, mine: frozenset = frozenset()) -> dict:
    """event_record + the owner's RSVP and the event's own time zone, and him by his addresses (him_by_address: an
    experimental instance's desk-inputs copies them; Google's self flags are about the calendar a copy is on)."""
    rec = event_record(account, cal_name, ev)
    me = next((a for a in ev.get("attendees", []) if a.get("self")), {})
    rec["self_response"] = me.get("responseStatus", "")
    rec["time_zone"] = (ev.get("start") or {}).get("timeZone", "")
    rec.update(him_by_address(ev, mine))
    return rec


def him_by_address(ev: dict, mine: frozenset) -> dict:
    """organizer_me, creator_me and my_response: the organizer, the creator, and the answer of the attendee, that
    have one of his addresses (`mine`: each account's primary calendar id, casefolded)."""
    his = next((a for a in ev.get("attendees", []) if not a.get("resource")
                and str(a.get("email") or "").casefold() in mine), {})
    return {"organizer_me": str((ev.get("organizer") or {}).get("email") or "").casefold() in mine,
            "creator_me": str((ev.get("creator") or {}).get("email") or "").casefold() in mine,
            "my_response": his.get("responseStatus", "")}


# The private extended property google-actions puts on every event the assistant creates in circles mode (§7.4):
# such an event counts only once the owner has seen it.
ASSISTANT_TAG = "suslikAssistant"


def horizon_record(account: str, cal_id: str, ev: dict, mine: frozenset = frozenset()) -> dict:
    """One copy of one event, as the day signer reads it (frontdesk/daysign.py). Unknown fields stay empty, which the
    day signer reads as "not organised by the owner": every overlap is then busy. Google's `self` flags are about the
    calendar this copy is on, not about him: on someone else's calendar they are that person. So he is also found by
    his addresses (him_by_address)."""
    start, end = ev.get("start") or {}, ev.get("end") or {}
    attendees = [a for a in ev.get("attendees", []) if not a.get("resource")]
    me = next((a for a in attendees if a.get("self")), {})
    private = ((ev.get("extendedProperties") or {}).get("private") or {})
    return {
        "account": account, "calendar_id": cal_id, "id": ev.get("id"), "uid": ev.get("iCalUID") or "",
        "recurring_id": ev.get("recurringEventId") or "",
        "start": start.get("dateTime") or start.get("date") or "", "end": end.get("dateTime") or end.get("date") or "",
        "all_day": "date" in start, "status": ev.get("status") or "",
        "organizer_self": (ev.get("organizer") or {}).get("self") is True,
        "organizer": (ev.get("organizer") or {}).get("email", ""),
        **him_by_address(ev, mine),
        "event_type": ev.get("eventType") or "", "transparency": ev.get("transparency") or "opaque",
        "self_response": me.get("responseStatus", ""), "updated": ev.get("updated") or "",
        "assistant": ASSISTANT_TAG in private, "others": sum(1 for a in attendees if not a.get("self")),
        "summary": (ev.get("summary") or "").strip(), "location": (ev.get("location") or "").strip(),
        "time_zone": start.get("timeZone", ""),
    }


def horizon(tokens: dict[str, str], sec: dict[str, str], days: int, out: str, dry_run: bool,
            now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    cals_out, events, tzs, listed = [], [], {}, []
    for label, rtok in sorted(tokens.items()):
        try:
            tok = access_token(sec, rtok)
            cals = list_calendars(tok)
        except RuntimeError as e:
            raise SystemExit(f"✗ {label}: {e}") from e       # a partial fetch would look like free days: stop
        tzs[label] = account_timezone(tok)
        listed.append((label, tok, cals))
    mine = his_addresses(listed)                       # for every copy, before any is read
    for label, tok, cals in listed:
        for cal in cals:
            cals_out.append({"account": label, "id": cal.get("id"),
                             "name": cal.get("summaryOverride") or cal.get("summary") or cal.get("id", "?"),
                             "access_role": cal.get("accessRole", ""), "primary": bool(cal.get("primary")),
                             "generated": generated_calendar(cal), "data_owner": cal.get("dataOwner") or ""})
            events += [horizon_record(label, cal["id"], e, mine) for e in upcoming_events(tok, cal["id"], days, now)]
            time.sleep(0.2)
    print(f"horizon: {len(cals_out)} calendars, {len(events)} event copies, {days} days")
    if dry_run:
        return
    write_atomic(os.path.join(out, "events.jsonl"), "".join(
        json.dumps(r, ensure_ascii=False) + "\n" for r in sorted(events, key=lambda x: (x["start"], x["id"] or ""))))
    write_atomic(os.path.join(out, "settings.json"), json.dumps({"time_zones": tzs}, indent=1) + "\n")
    write_atomic(os.path.join(out, "calendars.json"), json.dumps({
        "calendars": cals_out, "fetched_at": int(now.timestamp() * 1000),
        "covers_to": int((now + timedelta(days=days)).timestamp() * 1000),
        "until": (now + timedelta(days=days)).date().isoformat()}, ensure_ascii=False, indent=1) + "\n")


def write_atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def event_record(account: str, cal_name: str, ev: dict) -> dict:
    """Normalize one API event into the sidecar schema the future graph feeder consumes."""
    start = ev.get("start") or {}
    end = ev.get("end") or {}
    return {
        "account": account,
        "calendar": cal_name,
        "id": ev.get("id"),
        "summary": (ev.get("summary") or "(no title)").strip(),
        "start": start.get("dateTime") or start.get("date") or "",
        "end": end.get("dateTime") or end.get("date") or "",
        "all_day": "date" in start,
        "location": (ev.get("location") or "").strip(),
        "attendees": sorted({a.get("email", "") for a in ev.get("attendees", [])
                             if a.get("email") and not a.get("resource")}),
        # display names where Google has them (meeting-sync uses them to suggest who spoke)
        "attendee_names": {a["email"]: a["displayName"] for a in ev.get("attendees", [])
                           if a.get("email") and a.get("displayName") and not a.get("resource")},
        "self_email": next((a.get("email", "") for a in ev.get("attendees", []) if a.get("self")), ""),
        "organizer": (ev.get("organizer") or {}).get("email", ""),
        "organizer_name": (ev.get("organizer") or {}).get("displayName", ""),
        "description": (ev.get("description") or "")[:MAX_DESC].strip(),
        "uid": ev.get("iCalUID") or "",
    }


def dedupe(recs: list[dict]) -> list[dict]:
    """One record per event however many calendars or accounts show it (an invitation sits in each invitee's
    calendar under the same iCalUID): the first (accounts in label order) is kept, the others are named in
    its "also_in" as "account/calendar"."""
    out, seen = [], {}
    for r in recs:
        key = (r.get("uid") or r.get("id") or "", r.get("start") or "")
        if key[0] and key in seen:
            seen[key].setdefault("also_in", []).append(f'{r["account"]}/{r["calendar"]}')
            continue
        seen[key] = r
        out.append(r)
    return out


def day_key(rec: dict) -> str:
    return (rec["start"] or "0000-00-00")[:10]


def render_day(date: str, recs: list[dict]) -> str:
    """One vault note per day: times, titles, attendees, locations."""
    lines = [f"# {date} — Calendar", ""]
    for r in sorted(recs, key=lambda x: x["start"]):
        when = "all day" if r["all_day"] else f'{r["start"][11:16]}–{r["end"][11:16]}'
        lines.append(f'## {when} · {r["summary"]}')
        lines.append(f'*{r["account"]} / {r["calendar"]}*')
        if r["location"]:
            lines.append(f'- location: {r["location"]}')
        if r["attendees"]:
            lines.append(f'- attendees: {", ".join(r["attendees"])}')
        if r["description"]:
            lines.append(f'- notes: {r["description"]}')
        lines.append("")
    return "\n".join(lines) + "\n"


# Calendars Google generates for an account (public holidays of a country, contacts' birthdays,
# week numbers) live under this domain, whatever the language of their name: they hold no events
# of the owner's.
GENERATED_CALENDAR_DOMAIN = "@group.v.calendar.google.com"


def calendar_role(account: str, name: str, cal: dict) -> dict:
    """What the day signer decides whose a calendar is from (frontdesk/daysign.py calendar_class), for an upcoming
    export's calendar named as its records name it: desk-inputs copies it beside the events."""
    return {"account": account, "calendar": name, "access_role": cal.get("accessRole", ""),
            "primary": cal.get("primary") is True, "data_owner": cal.get("dataOwner") or ""}


def generated_calendar(cal: dict) -> bool:
    return (cal.get("id") or "").endswith(GENERATED_CALENDAR_DOMAIN)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--accounts", default="", help="comma-separated labels (default: all linked)")
    ap.add_argument("--exclude-calendar", default="",
                    help="regex of further calendar names to skip (Google's generated calendars, "
                         "holidays, birthdays and week numbers, are always skipped)")
    ap.add_argument("--upcoming-days", type=int, default=7,
                    help="also export the next N days to data/calendar-upcoming.jsonl (0 = off)")
    ap.add_argument("--upcoming-only", action="store_true",
                    help="only refresh calendar-upcoming.jsonl + calendar-settings.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--horizon", type=int, default=0, metavar="DAYS",
                    help="circles: fetch every calendar's events DAYS ahead into --out only (implies --upcoming-only)")
    ap.add_argument("--out", default="", help="the horizon's output directory (required with --horizon)")
    args = ap.parse_args()
    if args.horizon and not args.out:
        ap.error("--horizon needs --out")

    sec = read_secrets()
    want = {a.strip().lower() for a in args.accounts.split(",") if a.strip()}
    tokens = {k[len(TOKEN_PREFIX):].lower(): v for k, v in sec.items()
              if k.startswith(TOKEN_PREFIX) and v}
    if want:
        tokens = {k: v for k, v in tokens.items() if k in want}
    if not tokens:
        sys.exit("no linked Google accounts found (GOOGLE_REFRESH_TOKEN_* in secrets.env)")
    excl = re.compile(args.exclude_calendar, re.I) if args.exclude_calendar else None
    if args.horizon:
        horizon(tokens, sec, min(max(1, args.horizon), 400), args.out, args.dry_run)
        return

    upcoming_days = max(0, args.upcoming_days) or (7 if args.upcoming_only else 0)
    all_recs: list[dict] = []
    upcoming: list[dict] = []
    tzs: dict[str, str] = {}
    addresses: dict[str, str] = {}             # each account's own address: its primary calendar's id
    roles: list[dict] = []
    listed = []
    for label, rtok in sorted(tokens.items()):
        try:
            tok = access_token(sec, rtok)
            cals = list_calendars(tok)
        except RuntimeError as e:
            print(f"✗ {label}: {e}", file=sys.stderr)
            continue
        listed.append((label, tok, cals))
    # his addresses, from every account before any event is read (him_by_address)
    addresses.update({label: c["id"] for label, _, cals in listed for c in cals if c.get("primary") is True
                      and c.get("id")})
    mine = his_addresses(listed) if upcoming_days else frozenset()
    for label, tok, cals in listed:
        print(f"{label}: {len(cals)} calendars")
        if upcoming_days:
            tzs[label] = account_timezone(tok)
        for cal in cals:
            name = cal.get("summaryOverride") or cal.get("summary") or cal.get("id", "?")
            if generated_calendar(cal) or (excl and excl.search(name)):
                print(f"  ~ {name} (excluded)")
                continue
            if not args.upcoming_only:
                evs = past_events(tok, cal["id"])
                print(f"  • {name}: {len(evs)} past events")
                all_recs += [event_record(label, name, e) for e in evs]
            if upcoming_days:
                try:
                    up = upcoming_events(tok, cal["id"], upcoming_days)
                except RuntimeError as e:          # upcoming is best-effort: never sink the export
                    print(f"  ✗ {name}: upcoming: {e}", file=sys.stderr)
                    up = []
                upcoming += [upcoming_record(label, name, e, mine) for e in up]
                roles.append(calendar_role(label, name, cal))
            time.sleep(0.2)                     # polite pacing; quota is generous

    all_recs, upcoming = dedupe(all_recs), dedupe(upcoming)
    if upcoming_days:
        print(f"upcoming: {len(upcoming)} events in the next {upcoming_days} days")
        if not args.dry_run:
            write_atomic(OUT_UPCOMING, "".join(
                json.dumps(r, ensure_ascii=False) + "\n"
                for r in sorted(upcoming, key=lambda x: (x["start"], x["id"] or ""))))
            write_atomic(OUT_SETTINGS, json.dumps(
                {"exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "upcoming_days": upcoming_days, "time_zones": tzs, "addresses": addresses,
                 "calendars": roles}, indent=1) + "\n")
    if args.upcoming_only:
        return

    by_day: dict[str, list[dict]] = defaultdict(list)
    for r in all_recs:
        by_day[day_key(r)].append(r)
    print(f"\ntotal: {len(all_recs)} events across {len(by_day)} days")
    if args.dry_run:
        return

    os.makedirs(os.path.dirname(OUT_JSONL), exist_ok=True)
    tmp = OUT_JSONL + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in sorted(all_recs, key=lambda x: (x["start"], x["id"] or "")):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, OUT_JSONL)

    written = 0
    for date, recs in sorted(by_day.items()):
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            continue
        d = os.path.join(OUT_MD_DIR, date[:4])
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{date}.md")
        content = render_day(date, recs)
        try:                                    # skip rewrite when unchanged (LiveSync noise)
            with open(path, encoding="utf-8") as f:
                if f.read() == content:
                    continue
        except FileNotFoundError:
            pass
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        written += 1
    print(f"wrote {OUT_JSONL} + {written} changed day notes under {OUT_MD_DIR}/")
    print(f"RESULT {written} day")      # the apps' "Sync now" line: the days whose events changed (action_outcome.py)


def _paused_in_app(source: str) -> bool:
    """The owner paused this sync in the apps (Memory ▸ calendar; scripts/sources.py)."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "."))
        import sources
        ok, why = sources.allowed("backup", source)
    except Exception:  # noqa: BLE001 - a broken settings file is no reason to stop
        return False
    if not ok:
        print(f"skipped: {why}")
    return not ok


if __name__ == "__main__":
    if not _paused_in_app("calendar"):
        main()
