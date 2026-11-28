#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The scheduler: runs the jobs of config/jobs.toml, and those generated from the extensions'
descriptions (scripts/jobs.py), inside one container.

It replaces the systemd timers and cron lines of a hand-installed host. Per job it gives what
those gave: the schedule (cron lines or an interval, in OWNER_TZ), one instance at a time, a
log file, a time limit, a random start delay, a catch-up run after downtime, and a failure
record that scripts/healthcheck.py turns into an alert.

    scheduler.py                 run forever
    scheduler.py --once JOB      run one job now, in the foreground; exit with its status
    scheduler.py --list          the jobs this installation would run

State (one JSON per job, plus a heartbeat) lives in $MYBOT_STATE_DIR/scheduler/, logs in
$MYBOT_STATE_DIR/scheduler/logs/. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

ROOT = os.environ.get("MYBOT_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402
import jobs as manifest  # noqa: E402

STATE_DIR = os.path.join(
    os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik"), "scheduler")
LOG_DIR = os.path.join(STATE_DIR, "logs")
HEARTBEAT = os.path.join(STATE_DIR, "heartbeat")
NOTIFY = os.path.join(ROOT, "scripts", "notify-telegram.sh")
LOG_MAX_BYTES = 5_000_000
INTERVAL_SLACK_S = 30
MAX_CATCH_UP_MIN = 10          # after a stall, replay at most this many missed minutes


def state_path(name: str) -> str:
    return os.path.join(STATE_DIR, f"{name}.json")


def read_state(name: str) -> dict:
    try:
        with open(state_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_state(name: str, **fields) -> dict:
    state = {**read_state(name), **fields}
    tmp = state_path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, state_path(name))
    return state


def is_due(job: manifest.Job, minute: dt.datetime, last_start: float | None, now: float) -> bool:
    """Should `job` start at this wall-clock minute? Pure."""
    if job.every:
        # Ticks are a minute apart and a start is never exactly on one: half a minute of slack
        # keeps "every 10m" at ten ticks instead of eleven.
        return last_start is None or now - last_start >= job.every - INTERVAL_SLACK_S
    return job.due(minute)


def missed_while_down(job: manifest.Job, now_local: dt.datetime, last_start: float | None) -> bool:
    """catch_up: a scheduled minute passed after the last start. A job that has never run has
    missed nothing: it waits for its first scheduled time. (Catching it up meant a health
    summary of a stack still starting, and a backup the moment its module was switched on.)"""
    if not job.catch_up or job.every or last_start is None:
        return False
    prev = job.previous_fire(now_local)
    if prev is None:
        return False
    return last_start < prev.timestamp()


def _rotate(path: str) -> None:
    try:
        if os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def run_job(job: manifest.Job, *, delay: float = 0.0, env: dict | None = None) -> str:
    """Run one job to completion. Returns success | failed | timeout | busy."""
    os.makedirs(LOG_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, f"{job.name}.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        log(f"{job.name}: previous run still going; skipped")
        return "busy"
    try:
        if delay:
            time.sleep(delay)
        started = time.time()
        write_state(job.name, last_start=started, running=True)
        log_path = os.path.join(LOG_DIR, f"{job.name}.log")
        _rotate(log_path)
        deadline = started + job.timeout if job.timeout else None
        result, status = "success", 0
        with open(log_path, "ab") as out:
            out.write(f"[{stamp()}] START {job.name}\n".encode())
            out.flush()
            for argv in job.run:
                left = None if deadline is None else max(1.0, deadline - time.time())
                try:
                    proc = subprocess.Popen(
                        argv, cwd=os.path.join(ROOT, job.cwd), stdout=out, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, env=env, start_new_session=True)
                except OSError as e:
                    out.write(f"cannot start {argv[0]}: {e}\n".encode())
                    status = 127
                else:
                    try:
                        status = proc.wait(timeout=left)
                    except subprocess.TimeoutExpired:
                        kill_group(proc)
                        result, status = "timeout", -1
                        break
                if status != 0 and not job.keep_going:
                    result = "failed"
                    break
            out.write(f"[{stamp()}] END {job.name} result={result} status={status}\n".encode())
        write_state(job.name, last_end=time.time(), running=False, result=result, status=status,
                    duration=round(time.time() - started, 1))
        log(f"{job.name}: {result} in {time.time() - started:.0f}s")
        if result != "success" and job.on_failure == "notify":
            notify(f"🛑 {settings.get('BOT_NAME', 'bot')}: job {job.name} {result} "
                   f"(status {status}). Log: {log_path}")
        return result
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def kill_group(proc: subprocess.Popen) -> None:
    """Stop a timed-out command and everything it started (it leads its own session)."""
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue
        except ProcessLookupError:
            return


def notify(msg: str) -> None:
    try:
        subprocess.run([NOTIFY, msg], timeout=60, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        log("notify failed")


def stamp() -> str:
    return dt.datetime.now().strftime("%F %T")


def log(msg: str) -> None:
    print(f"[{stamp()}] {msg}", flush=True)


_pending: set[str] = set()                 # jobs started here that have not finished (delay included)
_pending_guard = threading.Lock()


def start(job: manifest.Job) -> None:
    """Run a job in the background after its random delay. The job's lock is taken only when
    it really runs, so `--once JOB` is not refused while a scheduled start is still waiting."""
    with _pending_guard:
        if job.name in _pending:
            log(f"{job.name}: previous start still waiting or running; skipped")
            return
        _pending.add(job.name)
    delay = random.uniform(0, job.jitter) if job.jitter else 0.0

    def body() -> None:
        try:
            if delay:
                time.sleep(delay)
            run_job(job)
        finally:
            with _pending_guard:
                _pending.discard(job.name)
    threading.Thread(target=body, daemon=True, name=job.name).start()


def current_jobs() -> dict[str, manifest.Job]:
    """The jobs to run now, read again from the settings, the manifest and the registry: a module
    switched on or off (./install module add), an extension switched on or off and a memory source
    paused or resumed in the apps take effect at the next minute, without a restart. A registry that
    cannot be read leaves the manifest's jobs (jobs.running says so once)."""
    settings.reload()
    return manifest.running(set(settings.get_list("MODULES")))


def loop() -> None:
    tz = ZoneInfo(settings.get("OWNER_TZ", "UTC"))
    todo = current_jobs()
    os.makedirs(LOG_DIR, exist_ok=True)
    log(f"scheduler up: {len(todo)} job(s), time zone {tz.key}: {', '.join(todo) or '-'}")
    for name in todo:                      # a run cut off by a restart is not "running" any more
        if read_state(name).get("running"):
            write_state(name, running=False, result="failed", status=-2)
    now_local = dt.datetime.now(tz)
    for job in todo.values():
        if missed_while_down(job, now_local, read_state(job.name).get("last_start")):
            log(f"{job.name}: scheduled time passed while down; catching up")
            start(job)
    last_minute = now_local.replace(second=0, microsecond=0)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        with open(HEARTBEAT, "w") as f:
            f.write(str(int(time.time())))
        try:
            fresh = current_jobs()
        except Exception as e:  # noqa: BLE001 — a file caught half-written: keep the last good set
            log(f"settings or manifest unreadable ({type(e).__name__}); keeping the current jobs")
            fresh = todo
        if set(fresh) != set(todo):
            added = sorted(set(fresh) - set(todo))
            log(f"jobs changed: +{', '.join(added) or '-'} -{', '.join(sorted(set(todo) - set(fresh))) or '-'}")
            for name in added:
                if missed_while_down(fresh[name], dt.datetime.now(tz), read_state(name).get("last_start")):
                    start(fresh[name])
        todo = fresh
        current = dt.datetime.now(tz).replace(second=0, microsecond=0)
        behind = int((current - last_minute).total_seconds() // 60)
        first = max(1, behind - MAX_CATCH_UP_MIN + 1)
        for k in range(first, behind + 1):
            minute = last_minute + dt.timedelta(minutes=k)
            for job in todo.values():
                if is_due(job, minute, read_state(job.name).get("last_start"), time.time()):
                    start(job)
        last_minute = current
        stop.wait(60 - time.time() % 60 + 0.05)
    log("scheduler stopping")


def main(argv: list[str]) -> int:
    all_jobs = manifest.known()
    if argv[:1] == ["--list"]:
        for j in manifest.running(set(settings.get_list("MODULES"))).values():
            print(f"{j.name:22} {j.module:10} {'every %ss' % j.every if j.every else '; '.join(j.cron)}")
        return 0
    if argv[:1] == ["--once"] and len(argv) == 2:
        if argv[1] not in all_jobs:
            print(f"no such job: {argv[1]}", file=sys.stderr)
            return 2
        os.makedirs(LOG_DIR, exist_ok=True)
        return 0 if run_job(all_jobs[argv[1]]) == "success" else 1
    if argv:
        print(__doc__)
        return 2
    loop()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
