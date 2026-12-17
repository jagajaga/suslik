# SPDX-License-Identifier: AGPL-3.0-only
"""What a circles service may read and write, taken from stack/compose.yml's own mounts, and every file its code opens
held against that. No list of paths is kept by hand: the code's own file calls are the list (a Python audit hook sees
each one), and compose is the rule.

Run as a program it is the `python3` of one service outside Docker (tests/test_circles_mounts.py puts it on that
service's PATH): it runs the script it is given, and a file call the service's container would refuse is refused here
the same way: a write outside a writable mount is EROFS, a read of what is not mounted finds nothing. Each call is
written down, the refused ones with the reason.

Not seen: a file only looked at by C code with no audit event of its own (SQLite's own journal, so a database opened
for writing counts as a write to its directory), and what a service's own child process opens."""
from __future__ import annotations

import errno
import json
import os
import re
import runpy
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE = os.path.join(ROOT, "stack", "compose.yml")
PROFILES = {"circles", "experimental-circles"}
_stat = os.stat                                       # the real one: main() puts a checked one in its place


def compose() -> dict:
    with open(COMPOSE, encoding="utf-8") as f:
        return yaml.safe_load(f)["services"]


def names(services: dict) -> list[str]:
    """The circles services: those of its profiles, and the jobs that run the front desk's image."""
    return sorted(n for n, s in services.items() if PROFILES & set(s.get("profiles") or [])
                  or "/frontdesk:" in str(s.get("image")))


def fill(text: str, env: dict) -> str:
    """Compose's own filling of a value: ${NAME}, ${NAME:-default}, ${NAME:?why} and $$."""
    def one(m):
        if m.group(0) == "$$":
            return "$"
        name, op, rest = m.group(1), m.group(2), m.group(3)
        if env.get(name):
            return env[name]
        if op == ":-":
            return rest
        raise LookupError(f"{name} has no value in this test")
    return re.sub(r"\$\$|\$\{(\w+)(?:(:-|:\?)([^}]*))?\}", one, str(text))


def under(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip("/") + "/")


class Service:
    """One service of compose.yml, its values filled: command, environment, health check, and what is mounted where."""

    def __init__(self, name: str, svc: dict, env: dict):
        self.name, self.read_only = name, bool(svc.get("read_only"))
        self.command = [fill(x, env) for x in svc.get("command") or []]
        self.env = {k: fill(v, env) for k, v in (svc.get("environment") or {}).items()}
        self.health = [fill(x, env) for x in (svc.get("healthcheck") or {}).get("test") or []]
        self.cwd = svc.get("working_dir")
        self.image = fill(svc.get("image") or "", {"IMAGE_PREFIX": "x", "IMAGE_TAG": "x"})
        self.entry = ["python3"] if "/frontdesk:" in self.image else []      # frontdesk/Dockerfile's ENTRYPOINT
        self.mounts = {}                              # where in the container -> (from where on the host, "rw" or "ro")
        for v in svc.get("volumes") or []:
            src, dst, *mode = fill(v, env).rsplit(":", 2) if re.search(r":(ro|rw)$", v) else \
                [*fill(v, env).rsplit(":", 1), "rw"]
            self.mounts[dst] = (os.path.join(ROOT, src[2:]) if src.startswith("./") else src, mode[0])
        for t in svc.get("tmpfs") or []:
            self.mounts[t.split(":")[0]] = ("", "rw")

    def rules(self) -> dict:
        return {"name": self.name, "read_only": self.read_only, "mounts": {d: m for d, (_, m) in self.mounts.items()}}


class Rules:
    """One service's mounts as a judge of file calls. `home` stands in for the container's root: its circles/ is the
    whole of DATA_DIR/circles, so a call past the mounts is seen and not just missed."""

    def __init__(self, rules: dict, home: str):
        self.r, self.home = rules, os.path.abspath(home)
        self.seen: dict = {}                          # (what, the path in the container) -> why it is refused, or ""

    def inside(self, path: str) -> str | None:
        """The path in the container; None for a file of this machine no rule is about."""
        if under(path, self.home):
            return path[len(self.home):] or "/"
        return path if under(path, "/tmp") else None

    def mount(self, p: str) -> str | None:
        return max((d for d in self.r["mounts"] if under(p, d)), key=len, default=None)

    def exists(self, path: str) -> bool:
        """There in the container too: here, and mounted, or the way to something mounted."""
        p = self.inside(os.path.abspath(path))
        return _there(path) and (p is None or not under(p, "/circles") or self.mount(p) is not None
                                 or any(under(d, p) for d in self.r["mounts"]))

    def judge(self, what: str, path: str) -> str:
        """"" when the container would allow it; else why not. `what`: read, write or mkdir."""
        path = os.path.abspath(path)
        p = self.inside(path)
        if what == "mkdir":
            if self.exists(path):                     # a directory that is there already is no write
                return ""
            what = "write"
        if p is None:
            if what == "read" or under(path, "/dev"):
                return ""
            p = path                                  # anywhere else on the container's root
        mode = self.r["mounts"].get(self.mount(p))
        why = ""
        if what == "write" and mode != "rw":
            why = "mounted read-only" if mode else "not mounted: the container's own root is read-only" \
                if self.r["read_only"] else "not mounted: lost with the container"
        elif what == "read" and mode is None and under(p, "/circles"):     # any other path is there or it is not
            why = "not mounted: it finds nothing"
        self.seen[(what, p)] = why
        return why

    def rename(self, a: str, b: str) -> str:
        pa, pb = self.inside(os.path.abspath(a)), self.inside(os.path.abspath(b))
        why = self.judge("write", a) or self.judge("write", b)
        if not why and pa and pb and self.mount(pa) != self.mount(pb):
            why = self.seen[("write", pb)] = f"renamed across two mounts, from {pa}"
        return why


def calls(event: str, args) -> list[tuple[str, str]]:
    """The file calls in an audit event: (read, write or mkdir, path)."""
    def path(x):
        x = os.fspath(x) if isinstance(x, os.PathLike) else x
        return os.fsdecode(x) if isinstance(x, (str, bytes)) else None
    out = []
    if event == "open":
        f, _mode, flags = args
        writes = isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        out = [("write" if writes else "read", path(f))]
    elif event in ("os.listdir", "os.scandir"):
        out = [("read", path(args[0] if args[0] is not None else "."))]
    elif event == "os.mkdir":
        out = [("mkdir", path(args[0]))]
    elif event in ("os.remove", "os.rmdir", "os.chmod", "os.utime", "os.truncate", "os.chown"):
        out = [("write", path(args[0]))]
    elif event in ("os.link", "os.symlink"):
        out = [("write", path(args[1]))]
    elif event == "sqlite3.connect":
        p = path(args[0]) or ""
        if p and p != ":memory:":
            ro = p.startswith("file:") and re.search(r"[?&](mode=ro|immutable=1)", p)
            p = re.sub(r"^file:|\?.*$", "", p)
            out = [("read", p)] if ro else [("write", p), ("write", os.path.join(os.path.dirname(p), "journal"))]
    return [(w, p) for w, p in out if p]


def _there(p: str) -> bool:
    try:
        _stat(p)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------------- one service in a process of its own

def main(argv) -> None:
    """`<rules.json> <script> <args>`: the service's python3."""
    with open(argv[0], encoding="utf-8") as f:
        cfg = json.load(f)
    rules = Rules(cfg["rules"], cfg["home"])
    log = os.open(cfg["log"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    said = set()

    def note(what: str, path: str, why: str) -> None:
        key = (what, path, why)
        if key not in said:
            said.add(key)
            os.write(log, (json.dumps([rules.r["name"], "read" if what == "read" else "write", rules.inside(os.path.abspath(path)) or path, why])
                           + "\n").encode())

    def refuse(what: str, path: str, why: str):
        if why:
            no = errno.ENOENT if what == "read" else errno.EROFS
            raise OSError(no, os.strerror(no), path)

    def hook(event, args):
        if event == "os.rename":                      # os.replace's event too
            a, b = os.fsdecode(args[0]), os.fsdecode(args[1])
            why = rules.rename(a, b)
            note("write", b, why)
            refuse("write", b, why)
            return
        for what, path in calls(event, args):
            why = rules.judge(what, path)
            note(what, path, why)
            refuse(what, path, why)

    def stat(path, *a, **kw):                         # a look has no audit event: os.path.exists() and isdir()
        if isinstance(path, (str, bytes, os.PathLike)) and _there(path) and not rules.exists(os.fsdecode(path)):
            why = rules.judge("read", os.fsdecode(path))
            note("read", os.fsdecode(path), why)
            refuse("read", os.fsdecode(path), why)
        return _stat(path, *a, **kw)

    sys.argv = argv[1:]
    sys.path[0] = os.path.dirname(os.path.abspath(argv[1]))
    sys.addaudithook(hook)
    os.stat = stat
    runpy.run_path(argv[1], run_name="__main__")


if __name__ == "__main__":
    main(sys.argv[1:])
