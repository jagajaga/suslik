#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The memory import: the graph feeders reading the owner's whole history (Telegram, WhatsApp, mail) into the
graph with the AI the owner chose, under the cap the owner chose at setup (contract §1 MEMORY_IMPORT_CAP).

The cap (config/instance.env):
    MEMORY_IMPORT_CAP=5/day | 40/month    whole US dollars per local day or per calendar month (UTC, the month the
                                          gateway's spend watch counts); API-key providers
    MEMORY_IMPORT_CAP=20%                 the import's share of a Claude subscription's weekly limit; the installer
                                          turns it into SUBSCRIPTION_FEEDER_SHARE_7D (graphiti-feeder/subscription_cap.py
                                          enforces it, as on the first host)
    empty                                 no cap of its own: an API key falls back to DEFAULT_CAP, a subscription to 20%
With AI_MONTHLY_LIMIT_USD set, the import never takes more of a month than MONTHLY_SHARE of that limit less what the
assistant already spent this month (the gateway's spend watch, read from its database), so the assistant keeps
answering.

Every feeder wrapper takes its pass's budget here first and settles it after (a shared ledger under a lock, like
scripts/feeder_budget.py, over every window that applies at once):

    memory_import.py reserve --source telegram --want-episodes 60     prints the episodes granted (0 = capped)
    memory_import.py settle  --source telegram --reserved 60 --episodes 17
    memory_import.py backlog --source telegram --episodes 12000 --in-graph 30000
                                                                       what a dry run counted: still to send, and
                                                                       already in the graph (the bar's "done")
    memory_import.py status [--write]                                  the JSON GET /api/v1/memory-import serves
    memory_import.py next --source telegram --sent 17                  after a feeder's round: whether its next round
                                                                       starts now ("continue"), when the cap allows
                                                                       ("wait <unix> <why>") or not at all ("idle <why>")
    memory_import.py live                                              its `live` part again (every minute): what
                                                                       the feeders send right now, and how fast
    memory_import.py connectors                                        "<id> <source>" of every connector whose memory
                                                                       is on (connectors-incremental.sh's loop)
    memory_import.py feeder ID                                         "<source> <lock>" of the extension's feeder run
                                                                       (scripts/extension-feed.sh); exit 1: it has none

The connectors (scripts/connectors_registry.py) are sources of the import too: each one whose memory the owner
turned on is listed from the registry file MYBOT_STATE_DIR/connectors/registry.json, as the source its description
names (`cx-<id>`, or its own id for a source that was there before the framework), fed by the connectors-feed job. Nothing from a connector is counted before its memory is on.

On a subscription, or with no feeder module on, `reserve` grants what was asked (the subscription cap stops the
feeders by itself). Files: data/memory-import/{ledger,progress,status}.json. Stdlib only: the wrappers run it on
the host or in the scheduler's container.
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "data" / "memory-import"
SUBCAP_STATE = ROOT / "data" / "graph-subcap" / "state.json"

CAP_RE = re.compile(r"^(?:([1-9][0-9]{0,5})/(day|month)|([1-9][0-9]?)%)$")
DEFAULT_CAP = {"usd": 5, "period": "day"}
DEFAULT_SHARE = 0.20
MONTHLY_SHARE = 0.8              # of AI_MONTHLY_LIMIT_USD at most, less the assistant's own spend
MIN_GRANT_USD = 0.02
# What one episode (a chat's day, a mail correspondent's thread) costs to extract, by the graph's model: graphiti
# makes about 7 model calls per episode (measured on the first host). DeepSeek's 0.02 is measured
# (whatsapp_feeder.py); the others are estimates from its token counts at each provider's list price.
# FEEDER_COST_PER_EPISODE overrides.
COST_PER_EPISODE = {"deepseek-v4-flash": 0.02, "gpt-4o-mini": 0.01, "claude-haiku-5-5": 0.05}
DEFAULT_COST_PER_EPISODE = 0.02
# How many episodes the feeders get through in a day when nothing caps them (3 lanes at 1-2 a minute, for the
# hours a daily run lasts). FEEDER_EPISODES_PER_DAY overrides.
EPISODES_PER_DAY = 2000
# A subscription's rate (episodes per week) is measured, never assumed: plans differ by 20x. The import's own share
# of the week must have moved this much (two of its 0.01 steps), and 20 episodes been sent, before it says a time.
MIN_MEASURED_SHARE = 0.02
# The sources not yet described (shrink-only: a source that moves into its description leaves here), with the module
# that turns each on and its job (config/jobs.toml). The described ones come from registry.json (sources_from).
LEGACY_SOURCES = {"telegram": ("telegram", "telegram-incremental"), "whatsapp": ("whatsapp", "whatsapp-graph"),
                  "gmail": ("gmail", "gmail-incremental")}
# The connectors' memory feed: one job for all of them (connectors-incremental.sh, one scripts/extension-feed.sh per
# connector), under the suslik module, holding one lock (relative to the checkout).
CONNECTOR_MODULE, CONNECTOR_JOB, CONNECTOR_LOCK = "suslik", "connectors-feed", ".connectors-incremental.lock"
# Stalled: work is left, nothing pauses the import, and no source sent an episode for this long. Said as such
# ("stalled since <date>"), never as time left: 2026-11-26 to 12-02 nothing went in while the apps said "about 2
# days left".
STALL_S = 86400
# What the feeders send right now, read from their running passes' output: the Telegram and WhatsApp lanes write it
# under LIVE_DIR (feeder-incremental.sh, whatsapp-graph-incremental.sh), the Gmail shards to DATA_DIR/gmail. Only
# counts and dates leave these files: an episode line ("  · <chat> · <day>") names a person.
LIVE_DIR = DIR / "live"
LIVE_ACTIVE_S = 15 * 60          # output written this recently: the pass is running
LIVE_KEEP_S = 2 * 86400          # files older than this are not read at all
EPISODE_LINE = re.compile(rb"^\s+\xc2\xb7 (?:.*(\d{4}-\d{2}-\d{2}))?")
REGISTRY_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
REGISTRY_NAMESPACE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


# ----------------------------------------------------------------------------- settings

def settings(env=None) -> dict[str, str]:
    """config/instance.env, the environment winning (config/instance_settings.py's rule)."""
    sys.path.insert(0, str(ROOT / "config"))
    import instance_settings
    out = dict(instance_settings.load())
    for k, v in (os.environ if env is None else env).items():
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", k):
            out[k] = v
    return out


def parse_cap(text: str) -> dict | None:
    """'5/day' -> {'usd': 5, 'period': 'day'}; '20%' -> {'share': 0.2}; anything else -> None."""
    m = CAP_RE.match((text or "").strip())
    if not m:
        return None
    if m.group(3):
        return {"share": int(m.group(3)) / 100}
    return {"usd": int(m.group(1)), "period": m.group(2)}


def subscription(s: dict[str, str]) -> bool:
    return s.get("GRAPH_LLM_PROVIDER", "") == "claude-subscription" or s.get("GLOBAL_AI_MODE") == "codex"


# The cap the owner sets in the apps (Memory ▸ Your cap), written by the Suslik server; it wins over the setup's
# MEMORY_IMPORT_CAP and is read at every pass. Next to the subscription cap's state, which reads it too.
OWNER_CAP = ROOT / "data" / "graph-subcap" / "owner-cap.json"


def owner_cap(path: Path | None = None) -> dict | None:
    p = Path(os.environ.get("MEMORY_IMPORT_OWNER_CAP") or path or OWNER_CAP)
    try:
        return parse_cap(str(json.loads(p.read_text(encoding="utf-8")).get("cap") or ""))
    except (OSError, ValueError, AttributeError):
        return None


def cap_of(s: dict[str, str]) -> dict:
    """The cap in force: the owner's (the app's, else the setup's), else the default for the kind of AI."""
    cap = owner_cap() or parse_cap(s.get("MEMORY_IMPORT_CAP", ""))
    if subscription(s):
        share = cap["share"] if cap and "share" in cap else _float(s.get("SUBSCRIPTION_FEEDER_SHARE_7D"), DEFAULT_SHARE)
        return {"share": round(share, 4)}
    return cap if cap and "usd" in cap else dict(DEFAULT_CAP)


def per_episode(s: dict[str, str]) -> float:
    given = _float(s.get("FEEDER_COST_PER_EPISODE"), 0.0)
    if given > 0:
        return given
    return COST_PER_EPISODE.get(s.get("GRAPH_LLM_MODEL", ""), DEFAULT_COST_PER_EPISODE)


def registry_path(s: dict[str, str] | None = None) -> Path:
    """The connectors' registry file: CONNECTORS_REGISTRY, else under MYBOT_STATE_DIR, else the installed stack's
    DATA_DIR home, else the first host's ~/.local/state/suslik."""
    given = os.environ.get("CONNECTORS_REGISTRY")
    if given:
        return Path(given)
    state = os.environ.get("MYBOT_STATE_DIR")
    if not state and s and s.get("DATA_DIR"):
        state = str(Path(s["DATA_DIR"]) / "home" / ".local" / "state" / "suslik")
    return Path(state or Path.home() / ".local" / "state" / "suslik") / "connectors" / "registry.json"


def registry_doc(s: dict[str, str] | None = None):
    """registry.json as it is (v2 {v, extensions, connectors, ...} or the bare v1 list); None when there is none."""
    try:
        return json.loads(registry_path(s).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def connector_registry(s: dict[str, str] | None = None, doc=None) -> list[dict]:
    """Every connector the registry lists, each checked: {id, title, memory_on, namespace, source}. The file is
    written by another service, so a malformed entry is left out rather than trusted; a missing file is none. The
    file is v2 ({v, extensions, connectors}: these are its `connectors`) or, from an older connector service, the
    bare v1 list. `source` is the one the entry names (its description's memory.source) when that is the connector's
    own id or cx-<id>; anything else is cx-<id>, so an entry can never claim another source's memory."""
    raw = registry_doc(s) if doc is None else doc
    if isinstance(raw, dict):
        raw = raw.get("connectors")
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict):
            continue
        cid, ns, title = e.get("id"), e.get("namespace"), e.get("title")
        if not (isinstance(cid, str) and len(cid) <= 40 and REGISTRY_ID.match(cid)
                and isinstance(ns, str) and REGISTRY_NAMESPACE.match(ns)
                and isinstance(title, str) and title.strip()):
            continue
        named = e.get("source")
        out.append({"id": cid, "title": title.strip()[:80], "memory_on": e.get("memory_on") is True, "namespace": ns,
                    "source": named if named in (cid, f"cx-{cid}") else f"cx-{cid}"})
    return out


def sources_from(doc) -> dict[str, tuple[str, str]]:
    """{source: (module, job)} of the sources registry.json describes: each connector's, fed by the connectors' job
    under its module. (An extension with a feeder run of its own joins here when one is described.)"""
    return {e["source"]: (CONNECTOR_MODULE, CONNECTOR_JOB) for e in connector_registry(doc=doc if doc is not None else [])}


def all_sources(doc) -> dict[str, tuple[str, str]]:
    """{source: (module, job)}: LEGACY_SOURCES, then the ones registry.json describes (sources_from); a legacy
    source keeps its module and job whatever the registry says (it is listed in LEGACY_SOURCES' place)."""
    described = sources_from(doc)
    return {**LEGACY_SOURCES, **{k: v for k, v in described.items() if k not in LEGACY_SOURCES}}


def sources_on(s: dict[str, str]) -> list[str]:
    """The sources whose import is on: their module is on and, for a connector's, the owner turned its memory on."""
    modules = {m.strip() for m in s.get("MODULES", "").split(",") if m.strip()}
    doc = registry_doc(s)
    memory_on = {e["source"] for e in connector_registry(doc=doc if doc is not None else []) if e["memory_on"]}
    return [src for src, (module, _) in all_sources(doc).items()
            if module in modules and (src in LEGACY_SOURCES or src in memory_on)]


def job_of(source: str, s: dict[str, str] | None = None) -> str | None:
    """The job that feeds a source (all_sources); one the registry no longer lists (a deleted connector, whose
    ledger rows remain) is fed by connectors-feed."""
    return all_sources(registry_doc(s)).get(source, (CONNECTOR_MODULE, CONNECTOR_JOB))[1]


def _float(v, default: float) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# ----------------------------------------------------------------------------- windows and the ledger

def windows(s: dict[str, str], now: float, assistant_usd: float = 0.0) -> list[tuple[str, float, str]]:
    """[(window id, USD cap, why)] the next pass must fit in: the owner's cap ('cap') and, with a monthly limit,
    what of it the import may take ('monthly-limit'). Days are local, months UTC. Empty on a subscription."""
    if subscription(s):
        return []
    cap = cap_of(s)
    local, utc = dt.datetime.fromtimestamp(now), dt.datetime.fromtimestamp(now, dt.timezone.utc)
    out = []
    if cap["period"] == "day":
        out.append((f"day:{local:%Y-%m-%d}", float(cap["usd"]), "cap"))
    else:
        out.append((f"month:{utc:%Y-%m}", float(cap["usd"]), "cap"))
    limit = _float(s.get("AI_MONTHLY_LIMIT_USD"), 0.0)
    if limit > 0:
        out.append((f"month:{utc:%Y-%m}", max(0.0, round(MONTHLY_SHARE * limit - assistant_usd, 4)), "monthly-limit"))
    return out


def window_end(window: str) -> float:
    """When a window ends (unix seconds): local midnight for a day, the 1st of the next month (UTC) for a month."""
    kind, _, ident = window.partition(":")
    if kind == "day":
        d = dt.datetime.strptime(ident, "%Y-%m-%d") + dt.timedelta(days=1)
        return d.timestamp()
    y, m = (int(x) for x in ident.split("-"))
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return dt.datetime(y, m, 1, tzinfo=dt.timezone.utc).timestamp()


def _load_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path: Path, d: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _locked(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def _ledger_windows(ledger: dict, keep: set[str]) -> dict:
    """The ledger's windows still in use (a new day starts from zero; old ones are dropped)."""
    w = ledger.get("windows") if isinstance(ledger.get("windows"), dict) else {}
    return {k: {"spent": _float(v.get("spent"), 0.0), "reserved": max(0.0, _float(v.get("reserved"), 0.0))}
            for k, v in w.items() if k in keep and isinstance(v, dict)}


def reserve(d: Path, wins: list[tuple[str, float, str]], want_usd: float) -> tuple[float, str | None]:
    """Grant up to want_usd of what every window leaves; (0, why) when one is used up. Spent + reserved never
    passes any window's cap, whatever the feeders do at once."""
    if not wins:
        return want_usd, None
    with _locked(d):
        ledger = _load_json(d / "ledger.json")
        ws = _ledger_windows(ledger, {w for w, _, _ in wins})
        grant, why = want_usd, None
        for w, cap, reason in wins:
            e = ws.get(w, {"spent": 0.0, "reserved": 0.0})
            left = round(cap - e["spent"] - e["reserved"], 4)
            if left < grant:
                grant, why = left, reason
        grant = round(grant, 4)
        if grant < MIN_GRANT_USD:
            return 0.0, why
        for w, _, _ in wins:
            e = ws.setdefault(w, {"spent": 0.0, "reserved": 0.0})
            e["reserved"] = round(e["reserved"] + grant, 4)
        _save_json(d / "ledger.json", {"windows": ws})
        return grant, None


def settle(d: Path, wins: list[tuple[str, float, str]], reserved_usd: float, spent_usd: float | None) -> None:
    """Release a reservation and book what the pass spent (None: unknown, the whole reservation counts)."""
    if not wins:
        return
    with _locked(d):
        ledger = _load_json(d / "ledger.json")
        ws = _ledger_windows(ledger, {w for w, _, _ in wins})
        for w, _, _ in wins:
            e = ws.setdefault(w, {"spent": 0.0, "reserved": 0.0})
            e["reserved"] = round(max(0.0, e["reserved"] - reserved_usd), 4)
            e["spent"] = round(e["spent"] + (reserved_usd if spent_usd is None else spent_usd), 4)
        _save_json(d / "ledger.json", {"windows": ws})


def spent_in(d: Path, window: str) -> float:
    e = (_load_json(d / "ledger.json").get("windows") or {}).get(window) or {}
    return _float(e.get("spent"), 0.0) if isinstance(e, dict) else 0.0


def assistant_month_usd(s: dict[str, str], now: float) -> float:
    """What the assistant spent this month (UTC), as the gateway's spend watch counted it; 0 when unknown."""
    db = Path(s.get("DATA_DIR", "")) / "suslik" / "data" / "suslik.sqlite"
    if not s.get("DATA_DIR") or not db.exists():
        return 0.0
    month = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m")
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT value FROM spend_state WHERE key = ?", (f"usd:{month}",)).fetchone()
        finally:
            con.close()
        return _float(row[0], 0.0) if row else 0.0
    except sqlite3.Error:
        return 0.0


# ----------------------------------------------------------------------------- progress

def record(d: Path, source: str, *, done: int = 0, left: int | None = None, in_graph: int | None = None,
           now: float | None = None) -> dict:
    """Add episodes sent, or set what a dry run counted: `left` to send and `in_graph`, what the feeder's own
    watermarks say is in the graph already (the whole history, not only this import's sends). A count sets both,
    so total = done + left is the source's whole history; sends between counts move `left` into `done`. A count
    without `in_graph` (a feeder that does not report it) keeps `done`."""
    now = time.time() if now is None else now
    with _locked(d):
        p = _load_json(d / "progress.json")
        e = p.get(source) if isinstance(p.get(source), dict) else {}
        e = {"done": int(e.get("done", 0)), "left": e.get("left"), "counted": e.get("counted"), "sent": e.get("sent"),
             "in_graph": bool(e.get("in_graph"))}
        if done:
            e["done"] += done
            e["sent"] = now
            if isinstance(e["left"], int):
                e["left"] = max(0, e["left"] - done)
        if left is not None:
            e["left"], e["counted"] = max(0, int(left)), now
        if in_graph is not None:
            e["done"], e["in_graph"] = max(0, int(in_graph)), True
        p[source] = e
        _save_json(d / "progress.json", p)
        return e


def next_run(s: dict[str, str], after: float) -> float:
    """The first time an import job of a source that is on runs at or after `after` (local wall clock); `after`
    itself when none is scheduled or the jobs manifest cannot be read."""
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import jobs
        manifest = jobs.known()           # the manifest's and the generated ones
    except Exception:                    # noqa: BLE001 - an estimate only
        return after
    names = [job_of(src, s) for src in sources_on(s)]
    cals = [c for n in names if n in manifest for c in manifest[n].calendars]
    if not cals:
        return after
    t = dt.datetime.fromtimestamp(math.ceil(after / 60) * 60)
    for _ in range(8 * 24 * 60):
        if any(c.matches(t) for c in cals):
            return t.timestamp()
        t += dt.timedelta(minutes=1)
    return after


# Nonstop while there is backlog (the owner: "why next run at 16? can't we run nonstop?"). After each
# round a feeder asks next_pass(): the next round starts right away while its source has work left and the cap allows;
# it waits (holding its own lock, so no second run starts) until the cap or a 429 lets it go on; it ends when the
# source is caught up, or the round sent nothing (its fixed times look for new data then). loop.json says which
# sources are going on, for the status's "continuous".
LOOP_FRESH_S = 3 * 3600          # a "continue" this old without a pass sending is a loop that died


def next_pass(s: dict[str, str], d: Path, source: str, now: float, sent: int | None = None,
              subcap: dict | None = None, assistant_usd: float = 0.0, held: str | None = None) -> dict:
    """{"action": "continue" | "wait" | "idle", "until": unix | None, "why": str} for a feeder that just ended a
    round of `source` having sent `sent` episodes (None: unknown). held: why the owner's settings hold the source
    (scripts/sources.py allowed), None when they let it go on."""
    def out(action, why, until=None):
        return {"action": action, "until": int(until) if until else None, "why": why}

    if source not in sources_on(s):
        return out("idle", f"{source} is not on")
    if held:
        return out("idle", held)
    if s.get("GRAPH_STATE", "on").startswith("off"):
        return out("idle", "the graph is off")
    e = _load_json(d / "progress.json").get(source)
    left = e.get("left") if isinstance(e, dict) else None
    if isinstance(left, int) and left <= 0:
        return out("idle", "caught up")
    if subscription(s):
        st = subcap or {}
        sys.path.insert(0, str(ROOT / "graphiti-feeder"))
        import subscription_cap
        cfg = subscription_cap.Config({"SUBSCRIPTION_FEEDER_SHARE_7D": str(cap_of(s)["share"]),
                                       "SUBSCRIPTION_HARD_STOP": s.get("SUBSCRIPTION_HARD_STOP", ""),
                                       "SUBSCRIPTION_CAP_STATE": str(Path(os.environ.get("SUBSCRIPTION_CAP_STATE")
                                                                          or SUBCAP_STATE))})
        p = subscription_cap.pause_of(st, cfg, now) if st else None
        if p:
            return out("wait", p[0], p[1] or now + cfg.backoff_429)
    else:
        for w, c, why in windows(s, now, assistant_usd):
            if c - spent_in(d, w) < MIN_GRANT_USD:
                return out("wait", "your monthly AI limit is reached" if why == "monthly-limit"
                           else "your import cap is reached", window_end(w))
    if sent == 0:                        # checked after the cap: a round the cap stopped at once waits for it
        return out("idle", "the last round sent nothing; the next scheduled run looks for more")
    return out("continue", "work left and the cap allows")


def record_loop(d: Path, source: str, decision: dict, now: float) -> None:
    """Keep what a feeder's loop decided (loop.json), so the status can say "continuous" truthfully."""
    with _locked(d):
        loops = _load_json(d / "loop.json")
        if decision["action"] == "idle":
            loops.pop(source, None)
        else:
            loops[source] = {"action": decision["action"], "until": decision["until"], "at": int(now)}
        _save_json(d / "loop.json", loops)


def loops_now(d: Path, on: list[str], now: float, live_now: dict | None) -> tuple[bool, float | None]:
    """(continuous, wake): whether a source's loop goes on right now, and else the earliest time a waiting loop
    starts again (None: no loop waits). Old entries of a loop that died count for nothing."""
    sending = {e.get("source") for e in (live_now or {}).get("sending") or [] if isinstance(e, dict)}
    loops, going, wake = _load_json(d / "loop.json"), False, None
    for src in on:
        e = loops.get(src)
        if not isinstance(e, dict):
            continue
        at, until = _float(e.get("at"), 0.0), _float(e.get("until"), 0.0)
        if e.get("action") == "continue" and (now - at <= LOOP_FRESH_S or src in sending):
            going = True
        elif e.get("action") == "wait" and now < until + 600:
            wake = until if wake is None else min(wake, until)
    return going, wake


def subscription_rate(st: dict) -> float | None:
    """Episodes a whole week of the subscription holds, measured from this window's import; None before enough."""
    share, eps = _float(st.get("share"), 0.0), int(st.get("episodes") or 0)
    if share < MIN_MEASURED_SHARE or eps < 20:
        return None
    return eps / share


def live_files(s: dict[str, str], d: Path) -> list[tuple[str, Path]]:
    """(source, output file) of the feeders' passes: the lanes' under d/live/<source>.<run>/, the Gmail shards' logs."""
    out = [(f.parent.name.split(".", 1)[0], f) for f in (d / "live").glob("*.*/*.out")]
    if s.get("DATA_DIR"):
        out += [("gmail", f) for f in (Path(s["DATA_DIR"]) / "gmail").glob("feed-shard-*.log")]
    return out


# Telegram and WhatsApp report completed batches. Gmail only confirms writes at the end of a shard.
BATCH_WRITES = re.compile(rb"^  .+\): ingested (\d{1,12})(?: of \d+|(?:, skipped \d+)? \(watermark -> )")
FINAL_WRITES = re.compile(rb"^(?:done: (\d{1,12}) episode\(s\)|aborted: stopped after (\d{1,12})) ingested\b")


def _episodes_in(path: Path) -> tuple[int, str | None, bool]:
    """Only feeder acknowledgements count. The bullet before sink.add indicates work in flight."""
    n, day, active = 0, None, False
    try:
        with open(path, "rb") as f:
            for line in f:
                if not line.endswith(b"\n"):
                    break
                if m := EPISODE_LINE.match(line):
                    active = True
                    day = m.group(1).decode() if m.group(1) else day
                elif m := FINAL_WRITES.match(line):
                    return int(m.group(1) or m.group(2)), day, False   # includes earlier batches
                elif m := BATCH_WRITES.match(line):
                    n += int(m.group(1))
                    active = False
                elif line.lstrip().startswith((b"! ", b"~ paused at ", b"fastpath skip ", b"gmail-feeder:",
                                               b"done:", b"abort:", b"Traceback ", b"Error response from daemon:")):
                    active = False
    except OSError:
        return 0, None, False
    return n, day, active


def live(s: dict[str, str], d: Path, now: float) -> dict:
    """What the feeders send right now (per source: passes running, episodes this pass, the day it is on), when the
    last episode went in, and episodes per hour over the last hour and day. Each call tallies what the passes'
    output grew by since the last (live.json); the first call only takes the baseline."""
    with _locked(d):
        prev = _load_json(d / "live.json")
        if prev.get("version") != 2:  # earlier live files counted attempts, including failed writes
            prev = {}
        seen = prev.get("files") if isinstance(prev.get("files"), dict) else {}
        sends = [e for e in prev.get("sends") or []
                 if isinstance(e, list) and len(e) == 3 and 0 <= now - _float(e[0], -1e18) <= 86400]
        first = "at" not in prev
        files, sending, last_at = {}, {}, None
        for src, f in live_files(s, d):
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if now - mtime > LIVE_KEEP_S:
                continue
            old = seen.get(str(f)) if isinstance(seen.get(str(f)), dict) else None
            if old and _float(old.get("mtime"), 0.0) == mtime:
                n, day, active = int(old.get("n") or 0), old.get("day"), old.get("active")
            else:
                n, day, active = _episodes_in(f)
            was = int(old.get("n") or 0) if old else 0
            grew = n - was if n >= was else n            # a shard's log started over for the next run
            if grew > 0 and not first:
                sends.append([now, src, grew])
            written = mtime if grew else (old or {}).get("written")
            files[str(f)] = {"mtime": mtime, "n": n, "day": day, "active": active, "written": written}
            if written:
                last_at = max(last_at or 0.0, written)
            if active and now - mtime <= LIVE_ACTIVE_S:
                e = sending.setdefault(src, {"source": src, "passes": 0, "episodes": 0, "day": None, "_t": 0.0})
                e["passes"] += 1
                e["episodes"] += n
                if day and mtime >= e["_t"]:
                    e["day"], e["_t"] = day, mtime
        for run in (d / "live").glob("*.*"):       # a run killed before it cleaned up (its passes are long over)
            try:
                newest = max([run.stat().st_mtime] + [f.stat().st_mtime for f in run.iterdir()])
                if run.is_dir() and now - newest > LIVE_KEEP_S:
                    shutil.rmtree(run, ignore_errors=True)
            except OSError:
                pass
        hour = sum(int(n) for t, _, n in sends if now - _float(t, 0.0) <= 3600)
        day_total = sum(int(n) for _, _, n in sends)
        view = {
            "sending": [{k: v for k, v in e.items() if k != "_t"} for _, e in sorted(sending.items())],
            "last_episode_at": int(last_at) if last_at else None,
            "per_hour": {"last_hour": hour, "last_day": round(day_total / 24, 1)},
            "updated": int(now),
        }
        _save_json(d / "live.json", {"version": 2, "at": now, "files": files, "sends": sends, "view": view})
        return view


def live_view(d: Path, now: float) -> dict | None:
    """The live part as the last `live` call left it; None when it is older than a few minutes (not running)."""
    snapshot = _load_json(d / "live.json")
    v = snapshot.get("view") if snapshot.get("version") == 2 else None
    return v if isinstance(v, dict) and now - _float(v.get("updated"), 0.0) <= 300 else None


def status(s: dict[str, str], d: Path, now: float, subcap: dict | None = None, assistant_usd: float = 0.0,
           live_now: dict | None = None) -> dict:
    """What GET /api/v1/memory-import answers (suslik/docs/API.md). live_now: live()'s view (None: not known)."""
    on = sources_on(s)
    graph_off = s.get("GRAPH_STATE", "on").startswith("off")
    progress = _load_json(d / "progress.json")
    sub = subscription(s)
    cap = cap_of(s)
    rows, total, done, left, counted = [], 0, 0, 0, False
    for src in on:
        e = progress.get(src) if isinstance(progress.get(src), dict) else {}
        n_done = int(e.get("done", 0))
        n_left = e.get("left") if isinstance(e.get("left"), int) else None
        if n_left is None:
            continue
        counted = True
        rows.append({"id": src, "total": n_done + n_left, "done": n_done})
        total, done, left = total + n_done + n_left, done + n_done, left + n_left
    per_ep = per_episode(s)
    throughput = _float(s.get("FEEDER_EPISODES_PER_DAY"), EPISODES_PER_DAY) or EPISODES_PER_DAY
    paused_until, paused_reason, spent, seconds, usd = None, None, None, None, None
    if sub:
        st = subcap or {}
        sys.path.insert(0, str(ROOT / "graphiti-feeder"))
        import subscription_cap
        cfg = subscription_cap.Config({"SUBSCRIPTION_FEEDER_SHARE_7D": str(cap["share"]),
                                       "SUBSCRIPTION_HARD_STOP": s.get("SUBSCRIPTION_HARD_STOP", "")})
        p = subscription_cap.pause_of(st, cfg, now) if st else None
        if p:
            paused_until, paused_reason = next_run(s, p[1] or now), "subscription"
        if st.get("window") and now < _float(st.get("window"), 0.0):
            spent = {"share": round(_float(st.get("share"), 0.0), 4)}
        week = subscription_rate(st)
        if week and left:
            per_day = min(throughput, week * cap["share"] / 7)
            seconds = int(left / per_day * 86400)
    else:
        wins = windows(s, now, assistant_usd)
        for w, c, why in wins:
            if c - spent_in(d, w) < MIN_GRANT_USD and left:
                until = next_run(s, window_end(w))
                if paused_until is None or until > paused_until:
                    paused_until, paused_reason = until, why
        spent = {"usd": round(spent_in(d, wins[0][0]), 2), "period": cap["period"]}
        usd = round(left * per_ep, 2) if counted else None
        if left:
            per_day = cap["usd"] / per_ep / (1 if cap["period"] == "day" else 30.44)
            limit = _float(s.get("AI_MONTHLY_LIMIT_USD"), 0.0)
            if limit > 0:
                per_day = min(per_day, MONTHLY_SHARE * limit / per_ep / 30.44)
            per_day = min(per_day, throughput)
            seconds = int(left / per_day * 86400) if per_day > 0 else None
    going, wake = loops_now(d, on, now, live_now)
    if sub and not paused_until:
        # A previous account or a lower share may have left a sleeping loop behind.
        wake = None
    if paused_until and wake:            # a waiting loop starts again the moment the cap allows, not at a fixed time
        paused_until = wake
    if graph_off:
        state = "off"
    elif not counted:
        state = "waiting"
    elif left == 0:
        state, paused_until, paused_reason, seconds = "done", None, None, 0
    elif paused_until:
        state = "paused"
    else:
        state = "importing"
    # The last episode any source that is on sent: its feeder's settled passes, or a pass's output right now.
    sent = [_float((progress.get(src) or {}).get("sent"), 0.0) for src in on if isinstance(progress.get(src), dict)]
    last = max(sent + [_float((live_now or {}).get("last_episode_at"), 0.0)], default=0.0) or None
    stalled_since = None
    if state == "importing" and last and now - last > STALL_S and not (live_now or {}).get("sending"):
        state, stalled_since, seconds = "stalled", int(last), None
    return {
        "state": state,
        "ai": ("subscription" if sub else "api-key") if (s.get("AI_PROVIDER") or s.get("GRAPH_LLM_PROVIDER")) else None,
        "cap": cap,
        "sources": rows,
        "episodes": {"total": total, "done": done, "left": left},
        "estimate": {"seconds": seconds, "usd": usd},
        "spent": spent,
        "paused_until": int(paused_until) if paused_until else None,
        "paused_reason": paused_reason,
        "stalled_since": stalled_since,
        "last_episode_at": int(last) if last else None,
        # null while a feeder goes on round after round ("continuous"), else its next start: a waiting loop's wake-up
        # or the first fixed time
        "next_run": (None if going or not on or state in ("off", "done")
                     else int(wake if wake and wake > now else next_run(s, now))),
        "continuous": bool(going) and state not in ("off", "done"),
        "live": live_now,
        "updated": int(now),
    }


def write_status(s: dict[str, str], d: Path, now: float) -> dict:
    sub = subscription_cap_state(s) if subscription(s) else None
    out = status(s, d, now, sub, assistant_month_usd(s, now) if s.get("AI_MONTHLY_LIMIT_USD") else 0.0, live_view(d, now))
    _save_json(d / "status.json", out)
    return out


def subscription_cap_state(s) -> dict:
    path = Path(os.environ.get("SUBSCRIPTION_CAP_STATE") or SUBCAP_STATE)
    return _load_json(path.with_name("codex.json") if s.get("GLOBAL_AI_MODE") == "codex" else path)


# ----------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="memory_import.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reserve", help="print the episodes this pass may send (0 = capped; the reason on stderr)")
    r.add_argument("--source", required=True)
    r.add_argument("--want-episodes", type=int, required=True)
    st = sub.add_parser("settle", help="book a pass: what it sent, and release its reservation")
    st.add_argument("--source", required=True)
    st.add_argument("--reserved", type=int, required=True, help="episodes `reserve` granted")
    st.add_argument("--episodes", default="", help="episodes the pass sent; empty = unknown (the grant counts)")
    b = sub.add_parser("backlog", help="what a dry run counted as still to send")
    b.add_argument("--source", required=True)
    b.add_argument("--episodes", type=int, required=True)
    b.add_argument("--in-graph", type=int, default=None, help="episodes the dry run says are in the graph already")
    sub.add_parser("connectors", help="print '<id> <source>' of each connector whose memory is on")
    f = sub.add_parser("feeder", help="print '<source> <lock>' of an extension's feeder run (exit 1: none)")
    f.add_argument("id")
    n = sub.add_parser("next", help="after a feeder's round: continue, wait <unix> <why>, or idle <why>")
    n.add_argument("--source", required=True)
    n.add_argument("--sent", default="", help="episodes the round sent; empty = unknown")
    sub.add_parser("live", help="tally what the feeders send right now and write the status with it (every minute)")
    s_ = sub.add_parser("status", help="print the status (and --write it for the gateway)")
    s_.add_argument("--write", action="store_true")
    a = ap.parse_args(argv)
    s, now, d = settings(), time.time(), Path(os.environ.get("MEMORY_IMPORT_DIR") or DIR)
    if a.cmd == "reserve":
        per = per_episode(s)
        wins = windows(s, now, assistant_month_usd(s, now) if s.get("AI_MONTHLY_LIMIT_USD") else 0.0)
        if not wins:                     # a subscription (its own cap stops the feeders): nothing to count here
            print("all")
            return 0
        grant, why = reserve(d, wins, a.want_episodes * per)
        eps = int(grant / per + 1e-9)
        if grant - eps * per > 1e-6:     # whole episodes only: give back the rest of the grant
            settle(d, wins, round(grant - eps * per, 4), 0.0)
        if eps == 0:
            print(f"memory import: {'your monthly AI limit' if why == 'monthly-limit' else 'your import cap'} "
                  "is reached for now", file=sys.stderr)
            write_status(s, d, now)
        print(eps)
    elif a.cmd == "settle":
        per = per_episode(s)
        sent = int(a.episodes) if a.episodes.strip() else None
        settle(d, windows(s, now), a.reserved * per, None if sent is None else sent * per)
        if sent is not None:
            record(d, a.source, done=sent, now=now)
        write_status(s, d, now)
    elif a.cmd == "backlog":
        record(d, a.source, left=a.episodes, in_graph=a.in_graph, now=now)
        write_status(s, d, now)
    elif a.cmd == "feeder":
        e = next((e for e in connector_registry(s) if e["id"] == a.id), None)
        if e is None:
            return 1
        print(e["source"], CONNECTOR_LOCK)
    elif a.cmd == "next":
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import sources
            ok, why = sources.allowed("memory", a.source)
            held = None if ok else why
        except Exception:  # noqa: BLE001 - broken settings never stop a feeder (feeder-guard.sh source_on)
            held = None
        sent = int(a.sent) if a.sent.strip().isdigit() else None
        dec = next_pass(s, d, a.source, now, sent, subscription_cap_state(s) if subscription(s) else None,
                        assistant_month_usd(s, now) if s.get("AI_MONTHLY_LIMIT_USD") else 0.0, held)
        record_loop(d, a.source, dec, now)
        write_status(s, d, now)
        print(dec["action"] if dec["action"] == "continue" else
              f"wait {dec['until']} {dec['why']}" if dec["action"] == "wait" else f"idle {dec['why']}")
    elif a.cmd == "live":
        live(s, d, now)
        write_status(s, d, now)
    elif a.cmd == "connectors":
        for e in connector_registry(s):
            if e["memory_on"]:
                print(e["id"], e["source"])
    else:
        out = write_status(s, d, now) if a.write else status(
            s, d, now, subscription_cap_state(s) if subscription(s) else None, live_now=live_view(d, now))
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
