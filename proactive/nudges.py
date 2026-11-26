#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Weekly relationship nudges: at most 3 people the owner used to talk to regularly and hasn't in a while,
each with a one-line context. People = people-registry persons; groups, bots, service accounts and the
owner are excluded; someone suggested recently isn't suggested again for 8 weeks.

Interaction history: private Telegram chats (vault), private WhatsApp chats, recorded meetings and small
past calendar meetings — per registry person, per month.

Runs hourly (proactive-nudges.timer); sends once per ISO week inside the window starting at the configured
local day/time (default Sunday 18:00).

  nudges.py [--dry-run] [--out FILE] [--force]
"""
import argparse
import math
import sys
from collections import defaultdict
from datetime import date, timedelta

import common as C
import context as X
import world as W

QUIET_DAYS = int(C.settings.get("NUDGE_QUIET_DAYS") or 60)        # silent at least this long
MAX_SILENCE_DAYS = 730     # longer than this: the relationship has moved on, don't nag
HISTORY_DAYS = 548         # judge "regular" over the 18 months before the silence started
MIN_ACTIVE_MONTHS = 5      # months with a two-way exchange (or a meeting)
MIN_MESSAGES = 40
RENUDGE_DAYS = int(C.settings.get("NUDGE_RENUDGE_DAYS") or 56)
SMALL_MEETING = 6          # calendar events up to this many attendees count as a meeting with them
MEETING_WEIGHT = 10        # a recorded/calendar meeting counts like this many messages


class Stats:
    """pid -> month -> [mine, theirs, meetings]; pid -> last interaction date; pid -> channels."""

    def __init__(self):
        self.months = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
        self.last = {}
        self.channel = defaultdict(set)
        self.labels = defaultdict(set)    # chat titles etc. (for bot detection)

    def add(self, pid, day: str, mine=0, theirs=0, meetings=0, channel=""):
        if not pid or not day:
            return
        m = self.months[pid][day[:7]]
        m[0] += mine
        m[1] += theirs
        m[2] += meetings
        if day > self.last.get(pid, ""):
            self.last[pid] = day
        if channel:
            self.channel[pid].add(channel)


# ---------------------------------------------------------------------------- selection (pure)
def month_range(start: date, end: date) -> set:
    out, y, m = set(), start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.add("%04d-%02d" % (y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def candidate(months: dict, last: str, today: date):
    """(score, active_months, total, gap_days) if this person qualifies for a nudge, else None."""
    if not last:
        return None
    last_d = date.fromisoformat(last)
    gap = (today - last_d).days
    if gap < QUIET_DAYS or gap > MAX_SILENCE_DAYS:
        return None
    window = month_range(last_d - timedelta(days=HISTORY_DAYS), last_d)
    active, total = 0, 0
    for mon, (mine, theirs, meets) in months.items():
        if mon not in window:
            continue
        if (mine > 0 and theirs > 0) or meets > 0:
            active += 1
        total += mine + theirs + MEETING_WEIGHT * meets
    if active < MIN_ACTIVE_MONTHS or total < MIN_MESSAGES:
        return None
    return (active * math.log10(10 + total), active, total, gap)


def select(stats: Stats, today: date, exclude: set, recently: dict, k: int = 3) -> list[tuple]:
    out = []
    for pid, months in stats.months.items():
        if pid in exclude:
            continue
        when = recently.get(pid)
        if when and (today - date.fromisoformat(when)).days < RENUDGE_DAYS:
            continue
        labels = stats.labels.get(pid, ())
        if any("@" in (lbl or "") for lbl in labels):
            continue                              # people known only by an address
        c = candidate(months, stats.last.get(pid, ""), today)
        if c:
            out.append((c[0], pid, c))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [(pid, c) for _, pid, c in out[:k]]


# ---------------------------------------------------------------------------- gather
def gather(facts: X.Facts) -> Stats:
    st = Stats()
    reg = C.registry()
    me = facts.owner["id"]
    bots = W.telegram_bots()
    for cid, chat in facts.chats.items():
        if cid in W.SERVICE_TG or cid == C.OWNER_TG_ID or cid in bots:
            continue                              # Telegram's own accounts, the owner, bots and services
        pid = reg.by_identifier("tg", cid)
        if not pid or pid == me:
            continue
        st.labels[pid].add(chat["title"])
        for mon, (mine, theirs) in W.monthly_counts(chat, facts.owner_names).items():
            st.add(pid, mon + "-01", mine, theirs, channel="Telegram")
        last = W.last_messages(chat, 1)
        if last:
            st.add(pid, last[-1]["at"][:10], channel="Telegram")
    jid_pid = {}
    for r in W.whatsapp_messages():
        jid = r["jid"]
        if jid not in jid_pid:
            jid_pid[jid] = W.wa_person(jid)
        pid = jid_pid[jid]
        if not pid or pid == me:
            continue
        st.labels[pid].add(r.get("chat") or "")
        mine = 1 if r.get("from_me") else 0
        st.add(pid, W.wa_at(r)[:10], mine, 1 - mine, channel="WhatsApp")
    for m in facts.meetings:
        for pid in m["people"]:
            st.add(pid, m["date"], meetings=1, channel="meeting")
    today = C.now_local(C.resolve_tz()).date().isoformat()
    for email, events in W.past_calendar_contacts().items():
        pid = reg.by_identifier("email", email)
        if pid and pid != me:
            for d, n in events:
                if d > today:
                    continue                      # upcoming: only what already happened counts
                # small meetings build the relationship; any shared meeting ends the silence
                st.add(pid, d, meetings=1 if n <= SMALL_MEETING else 0, channel="calendar")
    for pid in list(st.months):
        p = reg.person(reg.resolve(pid) or pid)
        if p is not None:
            st.labels[pid].add(p["display_name"])
    return people_only(st, reg)


def people_only(st: Stats, reg) -> Stats:
    """Only people are suggested: a record the owner marked as not a person (a bot, a channel, a group, junk) is dropped."""
    for pid in [p for p in st.months if not reg.is_person(p)]:
        for d in (st.months, st.last, st.channel, st.labels):
            d.pop(pid, None)
    return st


def compose(picks: list[tuple], lines: dict, stats: Stats, today: date) -> str | None:
    if not picks:
        return None
    out = ["👋 <b>Reconnect?</b> People you used to talk to often and haven't lately:", ""]
    for pid, (_, active, total, gap) in picks:
        months = gap // 30
        silent = (str(months) + " months") if months >= 2 else (str(gap) + " days")
        out.append("• <b>" + C.esc(C.person_name(pid)) + "</b> — quiet for " + silent +
                   " (last " + stats.last[pid] + ")")
        out.append("   " + C.esc(lines.get(pid, "")))
    out += ["", "<i>«never suggest NAME» or «no nudges» if this isn't useful.</i>"]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    cfg = C.config()
    with C.job_lock("nudges"):
        tz = C.resolve_tz(cfg)
        now = C.now_local(tz)
        today = now.date()
        week = "%d-W%02d" % today.isocalendar()[:2]
        state = C.read_json(C.STATE / "nudges-state.json", {})
        if not (a.force or a.dry_run):
            if not cfg["nudges"]["enabled"] or state.get("last_week") == week:
                return 0
            if C.DAYS_INDEX[cfg["nudges"]["day"]] != today.weekday() or not C.due_window(now, cfg["nudges"]["time"]):
                return 0
        facts = X.Facts()
        stats = gather(facts)
        exclude = set(cfg.get("nudge_exclude") or []) | {facts.owner["id"]}
        picks = select(stats, today, exclude, state.get("history") or {}, int(cfg["nudges"].get("max") or 3))
        flist = []
        for pid, _ in picks:
            f = facts.person(pid, n_msgs=20)
            f["last_interaction"] = stats.last[pid]
            f["channels"] = sorted(stats.channel[pid])
            flist.append(f)
        lines = X.context_lines(flist, "nudge-context",
                                "\nThese people have gone quiet; end the line with what they last discussed.")
        text = compose(picks, lines, stats, today)
        if text is None:
            C.log("nudges: nobody to suggest")
            if a.dry_run:
                C.deliver("(no nudges this week)", dry_run=True, out=a.out, label="nudges")
        else:
            C.deliver(text, dry_run=a.dry_run, out=a.out, label="nudges")
        if not a.dry_run:
            hist = dict(state.get("history") or {})
            for pid, _ in picks:
                hist[pid] = today.isoformat()
            C.write_json(C.STATE / "nudges-state.json", {"last_week": week, "history": hist})
    return 0


if __name__ == "__main__":
    sys.exit(main())
