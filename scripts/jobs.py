#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The jobs manifest (config/jobs.toml): one definition of every periodic job.

    jobs.py list [--all]       the jobs this installation runs (module on, runner = scheduler)
    jobs.py check-systemd      compare the manifest with deploy/systemd/ and the installed units
    jobs.py crontab            the same schedule as crontab lines (for reading; nothing uses it)

Library for stack/scheduler/scheduler.py, scripts/healthcheck.py and tests/test_jobs_manifest.py.
Schedules are cron lines or intervals; systemd calendar expressions are parsed here only to
compare a unit with its manifest entry. Stdlib only (tomllib: Python 3.11+).
"""
from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import sys
import tomllib
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(ROOT, "config", "jobs.toml")
UNIT_DIR = os.path.join(ROOT, "deploy", "systemd")
# A module that is always on; every other one must be named in MODULES (config/instance.env).
ALWAYS_ON = {"core"}
DOW = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
SPAN_UNITS = {"": 1, "s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}
KNOWN = {"module", "cron", "every", "run", "cwd", "keep_going", "timeout", "jitter", "catch_up",
         "on_failure", "runner", "systemd"}


class ManifestError(ValueError):
    pass


# ----------------------------------------------------------------------------- time spans

def parse_span(text: str | int | None) -> int | None:
    """'90', '30s', '10m', '10min', '1h', '2h 30m' -> seconds. None/''/'infinity' -> None."""
    if text is None or str(text).strip() in ("", "infinity"):
        return None
    total, rest = 0, str(text).strip()
    for num, unit in re.findall(r"(\d+)\s*([a-z]*)", rest):
        if unit not in SPAN_UNITS:
            raise ManifestError(f"unknown time unit in {text!r}")
        total += int(num) * SPAN_UNITS[unit]
    if not re.fullmatch(r"(\s*\d+\s*[a-z]*)+", rest):
        raise ManifestError(f"not a time span: {text!r}")
    return total


# ----------------------------------------------------------------------------- cron

def _expand(spec: str, lo: int, hi: int, *, wrap7: bool = False) -> frozenset[int]:
    """One cron field ('*', '*/5', '1,2', '3-9/2') as the set of values it matches."""
    out: set[int] = set()
    for part in spec.split(","):
        m = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/(\d+))?", part)
        if not m:
            raise ManifestError(f"bad cron field {spec!r}")
        rng, step = m.group(1), int(m.group(2) or 1)
        if step < 1:
            raise ManifestError(f"bad step in cron field {spec!r}")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (int(x) for x in rng.split("-"))
        else:
            a = int(rng)
            b = hi if m.group(2) else a
        top = 7 if wrap7 else hi
        if not (lo <= a <= top and lo <= b <= top and a <= b):
            raise ManifestError(f"cron field {spec!r} is outside {lo}-{hi}")
        out.update(v % 7 if wrap7 else v for v in range(a, b + 1, step))
    return frozenset(out)


@dataclass(frozen=True)
class Calendar:
    """When a calendar schedule fires: weekdays (0 = Sunday) x hours x minutes."""
    dow: frozenset[int]
    hours: frozenset[int]
    minutes: frozenset[int]

    def matches(self, t: dt.datetime) -> bool:
        return (t.minute in self.minutes and t.hour in self.hours
                and (t.isoweekday() % 7) in self.dow)


def parse_cron(line: str) -> Calendar:
    f = line.split()
    if len(f) != 5:
        raise ManifestError(f"cron line needs 5 fields: {line!r}")
    if f[2] != "*" or f[3] != "*":
        raise ManifestError(f"day-of-month and month must be '*': {line!r}")
    return Calendar(_expand(f[4], 0, 6, wrap7=True), _expand(f[1], 0, 23), _expand(f[0], 0, 59))


# ----------------------------------------------------------------------------- systemd calendar

def _oncal_field(spec: str, lo: int, hi: int) -> frozenset[int]:
    """One time component of OnCalendar: '*', '7,37', '0/15', '9..17'."""
    out: set[int] = set()
    for part in spec.split(","):
        m = re.fullmatch(r"(\*|\d+)(?:\.\.(\d+))?(?:/(\d+))?", part)
        if not m:
            raise ManifestError(f"bad OnCalendar component {spec!r}")
        step = int(m.group(3)) if m.group(3) else None
        if m.group(1) == "*":
            a, b = lo, hi
        else:
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else (hi if step else a)
        out.update(range(a, b + 1, step or 1))
    if not out or min(out) < lo or max(out) > hi:
        raise ManifestError(f"OnCalendar component {spec!r} is outside {lo}-{hi}")
    return frozenset(out)


def _oncal_dow(spec: str) -> frozenset[int]:
    out: set[int] = set()
    for part in spec.lower().split(","):
        a, _, b = part.partition("..")
        if a[:3] not in DOW or (b and b[:3] not in DOW):
            raise ManifestError(f"bad weekday in OnCalendar: {spec!r}")
        i, j = DOW.index(a[:3]), DOW.index((b or a)[:3])
        out.update((i + k) % 7 for k in range(((j - i) % 7) + 1))
    return frozenset(out)


def parse_oncalendar(expr: str) -> Calendar:
    """The OnCalendar= forms the units use: '[Weekday] [*-*-*] HH:MM[:00]', 'hourly', 'daily'."""
    expr = {"hourly": "*-*-* *:00:00", "daily": "*-*-* 00:00:00",
            "minutely": "*-*-* *:*:00"}.get(expr.strip(), expr.strip())
    tokens = expr.split()
    dow = frozenset(range(7))
    if tokens and re.match(r"[A-Za-z]", tokens[0]):
        dow = _oncal_dow(tokens.pop(0))
    if tokens and "-" in tokens[0]:
        if tokens.pop(0) != "*-*-*":
            raise ManifestError(f"only every-day dates are supported: {expr!r}")
    if len(tokens) != 1:
        raise ManifestError(f"cannot read OnCalendar={expr!r}")
    parts = tokens[0].split(":")
    if len(parts) == 2:
        parts.append("00")
    if len(parts) != 3 or _oncal_field(parts[2], 0, 59) != frozenset({0}):
        raise ManifestError(f"OnCalendar must fire on whole minutes: {expr!r}")
    return Calendar(dow, _oncal_field(parts[0], 0, 23), _oncal_field(parts[1], 0, 59))


# ----------------------------------------------------------------------------- manifest

@dataclass
class Job:
    name: str
    module: str
    run: list[list[str]]
    cwd: str = "."
    calendars: list[Calendar] = field(default_factory=list)
    cron: list[str] = field(default_factory=list)
    every: int | None = None
    keep_going: bool = False
    timeout: int | None = None
    jitter: int = 0
    catch_up: bool = False
    on_failure: str = "health"
    runner: str = "scheduler"
    systemd: str | None = None

    def due(self, minute: dt.datetime) -> bool:
        """Calendar jobs only: does a schedule line match this wall-clock minute?"""
        return any(c.matches(minute) for c in self.calendars)

    def previous_fire(self, now: dt.datetime, horizon_min: int = 8 * 24 * 60) -> dt.datetime | None:
        """The latest scheduled minute at or before `now` (within about a week), or None."""
        t = now.replace(second=0, microsecond=0)
        for _ in range(horizon_min):
            if self.due(t):
                return t
            t -= dt.timedelta(minutes=1)
        return None

    def interval(self) -> int:
        """Seconds between runs: `every`, or the widest gap of the calendar within a week."""
        if self.every:
            return self.every
        week = sorted(d * 1440 + h * 60 + m for c in self.calendars
                      for d in c.dow for h in c.hours for m in c.minutes)
        gaps = [b - a for a, b in zip(week, week[1:])] + [week[0] + 7 * 1440 - week[-1]]
        return max(gaps) * 60


def _job(name: str, raw: dict) -> Job:
    unknown = set(raw) - KNOWN
    if unknown:
        raise ManifestError(f"{name}: unknown field(s) {sorted(unknown)}")
    if not raw.get("module") or not raw.get("run"):
        raise ManifestError(f"{name}: module and run are required")
    if bool(raw.get("cron")) == bool(raw.get("every")):
        raise ManifestError(f"{name}: give exactly one of cron / every")
    if raw.get("runner", "scheduler") not in ("scheduler", "host"):
        raise ManifestError(f"{name}: runner must be scheduler or host")
    if raw.get("on_failure", "health") not in ("health", "notify"):
        raise ManifestError(f"{name}: on_failure must be health or notify")
    every = parse_span(raw.get("every"))
    if raw.get("every") and not every:
        raise ManifestError(f"{name}: every must be a positive time span")
    cron = list(raw.get("cron") or [])
    return Job(
        name=name, module=raw["module"], run=[shlex.split(c) for c in raw["run"]],
        cwd=raw.get("cwd", "."), cron=cron, calendars=[parse_cron(c) for c in cron], every=every,
        keep_going=bool(raw.get("keep_going")), timeout=parse_span(raw.get("timeout")),
        jitter=parse_span(raw.get("jitter")) or 0, catch_up=bool(raw.get("catch_up")),
        on_failure=raw.get("on_failure", "health"), runner=raw.get("runner", "scheduler"),
        systemd=raw.get("systemd"))


def load(path: str = MANIFEST) -> dict[str, Job]:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return {name: _job(name, raw) for name, raw in data.get("jobs", {}).items()}


def retired(path: str = MANIFEST) -> list[str]:
    with open(path, "rb") as f:
        return list(tomllib.load(f).get("retired", {}).get("units", []))


def active(jobs: dict[str, Job], modules: set[str], runner: str = "scheduler") -> dict[str, Job]:
    """The jobs one runner starts: module switched on and runner matches."""
    on = set(modules) | ALWAYS_ON
    return {n: j for n, j in jobs.items() if j.module in on and j.runner == runner}


# ----------------------------------------------------------------------------- systemd comparison

def parse_unit(path: str) -> dict[str, list[str]]:
    """A unit file as {Key: [values in order]} (section names dropped; keys do not collide here)."""
    out: dict[str, list[str]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith(("#", ";", "[")) and "=" in line:
                k, v = line.split("=", 1)
                out.setdefault(k.strip(), []).append(v.strip())
    return out


def _exec_argv(exec_start: str, checkout: str = "%h/suslik") -> list[str]:
    """ExecStart= as the manifest writes it: no '-' prefix, interpreter by name."""
    argv = shlex.split(exec_start.lstrip("-@+!"))
    if argv and argv[0] == "/usr/bin/python3":
        argv[0] = "python3"
    return [a[len(checkout) + 1:] if a.startswith(checkout + "/") else a for a in argv]


def _rel(argv: list[str], cwd: str) -> list[str]:
    """Manifest command as repo-relative paths, the way a unit's absolute ExecStart reads."""
    out = []
    for i, a in enumerate(argv):
        candidate = os.path.normpath(os.path.join(cwd, a))
        is_path = a.startswith("./") or "/" in a or (i > 0 and argv[0] == "python3" and i == 1)
        out.append(candidate if is_path and not a.startswith(("-", "/")) else a)
    return out


def unit_mismatches(job: Job, unit_dir: str = UNIT_DIR) -> list[str]:
    """Differences between a job and its timer + service pair; [] when they agree."""
    timer_path = os.path.join(unit_dir, f"{job.systemd}.timer")
    service_path = os.path.join(unit_dir, f"{job.systemd}.service")
    for p in (timer_path, service_path):
        if not os.path.exists(p):
            return [f"{job.name}: {os.path.basename(p)} is missing"]
    timer, service = parse_unit(timer_path), parse_unit(service_path)
    out = []

    if job.every:
        if timer.get("OnCalendar"):
            out.append(f"{job.name}: manifest says every=, timer has OnCalendar")
        if [parse_span(v) for v in timer.get("OnUnitActiveSec", [])] != [job.every]:
            out.append(f"{job.name}: every={job.every}s, timer OnUnitActiveSec="
                       f"{timer.get('OnUnitActiveSec')}")
    else:
        if timer.get("OnUnitActiveSec"):
            out.append(f"{job.name}: manifest says cron, timer has OnUnitActiveSec")
        want = _fire_set(job.calendars)
        have = _fire_set([parse_oncalendar(v) for v in timer.get("OnCalendar", [])])
        if want != have:
            out.append(f"{job.name}: cron {job.cron} and OnCalendar {timer.get('OnCalendar')} "
                       f"fire at different times")
    if (parse_span((timer.get("RandomizedDelaySec") or [None])[0]) or 0) != job.jitter:
        out.append(f"{job.name}: jitter={job.jitter}s, timer RandomizedDelaySec="
                   f"{timer.get('RandomizedDelaySec')}")
    persistent = (timer.get("Persistent") or ["false"])[0].lower() in ("true", "yes", "1")
    if persistent != job.catch_up:
        out.append(f"{job.name}: catch_up={job.catch_up}, timer Persistent={persistent}")

    want_cmds = [_rel(argv, job.cwd) for argv in job.run]
    have_cmds = [_exec_argv(v) for v in service.get("ExecStart", [])]
    if want_cmds != have_cmds:
        out.append(f"{job.name}: run {want_cmds} != ExecStart {have_cmds}")
    ignores = [v.startswith("-") for v in service.get("ExecStart", [])]
    if ignores and all(ignores) != job.keep_going:
        out.append(f"{job.name}: keep_going={job.keep_going}, ExecStart '-' prefixes={ignores}")
    if parse_span((service.get("TimeoutStartSec") or [None])[0]) != job.timeout:
        out.append(f"{job.name}: timeout={job.timeout}, service TimeoutStartSec="
                   f"{service.get('TimeoutStartSec')}")
    wd = (service.get("WorkingDirectory") or ["%h/suslik"])[0]
    wd = os.path.normpath(wd.replace("%h/suslik", ".", 1))
    if wd != os.path.normpath(job.cwd):
        out.append(f"{job.name}: cwd={job.cwd}, service WorkingDirectory={wd}")
    notifies = bool(service.get("OnFailure"))
    if notifies != (job.on_failure == "notify"):
        out.append(f"{job.name}: on_failure={job.on_failure}, service OnFailure="
                   f"{service.get('OnFailure')}")
    return out


def _fire_set(cals: list[Calendar]) -> frozenset[tuple[int, int, int]]:
    return frozenset((d, h, m) for c in cals for d in c.dow for h in c.hours for m in c.minutes)


def check_repo_units(jobs: dict[str, Job], unit_dir: str = UNIT_DIR,
                     retired_units: list[str] | None = None) -> list[str]:
    """Every timer in deploy/systemd/ is a manifest job (or retired) and agrees with it."""
    out = []
    for job in jobs.values():
        if job.systemd:
            out += unit_mismatches(job, unit_dir)
    known = {j.systemd for j in jobs.values() if j.systemd} | set(
        retired() if retired_units is None else retired_units)
    for f in sorted(os.listdir(unit_dir)):
        if f.endswith(".timer") and f[:-6] not in known:
            out.append(f"{f}: no job in config/jobs.toml (add it, or list it under [retired])")
    return out


def check_installed_units(jobs: dict[str, Job], user_dir: str, unit_dir: str = UNIT_DIR,
                          retired_units: list[str] | None = None) -> list[str]:
    """On a systemd host: the enabled timers are exactly the manifest's, and each is this
    checkout's file (a link into deploy/systemd/), not a hand-edited copy."""
    wants = os.path.join(user_dir, "timers.target.wants")
    enabled = {f[:-6] for f in os.listdir(wants) if f.endswith(".timer")} if os.path.isdir(wants) else set()
    expected = {j.systemd for j in jobs.values() if j.systemd}
    repo_units = {f[:-6] for f in os.listdir(unit_dir) if f.endswith(".timer")}
    gone = set(retired() if retired_units is None else retired_units)
    out = []
    for name in sorted(expected - enabled):
        out.append(f"{name}.timer is in the manifest but not enabled on this host")
    for name in sorted((enabled & repo_units & gone)):
        out.append(f"{name}.timer is retired in the manifest but enabled on this host")
    for name in sorted(expected & enabled):
        for ext in ("timer", "service"):
            installed = os.path.join(user_dir, f"{name}.{ext}")
            repo = os.path.join(unit_dir, f"{name}.{ext}")
            try:
                with open(installed, encoding="utf-8") as a, open(repo, encoding="utf-8") as b:
                    same = a.read() == b.read()
            except OSError:
                same = False
            if not same:
                out.append(f"{name}.{ext}: the installed unit differs from deploy/systemd/")
    return out


# ----------------------------------------------------------------------------- CLI

def _modules() -> set[str]:
    sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
    import instance_settings as settings
    return set(settings.get_list("MODULES"))


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    jobs = load()
    if cmd == "list":
        shown = jobs if "--all" in argv else active(jobs, _modules())
        for j in shown.values():
            when = f"every {j.every}s" if j.every else "; ".join(j.cron)
            print(f"{j.name:22} {j.module:10} {j.runner:9} {when}")
        return 0
    if cmd == "crontab":
        for j in jobs.values():
            lines = j.cron or [f"# every {j.every}s"]
            for line in lines:
                print(f"{line}  cd {j.cwd} && {' && '.join(shlex.join(c) for c in j.run)}  # {j.name}")
        return 0
    if cmd == "check-systemd" and not os.path.isdir(UNIT_DIR):
        print("jobs: no deploy/systemd/ in this tree — jobs run from the scheduler, nothing to compare")
        return 0
    if cmd == "check-systemd":
        problems = check_repo_units(jobs)
        user_dir = os.path.expanduser("~/.config/systemd/user")
        if os.path.isdir(user_dir):
            problems += check_installed_units(jobs, user_dir)
        print("\n".join(problems) or "manifest and units agree")
        return 1 if problems else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
