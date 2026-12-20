#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Memory ▸ a data source's setup (the sheet a Data health row opens in the apps): the owner's settings for each
source, honoured by the jobs that back it up and feed it into memory; what the apps show about each source; and
the actions he asks for there (back up now, feed now, remove from memory).

The Suslik server writes the settings and the requests into its own data directory (src/sources.js); this host
side reads them, does the work and writes what it knows back next to them. The directory (SUSLIK_SOURCES_DIR, else
the gateway's data/sources: DATA_DIR/suslik/data/sources on an installed stack, ~/suslik-gateway/data/sources on
the first host):

    settings.json       {"sources": {"telegram": {"memory": true, "since": "2018-01-01", "priority": "normal",
                        "backup": true}, ...}, "at": unix, "by": "app:<device>"}; a missing key is its default
    requests/<id>.json  {"id", "source", "action", "namespaces"?, "at", "by"}: an action he asked for
    results/<id>.json   {"id", "source", "action", "state": queued|running|done|failed, "message", "at", "started"?,
                        "added"?}: queued until its job really runs, running while it does, then what it did
    following/<id>.json a request whose job was started, followed by `tick` until that run ends
    status.json         what the host knows about every source (written by `tick`), for GET /api/v1/memory/sources

What each setting does, and the jobs that honour it:

    memory    false: nothing new goes into memory from this source (what is there stays). The feeders check it
              before every pass (feeder-guard.sh source_on): telegram-incremental, whatsapp-graph, the feed step
              of gmail-incremental, meetings-incremental, notes-incremental, maps-graph, connectors-feed. A connector's source
              (`cx-<id>`, or the one its description names) is off until the owner turns it on: fetching is not
              importing.
    since     YYYY-MM-DD: only days from then on are fed (the Telegram and WhatsApp feeders' --since; the memory
              import's count uses it too). Earlier days already in memory stay.
    priority  high | normal | low, for the sources whose history is imported under the shared AI cap (Telegram,
              WhatsApp, Gmail): a source feeds only while no source of a higher priority still has history to
              import (memory-import's progress.json) and sent some in the last PRIORITY_STALL_H hours.
    backup    false: the source's backup stops taking new data (telegram-backup, whatsapp-import, the sync step of
              gmail-incremental, calendar-export, google-contacts, garmin-sync). What was backed up stays.

    sources.py allowed memory|backup SOURCE   exit 0: go on; 1: switched off (the reason on stdout)
    sources.py since SOURCE                   the start date, or nothing
    sources.py tick                           do the waiting requests; rewrite status.json when it is old
    sources.py status [--write]               print (and write) status.json
    sources.py remove ID                      one removal request (started by `tick`, as its own process)
    sources.py other-folders SOURCE           {vault folder: source} of every other source, as JSON (the notes
                                              feeder never feeds these)

Stdlib only: the feeder wrappers run it on the host, the scheduler in its container.
"""
from __future__ import annotations

import ast
import datetime as dt
import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("SOURCES_ROOT") or Path(__file__).resolve().parent.parent)   # SOURCES_ROOT: tests
sys.path.insert(0, str(ROOT / "config"))
sys.path.insert(0, str(ROOT / "scripts"))

import memory_import as _mi  # noqa: E402  (the registry reader and the connectors' job name)

CONNECTOR_JOB = _mi.CONNECTOR_JOB
CONNECTOR_LOCK = _mi.CONNECTOR_LOCK
PRIORITIES = ("high", "normal", "low")
DEFAULTS = {"memory": True, "since": None, "priority": "normal", "backup": True}
PRIORITY_STALL_H = 48            # a higher source that sent nothing for this long does not hold the others back
STATUS_MAX_AGE_S = 600           # tick rewrites status.json when it is older than this
REMOVE_LOCK_WAIT_S = 3 * 3600    # a removal waits this long for the source's running feeder to finish
ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
NS_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# The sources not yet described (shrink-only: a source that moves into its description, connectors/catalog/<id> or
# connectors/platform/<id> with memory.source, leaves here; spec() adds the described ones, extension_gen.sources).
#   memory.job      the job that feeds it into memory (config/jobs.toml); None: fed by hand
#   memory.lock     that job's lock file (relative to the checkout), held while it feeds
#   memory.prefixes / namespaces  its namespaces in the graph (group_id prefixes / exact ids)
#   memory.state    its feeder's watermark files in the feeder state volume (moved aside on removal)
#   memory.since / priority       whether the start date / the priority applies
#   backup.job      the job that backs it up or syncs it; schedule: shown when the manifest does not have it
LEGACY_SPEC: dict[str, dict] = {
    "telegram": {
        "label": "Telegram", "unit": "conversation",
        "memory": {"job": "telegram-incremental", "lock": ".incremental.lock", "prefixes": ("tg_", "tgchat_"),
                   "assistant": True, "state": ("feeder-state.json",), "since": True, "priority": True},
        "backup": {"job": "telegram-backup"},
    },
    "whatsapp": {
        "label": "WhatsApp", "unit": "conversation",
        "memory": {"job": "whatsapp-graph", "lock": ".whatsapp-graph.lock", "prefixes": ("wa_", "wachat_"),
                   "state": ("whatsapp-feeder-state.json",), "since": True, "priority": True},
        "backup": {"job": "whatsapp-import"},
    },
    "gmail": {
        "label": "Gmail", "unit": "email thread",
        "memory": {"job": "gmail-incremental", "lock": ".gmail-incremental.lock", "prefixes": ("gmail_",),
                   "state": ("gmail-feeder-state.json", "gmail-feeder-state-shard-*.json"), "priority": True},
        "backup": {"job": "gmail-incremental"},
    },
    "meetings": {
        "unit": "meeting",
        "memory": {"job": "meetings-incremental", "lock": ".meetings-incremental.lock", "namespaces": ("meetings",),
                   "state": ("meetings-feeder-state.json",)},
    },
    "calendar": {"backup": {"job": "calendar-export"}},
    "contacts": {"backup": {"job": "google-contacts"}},
    "location": {
        "unit": "trip",
        "memory": {"job": "maps-graph", "lock": ".maps-graph.lock", "namespaces": ("location",),
                   "state": ("maps-feeder-state.json",)},
    },
    "slack": {},
}
LEGACY_SPEC_TAIL = 1             # the described sources go before the last this many (today's order, the apps')
ACTIONS = ("backup-now", "feed-now", "remove")

class _Described:
    """The described sources, kept until a description changes (`key`), and the last reason they could not be read."""
    key = None
    spec: dict = {}
    views: dict = {}
    rest: frozenset = frozenset()    # the ones that take the rest of the namespaces (listed last)
    said = None
    failed = False


def _description_files() -> tuple:
    """What the described sources are read from, with each file's change time (the cache's key)."""
    import connectors_registry as cr
    out = []
    for d in (cr.CATALOG_DIR, cr.PLATFORM_DIR):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            try:
                st = os.stat(os.path.join(d, n, "connector.json"))
            except OSError:
                continue
            out.append((d, n, st.st_mtime_ns, st.st_size))
    return tuple(out)


def described() -> tuple[dict[str, dict], dict[str, dict]]:
    """(entries in LEGACY_SPEC's shape, the apps' views) of the sources the checkout's descriptions give
    (extension_gen.sources and source_views), read again when a description changes. Descriptions that cannot be
    read give none (said once on stderr): the legacy sources and the registry's connectors still work."""
    try:
        key = _description_files()
        if key != _Described.key:
            import connectors_registry as cr
            import extension_gen
            cat = cr.catalogue(cr.Roots())
            spec_ = extension_gen.sources(cat)
            _Described.spec, _Described.views = spec_, extension_gen.source_views(cat)
            _Described.rest = frozenset(k for k, v in spec_.items() if extension_gen.takes_the_rest(v))
            _Described.key = key
        _Described.failed = False
    except Exception as e:  # noqa: BLE001 - a job must not fail on the descriptions
        _Described.failed = True
        why = f"{type(e).__name__}: {e}"
        if _Described.said != why:
            _Described.said = why
            print(f"sources: the described sources cannot be read ({why}); only the legacy ones are listed",
                  file=sys.stderr)
        return {}, {}
    return _Described.spec, _Described.views


def static_spec() -> dict[str, dict]:
    """LEGACY_SPEC with the described sources in it: every source that is there without the registry, in today's
    order (the described ones before the last LEGACY_SPEC_TAIL, one that takes the rest of the namespaces last)."""
    mine = described()[0]
    legacy = list(LEGACY_SPEC.items())
    cut = len(legacy) - LEGACY_SPEC_TAIL
    rest = [(k, v) for k, v in mine.items() if k in _Described.rest]
    named = [(k, v) for k, v in mine.items() if k not in _Described.rest]
    return dict(legacy[:cut] + named + legacy[cut:] + rest)


def spec(s: dict[str, str] | None = None) -> dict[str, dict]:
    """static_spec() plus one source per connector of the registry (scripts/connectors_registry.py): `cx-<id>` (or
    the source its description names), fed into memory by the connectors-feed job from its namespace, with a
    watermark file of its own (so removing one connector moves only its own aside). Read at every call: connectors
    come and go without a restart."""
    out = static_spec()
    for e in _mi.connector_registry(s):
        mem = {"job": CONNECTOR_JOB, "lock": CONNECTOR_LOCK, "namespaces": (e["namespace"],),
               "state": (f"connectors-feeder-state-{e['id']}.json",)}
        out[e["source"]] = {**out.get(e["source"], {}), "memory": mem, "connector": {"id": e["id"], "title": e["title"]}}
    return out


CONNECTOR_SOURCE_RE = re.compile(r"^cx-[a-z0-9]+(-[a-z0-9]+)*$")


def deleted_connector(r) -> dict | None:
    """The memory of a connector that is no longer in the registry, from the removal request that says so, else None.
    Deleting a connector with "forget" removes it from registry.json at once, so the request carries what the
    registry no longer can: its namespace and the feeder's state file. Both must be exactly what the id gives (the
    same way spec() builds them), so a request can name nothing but that connector's own memory."""
    if not isinstance(r, dict) or r.get("action") != "remove":
        return None
    sid = r.get("source")
    if not isinstance(sid, str) or len(sid) > 43 or not CONNECTOR_SOURCE_RE.match(sid):
        return None
    cid = sid[3:]
    ns, state = "cx_" + cid.replace("-", "_"), f"connectors-feeder-state-{cid}.json"
    if r.get("namespaces") != [ns] or r.get("state") != [state]:
        return None
    return {"job": CONNECTOR_JOB, "lock": CONNECTOR_LOCK, "namespaces": (ns,), "state": (state,)}


def registry_sources(s: dict[str, str] | None = None) -> frozenset[str]:
    """The sources of the connectors the registry lists (registry.json, found through the settings `s`)."""
    return frozenset(e["source"] for e in _mi.connector_registry(instance() if s is None else s))


def is_connector(source: str, listed: frozenset[str] | None = None) -> bool:
    """A source that is a connector's (default: not fed into memory until the owner says so): cx-<id>, the source an
    engine connector's description names, and the source of any connector the registry lists (`listed`, read once
    by the caller; None: read here), so a description that cannot be read never turns a connector's memory on."""
    if source.startswith("cx-") or (described()[1].get(source) or {}).get("connector") is True:
        return True
    return source in (registry_sources() if listed is None else listed)


# ----------------------------------------------------------------------------- settings and places

def instance() -> dict[str, str]:
    """config/instance.env, the environment winning."""
    try:
        import instance_settings
        out = dict(instance_settings.load())
    except Exception:  # noqa: BLE001 - a job must not fail on its settings file
        out = {}
    for k, v in os.environ.items():
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", k):
            out[k] = v
    return out


def sources_dir(s: dict[str, str] | None = None) -> Path:
    s = instance() if s is None else s
    if s.get("SUSLIK_SOURCES_DIR"):
        return Path(s["SUSLIK_SOURCES_DIR"])
    if s.get("STACK_LAYOUT", "legacy") != "legacy" and s.get("DATA_DIR"):
        return Path(s["DATA_DIR"]) / "suslik" / "data" / "sources"
    return Path.home() / "suslik-gateway" / "data" / "sources"


def _load_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def clean(source: str, raw, listed: frozenset[str] | None = None) -> dict:
    """One source's settings with every key at a valid value (a bad or missing one is its default)."""
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    if isinstance(raw.get("memory"), bool):
        out["memory"] = raw["memory"]
    if isinstance(raw.get("backup"), bool):
        out["backup"] = raw["backup"]
    if raw.get("priority") in PRIORITIES:
        out["priority"] = raw["priority"]
    since = raw.get("since")
    if isinstance(since, str) and DATE_RE.match(since):
        try:
            dt.date.fromisoformat(since)
            out["since"] = since
        except ValueError:
            pass
    if is_connector(source, listed) and not isinstance(raw.get("memory"), bool):
        out["memory"] = False           # fetching is not importing: a connector feeds memory only when switched on
    mem = static_spec().get(source, {}).get("memory") or {}
    if not mem.get("since"):
        out["since"] = None
    if not mem.get("priority"):
        out["priority"] = "normal"
    return out


def settings(d: Path | None = None) -> dict[str, dict]:
    """Every source's settings, defaults filled in."""
    raw = _load_json((d or sources_dir()) / "settings.json", {}) or {}
    given = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    s = instance()
    listed = registry_sources(s)
    return {sid: clean(sid, given.get(sid), listed) for sid in spec()}


def set_memory_off(d: Path, source: str, by: str) -> None:
    """Switch a source's feeding off (a removal does it before it deletes, so nothing feeds it back)."""
    with _locked(d / ".settings.lock"):
        raw = _load_json(d / "settings.json", {}) or {}
        src = raw["sources"] = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
        cur = src.get(source) if isinstance(src.get(source), dict) else {}
        cur["memory"] = False
        src[source] = cur
        raw.update(at=int(time.time()), by=by)
        _save_json(d / "settings.json", raw)


class _locked:
    def __init__(self, path: Path, wait: float | None = None):
        self.path, self.wait = Path(path), wait

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a+")
        if self.wait is None:
            fcntl.flock(self.f, fcntl.LOCK_EX)
            return self
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() >= deadline:
                    self.f.close()
                    raise TimeoutError(str(self.path)) from None
                time.sleep(20)

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        finally:
            self.f.close()


# ----------------------------------------------------------------------------- what the jobs ask

def _progress(s: dict[str, str]) -> dict:
    return _load_json(ROOT / "data" / "memory-import" / "progress.json", {}) or {}


def held_back_by(source: str, cfg: dict[str, dict], progress: dict, now: float) -> str | None:
    """The higher-priority source this one waits for, or None. Only the sources the priority applies to count."""
    mine = PRIORITIES.index(cfg[source]["priority"])
    for other, sp in spec().items():
        if other == source or not (sp.get("memory") or {}).get("priority"):
            continue
        o = cfg[other]
        if not o["memory"] or PRIORITIES.index(o["priority"]) >= mine:
            continue
        e = progress.get(other) if isinstance(progress.get(other), dict) else {}
        left, sent = e.get("left"), e.get("sent")
        if isinstance(left, int) and left > 0 and isinstance(sent, (int, float)) and now - sent < PRIORITY_STALL_H * 3600:
            return other
    return None


def log(msg: str) -> None:
    """The job's own log (journal or the scheduler's log file): raw detail lives here, never in what the apps show."""
    print(f"sources: {msg}", file=sys.stderr)


def unit_of_source(sid: str) -> str:
    """What one counted thing in memory is, in the apps' words (its spec's `unit`): a chat's day is a conversation; a
    connector's entry is a day; anything else an item."""
    sp = LEGACY_SPEC.get(sid) or {}
    return sp.get("unit") or ("day" if is_connector(sid) else "item")      # Garmin is a connector named "garmin"


def plain_end(result) -> str:
    """Why a run failed, in the words the apps show (the raw result stays in the job's own log)."""
    if result in ("timeout",):
        return "It ran too long and was stopped."
    if result in ("signal", "core-dump", "watchdog", "killed"):
        return "It was stopped before it finished."
    return "It stopped with an error."


def specific_end(name: str, st: dict, s: dict[str, str]) -> str:
    """Why a job's last run failed when the job itself says more than its exit status ("" when it does not): the
    WhatsApp import names each phone that did not import and why (scripts/whatsapp_summary.py)."""
    if name != "whatsapp-import" or st.get("result") != "failed":
        return ""
    import whatsapp_summary                     # here: the jobs' own `sources.py allowed` needs nothing more
    since = float(st.get("last_start") or 0)
    return " ".join((whatsapp_summary.failure(whatsapp_summary.read_statuses(str(whatsapp_home(s)), since)) or "").split())[:300]


def allowed(kind: str, source: str, d: Path | None = None, now: float | None = None) -> tuple[bool, str]:
    cfg = settings(d)
    if source not in cfg:
        return True, ""
    c = cfg[source]
    if kind == "backup":
        return (True, "") if c["backup"] else (False, "The backup is paused: resume it first.")
    if not c["memory"]:
        return False, "Feeding into memory is off: turn it on first."
    if (spec()[source].get("memory") or {}).get("priority"):
        other = held_back_by(source, cfg, _progress(instance()), time.time() if now is None else now)
        if other:
            return False, (f"It waits for {(LEGACY_SPEC.get(other) or {}).get('label', other)}, which comes first and still has history to "
                           "read in.")
    return True, ""


# ----------------------------------------------------------------------------- jobs: when, how it went, run now

def manifest() -> dict:
    """Every job, the manifest's and those generated from the descriptions (scripts/jobs.py)."""
    try:
        import jobs
        return jobs.known()
    except Exception:  # noqa: BLE001
        return {}


def schedule_text(job) -> str:
    """"daily at 12:00", "every 15 minutes", "hourly", "daily at 07:00 and 16:30"."""
    if job is None:
        return ""
    if job.every:
        m = job.every // 60
        if m % 60 == 0:
            h = m // 60
            return "hourly" if h == 1 else f"every {h} hours"
        return f"every {m} minutes"
    times = []
    for line in job.cron:
        mi, hr, _, _, dow = line.split()
        if hr == "*":
            return "hourly" if mi.isdigit() else "several times an hour"
        if not (mi.isdigit() and hr.isdigit()):
            return "on a schedule"
        times.append(f"{int(hr):02d}:{int(mi):02d}")
        if dow != "*":
            return "weekly"
    return "daily at " + " and ".join(sorted(times))


def _cron_field(v: str, top: int) -> list[int] | None:
    """A cron field's values ("5", "1,5,17", "*/10", "*"), or None for a form not read here."""
    if v == "*":
        return list(range(top))
    if v.startswith("*/") and v[2:].isdigit() and int(v[2:]) > 0:
        return list(range(0, top, int(v[2:])))
    parts = v.split(",")
    if all(x.isdigit() and int(x) < top for x in parts):
        return sorted({int(x) for x in parts})
    return None


def schedule_plan(job, tz, now: float) -> dict | None:
    """A job's schedule for the apps to show in their own time zone: {"every": seconds} for an interval (or a cron
    that runs every hour or more often), {"daily": [epoch, …]} for its run times over the next 24 hours, sorted; None
    when unknown or not daily (weekly lines). `tz`: the zone its cron lines are read in."""
    if job is None:
        return None
    if job.every:
        return {"every": int(job.every)}
    base = dt.datetime.fromtimestamp(now, tz)
    times: set[int] = set()
    for line in job.cron:
        f = line.split()
        if len(f) != 5 or f[2:] != ["*", "*", "*"]:
            return None
        mins, hours = _cron_field(f[0], 60), _cron_field(f[1], 24)
        if mins is None or hours is None:
            return None
        if len(hours) == 24:
            gaps = [b - a for a, b in zip(mins, mins[1:] + [mins[0] + 60])]
            return {"every": 60 * min(gaps)}
        for h in hours:
            for m in mins:
                at = base.replace(hour=h, minute=m, second=0, microsecond=0)
                if at.timestamp() <= now:
                    at = (at.replace(tzinfo=None) + dt.timedelta(days=1)).replace(tzinfo=tz)
                times.add(int(at.timestamp()))
    return {"daily": sorted(times)} if times else None


def schedule_zone(s: dict[str, str]):
    """The zone a job's cron lines are read in: OWNER_TZ for the scheduler; the host's own for systemd timers."""
    from zoneinfo import ZoneInfo
    if systemd_host():
        return dt.datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(s.get("OWNER_TZ") or "UTC")
    except (ValueError, KeyError):
        return ZoneInfo("UTC")


def systemd_host() -> bool:
    return shutil.which("systemctl") is not None and not os.environ.get("SCHEDULER")


def unit_of(name: str, job) -> str | None:
    if job is not None and job.systemd:
        return job.systemd
    spec_unit = next((v["backup"].get("unit") for v in static_spec().values() if (v.get("backup") or {}).get("job") == name
                      and v["backup"].get("unit")), None)
    return spec_unit


def last_run(name: str, job, s: dict[str, str]) -> dict | None:
    """{"at", "ok", "running", "message"} of a job's last run, or None when unknown."""
    if name == "telegram-backup":
        return telegram_backup_run(s)
    unit = unit_of(name, job)
    if systemd_host() and unit:
        try:
            r = subprocess.run(["systemctl", "--user", "show", f"{unit}.service", "-p", "Result", "-p", "ExecMainStatus",
                                "-p", "ExecMainStartTimestamp", "-p", "ExecMainExitTimestamp", "-p", "ActiveState",
                                "--timestamp=unix"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None
        p = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        ts = lambda v: int(v[1:]) if v and v.startswith("@") and v[1:].isdigit() else None  # noqa: E731
        start, end = ts(p.get("ExecMainStartTimestamp")), ts(p.get("ExecMainExitTimestamp"))
        if start is None and end is None:
            return None
        running = p.get("ActiveState") in ("activating", "active", "reloading") and (end is None or (start or 0) > end)
        ok = p.get("Result") == "success" and p.get("ExecMainStatus", "0") == "0"
        return {"at": end or start, "ok": ok or running, "running": running, "started": start, "ended": end,
                "message": "" if ok or running else plain_end(p.get("Result"))}
    sched = Path(os.environ.get("MYBOT_STATE_DIR") or Path.home() / ".local/state/suslik") / "scheduler"
    st = _load_json(sched / f"{name}.json")
    if not isinstance(st, dict) or not (st.get("last_end") or st.get("last_start")):
        return None
    # the words ./install doctor and the health monitor use too: paused is not running, a mark no scheduler runs
    # any more is not running, an import that read some phones and names the one without its key is not a failure
    import job_view                               # here: the jobs' own `sources.py allowed` needs nothing more
    v = job_view.read(str(sched), name)
    ok = st.get("result") in (None, "success")
    told = st.get("said") if isinstance(st.get("said"), dict) else {}
    if v["status"] == "stopped":
        ok, message = False, "It stopped with the scheduler and did not finish."
    elif st.get("result") == "interrupted":       # a server update cut it off (stack/scheduler/scheduler.py)
        message = "A server update cut it off" + ("; it starts again by itself." if st.get("retry_at") else ".")
    elif v["status"] == "partial":
        message = " ".join(str(told.get("partial")).split())[:200]
    else:
        message = "" if ok else (specific_end(name, st, s) or plain_end(st.get("result")))
    num = lambda v: int(v) if isinstance(v, (int, float)) else None  # noqa: E731
    out = {"at": int(st.get("last_end") or st.get("last_start")), "ok": ok, "running": v["status"] == "running",
           "started": num(st.get("last_start")), "ended": num(st.get("last_end")), "message": message}
    if v["status"] == "paused":
        paused = _load_json(sched / f"{name}.paused") or {}
        out["paused"] = {"until": v["until"], "why": " ".join(str(paused.get("why") or "").split())[:200]}
    return out


def run_now(name: str, s: dict[str, str]) -> tuple[bool, str]:
    """Start a job now, in the background (its own lock keeps a second run out)."""
    job = manifest().get(name)
    try:
        if name == "telegram-backup" and systemd_host():
            daily = ROOT / "telegram-backup" / "bin" / "daily.sh"
            r = subprocess.run(["systemd-run", "--user", "--collect", f"--unit=suslik-telegram-backup-now-{int(time.time())}",
                                str(daily)], capture_output=True, text=True, timeout=30)
            return r.returncode == 0, (r.stderr.strip()[:200] or "started")
        unit = unit_of(name, job)
        if systemd_host() and unit:
            r = subprocess.run(["systemctl", "--user", "start", "--no-block", f"{unit}.service"],
                               capture_output=True, text=True, timeout=30)
            return r.returncode == 0, (r.stderr.strip()[:200] or "started")
        if job is None or job.runner == "host":
            return False, "This runs on the server's own schedule here, so the app cannot start it"
        subprocess.Popen([sys.executable, str(ROOT / "stack" / "scheduler" / "scheduler.py"), "--once", name],
                         cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True, "started"
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]


# ----------------------------------------------------------------------------- what each source has

def iso(ts) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else ""


def telegram_home(s) -> Path | None:
    p = s.get("TELEGRAM_BACKUP_DIR")
    return Path(p) if p and Path(p).is_dir() else None


def telegram_backup_run(s) -> dict | None:
    home = telegram_home(s)
    if not home:
        return None
    logs = sorted(glob.glob(str(home / "logs" / "daily-*.log")))
    if not logs:
        return None
    newest = logs[-1]
    try:
        with open(newest, "rb") as f:
            f.seek(max(0, os.path.getsize(newest) - 200_000))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    runs = text.split("================ DAILY RUN ")
    last = runs[-1] if len(runs) > 1 else text
    running = (home / "config" / ".daily.lock").exists()
    done = "DAILY RUN DONE" in last or "DONE " in last[:40]
    fatal = next((ln.strip() for ln in last.splitlines() if "FATAL" in ln), "")
    failed_export = "backup.sh reported errors" in last
    ok = done and not fatal
    if fatal:       # the raw line stays in the log: it can name chats, and it is not words for the apps
        msg = ("Telegram signed this server out: sign in again in Settings ▸ Connections." if "AUTH_KEY" in fatal
               else "It stopped with an error.")
    else:
        msg = "Some chats could not be saved." if failed_export else "" if ok or running else "It did not finish."
    return {"at": int(os.path.getmtime(newest)), "ok": ok or running, "running": running, "message": msg[:200]}


def telegram_scope(s) -> tuple[list[dict], str]:
    """The chat rule (bin/_common.sh tb_select) as counts and names, and the newest backed-up day."""
    home = telegram_home(s)
    if not home:
        return [], ""
    cfg = home / "config"
    meta = _load_json(cfg / "chats-meta.json", []) or []
    sizes = _load_json(cfg / "group-sizes.json", {}) or {}
    chats = _load_json(cfg / "chats.json", {}) or {}
    limit = int(s.get("TELEGRAM_MAX_GROUP_MEMBERS") or 25)
    keep = {int(k["id"]) if isinstance(k, dict) else int(k) for k in chats.get("keep_groups") or []
            if (isinstance(k, dict) and str(k.get("id", "")).lstrip("-").isdigit()) or str(k).lstrip("-").isdigit()}
    picked = {int(p["id"]) for p in chats.get("picked") or [] if isinstance(p, dict) and str(p.get("id", "")).lstrip("-").isdigit()}
    private = [c for c in meta if c.get("type") == "private"]
    groups = [c for c in meta if c.get("type") == "group"]
    channels = [c for c in meta if c.get("type") not in ("private", "group")]
    count = lambda c: (sizes.get(str(c.get("id"))) or {}).get("members")  # noqa: E731
    small = [g for g in groups if isinstance(count(g), int) and count(g) <= limit]
    big = [g for g in groups if g not in small]
    kept = [g for g in big if g.get("id") in keep]
    out = [g for g in big if g.get("id") not in keep]
    name = lambda c: str(c.get("visible_name") or c.get("name") or c.get("id"))  # noqa: E731
    shown = lambda c: f"{name(c)} ({count(c) if count(c) is not None else 'size unknown'})"  # noqa: E731
    scope = [
        {"id": "private", "label": "Private chats", "value": f"all {len(private):,}" if private else "all"},
        {"id": "groups", "label": f"Groups of up to {limit} people", "value": f"{len(small):,}",
         "rule": f"Groups with more than {limit} people are not backed up (your rule)."},
        {"id": "groups-out", "label": f"Groups over {limit} people, left out", "value": f"{len(out):,}",
         "items": sorted((shown(c) for c in out), key=str.casefold)[:200]},
        {"id": "groups-kept", "label": "Big groups kept anyway", "value": f"{len(kept):,}",
         "items": sorted((shown(c) for c in kept), key=str.casefold)},
        {"id": "channels", "label": "Channels you picked", "value": f"{len([c for c in channels if c.get('id') in picked]):,}",
         "items": sorted((name(c) for c in channels if c.get("id") in picked), key=str.casefold),
         "rule": "Channels are backed up only when picked (the bot's /chats)."},
    ]
    newest = ""
    msgs = home / "data" / "messages"
    try:
        for d in os.scandir(msgs):
            if not d.is_dir():
                continue
            for f in os.scandir(d.path):
                n = f.name[:10]
                if f.name.endswith(".json") and DATE_RE.match(n) and n > newest:
                    newest = n
    except OSError:
        pass
    return scope, newest


def whatsapp_home(s) -> Path:
    return Path(s.get("WHATSAPP_DATA_DIR") or ROOT / "whatsapp-importer" / "data")


def whatsapp_backup(s, cache: dict) -> dict:
    """The phone backups the last import saw (their date; whether one needs its 64-character key) and the newest message."""
    home = whatsapp_home(s)
    out: dict = {"phones": [], "newest": ""}
    logs = sorted(glob.glob(str(home / "daily-*.log")))
    if logs:
        try:
            text = Path(logs[-1]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        block = text                      # one file per day: that day's run
        dates = {m.group(1): m.group(2)[:10] for m in re.finditer(r"Backup: (\d{6,15}) \((\d{4}-\d{2}-\d{2})", block)}
        need = set()
        for m in re.finditer(r"64-(?:digit|character) backup key for: ([\d ]+)", block):
            need |= set(m.group(1).split())
        for num in sorted(set(dates) | need):
            out["phones"].append({"phone": "…" + num[-4:], "backupDate": dates.get(num, ""), "needsKey": num in need})
    path = home / "whatsapp-messages.jsonl"
    try:
        st = path.stat()
        sig = [st.st_mtime, st.st_size]
        c = cache.get("whatsapp") or {}
        if c.get("sig") == sig:
            out["newest"] = c.get("newest", "")
        else:
            newest = 0
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.search(r'"ts": (\d+)', line)
                    if m:
                        newest = max(newest, int(m.group(1)))
            out["newest"] = iso(newest)
            cache["whatsapp"] = {"sig": sig, "newest": out["newest"]}
    except OSError:
        pass
    meta = _load_json(ROOT / "data" / "whatsapp-graph" / "meta.json", {}) or {}
    limit = int(s.get("WA_GRAPH_MAX_GROUP_MEMBERS") or 25)
    groups = meta.get("groups") if isinstance(meta.get("groups"), dict) else {}
    big = sorted((f"{g.get('subject') or '?'} ({g.get('members')})" for g in groups.values()
                  if isinstance(g, dict) and isinstance(g.get("members"), int) and g["members"] > limit), key=str.casefold)
    out["scope"] = [
        {"id": "chats", "label": "Private chats and small groups", "value": "all",
         "rule": "The backup keeps every chat of the phone's backup."},
        {"id": "groups-out", "label": f"Groups over {limit} people, kept out of memory", "value": f"{len(big):,}",
         "items": big[:200], "rule": f"Groups with more than {limit} people stay out of memory (your rule)."},
    ]
    return out


def gmail_backup(s, cache: dict) -> dict:
    """The accounts, and the importer's filter (gmail-importer/gmail_backup.py keep_thread) as counts per reason from
    its drop logs (dropped.<account>.jsonl): the reasons are read from the data, never listed here."""
    accounts = []
    for item in re.split(r"[,\s]+", s.get("GMAIL_ACCOUNTS", "").strip()):
        if "=" in item:
            label, email = item.split("=", 1)
            accounts.append({"label": label, "email": email})
    gdir = Path(s.get("DATA_DIR", "")) / "gmail" if s.get("DATA_DIR") else None
    reasons: dict[str, int] = {}
    total = 0
    if gdir and gdir.is_dir():
        for f in sorted(gdir.glob("dropped.*.jsonl")):
            try:
                st = f.stat()
            except OSError:
                continue
            sig = [st.st_mtime, st.st_size]
            c = (cache.setdefault("gmail-dropped", {})).get(f.name) or {}
            if c.get("sig") != sig:
                counts: dict[str, int] = {}
                with open(f, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line).get("reason") or "other"
                        except (ValueError, AttributeError):
                            continue
                        counts[str(r)[:80]] = counts.get(str(r)[:80], 0) + 1
                c = {"sig": sig, "counts": counts}
                cache["gmail-dropped"][f.name] = c
            for r, n in c["counts"].items():
                reasons[r] = reasons.get(r, 0) + n
                total += n
    # the accounts are the backup's (backup.accounts): listed once, there
    scope = []
    scope.append({
        "id": "filter", "label": "Kept", "value": "",
        "rule": ("Mail between people is kept: threads you wrote or took part in, mail from saved contacts and "
                 "people, and dated commitments a service sent you (bookings, tickets, appointments). Bulk and "
                 "machine mail is left out of the backup and of memory: mailing lists and newsletters, promotions "
                 "and social updates, invitation and reply churn, and automated senders. Every thread left out is "
                 "logged with its reason and can be brought back.")})
    scope.append({"id": "dropped", "label": "Left out", "value": f"{total:,}",
                  "items": [f"{r}: {n:,}" for r, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))],
                  "counts": [{"reason": r, "threads": n} for r, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))]})
    return {"accounts": accounts, "scope": scope}


GRAPH_CATALOG = ROOT / "graph-tools" / "graphs_api.py"     # its LEGACY_CATALOG: each source's vault folder


def _catalog_vaults() -> dict[str, str]:
    """{vault folder: source} of the sources graph-tools' health catalog names a folder for (LEGACY_CATALOG `vault`:
    the folder each source's export writes). Read from the file, not imported: graph-tools needs libraries the host
    may not have."""
    tree = ast.parse(GRAPH_CATALOG.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "LEGACY_CATALOG" for t in node.targets):
            return {e["vault"]: e["id"] for e in ast.literal_eval(node.value) if e.get("vault")}
    raise ValueError("the sources' folders could not be found in graph-tools")


def other_folders(source: str) -> dict[str, str]:
    """{vault folder: source} of every source but `source` that has a folder in the vault: the health catalog's
    (Telegram, WhatsApp, Gmail, meetings, calendar, the timeline), every description's store at vault:<folder>, and
    the assistant's own chat (config/rules/own_chat.json vault_dirs). The notes feeder refuses these
    (graphiti-feeder/notes_folders.py). Raises when any of them cannot be read: then nothing is known to be safe."""
    import connectors_registry as cr
    import extension_gen
    import instance_settings
    out = {f: sid for f, sid in _catalog_vaults().items() if sid != source}
    for d in cr.catalogue(cr.Roots()).extensions:
        sid = extension_gen.memory_source(d) or d["id"]
        for st in d.get("stores", []) if sid != source else []:
            at = st.get("at")
            if isinstance(at, str) and at.startswith("vault:"):
                out.setdefault(at[len("vault:"):], sid)
    for f in instance_settings.rules("own_chat").get("vault_dirs") or []:
        if isinstance(f, str) and f.strip("/ "):
            out.setdefault(f.strip("/ "), "assistant")
    if source != "addons":
        out.setdefault("Add-ons", "addons")     # what his add-ons write (scripts/addons.py): never his own writing
    return out


def notes_scope(s) -> list[dict]:
    """The folders the notes feeder feeds (graphiti-feeder/notes_folders.py: the own-writing folders of
    config/rules/notes_folders.json, less any another source feeds), and the ones it refuses, with why."""
    try:
        import instance_settings
        rules = instance_settings.rules("notes_folders")
    except Exception:  # noqa: BLE001
        rules = {}
    sys.path.insert(0, str(ROOT / "graphiti-feeder"))
    import notes_folders
    try:
        others = other_folders("notes")
    except Exception:  # noqa: BLE001 - the feeder sends nothing then either; the folders are still shown
        others = {}
    fed, refused = notes_folders.select(notes_folders.own_writing(rules), others)
    out = [{"id": "folders", "label": "Folders fed into memory", "value": f"{len(fed)}", "items": fed,
            "rule": "Your diary and notes are added to memory every few hours, from these folders."}] if fed else []
    if refused:
        out.append({"id": "refused", "label": "Not fed", "value": f"{len(refused)}",
                    "items": [f"{f}: {why}" for f, why in refused],
                    "rule": "A folder another source already feeds is not fed again as your own writing."})
    return out


def location_scope(s) -> list[dict]:
    st = _load_json(ROOT / "data" / "maps-graph" / "status.json", {}) or {}
    pending = st.get("pending") or []
    last = (st.get("lastUpload") or {}).get("at", "")
    return [{"id": "uploads", "label": "Timeline exports waiting", "value": f"{len(pending)}",
             "items": [str(p.get("at", ""))[:10] for p in pending if isinstance(p, dict)]},
            {"id": "last", "label": "Last export", "value": last[:10] or "none"}]


def status(s: dict[str, str] | None = None, d: Path | None = None, now: float | None = None) -> dict:
    s = instance() if s is None else s
    d = d or sources_dir(s)
    now = time.time() if now is None else now
    cfg = settings(d)
    jobs = manifest()
    cache = _load_json(d / ".cache.json", {}) or {}
    progress = _progress(s)
    zone = schedule_zone(s)
    out = {}
    for sid, sp in spec(s).items():
        e: dict = {"settings": cfg[sid]}
        mem = sp.get("memory")
        if mem and mem.get("job"):
            job = jobs.get(mem["job"])
            e["memory"] = {"job": mem["job"], "schedule": schedule_text(job), "plan": schedule_plan(job, zone, now),
                           "last": last_run(mem["job"], job, s)}
            if mem.get("priority") and cfg[sid]["memory"]:
                other = held_back_by(sid, cfg, progress, now)
                if other:
                    e["memory"]["waitsFor"] = other
        if sp.get("connector"):
            e["connector"] = sp["connector"]            # the apps' page builds a connector's source from this
        bk = sp.get("backup")
        if bk:
            job = jobs.get(bk["job"])
            e["backup"] = {"job": bk["job"], "schedule": schedule_text(job) or bk.get("schedule", ""),
                           "plan": schedule_plan(job, zone, now),
                           "last": last_run(bk["job"], job, s)}
        if sid == "telegram":
            e["scope"], newest = telegram_scope(s)
            e.setdefault("backup", {})["newest"] = newest
        elif sid == "whatsapp":
            w = whatsapp_backup(s, cache)
            e["scope"] = w.pop("scope")
            e.setdefault("backup", {}).update(w)
        elif sid == "gmail":
            g = gmail_backup(s, cache)
            e["scope"] = g["scope"]
            e.setdefault("backup", {}).update(accounts=g["accounts"], accountSelection=True)
        elif sid == "notes":
            e["scope"] = notes_scope(s)
        elif sid == "location":
            e["scope"] = location_scope(s)
        out[sid] = e
    _save_json(d / ".cache.json", cache)
    return {"sources": out, "updated": int(now), "systemd": systemd_host()}


def write_status(s=None, d=None) -> dict:
    s = instance() if s is None else s
    d = d or sources_dir(s)
    st = status(s, d)
    _save_json(d / "status.json", st)
    return st


# ----------------------------------------------------------------------------- requests

def namespaces_of(source: str, s: dict[str, str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(prefixes, exact namespaces) a source's removal deletes."""
    mem = spec(s)[source].get("memory") or {}
    exact = tuple(mem.get("namespaces") or ())
    if mem.get("assistant"):
        try:
            import instance_settings
            exact += tuple(n for n in instance_settings.rules("own_chat").get("graph_namespaces", []) if NS_RE.match(n))
        except Exception:  # noqa: BLE001
            pass
    return tuple(mem.get("prefixes") or ()), exact


def known_namespace(ns: str) -> bool:
    """Does a namespace belong to one of the named sources (which "other" may never remove)?"""
    for sid, sp in spec().items():
        mem = sp.get("memory") or {}
        if sid == "other":
            continue
        if ns in (mem.get("namespaces") or ()) or any(ns.startswith(p) for p in mem.get("prefixes") or ()):
            return True
    return False


def check_request(r) -> str | None:
    """Why a request is refused, or None."""
    if not isinstance(r, dict) or not ID_RE.match(str(r.get("id", ""))):
        return "This request could not be read."
    sid, action = r.get("source"), r.get("action")
    sp_all = spec()
    if action == "remove" and r.get("namespaces") is not None and _Described.failed and not deleted_connector(r):
        # which namespaces the described sources hold is not known: a stray might be one of theirs
        return "Your sources could not be read just now, so nothing was removed. Try again later."
    if sid not in sp_all and deleted_connector(r) and action == "remove":
        return None                     # a deleted connector's memory: nothing left in the registry to look it up in
    if sid not in sp_all or action not in ACTIONS:
        return "This source or action is not known here."
    sp = sp_all[sid]
    if action == "backup-now" and not sp.get("backup"):
        return "This source has no backup."
    if action == "feed-now" and not (sp.get("memory") or {}).get("job"):
        return "This source goes into memory as it is written, so there is nothing to feed."
    if action == "remove":
        if not sp.get("memory"):
            return "This source is not in memory."
        if sid == "other":
            ns = r.get("namespaces")
            if not isinstance(ns, list) or not ns or len(ns) > 50 or not all(isinstance(n, str) and NS_RE.match(n) for n in ns):
                return "Choose what to remove."
            if any(known_namespace(n) for n in ns):
                return "This belongs to one of your sources: remove it from that source's own page."
    return None


def result(d: Path, r: dict, state: str, message: str, at: float | None = None, **extra) -> None:
    """A request's line in the apps (docs/API.md "Memory sources", Request). `at`: when it reached this state (default
    now). extra: `since` when its job really began (running, done), `result` {count, unit} for a finished run (count
    None: nobody said how much), `reason` why it failed, or why a feed added nothing. The request's Idempotency-Key
    (`key`, written by the server) stays in it: the app that asked knows its own run by it, and the server refuses to
    queue the same key twice."""
    key = r.get("key")
    _save_json(d / "results" / f"{r['id']}.json", {"id": r["id"], "source": r.get("source"), "action": r.get("action"),
                                                   "state": state, "message": message[:300],
                                                   "at": int(time.time() if at is None else at),
                                                   **({"key": key[:255]} if isinstance(key, str) and key else {}), **extra})


FOLLOW_MAX_S = 6 * 3600          # a job asked to run that has not begun by then: the request failed


def fed_count(source: str, s: dict[str, str]) -> tuple[int, float] | None:
    """(episodes sent so far, when the last were sent) of a source whose feeder books its sends with the memory
    import (memory_import.py settle: Telegram, WhatsApp, Gmail, the connectors); None for one that does not."""
    e = _progress(s).get(source)
    if not isinstance(e, dict):
        return (0, 0.0) if is_connector(source) or source in _mi.LEGACY_SOURCES else None
    sent = e.get("sent")
    return int(e.get("done") or 0), float(sent) if isinstance(sent, (int, float)) else 0.0


def job_log_result(job: str) -> dict | None:
    """{count, unit} of the job's newest run, from its `RESULT <n> <unit>` line (scripts/action_outcome.py; the
    feeders print it through feeder-guard.sh feed_result_start, the backups and syncs themselves), else None. A
    systemd host keeps it in the journal of the unit's last run; the scheduler in the job's log."""
    import action_outcome
    unit = unit_of(job, manifest().get(job)) if systemd_host() else None
    if unit:
        return action_outcome.read_result(journal_of_last_run(unit))
    path = Path(os.environ.get("MYBOT_STATE_DIR") or Path.home() / ".local/state/suslik") / "scheduler" / "logs" / f"{job}.log"
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 65536))
            return action_outcome.read_result(fh.read())
    except OSError:
        return None


def said_line(verb: str, res: dict) -> str:
    """A finished run's words for older apps: "Added 12 days.", "Saved 1 chat.", "Nothing new."; "" when the count
    is unknown (the apps then say only "Done")."""
    n, unit = res.get("count"), res.get("unit") or "item"
    if n is None:
        return ""
    if not n:
        return "Nothing new."
    return f"{verb} {n:,} {unit if n == 1 or unit.endswith('s') else unit + 's'}."


def journal_of_last_run(unit: str) -> str:
    """The output of a systemd unit's last run (its InvocationID), '' when it cannot be read."""
    try:
        inv = subprocess.run(["systemctl", "--user", "show", f"{unit}.service", "-p", "InvocationID", "--value"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{32}", inv):
            return ""
        return subprocess.run(["journalctl", "--user", f"_SYSTEMD_INVOCATION_ID={inv}", "-o", "cat", "--no-pager"],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _unknown(unit: str) -> tuple[str, dict, None]:
    return "", {"count": None, "unit": unit}, None    # finished without saying how much: never "nothing new"


def feed_outcome(f: dict, s: dict[str, str], d: Path) -> tuple[str, dict, str | None]:
    """What a finished feed did: (message for older apps, result {count, unit}, with count None when nobody says how
    much; reason when it added nothing for a reason other than there being nothing new). This source's own sends
    (memory-import's progress) first, as they are its alone; else the job's RESULT line, which counts the whole run."""
    before, now = f.get("before"), fed_count(f["source"], s)
    unit = unit_of_source(f["source"])
    if before is None or now is None:
        said = job_log_result(f["job"])
        if not said:
            return _unknown(unit)
        return said_line("Added", said), said, None
    done, sent = now
    if sent >= f["asked"] and done > before[0]:
        n = done - before[0]
        return f"Added {n:,} {unit if n == 1 else unit + 's'}.", {"count": n, "unit": unit}, None
    if sent >= f["asked"]:
        return _unknown(unit)        # sent during the run, but the count was redone meanwhile: the number is not known
    ok, why = allowed("memory", f["source"], d)
    if not ok:
        return f"Nothing added. {why}", {"count": 0, "unit": unit}, why
    paused = (_load_json(ROOT / "data" / "memory-import" / "status.json", {}) or {}).get("paused_reason")
    if isinstance(paused, str) and paused.strip():
        log(f"feed {f['id']}: nothing added while the memory import is paused: {paused.strip()[:200]}")
        why = "Your memory import is paused just now; it goes on by itself."
        return f"Nothing added. {why}", {"count": 0, "unit": unit}, why
    return "Nothing new.", {"count": 0, "unit": unit}, None


def follow(s: dict[str, str], d: Path, now: float | None = None) -> bool:
    """Every request whose job was started: its line follows the job itself, not the asking. Queued until the job
    runs, running (`since` it began) while it does, then done with what it did, or failed with why. A job that was
    already running when asked counts: its end is what he waits for. True when one ended."""
    now = time.time() if now is None else now
    paths = sorted(glob.glob(str(d / "following" / "*.json")))
    if not paths:
        return False
    jobs, ended_any = manifest(), False
    for path in paths:
        f = _load_json(Path(path))
        if not isinstance(f, dict) or not ID_RE.match(str(f.get("id", ""))) or not f.get("job") \
                or not isinstance(f.get("asked"), (int, float)):
            _unlink(Path(path))
            continue
        run = last_run(f["job"], jobs.get(f["job"]), s) or {}
        started, ended = run.get("started"), run.get("ended")
        if ended is None and started is None and run.get("at") and not run.get("running"):
            ended = run["at"]                 # a run known only by when it was last seen (telegram-backup's files)
        if run.get("running") or run.get("paused"):      # paused: the run is still going, waiting for its cap
            result(d, f, "running", "", at=f["at"], since=started or run.get("at"))
            continue
        if ended is not None and ended >= f["asked"] - 1 and (started is None or ended >= started):
            if run.get("ok", True):
                if f.get("kind") == "memory":
                    msg, res, why = feed_outcome(f, s, d)
                else:                 # a backup or sync: what its run said, else unknown
                    res, why = job_log_result(f["job"]) or {"count": None, "unit": "item"}, None
                    msg = said_line("Saved", res)
                result(d, f, "done", msg, at=ended, since=started, result=res, **({"reason": why} if why else {}))
            else:
                why = run.get("message") or "It did not finish."
                result(d, f, "failed", why, at=ended, since=started, reason=why)
            _unlink(Path(path))
            ended_any = True
        elif now - f["asked"] > FOLLOW_MAX_S:
            why = "It did not start. Try again."
            result(d, f, "failed", why, reason=why)
            _unlink(Path(path))
    return ended_any


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def tick(s=None, d=None) -> int:
    s = instance() if s is None else s
    d = d or sources_dir(s)
    reqs = sorted(glob.glob(str(d / "requests" / "*.json")))
    for path in reqs:
        p = Path(path)
        r = _load_json(p)
        try:
            p.unlink()
        except OSError:
            continue                    # another tick took it
        why = check_request(r)
        if why:
            if isinstance(r, dict) and ID_RE.match(str(r.get("id", ""))):
                result(d, r, "failed", why, reason=why)
            continue
        if r["action"] == "remove":
            _save_json(d / "running" / f"{r['id']}.json", r)
            result(d, r, "running", "waiting for the feeder to finish")
            start_detached(["remove", r["id"]], f"suslik-source-remove-{r['id'][:12]}")
            continue
        sp = spec(s)[r["source"]]
        job = (sp["backup"] if r["action"] == "backup-now" else sp["memory"])["job"]
        kind = "backup" if r["action"] == "backup-now" else "memory"
        ok, why = allowed(kind, r["source"], d)
        if not ok:
            result(d, r, "failed", why, reason=why)
            continue
        asked = time.time()
        before = fed_count(r["source"], s) if kind == "memory" else None
        ok, msg = run_now(job, s)
        if not ok:
            log(f"{r['action']} {r['id']}: {job} did not start: {msg}")
            why = "Your server could not start it. Try again."
            result(d, r, "failed", why, reason=why)
            continue
        # asked, not done: the line follows the job from here (follow)
        _save_json(d / "following" / f"{r['id']}.json", {**r, "job": job, "kind": kind, "asked": asked,
                                                         "before": list(before) if before else None})
        result(d, r, "queued", "", at=r.get("at") or asked)
    finished = follow(s, d)
    st = _load_json(d / "status.json", {}) or {}
    recount_changed_since(st, settings(d))
    newest_setting = max((os.path.getmtime(f) for f in [d / "settings.json"] if f.exists()), default=0)
    if reqs or finished or time.time() - (st.get("updated") or 0) > STATUS_MAX_AGE_S or newest_setting > (st.get("updated") or 0):
        write_status(s, d)
    # results older than a week go
    for f in glob.glob(str(d / "results" / "*.json")):
        try:
            if time.time() - os.path.getmtime(f) > 7 * 86400:
                os.unlink(f)
        except OSError:
            pass
    return 0


def recount_changed_since(st: dict, cfg: dict[str, dict]) -> None:
    """A start date the owner changed since the last status: the memory import counts that source again at its next
    run (scripts/memory-import.sh recounts a source whose count is gone), so its backlog matches the new date."""
    before = st.get("sources") if isinstance(st.get("sources"), dict) else {}
    changed = [sid for sid, c in cfg.items() if (spec().get(sid, {}).get("memory") or {}).get("since")
               and isinstance(before.get(sid), dict) and (before[sid].get("settings") or {}).get("since") != c["since"]]
    if not changed:
        return
    try:
        import memory_import as mi
        d = Path(os.environ.get("MEMORY_IMPORT_DIR") or mi.DIR)
        with mi._locked(d):
            p = mi._load_json(d / "progress.json")
            for sid in changed:
                if isinstance(p.get(sid), dict):
                    p[sid]["counted"] = None
            mi._save_json(d / "progress.json", p)
    except Exception:  # noqa: BLE001 - the next daily recount fixes it anyway
        pass


def start_detached(args: list[str], unit: str) -> None:
    cmd = [sys.executable, str(Path(__file__).resolve()), *args]
    if systemd_host():
        subprocess.run(["systemd-run", "--user", "--collect", f"--unit={unit}", f"--working-directory={ROOT}", *cmd],
                       capture_output=True, timeout=30)
    else:
        subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


# ----------------------------------------------------------------------------- removal

def project(s) -> str:
    env = ROOT / ".env"
    name = ""
    try:
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("COMPOSE_PROJECT_NAME="):
                name = line.split("=", 1)[1].strip()
    except OSError:
        pass
    return name or s.get("COMPOSE_PROJECT_NAME") or ROOT.name


def cypher(s, query: str, timeout: int = 900) -> str:
    """One query on the graph through mgconsole in its container (credentials stay inside it)."""
    r = subprocess.run(["docker", "exec", f"{project(s)}-memgraph-1", "sh", "-c",
                        'printf "%s;\\n" "$0" | mgconsole --username "$MEMGRAPH_USER" --password "$MEMGRAPH_PASSWORD" '
                        '--output-format=csv', query], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300] or f"mgconsole exited {r.returncode}")
    return r.stdout


def where(prefixes, exact) -> str:
    """The Cypher condition on n.group_id (every value checked by NS_RE before it is written here)."""
    parts = [f"n.group_id STARTS WITH '{p}'" for p in prefixes if NS_RE.match(p)]
    ok = [e for e in exact if NS_RE.match(e)]
    if ok:
        parts.append("n.group_id IN [" + ", ".join(f"'{e}'" for e in ok) + "]")
    if not parts:
        raise ValueError("nothing to remove")
    return "(" + " OR ".join(parts) + ")"


def delete_namespaces(s, prefixes, exact, batch: int = 5000, log=lambda m: None) -> int:
    """Delete every node of these namespaces (graphiti keeps each namespace's entities and facts to itself), in
    batches; returns how many episodes went."""
    cond = where(prefixes, exact)
    episodes = 0
    for label in ("Episodic", "Entity", "Community", "Saga"):
        while True:
            out = cypher(s, f"MATCH (n:{label}) WHERE {cond} WITH n LIMIT {batch} DETACH DELETE n RETURN count(*) AS c")
            nums = [int(x) for x in re.findall(r'"?(\d+)"?\s*$', out.strip(), flags=re.M)]
            n = nums[-1] if nums else 0
            if label == "Episodic":
                episodes += n
            log(f"{label}: {n} removed")
            if n < batch:
                break
    return episodes


def move_state_aside(s, patterns) -> list[str]:
    """Rename the source's watermark files in the feeder state volume, so turning it back on feeds everything again
    from the backup. Fixed command, names checked."""
    names = [p for p in patterns if re.fullmatch(r"[A-Za-z0-9_.*-]{1,80}", p)]
    if not names:
        return []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    script = ('cd /s && for p in "$@"; do for f in $p; do [ -f "$f" ] && mv "$f" "$f.removed-' + stamp
              + '" && echo "$f"; done; done; true')
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{project(s)}_graphiti_feeder_state:/s", "alpine:3",
                        "sh", "-c", script, "sh", *names], capture_output=True, text=True, timeout=300)
    return [x for x in r.stdout.split() if x]


def remove(rid: str, s=None, d=None) -> int:
    s = instance() if s is None else s
    d = d or sources_dir(s)
    r = _load_json(d / "running" / f"{rid}.json")
    if check_request(r) or r.get("action") != "remove":
        return 2
    sid = r["source"]
    gone = deleted_connector(r) if sid not in spec(s) else None
    mem = gone or spec(s)[sid]["memory"]
    try:
        if gone:
            set_memory_off(d, sid, str(r.get("by") or "app"))
            prefixes, exact = (), gone["namespaces"]
        elif sid != "other":
            set_memory_off(d, sid, str(r.get("by") or "app"))
            prefixes, exact = namespaces_of(sid, s)
        else:
            prefixes, exact = (), tuple(r["namespaces"])
        lock = mem.get("lock")
        if lock:
            result(d, r, "running", "Waiting for its current run to finish.")
            with _locked(ROOT / lock, wait=REMOVE_LOCK_WAIT_S):
                result(d, r, "running", "Removing.")
                n = delete_namespaces(s, prefixes, exact)
                moved = move_state_aside(s, mem.get("state") or ())
        else:
            result(d, r, "running", "Removing.")
            n = delete_namespaces(s, prefixes, exact)
            moved = move_state_aside(s, mem.get("state") or ()) if sid != "other" else []
        if moved:
            log(f"remove {rid}: {len(moved)} feeder state file(s) moved aside")
        unit = unit_of_source(sid)
        said = f"{n:,} {unit if n == 1 else unit + 's'} removed from memory" + (
            "; the backup is kept, so turning memory back on feeds it again." if sid != "other" and not gone else ".")
        result(d, r, "done", said, result={"count": n, "unit": unit})
    except TimeoutError:
        why = "It is still running after 3 hours; try again later."
        result(d, r, "failed", why, reason=why)
    except Exception as e:  # noqa: BLE001
        log(f"remove {rid}: {e}")
        why = "Memory could not be changed just now; nothing was removed. Try again later."
        result(d, r, "failed", why, reason=why)
    finally:
        try:
            (d / "running" / f"{rid}.json").unlink()
        except OSError:
            pass
        write_status(s, d)
    return 0


# ----------------------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] == "allowed" and argv[1] in ("memory", "backup"):
        ok, why = allowed(argv[1], argv[2])
        if why:
            print(f"{argv[2]}: {why}")   # a job log line: which source, then the words the apps show
        return 0 if ok else 1
    if len(argv) == 2 and argv[0] == "since":
        c = settings().get(argv[1])
        if c and c["since"]:
            print(c["since"])
        return 0
    if argv[:1] == ["tick"]:
        return tick()
    if argv[:1] == ["status"]:
        st = write_status() if "--write" in argv else status()
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return 0
    if len(argv) == 2 and argv[0] == "remove":
        return remove(argv[1])
    if len(argv) == 2 and argv[0] == "other-folders":
        print(json.dumps(other_folders(argv[1]), ensure_ascii=False, sort_keys=True))
        return 0
    print(__doc__.split("\n\n")[-2], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
