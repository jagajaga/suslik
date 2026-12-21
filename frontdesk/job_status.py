# SPDX-License-Identifier: AGPL-3.0-only
"""When each of circles' scheduled jobs last ran and last succeeded: `jobs/<job>.json`, written by what starts the job
(scripts/circles-jobs.sh, scripts/experimental.py), read by desk-core for the owner's apps and by `./install doctor
circles`, so a job that stopped is seen. Standard library only: it also runs on the host.

    {"v": 1, "job": NAME, "at": ms, "rc": exit code, "ok_at": ms | null, "late_after_s": s | null, "why": text,
     "failed_at": ms | null, "failure": text}

`at` is the last run, `ok_at` the last one that did what was due (exit 0; a look that found nothing to do is one),
`failed_at` and `failure` the last failure, kept after the job recovers. A run that was skipped (2) or signed nothing
because it waits for something (4) is neither: it moves only `at`, and `why` says what it waits for. A job that cannot
even start writes nothing, so it is the age of `ok_at`, or no file at all, that raises the alarm.

    python3 frontdesk/job_status.py write CIRCLES_DIR JOB RC [OUTPUT_FILE]   the run's output, for its last own line;
                                                                             prints "news" when the log should have it
    python3 frontdesk/job_status.py show CIRCLES_DIR                         a line per job; exit 1 if one is failed, late or
                                                                             never ran, or a calendar is missing
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

SKIPPED, WAITING = 2, 4   # not started (too little memory, desk-core is down); ran, but an input or a signature is missing
# job -> after how many seconds without a success it is late (None: it runs only when there is something to do, and
# desk-dirty, which starts it, is what shows that it would run). The calendar's is the day signer's own limit.
JOBS = {"desk-dirty": 300, "desk-export": 1800, "draft-check": None, "calendar-horizon": 3 * 3600,
        "registry-names": 3 * 3600}
OK, FAILED, WAITS, LATE, NEVER, IDLE = "ok", "failed", "waiting", "late", "never", "idle"


def _read(circles_dir: str, job: str) -> dict | None:
    try:
        with open(os.path.join(circles_dir, "jobs", f"{job}.json"), encoding="utf-8") as f:
            r = json.load(f)
        int(r["at"]), int(r["rc"]), r["ok_at"] is None or int(r["ok_at"])
        return r
    except (OSError, ValueError, KeyError, TypeError):
        return None


def why(job: str, rc: int, output: str) -> str:
    """The last line the job itself wrote (`<job>: ...`), else its exit code: never a traceback, which could quote data."""
    if rc == 0:
        return ""
    own = [line[len(job) + 2:].strip() for line in output.splitlines() if line.startswith(f"{job}: ")]
    return (own[-1] if own else {124: "timed out", 137: "killed (its time or its memory)"}.get(rc, f"exit {rc}"))[:200]


def write(circles_dir: str, job: str, rc: int, output: str = "", now_ms: int | None = None) -> dict:
    if job not in JOBS:
        raise ValueError(f"not a job of circles: {job}")
    now = now_ms or int(time.time() * 1000)
    before = _read(circles_dir, job)
    row = {"v": 1, "job": job, "at": now, "rc": rc, "ok_at": now if rc == 0 else (before or {}).get("ok_at"),
           "late_after_s": JOBS[job], "why": why(job, rc, output)}
    failed = rc not in (0, SKIPPED, WAITING)
    row["failed_at"] = now if failed else (before or {}).get("failed_at")
    row["failure"] = row["why"] if failed else str((before or {}).get("failure") or "")
    d = os.path.join(circles_dir, "jobs")
    os.makedirs(d, mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(row, f, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(d, f"{job}.json"))
    return row


def rows(circles_dir: str, now_ms: int) -> list[dict]:
    """Every job, always: {job, state, at, ok_at, late_after_s, why, failed_at, failure}. `failed`: the last run
    failed, even while the last success is recent. `late`: no success for too long, whatever the last run said.
    `waiting`: the last run waits for something, and is not late yet. `never`: no run was ever seen, which is as bad
    as late. `idle`: a job that runs only when there is something to do, and there has been nothing (desk-export before the
    owner set circles up)."""
    out = []
    for job, late in JOBS.items():
        r = _read(circles_dir, job)
        if r is None:
            # an installation with the link-people job gets the names from it, with no file here
            if job == "registry-names" and os.path.exists(os.path.join(circles_dir, "registry", "names.json")):
                continue
            due = late is not None and (job != "desk-export" or
                                        os.path.exists(os.path.join(circles_dir, "anchor", "genesis.cbor")))
            r, state = {}, NEVER if due else IDLE
        else:
            # a time ahead of this clock proves nothing
            behind = late is not None and (r["ok_at"] is None or
                                           not -60_000 <= now_ms - int(r["ok_at"]) <= late * 1000)
            rc = int(r["rc"])
            state = FAILED if rc not in (0, SKIPPED, WAITING) else LATE if behind else WAITS if rc else OK
        out.append({"job": job, "state": state, "at": r.get("at"), "ok_at": r.get("ok_at"), "late_after_s": late,
                    "why": str(r.get("why") or ""), "failed_at": r.get("failed_at"),
                    "failure": str(r.get("failure") or "")})
    return out


def line(row: dict, now_ms: int) -> str:
    def ago(t) -> str:
        return f"{max(0, now_ms - int(t)) // 60000} min ago"
    if row["state"] == NEVER:
        return f"{row['job']}: has never run"
    if row["state"] == IDLE:
        return f"{row['job']}: nothing to do so far"
    out = f"{row['job']}: {row['state']}" + (f", {row['why']}" if row["why"] else "")
    out += "; never succeeded" if row["ok_at"] is None else f"; last succeeded {ago(row['ok_at'])}"
    if row["failed_at"] and row["state"] != FAILED:
        out += f"; last failed {ago(row['failed_at'])}: {row['failure']}"
    return out


def fine(row: dict) -> bool:
    return row["state"] in (OK, WAITS, IDLE)


def incomplete(circles_dir: str, now_ms: int) -> list[str]:
    """A line for each calendar or account the main instance's export lacks (scripts/desk-inputs.py): an experimental
    instance only, and only for who runs this on the host. The names are in no answer to an app (rows)."""
    try:
        with open(os.path.join(circles_dir, "calendar", "incomplete.json"), encoding="utf-8") as f:
            got = json.load(f)
        when = lambda ms: time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))         # noqa: E731
        out = [f"calendar account {a} did not answer in the main instance's export: the last copy stays, and nothing is "
               "drafted once it is 3 h old" for a in got["accounts"]]
        out += [f"calendar {c['name']} ({c['account']}) is missing from the main instance's export since {when(c['since'])}: "
                f"the last copy stays for 3 h, then every day is flagged until it is back or {when(c['until'])}"
                for c in got["calendars"] if c["until"] > now_ms]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        return ["what the main instance's calendar export lacks cannot be read"]
    return out + ["if it was removed on purpose: python3 scripts/experimental.py accept-calendars"] if out else []


def main(argv: list[str]) -> int:
    if len(argv) in (4, 5) and argv[0] == "write":
        text = ""
        if len(argv) == 5:
            with open(argv[4], encoding="utf-8", errors="replace") as f:
                text = f.read()[-20_000:]
        before = _read(argv[1], argv[2])
        row = write(argv[1], argv[2], int(argv[3]), text)
        # for the log: a run that worked is news only where it did something, trouble only when it is new
        if (before or {}).get("rc") != row["rc"] or (before or {}).get("why") != row["why"] or (row["rc"] == 0 and text):
            print("news")
        return 0
    if len(argv) == 2 and argv[0] == "show":
        now = int(time.time() * 1000)
        got = rows(argv[1], now)
        for r in got:
            print(line(r, now))
        lacks = incomplete(argv[1], now)
        print("".join(x + "\n" for x in lacks), end="")
        return 0 if all(fine(r) for r in got) and not lacks else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
