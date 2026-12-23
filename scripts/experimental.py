#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The experimental instance beside a main one on the same machine (docs/CHANNELS.md). Standard library only.

    experimental.py check-settings [COMPOSE_VERSION]
        scripts/stack runs it whenever EXPERIMENTAL_OF_DATA_DIR is set: refuses settings under which this
        instance could write anything of the main one's (exit 1, each reason on stderr).
    experimental.py refresh-graph [--until HH:MM] [--dry-run]
        on the machine, nightly: restarts this instance's Memgraph so that it loads the main instance's newest
        snapshot (mounted read-only, stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml), and graph-tools after it.
        Skips, and says why, during a live call (tried again every 20 minutes until --until), while the newest
        snapshot is still changing, when free disk would fall below its floor, or when the memory left would be
        too little for the main instance. Exit 0: refreshed; 2: skipped; 1: failed.
    experimental.py label [--max-usd X] [--dry-run]
        on the machine (cron, every 10 minutes in the day and right after refresh-graph): one pass of contour-label
        (graph-tools/contour_label.py, docs/CIRCLES.md §5) where circles is on (SUSLIK_CIRCLES_DIR): it proposes the
        owner's starter set when he asks and labels his memory (the graph's facts and conversations, and the raw-text
        units of the vault, mounted read-only) into this instance's own DATA_DIR/circles/labels, never the graph.
        Quiet when nothing changed; capped per run (--max-usd, else CONTOUR_LABEL_RUN_USD) and per day
        (CONTOUR_LABEL_DAY_USD). Skips, and says why, during a live call, without a loaded graph, when free disk
        would fall below its floors or when the memory left would be too little for the main instance.
        Exit 0: ran (or nothing to do); 2: skipped; 1: failed.
    experimental.py seal [--dry-run]
        on the machine (cron, right after each label pass): one pass of contour-seal (graph-tools/contour_seal.py,
        docs/CIRCLES.md §11, §18 step 6) where circles and the keyring are on (SUSLIK_KEYRING=on): items of the
        owner's separately kept contours are sealed into this instance's own DATA_DIR/circles/sealed through its own
        keyring. Never `--delete`: this instance's graph is the main one's snapshot, so nothing is deleted from that
        snapshot or re-encrypted in it (GRAPH_READ_ONLY_COPY, which the job also checks); instead the pass ends by
        deleting every sealed item from this Memgraph's copy, in memory only (contour-seal --prune,
        graph-tools/sealed_copy.py), and graph-tools serves nothing until that copy is clean. Their raw-text units
        are sealed from the vault mount and withheld by graph-tools' raw-text index and its readers of the vault,
        never deleted. Resumable, and quiet when nothing changed. The same guards as label. Exit 0: ran; 2: skipped;
        1: failed.
    experimental.py desk-dirty | names | horizon [--dry-run]
        on the machine (cron: the lines `cron-block` prints), where the front desk is on
        (COMPOSE_PROFILES=experimental-circles): one scheduled job of circles, through scripts/circles-jobs.sh. There is
        no scheduler and no Google token here. desk-dirty, every minute: desk-export when it is due.
        names and horizon, twice an hour: the front desk's copy of the main instance's people registry (the folded names)
        and calendar export, made by the container desk-inputs from read-only mounts (scripts/desk-inputs.py).
        Conservatively: fields that calendar export lacks read as "not organised by the owner", "made by the assistant"
        and "shown as busy", so every event counts only once the owner has seen it and any overlap is busy; it reaches 7
        days. Nothing is pulled, built or started while desk-core is not running, and nothing here costs money. Exit 0:
        ran; 2: skipped; 1: failed. When each last succeeded: DATA_DIR/circles/jobs/ (./install doctor circles).
    experimental.py trip-detect [--dry-run]
        on the machine (cron, daily, after the night's refresh-graph): one pass of trip-detect (graph-tools/trip_detect.py)
        where the front desk is on and the owner turned it on (SUSLIK_TRIP_DETECT=1; off, it does nothing and says
        nothing). It writes only this instance's DATA_DIR/circles/trips-found, which the day signer reads, and calls the
        model at most once a day, on the main instance's assistant's subscription (read-only), as desk-llm-proxy does.
        The same guards as label, with graph-tools healthy (the graph loaded and checked), and trips-found/ and
        data/graph-subcap this instance's user's (front-desk makes both). Exit 0: ran (or off); 2: skipped; 1: failed.
    experimental.py parts [--dry-run]
        on the machine (cron, daily, after the night's refresh-graph, before trip-detect): one pass of the automatic
        parts (`contour-label parts`, graph-tools/contour_parts.py) where circles and its front desk are on: the owner's topic parts, made by
        clustering his memory's facts by their embeddings (read-only), one model call a new part for its name and the
        labeller's questions (tier, never) a hundred facts a call, on the main instance's assistant's subscription
        (read-only), under CONTOUR_PARTS_RUN_USD and CONTOUR_PARTS_DAY_USD. It writes only this instance's
        DATA_DIR/circles/labels (parts.json, which the gateway adds to his parts; labels.db) and contour-label's
        state. About 10 minutes and 0.8 GB for 400k facts, and up to its time limit (3 h) the first time, for the
        model's questions. The same guards as trip-detect. Exit 0: ran (or off); 2: skipped; 1: failed.
    experimental.py importance [--first NAMES] [--dry-run]
        on the machine, by hand (and at the end of every parts pass, for the new facts): one pass of fact importance
        (`contour-label importance`, graph-tools/fact_importance.py) where circles and its front desk are on: each
        fact of a topic not yet scored for its text gets 1 to 5, kept in contour-label's own store and published in
        DATA_DIR/circles/labels/labels.db. On this instance's front-desk key alone (never the subscription the owner's
        drafts use first), 8 calls at a time, under a budget over all runs (IMPORTANCE_ENV). Resumable: a pass cut
        short leaves what it scored. The same guards as parts. Exit 0: ran (or off); 2: skipped; 1: failed.
    experimental.py sort [--dry-run]
        on the machine, by hand only (never the ship or cron): one parts pass with every current fact in no part
        sorted (`contour-label sort`, graph-tools/fact_sorting.py): into the part it is about where that is also its
        nearest, else into Everything else, with its score and private categories. On the front-desk key alone, 8
        calls at a time, under its own budget over all runs (SORT_ENV). Once one has ended with nothing left, the
        daily parts pass sorts the new facts. The same guards as parts. Exit 0: ran (or off); 2: skipped; 1: failed.
    experimental.py cron-block
        prints those crontab lines for this checkout, and the daily ones (parts, trip-detect), between two marker
        lines. It writes no crontab.
    experimental.py asker-block
        where circles is on: prints the asker host's block for the machine's own Caddy, which terminates TLS for
        ASKER_PUBLIC_NAME and proxies it to desk-edge on 127.0.0.1:EXPERIMENTAL_ASKER_PORT, and the tmpfiles.d line
        that keeps its access log's directory on /run, a tmpfs (docs/modules/circles.md). Exit 1 without the name.
    experimental.py front-desk [--dry-run] [--room]
        on the machine (ship runs it at every ship): where the front desk is on (COMPOSE_PROFILES=experimental-circles),
        makes its directories, keys and bearers (stack-init.py --front-desk), then starts its services on this
        release's images and waits until each is healthy. Off: starts nothing. --room changes nothing: it only says
        whether the memory left to the machine and the free disk stay above the floors with the front desk at its
        memory caps and a release's images pulled. Exit 0: running (or off, or room enough); 1: refused or failed.
    experimental.py ship --target HOST --target-dir DIR [--release exp-N] [--repo OWNER/NAME] [--dry-run]
        from the operator's computer: the release's images.lock (checked against SHA256SUMS), each image the
        instance runs pulled here by digest and streamed to the machine (docker save | ssh docker load), the
        instance's checkout moved to the release's commit, the gateway started, the front desk where it is on
        (front-desk), and the graph started through refresh-graph (with its guards). Never during a live call. With the
        front desk on and too little memory or disk for it (front-desk --room, the release's own), it stops before
        anything there changes. A front desk that does not start holds nothing else up: ship goes on and exits 1.

Settings, in this instance's config/instance.env (beside its own DATA_DIR, STATE_DIR, OPENCLAW_CONFIG_DIR,
SETUP_STATE_DIR, COMPOSE_PROJECT_NAME and STACK_NET, which must all be its own):
    EXPERIMENTAL_OF_DATA_DIR        the main instance's DATA_DIR (read-only here)
    EXPERIMENTAL_OF_ASSISTANT_DIR   the main instance's OPENCLAW_CONFIG_DIR (read-only here)
    EXPERIMENTAL_OF_PROJECT         the main instance's compose project (its live-call check)
    EXPERIMENTAL_GATEWAY_PORT       the loopback port of this instance's gateway
    EXPERIMENTAL_MIN_FREE_GB        free disk kept where this instance writes (8)
    EXPERIMENTAL_MIN_DOCKER_FREE_GB free disk kept where Docker keeps its data (5)
    EXPERIMENTAL_MIN_MEMORY_LEFT_GB memory left to the machine once this Memgraph is at its cap (4)
    EXPERIMENTAL_OF_CALENDAR        the main instance's data/calendar-upcoming.jsonl (read-only; horizon)
    EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL  on: desk-dirty, names and horizon wait during a live call (default: they run)
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402

GB = 1024 ** 3
LIVE_CALL = 3                 # `suslik-admin live status` exits 3 while a call is live
SETTLED_S = 10 * 60           # the newest snapshot must be older than this
RETRY_S = 20 * 60
COMPOSE_MIN = (2, 24)         # `!override` in the settings fragment
OWN = ("DATA_DIR", "STATE_DIR", "OPENCLAW_CONFIG_DIR", "SETUP_STATE_DIR")
MEM_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": GB}


def get(key: str, default: str = "") -> str:
    return os.environ.get(key) or settings.get(key, default)


def _real(p: str) -> str:
    return os.path.realpath(os.path.expanduser(p)) if p else ""


def _inside(a: str, b: str) -> bool:
    """Whether path a is b or anything under it."""
    return bool(a and b) and (a == b or a.startswith(b.rstrip("/") + "/"))


def settings_problems(s: dict[str, str], compose_version: str = "") -> list[str]:
    """Why these settings could let this instance write the main one's, or collide with it; [] when they cannot."""
    out = []
    main_data, main_home = _real(s.get("EXPERIMENTAL_OF_DATA_DIR", "")), _real(s.get("EXPERIMENTAL_OF_ASSISTANT_DIR", ""))
    if not main_data or not main_home:
        out.append("EXPERIMENTAL_OF_DATA_DIR and EXPERIMENTAL_OF_ASSISTANT_DIR name the main instance's directories")
    for key in OWN:
        mine = _real(s.get(key, ""))
        if not mine:
            out.append(f"{key} must be set to this instance's own directory (its default is the main instance's)")
            continue
        for theirs in (main_data, main_home):
            if theirs and (_inside(mine, theirs) or _inside(theirs, mine)):
                out.append(f"{key} ({mine}) overlaps the main instance's {theirs}")
    for key in ("COMPOSE_PROJECT_NAME", "STACK_NET"):
        if not s.get(key):
            out.append(f"{key} must be set (the default is the main instance's)")
    if s.get("STACK_NET") == "10.213.7":
        out.append("STACK_NET 10.213.7 is the stack's default, a main instance's")
    if s.get("COMPOSE_PROJECT_NAME") and s.get("COMPOSE_PROJECT_NAME") == s.get("EXPERIMENTAL_OF_PROJECT"):
        out.append("COMPOSE_PROJECT_NAME is the main instance's")
    if not re.fullmatch(r"\d{2,5}", s.get("EXPERIMENTAL_GATEWAY_PORT", "")):
        out.append("EXPERIMENTAL_GATEWAY_PORT must be a port number")
    asker = s.get("EXPERIMENTAL_ASKER_PORT", "")
    if asker and (not re.fullmatch(r"\d{2,5}", asker) or asker == s.get("EXPERIMENTAL_GATEWAY_PORT")):
        out.append("EXPERIMENTAL_ASKER_PORT must be a port number of its own (circles' asker host)")
    if s.get("STACK_LAYOUT", "legacy") != "hardened":
        out.append("STACK_LAYOUT must be hardened")
    if compose_version:
        m = re.match(r"v?(\d+)\.(\d+)", compose_version)
        if not m or (int(m.group(1)), int(m.group(2))) < COMPOSE_MIN:
            out.append(f"docker compose {compose_version} is older than {'.'.join(map(str, COMPOSE_MIN))} (no !override)")
    return out


def current_settings() -> dict[str, str]:
    keys = set(OWN) | {"COMPOSE_PROJECT_NAME", "STACK_NET", "STACK_LAYOUT", "EXPERIMENTAL_OF_DATA_DIR",
                       "EXPERIMENTAL_OF_ASSISTANT_DIR", "EXPERIMENTAL_OF_PROJECT", "EXPERIMENTAL_GATEWAY_PORT",
                       "EXPERIMENTAL_ASKER_PORT"}
    return {k: get(k) for k in keys if get(k)}


# ----------------------------------------------------------------------------- refresh-graph: the decisions

def newest_snapshot(entries: list[tuple[str, float, int]]) -> tuple[str, float, int] | None:
    """(name, mtime, size) of the newest snapshot file; Memgraph's own names sort by time."""
    files = [e for e in entries if re.fullmatch(r"\d{20}_timestamp_\d+", e[0])]
    return max(files, key=lambda e: e[0]) if files else None


def snapshot_problem(before: list[tuple[str, float, int]], after: list[tuple[str, float, int]], now: float) -> str | None:
    """None when the main instance's snapshots are settled: one exists, none changed between the two looks, and the
    newest was last written over SETTLED_S ago (Memgraph may still be writing a new one)."""
    if not newest_snapshot(after):
        return "the main instance has no snapshot"
    if sorted(before) != sorted(after):
        return "the main instance's snapshots are changing"
    youngest = max(e[1] for e in after)
    if now - youngest < SETTLED_S:
        return f"a snapshot was written {int(now - youngest)} s ago"
    return None


def disk_problem(free_here: int, need_here: int, free_docker: int, floor_here: int, floor_docker: int) -> str | None:
    if free_here - need_here < floor_here:
        return (f"free disk where this instance writes would fall to {(free_here - need_here) / GB:.1f} GB "
                f"(floor {floor_here / GB:.0f} GB)")
    if free_docker < floor_docker:
        return f"free disk where Docker keeps its data is {free_docker / GB:.1f} GB (floor {floor_docker / GB:.0f} GB)"
    return None


def memory_problem(available: int, cap: int, floor: int) -> str | None:
    """With this Memgraph stopped, `available` is what the machine has; once it fills its cap, floor must be left."""
    if available - cap < floor:
        return (f"only {(available - cap) / GB:.1f} GB would be left to the main instance once this graph is at its "
                f"{cap / GB:.1f} GB cap (floor {floor / GB:.0f} GB)")
    return None


def mem_bytes(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([bkmg]?)b?\s*", text.lower())
    if not m:
        raise ValueError(f"not a memory size: {text!r}")
    return int(float(m.group(1)) * MEM_UNITS[m.group(2) or "b"])


def mem_available(meminfo: str) -> int:
    m = re.search(r"^MemAvailable:\s+(\d+) kB", meminfo, re.M)
    if not m:
        raise ValueError("no MemAvailable in /proc/meminfo")
    return int(m.group(1)) * 1024


def dir_size(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def snapshot_entries(d: str) -> list[tuple[str, float, int]]:
    out = []
    for name in os.listdir(d):
        try:
            st = os.stat(os.path.join(d, name))
        except OSError:
            continue
        out.append((name, st.st_mtime, st.st_size))
    return out


# ----------------------------------------------------------------------------- refresh-graph: the run

def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} experimental: {msg}"
    print(line, flush=True)
    d = os.path.join(get("DATA_DIR"), "experimental")
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "refresh.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def stack(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run([os.path.join(ROOT, "scripts", "stack"), *args], check=check, text=True,
                          capture_output=capture, cwd=ROOT)


def live_call(project: str, runner=subprocess.run) -> bool:
    """True while the main instance has a live call (or cannot say: the safe answer)."""
    r = runner(["docker", "exec", f"{project}-suslik-gateway-1", "suslik-admin", "live", "status"],
               capture_output=True, text=True, timeout=60)
    return r.returncode == LIVE_CALL


def container(service: str) -> str:
    return f"{get('COMPOSE_PROJECT_NAME')}-{service}-1"


def graph_nodes() -> int | None:
    q = "echo 'MATCH (n) RETURN count(n) AS n;' | mgconsole --username \"$MEMGRAPH_USER\" --password \"$MEMGRAPH_PASSWORD\" --output-format=csv"
    r = subprocess.run(["docker", "exec", container("memgraph"), "bash", "-c", q], capture_output=True, text=True, timeout=600)
    nums = re.findall(r"^\"?(\d+)\"?$", r.stdout, re.M)
    return int(nums[-1]) if r.returncode == 0 and nums else None


def snapshot_files_open() -> list[str]:
    """Files of the snapshot directory any process in this Memgraph's container holds open."""
    sh = ("for f in /proc/[0-9]*/fd/*; do l=$(readlink \"$f\" 2>/dev/null) || continue; "
          "case \"$l\" in /var/lib/memgraph/snapshots/*) echo \"$l\";; esac; done")
    r = subprocess.run(["docker", "exec", container("memgraph"), "sh", "-c", sh], capture_output=True, text=True, timeout=60)
    return sorted(set(r.stdout.split()))


def wait_healthy(service: str, timeout_s: int) -> bool:
    end = time.time() + timeout_s
    while time.time() < end:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                            container(service)], capture_output=True, text=True)
        state = r.stdout.split()
        if state[:1] == ["running"] and state[1:2] in ([], ["healthy"]):
            return True
        if state[:1] in (["exited"], ["dead"]):
            return False
        time.sleep(10)
    return False


def refresh_graph(until: str | None, dry_run: bool) -> int:
    problems = settings_problems(current_settings())
    if problems:
        for p in problems:
            log(f"refused: {p}")
        return 1
    snaps = os.path.join(get("EXPERIMENTAL_OF_DATA_DIR"), "memgraph", "data", "snapshots")
    data = get("DATA_DIR")
    while live_call(get("EXPERIMENTAL_OF_PROJECT")):
        if not until or time.strftime("%H:%M") >= until:
            log("skipped: a live call is on in the main instance")
            return 2
        log(f"a live call is on in the main instance; trying again in {RETRY_S // 60} minutes")
        time.sleep(RETRY_S)
    before = snapshot_entries(snaps)
    time.sleep(0 if dry_run else 30)
    after = snapshot_entries(snaps)
    if why := snapshot_problem(before, after, time.time()):
        log(f"skipped: {why}")
        return 2
    # the text indexes are rebuilt at start: about as large as the main instance's
    need = dir_size(os.path.join(get("EXPERIMENTAL_OF_DATA_DIR"), "memgraph", "data", "text_indices"))
    docker_root = subprocess.run(["docker", "info", "-f", "{{.DockerRootDir}}"], capture_output=True, text=True).stdout.strip()
    why = disk_problem(shutil.disk_usage(data).free + dir_size(os.path.join(data, "memgraph", "data", "text_indices")),
                       need, shutil.disk_usage(docker_root or "/").free,
                       int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB),
                       int(float(get("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")) * GB))
    if why:
        log(f"skipped: {why}")
        return 2
    cap = mem_bytes(get("MEMGRAPH_MEM_LIMIT", "5g"))
    newest = newest_snapshot(after)
    if dry_run:
        log(f"dry run: would load {newest[0]} ({newest[2] / GB:.1f} GB); disk and snapshots fine")
        return 0
    stack("stop", "graph-tools", "memgraph")
    if why := discard_text_indexes(data):        # rebuilt from this snapshot alone: none from an older one is kept
        log(f"failed, and this graph stays stopped: {why}")
        return 1
    with open("/proc/meminfo", encoding="utf-8") as f:
        why = memory_problem(mem_available(f.read()), cap, int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if why:
        log(f"skipped, and this graph stays stopped until the next refresh: {why}")
        return 2
    started = time.time()
    stack("up", "-d", "--no-deps", "memgraph")
    if not wait_healthy("memgraph", 3600):
        log("failed: this Memgraph did not become healthy (docker logs " + container("memgraph") + ")")
        return failed_load(data)
    nodes, held = graph_nodes(), snapshot_files_open()
    if not nodes or held:
        log(f"failed: loaded {newest[0]}, nodes {nodes}, snapshot files still open: {held or 'none'}")
        return failed_load(data)
    if (why := serve_after_load()) is not None:
        log(f"failed, and graph-tools stays stopped: {why}")
        return failed_load(data)
    log(f"refreshed: {newest[0]} ({newest[2] / GB:.1f} GB), {nodes} nodes, in {int(time.time() - started)} s")
    return 0


SNAPSHOTS_IN_MEMGRAPH = "/var/lib/memgraph/snapshots"


def text_indexes(data: str) -> str:
    """This Memgraph's text indexes, in this instance's own DATA_DIR (its data directory, stack/compose.yml)."""
    return os.path.join(data, "memgraph", "data", "text_indices")


def discard_text_indexes(data: str) -> None:
    """They hold every text of the copy as loaded, sealed ones included (an index keeps a deleted text in its files
    until it merges them): deleted before every load, and after a failed one, so they never hold more than the main
    snapshot they were built from, which is on this machine anyway. Returns why they are still there, or None."""
    where = text_indexes(data)
    shutil.rmtree(where, ignore_errors=True)     # all it can, past the first file it cannot
    try:
        shutil.rmtree(where)                     # what is left, if anything, says why
    except FileNotFoundError:
        pass
    except OSError as e:
        return f"the text indexes in {where} could not be deleted: {e}"
    return f"the text indexes in {where} are still there" if os.path.lexists(where) else None


def failed_load(data: str) -> int:
    """A load that failed: this Memgraph is stopped and its text indexes deleted. graph-tools stays stopped."""
    stack("stop", "graph-tools", "memgraph", check=False)
    if why := discard_text_indexes(data):
        log(f"failed, and this graph stays stopped: {why}")
    return 1


def snapshot_mount_problem(mounts: list) -> str | None:
    """`docker inspect`'s Mounts of this Memgraph: its snapshot directory must be the main instance's, read-only."""
    got = [m for m in mounts if isinstance(m, dict) and m.get("Destination") == SNAPSHOTS_IN_MEMGRAPH]
    if len(got) != 1:
        return f"{SNAPSHOTS_IN_MEMGRAPH} is not mounted on its own in this Memgraph"
    if got[0].get("RW") is not False:
        return f"{SNAPSHOTS_IN_MEMGRAPH} is mounted writable in this Memgraph"
    return None


def memgraph_mounts() -> list:
    r = subprocess.run(["docker", "inspect", "-f", "{{json .Mounts}}", container("memgraph")], capture_output=True,
                       text=True, timeout=60)
    try:
        return json.loads(r.stdout) if r.returncode == 0 else []
    except ValueError:
        return []


def serve_after_load(runner=None, mounts=None) -> str | None:
    """After this instance's Memgraph has loaded the main snapshot, and before graph-tools serves it: the sealed items
    of the owner's separately kept contours are deleted from this copy (contour-seal --prune; graph-tools/sealed_copy.py),
    in memory only. The snapshot directory must be read-only (here) and Memgraph must keep no log or snapshot (the job
    checks). Any failure: graph-tools is not started, and its gate would refuse anyway. None when graph-tools is up."""
    run = runner or stack
    if (why := snapshot_mount_problem(memgraph_mounts() if mounts is None else mounts)) is not None:
        return why
    r = run("run", "--rm", "--no-deps", "contour-seal", "--prune", check=False, capture=True)
    if r.returncode != 0:
        return f"the pass over the sealed items failed (exit {r.returncode}); see the job's output"
    run("up", "-d", "--no-deps", "graph-tools")
    return None


LABEL_DISK = 512 * 1024 ** 2   # labels.db and the job's own state, with room to spare
LABEL_MEMORY = "1536m"         # contour-label's mem_limit (stack/compose.yml)


def free_disk(data: str) -> tuple[int, int]:
    """Free bytes where this instance writes, and where Docker keeps its data."""
    docker_root = subprocess.run(["docker", "info", "-f", "{{.DockerRootDir}}"], capture_output=True, text=True).stdout.strip()
    return shutil.disk_usage(data).free, shutil.disk_usage(docker_root or "/").free


def label(max_usd: float | None, dry_run: bool, runner=None) -> int:
    """One contour-label pass, behind the live-call, graph, disk and memory guards."""
    problems = settings_problems(current_settings())
    if problems:
        for p in problems:
            log(f"label refused: {p}")
        return 1
    if not get("SUSLIK_CIRCLES_DIR"):
        log("label skipped: circles is off on this instance")
        return 2
    if live_call(get("EXPERIMENTAL_OF_PROJECT")):
        log("label skipped: a live call is on in the main instance")
        return 2
    free_here, free_docker = free_disk(get("DATA_DIR"))
    why = disk_problem(free_here, LABEL_DISK, free_docker,
                       int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB),
                       int(float(get("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")) * GB))
    if why:
        log(f"label skipped: {why}")
        return 2
    with open("/proc/meminfo", encoding="utf-8") as f:
        why = memory_problem(mem_available(f.read()), mem_bytes(LABEL_MEMORY),
                             int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if why:
        log(f"label skipped: {why}")
        return 2
    if not graph_nodes():
        log("label skipped: this instance's graph is not loaded")
        return 2
    if dry_run:
        log("dry run: would run contour-label; guards fine")
        return 0
    args = ["run", "--rm", "--no-deps", "contour-label", "run"]
    if max_usd is not None:
        args += ["--max-usd", f"{max_usd:.2f}"]
    r = (runner or stack)(*args, check=False, capture=True)
    result = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")]
    if r.returncode != 0:
        log(f"label failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log(f"labelled: {result[-1][7:] if result else 'nothing new'}")
    return 0


SEAL_DISK = 256 * 1024 ** 2    # the sealed store: text and embeddings of the separate contours' items, sealed


def seal(dry_run: bool, runner=None) -> int:
    """One contour-seal pass (copy and check only), behind the same guards as label."""
    problems = settings_problems(current_settings())
    if problems:
        for p in problems:
            log(f"seal refused: {p}")
        return 1
    if not get("SUSLIK_CIRCLES_DIR") or get("SUSLIK_KEYRING") != "on":
        log("seal skipped: circles or the keyring is off on this instance")
        return 2
    if live_call(get("EXPERIMENTAL_OF_PROJECT")):
        log("seal skipped: a live call is on in the main instance")
        return 2
    free_here, free_docker = free_disk(get("DATA_DIR"))
    why = disk_problem(free_here, SEAL_DISK, free_docker,
                       int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB),
                       int(float(get("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")) * GB))
    if why:
        log(f"seal skipped: {why}")
        return 2
    with open("/proc/meminfo", encoding="utf-8") as f:
        why = memory_problem(mem_available(f.read()), mem_bytes(LABEL_MEMORY),
                             int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if why:
        log(f"seal skipped: {why}")
        return 2
    if not graph_nodes():
        log("seal skipped: this instance's graph is not loaded")
        return 2
    if dry_run:
        log("dry run: would run contour-seal (no --delete); guards fine")
        return 0
    # no --delete, ever, here: GRAPH_READ_ONLY_COPY=1 (the settings fragment) makes the job refuse it anyway
    r = (runner or stack)("run", "--rm", "--no-deps", "contour-seal", check=False, capture=True)
    if r.returncode != 0:
        log(f"seal failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log("sealed: see DATA_DIR/circles/sealed/status.json")
    return 0


TRIP_DISK = 16 * 1024 ** 2     # trips-found/: the trips it found and its memo, with room to spare
TRIP_MEMORY = "512m"           # trip-detect's mem_limit (stack/compose.yml)


def trip_detect(dry_run: bool, runner=None) -> int:
    """One trip-detect pass (graph-tools/trip_detect.py) where circles and its front desk are on and the owner turned
    it on (SUSLIK_TRIP_DETECT=1; off, it says nothing). Behind label's guards, with this graph loaded and checked
    (graph-tools healthy: refresh-graph starts it only after a load, and after the pass over sealed items where there
    is one), and with the two folders it writes in place and this instance's user's, never one Docker made as root."""
    problems = settings_problems(current_settings())
    if problems:
        for p in problems:
            log(f"trip-detect refused: {p}")
        return 1
    if not get("SUSLIK_CIRCLES_DIR") or get("SUSLIK_TRIP_DETECT") != "1" or not front_desk_on():
        return 0
    if live_call(get("EXPERIMENTAL_OF_PROJECT")):
        log("trip-detect skipped: a live call is on in the main instance")
        return 2
    free_here, free_docker = free_disk(get("DATA_DIR"))
    why = disk_problem(free_here, TRIP_DISK, free_docker,
                       int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB),
                       int(float(get("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")) * GB))
    if why:
        log(f"trip-detect skipped: {why}")
        return 2
    with open("/proc/meminfo", encoding="utf-8") as f:
        why = memory_problem(mem_available(f.read()), mem_bytes(TRIP_MEMORY),
                             int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if why:
        log(f"trip-detect skipped: {why}")
        return 2
    if not graph_nodes() or not wait_healthy("graph-tools", 1):
        log("trip-detect skipped: this instance's graph is not loaded and checked (graph-tools is not healthy)")
        return 2
    uid = int(get("PUID") or 1000)
    for d in (os.path.join(_real(get("DATA_DIR")), "circles", "trips-found"), os.path.join(ROOT, "data", "graph-subcap")):
        if not os.path.isdir(d) or os.stat(d).st_uid != uid:
            log(f"trip-detect refused: {d} is missing or not owned by uid {uid}; `scripts/experimental.py front-desk` "
                f"makes it, and one Docker made belongs to root until it is given to {uid}")
            return 1
    if dry_run:
        log("dry run: would run trip-detect; guards fine")
        return 0
    r = (runner or stack)("run", "--rm", "--no-deps", "trip-detect", "run", check=False, capture=True)
    result = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")]
    if r.returncode != 0:
        log(f"trip-detect failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log(f"trip-detect: {result[-1][7:] if result else 'done'}")
    return 0


PARTS_DISK = 512 * 1024 ** 2    # labels.db, the mail's vectors and the job's answers, with room to spare
PARTS_MEMORY = "1536m"         # contour-label's mem_limit (stack/compose.yml), which the parts need


def contour_label_guards(what: str) -> int | None:
    """parts', importance's and sort's guards (trip-detect's: no live call, disk and memory, the graph loaded and checked, the
    folders it writes this instance's user's): None when the run may go, else its exit code, said why."""
    problems = settings_problems(current_settings())
    if problems:
        for p in problems:
            log(f"{what} refused: {p}")
        return 1
    if not get("SUSLIK_CIRCLES_DIR") or not front_desk_on():
        return 0
    if live_call(get("EXPERIMENTAL_OF_PROJECT")):
        log(f"{what} skipped: a live call is on in the main instance")
        return 2
    free_here, free_docker = free_disk(get("DATA_DIR"))
    why = disk_problem(free_here, PARTS_DISK, free_docker,
                       int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB),
                       int(float(get("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")) * GB))
    if why:
        log(f"{what} skipped: {why}")
        return 2
    with open("/proc/meminfo", encoding="utf-8") as f:
        why = memory_problem(mem_available(f.read()), mem_bytes(PARTS_MEMORY),
                             int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if why:
        log(f"{what} skipped: {why}")
        return 2
    if not (graph_nodes() and wait_healthy("graph-tools", 1)):
        log(f"{what} skipped: this instance's graph is not loaded and checked (graph-tools is not healthy)")
        return 2
    uid = int(get("PUID") or 1000)
    for d in (os.path.join(_real(get("DATA_DIR")), "circles", "labels"), os.path.join(ROOT, "data", "graph-subcap")):
        if not (os.path.isdir(d) and os.stat(d).st_uid == uid):
            log(f"{what} refused: {d} is missing or not owned by uid {uid}; `scripts/experimental.py front-desk` "
                f"makes it, and one Docker made belongs to root until it is given to {uid}")
            return 1
    return None


# how much each fact matters (graph-tools/fact_importance.py), here: on this instance's front-desk key alone, never the
# subscription the owner's drafts use first; its budget over all runs, of the $5 he allowed, less the $0.41 its
# samples spent (2026-12-23); calls at a time. Each a setting of the same name overrides.
IMPORTANCE_ENV = {"FACT_IMPORTANCE_KEY": "1", "FACT_IMPORTANCE_TOTAL_USD": "4.59", "FACT_IMPORTANCE_WORKERS": "8"}


# the facts in no part (graph-tools/fact_sorting.py), always on the front-desk key alone: its own budget over all runs,
# apart from importance's (the owner's $3.50, 2026-12-23), and calls at a time. Each a setting of the same name
# overrides.
SORT_ENV = {"FACT_SORT_TOTAL_USD": "3.5", "FACT_SORT_WORKERS": "8"}


def importance_env(table: dict | None = None) -> list:
    out = []
    for k, v in (IMPORTANCE_ENV if table is None else table).items():
        out += ["-e", f"{k}={get(k) or v}"]
    return out


def parts(dry_run: bool, runner=None) -> int:
    """One pass of the automatic parts (graph-tools/contour_parts.py) where circles and its front desk are on: behind
    trip-detect's guards (no live call, disk and memory, the graph loaded and checked), with the folders it writes in
    place and this instance's user's, never ones Docker made as root. It ends scoring the new facts' importance, as
    importance does."""
    code = contour_label_guards("parts")
    if code is not None:
        return code
    if dry_run:
        log("dry run: would run contour-label parts; guards fine")
        return 0
    r = (runner or stack)("run", "--rm", "--no-deps", *importance_env(), *importance_env(SORT_ENV), "contour-label",
                          "parts", check=False, capture=True)
    result = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")]
    if r.returncode != 0:
        log(f"parts failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log(f"parts: {result[-1][7:] if result else 'done'}")
    return 0


def importance(first: str, dry_run: bool, runner=None) -> int:
    """One pass of fact importance (graph-tools/fact_importance.py: `contour-label importance`) behind parts' guards,
    on the front-desk key alone (IMPORTANCE_ENV). Resumable: a pass cut short (the night's refresh-graph, a ship)
    leaves what it scored, and the next skips it. `first`: names of parts whose facts go first, comma-separated."""
    code = contour_label_guards("importance")
    if code is not None:
        return code
    if dry_run:
        log("dry run: would run contour-label importance; guards fine")
        return 0
    r = (runner or stack)("run", "--rm", "--no-deps", *importance_env(), "contour-label", "importance",
                          *(["--first", first] if first else []), check=False, capture=True)
    result = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")]
    if r.returncode != 0:
        log(f"importance failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log(f"importance: {result[-1][7:] if result else 'done'}")
    return 0


def sort(dry_run: bool, runner=None) -> int:
    """One parts pass with every current fact in no part sorted (graph-tools/fact_sorting.py: `contour-label sort`),
    behind parts' guards, on the front-desk key alone (SORT_ENV). By hand only: the ship and cron never start it; once
    one has ended with nothing left, the daily parts pass sorts the new facts. Resumable: a run cut short keeps what it
    sorted, and the next asks only the rest."""
    code = contour_label_guards("sort")
    if code is not None:
        return code
    if dry_run:
        log("dry run: would run contour-label sort; guards fine")
        return 0
    r = (runner or stack)("run", "--rm", "--no-deps", *importance_env(), *importance_env(SORT_ENV), "contour-label",
                          "sort", check=False, capture=True)
    result = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")]
    if r.returncode != 0:
        log(f"sort failed (exit {r.returncode}); see docker logs of the run")
        return 1
    log(f"sort: {result[-1][7:] if result else 'done'}")
    return 0


# ----------------------------------------------------------------------------- circles' scheduled jobs

def circles_job(mode: str, dry_run: bool, runner=subprocess.run, accept: bool = False) -> int:
    """One of circles' scheduled jobs (cron_block) through scripts/circles-jobs.sh, which has each job's lock, time
    limit, log and status file. Quiet where the front desk is off; a run kept back for want of memory or disk is written
    down as skipped, so it shows with its reason and, after a while, as late."""
    problems = settings_problems(current_settings())
    data = _real(get("DATA_DIR"))
    circles = os.path.realpath(os.path.join(data, "circles"))
    if not problems and (not _inside(circles, data) or _inside(circles, _real(get("EXPERIMENTAL_OF_DATA_DIR")))):
        problems = ["DATA_DIR/circles is not under this instance's own DATA_DIR"]
    if problems:
        for p in problems:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {mode} refused: {p}", file=sys.stderr)
        return 1
    if not get("SUSLIK_CIRCLES_DIR") or "experimental-circles" not in get("COMPOSE_PROFILES").replace(",", " ").split():
        return 2
    why = None
    if get("EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL") == "on" and live_call(get("EXPERIMENTAL_OF_PROJECT")):
        why = "a live call is on in the main instance"
    why = why or disk_problem(shutil.disk_usage(data).free, CIRCLES_JOB_DISK, 1 << 62,
                              int(float(get("EXPERIMENTAL_MIN_FREE_GB", "8")) * GB), 0)
    if not why:
        with open("/proc/meminfo", encoding="utf-8") as f:
            why = memory_problem(mem_available(f.read()), mem_bytes(CIRCLES_JOB_MEMORY),
                                 int(float(get("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4")) * GB))
    if dry_run:
        print(f"dry run: {mode} would {'be skipped: ' + why if why else 'run; guards fine'}")
        return 2 if why else 0
    logs = os.path.join(data, "experimental")
    with contextlib.suppress(OSError):              # what cron's own lines caught (a start that failed): kept short too
        if os.path.getsize(os.path.join(logs, "circles-cron.log")) > 1_000_000:
            os.truncate(os.path.join(logs, "circles-cron.log"), 0)
    env = {**os.environ, "CIRCLES_JOBS_LOG": os.path.join(logs, "circles-jobs.log")}
    if why:
        env["CIRCLES_JOBS_SKIP"] = why
    if accept:
        env["CIRCLES_ACCEPT_CALENDARS"] = "1"
    return runner([os.path.join(ROOT, "scripts", "circles-jobs.sh"), mode], cwd=ROOT, env=env).returncode


CIRCLES_JOB_DISK = 64 * 1024 ** 2
CIRCLES_JOB_MEMORY = "512m"        # each job's own mem_limit (stack/compose.yml)
# this instance's circles jobs: subcommand -> when, and its mode in circles-jobs.sh. names and horizon twice an hour, so
# that one that fails is made good long before the day signer calls the calendar old (3 h)
CRON_BEGIN, CRON_END = "# BEGIN suslik experimental circles jobs", "# END suslik experimental circles jobs"
CRON = {"desk-dirty": "* * * * *", "names": "7,37 * * * *", "horizon": "12,42 * * * *"}
# after the night's refresh-graph (02:10) has loaded and checked the graph; trip-detect reads the parts' labels
DAILY = {"parts": "20 3 * * *", "trip-detect": "50 5 * * *"}


def accept_calendars() -> int:
    """The owner unlinked an account or removed a calendar of the main instance on purpose: copy what its export has now,
    comparing with nothing (scripts/desk-inputs.py), and say where the jobs stand."""
    circles_job("horizon", False, accept=True)
    return subprocess.run([sys.executable, os.path.join(ROOT, "frontdesk", "job_status.py"), "show",
                           os.path.join(_real(get("DATA_DIR")), "circles")]).returncode


def cron_mode(cmd: str) -> str:
    return cmd.removeprefix("desk-")


def cron_block(root: str, data: str) -> str:
    """The crontab lines of this instance's circles jobs, to append by hand: nothing here writes a crontab. Each line
    stands alone: its own PATH, no PATH= line that other jobs of that crontab would see, and the folder of its log made
    each time, since the shell starts nothing whose log has no folder."""
    logs = os.path.join(data, "experimental")
    for p in (root, logs):
        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", p):          # cron reads % as a newline, the shell the rest
            raise ValueError(f"a path no crontab line can hold as it is: {p}")
    lines = [f"{when} mkdir -p {logs} && (cd {root} && PATH=/usr/local/bin:/usr/bin:/bin python3 "
             f"scripts/experimental.py {cmd}) >>{logs}/circles-cron.log 2>&1"
             for cmd, when in {**CRON, **DAILY}.items()]
    return "\n".join([CRON_BEGIN, *lines, CRON_END]) + "\n"


CRON_HOW = """# Before: save a copy (crontab -l > crontab.before-circles) and look whether a line of these jobs is there already;
# if one is, stop and say so: this block replaces nothing. Then append the block below; no other line changes.
# To remove it, delete from its BEGIN line to its END line. No job here starts contour-label. Two call a model, on the
# owner's subscription: parts, once a night, one call a new part and one a hundred new facts, under its budgets; and
# trip-detect, at most once a day, and only with SUSLIK_TRIP_DETECT=1.
"""


# ----------------------------------------------------------------------------- ship

def lock_lines(text: str) -> dict[str, str]:
    """images.lock -> {name: ref@digest}."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, ref = line.split()
            out[name] = ref
    return out


def sums_ok(sums: str, name: str, data: bytes) -> bool:
    want = next((l.split()[0] for l in sums.splitlines() if l.split()[1:] in ([name], [f"*{name}"])), None)
    return want == hashlib.sha256(data).hexdigest()


def run(cmd, dry_run: bool, **kw) -> subprocess.CompletedProcess:
    print("+ " + (cmd if isinstance(cmd, str) else shlex.join(cmd)), flush=True)
    if dry_run:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    kw.setdefault("check", True)
    return subprocess.run(cmd, text=True, **kw)


def deliver(target: str, images: dict[str, str], same: bool, dry_run: bool, env: dict) -> None:
    """Each image (local name: pinned digest) pulled here and named; then copied to target over ssh and this machine's
    copy removed, unless this machine's Docker is target's own (same)."""
    for local, ref in images.items():
        run(["docker", "pull", "-q", ref], dry_run, env=env)
        run(["docker", "tag", ref, local], dry_run, env=env)
        if same:
            continue
        run(f"docker save {shlex.quote(local)} | gzip -1 | ssh {shlex.quote(target)} 'gzip -dc | docker load'",
            dry_run, shell=True, env=env)
        # this machine's copy; removing the tag may remove the image, and the digest's name with it
        run(["docker", "rmi", local, ref], dry_run, env=env, capture_output=True, check=False)


def docker_id(target: str | None) -> str:
    """The Docker daemon's own id, here (target None) or on target; empty when it does not answer."""
    cmd = ["docker", "info", "--format", "{{.ID}}"]
    if target:
        cmd = ["ssh", target, shlex.join(cmd)]
    out = subprocess.run(cmd, capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def ssh(target: str, script: str, dry_run: bool = False, capture: bool = False) -> subprocess.CompletedProcess:
    # `bash -s` with the script on stdin: the login shell of the machine never parses it
    print(f"+ ssh {target} bash -s <<< {script!r}", flush=True)
    if dry_run:
        return subprocess.CompletedProcess([], 0, "", "")
    return subprocess.run(["ssh", target, "bash", "-s"], input=script, text=True, check=True, capture_output=capture)


# The circles directories that services mount, also for a keyring switched on later: one that the release adds would
# otherwise be made by Docker, as root. Only with the release's own flag for it: an older stack-init (a ship back) would
# do all of its work. A failure stops the ship only where the keyring is on, which needs them.
CIRCLES_DIRS = ("if grep -q -e --circles-dirs scripts/stack-init.py && ! python3 scripts/stack-init.py --circles-dirs; then "
                "if grep -qx 'SUSLIK_KEYRING=on' config/instance.env; then exit 1; fi; "
                "echo 'ship: not every circles folder is there; they are needed before the keyring is switched on' >&2; fi")


def ship(target: str, target_dir: str, release: str | None, repo: str, dry_run: bool) -> int:
    with tempfile.TemporaryDirectory(prefix="suslik-exp-ship-") as tmp:
        if not release:
            out = subprocess.run(["gh", "release", "list", "-R", repo, "--limit", "100", "--json", "tagName,isDraft",
                                  "--jq", '[.[] | select(.isDraft | not) | .tagName | select(startswith("exp-"))][0]'],
                                 check=True, capture_output=True, text=True).stdout.strip()
            release = out or None
        if not release or not re.fullmatch(r"exp-\d+", release):
            print(f"ship: no experimental release ({release!r})", file=sys.stderr)
            return 1
        subprocess.run(["gh", "release", "download", release, "-R", repo, "-p", "images.lock", "-p", "SHA256SUMS",
                        "-p", "experimental.json", "-D", tmp], check=True)
        lock_bytes = open(os.path.join(tmp, "images.lock"), "rb").read()
        sums = open(os.path.join(tmp, "SHA256SUMS"), encoding="utf-8").read()
        meta = json.load(open(os.path.join(tmp, "experimental.json"), encoding="utf-8"))
        if not sums_ok(sums, "images.lock", lock_bytes) or not sums_ok(sums, "experimental.json", open(os.path.join(tmp, "experimental.json"), "rb").read()):
            print("ship: images.lock or experimental.json disagrees with SHA256SUMS", file=sys.stderr)
            return 1
        commit = meta.get("commit", "")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            print("ship: experimental.json names no commit", file=sys.stderr)
            return 1
        lock = lock_lines(lock_bytes.decode())
        d = shlex.quote(target_dir)
        # never during a live call of the main instance; the instance's own settings say which that is
        try:
            ssh(target, f"""set -euo pipefail; cd {d}
p="$(sed -n 's/^EXPERIMENTAL_OF_PROJECT=//p' config/instance.env)"; [ -n "$p" ] || {{ echo "no EXPERIMENTAL_OF_PROJECT" >&2; exit 1; }}
rc=0; docker exec "$p-suslik-gateway-1" suslik-admin live status >/dev/null 2>&1 || rc=$?
[ "$rc" != {LIVE_CALL} ] || {{ echo "a live call is on in the main instance: not now" >&2; exit 3; }}
git fetch -q origin "+refs/tags/{release}:refs/tags/{release}" experimental
[ "$(git rev-parse '{release}^{{commit}}')" = {commit} ] || {{ echo "{release} is not {commit}" >&2; exit 1; }}
# the front desk's room, by the release's own code from a copy beside the checkout: nothing here has changed yet
new="$(mktemp -d)"; trap 'rm -rf "$new"' EXIT
git archive {commit} config scripts stack | tar -x -C "$new"
if grep -q '^def front_desk_room' "$new/scripts/experimental.py"; then
  MYBOT_INSTANCE_ENV="$PWD/config/instance.env" MYBOT_CONFIG_DIR="$new/config" python3 "$new/scripts/experimental.py" front-desk --room
fi
git rev-parse HEAD > .git/experimental-prev-head
git checkout -q --detach {commit}
sed -i 's/^IMAGE_TAG=.*/IMAGE_TAG={release}/' config/instance.env
grep -qx 'IMAGE_TAG={release}' config/instance.env || echo 'IMAGE_TAG={release}' >> config/instance.env
""", dry_run)
        except subprocess.CalledProcessError as e:
            print(f"ship: {release} was not shipped (exit {e.returncode}): the reason is above", file=sys.stderr)
            return e.returncode
        want = ssh(target, f"cd {d} && scripts/stack config --images", dry_run, capture=True).stdout.split()
        prefix = f"ghcr.io/{repo.lower()}/"
        names = sorted({w[len(prefix):].split(":")[0] for w in want if w.startswith(prefix)})
        missing = [n for n in names if n not in lock]
        if missing:
            print(f"ship: {release} has no image for {', '.join(missing)}", file=sys.stderr)
            return 1
        cfg = os.path.join(tmp, "docker")
        os.makedirs(cfg)
        env = {**os.environ, "DOCKER_CONFIG": cfg}
        if not dry_run:
            token = subprocess.run(["gh", "auth", "token"], check=True, capture_output=True, text=True).stdout.strip()
            user = subprocess.run(["gh", "api", "user", "--jq", ".login"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["docker", "login", "ghcr.io", "-u", user, "--password-stdin"], input=token, text=True,
                           check=True, env=env, capture_output=True)
        # This machine's Docker may be the server's own (a workspace on the server): then the pull is the delivery, and
        # neither a copy over ssh nor the removal of "this machine's" copy is wanted (it would remove the server's).
        here = "" if dry_run else docker_id(None)
        same = bool(here) and here == docker_id(target)
        try:
            deliver(target, {f"{prefix}{name}:{release}": lock[name] for name in names}, same, dry_run, env)
        finally:
            if not dry_run:
                subprocess.run(["docker", "logout", "ghcr.io"], env=env, capture_output=True)
        # before anything starts, so that a failure leaves the instance as it runs
        ssh(target, f"set -euo pipefail; cd {d}; {CIRCLES_DIRS}", dry_run)
        # the gateway now; the graph through refresh-graph, behind the same live-call, snapshot, disk and memory guards
        ssh(target, f"set -euo pipefail; cd {d}; scripts/stack up -d --no-build --no-deps suslik-gateway", dry_run)
        # the keyring, where the instance has it on (SUSLIK_KEYRING=on): no network, its own sockets
        ssh(target, f"set -euo pipefail; cd {d}; if grep -qx 'SUSLIK_KEYRING=on' config/instance.env; then "
                    "scripts/stack up -d --no-build --no-deps keyring; fi", dry_run)
        # the front desk, where the instance has it on; a release from before this has no such command
        rc = 0
        try:
            ssh(target, f"set -euo pipefail; cd {d}; if grep -q '^def front_desk_room' scripts/experimental.py; then "
                        "python3 scripts/experimental.py front-desk; fi", dry_run)
        except subprocess.CalledProcessError as e:
            rc = e.returncode
            print(f"shipped {release}, but the front desk did not start (exit {rc}): the reason is above. The apps say it is "
                  "not reachable until it runs", file=sys.stderr)
        try:
            ssh(target, f"cd {d} && python3 scripts/experimental.py refresh-graph", dry_run)
        except subprocess.CalledProcessError as e:
            print(f"shipped {release}, but the graph did not start (refresh-graph exit {e.returncode}): see its log line above",
                  file=sys.stderr)
            return e.returncode
        if rc:
            return rc
        print(f"shipped {release} ({commit[:12]}) to {target}: {len(names)} images; back: experimental.py ship --release <the previous exp-N>")
    return 0


# ----------------------------------------------------------------------------- front-desk: the circles services

FRONT_DESK_PROFILE = "experimental-circles"
# Each service after those it calls: the way out, the model's path, desk-core, the day signer (no network), then what
# the world reaches.
FRONT_DESK = ("desk-egress", "desk-llm-proxy", "desk-llm", "desk-core", "day-signer", "desk-gate", "desk-edge")
FRONT_DESK_HEALTHY_S = 180
RELEASE_IMAGES_GB = 3         # what the pull of one release's images may add to Docker's disk, counted in full
COMPOSE_FILES = ("stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml")


def front_desk_on() -> bool:
    """As scripts/stack reads it: the profile named in COMPOSE_PROFILES, by commas, spaces or both."""
    return FRONT_DESK_PROFILE in get("COMPOSE_PROFILES").replace(",", " ").split()


def memory_caps(compose: str) -> dict[str, str]:
    """service -> its mem_limit as written, in a compose file (no YAML reader on the machine)."""
    out, service = {}, ""
    for line in compose[compose.find("\nservices:") + 1:].splitlines():
        if m := re.match(r"  ([a-z0-9-]+):(\s|$)", line):
            service = m[1]
        elif m := re.match(r"    mem_limit: (\S+)", line):
            out[service] = m[1]
    return out


def room_problem(caps: dict[str, str], available: int, disk: dict[str, int], floors: dict[str, int], images_gb: int) -> str | None:
    """None when the front desk, and a release's images where they are still to be pulled (images_gb), leave the machine
    its floors. The caps count in full, also while an older front desk runs. `disk`: free bytes where this instance writes (`data`) and where Docker does (`docker`);
    `floors`: those two and `memory`."""
    if uncapped := [s for s in FRONT_DESK if not re.fullmatch(r"\d+(\.\d+)?[bkmgBKMG]?", caps.get(s, ""))]:
        return f"no memory cap this check can read for {', '.join(uncapped)}"
    need = sum(mem_bytes(caps[s]) for s in FRONT_DESK)
    if available - need < floors["memory"]:
        return (f"{available / GB:.1f} GB of memory are available and the front desk may use {need / GB:.1f} GB, which "
                f"would leave the main instance less than {floors['memory'] / GB:.0f} GB")
    if disk["docker"] - images_gb * GB < floors["docker"]:
        images = f", and a release's images may take {images_gb} GB" if images_gb else ""
        return (f"{disk['docker'] / GB:.1f} GB are free where Docker keeps its data{images}, which would leave less than "
                f"{floors['docker'] / GB:.0f} GB")
    if disk["data"] < floors["data"]:
        return f"{disk['data'] / GB:.1f} GB are free where this instance writes, less than {floors['data'] / GB:.0f} GB"
    return None


def front_desk_room(images_gb: int) -> str | None:
    """room_problem of this machine now, for the release this script belongs to."""
    caps = {}
    for name in COMPOSE_FILES:
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            caps.update(memory_caps(f.read()))
    with open("/proc/meminfo", encoding="utf-8") as f:
        available = mem_available(f.read())
    docker_root = subprocess.run(["docker", "info", "-f", "{{.DockerRootDir}}"], capture_output=True, text=True).stdout.strip()
    floor = lambda key, default: int(float(get(key, default)) * GB)          # noqa: E731
    return room_problem(caps, available,
                        {"data": shutil.disk_usage(get("DATA_DIR")).free, "docker": shutil.disk_usage(docker_root or "/").free},
                        {"memory": floor("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "4"), "data": floor("EXPERIMENTAL_MIN_FREE_GB", "8"),
                         "docker": floor("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "5")}, images_gb)


def front_desk(dry_run: bool, room_only: bool = False) -> int:
    if not front_desk_on():
        print(f"front-desk: off (COMPOSE_PROFILES has no {FRONT_DESK_PROFILE}); nothing started")
        return 0
    problems = settings_problems(current_settings()) + [x for x in [settings.push_hosts_problem(get("DESK_PUSH_HOSTS"))] if x]
    if not problems and (why := front_desk_room(RELEASE_IMAGES_GB if room_only else 0)):
        problems = [why]
    if problems:
        for p in problems:
            log(f"front desk refused, nothing changed: {p}")
        return 1
    if room_only:
        return 0
    if dry_run:
        print(f"dry run: would make the front desk's directories, then start {' '.join(FRONT_DESK)}")
        return 0
    # before any of them starts: Docker would make a missing directory as root, and each reads its bearer at start
    if subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "stack-init.py"), "--front-desk"], cwd=ROOT).returncode:
        log("front desk not started: its directories are not in place (the reason is above)")
        return 1
    failed = [s for s in FRONT_DESK if stack("up", "-d", "--no-build", "--no-deps", s, check=False).returncode]
    end = time.time() + FRONT_DESK_HEALTHY_S
    failed += [s for s in FRONT_DESK if s not in failed and not wait_healthy(s, max(1, int(end - time.time())))]
    if failed:
        log(f"front desk: not healthy: {', '.join(failed)} (docker logs {container(failed[0])})")
        return 1
    log(f"front desk: {len(FRONT_DESK)} services healthy")
    return circles_app_path()


ENROL_SERVICE = "circles-enrol"          # the app path (frontdesk/circles_setup.py --app); scripts/installer.py's too


def circles_app_path() -> int:
    """CIRCLES_ENROL=app (written on the host only) and no genesis yet: circles-enrol, which lets the app set circles up
    on first use and ends once it is set up. Nothing otherwise."""
    if get("CIRCLES_ENROL") != "app" or os.path.exists(os.path.join(get("DATA_DIR"), "circles", "anchor", "genesis.cbor")):
        return 0
    # circles-setup has the same address while a login runs in a terminal: that login holds this lock and opens the
    # app path itself when it ends (scripts/installer.py circles_lock)
    lock = os.open(os.path.join(ROOT, "scripts"), os.O_RDONLY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"front desk: a set-up of circles is open in a terminal; it starts {ENROL_SERVICE} itself when it ends")
            return 0
        if stack("up", "-d", "--no-build", "--no-deps", ENROL_SERVICE, check=False).returncode or \
                not wait_healthy(ENROL_SERVICE, FRONT_DESK_HEALTHY_S):
            log(f"front desk: {ENROL_SERVICE} did not start, so the app cannot set circles up yet "
                f"(docker logs {container(ENROL_SERVICE)})")
            return 1
    finally:
        os.close(lock)
    log(f"front desk: circles is not set up yet; {ENROL_SERVICE} takes the app's set-up")
    return 0


# ----------------------------------------------------------------------------- asker-block: the machine's own Caddy

# desk-edge's loopback port when EXPERIMENTAL_ASKER_PORT is unset (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml)
ASKER_PORT_DEFAULT = "18794"
# The access log's directory: on /run, a tmpfs, so the log never reaches a disk or a backup (the circles design §13);
# systemd-tmpfiles makes it again after every boot.
ASKER_LOG_DIR = "/run/caddy-asker"
ASKER_TMPFILES = "/etc/tmpfiles.d/caddy-asker.conf"


def asker_tmpfiles_line() -> str:
    return f"d {ASKER_LOG_DIR} 0750 caddy caddy -"


def asker_host_block(name: str, port: str) -> str:
    """The machine's Caddy site for the asker host. It forwards the client's address as Caddy does by default
    (desk-edge trusts that one hop and counts each asker); it never trusts or rewrites a forwarded header itself. Its
    access log is kept as public-edge keeps its own: a roll at midnight, rolled files deleted after 120 h, so no entry
    is older than 7 days; never a query string, a fragment, a cookie, a referrer or a credential."""
    return f"""{name} {{
\trequest_body {{
\t\tmax_size 64KB
\t}}
\treverse_proxy 127.0.0.1:{port}
\tlog {{
\t\toutput file {ASKER_LOG_DIR}/asker-access.log {{
\t\t\troll_at 00:00
\t\t\troll_interval 24h
\t\t\troll_keep_for 120h
\t\t\troll_keep 7
\t\t\troll_size 6MiB
\t\t}}
\t\tformat filter {{
\t\t\trequest>uri regexp [?#].*$ ""
\t\t\trequest>headers>Cookie delete
\t\t\trequest>headers>Referer delete
\t\t\trequest>headers>Authorization delete
\t\t\tresp_headers>Set-Cookie delete
\t\t}}
\t}}
}}
"""


def asker_block(settings: dict[str, str]) -> tuple[str, str]:
    """(what to print, why not): the tmpfiles step and the block, from this instance's settings."""
    name = settings.get("ASKER_PUBLIC_NAME", "")
    if not name:
        return "", "ASKER_PUBLIC_NAME is not set: there is no asker host to proxy"
    port = settings.get("EXPERIMENTAL_ASKER_PORT") or ASKER_PORT_DEFAULT
    return (f"# {ASKER_TMPFILES}, then: sudo systemd-tmpfiles --create {ASKER_TMPFILES}\n{asker_tmpfiles_line()}\n\n"
            f"# the machine's Caddyfile\n{asker_host_block(name, port)}"), ""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="experimental.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check-settings")
    c.add_argument("compose_version", nargs="?", default="")
    r = sub.add_parser("refresh-graph")
    r.add_argument("--until", default=None, help="HH:MM: keep retrying a live call until then")
    r.add_argument("--dry-run", action="store_true")
    lb = sub.add_parser("label")
    lb.add_argument("--max-usd", type=float, default=None, help="this pass's budget (default CONTOUR_LABEL_RUN_USD)")
    lb.add_argument("--dry-run", action="store_true")
    se = sub.add_parser("seal")
    se.add_argument("--dry-run", action="store_true")
    for cmd in CRON:
        sub.add_parser(cmd).add_argument("--dry-run", action="store_true")
    sub.add_parser("trip-detect").add_argument("--dry-run", action="store_true")
    sub.add_parser("parts").add_argument("--dry-run", action="store_true")
    im = sub.add_parser("importance")
    im.add_argument("--first", default="", help="names of parts whose facts are scored first, comma-separated")
    im.add_argument("--dry-run", action="store_true")
    sub.add_parser("sort").add_argument("--dry-run", action="store_true")
    sub.add_parser("cron-block")
    sub.add_parser("accept-calendars")
    fd = sub.add_parser("front-desk")
    fd.add_argument("--dry-run", action="store_true")
    fd.add_argument("--room", action="store_true", help="only whether there is room for it; changes nothing")
    sub.add_parser("asker-block")
    s = sub.add_parser("ship")
    s.add_argument("--target", required=True)
    s.add_argument("--target-dir", required=True)
    s.add_argument("--release", default=None)
    s.add_argument("--repo", default="jagajaga/suslik")
    s.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "check-settings":
        problems = settings_problems(current_settings(), a.compose_version)
        for p in problems:
            print(f"experimental: {p}", file=sys.stderr)
        return 1 if problems else 0
    if a.cmd == "refresh-graph":
        return refresh_graph(a.until, a.dry_run)
    if a.cmd == "label":
        return label(a.max_usd, a.dry_run)
    if a.cmd == "seal":
        return seal(a.dry_run)
    if a.cmd in CRON:
        return circles_job(cron_mode(a.cmd), a.dry_run)
    if a.cmd == "trip-detect":
        return trip_detect(a.dry_run)
    if a.cmd == "parts":
        return parts(a.dry_run)
    if a.cmd == "importance":
        return importance(a.first, a.dry_run)
    if a.cmd == "sort":
        return sort(a.dry_run)
    if a.cmd == "accept-calendars":
        return accept_calendars()
    if a.cmd == "cron-block":
        problems = settings_problems(current_settings())
        if problems:
            print("\n".join(f"experimental: {p}" for p in problems), file=sys.stderr)
            return 1
        print(CRON_HOW + cron_block(ROOT, _real(get("DATA_DIR"))), end="")
        return 0
    if a.cmd == "front-desk":
        return front_desk(a.dry_run, a.room)
    if a.cmd == "asker-block":
        text, why = asker_block({**current_settings(), "ASKER_PUBLIC_NAME": get("ASKER_PUBLIC_NAME")})
        print(text or f"experimental: {why}", end="" if text else "\n", file=sys.stdout if text else sys.stderr)
        return 0 if text else 1
    return ship(a.target, a.target_dir, a.release, a.repo, a.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
