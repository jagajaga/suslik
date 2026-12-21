#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One health monitor for suslik. Run every 30 min by health-monitor.timer.

    healthcheck.py                     run all checks, alert on changes (the timer)
    healthcheck.py --summary           weekly one-message summary (health-summary.timer)
    healthcheck.py --list              print current problems + silences, send nothing
    healthcheck.py --silence KEY [--days N]   stop alerting KEY for N days (default 7)
    healthcheck.py --unsilence KEY

Alerting (Telegram DM via scripts/notify-telegram.sh):
  * a problem must be seen on 2 consecutive runs before it alerts (critical: immediately),
  * then it re-alerts at most once a day while still broken,
  * and a single "recovered" line is sent when an alerted problem goes away;
  * quiet hours 22:00-09:00 (OWNER_TZ) hold everything except CRITICAL (deferred alerts go
    out on the first run after 09:00).
State: ~/.local/state/suslik/health-state.json. Checks and keys: docs/HEALTH.md. Stdlib only.
"""
from __future__ import annotations

import csv
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import maps_upload  # noqa: E402  (where Timeline uploads land + which are in the graph)
import telegram_accounts  # noqa: E402  (the owner's Telegram accounts)
import patches  # noqa: E402  (the installation's declared code changes: docs/UPDATES.md "Your own changes")

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT = settings.get("COMPOSE_PROJECT_NAME", "suslik")
LIVE = settings.get("PROJECT_ROOT") or ROOT        # logs/data of the live checkout
OBS = settings.get("OBSIDIAN_DIR")
# Where the two importers keep their state. A host with OBSIDIAN_DIR has them under it; an
# installation made by ./install has no such directory and names each one.
TELEGRAM_HOME = f"{OBS}/telegram-backup" if OBS else settings.get("TELEGRAM_BACKUP_DIR")
WHATSAPP_HOME = f"{OBS}/whatsapp-importer-data" if OBS else settings.get("WHATSAPP_DATA_DIR")
# The Gmail feeder logs under DATA_DIR (gmail-incremental.sh); only the first host has it as OBS/bot-data.
GMAIL_LOG = f"{settings.get('DATA_DIR') or f'{OBS}/bot-data'}/gmail/incremental.log"


def _mount_point(path: str) -> str:
    """The filesystem mount that holds `path` (the data volume whose free space is watched)."""
    path = os.path.realpath(path or "/")
    while not os.path.ismount(path):
        path = os.path.dirname(path)
    return path


VOL = _mount_point(OBS or settings.get("DATA_DIR"))    # the data volume: watched for space beside "/"
STATE_DIR = f"{HOME}/.local/state/suslik"
STATE_FILE = f"{STATE_DIR}/health-state.json"
BACKUP_STATUS = f"{STATE_DIR}/backup-status.json"
UPDATE_STATUS = f"{STATE_DIR}/update-status.json"        # written daily by update-check.py
NOTIFY = os.path.join(ROOT, "scripts", "notify-telegram.sh")
PROBE = os.path.join(ROOT, "scripts", "mcp-probe.py")
TZ = ZoneInfo(settings.get("OWNER_TZ", "UTC"))
QUIET_START, QUIET_END = 22, 9
CONFIRM_RUNS = 2
REMIND_S = 24 * 3600
H = 3600

# Max age of a timer's last trigger before it counts as stale. Unlisted timers: 26h, or twice
# their own interval if that is longer (so a new weekly timer does not false-alarm).
TIMER_MAX_AGE_H = {
    "people-notes.timer": 1, "openclaw-watch.timer": 1, "health-monitor.timer": 2,
    # link-people fires at 07:00 and 16:30, each up to 5 min late (RandomizedDelaySec=300): the night
    # gap is up to 14h35m, so 14h flagged it every morning before the 07:00 run.
    "calendar-export.timer": 3, "vault-snapshot.timer": 3, "link-people.timer": 16,
    "health-summary.timer": 8 * 24,
}
EXPECTED_CONTAINERS = [f"{PROJECT}-{svc}-1" for svc in (
    "openclaw-gateway", "ts-openclaw", "memgraph", "graphiti-mcp", "graphiti-proxy", "graph-tools",
    "graph-tools-proxy", "graph-ui", "media-proxy",
)] + settings.get_list("HEALTH_EXTERNAL_CONTAINERS")   # other stacks this host runs
# Memgraph keeps the whole graph in RAM and refuses queries past its --memory-limit.
MEMGRAPH_MEM_WARN = 0.85
MCP_PROBES = {f"{PROJECT}-graph-tools-1": "recall", f"{PROJECT}-graphiti-mcp-1": "get_status"}
DISK_WARN, DISK_CRIT = min(float(settings.get("HEALTH_DISK_WARN_PCT") or 92), 94.0), 95.0
MEM_AVAILABLE_MIN_KB = 1_500_000
FRESHNESS_H = {"telegram": 26, "whatsapp": 72, "calendar": 3, "gmail": 26, "graph": 48,
               "meetings": 26, "backup": 26, "restore": 26,
               # daily at 17:15 after the import, may wait for the import's lock and runs at most until 16:00
               "whatsapp_graph": 50}
MEETING_SYNC_HEALTHZ = settings.get("MEETING_SYNC_HEALTHZ", "http://127.0.0.1:8792/healthz")
# Installs made from stack/compose.yml (docs/PACKAGING.md): the jobs run in the scheduler
# container instead of systemd timers, and the set of containers follows MODULES.
SCHEDULER = os.environ.get("SCHEDULER") or settings.get("SCHEDULER", "systemd")
HARDENED = settings.get("STACK_LAYOUT", "legacy") == "hardened"
SCHEDULER_STATE = os.path.join(os.environ.get("MYBOT_STATE_DIR") or STATE_DIR, "scheduler")
STACK = os.path.join(ROOT, "scripts", "stack")
# Problem-key prefix -> the module that must be on for the problem to mean anything.
KEY_MODULE = {"fresh:telegram": "telegram", "telegram:": "telegram", "fresh:whatsapp": "whatsapp", "whatsapp-graph:": "whatsapp",
              "whatsapp:": "whatsapp",
              "fresh:calendar": "calendar", "gtoken:": "calendar", "fresh:gmail": "gmail",
              "fresh:meetings": "meetings", "meetings:": "meetings", "meeting-sync:": "meetings",
              "backup:": "backup"}


class Problem:
    def __init__(self, key: str, msg: str, severity: str = "warn", alert: bool = True):
        self.key, self.msg, self.severity, self.alert = key, msg, severity, alert

    def __repr__(self) -> str:
        return f"Problem({self.key!r}, {self.severity})"


# ----------------------------------------------------------------------------- pure logic

def is_quiet(now: dt.datetime) -> bool:
    h = now.astimezone(TZ).hour
    return h >= QUIET_START or h < QUIET_END


def decide(state: dict, problems: list[Problem], now: float, quiet: bool):
    """Return (new_alerts, reminders, recovered, new_state). Pure: no I/O.

    new_state marks alerts as sent; the caller only persists it if the message went out."""
    old = state.get("problems", {})
    silenced = {k: v for k, v in state.get("silenced", {}).items() if v > now}
    cur: dict = {}
    new_alerts, reminders, recovered = [], [], []
    for p in problems:
        e = dict(old.get(p.key) or {"first": now, "seen": 0, "alerted": None})
        e.update(seen=e["seen"] + 1, msg=p.msg, severity=p.severity, alert=p.alert)
        cur[p.key] = e
        if not p.alert or p.key in silenced:
            continue
        crit = p.severity == "critical"
        if quiet and not crit:
            continue
        if e["alerted"] is None:
            if crit or e["seen"] >= CONFIRM_RUNS:
                new_alerts.append(p)
                e["alerted"] = now
        elif now - e["alerted"] >= REMIND_S:
            reminders.append(p)
            e["alerted"] = now
    for key, e in old.items():
        if key in cur or not e.get("alerted"):
            continue
        if quiet and e.get("severity") != "critical":
            cur[key] = e                # hold the "recovered" note until quiet hours end
        else:
            recovered.append((key, e.get("msg", "")))
    return new_alerts, reminders, recovered, {**state, "problems": cur, "silenced": silenced}


def compose(new_alerts, reminders, recovered) -> str | None:
    if not (new_alerts or reminders or recovered):
        return None
    parts = []
    if new_alerts:
        parts.append("🚨 New problem(s):\n" + "\n".join(
            f"• {'‼️ ' if p.severity == 'critical' else ''}{p.msg}" for p in new_alerts))
    if reminders:
        parts.append("⏰ Still broken:\n" + "\n".join(f"• {p.msg}" for p in reminders))
    if recovered:
        parts.append("✅ Recovered:\n" + "\n".join(f"• {m}" for _, m in recovered))
    parts.append("(silence one: healthcheck.py --silence KEY · keys: healthcheck.py --list)")
    return truncate("\n\n".join(parts))


def truncate(msg: str, limit: int = 3900) -> str:
    return msg if len(msg) <= limit else msg[: limit - 20] + "\n… (truncated)"


def timer_max_age_s(timer: str, last_us: int, next_us: int) -> float:
    if timer in TIMER_MAX_AGE_H:
        return TIMER_MAX_AGE_H[timer] * H
    interval = (next_us - last_us) / 1e6 if next_us and last_us and next_us > last_us else 0
    return max(26 * H, 2 * interval)


def timer_problems(timers: list[dict], services: dict, now: float) -> list[Problem]:
    """timers: systemctl list-timers JSON; services: unit -> `systemctl show` properties."""
    out = []
    for t in timers:
        timer, svc = t.get("unit", ""), t.get("activates", "")
        last, nxt = t.get("last") or 0, t.get("next") or 0
        props = services.get(svc, {})
        if props.get("Result", "success") != "success" and props.get("ActiveState") != "activating":
            out.append(Problem(f"unit:{svc}", f"{svc} last run failed (result={props.get('Result')}, "
                               f"status={props.get('ExecMainStatus')}) — journalctl --user -u {svc} -n 50"))
        if last:
            age = now - last / 1e6
            overdue = nxt and now - nxt / 1e6 > H        # systemd should have fired it by now
            if overdue or age > timer_max_age_s(timer, last, nxt):
                out.append(Problem(f"stale:{timer}", f"{timer} has not fired for {age / H:.0f}h"))
    return out


def scheduler_problems(jobs: dict, states: dict, now: float, heartbeat: float | None) -> list[Problem]:
    """jobs: name -> manifest Job the scheduler runs; states: name -> its state JSON."""
    out = []
    if heartbeat is None or now - heartbeat > 10 * 60:
        out.append(Problem("scheduler:down", "the scheduler has not ticked for 10 min — "
                           "docker logs <project>-scheduler-1", severity="critical"))
    for name, job in jobs.items():
        st = states.get(name) or {}
        retrying = st.get("result") == "interrupted" and (st.get("retry_at") or 0) > now - 15 * 60
        if st.get("result", "success") != "success" and not st.get("running") and not retrying:
            # an interrupted run (a server update cut it off) starts again by itself: news only if that fails too
            out.append(Problem(f"unit:{name}", f"job {name} last run {st.get('result')} "
                               f"(status={st.get('status')}) — scheduler/logs/{name}.log"))
        last = st.get("last_start")
        if last:
            limit = TIMER_MAX_AGE_H.get(f"{name}.timer", 0) * H or max(26 * H, 2 * job.interval())
            if now - last > limit:
                out.append(Problem(f"stale:{name}", f"job {name} has not started for "
                                   f"{(now - last) / H:.0f}h"))
    return out


def generated_jobs_problems(left_out: list[str]) -> list[Problem]:
    """While some service's jobs are not scheduled (the registry unreadable, a description refused, a name taken):
    one problem naming them all."""
    if not left_out:
        return []
    return [Problem("registry:jobs", "some service jobs are not scheduled — " + "; ".join(left_out))]


def module_filter(problems: list[Problem], modules: set[str] | None) -> list[Problem]:
    """Drop problems of modules that are switched off. modules=None (no MODULES key: a host
    that predates modules) keeps everything."""
    if modules is None:
        return problems

    def on(key: str) -> bool:
        need = next((m for prefix, m in KEY_MODULE.items() if key.startswith(prefix)), None)
        return need is None or need in modules
    return [p for p in problems if on(p.key)]


def parse_props(text: str) -> dict:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def container_problems(rows: list[tuple[str, str]], skip: set[str],
                       expected: list[str] | None = None) -> list[Problem]:
    """rows: (name, docker-ps Status). Status like 'Up 2 days (healthy)' / 'Exited (1) 3h ago'."""
    status = dict(rows)
    out = []
    for name in EXPECTED_CONTAINERS if expected is None else expected:
        if name in skip:
            continue
        s = status.get(name)
        if s is None:
            out.append(Problem(f"container:{name}", f"container {name} is missing"))
        elif not s.startswith("Up"):
            out.append(Problem(f"container:{name}", f"container {name} is not running ({s})"))
        elif "(unhealthy)" in s:
            out.append(Problem(f"container:{name}", f"container {name} is unhealthy ({s})"))
        elif "Restarting" in s:
            out.append(Problem(f"container:{name}", f"container {name} is restart-looping ({s})"))
    return out


LOG_TS = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]")


def last_block(lines: list[str], start_marker: str) -> list[str]:
    idx = max((i for i, l in enumerate(lines) if start_marker in l), default=None)
    return lines[idx:] if idx is not None else []


def log_time(line: str) -> float | None:
    m = LOG_TS.match(line)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()


def meetings_problems(lines: list[str], now: float) -> list[Problem]:
    out = []
    block = last_block(lines, "meetings-incremental START")
    end = next((log_time(l) for l in reversed(block) if "meetings-incremental END" in l), None)
    if end is None or now - end > FRESHNESS_H["meetings"] * H:
        out.append(Problem("fresh:meetings", "meetings feeder has not completed a run in "
                           f"{FRESHNESS_H['meetings']}h (meetings-incremental.log)"))
    if any("exited non-zero" in l for l in block):
        out.append(Problem("meetings:failed", "meetings feeder exited non-zero on its last run"))
    done = next((l for l in reversed(block) if l.startswith("DONE:")), "")
    m = re.search(r"DONE: (\d+) ingested, (\d+) already-done, (\d+) too recent, (\d+) failed", done)
    if m:
        ing, already, young, failed = map(int, m.groups())
        if ing == 0 and already == 0 and young > 0:
            out.append(Problem("meetings:stuck", f"meetings feeder ingests nothing: all {young} notes "
                               "are 'too recent' (vault mtimes keep being refreshed)"))
        if failed:
            out.append(Problem("meetings:failed", f"meetings feeder: {failed} note(s) failed"))
    return out


def whatsapp_graph_problems(lines: list[str], now: float) -> list[Problem]:
    """The WhatsApp -> graph feeder (whatsapp-graph-incremental.sh): a finished run lately, and no failed pass."""
    out = []
    end = max((t for t in (log_time(l) for l in lines if "whatsapp-graph END" in l) if t), default=None)
    if end is None or now - end > FRESHNESS_H["whatsapp_graph"] * H:
        out.append(Problem("fresh:whatsapp-graph", "WhatsApp graph feeder has not finished a run in "
                           f"{FRESHNESS_H['whatsapp_graph']}h (whatsapp-graph.log)"))
    block = last_block(lines, "whatsapp-graph START")
    if any("pass failed" in l or l.startswith("aborted:") or "meta FAILED" in l for l in block):
        out.append(Problem("whatsapp-graph:failed", "WhatsApp graph feeder failed on its last run (whatsapp-graph.log)"))
    return out


def maps_graph_problems(uploads: list[dict], ledger: dict, lines: list[str], now: float) -> list[Problem]:
    """Google Maps timeline (maps-graph-incremental.sh). No fixed age: the data is as new as the owner's last
    phone export. What must hold is that every export he sent is in the graph within 6 h of the upload,
    and that the last run did not fail."""
    out = []
    late = maps_upload.unprocessed(uploads, ledger, now)
    if late:
        hours = (now - min(u["mtime"] for u in late)) / H
        names = ", ".join(os.path.basename(u["path"]) for u in late[:3])
        out.append(Problem("maps-graph:unprocessed", f"Google Maps timeline upload not in the graph {hours:.0f}h "
                           f"after it arrived: {names} (maps-graph.log)"))
    block = last_block(lines, "maps-graph START")
    if any(l.startswith("aborted:") or "FAILED" in l for l in block):
        out.append(Problem("maps-graph:failed", "Google Maps timeline -> graph failed on its last run (maps-graph.log)"))
    return out


def copies_on() -> set:
    """The ids of the copies that are on (scripts/backup_copies.py), on the standard layout; none elsewhere."""
    data = settings.get("DATA_DIR")
    try:
        with open(os.path.join(data, "backups", "config", "copies.json"), encoding="utf-8") as f:
            v = json.load(f)
        return {c["id"] for c in v.get("copies", []) if isinstance(c, dict) and c.get("state") == "on"}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return set()


def backup_problems(st: dict, now: float, copies_on_ids: set | None = None) -> list[Problem]:
    out = []
    ok = st.get("last_backup_ok")
    running = st.get("running_since")
    if running and now - running > 8 * H:
        out.append(Problem("backup:stuck", f"backup has been running for {(now - running) / H:.0f}h"))
    fails = st.get("consecutive_failures", 0)
    if not ok:
        out.append(Problem("backup:age", "no backup has ever succeeded", "critical"))
    elif fails >= 2 or now - ok > 50 * H:
        out.append(Problem("backup:age", f"BACKUP FAILING: last success {(now - ok) / H:.0f}h ago, "
                           f"{fails} failed night(s): {st.get('last_backup_error', '')[:200]}",
                           "critical"))
    elif st.get("last_backup_result") == "failed" or now - ok > FRESHNESS_H["backup"] * H:
        out.append(Problem("backup:age", f"last backup failed or is {(now - ok) / H:.0f}h old: "
                           f"{st.get('last_backup_error', '')[:200]}"))
    if st.get("graph_dump_skipped") and st.get("last_backup_result") == "partial":
        out.append(Problem("backup:graph", "last backup skipped the graph dump: "
                           + st["graph_dump_skipped"][:200]))
    if st.get("plan_error"):               # part of what to back up could not be told: it was left out
        out.append(Problem("backup:plan", "BACKUP INCOMPLETE, its plan has a problem: " + st["plan_error"][:300],
                           "critical"))
    if st.get("mirror_error"):
        out.append(Problem("backup:mirror", "Second copy of the backup (BACKUP_MIRROR): "
                           + st["mirror_error"][-300:]))
    if st.get("copies_error"):
        out.append(Problem("backup:copies", str(st["copies_error"])[:300]))
    on = copies_on() if copies_on_ids is None else copies_on_ids
    for cid, c in sorted((st.get("copies") or {}).items()) if isinstance(st.get("copies"), dict) else ():
        last = c.get("lastRun") if isinstance(c, dict) and isinstance(c.get("lastRun"), dict) else None
        if last and last.get("ok") is False and cid in on:     # a paused or removed copy is not alerted on     # its own words (scripts/backup.py run_copy), never rclone's text
            out.append(Problem(f"backup:copy:{cid}", f"Copy of the backup {cid} was not made: "
                               + str(c.get("why") or "")[:300]))
    rok = st.get("last_restore_ok")
    if st.get("last_restore_result") == "failed":
        lt = st.get("last_restore_test", {})
        why = lt.get("error") or "; ".join(lt.get("problems", []))
        out.append(Problem("backup:restore", f"restore test FAILED: {why[:300]}"))
    elif ok and (not rok or now - rok > FRESHNESS_H["restore"] * H):
        out.append(Problem("backup:restore", "no successful restore test in "
                           f"{FRESHNESS_H['restore']}h"))
    return out


def disk_problem(mount: str, pct: float) -> Problem | None:
    if pct >= DISK_CRIT:
        return Problem(f"disk:{mount}", f"disk {mount} is {pct:.0f}% full", "critical")
    if pct >= DISK_WARN:
        return Problem(f"disk:{mount}", f"disk {mount} is {pct:.0f}% full")
    return None


# The assistant's bootstrap files. OpenClaw cuts each one at its limit without a word, so
# the monitor alerts before that: AGENTS.md above 38,000 characters when its limit is 40,000.
OPENCLAW_DIR = settings.openclaw_home(LIVE)
BOOTSTRAP_STATUS = f"{STATE_DIR}/bootstrap-budget.json"            # written nightly by bootstrap_budget.py
BOOTSTRAP_ALERT_SHARE = 0.95
BOOTSTRAP_FILES = ("AGENTS.md", "MEMORY.md", "USER.md", "SOUL.md", "IDENTITY.md", "HEARTBEAT.md")
USER_MD_MAX_CHARS = 4_000


def bootstrap_limits(cfg: dict) -> tuple[int, int]:
    """(per-file limit, total limit) in characters, from openclaw.json (OpenClaw's defaults: 20,000 and 60,000)."""
    d = (cfg.get("agents") or {}).get("defaults") or {}
    return int(d.get("bootstrapMaxChars") or 20_000), int(d.get("bootstrapTotalMaxChars") or 60_000)


def bootstrap_problems(sizes: dict[str, int], max_chars: int, total_max: int, job: dict, now: float) -> list[Problem]:
    """sizes: file name -> characters (not bytes: the limits count characters). job: bootstrap-budget.json."""
    out = []
    for name, n in sorted(sizes.items()):
        limit = min(USER_MD_MAX_CHARS, max_chars) if name == "USER.md" else max_chars
        alert_at = int(limit * BOOTSTRAP_ALERT_SHARE)
        if n > limit:
            out.append(Problem(f"bootstrap:{name}", f"{name} is {n:,} characters, over OpenClaw's {limit:,}: the "
                               f"assistant no longer sees its end (scripts/bootstrap_budget.py run)", "critical"))
        elif n > alert_at:
            out.append(Problem(f"bootstrap:{name}", f"{name} is {n:,} characters, above {alert_at:,} "
                               f"(OpenClaw cuts it at {limit:,}): scripts/bootstrap_budget.py run"))
    total = sum(sizes.values())
    if total > int(total_max * BOOTSTRAP_ALERT_SHARE):
        out.append(Problem("bootstrap:total", f"the bootstrap files total {total:,} characters "
                           f"(OpenClaw injects at most {total_max:,})", "critical" if total > total_max else "warn"))
    if job.get("result") == "failed":
        out.append(Problem("bootstrap:budget-job", "the nightly AGENTS.md split failed and was rolled back: "
                           + str(job.get("reason", ""))[:300]))
    elif job.get("result") == "stuck":
        out.append(Problem("bootstrap:budget-job", "AGENTS.md is over its budget and only pinned sections are "
                           "left to move: trim it by hand", alert=False))
    return out


def check_bootstrap(now: float, ctx: dict) -> list[Problem]:
    ws = os.path.join(OPENCLAW_DIR, "workspace")
    if not os.path.isdir(ws):
        return []
    sizes = {}
    for name in BOOTSTRAP_FILES:
        try:
            with open(os.path.join(ws, name), encoding="utf-8") as f:
                sizes[name] = len(f.read())
        except OSError:
            pass
    max_chars, total_max = bootstrap_limits(load_json(os.path.join(OPENCLAW_DIR, "openclaw.json")))
    return bootstrap_problems(sizes, max_chars, total_max, load_json(BOOTSTRAP_STATUS), now)


UPDATE_STATUS_MAX_AGE_H = 3 * 24


def update_problems(st: dict, now: float) -> list[Problem]:
    """Security findings of update-check.py (low-severity advisories are summary-only), plus a
    warning when its status is too old to trust."""
    out = [Problem(p["key"], p["msg"], alert=p.get("alert", True))
           for p in st.get("security", [])]
    checked = st.get("checked_at")
    if checked and now - checked > UPDATE_STATUS_MAX_AGE_H * H:
        out.append(Problem("update:stale", f"update check has not run for {(now - checked) / H:.0f}h "
                           "— systemctl --user status update-check.timer"))
    return out


def age_problem(key: str, what: str, ts: float | None, now: float) -> Problem | None:
    limit = FRESHNESS_H[key]
    if ts is None:
        return Problem(f"fresh:{key}", f"{what}: no data found")
    if now - ts > limit * H:
        return Problem(f"fresh:{key}", f"{what} is {(now - ts) / H:.0f}h old (limit {limit}h)")
    return None


# ----------------------------------------------------------------------------- probes (I/O)

def sh(cmd: list[str], timeout: int = 60, stdin=None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=stdin is None, timeout=timeout,
                          check=False, stdin=stdin)


def read_lines(path: str, tail_bytes: int = 200_000) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - tail_bytes))
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def read_marker_lines(path: str) -> list[str]:
    """The whole log's own lines ("[<time>] ..." and the lanes' "aborted:" verdicts), without the
    per-episode chatter between them. One WhatsApp graph run writes ~400 KB of chatter, so a byte tail
    loses the previous run's END (and the current START) while a run is going."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [l.rstrip("\n") for l in f if l.startswith(("[", "aborted:"))]
    except OSError:
        return []


def load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def check_scheduler(now: float) -> list[Problem]:
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import jobs as manifest
    left_out: list[str] = []
    todo = manifest.running(set(settings.get_list("MODULES")), problems=left_out)   # the manifest's and generated
    states = {n: load_json(os.path.join(SCHEDULER_STATE, f"{n}.json")) for n in todo}
    try:
        with open(os.path.join(SCHEDULER_STATE, "heartbeat")) as f:
            beat = float(f.read().strip())
    except (OSError, ValueError):
        beat = None
    return scheduler_problems(todo, states, now, beat) + generated_jobs_problems(left_out)


def stack_containers() -> list[str]:
    """The containers `scripts/stack up` keeps running for the modules that are on."""
    r = sh([STACK, "config", "--services"], timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"scripts/stack config failed: {r.stderr.strip()[-200:]}")
    return [f"{PROJECT}-{svc}-1" for svc in r.stdout.split()]


def check_timers(now: float, ctx: dict) -> list[Problem]:
    if SCHEDULER == "container":
        return check_scheduler(now)
    r = sh(["systemctl", "--user", "list-timers", "--output=json"])
    timers = json.loads(r.stdout or "[]")
    services = {}
    for t in timers:
        svc = t.get("activates")
        if svc:
            p = sh(["systemctl", "--user", "show", svc, "-p", "Result", "-p", "ExecMainStatus",
                    "-p", "ActiveState"])
            services[svc] = parse_props(p.stdout)
    return timer_problems(timers, services, now)


def check_failed_units(now: float, ctx: dict) -> list[Problem]:
    out = []
    if not shutil.which("systemctl"):          # inside the scheduler container
        return out
    for scope, args in (("user", ["--user"]), ("system", [])):
        r = sh(["systemctl", *args, "list-units", "--state=failed", "--plain", "--no-legend"])
        for line in r.stdout.splitlines():
            unit = line.split()[0] if line.split() else ""
            if unit:
                key = f"unit:{unit}" if scope == "user" else f"sysunit:{unit}"
                out.append(Problem(key, f"{scope} unit {unit} is in failed state"))
    return out


def check_containers(now: float, ctx: dict) -> list[Problem]:
    r = sh(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"])
    rows = [tuple(l.split("\t", 1)) for l in r.stdout.splitlines() if "\t" in l]
    expected = stack_containers() + settings.get_list("HEALTH_EXTERNAL_CONTAINERS") if HARDENED else None
    out = container_problems(rows, set(), expected)
    if not ctx["backup_running"]:
        for c, tool in MCP_PROBES.items():
            if any(p.key == f"container:{c}" for p in out):
                continue
            with open(PROBE, "rb") as f:
                pr = sh(["docker", "exec", "-i", c, "python3", "-", tool], timeout=150, stdin=f)
            if pr.returncode != 0:
                out.append(Problem(f"mcp:{c}", f"{c} does not answer a real MCP call: "
                                   f"{pr.stdout.decode(errors='replace').strip()[:200]}"))
    return out


def check_telegram(now: float, ctx: dict) -> list[Problem]:
    """The daily backup of every Telegram account (docs/modules/telegram.md, "Several accounts"): the default
    one's logs are TELEGRAM_HOME/logs, an extra account's TELEGRAM_HOME/accounts/<label>/logs."""
    out = []
    for label in telegram_accounts.accounts()[0]:
        out += check_telegram_account(now, label)
    return out


def check_telegram_account(now: float, label: str) -> list[Problem]:
    home = telegram_accounts.home(TELEGRAM_HOME or "", label)
    tag = "" if label == telegram_accounts.MAIN else f":{label}"
    who = "" if label == telegram_accounts.MAIN else f" (account {label})"
    logs = sorted(glob.glob(f"{home}/logs/daily-*.log"))
    if not logs:
        return [Problem(f"fresh:telegram{tag}", f"no Telegram daily backup logs found{who}")]
    newest = logs[-1]
    text = "\n".join(read_lines(newest))
    out = []
    p = age_problem("telegram", f"newest Telegram backup run{who}", os.path.getmtime(newest), now)
    if p:
        p.key += tag
        out.append(p)
    if "DAILY RUN DONE" not in text and now - os.path.getmtime(newest) > 2 * H:
        out.append(Problem(f"telegram{tag}:incomplete", f"Telegram daily run did not finish ({newest})"))
    if "FATAL" in text:
        out.append(Problem(f"telegram{tag}:fatal", f"Telegram daily run logged FATAL ({newest})"))
    # Telegram signed the server out (bin/_common.sh writes it; a new sign-in removes it): said by name, as long as
    # it lasts, so it is never days of runs that look fine (2026-12-01).
    try:
        with open(f"{home}/config/signed-out.json", encoding="utf-8") as f:
            why = str(json.load(f).get("reason") or "")
    except (OSError, ValueError, AttributeError):
        why = None
    if why is not None:
        out.append(Problem(f"telegram{tag}:signed_out",
                           f"Telegram signed the backup out of your account{who} ({why or 'no reason given'}): "
                           "sign in again in the app, Settings > Connections > Telegram account"))
    return out


def whatsapp_newest(state: dict) -> float | None:
    path = f"{WHATSAPP_HOME}/whatsapp-messages.jsonl"
    try:
        stt = os.stat(path)
    except OSError:
        return None
    cache = state.get("cache", {}).get("whatsapp", {})
    sig = [stt.st_mtime, stt.st_size]
    if cache.get("sig") == sig:
        return cache.get("newest")
    newest = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.search(r'"ts": (\d+)', line)
            if m:
                newest = max(newest, int(m.group(1)))
    state.setdefault("cache", {})["whatsapp"] = {"sig": sig, "newest": newest}
    return newest or None


# What a number's last import result means for the owner (scripts/whatsapp-import.sh writes .status.<number>.json).
WA_PROBLEM = {
    "needs_key": "not imported: it needs its own 64-character backup key (add it in the app: Settings ▸ Secrets; "
                 "or ./install secret WHATSAPP_DECRYPTION_KEY_{n})",
    "crypt14": "not imported: its backup is not end-to-end encrypted with a 64-character key (turn that on in WhatsApp "
               "on that phone, back up once, then add it in the app: Settings ▸ Secrets; "
               "or ./install secret WHATSAPP_DECRYPTION_KEY_{n})",
    "wrong_key": "not imported: the default key does not open its backup; it needs its own "
                 "(add it in the app: Settings ▸ Secrets; or ./install secret WHATSAPP_DECRYPTION_KEY_{n})",
    "uploading": "not imported: its backup is still uploading from the phone; what was imported before stays (on the "
                 "phone: WhatsApp ▸ Settings ▸ Chats ▸ Chat backup ▸ Back up, and let it finish)",
    "signin": "not imported: its Google account needs a sign-in (./install module login whatsapp --number {n})",
    "failed": "the last import failed (download or parse; daily-<date>.log)",
    "stale": "its backup on Drive is much newer than the newest imported message (daily-<date>.log)",
    "increments_unread": "behind: its daily increment backups could not be read, so notes and memory stop at its last "
                  "full backup (daily-<date>.log)",
}


def whatsapp_number_problems(numbers: list[str], statuses: dict, now: float) -> list[Problem]:
    """One problem per WhatsApp number that did not import on its last run, or has not run for a while.
    statuses: number -> {"state", "why", "at"} (None: never ran)."""
    out = []
    for n in numbers:
        st = statuses.get(n)
        if not st:
            out.append(Problem(f"whatsapp:{n}:never", f"WhatsApp +{n}: never imported (job whatsapp-import)"))
            continue
        state, why = st.get("state", ""), st.get("why", "")
        if state != "ok":
            msg = WA_PROBLEM.get(why if why in ("crypt14", "wrong_key", "increments_unread") else state, WA_PROBLEM["failed"])
            out.append(Problem(f"whatsapp:{n}:{state or 'failed'}", f"WhatsApp +{n}: " + msg.format(n=n)))
        elif now - float(st.get("at") or 0) > FRESHNESS_H["whatsapp"] * H:
            out.append(Problem(f"whatsapp:{n}:old", f"WhatsApp +{n}: not imported in {FRESHNESS_H['whatsapp']}h"))
    return out


def whatsapp_statuses(home: str) -> dict:
    out = {}
    for path in glob.glob(f"{home}/.status.*.json"):
        n = os.path.basename(path)[len(".status."):-len(".json")]
        st = load_json(path)
        if re.fullmatch(r"\d{6,15}", n) and isinstance(st, dict):
            out[n] = st
    return out


def graph_query(q: str) -> subprocess.CompletedProcess:
    """One read query on the graph (Memgraph), credentials read inside its container (never on argv)."""
    return sh(["docker", "exec", f"{PROJECT}-memgraph-1", "sh", "-c",
               'printf "%s;\\n" "$0" | mgconsole --username "$MEMGRAPH_USER" --password "$MEMGRAPH_PASSWORD" '
               '--output-format=csv', q], timeout=120)


def parse_graph_time(val: str) -> float | None:
    """Memgraph prints 2026-06-17T14:56:00.000000+00:00[Etc/UTC]; plain ISO forms parse as well."""
    val = re.sub(r"\[[^\]]*\]$", "", val.strip().strip('"')).replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(val).timestamp()
    except ValueError:
        return None


def graph_newest_episode() -> float | None:
    r = graph_query("MATCH (e:Episodic) RETURN max(e.created_at)")
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return parse_graph_time(r.stdout.strip().splitlines()[-1])


def graph_episode_count() -> int | None:
    """How many episodes the graph holds; None when the graph could not be asked."""
    r = graph_query("MATCH (e:Episodic) RETURN count(e)")
    try:
        return int(r.stdout.strip().splitlines()[-1].strip().strip('"')) if r.returncode == 0 else None
    except (ValueError, IndexError):
        return None


def graph_freshness_problem(newest: float | None, count, now: float) -> Problem | None:
    """The newest episode's age. A graph with no episode at all is a new installation whose first import
    has not run yet: nothing is late there, so no alert (count is called only then, and only once)."""
    if newest is None and count() == 0:
        return None
    return age_problem("graph", "newest graph episode", newest, now)


def size_bytes(text: str) -> float | None:
    """'2.37GiB' / '512.00MiB' / '1.5KiB' / '12B' -> bytes."""
    m = re.fullmatch(r"([\d.]+)\s*([KMGT]i)?B", text.strip().strip('"'))
    if not m:
        return None
    return float(m.group(1)) * 1024 ** " KMGT".index((m.group(2) or " ")[0])


def memgraph_memory_problem(info: dict) -> Problem | None:
    """SHOW STORAGE INFO rows -> a problem when resident memory nears Memgraph's own limit."""
    used, limit = size_bytes(info.get("memory_res", "")), size_bytes(info.get("allocation_limit", ""))
    if not used or not limit:
        return None
    if used > MEMGRAPH_MEM_WARN * limit:
        return Problem("memgraph:memory", f"Memgraph uses {used / 2**30:.1f} of its {limit / 2**30:.1f} GiB limit "
                       "(queries fail past it; raise MEMGRAPH_MEMORY_LIMIT_MB / MEMGRAPH_MEM_LIMIT, docs/MEMGRAPH.md)")
    return None


def check_freshness(now: float, ctx: dict) -> list[Problem]:
    out = []
    p = age_problem("whatsapp", "newest WhatsApp message", whatsapp_newest(ctx["state"]), now)
    if p:
        p.msg += " (phone's Google Drive backup or the importer)"
        out.append(p)
    if WHATSAPP_HOME:
        statuses = whatsapp_statuses(WHATSAPP_HOME)
        numbers = settings.get("WHATSAPP_NUMBERS", "").split() or sorted(statuses)
        out += whatsapp_number_problems(numbers, statuses, now)
    cal = f"{LIVE}/data/calendar-events.jsonl"
    out.append(age_problem("calendar", "calendar export",
                           os.path.getmtime(cal) if os.path.exists(cal) else None, now))
    gl = read_lines(GMAIL_LOG)
    gend = next((log_time(l) for l in reversed(gl) if "gmail-incremental END" in l), None)
    out.append(age_problem("gmail", "last Gmail incremental run", gend, now))
    if not ctx["backup_running"]:
        out.append(graph_freshness_problem(graph_newest_episode(), graph_episode_count, now))
    out += meetings_problems(read_lines(f"{LIVE}/meetings-incremental.log"), now)
    out += whatsapp_graph_problems(read_marker_lines(f"{LIVE}/whatsapp-graph.log"), now)
    out += maps_graph_problems(maps_upload.find_uploads(maps_upload.upload_dirs()),
                               maps_upload.load_ledger(os.path.join(maps_upload.base_dir(), "uploads.json")),
                               read_lines(f"{LIVE}/maps-graph.log"), now)
    lp = last_block(read_lines(f"{LIVE}/link-people.log"), "link-people START")
    if any("exited non-zero" in l for l in lp):
        out.append(Problem("link-people:failed", "link-people exited non-zero on its last run"))
    return [p for p in out if p]


def subscription_cap_problems(provider: str, st: dict, env: dict, now: float) -> list[Problem]:
    """With GRAPH_LLM_PROVIDER=claude-subscription: the feeders paused by their cap is news, not an error
    (graphiti-feeder/subscription_cap.py). Shown, never alerted."""
    if provider != "claude-subscription":
        return []
    import subscription_cap
    line, paused = subscription_cap.status_line(st, subscription_cap.Config(env), now)
    return [Problem("graph-subcap:paused", line, severity="info", alert=False)] if paused else []


def check_subscription_cap(now: float, ctx: dict) -> list[Problem]:
    sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
    import subscription_cap
    env = {k: settings.get(k, "") for k in ("SUBSCRIPTION_FEEDER_SHARE_7D", "SUBSCRIPTION_HARD_STOP")}
    return subscription_cap_problems(settings.get("GRAPH_LLM_PROVIDER", ""),
                                     subscription_cap.read_state(f"{LIVE}/data/graph-subcap/state.json"), env, now)


def memory_import_problems(st: dict, now: float) -> list[Problem]:
    """The memory import stalled (scripts/memory_import.py: work left, nothing pausing it, and no source sent an
    episode for a day): every feeder run "succeeded" by sending nothing, so nothing else here notices. 2026-11-26 to
    12-02 nothing went into memory and no alert said so."""
    if st.get("state") != "stalled":
        return []
    since = st.get("stalled_since")
    when = dt.datetime.fromtimestamp(since, TZ).strftime("%Y-%m-%d %H:%M") if since else "?"
    left = (st.get("episodes") or {}).get("left")
    return [Problem("memory-import:stalled",
                    f"the memory import has sent nothing since {when}" + (f" with {left} episodes left" if left else "")
                    + " and nothing pausing it: incremental.log, whatsapp-graph.log, DATA_DIR/gmail/incremental.log")]


def check_memory_import(now: float, ctx: dict) -> list[Problem]:
    return memory_import_problems(load_json(f"{LIVE}/data/memory-import/status.json"), now)


def check_backup(now: float, ctx: dict) -> list[Problem]:
    return backup_problems(load_json(BACKUP_STATUS), now)


def check_resources(now: float, ctx: dict) -> list[Problem]:
    out = []
    for mount in dict.fromkeys(("/", VOL)):
        u = shutil.disk_usage(mount)
        p = disk_problem(mount, 100.0 * u.used / u.total)
        if p:
            out.append(p)
    with open("/proc/meminfo") as f:
        mem = {l.split(":")[0]: int(l.split()[1]) for l in f if l.split()[1:]}
    if mem.get("MemAvailable", 1 << 40) < MEM_AVAILABLE_MIN_KB:
        out.append(Problem("memory", f"only {mem['MemAvailable'] // 1024} MB RAM available"))
    r = graph_query("SHOW STORAGE INFO")
    if r.returncode == 0:
        info = dict(row for row in csv.reader(r.stdout.splitlines()) if len(row) == 2)
        p = memgraph_memory_problem(info)
        if p:
            out.append(p)
    return out


def check_google_tokens(now: float, ctx: dict) -> list[Problem]:
    # check-google-tokens.py (daily) already DMs on expiry; list them for the summary only.
    return [Problem(f"gtoken:{os.path.basename(s)[len('gtoken-expired-'):]}",
                    f"Google token expired: {os.path.basename(s)[len('gtoken-expired-'):]} "
                    "(re-link at /secure/secrets)", alert=False)
            for s in glob.glob(f"{LIVE}/.monitor/gtoken-expired-*")]


def check_meeting_sync(now: float, ctx: dict) -> list[Problem]:
    try:
        with urllib.request.urlopen(MEETING_SYNC_HEALTHZ, timeout=10) as r:
            if r.status == 200:
                return []
            return [Problem("meeting-sync:healthz", f"meeting-sync /healthz returned {r.status}")]
    except Exception as e:  # noqa: BLE001
        return [Problem("meeting-sync:healthz", f"meeting-sync /healthz unreachable: {e}")]


def check_updates(now: float, ctx: dict) -> list[Problem]:
    return update_problems(load_json(UPDATE_STATUS), now)

def patch_problems(guard: dict | None, view: dict | None) -> list[Problem]:
    """The checkout is the public code plus its declared changes (scripts/patches.py): anything else is drift, red. A
    declared change that holds an update back is yellow until the owner chooses (Settings ▸ Updates)."""
    out = []
    if guard is not None and not guard.get("ok"):
        out.append(Problem("patches:drift", "the code is not the public release plus its declared changes: "
                           + "; ".join(guard.get("problems") or [])[:400]
                           + " (scripts/patches.py check; make it a declared change or take it away)", severity="critical"))
    waiting = (view or {}).get("waiting")
    if waiting and ((waiting.get("rework") or {}).get("state")) == "ready":
        out.append(Problem("patches:waiting", f"the update to {waiting.get('release') or 'the new release'} can go ahead: "
                           f"the local change {waiting.get('patch')} was reworked for it. Run the update"))
    elif waiting:
        out.append(Problem("patches:waiting", f"the update to {waiting.get('release') or 'the new release'} waits: "
                           f"the local change {waiting.get('patch')} does not fit it ({waiting.get('detail') or 'conflict'}). "
                           "Settings ▸ Updates: update without it, or have it reworked"))
    return out


def check_patches(now: float, ctx: dict) -> list[Problem]:
    if not os.path.isdir(os.path.join(LIVE, ".git")):
        return []                       # a release tarball: no git, nothing to compare
    try:
        return patch_problems(patches.check(LIVE), patches.view(LIVE))
    except (patches.PatchError, OSError, subprocess.SubprocessError) as e:
        return [Problem("patches:unreadable", f"the checkout's declared changes could not be checked: {str(e)[:200]}")]


def selfadmin_problems(enabled: bool, oldest_request_age_s: float | None, locked: bool) -> list[Problem]:
    """Self-administration (docs/SELF_ADMIN.md): a request nobody consumed means the host
    service is not running. A lock is the owner's doing and only shows in the summary."""
    out = []
    if enabled and oldest_request_age_s is not None and oldest_request_age_s > 300:
        out.append(Problem("selfadmin:stuck", "a self-administration request has waited "
                           f"{oldest_request_age_s / 60:.0f} min unread: the host service is not running"))
    if enabled and locked:
        out.append(Problem("selfadmin:locked", "self-administration is locked (scripts/selfadmin unlock)", alert=False))
    return out


def check_selfadmin(now: float, ctx: dict) -> list[Problem]:
    inbox = os.path.join(settings.openclaw_home(ROOT), "selfadmin", "requests")
    ages = []
    try:
        for name in os.listdir(inbox):
            if name.endswith(".json") and not name.startswith("."):
                ages.append(now - os.lstat(os.path.join(inbox, name)).st_mtime)
    except OSError:
        pass
    locked = os.path.exists(os.path.join(os.environ.get("MYBOT_STATE_DIR") or STATE_DIR, "selfadmin", "locked.json"))
    return selfadmin_problems(settings.get("SELFADMIN", "off") == "on", max(ages) if ages else None, locked)


def addon_problems(now: float, addons: list[tuple[str, str, dict, list[dict]]]) -> list[Problem]:
    """`addon:<id>` for each of the owner's add-ons that is on: its last run failed (the monitor's two-run rule keeps a
    single blip quiet), or a scheduled one is late, by twice its interval and at least 26 h for one that runs daily or
    weekly. `addons`: (id, title, schedule, runs newest first) as scripts/addons.py keeps them."""
    out = []
    for cid, title, schedule, runs in addons:
        last = runs[0] if runs else None
        if last and not last.get("ok"):
            out.append(Problem(f"addon:{cid}", f"your add-on {title} failed: {str(last.get('why') or 'no reason given')[:200]}"))
            continue
        if "after" in schedule or not last:
            continue
        if "every" in schedule:
            n, unit = int(schedule["every"][:-1]), schedule["every"][-1]
            limit = max(2 * n * {"m": 60, "h": 3600, "d": 86400}[unit], H)
        else:
            limit = (26 if not schedule.get("on") or len(schedule["on"]) == 7 else 2 * 7 * 24) * H
        age = now - float(last.get("at") or 0)
        if age > limit:
            out.append(Problem(f"addon:{cid}", f"your add-on {title} has not run for {age / H:.0f} h"))
    return out


def check_addons(now: float, ctx: dict) -> list[Problem]:
    root = os.path.join(os.environ.get("MYBOT_STATE_DIR") or STATE_DIR, "connectors")
    found = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    for cid in names:
        base = os.path.join(root, cid)
        if not cid.startswith("my-") or not os.path.isfile(os.path.join(base, "on")):
            continue
        d = load_json(os.path.join(base, "definition.json"))
        if not isinstance(d.get("addon"), dict) or d["addon"].get("recipe"):
            continue
        runs = load_json(os.path.join(base, "addon-run.json")).get("runs") or []
        found.append((cid, str(d.get("title") or cid)[:60], d["addon"].get("schedule") or {},
                      [r for r in runs if isinstance(r, dict)]))
    return addon_problems(now, found)


CHECKS = [check_selfadmin, check_timers, check_failed_units, check_containers, check_telegram, check_freshness,
          check_backup, check_resources, check_google_tokens, check_meeting_sync, check_updates,
          check_subscription_cap, check_bootstrap, check_memory_import, check_patches, check_addons]


def collect(state: dict, now: float) -> list[Problem]:
    st = load_json(BACKUP_STATUS)
    running = st.get("running_since")
    ctx = {"state": state, "backup_running": bool(running and now - running < 8 * H)}
    problems: dict[str, Problem] = {}
    for check in CHECKS:
        try:
            found = check(now, ctx)
        except Exception as e:  # noqa: BLE001 — a broken check must itself be visible
            found = [Problem(f"check:{check.__name__}", f"health check {check.__name__} crashed: "
                             f"{type(e).__name__}: {e}")]
        for p in found:
            problems.setdefault(p.key, p)      # first wins (timer result vs failed-unit list)
    modules = set(settings.get_list("MODULES")) if settings.get("MODULES", None) is not None else None
    return module_filter(list(problems.values()), modules)


# ----------------------------------------------------------------------------- main

def notify(msg: str) -> bool:
    try:
        return subprocess.run([NOTIFY, msg], timeout=60, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def save_state(state: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def summary_text(problems: list[Problem], state: dict, now: float) -> str:
    st = load_json(BACKUP_STATUS)
    bs = st.get("last_backup_stats", {})
    rs = st.get("last_restore_test", {})
    lines = []
    if not problems:
        lines.append("✅ Weekly check: all systems OK.")
    else:
        lines.append(f"⚠️ Weekly check: {len(problems)} issue(s):")
        silenced = state.get("silenced", {})
        for p in sorted(problems, key=lambda p: (p.severity != "critical", p.key)):
            tag = " (silenced)" if silenced.get(p.key, 0) > now else ""
            lines.append(f"• {p.msg}{tag}")
    if st.get("last_backup_ok"):
        repo = bs.get("repo_stats", {})
        size = f"{repo['total_size'] / 1e9:.1f} GB" if "total_size" in repo else "size unknown"
        lines.append(f"\nBackup: last ok {(now - st['last_backup_ok']) / H:.0f}h ago, "
                     f"repo {size}, "
                     f"graph {bs.get('graph_counts', {}).get('episodes', '?')} episodes; "
                     f"restore test {st.get('last_restore_result', 'never')} "
                     f"({rs.get('snapshot_id', '-')}).")
    for mount in dict.fromkeys(("/", VOL)):
        u = shutil.disk_usage(mount)
        lines.append(f"Disk {mount}: {100.0 * u.used / u.total:.0f}% ({u.free / 1e9:.0f} GB free)")
    upd = load_json(UPDATE_STATUS).get("weekly_line")
    if upd:                              # only present when something is behind
        lines.append(upd)
    return truncate("\n".join(lines))


def main(argv: list[str]) -> int:
    state = load_json(STATE_FILE)
    now = time.time()
    if argv[:1] == ["--silence"] and len(argv) >= 2:
        days = float(argv[argv.index("--days") + 1]) if "--days" in argv else 7.0
        state.setdefault("silenced", {})[argv[1]] = now + days * 86400
        save_state(state)
        print(f"silenced {argv[1]} for {days:g} days")
        return 0
    if argv[:1] == ["--unsilence"] and len(argv) >= 2:
        state.get("silenced", {}).pop(argv[1], None)
        save_state(state)
        print(f"unsilenced {argv[1]}")
        return 0
    problems = collect(state, now)
    if argv[:1] == ["--list"]:
        for p in problems:
            print(f"{p.severity:8} {p.key:45} {p.msg}")
        for k, v in state.get("silenced", {}).items():
            print(f"silenced {k} until {dt.datetime.fromtimestamp(v):%F %H:%M}")
        return 0
    if argv[:1] == ["--summary"]:
        ok = notify(summary_text(problems, state, now))
        return 0 if ok else 1
    quiet = is_quiet(dt.datetime.fromtimestamp(now, TZ))
    new_alerts, reminders, recovered, new_state = decide(state, problems, now, quiet)
    msg = compose(new_alerts, reminders, recovered)
    print(f"{len(problems)} problem(s): {', '.join(p.key for p in problems) or 'none'}"
          f"{' [quiet hours]' if quiet else ''}")
    if msg:
        if notify(msg):
            print("alert sent")
        else:
            # keep the old alert marks so the next run retries; still record what we saw
            prev = state.get("problems", {})
            for k, e in new_state["problems"].items():
                e["alerted"] = (prev.get(k) or {}).get("alerted")
            for k, _ in recovered:
                new_state["problems"][k] = prev[k]      # retry the "recovered" note next run
            print("ALERT FAILED TO SEND", file=sys.stderr)
            save_state(new_state)
            return 1
    save_state(new_state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
