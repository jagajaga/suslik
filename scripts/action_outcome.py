# SPDX-License-Identifier: AGPL-3.0-only
"""One shape for what an action the apps start is doing, the same for every action (docs/API.md "Action outcomes"):

    {state: queued|running|done|failed, since: epoch|null, at: epoch|null,
     result: {count: int|null, unit: text}|null, reason: text|null}

`since` is when it was asked for or started, `at` when it ended. "done" always carries a result: count 0 means it is
known to have found nothing new, count null that it finished without saying how much (never shown as "nothing new");
"failed" always carries a reason in plain words. Times are epoch seconds, never text: the apps
say them in the phone's own zone.

A run may say what it did with a last line `RESULT <count> <unit>` in its log (`RESULT 12 messages`); read_result
reads it from a scheduler log.

How a run ended, scheduled or asked for now, is `run_end` (a module's `runs[].lastRun`, a connector's `lastRun`):

    {at: epoch, ok: bool, state: done|partial|skipped|failed, reason: text|null, result: {count, unit}|null}

`ok` keeps its old meaning for the apps already out (it ended without an error; a partial run that ended on an error
after doing some of its work is not ok); `state` is what happened. A run says
it did part of its work, or skipped itself on purpose, with a line `partial: <why>` or `skipped: <why>` (the scheduler
keeps them, stack/scheduler/scheduler.py `said`). done: `result` when it said how much (else null: say "Done");
partial: `reason`, and `result` when known; skipped: `reason`, no result; failed: `reason`."""
from __future__ import annotations

import re

STATES = ("queued", "running", "done", "failed")
RESULT_RE = re.compile(r"^RESULT (\d{1,9}) ([a-z][a-z ]{0,23})$")


def _epoch(v) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def make(state: str, *, since=None, at=None, result: dict | None = None, reason: str | None = None) -> dict:
    """The outcome, checked: a done without a result or a failed without a reason is a bug here, never an answer."""
    out = {"state": state, "since": _epoch(since), "at": _epoch(at),
           "result": {"count": None if result["count"] is None else int(result["count"]), "unit": str(result["unit"])}
           if result else None,
           "reason": str(reason) if reason else None}
    problem = check(out)
    if problem:
        raise ValueError(problem)
    return out


def queued(since) -> dict:
    return make("queued", since=since)


def running(since) -> dict:
    return make("running", since=since)


def done(count: int | None, unit: str, *, since=None, at=None) -> dict:
    """Done with what it did; `count` None when the run did not say how much (unknown, not zero)."""
    return make("done", since=since, at=at, result={"count": None if count is None else max(0, int(count)), "unit": unit})


def failed(reason: str, *, since=None, at=None) -> dict:
    return make("failed", since=since, at=at, reason=reason)


def check(o) -> str:
    """'' when `o` is a well-formed outcome; else what is wrong with it (the guard test's rule)."""
    if not isinstance(o, dict) or o.get("state") not in STATES:
        return f"not an outcome: {o!r}"
    r = o.get("result")
    if o["state"] == "done":
        if not isinstance(r, dict) or "count" not in r or not isinstance(r.get("unit"), str) or not r["unit"]:
            return "done without a result"
        c = r["count"]
        if c is not None and (not isinstance(c, int) or isinstance(c, bool) or c < 0):
            return "done without a result"
    if o["state"] == "failed" and not (isinstance(o.get("reason"), str) and o["reason"].strip()):
        return "failed without a reason"
    if o["state"] in ("queued", "running") and o.get("since") is None:
        return f"{o['state']} without since"
    return ""


def read_result(log_text: str) -> dict | None:
    """{count, unit} from the last `RESULT <count> <unit>` line of the newest run in a scheduler log, else None."""
    last = log_text.rsplit(" START ", 1)[-1]
    found = None
    for line in last.splitlines():
        m = RESULT_RE.match(line.strip())
        if m:
            found = {"count": int(m.group(1)), "unit": m.group(2).strip()}
    return found


END_STATES = ("done", "partial", "skipped", "failed")


def _result(r) -> dict | None:
    if not isinstance(r, dict) or not isinstance(r.get("unit"), str) or not r["unit"]:
        return None
    c = r.get("count")
    if not isinstance(c, int) or isinstance(c, bool) or c < 0:
        return None
    return {"count": c, "unit": r["unit"]}


def run_end(at, *, ok: bool, reason: str | None = None, result: dict | None = None, partial: str | None = None,
            skipped: str | None = None) -> dict:
    """How a run ended (the module docstring): `ok` False is failed with `reason`; else skipped, partial or done from
    what the run said about itself."""
    if not ok:
        out = {"at": _epoch(at), "ok": False, "state": "failed", "reason": str(reason or "") or None, "result": None}
    elif skipped:
        out = {"at": _epoch(at), "ok": True, "state": "skipped", "reason": str(skipped), "result": None}
    elif partial:
        out = {"at": _epoch(at), "ok": True, "state": "partial", "reason": str(partial), "result": _result(result)}
    else:
        out = {"at": _epoch(at), "ok": True, "state": "done", "reason": None, "result": _result(result)}
    problem = check_end(out)
    if problem:
        raise ValueError(problem)
    return out


def check_end(o) -> str:
    """'' when `o` is a well-formed run end; else what is wrong with it."""
    if not isinstance(o, dict) or o.get("state") not in END_STATES or o.get("at") is None:
        return f"not a run end: {o!r}"
    has_reason = isinstance(o.get("reason"), str) and bool(o["reason"].strip())
    if o["state"] in ("partial", "skipped", "failed") and not has_reason:
        return f"{o['state']} without a reason"
    if o["state"] == "done" and o.get("reason") is not None:
        return "done with a reason"
    if o["state"] in ("skipped", "failed") and o.get("result") is not None:
        return f"{o['state']} with a result"
    if (o["state"] == "failed" and o.get("ok") is not False) or (o["state"] in ("done", "skipped") and o.get("ok") is not True):
        return "ok and state disagree"           # partial: either (false when it ended on an error after writing some)
    return ""
