# SPDX-License-Identifier: AGPL-3.0-only
"""Where self-administration keeps things, and the only code that touches the two directories
other parties can write to.

Three places, three levels of trust:

  GATEWAY  <the assistant's home>/selfadmin/{requests,results}   (OPENCLAW_CONFIG_DIR, else <checkout>/openclaw)
           The assistant writes requests and reads results here. Everything in it is hostile
           input: it is opened without following links, size-capped and parsed strictly.
  PANEL    <checkout>/secrets-panel/data/selfadmin/
           The web panel reads `view.json` and writes owner decisions. The panel is powerless
           by design, so a decision is only a claim until the code in it is verified here.
  STATE    <state>/selfadmin/   (outside every directory the assistant's container mounts)
           The approval secret, request records, standing grants, undo snapshots, audit log.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets as pysecrets
import stat
import sys
import time

PKG = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("SELFADMIN_ROOT") or os.path.dirname(PKG)
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(PKG), "config"))
import instance_settings as settings  # noqa: E402

MAX_REQUEST_BYTES = 600_000
MAX_DECISION_BYTES = 4_000


def cfg(key: str, default: str = "") -> str:
    return settings.get(key, default)


def state_dir() -> str:
    base = os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik")
    return os.path.join(base, "selfadmin")


def gateway_dir() -> str:
    return os.environ.get("SELFADMIN_GATEWAY_DIR") or os.path.join(settings.openclaw_home(ROOT), "selfadmin")


def panel_dir() -> str:
    base = os.environ.get("PANEL_DATA") or os.path.join(ROOT, "secrets-panel", "data")
    return os.path.join(base, "selfadmin")


def spath(*parts: str) -> str:
    return os.path.join(state_dir(), *parts)


def ensure_dirs() -> None:
    for d in (state_dir(), spath("requests"), spath("undo"), spath("outbox"), spath("proposals")):
        os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(state_dir(), 0o700)
    for d in (panel_dir(), os.path.join(panel_dir(), "decisions"), os.path.join(panel_dir(), "diffs")):
        os.makedirs(d, mode=0o700, exist_ok=True)
    # The assistant can write in the parent of these, so they are made one component at a time
    # without following a link it may have planted.
    g = gateway_dir()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    top = os.open(os.path.realpath(os.path.dirname(g)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        _mkdir_at(top, os.path.basename(g))
        fd = os.open(os.path.basename(g), flags, dir_fd=top)
        try:
            for d in ("requests", "results"):
                _mkdir_at(fd, d)
        finally:
            os.close(fd)
    finally:
        os.close(top)


def _mkdir_at(parent_fd: int, name: str) -> None:
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass


# ----------------------------------------------------------------------------- hostile directories

class Jail:
    """One directory, reached without following a link in its last two components, and used only
    through its descriptor: a name inside it can be swapped for a link at any moment, and
    neither a read nor a write here follows one."""

    def __init__(self, parent: str, name: str, sub: str | None = None):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        top = os.open(os.path.realpath(parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open(name, flags, dir_fd=top)
        finally:
            os.close(top)
        if sub is not None:
            try:
                inner = os.open(sub, flags, dir_fd=fd)
            finally:
                os.close(fd)
            fd = inner
        self.fd = fd

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def names(self, suffix: str = ".json") -> list[str]:
        return sorted(n for n in os.listdir(self.fd) if n.endswith(suffix) and not n.startswith("."))

    def read(self, name: str, limit: int) -> bytes | None:
        """The content of a regular file of at most `limit` bytes, else None."""
        if "/" in name or name in (".", ".."):
            return None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return None
            return os.read(fd, limit + 1)[:limit]
        finally:
            os.close(fd)

    def remove(self, name: str) -> None:
        """Make `name` disappear from the listing whatever it is: a file is unlinked, an empty
        directory removed, anything else renamed to a dot-name (the unit's glob skips those)."""
        for attempt in (lambda: os.unlink(name, dir_fd=self.fd), lambda: os.rmdir(name, dir_fd=self.fd),
                        lambda: os.rename(name, f".bad-{pysecrets.token_hex(4)}", src_dir_fd=self.fd, dst_dir_fd=self.fd)):
            try:
                attempt()
                return
            except FileNotFoundError:
                return
            except OSError:
                continue

    def write(self, name: str, data: bytes) -> None:
        """Create-new then rename: an existing name (a link, a hard link) is replaced, never
        written through."""
        if "/" in name or name.startswith("."):
            raise ValueError("bad name")
        tmp = f".{name}.{pysecrets.token_hex(6)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)


def gateway_jail(sub: str) -> Jail:
    g = gateway_dir()
    return Jail(os.path.dirname(g), os.path.basename(g), sub)


def decisions_jail() -> Jail:
    return Jail(panel_dir(), "decisions")


# ----------------------------------------------------------------------------- private state

def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, obj, mode: int = 0o600) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def record_path(rid: str) -> str:
    return spath("requests", f"{rid}.json")


def load_record(rid: str) -> dict | None:
    return load_json(record_path(rid), None)


def save_record(rec: dict) -> None:
    save_json(record_path(rec["id"]), rec)


def records() -> list[dict]:
    out = []
    try:
        names = os.listdir(spath("requests"))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            rec = load_json(spath("requests", n), None)
            if isinstance(rec, dict):
                out.append(rec)
    return sorted(out, key=lambda r: r.get("created", 0))


class Lock:
    """One ops run at a time (a hand-run command never races the unit)."""

    def __enter__(self):
        os.makedirs(state_dir(), mode=0o700, exist_ok=True)
        self.f = open(spath(".lock"), "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.f.close()


# ----------------------------------------------------------------------------- audit

def _clean(s) -> str:
    return "".join(ch if ch.isprintable() and ch not in "\t\n\r" else " " for ch in str(s))[:400]


def audit(redactor, rid: str, actor: str, event: str, verb: str = "", detail: str = "") -> None:
    """One line per event: time, request, who, what, verb, detail. The detail goes through the
    redactor: key names and non-secret values only."""
    line = "\t".join([time.strftime("%Y-%m-%dT%H:%M:%S%z"), _clean(rid) or "-", _clean(actor), _clean(event),
                      _clean(verb) or "-", _clean(redactor.text(str(detail)))]) + "\n"
    fd = os.open(spath("audit.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def audit_tail(n: int = 20) -> list[str]:
    try:
        with open(spath("audit.log"), encoding="utf-8") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-n:]]
    except OSError:
        return []
