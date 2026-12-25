#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's Garmin data for the assistant (skill `garmin`). Read-only towards Garmin: the host's
garmin-sync fetches into the store every 30 minutes; this reads it, analyses it the way the owner's
old Garmin bot did, and keeps his goal, report settings and personal notes.

    garmin.py status                         last sync, days stored, today at a glance
    garmin.py day [YYYY-MM-DD]               every metric for one day (default today)
    garmin.py history <table.column> [--days 30]   values, stats and trend (e.g. sleep_data.sleep_score)
    garmin.py activities [--days 14]         workouts
    garmin.py report [--date D] [--all]      the daily report: rule-based part + which AI parts are due + briefs
    garmin.py context [--date D]             the full data context the AI parts are written from
    garmin.py brief analysis|goal|food       the brief for one AI part
    garmin.py save-report --text-file F [--date D]   keep the report sent (continuity for the next ones)
    garmin.py settings [--goal T] [--goal-days 2,4,6] [--ai-days 3,7] [--time 12:00]
    garmin.py notes [add TEXT | del ID]
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import briefs  # noqa: E402
import garmin_monitor as gm  # noqa: E402

DATA_DIR = os.environ.get("GARMIN_DATA_DIR", "/home/node/.openclaw/garmin")
DB = os.path.join(DATA_DIR, "garmin.sqlite")
SETTINGS = os.path.join(DATA_DIR, "settings.json")
SYNC_STATE = os.path.join(DATA_DIR, "sync-status.json")
# The report's time zone until he sets one: the install's (OWNER_TZ), else the container's (TZ), else UTC.
DEFAULTS = {"goal_text": "", "goal_days": "", "ai_days": "", "message_time": "12:00",
            "tz": os.environ.get("OWNER_TZ") or os.environ.get("TZ") or "UTC"}
TABLES = ["daily_summary", "sleep_data", "heart_rate", "hrv_data", "body_composition", "training_metrics"]


def fail(msg: str) -> None:
    print(f"error: {msg}")
    sys.exit(1)


def con() -> sqlite3.Connection:
    if not os.path.exists(DB):
        fail(f"no Garmin data yet ({DB}); the host's garmin-sync has not run")
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA busy_timeout = 30000")
    return c


def settings() -> dict:
    try:
        with open(SETTINGS) as f:
            return {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save_settings(s: dict) -> None:
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS)


def days_of(spec: str) -> list[int]:
    return sorted({int(x) for x in str(spec or "").replace(" ", "").split(",") if x.isdigit() and 1 <= int(x) <= 7})


DOW = [""] + list(calendar.day_abbr)        # 1 = Monday ... 7 = Sunday, as the settings number them


def row(c: sqlite3.Connection, table: str, date: str) -> dict:
    cur = c.execute(f"SELECT * FROM {table} WHERE date = ?", (date,))
    r = cur.fetchone()
    if not r:
        return {}
    return {k[0]: v for k, v in zip(cur.description, r) if v is not None and k[0] not in ("date", "fetched_at")}


def cmd_status(_a) -> None:
    c = con()
    lo, hi, n = c.execute("SELECT min(date), max(date), count(*) FROM daily_summary").fetchone()
    try:
        with open(SYNC_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    print(f"store: {n} days, {lo} .. {hi}")
    if st:
        print(f"last sync: {st.get('at', '?')} ({st.get('result', '?')}); last success: {st.get('last_ok', '?')}")
    today = datetime.now().strftime("%Y-%m-%d")
    for t in ("daily_summary", "sleep_data", "heart_rate", "hrv_data"):
        r = row(c, t, today)
        if r:
            print(f"{t}: " + ", ".join(f"{k}={v}" for k, v in list(r.items())[:10]))
    s = settings()
    print(f"goal: {s['goal_text'] or '-'}; report at {s['message_time']} {s['tz']}; "
          f"AI analysis on {','.join(DOW[d] for d in days_of(s['ai_days'])) or '-'}; "
          f"goal coaching on {','.join(DOW[d] for d in days_of(s['goal_days'])) or '-'}")


def cmd_day(a) -> None:
    c = con()
    d = a.date or datetime.now().strftime("%Y-%m-%d")
    out = {t: row(c, t, d) for t in TABLES}
    out["activities"] = [dict(zip(("name", "type", "distance_m", "duration_s", "calories", "avg_hr", "max_hr", "training_effect"), r))
                         for r in c.execute("SELECT name, type_key, distance_m, duration_s, calories, avg_hr, max_hr, training_effect "
                                            "FROM activities WHERE date = ? ORDER BY activity_id", (d,))]
    out["naps"] = gm.naps_for(c, [d])     # daytime sleep on this date; sleep_data is the night only
    print(json.dumps({"date": d, **out}, ensure_ascii=False, indent=1))


def cmd_history(a) -> None:
    table, _, column = a.metric.partition(".")
    if table not in TABLES + ["activities"] or not column.replace("_", "").isalnum():
        fail(f"metric is <table>.<column>, table one of {', '.join(TABLES)}")
    c = con()
    cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    if column not in cols:
        fail(f"{table} has: {', '.join(x for x in cols if x not in ('date', 'fetched_at'))}")
    since = (datetime.now() - timedelta(days=a.days)).strftime("%Y-%m-%d")
    rows = c.execute(f"SELECT date, {column} FROM {table} WHERE date >= ? AND {column} IS NOT NULL ORDER BY date", (since,)).fetchall()
    vals = [v for _, v in rows if isinstance(v, (int, float))]
    for d, v in rows:
        print(f"{d}  {v}")
    if vals:
        st = gm.calc_stats(vals)
        print(f"-- n={len(vals)} " + " ".join(f"{k}={round(v, 2) if isinstance(v, float) else v}" for k, v in st.items())
              + f" trend {gm.trend_arrow(vals)}")


def cmd_activities(a) -> None:
    c = con()
    since = (datetime.now() - timedelta(days=a.days)).strftime("%Y-%m-%d")
    for r in c.execute("SELECT date, name, type_key, distance_m, duration_s, calories, avg_hr, training_effect FROM activities "
                       "WHERE date >= ? ORDER BY date, activity_id", (since,)):
        d, name, typ, dist, dur, kcal, hr, te = r
        print(f"{d}  {name} ({typ})  {round((dist or 0) / 1000, 2)} km  {round((dur or 0) / 60)} min  {kcal or '-'} kcal  avg HR {hr or '-'}  TE {te or '-'}")


def notes_rows(c) -> list:
    return c.execute("SELECT id, note, added_at FROM user_notes ORDER BY added_at DESC").fetchall()


def brief(kind: str, c) -> str:
    s = settings()
    if kind == "analysis":
        return briefs.ANALYSIS
    if kind == "goal":
        return briefs.GOAL_COACH.replace("{goal}", s["goal_text"] or "(no goal set)")
    if kind == "food":
        goal_line = f"The user's goal: {s['goal_text']}" if s["goal_text"] else "No specific goal set."
        return briefs.FOOD.replace("{goal_line}", goal_line)
    fail("brief is analysis, goal or food")
    return ""


def suslik_md(text: str) -> str:
    """The old bot wrote Telegram's *bold*; Suslik reads markdown, where that is italics."""
    return re.sub(r"(?<![*\w])\*([^*\n]+?)\*(?![*\w])", r"**\1**", text)


def cmd_report(a) -> None:
    c = con()
    today = a.date or datetime.now().strftime("%Y-%m-%d")
    s = settings()
    dow = datetime.strptime(today, "%Y-%m-%d").isoweekday()
    want_ai = a.all or dow in days_of(s["ai_days"])
    want_goal = bool(s["goal_text"]) and (a.all or dow in days_of(s["goal_days"]))
    print("=== RULE-BASED REPORT (send as it is, first) ===")
    try:
        print(suslik_md(gm.analyse_and_recommend(c, today)))
    except Exception as e:  # noqa: BLE001 — a day with gaps (mid-sync, watch not worn) must not stop the report
        print(f"(the rule-based part could not be built: {type(e).__name__}: {e}; write the report from these numbers)")
        cmd_day(argparse.Namespace(date=today))
    print()
    print(f"=== DUE TODAY ({DOW[dow]}): AI analysis {'YES' if want_ai else 'no'}; goal coaching {'YES' if want_goal else 'no'} ===")
    if want_ai or want_goal:
        print(gm._build_time_context(datetime.now()))
        print("\n=== DATA CONTEXT ===")
        print(gm.build_ai_context(c, today))
        notes = notes_rows(c)
        print("\n=== PERSONAL NOTES ===")
        print("\n".join(f"- [{n[2][:10]}] {n[1]}" for n in notes) or "None")
    if want_ai:
        print("\n=== BRIEF: AI HEALTH ANALYSIS (write it, append under the exact heading **🤖 AI HEALTH ANALYSIS**) ===")
        print(brief("analysis", c))
    if want_goal:
        print(f"\n=== BRIEF: GOAL COACH (write it, append under the exact heading **🎯 GOAL COACH**) — goal: {s['goal_text']} ===")
        print(brief("goal", c))


def cmd_context(a) -> None:
    c = con()
    print(gm.build_ai_context(c, a.date or datetime.now().strftime("%Y-%m-%d")))


def cmd_brief(a) -> None:
    print(brief(a.kind, con()))


def cmd_save_report(a) -> None:
    with open(a.text_file) as f:
        text = f.read()
    c = con()
    d = a.date or datetime.now().strftime("%Y-%m-%d")
    c.execute("INSERT OR REPLACE INTO recommendations_log VALUES (?, ?, ?)", (d, text, datetime.now().isoformat()))
    c.commit()
    print(f"saved the report for {d}")


def cmd_settings(a) -> None:
    s = settings()
    changed = False
    if a.goal is not None:
        s["goal_text"] = a.goal.strip(); changed = True
    for key, val in (("goal_days", a.goal_days), ("ai_days", a.ai_days)):
        if val is not None:
            s[key] = ",".join(str(d) for d in days_of(val)); changed = True
    if a.time is not None:
        try:
            datetime.strptime(a.time, "%H:%M")
        except ValueError:
            fail("time is HH:MM")
        s["message_time"] = a.time; changed = True
    if changed:
        save_settings(s)
        print("saved")
    print(json.dumps(s, ensure_ascii=False))


def cmd_notes(a) -> None:
    c = con()
    if a.action == "add":
        text = " ".join(a.rest).strip()
        if not text:
            fail("notes add <text>")
        c.execute("INSERT INTO user_notes (note, added_at) VALUES (?, ?)", (text, datetime.now().isoformat()))
        c.commit()
    elif a.action == "del":
        if not a.rest or not a.rest[0].isdigit():
            fail("notes del <id>")
        c.execute("DELETE FROM user_notes WHERE id = ?", (int(a.rest[0]),))
        c.commit()
    for n in notes_rows(c):
        print(f"{n[0]}  [{n[2][:10]}] {n[1]}")


def main() -> None:
    p = argparse.ArgumentParser(description="The owner's Garmin data")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    x = sub.add_parser("day"); x.add_argument("date", nargs="?"); x.set_defaults(fn=cmd_day)
    x = sub.add_parser("history"); x.add_argument("metric"); x.add_argument("--days", type=int, default=30); x.set_defaults(fn=cmd_history)
    x = sub.add_parser("activities"); x.add_argument("--days", type=int, default=14); x.set_defaults(fn=cmd_activities)
    x = sub.add_parser("report"); x.add_argument("--date"); x.add_argument("--all", action="store_true"); x.set_defaults(fn=cmd_report)
    x = sub.add_parser("context"); x.add_argument("--date"); x.set_defaults(fn=cmd_context)
    x = sub.add_parser("brief"); x.add_argument("kind", choices=["analysis", "goal", "food"]); x.set_defaults(fn=cmd_brief)
    x = sub.add_parser("save-report"); x.add_argument("--text-file", required=True); x.add_argument("--date"); x.set_defaults(fn=cmd_save_report)
    x = sub.add_parser("settings"); x.add_argument("--goal"); x.add_argument("--goal-days"); x.add_argument("--ai-days"); x.add_argument("--time")
    x.set_defaults(fn=cmd_settings)
    x = sub.add_parser("notes"); x.add_argument("action", nargs="?", choices=["list", "add", "del"], default="list"); x.add_argument("rest", nargs="*")
    x.set_defaults(fn=cmd_notes)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
