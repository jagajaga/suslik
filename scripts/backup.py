#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Nightly off-server backup of suslik's irreplaceable state, plus a real restore test.

    backup.py run            snapshot -> encrypted upload -> retention -> mirror -> restore test
    backup.py restore-test   restore the latest snapshot to a temp dir and prove it is usable
    backup.py init           create the bucket + restic repository (once)
    backup.py restic ARGS..  run restic against the repository (snapshots, ls, restore, ...)
    backup.py recover        start Neo4j again after a backup that was killed mid-dump

Where it goes: one restic repository (client-side AES-256 + Poly1305, content-defined dedup,
zstd) in a PRIVATE object storage bucket (BACKUP_REMOTE in config/instance.env), mirrored nightly
to a second rclone remote (BACKUP_MIRROR) so a second
provider holds a complete, independently restorable copy. The password lives only in
PASSWORD_FILE (mode 600) — and must ALSO be kept off-server by the owner (docs/BACKUP.md).

Consistency: the graph is Memgraph since 2026-11 (GRAPH_BACKEND=memgraph, docs/MEMGRAPH.md): an
online `CREATE SNAPSHOT` after waiting for every graph writer to finish, no downtime; the snapshot
file is hard-linked into STAGING (same disk, no copy) and the restore test boots a throwaway,
network-less Memgraph from it and compares counts. With GRAPH_BACKEND=neo4j (the rollback, and the
hardened layout) Neo4j community has no online backup, so the DB is stopped for an offline
`neo4j-admin database dump` (~1-2 min), after waiting for every graph writer to finish. SQLite
databases are copied with the online backup API (WAL-safe); the live files are excluded. Feeder
watermarks are copied out of their root-owned docker volume. Everything else is read in place.

Two layouts (STACK_LAYOUT in config/instance.env). On the first host (legacy) restic, rclone and
docker are the host's own and the sources are that host's directories. On an installation made by
./install (hardened) this script runs inside the scheduler container: restic and rclone run in the
stack's `backup` container, the dump and the restore test in `neo4j-admin` / `neo4j-restore`
containers (stack/compose.yml), all started through the socket proxy; the sources are the checkout,
the vault and the data directory, and everything the backup itself writes is under DATA_DIR/backups.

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
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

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

# Which graph database is live: memgraph | neo4j (config/instance.env, scripts/graph-backend.sh).
GRAPH_BACKEND = (settings.get("GRAPH_BACKEND") or "neo4j").strip().lower()
MEMGRAPH_CONTAINER = f"{PROJECT}-memgraph-1"
MEMGRAPH_IMAGE = "memgraph/memgraph:3.14.0@sha256:a732421217951066e42f5749111bc3d0c7b51b12c756be04850d4dafa84cc05e"
MEMGRAPH_DIR = f"{settings.get('DATA_DIR')}/memgraph"      # data/ (snapshots, wal), log/; never backed up as files
MEMGRAPH_SNAPSHOT = "memgraph.snapshot"
NEO4J_CONTAINER = f"{PROJECT}-neo4j-1"
NEO4J_VOLUME = f"{PROJECT}_neo4j_data"
NEO4J_IMAGE = "neo4j:5.26.32"
# Every Neo4j container shares the live one's cap (deploy/host/java.slice).
JAVA_SLICE = ["--cgroup-parent", "java.slice"]
FEEDER_STATE_VOLUME = f"{PROJECT}_graphiti_feeder_state"
MCP_PROBES = {f"{PROJECT}-graph-tools-1": "recall", f"{PROJECT}-graphiti-mcp-1": "get_status"}
PROBE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp-probe.py")
# Units/containers that write to the graph: the DB is only stopped when none is running.
GRAPH_WRITER_UNITS = ("telegram-incremental.service", "gmail-incremental.service",
                      "meetings-incremental.service", "link-people.service",
                      "telegram-backfill.service", "telegram-backfill-shards.service",
                      "telegram-grounded-shards.service", "gmail-backfill.service")
GRAPH_WRITER_CONTAINER_MARKERS = ("feeder", "-run-")   # compose `run` containers: link-people etc.
QUIET_WAIT_S = 45 * 60

COUNT_QUERIES = {
    "entities": "MATCH (n:Entity) RETURN count(n)",
    "facts": "MATCH ()-[r:RELATES_TO]->() RETURN count(r)",
    "episodes": "MATCH (n:Episodic) RETURN count(n)",
    "nodes": "MATCH (n) RETURN count(n)",
    "relationships": "MATCH ()-[r]->() RETURN count(r)",
}

SOURCES = [
    # STAGING (neo4j dump, SQLite copies, feeder state, manifest) is inside OBS below.
    REPO_DIR,                                 # code (local-only git!), secrets.env, roster, voice corpus
    f"{HOME}/meeting-sync-deploy/data",       # voice bank, transcripts (JSON), places
    f"{HOME}/meeting-sync-deploy/.env",
    f"{HOME}/meeting-sync-deploy/keystore",   # Android signing key: losing it = no app updates
    f"{OBS}/bot-data/vault-snapshots.git",  # hourly vault history (~/.vault-snapshots.git is a symlink to it; restic would store only the link)
    OBS,                                      # vault, Telegram/WhatsApp/Gmail/maps state, media keys
    f"{HOME}/.config/rclone/rclone.conf",
    f"{HOME}/.config/systemd/user",           # many units are not in any repo
]

EXCLUDES = [
    # rebuildable bulk
    f"{REPO_DIR}/.venv", "node_modules", "__pycache__", ".pytest_cache",
    f"{REPO_DIR}/openclaw/workspace/toolchain",     # 5.3G Android/JDK toolchain
    f"{REPO_DIR}/openclaw/browser",                  # Chromium profile cache
    f"{REPO_DIR}/openclaw/cache", f"{REPO_DIR}/openclaw/tmp", f"{REPO_DIR}/openclaw/npm",
    f"{HOME}/meeting-sync-deploy/data/incoming",     # audio uploads (the audio lives in the vault)
    f"{HOME}/meeting-sync-deploy/data/app",          # built APK
    # derived or already stored elsewhere
    f"{OBS}/data/couchdb",                           # LiveSync replica of the vault
    f"{OBS}/lightrag/data",                          # retired, derived index
    f"{OBS}/whatsapp-importer-data/backups/*/Media",  # media already encrypted to S3
    f"{OBS}/whatsapp-importer-data/backups/*/thumbnails",
    f"{OBS}/telegram-backup/data/media", f"{OBS}/telegram-backup/data/media-stage",
    f"{OBS}/telegram-backup/logs",
    f"{OBS}/data/vault/.obsidian/workspace*", f"{OBS}/data/vault/.smart-env",
    f"{OBS}/.claude",
    # our own working dirs (STAGING itself is a source; the old June dump is superseded)
    f"{BASE}/neo4j", RESTORE_DIR, CACHE_DIR,
    # Memgraph's live files change under restic; STAGING holds a consistent snapshot of it instead
    MEMGRAPH_DIR,
    "*.lock", ".~lock.*",
]

# Files the restore test pulls back besides STAGING: (path, check) — "json" must parse.
RESTORE_SAMPLES = [
    (f"{REPO_DIR}/secrets.env", "nonempty"),
    (f"{REPO_DIR}/graphiti-feeder/roster.json", "json"),
    (f"{HOME}/meeting-sync-deploy/.env", "nonempty"),
    (f"{HOME}/meeting-sync-deploy/data/voices/bank.json", "json"),
    (f"{HOME}/meeting-sync-deploy/keystore/meetingsync.jks", "nonempty"),
    (f"{OBS}/bot-data/media/config/hmac.secret", "nonempty"),
    (f"{OBS}/bot-data/media/config/rclone.conf", "nonempty"),
    (f"{OBS}/telegram-backup/config/state.json", "json"),
]

SQLITE_SCAN_ROOTS = [REPO_DIR, f"{HOME}/meeting-sync-deploy/data", f"{OBS}/telegram-backup",
                     f"{OBS}/whatsapp-importer-data", f"{OBS}/bot-data"]
HARDENED = settings.get("STACK_LAYOUT", "legacy") == "hardened"
STACK = [os.path.join(REPO_DIR or os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "stack")]
GRAPH_WRITER_JOBS = ("telegram-incremental", "gmail-incremental", "meetings-incremental", "link-people")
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
    SOURCES = [REPO_DIR, VAULT_DIR, DATA_DIR]
    EXCLUDES = [
        "node_modules", "__pycache__", ".pytest_cache", f"{REPO_DIR}/.venv",
        f"{REPO_DIR}/openclaw/workspace/toolchain", f"{REPO_DIR}/openclaw/browser",
        f"{REPO_DIR}/openclaw/cache", f"{REPO_DIR}/openclaw/tmp", f"{REPO_DIR}/openclaw/npm",
        # media is already in the encrypted store (DATA_DIR/media/store, which IS backed up)
        f"{settings.get('WHATSAPP_DATA_DIR')}/backups/*/Media", f"{settings.get('WHATSAPP_DATA_DIR')}/backups/*/thumbnails",
        f"{settings.get('TELEGRAM_BACKUP_DIR')}/data/media", f"{settings.get('TELEGRAM_BACKUP_DIR')}/data/media-stage",
        f"{settings.get('TELEGRAM_BACKUP_DIR')}/logs",
        f"{VAULT_DIR}/.obsidian/workspace*", f"{VAULT_DIR}/.smart-env",
        # the backup's own working area: the password and the remote's credentials (useless inside
        # the backup they unlock), the restore scratch, the cache, and a repository kept on this disk
        f"{BASE}/config", RESTORE_DIR, CACHE_DIR, f"{BASE}/repo",
        *([BUCKET] if BUCKET.startswith("/") else []),
        "*.lock", ".~lock.*",
    ]
    # Checked by the restore test when they existed at backup time (the manifest lists which did).
    RESTORE_SAMPLES = [
        (f"{REPO_DIR}/secrets.env", "nonempty"), (f"{REPO_DIR}/.env", "nonempty"),
        (f"{REPO_DIR}/config/instance.env", "nonempty"),
        (f"{REPO_DIR}/graphiti-feeder/roster.json", "json"),
        (f"{DATA_DIR}/media/config/hmac.secret", "nonempty"), (f"{DATA_DIR}/media/config/rclone.conf", "nonempty"),
        (f"{settings.get('TELEGRAM_BACKUP_DIR')}/config/state.json", "json"),
    ]
    SQLITE_SCAN_ROOTS = [REPO_DIR, DATA_DIR]
NEO4J_DOWN_MARK = f"{STATE_DIR}/backup-neo4j-stopped"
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
    """cypher-shell --format plain prints a header line then the value."""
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


def in_stack(service: str, *argv: str, detach_as: str = "") -> list[str]:
    """The command that runs `argv` in one of this stack's run-on-demand containers. From the
    scheduler it goes through the socket proxy, which accepts it because compose gives the
    container this project's label, the service's mounts and no extra privilege."""
    flags = ["-d", "--name", detach_as] if detach_as else ["--rm", "-T"]
    if service == "backup":     # from the loader this script uses, not from compose's reading of the file
        flags += ["-e", f"RESTIC_REPOSITORY={REPOSITORY}"]
    return [*STACK, "run", *flags, service, *argv]


def restic(args: list[str], *, capture: bool = False, timeout: int | None = None,
           check: bool = True) -> subprocess.CompletedProcess:
    if HARDENED:        # repository, password file and cache are the backup service's environment
        return run(in_stack("backup", "restic", *args), capture=capture, timeout=timeout, check=check)
    cmd = [RESTIC, "-o", f"rclone.program={RCLONE}", *args]
    return run(cmd, capture=capture, timeout=timeout, env=restic_env(), check=check)


def rclone(args: list[str], **kw) -> subprocess.CompletedProcess:
    return run(in_stack("backup", "rclone", *args) if HARDENED else [RCLONE, *args], **kw)


def own(path: str) -> None:
    """Run by root on the host (./install): hand what was created to the containers' user."""
    if os.getuid() == 0:
        st = os.stat(DATA_DIR)
        os.chown(path, st.st_uid, st.st_gid)


def ensure_dirs() -> None:
    """The backup's working area under DATA_DIR/backups (hardened layout)."""
    for d, mode in ((BASE, 0o755), (f"{BASE}/config", 0o700), (STAGING, 0o700), (CACHE_DIR, 0o700),
                    (os.path.join(STAGING, "neo4j"), 0o777), (STATE_DIR, 0o755)):
        os.makedirs(d, exist_ok=True)
        if os.stat(d).st_uid == os.getuid() or os.getuid() == 0:
            os.chmod(d, mode)
        own(d)
    if not os.path.exists(RCLONE_CONF):             # a local directory needs no remote; rclone wants a file
        os.close(os.open(RCLONE_CONF, os.O_WRONLY | os.O_CREAT, 0o600))
        own(RCLONE_CONF)


def cypher(container: str, query: str, auth_from_env: bool = True) -> str:
    """Run a query via cypher-shell inside `container`. The live DB's password is taken from the
    container's own NEO4J_AUTH inside `sh -c`, so it never appears in host argv or our output."""
    if auth_from_env:
        shell = 'cypher-shell -u neo4j -p "${NEO4J_AUTH#*/}" --format plain "$0"'
    else:
        shell = 'cypher-shell --format plain "$0"'
    return run(["docker", "exec", container, "sh", "-c", shell, query],
               capture=True, timeout=300).stdout


def graph_counts(container: str, auth_from_env: bool = True) -> dict:
    return {k: parse_cypher_counts(cypher(container, q, auth_from_env))
            for k, q in COUNT_QUERIES.items()}


def unit_active(unit: str) -> bool:
    return run(["systemctl", "--user", "is-active", "--quiet", unit], check=False).returncode == 0


def job_running(job: str) -> bool:
    """A scheduler job that is running now (its state file says so)."""
    try:
        with open(os.path.join(STATE_DIR, "scheduler", f"{job}.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("running"))
    except (OSError, ValueError):
        return False


def busy_graph_writers() -> list[str]:
    busy = [j for j in GRAPH_WRITER_JOBS if job_running(j)] if HARDENED else \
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


def container_health(name: str) -> str:
    r = run(["docker", "inspect", "-f",
             "{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{end}}", name],
            capture=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else "missing/"


def wait_healthy(name: str, timeout: int = 300) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if container_health(name) in ("running/healthy", "running/"):
            return True
        time.sleep(5)
    return False


def mcp_probe(container: str, tool: str) -> bool:
    with open(PROBE_SCRIPT, "rb") as f:
        r = subprocess.run(["docker", "exec", "-i", container, "python3", "-", tool], stdin=f,
                           capture_output=True, timeout=120, check=False)
    log(f"probe {container}: {r.stdout.decode(errors='replace').strip()}")
    return r.returncode == 0


def ensure_mcp_servers() -> list[str]:
    """After the DB comes back: prove each MCP server answers a Neo4j-backed call; restart it once
    if it does not (stale driver), then prove it again. Returns the still-broken ones."""
    broken = []
    for container, tool in MCP_PROBES.items():
        if mcp_probe(container, tool):
            continue
        log(f"{container} failed its probe after the Neo4j restart; restarting it")
        run(["docker", "restart", container], check=False, timeout=180)
        wait_healthy(container, 180)
        if not mcp_probe(container, tool):
            broken.append(container)
    return broken


def remove_stale_dump(out_dir: str) -> None:
    """neo4j-admin's --overwrite-destination writes over the old file WITHOUT truncating it: when the
    new dump is smaller, the previous night's tail stays behind the archive and `database load`
    rejects the file ("Not a valid Neo4j archive ... Unknown frame descriptor"). It happened on the
    second backup ever (2026-10-13) and only the restore test noticed. Always dump into an empty dir."""
    for name in os.listdir(out_dir):
        if name.endswith(".dump"):
            os.unlink(os.path.join(out_dir, name))


def dump_neo4j(out_dir: str) -> dict:
    """Offline dump with the DB stopped as briefly as possible. Always restarts the DB."""
    os.makedirs(out_dir, exist_ok=True)
    os.chmod(out_dir, 0o777)        # the image drops to uid 7474 for neo4j-admin
    remove_stale_dump(out_dir)
    counts = graph_counts(NEO4J_CONTAINER)
    log(f"live graph counts {counts}; stopping Neo4j")
    t0 = time.time()
    dump = ["neo4j-admin", "database", "dump", "neo4j", "--to-path=/backups", "--overwrite-destination=true"]
    if HARDENED:
        # If this process is killed while the DB is down (the scheduler container restarted),
        # nothing would start it again: leave a note for `backup.py recover`.
        with open(NEO4J_DOWN_MARK, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    run(["docker", "stop", "-t", "120", NEO4J_CONTAINER], timeout=300)
    try:
        if HARDENED:
            run(in_stack("neo4j-admin", *dump), timeout=1800)
        else:
            run(["docker", "run", "--rm", *JAVA_SLICE, "--network", "none",
                 "-v", f"{NEO4J_VOLUME}:/data", "-v", f"{out_dir}:/backups", NEO4J_IMAGE, *dump], timeout=1800)
    finally:
        run(["docker", "start", NEO4J_CONTAINER], check=False, timeout=120)
        healthy = wait_healthy(NEO4J_CONTAINER, 300)
        downtime = round(time.time() - t0)
        log(f"Neo4j back (healthy={healthy}) after {downtime}s down")
        if HARDENED and healthy:
            os.unlink(NEO4J_DOWN_MARK)
    if not healthy:
        raise RuntimeError("Neo4j did not come back healthy after the dump")
    return {"counts": counts, "downtime_s": downtime}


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


def stage_feeder_state(out_dir: str) -> None:
    """Feeder watermarks live in a root-owned docker volume; copy them out as uid 1000."""
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    if HARDENED:        # the backup service mounts the volume read-only at /feeder-state
        run(in_stack("backup", "cp", "-R", "/feeder-state/.", out_dir + "/"), timeout=300)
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


def save_status(st: dict) -> None:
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


def do_backup(st: dict, weekday: int) -> dict:
    stats: dict = {}
    t0 = time.time()
    os.makedirs(STAGING, exist_ok=True)
    os.chmod(STAGING, 0o700)

    # 1) graph, only when no feeder is writing: Memgraph online snapshot, or Neo4j offline dump
    busy = wait_for_quiet()
    neo = None
    memgraph = GRAPH_BACKEND == "memgraph" and not HARDENED
    if busy:
        st["graph_dump_skipped"] = f"graph writers still active after {QUIET_WAIT_S // 60} min: {busy}"
        log(st["graph_dump_skipped"])
    elif memgraph:
        st.pop("graph_dump_skipped", None)
        neo = snapshot_memgraph(os.path.join(STAGING, "memgraph"))
        stats["memgraph_snapshot_s"] = neo["snapshot_s"]
        stats["graph_downtime_s"] = 0
        # last night's Neo4j dump would otherwise be restored and tested against Memgraph's counts
        shutil.rmtree(os.path.join(STAGING, "neo4j"), ignore_errors=True)
    else:
        st.pop("graph_dump_skipped", None)
        t = time.time()
        neo = dump_neo4j(os.path.join(STAGING, "neo4j"))
        stats["neo4j_dump_s"] = round(time.time() - t)
        stats["neo4j_downtime_s"] = neo["downtime_s"]
        broken = ensure_mcp_servers()
        if broken:
            raise RuntimeError(f"MCP servers not answering after the Neo4j restart: {broken}")
        shutil.rmtree(os.path.join(STAGING, "memgraph"), ignore_errors=True)

    # 2) SQLite online copies + feeder watermarks
    t = time.time()
    dbs = find_sqlite(SQLITE_SCAN_ROOTS, EXCLUDES + [BASE])   # never our own staging/restore area
    sqlite_dir = os.path.join(STAGING, "sqlite")
    if os.path.isdir(sqlite_dir):
        shutil.rmtree(sqlite_dir)                              # yesterday's copies are not today's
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
        "graph_backend": GRAPH_BACKEND if not HARDENED else "neo4j",
        "neo4j_counts": neo["counts"] if neo else prev.get("neo4j_counts"),   # the graph's counts, either DB
        "neo4j_dump_fresh": bool(neo),
        "sqlite": sqlite_map,
    })
    stats["staging_s"] = round(time.time() - t)
    stats["staging_bytes"] = du_bytes(STAGING)
    if os.path.exists(os.path.join(STAGING, "neo4j", "neo4j.dump")):
        stats["neo4j_dump_bytes"] = os.path.getsize(os.path.join(STAGING, "neo4j", "neo4j.dump"))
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
    for k in ("total_bytes_processed", "data_added", "data_added_packed", "files_new",
              "files_changed", "total_files_processed"):
        stats[k] = summary.get(k)

    # 4) retention + integrity of the repository structure
    t = time.time()
    restic(retention_args(weekday), timeout=3 * 3600)
    restic(check_args(weekday), timeout=3 * 3600)
    stats["retention_check_s"] = round(time.time() - t)

    # 5) second provider: mirror the (already encrypted) repository to Dropbox
    t = time.time()
    if HARDENED and not MIRROR:                      # a second copy is optional on a new install
        m = subprocess.CompletedProcess([], 0, "", "")
        st.pop("last_mirror_ok", None)
    else:
        m = rclone(["sync", f"{BUCKET}/restic", MIRROR, "--size-only", "--transfers", "4",
                    "--tpslimit", "10", "--max-delete", "500", "--stats-one-line", "-q"],
                   check=False, timeout=4 * 3600, capture=True)
    stats["mirror_s"] = round(time.time() - t)
    if HARDENED and not MIRROR:
        st.pop("mirror_error", None)
    elif m.returncode != 0:
        st["mirror_error"] = (m.stderr or "")[-600:]
    else:
        st.pop("mirror_error", None)
        st["last_mirror_ok"] = time.time()

    stats["repo_stats"] = json.loads(restic(["stats", "--mode", "raw-data", "--json"],
                                            capture=True, timeout=1800).stdout)
    stats["total_s"] = round(time.time() - t0)
    stats["graph_counts"] = meta["neo4j_counts"]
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
    if os.path.isdir(RESTORE_DIR):
        shutil.rmtree(RESTORE_DIR)
    os.makedirs(RESTORE_DIR)
    if HARDENED:
        own(RESTORE_DIR)
    includes = ["--include", STAGING]
    for path, _ in RESTORE_SAMPLES:
        includes += ["--include", path]
    restic(["restore", snap["id"], "--target", RESTORE_DIR, *includes], timeout=3 * 3600)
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
    dump_dir = os.path.join(rstaging, "neo4j")
    snap_dir = os.path.join(rstaging, "memgraph")
    if manifest.get("graph_backend") == "memgraph":
        if os.path.exists(os.path.join(snap_dir, MEMGRAPH_SNAPSHOT)):
            restored_counts = load_snapshot_and_count(snap_dir)
            problems += compare_counts(manifest.get("neo4j_counts") or {}, restored_counts)
        else:
            problems.append("no Memgraph snapshot in the backup")
    elif os.path.exists(os.path.join(dump_dir, "neo4j.dump")):
        restored_counts = (load_dump_and_count_in_stack if HARDENED else load_dump_and_count)(dump_dir)
        problems += compare_counts(manifest.get("neo4j_counts") or {}, restored_counts)
    else:
        problems.append("no neo4j.dump in the snapshot")

    shutil.rmtree(RESTORE_DIR, ignore_errors=True)
    return {"snapshot_id": snap["short_id"], "snapshot_time": snap["time"],
            "problems": problems, "restored_counts": restored_counts,
            "sqlite_checked": len(manifest.get("sqlite", {})) - len(unverified),
            **({"sqlite_unverified": unverified} if unverified else {}),
            "files_checksummed": len(manifest["sha256"]), "duration_s": round(time.time() - t0)}


def samples_to_check(manifest: dict) -> list[tuple[str, str]]:
    """The sample files this snapshot must contain. A manifest that lists the files that existed
    at backup time (new installs: not every module is on) narrows the list; one without it means
    all of them."""
    listed = manifest.get("samples")
    return [(p, kind) for p, kind in RESTORE_SAMPLES if listed is None or p in listed]


def load_dump_and_count_in_stack(dump_dir: str) -> dict:
    """The same proof with this stack's own containers: the restored dump is loaded into a
    network-less Neo4j whose data is a scratch directory under RESTORE_DIR, owned by the
    containers' user, so nothing needs a new volume or any right the socket proxy withholds."""
    name = f"{PROJECT}-restore-test-{os.getpid()}"
    data, dumps = os.path.join(RESTORE_DIR, "neo4j-data"), os.path.join(RESTORE_DIR, "neo4j-dump")
    for d in (data, dumps):
        if os.path.isdir(d):
            shutil.rmtree(d)
        os.makedirs(d)
        own(d)
    os.replace(os.path.join(dump_dir, "neo4j.dump"), os.path.join(dumps, "neo4j.dump"))
    try:
        run(in_stack("neo4j-restore", "neo4j-admin", "database", "load", "neo4j", "--from-path=/backups",
                     "--overwrite-destination=true"), timeout=1800)
        run(in_stack("neo4j-restore", detach_as=name), capture=True, timeout=300)
        deadline = time.time() + 300
        while True:
            r = run(["docker", "exec", name, "cypher-shell", "--format", "plain", "RETURN 1"],
                    capture=True, check=False, timeout=60)
            if r.returncode == 0:
                break
            if time.time() > deadline:
                raise RuntimeError(f"throwaway Neo4j never answered: {r.stderr[-300:]}")
            time.sleep(5)
        return graph_counts(name, auth_from_env=False)
    finally:
        run(["docker", "rm", "-f", name], check=False, capture=True)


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


def load_dump_and_count(dump_dir: str) -> dict:
    """Load the dump into a throwaway, network-less Neo4j and count what is in it."""
    name, vol = f"restore-test-neo4j-{os.getpid()}", f"restore-test-neo4j-{os.getpid()}"
    os.chmod(dump_dir, 0o777)
    run(["docker", "volume", "create", vol], capture=True)
    try:
        run(["docker", "run", "--rm", *JAVA_SLICE, "--network", "none", "-v", f"{vol}:/data",
             "-v", f"{dump_dir}:/backups:ro", NEO4J_IMAGE, "neo4j-admin", "database", "load",
             "neo4j", "--from-path=/backups", "--overwrite-destination=true"], timeout=1800)
        # --hostname localhost: Neo4j resolves its own hostname at start, and with no network
        # the random container hostname is unresolvable (UnknownHostException).
        run(["docker", "run", "-d", *JAVA_SLICE, "--name", name, "--network", "none", "--hostname", "localhost",
             "-e", "NEO4J_AUTH=none", "-e", "NEO4J_server_memory_heap_max__size=2G",
             "-e", "NEO4J_server_memory_pagecache_size=1G", "-v", f"{vol}:/data", NEO4J_IMAGE],
            capture=True)
        deadline = time.time() + 300
        while True:
            r = run(["docker", "exec", name, "cypher-shell", "--format", "plain", "RETURN 1"],
                    capture=True, check=False, timeout=60)
            if r.returncode == 0:
                break
            if time.time() > deadline:
                raise RuntimeError(f"throwaway Neo4j never answered: {r.stderr[-300:]}")
            time.sleep(5)
        return graph_counts(name, auth_from_env=False)
    finally:
        run(["docker", "rm", "-f", name], check=False, capture=True)
        run(["docker", "volume", "rm", "-f", vol], check=False, capture=True)


def cmd_recover() -> int:
    """After a backup that was killed mid-run (hardened layout; the scheduler runs this every few
    minutes): start Neo4j if the dump left it stopped, and clear the "running" mark so the
    health monitor stops excusing a stopped graph."""
    import fcntl
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0                                     # a backup is running: nothing to recover
    rc = 0
    if os.path.exists(NEO4J_DOWN_MARK):
        log("a backup was interrupted while Neo4j was stopped; starting it")
        run(["docker", "start", NEO4J_CONTAINER], check=False, timeout=120)
        if wait_healthy(NEO4J_CONTAINER, 240):
            os.unlink(NEO4J_DOWN_MARK)
        else:
            rc = 1
    st = load_status()
    if st.get("running_since"):
        st.pop("running_since")
        st.update(last_backup_result="failed", last_backup_error="interrupted (the run was killed)",
                  consecutive_failures=st.get("consecutive_failures", 0) + 1, last_backup_failed=time.time())
        save_status(st)
    return rc


def cmd_run(only_restore: bool = False) -> int:
    import fcntl
    if not BUCKET:
        log("BACKUP_REMOTE is not set in config/instance.env; nothing to back up to (docs/modules/backup.md)")
        return 1
    if HARDENED:
        ensure_dirs()
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another backup run holds the lock; exiting")
        return 0
    st = load_status()
    rc = 0
    if not only_restore:
        st["running_since"] = time.time()
        save_status(st)
        try:
            stats = do_backup(st, dt.date.today().weekday())
            st.update(last_backup_ok=time.time(), last_backup_result="ok", consecutive_failures=0,
                      last_backup_stats=stats)
            st.pop("last_backup_error", None)
            if st.get("graph_dump_skipped"):
                st["last_backup_result"] = "partial"
            log(f"backup ok: {json.dumps(stats)}")
        except Exception as e:  # noqa: BLE001 — record any failure for the monitor
            st.update(last_backup_result="failed", last_backup_error=f"{type(e).__name__}: {e}"[:1000],
                      consecutive_failures=st.get("consecutive_failures", 0) + 1,
                      last_backup_failed=time.time())
            log(f"BACKUP FAILED: {e}")
            rc = 1
        st.pop("running_since", None)
        save_status(st)
        if rc:
            return rc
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
            log(f"restore test ok: {json.dumps(res)}")
    except Exception as e:  # noqa: BLE001
        st["last_restore_result"] = "failed"
        st["last_restore_test"] = {"error": f"{type(e).__name__}: {e}"[:1000], "at": time.time()}
        log(f"RESTORE TEST FAILED: {e}")
        rc = 1
        if HARDENED:                 # restored copies of secrets do not stay behind after a failure
            shutil.rmtree(RESTORE_DIR, ignore_errors=True)
    save_status(st)
    return rc


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "run"
    if cmd == "init":
        cmd_init()
        return 0
    if cmd == "run":
        return cmd_run()
    if cmd == "restore-test":
        return cmd_run(only_restore=True)
    if cmd == "recover":
        return cmd_recover()
    if cmd == "restic":
        return restic(argv[1:], check=False).returncode
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
