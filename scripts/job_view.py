# SPDX-License-Identifier: AGPL-3.0-only
"""What one scheduled job is doing now, in one shape for every place that says it (./install doctor, the apps'
sources, the health monitor), read from the scheduler's files (stack/scheduler/scheduler.py):

    <job>.json     its state: last_start, last_end, running, result, said
    <job>.paused   while a run waits on purpose (a feeder held by the memory cap until it allows):
                   {"until": epoch | null, "why": text}; the run writes it (scripts/feeder-guard.sh feeder_again),
                   the scheduler removes it when a run starts and ends
    heartbeat      the scheduler's last tick (epoch)

    view(state, now, paused=None, heartbeat=None) -> {"status", "mark", "text", "until"}

status is one of never | running | paused | stopped | done | partial | skipped | failed; mark is how ./install doctor
marks it: ok, todo (nothing broken, something to look at: never ran, did part of its work) or FAIL. "running" only while the
scheduler is alive to run it: a run marked running whose scheduler has stopped ticking is "stopped" (no process can
be behind it; the scheduler marks it interrupted when it comes back, and clears a mark no lock holds while it runs).
A run that waits for the cap is "paused" until the time it named. A run that ended well and said `partial: <why>`
(an import that read some of its phones) is "partial", never "failed"."""
from __future__ import annotations

import json
import os
import time

HEARTBEAT_FRESH_S = 10 * 60          # scripts/healthcheck.py calls the scheduler down after the same


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600} h ago" if s >= 7200 else f"{s // 60} min ago"


def at_local(epoch: float, now: float) -> str:
    """A time the owner reads: 21:00 today, else Mon 09:00 within the week, else 14 Dec 09:00."""
    t, n = time.localtime(epoch), time.localtime(now)
    if (t.tm_year, t.tm_yday) == (n.tm_year, n.tm_yday):
        return time.strftime("%H:%M", t)
    return time.strftime("%a %H:%M" if 0 <= epoch - now < 6 * 86400 else "%d %b %H:%M", t)


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def view(state: dict, now: float, paused: dict | None = None, heartbeat: float | None = None) -> dict:
    start = _num(state.get("last_start"))
    if not start:
        return {"status": "never", "mark": "todo", "text": "has not run yet", "until": None}
    when = ago(now - start)
    if state.get("running"):
        if heartbeat is not None and now - heartbeat > HEARTBEAT_FRESH_S:
            return {"status": "stopped", "mark": "FAIL", "until": None,
                    "text": f"not running: its run from {when} stopped with the scheduler ({ago(now - heartbeat)})"}
        if isinstance(paused, dict):
            until = _num(paused.get("until"))
            why = " ".join(str(paused.get("why") or "").split())[:200]
            head = f"paused until {at_local(until, now)}" if until and until > now else "paused"
            return {"status": "paused", "mark": "ok", "until": int(until) if until else None,
                    "text": head + (f" ({why})" if why else "") + f"; started {when}"}
        return {"status": "running", "mark": "ok", "text": f"running since {when}", "until": None}
    result = state.get("result") or "unknown"
    told = state.get("said") if isinstance(state.get("said"), dict) else {}
    if result == "success":
        for kind in ("partial", "skipped"):
            why = " ".join(str(told.get(kind) or "").split())[:300]
            if why:
                return {"status": kind, "mark": "todo", "until": None,
                        "text": f"last run {when}: {why[0].lower()}{why[1:].rstrip('.')}"}
        return {"status": "done", "mark": "ok", "text": f"last run {when}: success", "until": None}
    return {"status": "failed", "mark": "FAIL", "text": f"last run {when}: {result}", "until": None}


def _json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read(state_dir: str, name: str, now: float | None = None) -> dict:
    """view() of one job from the scheduler's directory."""
    now = time.time() if now is None else now
    state = _json(os.path.join(state_dir, f"{name}.json"))
    paused = _json(os.path.join(state_dir, f"{name}.paused"))
    try:
        with open(os.path.join(state_dir, "heartbeat"), encoding="utf-8") as f:
            heartbeat = float(f.read().strip())
    except (OSError, ValueError):
        heartbeat = None
    return view(state if isinstance(state, dict) else {}, now, paused if isinstance(paused, dict) else None, heartbeat)
