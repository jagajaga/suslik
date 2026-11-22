#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""After-meeting digest: when meeting-sync finishes a NEW recording, file its follow-ups as promises and
send one short "Decided / You owe / They owe" message (only if any of the three is non-empty).

meeting-sync itself sends the audio + PDF with a caption; this runs on the bot side (every 10 min) and
never touches meeting-sync. "New" = a job id AND an audio sha256 never seen before, so re-runs and
re-uploads stay silent. The first run only records what already exists (baseline) and sends nothing.

  digest.py [--dry-run] [--jobs ID,ID] [--out-dir DIR] [--baseline]
"""
import argparse
import sys
import time
from datetime import date
from pathlib import Path

import common as C
import promises_sync as P
import world as W

MESSAGE_MAX_AGE_DAYS = 7        # older recordings uploaded late: file promises, no message
PROMISE_MAX_AGE_DAYS = 45       # older still: neither
WAIT_FOR_MSYNC_S = 2 * 3600     # let meeting-sync's own message go first


def compose(m: dict, decisions: list[str], mine: list[dict], theirs: list[dict], today: str) -> str | None:
    if not (decisions or mine or theirs):
        return None
    out = ["📝 <b>" + C.esc(m["title"]) + "</b> · " + C.esc(m["date"])]

    def tag(r):
        return ("#" + str(r["id"]) + " ") if r.get("id") else ""

    def due(r):
        return (" — by " + r["due"]) if r.get("due") else ""

    if decisions:
        out += ["", "<b>Decided</b>"] + ["• " + C.esc(d[:200]) for d in decisions[:4]]
    if mine:
        out += ["", "<b>You owe</b>"]
        out += ["• " + tag(r) + C.esc(r["text"]) + ((" (" + C.esc(r["person_name"]) + ")") if r.get("person_name") else "")
                + due(r) for r in mine[:6]]
    if theirs:
        out += ["", "<b>They owe</b>"]
        out += ["• " + tag(r) + ((C.esc(r["person_name"]) + ": ") if r.get("person_name") else "") + C.esc(r["text"])
                + due(r) for r in theirs[:6]]
    if mine or theirs:
        out += ["", "<i>Tracked as promises — reply «done N» / «drop N».</i>"]
    return "\n".join(out)


def is_new(m: dict, seen: dict) -> bool:
    return m["id"] not in seen and (not m["sha"] or m["sha"] not in set(seen.values()))


def age_days(m: dict, today: str) -> int:
    try:
        return (date.fromisoformat(today) - date.fromisoformat(m["date"])).days
    except ValueError:
        return 10 ** 6


def process(m: dict, st, today: str, *, dry: bool, use_promises: bool) -> str | None:
    """Extract + store follow-ups; returns the message (or None)."""
    items = P.extract_meeting(m) if (m["action_items"] and use_promises) else []
    rows = P.store_meeting(st, m, items, dry=dry, today=today) if items else []
    if dry:   # show the ids the rows already have (if a real run stored them before)
        for r in rows:
            got = st.db.execute("SELECT id FROM promise WHERE source_kind=? AND source_key=?",
                                (r["source_kind"], r["source_key"])).fetchone()
            r["id"] = got["id"] if got else None
    mine = [r for r in rows if r["direction"] == "i_owe"]
    theirs = [r for r in rows if r["direction"] == "they_owe"]
    decisions = [str(d) for d in m["decisions"] if str(d).strip()]
    return compose(m, decisions, mine, theirs, today)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jobs", default="", help="comma-separated job ids to digest regardless of state")
    ap.add_argument("--out-dir")
    ap.add_argument("--baseline", action="store_true", help="mark every finished job as seen, send nothing")
    a = ap.parse_args(argv)
    cfg = C.config()
    with C.job_lock("digest"):
        tz = C.resolve_tz(cfg)
        today = C.now_local(tz).date().isoformat()
        st = C.promises_store.Store()
        state_path = C.STATE / "digest-state.json"
        state = C.read_json(state_path, None)
        meetings = W.all_meetings()

        if a.jobs:
            want = [j.strip() for j in a.jobs.split(",") if j.strip()]
            by_id = {m["id"]: m for m in meetings}
            for j in want:
                m = by_id.get(j)
                if not m:
                    C.log("no finished job " + j)
                    continue
                text = process(m, st, today, dry=a.dry_run, use_promises=True)
                out = str(Path(a.out_dir or (Path.home() / "proactive-samples")) / ("digest-" + j + ".txt"))
                if a.dry_run:
                    C.deliver(text or "(no digest: nothing decided or owed)", dry_run=True, out=out,
                              label="digest " + j)
                elif text:
                    C.deliver(text, dry_run=False, out=None, label="digest " + j)
            return 0

        if state is None or a.baseline:
            seen = {m["id"]: m["sha"] for m in meetings}
            if not a.dry_run:
                C.write_json(state_path, {"seen": seen, "baseline_at": time.time()})
            C.log("digest: baseline of " + str(len(seen)) + " finished meetings")
            return 0
        if not cfg["digest"]["enabled"] and not a.dry_run:
            return 0

        seen = state.get("seen") or {}
        now = time.time()
        for m in sorted(meetings, key=lambda x: x["received_at"]):
            if not is_new(m, seen):
                continue
            if not m["sent"] and now - float(m["received_at"] or now) < WAIT_FOR_MSYNC_S:
                continue                                  # meeting-sync hasn't posted yet
            age = age_days(m, today)
            text = None
            if age <= PROMISE_MAX_AGE_DAYS:
                try:
                    text = process(m, st, today, dry=a.dry_run, use_promises=cfg["promises"]["enabled"])
                except C.LLMUnavailable as e:
                    C.log("digest " + m["id"] + ": LLM unavailable (" + str(e) + "), retry next run")
                    continue
            if text and age <= MESSAGE_MAX_AGE_DAYS:
                C.deliver(text, dry_run=a.dry_run, out=None if not a.out_dir else
                          str(Path(a.out_dir) / ("digest-" + m["id"] + ".txt")), label="digest " + m["id"])
            seen[m["id"]] = m["sha"]
            if not a.dry_run:
                C.write_json(state_path, {**state, "seen": seen})
    return 0


if __name__ == "__main__":
    sys.exit(main())
