#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Morning brief: today's meetings with who-is-who context, open promises with those people, and what is
due today. Skips the message when the day is empty.

Runs every 15 minutes (proactive-brief.timer). Schedule, in the owner's time zone:
  * normally once a day from brief.time (default 08:30);
  * when the day's first real meeting (timed, with other people, not declined, not a Partiful-style RSVP)
    starts before brief.time + brief.early_margin_min (default 60), the brief goes out the evening before
    at brief.evening_time (default 21:00) as "Tomorrow, <date>"; that morning only a short
    "Changes since last night" note is sent, and only if meetings were added, moved or cancelled.
Sends only inside a window after the scheduled time (quiet hours otherwise).

  brief.py [--dry-run] [--out FILE] [--force] [--date YYYY-MM-DD] [--mode morning|evening|changes]
           [--plan]           print what the scheduler would do now and exit
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta

import common as C
import context as X
import world as W

MAX_CONTEXT_PEOPLE = 8          # LLM context lines per brief
SMALL_MEETING = 4               # show per-person context only up to this many other attendees
MAX_OTHER_EVENTS = 6
MAX_PARTIFUL = 5
EVENING_WINDOW_H = 2            # evening brief 21:00-23:00 at the latest, never in the night
MORNING_WINDOW_H = 4
KEEP_DAYS = 14
HEALTH_MAX_AGE_H = 36           # a health line older than this is yesterday's news, not this morning's
HEALTH_MAX_LINES = 4
HEALTH_LINE_CHARS = 300


# ---------------------------------------------------------------------------- health (connectors)
def connectors_dir() -> str:
    """Where scripts/connectors_registry.py publishes registry.json and brief.json for readers that may not see
    the connector vault: the `_registry` directory beside the connectors' state."""
    if os.environ.get("CONNECTORS_REGISTRY_DIR"):
        return os.environ["CONNECTORS_REGISTRY_DIR"]
    base = os.environ.get("MYBOT_STATE_DIR") or os.path.join(
        C.settings.get("DATA_DIR", "/nonexistent"), "home", ".local", "state", "suslik")
    return os.path.join(base, "connectors", "_registry")


def health_lines(root: str, now: datetime) -> list[str]:
    """The one-line summaries (sleep, readiness) of the memory-on catalog connectors, fresh within 36 hours.

    `root` holds registry.json and brief.json ({id: {at, line}}). The registry writer publishes only catalog
    connectors with memory on; this checks the same again, so a custom connector's line never reaches the brief
    even from a stale or hand-edited file. A missing or damaged file is an empty list. registry.json is v2 ({v,
    extensions, connectors}: these are its `connectors`) or, from an older connector service, the bare list."""
    reg = C.read_json(os.path.join(root, "registry.json"), [])
    if isinstance(reg, dict):
        reg = reg.get("connectors")
    lines = C.read_json(os.path.join(root, "brief.json"), {})
    if not isinstance(reg, list) or not isinstance(lines, dict):
        return []
    out = []
    for entry in reg:
        if not isinstance(entry, dict) or entry.get("kind") != "catalog" or entry.get("memory_on") is not True:
            continue
        item = lines.get(entry.get("id"))
        if not isinstance(item, dict) or not isinstance(item.get("line"), str) or not item["line"].strip():
            continue
        try:
            at = datetime.fromisoformat(str(item.get("at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            continue
        if timedelta(0) <= now - at <= timedelta(hours=HEALTH_MAX_AGE_H):
            out.append(item["line"].strip()[:HEALTH_LINE_CHARS])
    return out[:HEALTH_MAX_LINES]


# ---------------------------------------------------------------------------- selection (pure)
def todays_events(events: list[dict], day: str, tz: str, owner_emails: set) -> list[dict]:
    """Events starting on local `day` (all-day ones included), declined dropped, cross-calendar dupes merged."""
    out, seen = [], set()
    for ev in events:
        if ev.get("self_response") == "declined":
            continue
        if ev.get("all_day"):
            s, e = ev.get("start", ""), ev.get("end", "")
            if not (s <= day < (e or s) or s == day):
                continue
            when = None
        else:
            when = C.parse_instant(ev.get("start", ""), tz)
            if not when or when.date().isoformat() != day:
                continue
        title = W.norm_title(ev.get("summary", ""))
        key = (when.isoformat() if when else "allday", title.lower())
        if key in seen:
            continue
        seen.add(key)
        others = [a for a in ev.get("attendees") or [] if a.lower() not in owner_emails]
        out.append({**ev, "when": when, "title": title, "others": others,
                    "pending": (ev.get("summary") or "").lower().startswith("[pending]")
                    or ev.get("self_response") == "needsAction",
                    "partiful": "partiful" in (ev.get("calendar", "") + ev.get("organizer_name", "")).lower()})
    out.sort(key=lambda e: (e["when"] is not None, e["when"] or datetime.min))
    return out


def split_events(evs: list[dict]):
    """(meetings with other people, Partiful RSVPs, everything else)."""
    meetings = [e for e in evs if e["others"] and not e["partiful"] and len(e["others"]) <= 25]
    partiful = [e for e in evs if e["partiful"]]
    rest = [e for e in evs if e not in meetings and e not in partiful]
    return meetings, partiful, rest


def hhmm(e) -> str:
    return e["when"].strftime("%H:%M") if e.get("when") else "all day"


# ---------------------------------------------------------------------------- schedule (pure)
def timed_meetings(meetings: list[dict]) -> list[dict]:
    """Meetings that pin the brief time: timed (not all-day). Partiful/declined are already excluded."""
    return [e for e in meetings if e.get("when") is not None]


def signature(meetings: list[dict]) -> list[list[str]]:
    """Stable description of the day's timed meetings, to detect overnight changes."""
    return sorted([e["when"].isoformat(), e["title"]] for e in timed_meetings(meetings))


def needs_evening(meetings: list[dict], day: date, tz: str, brief_time: str, margin_min: int) -> bool:
    """True when the day's first timed meeting starts before brief_time + margin on `day`."""
    tm = timed_meetings(meetings)
    if not tm:
        return False
    h, m = (int(x) for x in brief_time.split(":"))
    cutoff = datetime(day.year, day.month, day.day, h, m, tzinfo=C.ZoneInfo(tz)) + timedelta(minutes=margin_min)
    return min(e["when"] for e in tm) < cutoff


def diff_signature(old: list, new: list) -> tuple[list, list]:
    """(added, removed) meetings; a moved meeting appears in both."""
    o = {tuple(x) for x in old}
    n = {tuple(x) for x in new}
    return sorted(n - o), sorted(o - n)


def plan(now: datetime, cfg_brief: dict, state_days: dict, early_tomorrow: bool) -> tuple[str, date] | None:
    """What to do at `now`: ("evening", tomorrow) | ("morning", today) | ("changes", today) | None.

    state_days: {YYYY-MM-DD: {"mode": "evening"|"morning", "sent": bool, ...}} of briefs already handled;
    a morning run that found the day empty ("sent": False) is tried again while the window is open.
    early_tomorrow: tomorrow's first meeting is too early for a morning brief.
    """
    today = now.date()
    tomorrow = today + timedelta(days=1)
    if early_tomorrow and tomorrow.isoformat() not in state_days and \
            C.due_window(now, cfg_brief["evening_time"], EVENING_WINDOW_H):
        return ("evening", tomorrow)
    if C.due_window(now, cfg_brief["time"], MORNING_WINDOW_H):
        done = state_days.get(today.isoformat())
        # An empty morning is not a sent brief: the calendar may fill later in the window
        # (a sync that lands after brief.time), and the day must still get its brief.
        if done is None or (done.get("mode") == "morning" and done.get("sent") is False):
            return ("morning", today)
        if done.get("mode") == "evening" and not done.get("checked"):
            return ("changes", today)
    return None


# ---------------------------------------------------------------------------- compose
def promise_line(r, today: str) -> str:
    due = ""
    if r["due"]:
        due = " — <b>overdue</b> since " + r["due"] if r["due"] < today else (
            " — <b>due today</b>" if r["due"] == today else " — by " + r["due"])
    if r["direction"] == "they_owe":
        return "#" + str(r["id"]) + " " + C.esc(r["person_name"] or "they") + " owes you: " + C.esc(r["text"]) + due
    return "#" + str(r["id"]) + " " + C.esc(r["text"]) + due


def compose(day: date, tz: str, meetings, partiful, rest, people_of, lines, promises_with, due_rows,
            waiting_rows, evening: bool = False, health: list[str] | None = None) -> str | None:
    today = day.isoformat()
    health = health or []
    if not (meetings or partiful or rest or due_rows or waiting_rows or health):
        return None
    city = tz.split("/")[-1].replace("_", " ")
    if evening:
        tm = timed_meetings(meetings)
        first = (" — first meeting " + min(e["when"] for e in tm).strftime("%H:%M")) if tm else ""
        out = ["🌙 <b>Tomorrow, " + day.strftime("%A, %b ") + str(day.day) + "</b> · " + C.esc(city) + " time"
               + first]
    else:
        out = ["☀️ <b>" + day.strftime("%A, %b ") + str(day.day) + "</b> · " + C.esc(city) + " time"]
    shown = set()
    if health:
        out += ["", "<b>Health</b>"] + [C.esc(h) for h in health]
    if meetings:
        out += ["", "<b>Meetings</b>"]
        for e in meetings:
            head = "<b>" + hhmm(e) + "</b> " + C.esc(e["title"])
            if e.get("pending"):
                head += " <i>(not RSVPed)</i>"
            if e.get("location") and len(e["location"]) < 60:
                head += " · " + C.esc(e["location"])
            out.append(head)
            known = people_of.get(id(e), [])
            if len(e["others"]) > SMALL_MEETING:
                names = ", ".join(C.esc(C.person_name(p)) for p in known[:3])
                out.append("   " + str(len(e["others"])) + " people" + ((": " + names + "…") if names else ""))
                continue
            for pid in known:
                said = pid in shown
                shown.add(pid)
                out.append("   • <b>" + C.esc(C.person_name(pid)) + "</b>" +
                           (" (see above)" if said else " — " + C.esc(lines.get(pid, ""))))
                if said:
                    continue
                for r in promises_with.get(pid, [])[:3]:
                    out.append("      ↳ " + promise_line(r, today))
            unknown = len(e["others"]) - len(known)
            if unknown > 0:
                names = [C.esc((e.get("attendee_names") or {}).get(a) or a.split("@")[0]) for a in e["others"]
                         if a not in e.get("_known_emails", ())]
                out.append("   • " + ", ".join(names[:4]) + (" (not in your people yet)" if names else ""))
    if rest:
        out += ["", "<b>Also on the calendar</b>"]
        for e in rest[:MAX_OTHER_EVENTS]:
            out.append(hhmm(e) + " " + C.esc(e["title"]) + (" <i>(pending)</i>" if e.get("pending") else ""))
        if len(rest) > MAX_OTHER_EVENTS:
            out.append("+" + str(len(rest) - MAX_OTHER_EVENTS) + " more")
    if partiful:
        going = sorted((e for e in partiful if not e["pending"]), key=lambda e: e["when"] is None)
        out += ["", "<b>Partiful</b>: " + str(len(going)) + " going" +
                (", " + str(len(partiful) - len(going)) + " pending" if len(partiful) > len(going) else "")]
        for e in going[:MAX_PARTIFUL]:
            out.append(hhmm(e) + " " + C.esc(e["title"][:70]))
        if len(going) > MAX_PARTIFUL:
            out.append("+" + str(len(going) - MAX_PARTIFUL) + " more")
    if due_rows:
        out += ["", "<b>Due</b>"]
        out += ["• " + promise_line(r, today) for r in due_rows[:8]]
    if waiting_rows:
        out += ["", "<b>Waiting on</b>"]
        out += ["• " + promise_line(r, today) for r in waiting_rows[:5]]
    if due_rows or waiting_rows or any(promises_with.values()):
        out += ["", "<i>Reply «done 12» or «drop 12» to close a promise.</i>"]
    return "\n".join(out)


def compose_changes(day: date, added: list, removed: list) -> str | None:
    if not (added or removed):
        return None
    out = ["🔄 <b>Changes since last night</b> · " + day.strftime("%a, %b ") + str(day.day)]
    moved = {t for _, t in added} & {t for _, t in removed}
    for when, title in added:
        tag = " <i>(moved)</i>" if title in moved else " <i>(new)</i>"
        out.append("+ " + when[11:16] + " " + C.esc(title) + tag)
    for when, title in removed:
        if title not in moved:
            out.append("− " + when[11:16] + " " + C.esc(title) + " <i>(cancelled)</i>")
    return "\n".join(out)


# ---------------------------------------------------------------------------- main
def day_meetings(day: date, tz: str, events: list[dict] | None = None):
    own = C.owner()
    owner_emails = {e.lower() for e in own["emails"]}
    evs = todays_events(W.upcoming_events() if events is None else events, day.isoformat(), tz, owner_emails)
    return split_events(evs)


def build(day: date, tz: str, use_promises: bool = True, evening: bool = False) -> str | None:
    own = C.owner()
    meetings, partiful, rest = day_meetings(day, tz)
    reg = C.registry()
    people_of, wanted = {}, []
    for e in meetings:
        pids, known_emails = [], set()
        for a in e["others"]:
            pid = reg.by_identifier("email", a)
            if pid and pid != own["id"]:
                known_emails.add(a)
                if pid not in pids:
                    pids.append(pid)
        e["_known_emails"] = known_emails
        people_of[id(e)] = pids
        if len(e["others"]) <= SMALL_MEETING:
            wanted += [p for p in pids if p not in wanted]
    wanted = wanted[:MAX_CONTEXT_PEOPLE]
    st = C.promises_store.Store()
    promises_with, due_rows, waiting_rows = {}, [], []
    if use_promises:
        for r in st.open(person_ids=wanted):
            promises_with.setdefault(r["person_id"], []).append(r)
        due_rows = st.due_by(day.isoformat(), "i_owe")
        waiting_rows = st.due_by(day.isoformat(), "they_owe")
    health = [] if evening else health_lines(connectors_dir(), datetime.now().astimezone())
    if not (meetings or partiful or rest or due_rows or waiting_rows or health):
        return None
    facts = X.Facts()
    lines = X.context_lines([facts.person(p) for p in wanted], "brief-context")
    return compose(day, tz, meetings, partiful, rest, people_of, lines, promises_with, due_rows, waiting_rows,
                   evening=evening, health=health)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--force", action="store_true", help="ignore the schedule; needs --date (default today)")
    ap.add_argument("--date")
    ap.add_argument("--mode", choices=("morning", "evening", "changes"), default="",
                    help="with --force/--dry-run: which message to build (default: what the schedule says)")
    ap.add_argument("--plan", action="store_true")
    a = ap.parse_args(argv)
    cfg = C.config()
    b = cfg["brief"]
    with C.job_lock("brief"):
        tz = C.resolve_tz(cfg)
        now = C.now_local(tz)
        state = C.read_json(C.STATE / "brief-state.json", {})
        days = state.get("days") or {}
        if state.get("last_day") and state["last_day"] not in days:       # pre-schedule state file
            days[state["last_day"]] = {"mode": "morning"}
        tomorrow = now.date() + timedelta(days=1)
        early = needs_evening(day_meetings(tomorrow, tz)[0], tomorrow, tz, b["time"], int(b["early_margin_min"]))
        if a.plan:
            print(json.dumps({"now": now.isoformat(timespec="minutes"), "tz": tz, "early_tomorrow": early,
                              "action": plan(now, b, days, early)}, default=str))
            return 0
        if a.force or a.dry_run:
            day = date.fromisoformat(a.date) if a.date else now.date()
            mode = a.mode or ("evening" if needs_evening(day_meetings(day, tz)[0], day, tz, b["time"],
                                                         int(b["early_margin_min"])) else "morning")
        else:
            if not b["enabled"]:
                return 0
            p = plan(now, b, days, early)
            if not p:
                return 0
            mode, day = p
        key = day.isoformat()
        if mode == "changes":
            new_sig = signature(day_meetings(day, tz)[0])
            added, removed = diff_signature((days.get(key) or {}).get("sig") or [], new_sig)
            text = compose_changes(day, added, removed)
            if text:
                C.deliver(text, dry_run=a.dry_run, out=a.out, label="brief-changes")
            elif a.dry_run:
                C.deliver("(no changes since last night: nothing sent)", dry_run=True, out=a.out, label="brief-changes")
            record = {**(days.get(key) or {}), "checked": True, "changes_sent": bool(text)}
        else:
            text = build(day, tz, use_promises=cfg["promises"]["enabled"], evening=(mode == "evening"))
            if text is None:
                C.log("brief: empty day, nothing to send")
                if a.dry_run:
                    C.deliver("(no brief: the day is empty)", dry_run=True, out=a.out, label="brief")
            else:
                C.deliver(text, dry_run=a.dry_run, out=a.out, label="brief")
            record = {"mode": mode, "sent": text is not None, "sig": signature(day_meetings(day, tz)[0]),
                      "at": now.isoformat(timespec="minutes")}
        if not a.dry_run:
            days[key] = record
            cutoff = (now.date() - timedelta(days=KEEP_DAYS)).isoformat()
            C.write_json(C.STATE / "brief-state.json", {"days": {k: v for k, v in sorted(days.items()) if k >= cutoff}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
