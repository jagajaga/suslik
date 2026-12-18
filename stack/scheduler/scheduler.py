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
import re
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
import owner_zone  # noqa: E402

STATE_DIR = os.path.join(
    os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik"), "scheduler")
LOG_DIR = os.path.join(STATE_DIR, "logs")
HEARTBEAT = os.path.join(STATE_DIR, "heartbeat")
NOTIFY = os.path.join(ROOT, "scripts", "notify-telegram.sh")
LOG_MAX_BYTES = 5_000_000
INTERVAL_SLACK_S = 30
MAX_CATCH_UP_MIN = 10          # after a stall, replay at most this many missed minutes
# A run a server update cut off (the scheduler restarted under it, or Docker went away under its containers) is
# "interrupted", not "failed", and starts again soon instead of at its next scheduled time (a day away for most):
# after RESTART_RETRY_S when the scheduler itself restarted, RETRY_AFTER_S when Docker dropped it; at most
# MAX_RETRIES times in a row. 2026-12-02: telegram-backup cut off at 12:21 by an update would have waited a day.
RESTART_RETRY_S = 120
RETRY_AFTER_S = 600
MAX_RETRIES = 2
# What the docker CLI prints when the daemon (or the stack's docker-proxy) goes away under a running container:
# the update restarting them, not the job failing.
UPDATE_SIGNS = (b"error waiting for container: unexpected EOF", b"Cannot connect to the Docker daemon",
                b"error during connect:")


# What a run says about itself, as lines of its own output (scripts/action_outcome.py, docs/API.md "Action outcomes"):
#   RESULT <count> <unit>   what it did ("RESULT 12 message")
#   partial: <why>          it did part of its work; why, in plain words ("2 of 5 accounts could not be read.")
#   skipped: <why>          it did nothing this time, on purpose; why ("The backup is paused: resume it first.")
RESULT_LINE = re.compile(rb"^RESULT (\d{1,9}) ([a-z][a-z ]{0,23})$")
SAID_LINE = re.compile(rb"^(partial|skipped): (\S.{0,299})$")


def said(output: bytes) -> dict:
    """{result: {count, unit} | None, partial: why | None, skipped: why | None} from a run's own output (the last
    line of each kind wins)."""
    out: dict = {"result": None, "partial": None, "skipped": None}
    for line in output.splitlines():
        line = line.strip()
        if m := RESULT_LINE.match(line):
            out["result"] = {"count": int(m.group(1)), "unit": m.group(2).decode().strip()}
        elif m := SAID_LINE.match(line):
            out[m.group(1).decode()] = m.group(2).decode("utf-8", "replace").strip()
    return out


def state_path(name: str) -> str:
    return os.path.join(STATE_DIR, f"{name}.json")


def read_state(name: str) -> dict:
    try:
        with open(state_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def paused_path(name: str) -> str:
    """Where a run that waits on purpose says until when (scripts/job_view.py; the run gets it as SUSLIK_JOB_PAUSED)."""
    return os.path.join(STATE_DIR, f"{name}.paused")


def clear_paused(name: str) -> None:
    try:
        os.unlink(paused_path(name))
    except OSError:
        pass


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
    if job.zone == "owner":
        return False                       # run_owner_jobs
    return job.due(minute)


# ── jobs that follow the owner's zone (zone = "owner") ───────────────────────────────────────────────
# Their cron lines are read on the owner's local clock, which jumps when he changes zone. Each tick looks at the
# wall-clock minutes between the last tick's local time (in the zone of then) and now's (in the zone of now): a
# scheduled time in there is due, once, and each local date-and-time runs at most once. So a jump west (the clock
# goes back) does not run a time again that already ran on that date, and a jump east (it goes forward) over a
# morning time runs it once on arrival instead of skipping the day; a daylight-saving change is the same jump.
OWNER_TICK = "owner-zone-tick.json"         # {"local": the last tick's naive local time, "zone"}
OWNER_JUMP_MAX = dt.timedelta(hours=27)     # the widest forward jump a change of zone makes (UTC-12 to UTC+14, +1)
OWNER_DONE_KEEP_DAYS = 10


def slot_key(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M")


def owner_due(job: manifest.Job, prev: dt.datetime, now: dt.datetime, done) -> str | None:
    """The scheduled local time of `job` to run at this tick, or None. prev and now are naive local wall-clock
    minutes (prev in the zone of the last tick, now in the current one); done holds the slot keys that ran. Only
    the latest time in (prev, now] runs: one run, even when a jump crossed several. Pure."""
    t = now.replace(second=0, microsecond=0)
    low = max(prev, now - OWNER_JUMP_MAX)
    while t > low:
        if job.due(t):
            key = slot_key(t)
            return None if key in done else key
        t -= dt.timedelta(minutes=1)
    return None


def owner_done_kept(done, today: dt.date) -> list[str]:
    cut = (today - dt.timedelta(days=OWNER_DONE_KEEP_DAYS)).isoformat()
    return sorted(k for k in done if k[:10] >= cut)


def owner_now() -> tuple[ZoneInfo, dict]:
    """The owner's current zone (and the decision, written for the server's Settings ▸ Time zone)."""
    try:
        d = owner_zone.current()
        return ZoneInfo(d["zone"]), d
    except Exception as e:  # noqa: BLE001 - a broken file must not stop the scheduler
        log(f"owner's time zone unreadable ({type(e).__name__}); using the server's")
        z = settings.get("OWNER_TZ", "UTC")
        return ZoneInfo(z), {"zone": z, "source": "server"}


def run_owner_jobs(todo: dict, prev: dt.datetime | None, now: dt.datetime, zone: str, *, starting: bool = False) -> None:
    """Start the owner-zone jobs due between the last tick and this one; remember each slot that started."""
    for job in todo.values():
        if job.zone != "owner":
            continue
        # after a restart: only a job that catches up looks back to the last tick before it (the scheduler's downtime)
        since = prev if prev is not None and (not starting or job.catch_up) else now - dt.timedelta(minutes=1)
        st = read_state(job.name)
        done = st.get("owner_slots") or []
        key = owner_due(job, since, now, set(done))
        if key:
            write_state(job.name, owner_slots=owner_done_kept(set(done) | {key}, now.date()), owner_zone=zone)
            log(f"{job.name}: {key} in {zone}")
            start(job)


def read_owner_tick() -> dt.datetime | None:
    try:
        with open(os.path.join(STATE_DIR, OWNER_TICK), encoding="utf-8") as f:
            return dt.datetime.fromisoformat(json.load(f)["local"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_owner_tick(local: dt.datetime, zone: str) -> None:
    tmp = os.path.join(STATE_DIR, OWNER_TICK + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"local": local.isoformat(timespec="minutes"), "zone": zone}, f)
    os.replace(tmp, os.path.join(STATE_DIR, OWNER_TICK))


def missed_while_down(job: manifest.Job, now_local: dt.datetime, last_start: float | None) -> bool:
    """catch_up: a scheduled minute passed after the last start. A job that has never run has
    missed nothing: it waits for its first scheduled time. (Catching it up meant a health
    summary of a stack still starting, and a backup the moment its module was switched on.)"""
    if not job.catch_up or job.every or last_start is None or job.zone == "owner":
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


def cut_by_update(output: bytes) -> bool:
    """Does a failed run's output say Docker went away under it (a stack update), rather than the job failing?"""
    return any(sign in output for sign in UPDATE_SIGNS)


def retry_fields(name: str, retry: bool, now: float, after: float) -> dict:
    """The state of an interrupted run: when it starts again (None: it already tried MAX_RETRIES times in a row)."""
    tries = int(read_state(name).get("retries") or 0) if retry else 0
    if tries >= MAX_RETRIES:
        return {"retry_at": None, "retries": tries}
    return {"retry_at": now + after, "retries": tries + 1}


def run_job(job: manifest.Job, *, delay: float = 0.0, env: dict | None = None, retry: bool = False) -> str:
    """Run one job to completion. Returns success | failed | interrupted | timeout | busy. retry: this run is
    the retry of an interrupted one (its count of tries in a row goes on)."""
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
        clear_paused(job.name)                 # a pause is the run's own: none carries over from the last one
        write_state(job.name, last_start=started, running=True)
        env = {**(os.environ if env is None else env), "SUSLIK_JOB_PAUSED": paused_path(job.name)}
        log_path = os.path.join(LOG_DIR, f"{job.name}.log")
        _rotate(log_path)
        deadline = started + job.timeout if job.timeout else None
        result, status = "success", 0
        with open(log_path, "ab") as out:
            out.write(f"[{stamp()}] START {job.name}\n".encode())
            out.flush()
            begin = out.tell()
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
            output = _read_from(log_path, begin)
            if result == "failed" and cut_by_update(output):
                result = "interrupted"
            # what a run that ended well said about itself: the apps' lastRun (scripts/action_outcome.py run_end)
            told = said(output) if result == "success" else {"result": None, "partial": None, "skipped": None}
            out.write(f"[{stamp()}] END {job.name} result={result} status={status}\n".encode())
        again = (retry_fields(job.name, retry, time.time(), RETRY_AFTER_S) if result == "interrupted"
                 else {"retry_at": None, "retries": 0})
        clear_paused(job.name)
        write_state(job.name, last_end=time.time(), running=False, result=result, status=status,
                    duration=round(time.time() - started, 1), said=told, **again)
        log(f"{job.name}: {result} in {time.time() - started:.0f}s")
        if result != "success" and job.on_failure == "notify" and not again["retry_at"]:
            notify(f"🛑 {settings.get('BOT_NAME', 'bot')}: job {job.name} {result} "
                   f"(status {status}). Log: {log_path}")
        return result
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _read_from(path: str, offset: int, limit: int = 200_000) -> bytes:
    """This run's own output (the end of it, at most `limit` bytes)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            f.seek(max(offset, end - limit))
            return f.read()
    except OSError:
        return b""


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


def start(job: manifest.Job, retry: bool = False) -> None:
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
            run_job(job, retry=retry)
        finally:
            with _pending_guard:
                _pending.discard(job.name)
    threading.Thread(target=body, daemon=True, name=job.name).start()


STALE_AFTER_S = 60      # a run takes its lock before it marks itself running: older marks are checked by the lock


def clear_stale_running(names, now: float) -> list[str]:
    """A job marked running whose lock nobody holds has no process behind it (a `--once` run in another container
    that went away, a run killed without its end): mark it interrupted, so nothing says "running" for it. Jobs this
    scheduler is starting or running are left alone. Returns the jobs cleared."""
    cleared = []
    for name in names:
        with _pending_guard:
            if name in _pending:
                continue
        st = read_state(name)
        if not st.get("running") or now - float(st.get("last_start") or 0) < STALE_AFTER_S:
            continue
        try:
            lock = open(os.path.join(STATE_DIR, f"{name}.lock"), "a")
        except OSError:
            continue
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue                  # held: a run is really going
            if read_state(name).get("running"):
                clear_paused(name)
                write_state(name, running=False, result="interrupted", status=-2, last_end=time.time(), said=None)
                cleared.append(name)
            fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()
    for name in cleared:
        log(f"{name}: marked running, but no run holds its lock; marked interrupted")
    return cleared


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
    for name, job in todo.items():          # a run cut off by a restart (an update) is not "running" any more:
        st = read_state(name)               # it was interrupted, and starts again soon (an interval job at its
        if st.get("running"):               # next tick anyway)
            again = {} if job.every else retry_fields(name, True, time.time(), RESTART_RETRY_S)
            clear_paused(name)
            write_state(name, running=False, result="interrupted", status=-2, last_end=time.time(), said=None, **again)
            log(f"{name}: cut off by a restart" + (f"; starts again in {RESTART_RETRY_S}s" if again.get("retry_at") else ""))
    now_local = dt.datetime.now(tz)
    for job in todo.values():
        if missed_while_down(job, now_local, read_state(job.name).get("last_start")):
            log(f"{job.name}: scheduled time passed while down; catching up")
            start(job)
    last_minute = now_local.replace(second=0, microsecond=0)
    ozone, decided = owner_now()
    log(f"owner's time zone {ozone.key} ({decided.get('source')})")
    owner_local = dt.datetime.now(ozone).replace(second=0, microsecond=0, tzinfo=None)
    run_owner_jobs(todo, read_owner_tick(), owner_local, ozone.key, starting=True)
    write_owner_tick(owner_local, ozone.key)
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
        clear_stale_running(todo, time.time())
        current = dt.datetime.now(tz).replace(second=0, microsecond=0)
        behind = int((current - last_minute).total_seconds() // 60)
        first = max(1, behind - MAX_CATCH_UP_MIN + 1)
        for job in todo.values():          # an interrupted run whose retry is due
            retry_at = read_state(job.name).get("retry_at")
            if retry_at and time.time() >= retry_at:
                write_state(job.name, retry_at=None)
                log(f"{job.name}: starting again after an interruption")
                start(job, retry=True)
        for k in range(first, behind + 1):
            minute = last_minute + dt.timedelta(minutes=k)
            for job in todo.values():
                if is_due(job, minute, read_state(job.name).get("last_start"), time.time()):
                    start(job)
        last_minute = current
        zone_now, decided = owner_now()
        if zone_now.key != ozone.key:
            log(f"owner's time zone {ozone.key} -> {zone_now.key} ({decided.get('source')})")
        local = dt.datetime.now(zone_now).replace(second=0, microsecond=0, tzinfo=None)
        run_owner_jobs(todo, owner_local, local, zone_now.key)
        ozone, owner_local = zone_now, local
        write_owner_tick(owner_local, ozone.key)
        stop.wait(60 - time.time() % 60 + 0.05)
    log("scheduler stopping")


def main(argv: list[str]) -> int:
    all_jobs = manifest.known()
    if argv[:1] == ["--list"]:
        for j in manifest.running(set(settings.get_list("MODULES"))).values():
            when = f"every {j.every}s" if j.every else "; ".join(j.cron)
            print(f"{j.name:22} {j.module:10} {when}{'  (owner zone)' if j.zone == 'owner' else ''}")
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
