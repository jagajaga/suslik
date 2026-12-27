#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Nightly off-server backup of suslik's irreplaceable state, plus a real restore test.

    backup.py run            snapshot -> encrypted upload -> retention -> mirror -> restore test
    backup.py run --manual   Back up now (the apps' Backups page): snapshot -> upload -> mirror only; no retention,
                             prune or check, no restore test (the nightly run does those). A nightly run that finds a
                             manual one running waits for it instead of skipping the night.
    backup.py restore-test   restore the latest snapshot to a temp dir and prove it is usable
    backup.py init           create the bucket + restic repository (once)
    backup.py restic ARGS..  run restic against the repository (snapshots, ls, restore, ...)
    backup.py recover        record a backup that was killed mid-run as failed (hardened layout)
    backup.py plan           print what is backed up, left out, read back and waited for, as JSON
    backup.py copy ID        Copy now (the apps' Backups page): one copy that is on (scripts/backup_copies.py)

Where it goes: one restic repository (client-side AES-256 + Poly1305, content-defined dedup,
zstd) in a PRIVATE object storage bucket (BACKUP_REMOTE in config/instance.env), mirrored nightly
to a second rclone remote (BACKUP_MIRROR) so a second
provider holds a complete, independently restorable copy. The password lives only in
PASSWORD_FILE (mode 600) — and must ALSO be kept off-server by the owner (docs/BACKUP.md).

Consistency: the graph (Memgraph) is captured with an online `CREATE SNAPSHOT` after waiting for
every graph writer to finish, no downtime; the snapshot file is hard-linked into STAGING (same
disk, no copy) and the restore test boots a throwaway, network-less Memgraph from it and compares
counts. SQLite
databases are copied with the online backup API (WAL-safe); the live files are excluded. Feeder
watermarks are copied out of their root-owned docker volume. Everything else is read in place.

Two layouts (STACK_LAYOUT in config/instance.env). On the first host (legacy) restic, rclone and
docker are the host's own and the sources are that host's directories. On an installation made by
./install (hardened) this script runs inside the scheduler container: restic and rclone run in the
stack's `backup` container and the restore test in a `memgraph-restore` container
(stack/compose.yml), both started through the socket proxy; the sources are the checkout,
the vault and the data directory, and everything the backup itself writes is under DATA_DIR/backups.

What is backed up is the plan scripts/extension_gen.py generates from every description's `backup` block
(docs: the one extension standard, §9.1, §9.2), plus, on the legacy layout, the host's own extras in the instance
file config/rules/backup-extra.json (D35; config/rules/backup-extra.example.json shows the format), plus
LEGACY_PARTS below: the paths of the services that have no description yet, and the legacy layout's own places of
the described parts. SOURCES, EXCLUDES, RESTORE_SAMPLES, SQLITE_SCAN_ROOTS and GRAPH_WRITER_* are that plan's lists.

Results go to STATUS_FILE, which scripts/healthcheck.py turns into alerts. This script never
messages the owner itself: one alert channel, with dedupe and quiet hours, lives in the monitor.
Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import backup_copies  # noqa: E402  (the copies, the owner's add-ons; a half-done update without it backs up as before)
except ImportError:
    backup_copies = None
import connectors_registry  # noqa: E402
import extension_gen  # noqa: E402
import server_proof  # noqa: E402

HOME = os.path.expanduser("~")
PROJECT = settings.get("COMPOSE_PROJECT_NAME", "suslik")
REPO_DIR = settings.get("PROJECT_ROOT")
OBS = settings.get("OBSIDIAN_DIR")           # the data volume (~/obsidian may be a symlink to it)
BASE = f"{OBS}/bot-data/backups"             # data volume, never the 90%-full root disk
STAGING = f"{BASE}/staging"
RESTORE_DIR = f"{BASE}/restore-test"
CACHE_DIR = f"{BASE}/restic-cache"
STATE_DIR = f"{HOME}/.local/state/suslik"
STATUS_FILE = f"{STATE_DIR}/backup-status.json"
LOCK_FILE = f"{STATE_DIR}/backup.lock"
PASSWORD_FILE = f"{HOME}/.config/suslik/restic-password"
RESTIC = f"{HOME}/bin/restic"
RCLONE = f"{HOME}/bin/rclone"
BUCKET = settings.get("BACKUP_REMOTE")
REPOSITORY = f"rclone:{BUCKET}/restic"
MIRROR = settings.get("BACKUP_MIRROR")
HOSTNAME = settings.get("BACKUP_HOSTNAME")
TAG = "nightly"
RETENTION = {"keep-daily": 7, "keep-weekly": 4, "keep-monthly": 6}
PRUNE_WEEKDAY = 6                            # Sunday: prune + read a 10% sample of pack data

MEMGRAPH_CONTAINER = f"{PROJECT}-memgraph-1"
MEMGRAPH_IMAGE = "memgraph/memgraph:3.14.0@sha256:a732421217951066e42f5749111bc3d0c7b51b12c756be04850d4dafa84cc05e"
MEMGRAPH_DIR = f"{settings.get('DATA_DIR')}/memgraph"      # data/ (snapshots, wal), log/; never backed up as files
MEMGRAPH_SNAPSHOT = "memgraph.snapshot"
FEEDER_STATE_VOLUME = f"{PROJECT}_graphiti_feeder_state"
# Containers that write to the graph (the units and jobs are the plan's): the snapshot waits until none runs.
GRAPH_WRITER_CONTAINER_MARKERS = ("feeder", "-run-")   # compose `run` containers: link-people etc.
QUIET_WAIT_S = 45 * 60
MANUAL_QUIET_WAIT_S = 10 * 60      # Back up now: a daytime run waits less for the graph, then backs up without it
NIGHT_WAITS_FOR_MANUAL_S = 6 * 3600
# A feeder held by the memory cap waits between rounds with its job still running (scripts/feeder-guard.sh,
# feeder_again), for days when the week's cap is used up: it writes nothing meanwhile. It counts as quiet while its
# pause lasts at least this much longer, so the graph is not left out of every night's backup while it waits.
PAUSED_QUIET_MARGIN_S = 15 * 60
# What STAGING keeps between runs: the graph snapshot and its manifest (a night whose graph writers are busy backs
# up the previous snapshot again, with its counts). The SQLite copies and feeder watermarks are made anew each run
# and removed once restic holds them.
STAGING_KEEP = ("memgraph", "manifest.json")
DISK_RESERVE_BYTES = 2 * 1024 ** 3   # never staged into: the live databases share this disk

COUNT_QUERIES = {
    "entities": "MATCH (n:Entity) RETURN count(n)",
    "facts": "MATCH ()-[r:RELATES_TO]->() RETURN count(r)",
    "episodes": "MATCH (n:Episodic) RETURN count(n)",
    "nodes": "MATCH (n) RETURN count(n)",
    "relationships": "MATCH ()-[r]->() RETURN count(r)",
}

HARDENED = settings.get("STACK_LAYOUT", "legacy") == "hardened"
STACK = [os.path.join(REPO_DIR or os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "stack")]
if HARDENED:
    DATA_DIR = settings.get("DATA_DIR")
    VAULT_DIR = settings.get("VAULT_HOST_DIR")
    BASE = f"{DATA_DIR}/backups"                 # the only place the backup container may write
    STAGING = f"{BASE}/staging"
    RESTORE_DIR = f"{BASE}/restore-test"
    CACHE_DIR = f"{BASE}/restic-cache"
    STATE_DIR = os.environ.get("MYBOT_STATE_DIR") or f"{DATA_DIR}/home/.local/state/suslik"
    STATUS_FILE = f"{STATE_DIR}/backup-status.json"
    LOCK_FILE = f"{STATE_DIR}/backup.lock"
    PASSWORD_FILE = f"{BASE}/config/restic-password"
    RCLONE_CONF = f"{BASE}/config/rclone.conf"
    GRAPH_WRITER_CONTAINER_MARKERS = ("feeder", "-graph-tools-run-")
    # the key that opens the connectors' saved logins: the restore test checks the snapshot holds this very key
    VAULT_KEY = os.path.join(settings.get("STATE_DIR") or os.path.join(REPO_DIR or "", "state"),
                             "secrets", "connector-vault.key")
else:
    VAULT_KEY = ""

# The parts of the backup that are not described yet: {id: {layout: entry}}, an entry's paths templates over the
# instance's settings ({DATA_DIR}; one that is not set is empty). Shrink-only (tests/test_backup_plan.py): each
# migration deletes its service's key, the cut-over deletes the legacy layout's. For a described part (assistant,
# backup, connectors, media, suslik, vault, vault-history) an entry stands in for its description on that layout:
# the legacy host keeps them in today's places until the cut-over (§11.6). `whole-tree` is the trees the services
# without a description live in, backed up whole as today. entry: {sources, exclude, check: [[path, is]], sqlite}.
# On the legacy layout an entry whose settings are not all set is left out and fails the run (never "/.env").
LEGACY_PARTS = {
    "assistant": {"legacy": {"exclude": ["{PROJECT_ROOT}/openclaw/workspace/toolchain", "{PROJECT_ROOT}/openclaw/browser",
                                         "{PROJECT_ROOT}/openclaw/cache", "{PROJECT_ROOT}/openclaw/tmp",
                                         "{PROJECT_ROOT}/openclaw/npm"]}},
    "backup": {"legacy": {"sources": ["{HOME}/.config/rclone/rclone.conf"],     # the host's rclone, its remotes
                          "exclude": ["{OBSIDIAN_DIR}/bot-data/backups/restore-test",
                                      "{OBSIDIAN_DIR}/bot-data/backups/restic-cache"]}},
    "connectors": {"legacy": {}},
    "media": {"legacy": {"check": [["{OBSIDIAN_DIR}/bot-data/media/config/hmac.secret", "nonempty"],
                                   ["{OBSIDIAN_DIR}/bot-data/media/config/rclone.conf", "nonempty"]]}},
    "suslik": {"legacy": {"sources": ["{PROJECT_ROOT}", "{HOME}/.config/systemd/user"],   # the host's user units
                          "exclude": ["{PROJECT_ROOT}/.venv"],
                          "check": [["{PROJECT_ROOT}/secrets.env", "nonempty"],
                                    ["{PROJECT_ROOT}/graphiti-feeder/roster.json", "json"]],
                          "sqlite": ["{PROJECT_ROOT}"]}},
    "vault": {"legacy": {"exclude": ["{OBSIDIAN_DIR}/data/vault/.obsidian/workspace*", "{OBSIDIAN_DIR}/data/vault/.smart-env"]}},
    # the real directory: ~/.vault-snapshots.git is a link to it, and restic would store only the link
    "vault-history": {"legacy": {"sources": ["{OBSIDIAN_DIR}/bot-data/vault-snapshots.git"]}},
    # the Meetings service: MEETING_SYNC_DATA, its deploy folder (MEETING_SYNC_FOLDER, plan_settings) with its .env
    # and its Android signing key (losing it means no app updates)
    "meetings": {"legacy": {"sources": ["{MEETING_SYNC_DATA}", "{MEETING_SYNC_FOLDER}/.env", "{MEETING_SYNC_FOLDER}/keystore"],
                            "exclude": ["{MEETING_SYNC_DATA}/incoming", "{MEETING_SYNC_DATA}/app"],   # uploads (in the vault), the APK
                            "check": [["{MEETING_SYNC_FOLDER}/.env", "nonempty"], ["{MEETING_SYNC_DATA}/voices/bank.json", "json"],
                                      ["{MEETING_SYNC_FOLDER}/keystore/meetingsync.jks", "nonempty"]],
                            "sqlite": ["{MEETING_SYNC_DATA}"]}},
    "sync": {"legacy": {"exclude": ["{OBSIDIAN_DIR}/data/couchdb"]}},                   # LiveSync's replica of the vault
    # media already encrypted in the media store
    "telegram": {"legacy": {"exclude": ["{OBSIDIAN_DIR}/telegram-backup/data/media", "{OBSIDIAN_DIR}/telegram-backup/data/media-stage",
                                        "{OBSIDIAN_DIR}/telegram-backup/logs"],
                            "check": [["{OBSIDIAN_DIR}/telegram-backup/config/state.json", "json"]],
                            "sqlite": ["{OBSIDIAN_DIR}/telegram-backup"]},
                 "hardened": {"exclude": ["{TELEGRAM_BACKUP_DIR}/data/media", "{TELEGRAM_BACKUP_DIR}/data/media-stage",
                                          "{TELEGRAM_BACKUP_DIR}/logs"],
                              "check": [["{TELEGRAM_BACKUP_DIR}/config/state.json", "json"]]}},
    "whatsapp": {"legacy": {"exclude": ["{OBSIDIAN_DIR}/whatsapp-importer-data/backups/*/Media",
                                        "{OBSIDIAN_DIR}/whatsapp-importer-data/backups/*/thumbnails"],
                            "sqlite": ["{OBSIDIAN_DIR}/whatsapp-importer-data"]},
                 "hardened": {"exclude": ["{WHATSAPP_DATA_DIR}/backups/*/Media", "{WHATSAPP_DATA_DIR}/backups/*/thumbnails"]}},
    "whole-tree": {"legacy": {"sources": ["{OBSIDIAN_DIR}"],
                              "exclude": ["{OBSIDIAN_DIR}/.claude", "{OBSIDIAN_DIR}/lightrag/data"],   # lightrag: retired
                              "sqlite": ["{OBSIDIAN_DIR}/bot-data"]},
                   "hardened": {"sources": ["{DATA_DIR}"], "sqlite": ["{DATA_DIR}"]}},
}

EXTRA_FILE = "backup-extra.json"
EXTRA_KEYS = ("sources", "exclude", "check", "sqlite")       # the extras file's fields: paths, and checks of paths
EXTRA_CHECKS = ("json", "sqlite", "nonempty")


def rules_dir() -> str:
    return str(settings.rules_dir())


def read_extra(rules: str, home: str, name: str = EXTRA_FILE) -> tuple[dict | None, str | None]:
    """The host's own additions (D35): {sources, exclude, check: [[path, is]], sqlite} from `rules`/`name`, ~ being
    `home`, and None. No file: (None, None), there are none. One that cannot be read: None and why. Paths only, each
    absolute."""
    path = os.path.join(rules, name)
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        return None, f"{path} cannot be read as JSON ({e.__class__.__name__}): its extras are not backed up"

    def expand(p) -> str:
        if not isinstance(p, str) or not p:
            raise ValueError(f"{json.dumps(p)} is not a path")
        p = home + p[1:] if p == "~" or p.startswith("~/") else p
        if not p.startswith("/"):
            raise ValueError(f"{p} is not an absolute path (or one under ~/)")
        if ".." in p.split("/"):
            raise ValueError(f"{p} has a .. in it")
        return p
    try:
        if not isinstance(doc, dict):
            raise ValueError("it is not an object")
        unknown = sorted(set(doc) - set(EXTRA_KEYS))
        if unknown:
            raise ValueError(f"{', '.join(unknown)} is not one of {', '.join(EXTRA_KEYS)}")
        out = {key: [expand(p) for p in doc.get(key, [])] for key in EXTRA_KEYS if key != "check"}
        out["check"] = []
        for c in doc.get("check", []):
            if not isinstance(c, dict) or c.get("is") not in EXTRA_CHECKS:
                raise ValueError(f"a check is {{\"path\", \"is\"}} with is one of {', '.join(EXTRA_CHECKS)}, "
                                 f"not {json.dumps(c)}")
            out["check"].append([expand(c.get("path")), c["is"]])
    except (ValueError, TypeError, AttributeError) as e:
        return None, f"{path}: {e}; its extras are not backed up"
    return out, None


def plan_settings(values: dict | None = None) -> dict:
    """The settings the plan resolves locations over: `values`, else instance.env with the environment winning and
    HOME. A path's trailing / is dropped; MEETING_SYNC_FOLDER is the folder MEETING_SYNC_DATA is in (the Meetings
    deploy folder, its .env and keystore beside the data)."""
    values = dict({**settings.load(), **os.environ, "HOME": HOME} if values is None else values)
    for k, v in values.items():
        if isinstance(v, str) and v.startswith("/") and len(v) > 1:
            values[k] = v.rstrip("/") or "/"
    if values.get("MEETING_SYNC_DATA"):
        values["MEETING_SYNC_FOLDER"] = os.path.dirname(values["MEETING_SYNC_DATA"])
    return values


def _settings_named(entry: dict) -> set[str]:
    import string
    texts = [p for key in ("sources", "exclude", "sqlite") for p in entry.get(key, [])] + \
        [p for p, _ in entry.get("check", [])]
    return {name for t in texts for _, name, _, _ in string.Formatter().parse(t) if name}


def _legacy_parts(layout: str, values: dict, problems: list[str]) -> dict:
    """LEGACY_PARTS as the plan reads it. On the legacy layout an entry naming a setting that is not set is left
    out (its paths would be wrong, such as /.env) and said in `problems`, which fails the run."""
    if layout != "legacy":
        return LEGACY_PARTS
    out = {}
    for pid, layouts in LEGACY_PARTS.items():
        entry = layouts.get(layout)
        unset = sorted(n for n in _settings_named(entry or {}) if not values.get(n))
        if unset:
            problems.append(f"{pid}: {', '.join(unset)} is not set in config/instance.env, so its paths are not known")
            out[pid] = {**layouts, layout: {}}
        else:
            out[pid] = layouts
    return out


def refused_problems(cat) -> list[str]:
    """The descriptions left out of `cat` that the backup needs: every refused platform part, and every refused
    catalog or destination description whose own file has a backup block (or cannot be read as JSON to tell)."""
    out = []
    for r in cat.refusals:
        if r.place not in ("platform", "catalog", "destination"):
            continue
        needed = r.place == "platform"
        if not needed:
            try:
                with open(r.path or "", encoding="utf-8") as f:
                    doc = json.load(f)
                needed = not isinstance(doc, dict) or "backup" in doc
            except (OSError, ValueError):
                needed = True
        if needed:
            out.append(f"the description {r.place}/{r.name} is left out ({r.reason})")
    return out


def lists(values: dict, home: str, cat, rules: str) -> dict:
    """What is backed up on this installation: the plan of its layout from the descriptions in `cat`, the host's
    own additions in `rules` (legacy layout) and LEGACY_PARTS, as {sources, excludes, samples, sqlite_roots,
    writer_jobs, writer_units} plus problems (why the plan cannot be trusted; any fails the run)."""
    values = plan_settings(values)
    layout = "hardened" if values.get("STACK_LAYOUT", "legacy") == "hardened" else "legacy"
    problems: list[str] = []
    extra, problem = read_extra(rules, home) if layout == "legacy" else (None, None)
    if problem:
        problems.append(problem)
    legacy = _legacy_parts(layout, values, problems)
    plan = extension_gen.backup_plan(cat, layout=layout, settings=values, extra=extra).merged_with_legacy(layout, legacy)
    excludes = list(plan.excludes)
    bucket = values.get("BACKUP_REMOTE", "")
    if layout == "hardened" and bucket.startswith("/"):
        excludes.append(bucket)                  # a repository on this disk is the backup's own, as data:backups/repo
    return {"sources": plan.sources, "excludes": excludes, "samples": [tuple(s) for s in plan.samples],
            "sqlite_roots": plan.sqlite_roots, "writer_jobs": plan.writer_jobs, "writer_units": plan.writer_units,
            "problems": problems}


_CATALOGUE = connectors_registry.catalogue(connectors_registry.Roots())
_LISTS = lists(plan_settings(), HOME, _CATALOGUE, rules_dir())
SOURCES = _LISTS["sources"]
EXCLUDES = _LISTS["excludes"]
RESTORE_SAMPLES = _LISTS["samples"]        # checked by the restore test (hardened: when the manifest lists them)
SQLITE_SCAN_ROOTS = _LISTS["sqlite_roots"]
GRAPH_WRITER_JOBS = tuple(_LISTS["writer_jobs"])
GRAPH_WRITER_UNITS = tuple(_LISTS["writer_units"])
PLAN_PROBLEMS = _LISTS["problems"] + refused_problems(_CATALOGUE)
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
SQLITE_MAGIC = b"SQLite format 3\x00"


# ----------------------------------------------------------------------------- pure helpers

def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%F %T}] {msg}", flush=True)


def retention_args(weekday: int) -> list[str]:
    args = ["forget", "--host", HOSTNAME, "--tag", TAG, "--group-by", "host,tags"]
    for k, v in RETENTION.items():
        args += [f"--{k}", str(v)]
    if weekday == PRUNE_WEEKDAY:
        args.append("--prune")
    return args


def check_args(weekday: int) -> list[str]:
    return ["check", "--read-data-subset=10%"] if weekday == PRUNE_WEEKDAY else ["check"]


def staged_name(path: str) -> str:
    """Stable flat file name for a staged copy of `path` (no collisions across roots)."""
    return path.strip("/").replace("/", "__")


def is_excluded_dir(path: str, excludes: list[str]) -> bool:
    name = os.path.basename(path)
    for ex in excludes:
        if ex.startswith("/"):
            if path == ex or path.startswith(ex + "/") or ("*" in ex and fnmatch.fnmatch(path, ex)):
                return True
        elif name == ex:
            return True
    return False


def find_sqlite(roots: list[str], excludes: list[str]) -> list[str]:
    """Live SQLite databases under `roots` (by suffix AND magic header), skipping excluded dirs."""
    found = []
    for root in roots:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not is_excluded_dir(os.path.join(d, x), excludes)]
            for f in files:
                if not f.endswith(SQLITE_SUFFIXES):
                    continue
                p = os.path.join(d, f)
                try:
                    with open(p, "rb") as fh:
                        if fh.read(16) == SQLITE_MAGIC:
                            found.append(p)
                except OSError:
                    continue
    return sorted(set(found))


def sqlite_excludes(dbs: list[str]) -> list[str]:
    """The live DB files (and their WAL/SHM/journal) are replaced by the staged online copies."""
    out = []
    for db in dbs:
        out += [db, db + "-wal", db + "-shm", db + "-journal"]
    return out


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compare_counts(expected: dict, actual: dict) -> list[str]:
    return [f"{k}: expected {expected[k]}, restored {actual.get(k)}"
            for k in sorted(expected) if actual.get(k) != expected[k]]


def compare_checksums(manifest: dict, root: str) -> list[str]:
    problems = []
    for rel, digest in sorted(manifest.items()):
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            problems.append(f"missing {rel}")
        elif sha256(p) != digest:
            problems.append(f"checksum mismatch {rel}")
    return problems


def check_sample(path: str, kind: str) -> str | None:
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return f"missing or empty {path}"
    if kind == "json":
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
        except (OSError, ValueError) as e:
            return f"unparseable JSON {path}: {e}"
    return None


def parse_cypher_counts(out: str) -> int:
    """mgconsole --output-format=csv prints a header line then the value (quotes already removed)."""
    lines = [x.strip() for x in out.strip().splitlines() if x.strip()]
    return int(lines[-1])


# ----------------------------------------------------------------------------- side effects

def run(cmd: list[str], *, check: bool = True, timeout: int | None = None,
        capture: bool = False, env: dict | None = None, stdin=None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, timeout=timeout, text=True, env=env, stdin=stdin,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def restic_env() -> dict:
    env = dict(os.environ)
    env.update({"RESTIC_REPOSITORY": REPOSITORY, "RESTIC_PASSWORD_FILE": PASSWORD_FILE,
                "RESTIC_CACHE_DIR": CACHE_DIR, "RESTIC_PACK_SIZE": "32",
                "RESTIC_PROGRESS_FPS": "0.0167"})   # one progress line a minute in the journal
    return env


def in_stack(service: str, *argv: str, detach_as: str = "", conf: str | None = None) -> list[str]:
    """The command that runs `argv` in one of this stack's run-on-demand containers. From the
    scheduler it goes through the socket proxy, which accepts it because compose gives the
    container this project's label, the service's mounts and no extra privilege. `conf`: another
    rclone config for this one call (a copy's run config, scripts/backup_copies.py), under DATA_DIR/backups."""
    flags = ["-d", "--name", detach_as] if detach_as else ["--rm", "-T"]
    if service == "backup":     # from the loader this script uses, not from compose's reading of the file
        flags += ["-e", f"RESTIC_REPOSITORY={REPOSITORY}"]
        if conf:
            flags += ["-e", f"RCLONE_CONFIG={conf}"]
    return [*STACK, "run", *flags, service, *argv]


def restic(args: list[str], *, capture: bool = False, timeout: int | None = None,
           check: bool = True, conf: str | None = None) -> subprocess.CompletedProcess:
    if HARDENED:        # repository, password file and cache are the backup service's environment
        return run(in_stack("backup", "restic", *args, conf=conf), capture=capture, timeout=timeout, check=check)
    cmd = [RESTIC, "-o", f"rclone.program={RCLONE}", *args]
    return run(cmd, capture=capture, timeout=timeout, env=restic_env(), check=check)


def rclone(args: list[str], conf: str | None = None, **kw) -> subprocess.CompletedProcess:
    return run(in_stack("backup", "rclone", *args, conf=conf) if HARDENED else [RCLONE, *args], **kw)


MIRROR_DELETE_FLOOR = 500       # files the mirror may lose in one sync, whatever its size
MIRROR_DELETE_SHARE = 0.25      # ... or this share of the files it holds, if that is more


def max_delete_for(mirror_files: int) -> int:
    """How many files one mirror sync may delete. A prune legitimately removes old packs, and
    two prunes in a row removed ~2200 at once, past any fixed limit. The limit grows with the
    mirror instead, so a source that is empty or wrong (it would delete most of the mirror)
    still trips rclone's --max-delete and the mirror is kept."""
    return max(MIRROR_DELETE_FLOOR, int(mirror_files * MIRROR_DELETE_SHARE))


def mirror_max_delete(target: str | None = None, conf: str | None = None) -> int:
    """--max-delete for this run, from the mirror's own file count (one listing, no transfer).
    If the mirror cannot be counted (absent, unreachable), the floor applies."""
    r = rclone(["size", "--json", target or MIRROR], conf=conf, check=False, timeout=1800, capture=True)
    try:
        count = int(json.loads(r.stdout)["count"]) if r.returncode == 0 else 0
    except (ValueError, KeyError, TypeError):
        count = 0
    return max_delete_for(count)


# The mirror guard (docs/modules/backup.md, "The second copy"): rclone sync deletes what the source doesn't have,
# so it may only run onto this repository, a new place, or this repository's unfinished first copy.
RESTIC_DIRS = ("data", "index", "keys", "locks", "snapshots")   # restic's repository layout (its own fixed names)
_HEX64 = r"[0-9a-f]{64}"
RESTIC_NAME = re.compile(rf"^(config|{RESTIC_DIRS[0]}/[0-9a-f]{{2}}/{_HEX64}|({'|'.join(RESTIC_DIRS[1:])})/{_HEX64})$")
RESTIC_TOP = {"config", *(f"{d}/" for d in RESTIC_DIRS)}
MIRROR_CHECK_TIMEOUT = 600
MIRROR_WAY_OUT = "Nothing was copied or deleted there. Empty that folder or point BACKUP_MIRROR elsewhere."
COPY_WAY_OUT = "Nothing was copied or deleted there. Empty that folder, or remove this copy and add it with another folder."


def tolerated(name: str) -> bool:
    """Leftovers that don't make a place someone else's: lost+found at the top of a fresh disk, and rclone's
    temporary "<restic name>[.<hex>].partial" of a copy that was killed (rclone 1.63+)."""
    n = name.rstrip("/")
    if n == "lost+found":
        return True
    stem = re.sub(r"(\.[0-9a-f]{1,16})?\.partial$", "", n)
    return stem != n and bool(RESTIC_NAME.match(stem))


def mirror_is_local(mirror: str) -> bool:
    """A plain folder ("/mnt/disk/restic"), not an rclone remote ("dropbox:backup")."""
    return mirror.startswith("/") or ":" not in mirror.split("/", 1)[0]


def _lsf_with(path: str, *extra: str, conf: str | None = None) -> tuple[int, list[str]]:
    r = rclone(["lsf", path, *extra], conf=conf, check=False, timeout=MIRROR_CHECK_TIMEOUT, capture=True)
    return r.returncode, [n for n in (r.stdout or "").splitlines() if n.strip()]


def _repo_id(repository: str | None, conf: str | None = None) -> tuple[int, str | None]:
    """restic's own id of a repository (kept through format upgrades), read with this backup's password and no lock.
    None: the source (this backup's repository)."""
    args = (["-r", f"rclone:{repository}"] if repository else []) + ["--no-lock", "--no-cache", "cat", "config"]
    r = restic(args, check=False, capture=True, timeout=MIRROR_CHECK_TIMEOUT, conf=conf if repository else None)
    if r.returncode != 0:
        return r.returncode, None
    try:
        return 0, json.loads(r.stdout)["id"]
    except (ValueError, KeyError, TypeError):
        return 1, None


def check_mirror(target: str | None = None, conf: str | None = None, way_out: str = MIRROR_WAY_OUT) -> tuple[str, str]:
    """(state, reason) before the nightly sync: "ok" (this repository), "new" (empty, missing, or this repository's
    unfinished first copy): sync; "refused" (another backup or other files) or "unchecked" (couldn't tell): no sync.
    Any failure or timeout is "unchecked", never a sync. `target`: BACKUP_MIRROR unless a copy's place is given
    (scripts/backup_copies.py), read through its run config `conf`."""
    try:
        return _check_mirror(target or MIRROR, conf, way_out)
    except Exception as e:  # noqa: BLE001 - a hung or broken check must never fail the backup or allow a sync
        return "unchecked", f"Couldn't check the second copy ({type(e).__name__}); it is tried again next night."


def _check_mirror(target: str, conf: str | None, way_out: str) -> tuple[str, str]:
    def _lsf(path: str, *extra: str) -> tuple[int, list[str]]:
        return _lsf_with(path, *extra, conf=conf)

    if HARDENED and mirror_is_local(target) and not os.path.abspath(target).startswith(BASE.rstrip("/") + "/"):
        return "refused", (f"A folder outside {BASE} isn't reachable from the backup container, so nothing was really "
                           "copied there. Use an rclone remote for BACKUP_MIRROR (docs/modules/backup.md).")
    rc, top = _lsf(target, "--max-depth", "1")
    if rc == 3:
        return "new", "A new second copy: it is made now."
    if rc != 0:
        return "unchecked", f"Couldn't list the second copy (rclone exit {rc}); it is tried again next night."
    top = [n for n in top if not tolerated(n)]
    if not top:
        return "new", "A new second copy: it is made now."
    other = [n for n in top if n not in RESTIC_TOP]
    if other:
        return "refused", f"The second copy's folder holds other files ({', '.join(sorted(other)[:3])}). {way_out}"
    rc, keys = _lsf(f"{target}/keys", "--files-only") if "keys/" in top else (0, [])
    if rc not in (0, 3):
        return "unchecked", f"Couldn't list the second copy's keys (rclone exit {rc}); it is tried again next night."
    if keys and "config" in top:
        rc_m, mirror_id = _repo_id(target, conf)
        if rc_m in (10, 12) or (rc_m == 0 and mirror_id is None):
            return "refused", f"The second copy is a different backup, which this backup's password doesn't open. {way_out}"
        if rc_m != 0:
            return "unchecked", f"Couldn't open the second copy (restic exit {rc_m}); it is tried again next night."
        rc_s, source_id = _repo_id(None)
        if rc_s != 0 or not source_id:
            return "unchecked", f"Couldn't read this backup's own id (restic exit {rc_s}); it is tried again next night."
        if mirror_id != source_id:
            return "refused", f"The second copy is a different backup (another repository id). {way_out}"
        return "ok", "The second copy is this backup."
    # No keys yet (an interrupted first copy: rclone copies config and data/ before keys/), or keys without config.
    rc, files = _lsf(target, "--files-only", "-R", *[a for d in RESTIC_DIRS for a in ("--include", f"/{d}/**")], "--include", "/config")
    if rc != 0:
        return "unchecked", f"Couldn't list the second copy (rclone exit {rc}); it is tried again next night."
    odd = [n for n in files if not RESTIC_NAME.match(n) and not tolerated(n)]
    if odd:
        return "refused", f"The second copy's folder holds files that aren't this backup's ({', '.join(sorted(odd)[:3])}). {way_out}"
    if keys:
        rc, source_keys = _lsf(f"{BUCKET}/restic/keys", "--files-only")
        if rc != 0:
            return "unchecked", f"Couldn't list this backup's keys (rclone exit {rc}); it is tried again next night."
        if not set(keys) <= set(source_keys):
            return "refused", f"The second copy holds keys of a different backup. {way_out}"
    return "new", "The second copy's first run didn't finish: it is completed now."


def _config_hash(root: str, conf: str | None = None) -> str | None:
    """SHA-1 of a repository's config as downloaded (config is binary, and not every backend keeps the same hash)."""
    r = rclone(["hashsum", "sha1", "--download", f"{root}/config"], conf=conf, check=False, timeout=MIRROR_CHECK_TIMEOUT,
               capture=True)
    return (r.stdout or "").split()[0] if r.returncode == 0 and (r.stdout or "").strip() else None


def mirror_config_in_step(target: str | None = None, conf: str | None = None) -> None:
    """After an id match: a format upgrade rewrites config at the same size, which --size-only never copies; the
    mirror then doesn't open. Copy it when it differs."""
    target = target or MIRROR
    src = _config_hash(f"{BUCKET}/restic", conf)
    if src and _config_hash(target, conf) != src:
        rclone(["copyto", f"{BUCKET}/restic/config", f"{target}/config"], conf=conf, check=False,
               timeout=MIRROR_CHECK_TIMEOUT)


# ── copies: the owner's own add-ons (scripts/backup_copies.py, docs/modules/backup.md "Copies of your backup") ──
COPIES_LOCK = "copies.lock"      # its own: a copy never holds the backup's lock, so a long first copy never costs a night


def copy_records(st: dict) -> list[dict]:
    """The copies' records (hardened layout only). One that can't be read is said in the status and alerted on, and
    no copy runs this time: never a guess at which are on."""
    if not HARDENED or backup_copies is None:
        return []
    try:
        copies = backup_copies.load(DATA_DIR)["copies"]
    except (OSError, ValueError) as e:
        st["copies_error"] = f"The list of copies couldn't be read ({type(e).__name__}); no copy was made this time."
        log(st["copies_error"])
        return []
    st.pop("copies_error", None)
    return copies


def legacy_mirror_off(copies: list[dict]) -> bool:
    """BACKUP_MIRROR is not synced: unset on the standard layout, or adopted as a copy (an instance.env read before
    adopt cleared it), which then syncs it once, as that copy."""
    if MIRROR and any(c.get("adoptedFrom") == MIRROR for c in copies):
        log("BACKUP_MIRROR is one of the copies now (adopted); it is copied there once, as that copy")
        return True
    return HARDENED and not MIRROR


def copies_lock(wait: bool = False):
    """The copies' lock file, held; None when another run holds it (and `wait` is False)."""
    import fcntl
    os.makedirs(STATE_DIR, exist_ok=True)
    f = open(os.path.join(STATE_DIR, COPIES_LOCK), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        f.close()
        return None
    return f


class CopyProblem(Exception):
    def __init__(self, state: str, why: str):
        super().__init__(why)
        self.state = state


def copy_place(rec: dict) -> tuple[str, "backup_copies.RunConf | None"]:
    """(where rclone copies to, the run config it reads or None for a folder). Raises CopyProblem."""
    rc, repo_id = _repo_id(None)
    if rc != 0 or not repo_id:
        raise CopyProblem("unchecked", "This backup's own id couldn't be read; the copy is tried again next night.")
    dest = backup_copies.target(rec, DATA_DIR, repo_id)
    if backup_copies.is_local(rec):
        return dest, None
    if backup_copies.read_conf(DATA_DIR, rec["id"]) is None:
        raise CopyProblem("unchecked", "Its sign-in is missing on the server: remove this copy and add it again.")
    return dest, backup_copies.run_config(DATA_DIR, RCLONE_CONF, rec["id"])


def run_copy(st: dict, rec: dict) -> dict:
    """One copy: the mirror guard on its place, then the same byte mirror as BACKUP_MIRROR's. Its result goes to
    st["copies"][id]; a failure never raises (it never fails the backup or another copy)."""
    t0 = time.time()
    prev = st.setdefault("copies", {}).get(rec["id"]) or {}
    out = {k: prev[k] for k in ("lastOk",) if k in prev}
    conf = None
    try:
        dest, conf = copy_place(rec)
        state, why = check_mirror(dest, conf, COPY_WAY_OUT)
        if state == "refused" and rec.get("adoptedFrom") and "another repository id" in why:
            why = ("Backups now go to a new place, so this copy holds the old backup. Remove it and add a copy again "
                   "to copy the new one.")
        m = subprocess.CompletedProcess([], 1, "", "")
        if state in ("ok", "new"):
            if state == "ok":
                try:
                    mirror_config_in_step(dest, conf)
                except Exception:  # noqa: BLE001 - the sync below still runs
                    pass
            m = rclone(["sync", f"{BUCKET}/restic", dest, "--size-only", "--transfers", "4", "--tpslimit", "10",
                        "--max-delete", str(mirror_max_delete(dest, conf)), "--stats-one-line", "-q"],
                       conf=conf, check=False, timeout=4 * 3600, capture=True)
            if m.returncode != 0:
                why = "The copy didn't finish; it is tried again next night."
        ok = state in ("ok", "new") and m.returncode == 0
        out.update(state=state, why=why, lastRun={"at": int(time.time()), "ok": ok})
        if ok:
            out["lastOk"] = int(time.time())
        elif m.stderr:
            out["error"] = (m.stderr or "")[-600:]
    except CopyProblem as e:
        out.update(state=e.state, why=str(e), lastRun={"at": int(time.time()), "ok": False})
    except Exception as e:  # noqa: BLE001 - one copy never fails the backup
        out.update(state="unchecked", why=f"The copy couldn't run ({type(e).__name__}); it is tried again next night.",
                   lastRun={"at": int(time.time()), "ok": False})
    finally:
        if conf:
            try:
                backup_copies.writeback(DATA_DIR, conf)
            except OSError as e:
                log(f"copy {rec['id']}: its refreshed sign-in couldn't be kept ({type(e).__name__})")
    out["seconds"] = round(time.time() - t0)
    st["copies"][rec["id"]] = out
    COPIES_RUN_HERE.add(rec["id"])
    log(f"copy {rec['id']}: {out['state']}, {'copied' if out['lastRun']['ok'] else 'not copied'}")
    return out


def run_copies(st: dict, copies: list[dict], stats: dict) -> None:
    """Step 5's copies, each one that is on, in the order they were made. When a Copy now holds the copies' lock,
    tonight's copies are left to it (the next night copies as usual): the backup never waits for a copy."""
    on = [c for c in copies if c.get("state") == "on"]
    if not on:
        return
    lock = copies_lock()
    if lock is None:
        log("a Copy now is running; tonight's copies are left to it")
        stats["copies"] = "left to a Copy now"
        return
    try:
        for rec in on:
            stats.setdefault("copies", {})[rec["id"]] = run_copy(st, rec)["state"]
    finally:
        lock.close()


def cmd_copy(cid: str) -> int:
    """Copy now (the Backups page), also the first copy after a copy is turned on: one copy that is on, the same steps
    as the night's, under the copies' lock only (never the backup's: the night's backup runs as usual beside it)."""
    if not (HARDENED and BUCKET):
        log("copies need the standard layout and BACKUP_REMOTE")
        return 1
    ensure_dirs()
    lock = copies_lock()
    if lock is None:
        log("another copy is running; Copy now exits")
        return 75
    try:
        st = load_status()
        rec = next((c for c in copy_records(st) if c["id"] == cid), None)
        if rec is None or rec.get("state") != "on":
            log(f"no copy {cid} that is on")
            return 1
        mark_copy(cid, running=True)
        out = run_copy({"copies": {cid: (load_status().get("copies") or {}).get(cid) or {}}}, rec)
        save_copy(cid, out)
        return 0 if out["lastRun"]["ok"] else 1
    finally:
        lock.close()


def mark_copy(cid: str, running: bool) -> None:
    st = load_status()
    c = st.setdefault("copies", {}).setdefault(cid, {})
    COPIES_RUN_HERE.add(cid)
    if running:
        c["runningSince"] = int(time.time())
    else:
        c.pop("runningSince", None)
    save_status(st)


def save_copy(cid: str, out: dict) -> None:
    """A Copy now's result into the status, read again first: the night's backup may have written it meanwhile."""
    COPIES_RUN_HERE.add(cid)
    st = load_status()
    st.setdefault("copies", {})[cid] = out
    save_status(st)


def cmd_copy_signin(cid: str) -> int:
    """Start a copy's sign-in container (stack/backup/copy-signin.sh), detached: the connector service follows it
    through its mailbox. Prints nothing of the sign-in."""
    v = backup_copies.load(DATA_DIR)
    rec = backup_copies.find(v, cid)
    kind = backup_copies.KINDS.get(rec["kind"]) if rec else None
    if not kind or kind["signin"] != "rclone" or rec.get("state") != "new":
        log("no copy that is waiting for a sign-in")
        return 1
    return start_signin(f"copy-signin-{cid}", os.path.join(backup_copies.config_dir(DATA_DIR), backup_copies.CONF_DIR, f"{cid}.signin"), kind)


def cmd_cloud_signin(place: str, backend: str) -> int:
    """The same for an add-on that reads a storage service (scripts/cloud_signin.py): no copy, only its sign-in."""
    kind = backup_copies.KINDS.get(backend)
    box = os.path.join(backup_copies.config_dir(DATA_DIR), backup_copies.CLOUD_DIR, place)
    if not kind or kind["signin"] != "rclone" or "/" in place or not os.path.isdir(box):
        log("no sign-in of that name is waiting")
        return 1
    return start_signin(f"cloud-signin-{place}", box, kind)


def start_signin(name: str, box: str, kind: dict) -> int:
    name = f"{PROJECT}-{name}"
    run(["docker", "rm", "-f", name], check=False, capture=True, timeout=60)
    script = backup_copies.signin_script(REPO_DIR)
    argv = in_stack("backup", "sh", script, box, kind["backend"], *kind["flags"], detach_as=name)
    argv.insert(argv.index("-d") + 1, "--rm")
    r = run(argv, check=False, capture=True, timeout=120)
    return 0 if r.returncode == 0 else 1


def cmd_copy_check(cid: str) -> int:
    """Before a copy is turned on: which account it signed in to, and what the mirror guard says of its place. One
    line `COPYCHECK {json}` for the connector service: verdict, why (ours), account (full: it is shown to the owner
    only), never rclone's own text."""
    rec = backup_copies.find(backup_copies.load(DATA_DIR), cid)
    if rec is None:
        return 1
    out: dict = {}
    conf = None
    try:
        dest, conf = copy_place(rec)
        if conf:
            r = rclone(["config", "userinfo", "--json", f"{cid}:"], conf=conf, check=False, capture=True, timeout=120)
            try:
                info = json.loads(r.stdout) if r.returncode == 0 else {}
            except ValueError:
                info = {}
            email = info.get("Email") or info.get("email") if isinstance(info, dict) else None
            if r.returncode != 0:
                out = {"verdict": "unchecked", "why": "The place didn't accept the sign-in. Sign in again."}
                return 0
            out["account"] = email if isinstance(email, str) and "@" in email and len(email) < 255 else None
        state, why = check_mirror(dest, conf, COPY_WAY_OUT)
        out.update(verdict=state, why=why)
    except CopyProblem as e:
        out = {"verdict": e.state, "why": str(e)}
    except Exception as e:  # noqa: BLE001
        out = {"verdict": "unchecked", "why": f"The place couldn't be checked ({type(e).__name__}). Try again later."}
    finally:
        if conf:
            try:
                backup_copies.writeback(DATA_DIR, conf)
            except OSError:
                pass
        print("COPYCHECK " + json.dumps(out), flush=True)
    return 0


def own(path: str) -> None:
    """Run by root on the host (./install): hand what was created to the containers' user."""
    if os.getuid() == 0:
        st = os.stat(DATA_DIR)
        os.chown(path, st.st_uid, st.st_gid)


def ensure_dirs() -> None:
    """The backup's working area under DATA_DIR/backups (hardened layout)."""
    for d, mode in ((BASE, 0o755), (f"{BASE}/config", 0o700), (STAGING, 0o700), (CACHE_DIR, 0o700),
                    (STATE_DIR, 0o755)):
        os.makedirs(d, exist_ok=True)
        if os.stat(d).st_uid == os.getuid() or os.getuid() == 0:
            os.chmod(d, mode)
        own(d)
    if not os.path.exists(RCLONE_CONF):             # a local directory needs no remote; rclone wants a file
        os.close(os.open(RCLONE_CONF, os.O_WRONLY | os.O_CREAT, 0o600))
        own(RCLONE_CONF)


def unit_active(unit: str) -> bool:
    return run(["systemctl", "--user", "is-active", "--quiet", unit], check=False).returncode == 0


def job_running(job: str) -> bool:
    """A scheduler job that is running now (its state file says so)."""
    try:
        with open(os.path.join(STATE_DIR, "scheduler", f"{job}.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("running"))
    except (OSError, ValueError):
        return False


def job_paused(job: str, now: float | None = None) -> bool:
    """A running scheduler job that waits on purpose (its <job>.paused, written by scripts/feeder-guard.sh while the
    memory cap holds it) until at least PAUSED_QUIET_MARGIN_S from now: it writes nothing to the graph meanwhile."""
    try:
        with open(os.path.join(STATE_DIR, "scheduler", f"{job}.paused"), encoding="utf-8") as f:
            until = float(json.load(f).get("until") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return until >= (time.time() if now is None else now) + PAUSED_QUIET_MARGIN_S


def busy_graph_writers() -> list[str]:
    busy = [j for j in GRAPH_WRITER_JOBS if job_running(j) and not job_paused(j)] if HARDENED else \
        [u for u in GRAPH_WRITER_UNITS if unit_active(u)]
    names = run(["docker", "ps", "--format", "{{.Names}}"], capture=True).stdout.split()
    busy += [n for n in names if n.startswith(f"{PROJECT}-")
             and any(m in n for m in GRAPH_WRITER_CONTAINER_MARKERS)]
    return busy


def wait_for_quiet(max_wait: int = QUIET_WAIT_S) -> list[str]:
    deadline = time.time() + max_wait
    while True:
        busy = busy_graph_writers()
        if not busy or time.time() >= deadline:
            return busy
        log(f"graph writers active ({', '.join(busy)}); waiting...")
        time.sleep(60)


def mgconsole(container: str, query: str, auth_from_env: bool = True) -> str:
    """Run a query via mgconsole inside `container` (CSV out). The live DB's credentials are the
    container's own MEMGRAPH_USER/MEMGRAPH_PASSWORD, read inside `sh -c`, never on host argv."""
    auth = '--username "$MEMGRAPH_USER" --password "$MEMGRAPH_PASSWORD" ' if auth_from_env else ""
    shell = f'printf "%s;\\n" "$0" | mgconsole {auth}--output-format=csv'
    return run(["docker", "exec", container, "sh", "-c", shell, query], capture=True, timeout=1800).stdout


def memgraph_counts(container: str, auth_from_env: bool = True) -> dict:
    return {k: parse_cypher_counts(mgconsole(container, q, auth_from_env).replace('"', ""))
            for k, q in COUNT_QUERIES.items()}


def newest_snapshot(snap_dir: str) -> str | None:
    """Memgraph names snapshots <timestamp>_timestamp_<n>; the newest by mtime is the one just made."""
    try:
        files = [os.path.join(snap_dir, f) for f in os.listdir(snap_dir)]
    except OSError:
        return None
    files = [f for f in files if os.path.isfile(f)]
    return max(files, key=os.path.getmtime) if files else None


def snapshot_memgraph(out_dir: str) -> dict:
    """Online: counts, then CREATE SNAPSHOT, then the new snapshot hard-linked (same disk: no copy,
    and Memgraph's retention deleting its own name later does not touch ours) into out_dir."""
    os.makedirs(out_dir, exist_ok=True)
    # CREATE SNAPSHOT writes a new one about as big as the last onto this disk; the staged one, once Memgraph has
    # rotated its own name away, is freed below
    last = newest_snapshot(f"{MEMGRAPH_DIR}/data/snapshots")
    freed = sum(os.lstat(os.path.join(out_dir, n)).st_size for n in os.listdir(out_dir)
                if os.lstat(os.path.join(out_dir, n)).st_nlink == 1)
    ensure_space(os.path.getsize(last) if last else 0, out_dir, freed=freed)
    for name in os.listdir(out_dir):
        os.unlink(os.path.join(out_dir, name))
    counts = memgraph_counts(MEMGRAPH_CONTAINER)
    log(f"live graph counts {counts}; creating a Memgraph snapshot (online)")
    t0 = time.time()
    before = newest_snapshot(f"{MEMGRAPH_DIR}/data/snapshots")
    mgconsole(MEMGRAPH_CONTAINER, "CREATE SNAPSHOT")
    snap = newest_snapshot(f"{MEMGRAPH_DIR}/data/snapshots")
    if not snap or snap == before:
        raise RuntimeError("CREATE SNAPSHOT produced no new snapshot file")
    target = os.path.join(out_dir, MEMGRAPH_SNAPSHOT)
    try:
        os.link(snap, target)
    except OSError:
        shutil.copy2(snap, target)
    secs = round(time.time() - t0)
    log(f"snapshot {os.path.basename(snap)} ({os.path.getsize(target)} bytes) in {secs}s")
    return {"counts": counts, "snapshot_s": secs, "snapshot_file": os.path.basename(snap)}


def load_snapshot_and_count(snap_dir: str) -> dict:
    """Boot a throwaway, network-less Memgraph from the restored snapshot and count what is in it."""
    name = f"restore-test-memgraph-{os.getpid()}"
    data = os.path.join(RESTORE_DIR, "memgraph-data")
    if os.path.isdir(data):
        shutil.rmtree(data)
    os.makedirs(os.path.join(data, "snapshots"))
    os.replace(os.path.join(snap_dir, MEMGRAPH_SNAPSHOT), os.path.join(data, "snapshots", MEMGRAPH_SNAPSHOT))
    try:
        if HARDENED:
            # this stack's own `memgraph-restore` service (the socket proxy creates only those),
            # whose data is this scratch directory
            name = f"{PROJECT}-restore-test-{os.getpid()}"
            for d in (data, os.path.join(data, "snapshots")):
                own(d)
            run(in_stack("memgraph-restore", detach_as=name), capture=True, timeout=300)
        else:
            run(["docker", "run", "-d", "--name", name, "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                 "--memory", "8g", "-v", f"{data}:/var/lib/memgraph", MEMGRAPH_IMAGE,
                 "--telemetry-enabled=false", "--data-recovery-on-startup=true", "--storage-wal-enabled=false",
                 "--storage-snapshot-interval-sec=0", "--storage-snapshot-on-exit=false",
                 "--storage-parallel-schema-recovery=true", "--memory-limit=6500",
                 # the image's /var/log/memgraph belongs to its own user, not ours: log into the scratch dir
                 "--log-file=/var/lib/memgraph/memgraph.log", "--also-log-to-stderr=true"], capture=True)
        deadline = time.time() + 1800                # recovery rebuilds the HNSW and text indexes
        while True:
            r = run(["docker", "exec", name, "sh", "-c", 'echo "RETURN 1;" | mgconsole'],
                    capture=True, check=False, timeout=60)
            if r.returncode == 0:
                break
            state = run(["docker", "inspect", "-f", "{{.State.Status}}", name], capture=True, check=False).stdout.strip()
            if state != "running" or time.time() > deadline:
                logs = run(["docker", "logs", "--tail", "5", name], capture=True, check=False)
                raise RuntimeError(f"throwaway Memgraph never answered ({state}): {(logs.stdout + logs.stderr)[-500:]}")
            time.sleep(10)
        return memgraph_counts(name, auth_from_env=False)
    finally:
        run(["docker", "rm", "-f", name], check=False, capture=True)
        shutil.rmtree(data, ignore_errors=True)


def stage_sqlite(dbs: list[str], out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    mapping = {}
    for db in dbs:
        dest = os.path.join(out_dir, staged_name(db))
        tmp = dest + ".tmp"
        src = sqlite3.connect(db, timeout=60)   # the backup API only reads; WAL-consistent
        try:
            dst = sqlite3.connect(tmp)
            with dst:
                src.backup(dst)
            dst.close()
        finally:
            src.close()
        os.replace(tmp, dest)
        mapping[staged_name(db)] = db
    return mapping


class NotEnoughSpace(RuntimeError):
    pass


def gb(n: int) -> str:
    return f"{n / 1024 ** 3:.1f}"


def ensure_space(need: int, path: str, freed: int = 0) -> None:
    """Raise NotEnoughSpace unless the disk `path` is on has `need` bytes free (`freed`: what is about to be removed
    first) and DISK_RESERVE_BYTES besides: a backup never fills the disk the live databases are on."""
    os.makedirs(path, exist_ok=True)
    free = shutil.disk_usage(path).free + freed
    if free < need + DISK_RESERVE_BYTES:
        raise NotEnoughSpace(f"not enough disk space for the backup: need {gb(need + DISK_RESERVE_BYTES)} GB, "
                             f"{gb(free)} GB free (on the disk of {path})")


def sqlite_bytes(dbs: list[str]) -> int:
    """At most what the online copies of `dbs` take: each database with its WAL."""
    total = 0
    for db in dbs:
        for p in (db, db + "-wal"):
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
    return total


def feeder_state_bytes() -> int:
    """The feeder watermarks' size, read in their volume (0 when it cannot be read: the copy then says why)."""
    argv = ["du", "-sk"]
    cmd = in_stack("backup", *argv, "/feeder-state") if HARDENED else \
        ["docker", "run", "--rm", "--network", "none", "-v", f"{FEEDER_STATE_VOLUME}:/s:ro", "alpine:3", *argv, "/s"]
    try:
        r = run(cmd, capture=True, check=False, timeout=300)
        return int((r.stdout or "").split()[0]) * 1024 if r.returncode == 0 else 0
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def clear_staging() -> None:
    """Remove from STAGING all but STAGING_KEEP: after restic holds this run's copies, and before a run (what a run
    that was killed left)."""
    try:
        names = os.listdir(STAGING)
    except OSError:
        return
    for name in names:
        if name in STAGING_KEEP:
            continue
        p = os.path.join(STAGING, name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                os.unlink(p)
            except OSError:
                pass


def clear_restore_dir() -> None:
    """The restore test's scratch (restored copies of every database and secret): never kept after a test."""
    shutil.rmtree(RESTORE_DIR, ignore_errors=True)


# Copies the watermarks to $1 one entry at a time; "left out <name>" for a hidden one that does not copy.
FEEDER_COPY = '''cd /feeder-state && for f in .[!.]* *; do
  [ -e "$f" ] || [ -L "$f" ] || continue
  if cp -R "$f" "$1/"; then continue; fi
  case "$f" in .*) rm -rf "$1/$f"; echo "left out $f" ;; *) exit 1 ;; esac
done'''


def stage_feeder_state(out_dir: str) -> None:
    """Feeder watermarks live in a root-owned docker volume; copy them out as uid 1000."""
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    if HARDENED:        # the backup service mounts the volume read-only at /feeder-state
        # A hidden entry is somebody's scratch, no watermark: one only root could read stopped every backup from
        # 2026-12-24 to 12-27. It is left out with a line; a watermark that does not read still fails the run.
        r = run(in_stack("backup", "sh", "-c", FEEDER_COPY, "sh", out_dir), capture=True, check=False, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"the feeder state was not copied: {(r.stderr or '').strip()[-300:]}")
        for line in (r.stdout or "").splitlines():
            if line.startswith("left out "):
                log(f"feeder state: {line}: it cannot be read")
        return
    run(["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
         "-v", f"{FEEDER_STATE_VOLUME}:/s:ro", "-v", f"{out_dir}:/d", "alpine:3",
         "cp", "-R", "/s/.", "/d/"], timeout=300)


def excluded_by_name(rel: str, excludes: list[str]) -> bool:
    """True when restic drops `rel` from the snapshot by a name pattern ("*.lock"): a pattern without
    a "/" matches any component of the path."""
    names = [ex for ex in excludes if "/" not in ex]
    return any(fnmatch.fnmatch(part, ex) for part in rel.split(os.sep) for ex in names)


def write_manifest(meta: dict) -> dict:
    """Checksums of what the snapshot will hold: a staged file the excludes leave out (the feeders'
    empty *.lock files, copied with their state) is not in the snapshot and would read as missing."""
    sums = {}
    for d, _, files in os.walk(STAGING):
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, STAGING)
            if rel != "manifest.json" and not excluded_by_name(rel, EXCLUDES):
                sums[rel] = sha256(p)
    meta = {**meta, "sha256": sums}
    tmp = os.path.join(STAGING, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(STAGING, "manifest.json"))
    return meta


def load_status() -> dict:
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


COPIES_RUN_HERE: set[str] = set()     # the copies this process ran: their results are its own to save


def save_status(st: dict) -> None:
    """Write the status. Each copy's entry this process did not run is taken from the file as it is now: a Copy now
    runs beside the night's backup and writes its own result meanwhile."""
    if isinstance(st.get("copies"), dict) or os.path.exists(STATUS_FILE):
        disk = load_status().get("copies")
        if isinstance(disk, dict):
            mine = {k: v for k, v in (st.get("copies") or {}).items() if k in COPIES_RUN_HERE}
            st["copies"] = {**disk, **mine}
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, STATUS_FILE)


def du_bytes(path: str) -> int:
    total = 0
    for d, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return total


# ----------------------------------------------------------------------------- commands

def cmd_init() -> None:
    if not BUCKET:
        raise SystemExit("backup: BACKUP_REMOTE is not set in config/instance.env (docs/modules/backup.md)")
    if HARDENED:
        ensure_dirs()
    if not os.path.exists(PASSWORD_FILE):
        os.makedirs(os.path.dirname(PASSWORD_FILE), mode=0o700, exist_ok=True)
        import secrets
        fd = os.open(PASSWORD_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48) + "\n")
        log(f"generated a new repository password in {PASSWORD_FILE} (mode 600)")
        if HARDENED:
            own(PASSWORD_FILE)
    rclone(["mkdir", BUCKET], timeout=300)
    if restic(["cat", "config"], capture=True, check=False).returncode == 0:
        log("repository already initialised")
        return
    restic(["init"], timeout=600)


def do_backup(st: dict, weekday: int, manual: bool = False) -> dict:
    os.makedirs(STAGING, exist_ok=True)
    os.chmod(STAGING, 0o700)
    clear_staging()                  # what a run that was killed left
    try:
        return _do_backup(st, weekday, manual)
    finally:
        clear_staging()              # restic holds them now, or the run failed: the next run makes them anew


def _do_backup(st: dict, weekday: int, manual: bool) -> dict:
    stats: dict = {}
    t0 = time.time()

    # 1) graph, only when no feeder is writing: Memgraph's online snapshot
    busy = wait_for_quiet(MANUAL_QUIET_WAIT_S if manual else QUIET_WAIT_S)
    graph = None
    if busy:
        wait = MANUAL_QUIET_WAIT_S if manual else QUIET_WAIT_S
        st["graph_dump_skipped"] = f"graph writers still active after {wait // 60} min: {busy}"
        log(st["graph_dump_skipped"])
    else:
        st.pop("graph_dump_skipped", None)
        graph = snapshot_memgraph(os.path.join(STAGING, "memgraph"))
        stats["memgraph_snapshot_s"] = graph["snapshot_s"]
        stats["graph_downtime_s"] = 0

    # 2) SQLite online copies + feeder watermarks
    t = time.time()
    dbs = find_sqlite(SQLITE_SCAN_ROOTS, EXCLUDES + [BASE])   # never our own staging/restore area
    sqlite_dir = os.path.join(STAGING, "sqlite")
    if os.path.isdir(sqlite_dir):
        shutil.rmtree(sqlite_dir)                              # yesterday's copies are not today's
    ensure_space(sqlite_bytes(dbs) + feeder_state_bytes(), STAGING)
    sqlite_map = stage_sqlite(dbs, sqlite_dir)
    stage_feeder_state(os.path.join(STAGING, "feeder-state"))
    prev = {}
    try:
        with open(os.path.join(STAGING, "manifest.json"), encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        pass
    meta = write_manifest({
        **({"samples": [p for p, _ in RESTORE_SAMPLES if os.path.isfile(p) and os.path.getsize(p)]} if HARDENED else {}),
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        # a skipped snapshot leaves the previous one in STAGING: its counts go with it
        # (manifests before 2026-11-24 named them neo4j_counts)
        "graph_counts": graph["counts"] if graph else prev.get("graph_counts", prev.get("neo4j_counts")),
        "graph_snapshot_fresh": bool(graph),
        "sqlite": sqlite_map,
    })
    stats["staging_s"] = round(time.time() - t)
    stats["staging_bytes"] = du_bytes(STAGING)
    if os.path.exists(os.path.join(STAGING, "memgraph", MEMGRAPH_SNAPSHOT)):
        stats["memgraph_snapshot_bytes"] = os.path.getsize(os.path.join(STAGING, "memgraph", MEMGRAPH_SNAPSHOT))

    # 3) encrypted, deduplicated upload
    t = time.time()
    exclude_file = os.path.join(STATE_DIR, "backup-excludes.txt")
    with open(exclude_file, "w", encoding="utf-8") as f:
        f.write("\n".join(EXCLUDES + sqlite_excludes(dbs)) + "\n")
    r = restic(["backup", "--host", HOSTNAME, "--tag", TAG, "--json", "--quiet",
                "--exclude-caches", "--exclude-file", exclude_file, *SOURCES],
               capture=True, timeout=4 * 3600, check=False)
    summary = {}
    for line in r.stdout.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("message_type") == "summary":
            summary = m
    # restic exit 3 = snapshot written but some files unreadable: keep it, report it
    if r.returncode not in (0, 3) or not summary.get("snapshot_id"):
        raise RuntimeError(f"restic backup failed rc={r.returncode}: {r.stderr[-800:]}")
    if r.returncode == 3:
        st["unreadable_files"] = r.stderr[-800:]
    else:
        st.pop("unreadable_files", None)
    stats["upload_s"] = round(time.time() - t)
    stats["snapshot_id"] = summary["snapshot_id"]
    clear_staging()                  # the repository holds this run's copies: they are not kept on this disk
    for k in ("total_bytes_processed", "data_added", "data_added_packed", "files_new",
              "files_changed", "total_files_processed"):
        stats[k] = summary.get(k)

    # 4) retention + integrity of the repository structure (the nightly run's only: a manual run never prunes)
    t = time.time()
    if not manual:
        restic(retention_args(weekday), timeout=3 * 3600)
        restic(check_args(weekday), timeout=3 * 3600)
    stats["retention_check_s"] = round(time.time() - t)

    # 5) second provider: mirror the (already encrypted) repository to BACKUP_MIRROR, then to each copy that is on
    t = time.time()
    copies = copy_records(st)
    mirror_off = legacy_mirror_off(copies)
    if mirror_off:                                   # a second copy is optional on a new install
        m = subprocess.CompletedProcess([], 0, "", "")
        st.pop("last_mirror_ok", None)
    else:
        # Never onto another backup or someone's files (check_mirror); the sync itself is unchanged.
        state, why = check_mirror()
        st["mirror_state"] = state
        stats["mirror_state"] = state
        if state in ("ok", "new"):
            if state == "ok":
                try:
                    mirror_config_in_step()
                except Exception:  # noqa: BLE001 - the sync below still runs; the restore test of the mirror is separate
                    pass
            m = rclone(["sync", f"{BUCKET}/restic", MIRROR, "--size-only", "--transfers", "4",
                        "--tpslimit", "10", "--max-delete", str(mirror_max_delete()),
                        "--stats-one-line", "-q"],
                       check=False, timeout=4 * 3600, capture=True)
        else:
            m = subprocess.CompletedProcess([], 1, "", why)
    stats["mirror_s"] = round(time.time() - t)
    if mirror_off:
        st.pop("mirror_error", None)
        st.pop("mirror_state", None)
    elif m.returncode != 0:
        st["mirror_error"] = (m.stderr or "")[-600:]
    else:
        st.pop("mirror_error", None)
        st["last_mirror_ok"] = time.time()

    t = time.time()
    run_copies(st, copies, stats)
    stats["copies_s"] = round(time.time() - t)

    stats["repo_stats"] = json.loads(restic(["stats", "--mode", "raw-data", "--json"],
                                            capture=True, timeout=1800).stdout)
    stats["total_s"] = round(time.time() - t0)
    stats["graph_counts"] = meta["graph_counts"]
    return stats


def do_restore_test() -> dict:
    """Restore the latest snapshot's critical parts to a temp dir and prove they are usable."""
    t0 = time.time()
    problems: list[str] = []
    snaps = json.loads(restic(["snapshots", "--json", "--host", HOSTNAME, "--tag", TAG,
                               "--latest", "1"], capture=True, timeout=600).stdout)
    if not snaps:
        raise RuntimeError("no snapshot to restore")
    snap = max(snaps, key=lambda s: s["time"])
    clear_restore_dir()
    # what is restored is about the size STAGING had when it was backed up
    ensure_space(int((load_status().get("last_backup_stats") or {}).get("staging_bytes") or 0), BASE)
    os.makedirs(RESTORE_DIR)
    if HARDENED:
        own(RESTORE_DIR)
    includes = ["--include", STAGING]
    for path, _ in RESTORE_SAMPLES:
        includes += ["--include", path]
    if VAULT_KEY:
        includes += ["--include", VAULT_KEY]
    restic(["restore", snap["id"], "--target", RESTORE_DIR, *includes], timeout=3 * 3600)
    vault_key = vault_key_verdict(RESTORE_DIR + VAULT_KEY) if VAULT_KEY else "unknown"
    rstaging = RESTORE_DIR + STAGING
    with open(os.path.join(rstaging, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)

    problems += compare_checksums(manifest["sha256"], rstaging)
    unverified = []
    for name in manifest.get("sqlite", {}):
        verdict, res = sqlite_verdict(os.path.join(rstaging, "sqlite", name))
        if verdict == "bad":
            problems.append(f"sqlite integrity_check {name}: {res}")
        elif verdict == "unverified":
            unverified.append(name)
    for path, kind in samples_to_check(manifest):
        p = check_sample(RESTORE_DIR + path, kind)
        if p:
            problems.append(p)

    restored_counts = None
    snap_dir = os.path.join(rstaging, "memgraph")
    if os.path.exists(os.path.join(snap_dir, MEMGRAPH_SNAPSHOT)):
        restored_counts = load_snapshot_and_count(snap_dir)
        problems += compare_counts(manifest.get("graph_counts") or {}, restored_counts)
    else:
        problems.append("no Memgraph snapshot in the backup")

    return {"snapshot_id": snap["short_id"], "snapshot_time": snap["time"], "vault_key": vault_key,
            "problems": problems, "restored_counts": restored_counts,
            "sqlite_checked": len(manifest.get("sqlite", {})) - len(unverified),
            **({"sqlite_unverified": unverified} if unverified else {}),
            "files_checksummed": len(manifest["sha256"]), "duration_s": round(time.time() - t0)}


def vault_key_verdict(restored: str) -> str:
    """Does the restored snapshot hold the vault key in use now? "same", "different" (an older key: the logins
    sealed since cannot be opened from this backup), "absent", or "unknown" (no key in use to compare with)."""
    live = server_proof.key_id(VAULT_KEY)
    if live is None:
        return "unknown"
    old = server_proof.key_id(restored)
    return "absent" if old is None else ("same" if old == live else "different")


def samples_to_check(manifest: dict) -> list[tuple[str, str]]:
    """The sample files this snapshot must contain. A manifest that lists the files that existed
    at backup time (new installs: not every module is on) narrows the list; one without it means
    all of them."""
    listed = manifest.get("samples")
    return [(p, kind) for p, kind in RESTORE_SAMPLES if listed is None or p in listed]


MISSING_IN_THIS_SQLITE = ("no such function", "unknown function", "no such collation", "no such module",
                          "no such tokenizer")


def sqlite_verdict(path: str) -> tuple[str, str]:
    """('ok' | 'bad' | 'unverified', detail) for a restored SQLite copy.

    integrity_check evaluates the database's own expressions (CHECK constraints, expression
    indexes). A database written by a newer SQLite than this Python's can use a function this
    one lacks; the check then cannot run at all. That is not damage: quick_check (page
    structure, no expressions) is tried instead, and if that cannot run either the copy is
    reported as unverified here. Its bytes are still compared with the manifest's checksum."""
    con = sqlite3.connect(path)
    try:
        why = ""
        for pragma in ("integrity_check", "quick_check"):
            try:
                res = con.execute(f"PRAGMA {pragma}").fetchone()[0]
            except sqlite3.OperationalError as e:
                why = str(e)
                if not any(m in why for m in MISSING_IN_THIS_SQLITE):
                    return "bad", why
                continue
            except sqlite3.DatabaseError as e:
                return "bad", str(e)
            return ("ok" if res == "ok" else "bad"), res
        return "unverified", why
    finally:
        con.close()


def cmd_recover() -> int:
    """After a backup that was killed mid-run (hardened layout; the scheduler runs this every few
    minutes): record the run as failed and clear its "running" mark, so the health monitor stops
    treating it as in progress."""
    import fcntl
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0                                     # a backup is running: nothing to recover
    clear_restore_dir()                              # no run holds the lock: a killed run's scratch goes now
    clear_staging()
    st = load_status()
    if HARDENED and any(isinstance(c, dict) and c.get("runningSince") for c in (st.get("copies") or {}).values()):
        clock = copies_lock()
        if clock is not None:                        # a Copy now that was killed: no longer shown as running
            for k, c in st["copies"].items():
                if isinstance(c, dict):
                    c.pop("runningSince", None)
                    COPIES_RUN_HERE.add(k)
            save_status(st)
            clock.close()
    if st.get("running_since"):
        st.pop("running_since")
        st.pop("running_manual", None)
        st.update(last_backup_result="failed", last_backup_error="interrupted (the run was killed)",
                  consecutive_failures=st.get("consecutive_failures", 0) + 1, last_backup_failed=time.time())
        save_status(st)
    return 0


def take_lock(lock, manual: bool, wait_s: int = NIGHT_WAITS_FOR_MANUAL_S, step_s: int = 30) -> bool:
    """The run's lock. A nightly run (or restore test) that finds a manual run holding it waits for that run, up to
    wait_s, so a daytime Back up now never takes the night's prune and restore test away; anything else exits."""
    import fcntl
    deadline = time.time() + wait_s
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if manual or not load_status().get("running_manual") or time.time() >= deadline:
                return False
            log("a manual backup is running; the nightly run waits for it")
            time.sleep(step_s)


def cmd_run(only_restore: bool = False, manual: bool = False) -> int:
    if not BUCKET:
        log("BACKUP_REMOTE is not set in config/instance.env; nothing to back up to (docs/modules/backup.md)")
        return 1
    if HARDENED:
        ensure_dirs()
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    if not take_lock(lock, manual):
        log("another backup run holds the lock; exiting")
        return 0
    clear_restore_dir()              # what a restore test that was killed left
    st = load_status()
    rc = 0
    if not only_restore:
        st["running_since"] = time.time()
        if manual:
            st["running_manual"] = True
        else:
            st.pop("running_manual", None)
        save_status(st)
        try:
            stats = do_backup(st, dt.date.today().weekday(), manual)
            failures = st.get("consecutive_failures", 0)
            st.update(last_backup_ok=time.time(), last_backup_result="ok", consecutive_failures=0,
                      last_backup_stats=stats)
            st.pop("last_backup_error", None)
            if st.get("graph_dump_skipped"):
                st["last_backup_result"] = "partial"
            log(f"backup ok: {json.dumps(stats)}")
            if plan_failed(st, failures):    # what resolves is backed up; the run still fails, and the monitor alerts
                rc = 1
        except Exception as e:  # noqa: BLE001 — record any failure for the monitor
            st.update(last_backup_result="failed", last_backup_error=f"{type(e).__name__}: {e}"[:1000],
                      consecutive_failures=st.get("consecutive_failures", 0) + 1,
                      last_backup_failed=time.time())
            log(f"BACKUP FAILED: {e}")
            if PLAN_PROBLEMS:
                st["plan_error"] = "; ".join(PLAN_PROBLEMS)[:1000]
            else:
                st.pop("plan_error", None)    # a stale mark from an earlier run must not outlive its problem
            st.pop("running_since", None)
            st.pop("running_manual", None)
            save_status(st)
            return 1
        st.pop("running_since", None)
        st.pop("running_manual", None)
        save_status(st)
        if manual:
            return rc                 # backup-only: the night's run tests the restore
    try:
        rc = max(rc, restore_test(st))
    finally:
        clear_restore_dir()          # passed or failed, its result recorded: restored copies never stay behind
    return rc


def restore_test(st: dict) -> int:
    """The restore test, its result recorded in the status: 1 when it failed or found problems."""
    rc = 0
    try:
        res = do_restore_test()
        st["last_restore_test"] = {**res, "at": time.time()}
        if res["problems"]:
            st["last_restore_result"] = "failed"
            log(f"RESTORE TEST FOUND PROBLEMS: {res['problems']}")
            rc = 1
        else:
            st["last_restore_result"] = "ok"
            st["last_restore_ok"] = time.time()
            # the proof that a backup works: only ever written for a snapshot that restored with no problem
            if res.get("snapshot_id"):
                st["last_verified"] = server_proof.record_verified(
                    STATE_DIR, snapshot_id=res["snapshot_id"], snapshot_time=str(res.get("snapshot_time", "")),
                    repository=REPOSITORY, vault_key=res.get("vault_key", "unknown"))["verifiedAt"]
            log(f"restore test ok: {json.dumps(res)}")
    except Exception as e:  # noqa: BLE001
        st["last_restore_result"] = "failed"
        st["last_restore_test"] = {"error": f"{type(e).__name__}: {e}"[:1000], "at": time.time()}
        log(f"RESTORE TEST FAILED: {e}")
        rc = 1
    save_status(st)
    return rc


def plan_failed(st: dict, failures: int = 0) -> bool:
    """A plan with a problem (an unreadable backup-extra.json, a legacy part whose setting is not set, a refused
    description the backup needs) still backs up every part that resolves, but the run is recorded as failed, with
    the problem, and the monitor alerts at once (backup:plan, critical). True when it is so; called after a backup
    that succeeded (`failures`: the failed runs before it), it clears the mark when there is none."""
    if not PLAN_PROBLEMS:
        st.pop("plan_error", None)
        return False
    st["plan_error"] = "; ".join(PLAN_PROBLEMS)[:1000]
    st.update(last_backup_result="failed", last_backup_error=f"the backup plan has a problem: {st['plan_error']}"[:1000],
              consecutive_failures=failures + 1, last_backup_failed=time.time())
    log(f"BACKUP INCOMPLETE: {st['plan_error']}")
    return True


def cmd_plan() -> int:
    print(json.dumps({"sources": SOURCES, "excludes": EXCLUDES, "samples": RESTORE_SAMPLES,
                      "sqlite_roots": SQLITE_SCAN_ROOTS, "writer_jobs": list(GRAPH_WRITER_JOBS),
                      "writer_units": list(GRAPH_WRITER_UNITS), "problems": PLAN_PROBLEMS}, indent=1))
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "run"
    if cmd == "plan":
        return cmd_plan()
    if cmd == "init":
        cmd_init()
        return 0
    if cmd == "run":
        return cmd_run(manual=argv[1:] == ["--manual"])
    if cmd == "restore-test":
        return cmd_run(only_restore=True)
    if cmd == "recover":
        return cmd_recover()
    if cmd == "copy" and len(argv) == 2:
        return cmd_copy(argv[1])
    if cmd == "copy-signin" and len(argv) == 2:
        return cmd_copy_signin(argv[1])
    if cmd == "cloud-signin" and len(argv) == 3:
        return cmd_cloud_signin(argv[1], argv[2])
    if cmd == "copy-check" and len(argv) == 2:
        return cmd_copy_check(argv[1])
    if cmd == "restic":
        return restic(argv[1:], check=False).returncode
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
