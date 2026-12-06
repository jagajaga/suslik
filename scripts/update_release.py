#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Update a server made from a release (the setup page, or setup.sh by hand) to a newer release, in place.

    update_release.py --staged DIR        update the checkout to the release unpacked in DIR (run by
                                          `setup.sh update` of the newer release, as root)
    update_release.py --finish            the second half, run from the checkout's own (new) code
    update_release.py --rollback          put back the release files the last update replaced
    update_release.py manifest DIR        print DIR's MANIFEST.sha256 (scripts/release-assets.sh)
    update_release.py drift DIR [--manifest FILE]
                                          list the release files of DIR that differ from its manifest
    common: [--checkout /opt/suslik] [--state /var/lib/suslik-setup] [--data-root /opt/suslik-data]

A release install is the release tarball unpacked at /opt/suslik, and its own state lives in the same
tree (config/instance.env, secrets.env, .env, state/, data/, openclaw/...; the scheduler and the apps'
helpers rewrite some of it while they run). So the update never moves or copies the checkout: it
replaces the release's own files in place and leaves every other file alone. MANIFEST.sha256 (in the
tarball, written by scripts/release-assets.sh) says which files are the release's and what they hold.

The update, each step printed, nothing restarted before step 4:
  1. plan: the old manifest against the new one. A release file changed on this server (drift) or a
     file of this server where the new release puts one (a collision) stops the update, listed.
  2. images: the new release's own images pulled by digest (images.lock) and tagged :v<new>, never
     built; the old ones stay. The pinned third-party images too.
  3. backup: the release files about to be replaced or removed, into DATA_ROOT/update-backup/v<old>.
  4. the writers stop (scheduler, suslik-connect, selfadmin), the new files go in (each through a
     temporary file and a rename, the tarball's mode, the checkout's owner), the files the new release
     dropped go, VERSION and MANIFEST.sha256 last. New settings get their defaults.
  5. --finish, from the new code: stack-init.py, render-openclaw.py --update, then every container is
     recreated (`up --force-recreate`: a single-file bind mount still holds the replaced file).
  6. health: up to 10 minutes. Not healthy: it says so and prints the rollback command. Nothing is
     rolled back by itself: the new release may have migrated data.
A journal in the setup's private directory lets the same command resume after a crash.

Stdlib only. Every effect (commands, sleeping, the clock, ownership, free disk) is injected, so the
tests start nothing (tests/test_update_release.py).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import images_lock  # noqa: E402
import pins  # noqa: E402

MANIFEST = "MANIFEST.sha256"
CHECKOUT = "/opt/suslik"
STATE = "/var/lib/suslik-setup"
DATA_ROOT = "/opt/suslik-data"
# The services that rewrite files in the checkout while they run: stopped before the files change.
WRITERS = ("scheduler", "suslik-connect", "selfadmin")
HEALTH_WAIT = 10 * 60
POLL = 5
SPARE = 3 << 30          # room for the new images beside the backup and the new files
# The Telegram backup's prebuilt tools: not in the manifest (setup.sh fetches them for this machine and
# checks them against telegram-backup/prebuilt/SHA256SUMS, which is), but the release's all the same.
PREBUILT = "telegram-backup/prebuilt"
DIR = "directory"         # entry_hash of something that is neither a file nor a link
# The journal's steps, in order: planned, images pulled, backed up, writing, written (then --finish).
PLANNED, PULLED, BACKED_UP, WRITING, WRITTEN = range(5)


class Refused(Exception):
    """Said to the person updating; nothing on the server was changed by what refused."""


# -- the manifest ----------------------------------------------------------------------------------

def entry_hash(path: str) -> str | None:
    """sha256 of a file's bytes; of b"symlink\\0" + its target for a link; DIR for anything else; None: absent."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        return hashlib.sha256(b"symlink\0" + os.readlink(path).encode()).hexdigest()
    if not os.path.isfile(path):
        return DIR
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def make_manifest(root: str) -> str:
    """`<sha256>  <path>` for every file and link of the tree, sorted, MANIFEST.sha256 itself left out."""
    lines = []
    for top, dirs, files in os.walk(root):
        for name in sorted(dirs):
            if os.path.islink(os.path.join(top, name)):
                files.append(name)                        # a link to a directory is an entry, not a tree
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(top, d)))
        for name in files:
            rel = os.path.relpath(os.path.join(top, name), root)
            if rel == MANIFEST:
                continue
            if "\n" in rel or "\r" in rel:
                raise ValueError(f"a file name with a line break: {rel!r}")
            lines.append((rel, entry_hash(os.path.join(root, rel))))
    return "".join(f"{h}  {rel}\n" for rel, h in sorted(lines))


def _safe_rel(rel: str) -> bool:
    return (bool(rel) and not rel.startswith("/") and os.path.normpath(rel) == rel
            and rel != ".." and not rel.startswith("../") and rel != MANIFEST)


def parse_manifest(text: str) -> dict[str, str]:
    out = {}
    for n, line in enumerate(text.splitlines(), 1):
        m = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not m or not _safe_rel(m.group(2)):
            raise ValueError(f"{MANIFEST} line {n} is not `<sha256>  <relative path>`")
        out[m.group(2)] = m.group(1)
    if not out:
        raise ValueError(f"{MANIFEST} is empty")
    return out


def read_manifest(root: str) -> dict[str, str]:
    with open(os.path.join(root, MANIFEST), encoding="utf-8") as f:
        return parse_manifest(f.read())


def drift(root: str, manifest: dict[str, str]) -> list[str]:
    """Release files of `root` whose content differs from the manifest (a missing one is not drift)."""
    return sorted(rel for rel, want in manifest.items() if (got := entry_hash(os.path.join(root, rel))) not in (None, want))


def tools(root: str) -> dict[str, str]:
    """The prebuilt Telegram tools present in `root`: the files its telegram-backup/prebuilt/SHA256SUMS
    names (setup.sh fetched them and checked them against it)."""
    d = os.path.join(root, PREBUILT)
    try:
        with open(os.path.join(d, "SHA256SUMS"), encoding="utf-8") as f:
            names = sorted({m.group(1) for line in f if (m := re.fullmatch(r"[0-9a-f]{64}  ([A-Za-z0-9._-]+)", line.strip()))})
    except (OSError, UnicodeDecodeError):
        return {}
    return {f"{PREBUILT}/{n}": entry_hash(os.path.join(d, n)) for n in names
            if os.path.isfile(os.path.join(d, n)) and not os.path.islink(os.path.join(d, n))}


def version_key(v: str) -> tuple:
    """Release order: 1.0.0-rc2 < 1.0.0-rc10 < 1.0.0 < 1.0.1 (semantic versioning, numbers inside a
    pre-release part compared as numbers)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", v)
    if not m:
        raise ValueError(f"not a version: {v!r}")
    nums = [int(x) for x in m.group(1).split(".")]
    nums += [0] * (3 - len(nums))
    pre = m.group(2)
    tail = (1,) if pre is None else (0, *[tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", p)) for p in pre.split(".")])
    return (*nums, tail)


def read_version(root: str) -> str:
    with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
        return f.readline().strip()


# -- settings files (config/instance.env: the installer's format, scripts/installer.py) ---------------

def parse_env(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            value = m.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            out[m.group(1)] = value
    return out


def _quote(value: str) -> str:
    return f'"{value}"' if re.search(r"[\s,=#]", value) else value


def merge_env(text: str, updates: dict[str, str]) -> str:
    left, lines = dict(updates), []
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        lines.append(f"{m.group(1)}={_quote(left.pop(m.group(1)))}" if m and m.group(1) in left else line)
    if left:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"{k}={_quote(v)}" for k, v in left.items()]
    return "\n".join(lines) + "\n"


def new_defaults(current: dict[str, str], example: dict[str, str]) -> dict[str, str]:
    """Settings the new release's config/instance.example.env gives a default and this server lacks."""
    return {k: v for k, v in example.items()      # which images run is the release's images.lock, not a default
            if k not in current and v and not k.startswith("IMAGE_") and not set(v) & set('"$\\`') and "\n" not in v}


# -- the plan ----------------------------------------------------------------------------------------

class Plan(NamedTuple):
    old: str                    # versions
    new: str
    write: list[str]            # release files to put in from the new tree (new, changed or missing here)
    remove: list[str]           # files of the old release the new one dropped
    backup: list[str]           # what is here now and gets replaced or removed (kept for --rollback)
    added: list[str]            # paths the old release did not have (a rollback removes them)
    old_hash: dict[str, str]    # the old release's content of each path above, where it had one
    new_hash: dict[str, str]


def plan(checkout: str, staged: str) -> Plan:
    """What the update will change; raises Refused (listing every file) on drift or a collision."""
    try:
        old_v, new_v = read_version(checkout), read_version(staged)
        old_m, new_m = read_manifest(checkout), read_manifest(staged)
    except (OSError, ValueError) as e:
        raise Refused(f"cannot read the releases' manifests ({e})") from None
    bad = drift(staged, new_m) + sorted(rel for rel in new_m if entry_hash(os.path.join(staged, rel)) is None)
    if bad:
        raise Refused(f"the unpacked new release does not match its own manifest: {', '.join(bad[:10])}")
    if version_key(new_v) < version_key(old_v):
        raise Refused(f"v{new_v} is older than this server's v{old_v}; an update never goes back")
    old_all, new_all = {**old_m, **tools(checkout)}, {**new_m, **tools(staged)}
    write, remove, backup, added, drifted, collide = [], [], [], [], [], []
    for rel in sorted(new_all):
        if _bad_parent(checkout, rel):
            collide.append(rel)
            continue
        disk = entry_hash(os.path.join(checkout, rel))
        if disk == new_all[rel]:
            continue
        if rel in old_all:
            if disk is None:
                write.append(rel)
            elif disk == old_all[rel]:
                write.append(rel)
                backup.append(rel)
            else:
                drifted.append(rel)
        elif disk is None:
            write.append(rel)
            added.append(rel)
        else:
            collide.append(rel)
    for rel in sorted(set(old_all) - set(new_all)):
        disk = entry_hash(os.path.join(checkout, rel))
        if disk is None:
            continue
        if disk == old_all[rel] and not _bad_parent(checkout, rel):
            remove.append(rel)
            backup.append(rel)
        else:
            drifted.append(rel)
    problems = []
    if drifted:
        problems.append("these files of the release were changed on this server, and the update would replace "
                        "them: " + ", ".join(drifted) + ". Put the release's copy back (the new release's is in "
                        f"{staged}) or keep your change somewhere else, then run the update again")
    if collide:
        problems.append("the new release puts its own file where this server has one of its own: "
                        + ", ".join(collide) + ". Move them away, then run the update again")
    if problems:
        raise Refused("; ".join(problems))
    keep = set(write) | set(remove)
    return Plan(old_v, new_v, write, remove, sorted(backup), added,
                {r: old_all[r] for r in keep if r in old_all}, {r: new_all[r] for r in keep if r in new_all})


def _bad_parent(root: str, rel: str) -> bool:
    """A directory on the way to `rel` that is a link or a file: never written through."""
    path = root
    for part in rel.split("/")[:-1]:
        path = os.path.join(path, part)
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
            return True
    return False


# -- the effects -------------------------------------------------------------------------------------

def real_run(argv, input=None, cwd=None):
    p = subprocess.run(list(argv), input=input, capture_output=True, text=True, cwd=cwd, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def real_chown(path: str, uid: int, gid: int) -> None:
    if os.getuid() == 0:
        os.lchown(path, uid, gid)


def say(text: str) -> None:
    print(text, flush=True)


class Updater:
    def __init__(self, checkout=CHECKOUT, state=STATE, data_root=DATA_ROOT, *, run=real_run, out=say,
                 sleep=time.sleep, clock=time.time, chown=real_chown, disk_free=None, execv=os.execv):
        self.checkout, self.state, self.data_root = checkout.rstrip("/"), state.rstrip("/"), data_root.rstrip("/")
        self.private = self.state + ".private"
        self.journal_path = os.path.join(self.private, "update.json")
        self.backups = os.path.join(self.data_root, "update-backup")
        self.run, self.out, self.sleep, self.clock, self.chown = run, out, sleep, clock, chown
        self.disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
        self.execv = execv
        self.stack = os.path.join(self.checkout, "scripts", "stack")
        self._lock_fd = None

    # -- plumbing

    def _private_dir(self) -> None:
        if os.path.islink(self.private):
            raise Refused(f"{self.private} is a symlink")
        os.makedirs(self.private, mode=0o700, exist_ok=True)
        os.chmod(self.private, 0o700)

    def lock(self) -> None:
        self._private_dir()
        fd = os.open(os.path.join(self.private, "update.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise Refused("another update or rollback is running (journalctl -u suslik-update)") from None
        self._lock_fd = fd

    def rollback_command(self) -> str:
        return f"sudo python3 {self.checkout}/scripts/update_release.py --rollback"

    def result(self, rc: int) -> None:
        """The exit status, for setup.sh, which follows the update's log and cannot see its unit's own."""
        try:
            self._private_dir()
            _write_json(os.path.join(self.private, "update.result"), rc)
        except (OSError, Refused):
            pass

    def unlock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def journal(self) -> dict | None:
        try:
            with open(self.journal_path, encoding="utf-8") as f:
                j = json.load(f)
            return j if isinstance(j, dict) else None
        except FileNotFoundError:
            return None
        except ValueError:
            raise Refused(f"{self.journal_path} is damaged; look at it, then remove it and run the update again") from None

    def save(self, j: dict) -> None:
        _write_json(self.journal_path, j)

    def owner(self) -> tuple[int, int]:
        st = os.stat(self.checkout)
        return st.st_uid, st.st_gid

    def command(self, argv: list[str], what: str, input: str | None = None, check: bool = True) -> tuple[int, str]:
        rc, text = self.run(argv, input=input, cwd=self.checkout)
        if check and rc != 0:
            tail = "\n".join((text or "").strip().splitlines()[-15:])
            raise Refused(f"{what} failed (exit {rc})" + (f":\n{tail}" if tail else ""))
        return rc, text or ""

    def services(self) -> dict[str, tuple[str, str]]:
        _, text = self.run([self.stack, "ps", "-a", "--format", "json"], cwd=self.checkout)
        text = (text or "").strip()
        try:
            rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.startswith("{")]
        except ValueError:
            rows = []
        return {r.get("Service", "?"): (r.get("State", ""), r.get("Health", "")) for r in rows}

    def settings(self) -> dict[str, str]:
        try:
            with open(os.path.join(self.checkout, "config", "instance.env"), encoding="utf-8") as f:
                return parse_env(f.read())
        except FileNotFoundError:
            raise Refused(f"{self.checkout}/config/instance.env is missing: this server was never set up") from None

    # -- 1. plan

    def check_install(self) -> None:
        if os.path.exists(os.path.join(self.checkout, ".git")):
            raise Refused(f"{self.checkout} is a git checkout: update it with `git pull && ./install`")
        if not os.path.isfile(os.path.join(self.checkout, MANIFEST)):
            raise Refused(f"{self.checkout} has no {MANIFEST}: it was not made from a release")

    def preflight(self, p: Plan, staged: str) -> dict[str, str]:
        """The checks that need the settings: images, secrets, disk. Returns the settings to change."""
        s = self.settings()
        if s.get("STACK_LAYOUT") != "hardened":
            raise Refused("config/instance.env does not say STACK_LAYOUT=hardened; this is not a setup-page server")
        old_lock, new_lock = _lock(self.checkout), _lock(staged)
        if s.get("IMAGE_SOURCE") != "pull" or old_lock is None:
            raise Refused("this server builds its own images (IMAGE_SOURCE is not pull with the release's images.lock); "
                          "an update never builds. Update it as a git checkout instead (docs/UPDATES.md)")
        if not images_lock.applies(old_lock, s):
            raise Refused("config/instance.env names images of its own choosing (IMAGE_REGISTRY, IMAGE_NAMESPACE or "
                          "IMAGE_TAG differ from the release's images.lock); the update leaves such a server alone")
        if new_lock is None:
            raise Refused(f"v{p.new} has no images.lock: its images would have to be built here, which an update never does")
        changes = {}
        if (new_lock.registry, new_lock.namespace) != (old_lock.registry, old_lock.namespace):
            changes = {k: v for k, v in images_lock.settings(new_lock).items() if k != "IMAGE_SOURCE"}
        example = _read_env(os.path.join(staged, "config", "instance.example.env"))
        changes.update(new_defaults(s, example))
        if not images_lock.applies(new_lock, {**s, **changes}):
            raise Refused("the new release's images.lock does not fit this server's settings")
        self.check_secrets(staged, {**s, **changes}, s)
        need = sum(_size(os.path.join(self.checkout, r)) for r in p.backup) \
            + sum(_size(os.path.join(staged, r)) for r in p.write) + SPARE
        for where in (self.checkout, self.data_root if os.path.isdir(self.data_root) else self.checkout):
            free = self.disk_free(where)
            if free < need:
                raise Refused(f"{where}: {free >> 20} MB free, the update needs about {need >> 20} MB "
                              "(the new images, the new files and the backup of the old ones)")
        return changes

    def check_secrets(self, staged: str, new_settings: dict[str, str], old_settings: dict[str, str]) -> None:
        """A key the new release needs that the old one did not, and this server does not have: stop now."""
        have = {k for k, v in _read_env(os.path.join(self.checkout, "secrets.env")).items() if v}
        def required(root: str, settings: dict[str, str]) -> set[str] | None:
            rc, text = self.run([sys.executable, "-I", "-c", REQUIRED_SECRETS, root], input=json.dumps(settings), cwd=root)
            try:
                return set(json.loads(text.strip().splitlines()[-1])) if rc == 0 else None
            except (ValueError, IndexError):
                return None
        new = required(staged, new_settings)
        if new is None:
            raise Refused("could not read which keys the new release needs (scripts/installer.py)")
        old = required(self.checkout, old_settings) or set()
        missing = sorted(new - old - have)
        if missing:
            raise Refused(f"v{read_version(staged)} needs {', '.join(missing)}, which this server does not have. "
                          f"Set it first: sudo {self.checkout}/install secret NAME")

    # -- 2. images

    def images(self, staged: str) -> None:
        lock = _lock(staged)
        _, text = self.command([self.stack, "profiles"], "reading the stack's profiles")
        active = set(text.split())
        services = _active_services(staged, active)
        self.out(f"Pulling the images of v{read_version(staged)} from {lock.prefix} by digest (nothing restarts yet)...")
        try:
            images_lock.fetch(lock, staged, self.stack, lambda argv: self.run(argv, cwd=self.checkout),
                              lambda t: self.out("  " + t.splitlines()[0]), tuple(services), clock=self.clock, build=False)
        except RuntimeError as e:
            raise Refused(f"{e}; nothing on this server was changed") from None
        for ref in _third_party(staged, active):
            if self.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref], cwd=self.checkout)[0] == 0:
                continue
            rc, text = self.run(["docker", "pull", "-q", ref], cwd=self.checkout)
            if rc != 0:
                tail = (text or "").strip().splitlines()[-1:] or [""]
                raise Refused(f"could not download {ref} ({tail[0][:200]}); nothing on this server was changed")
            self.out(f"  images: pulled {ref}")

    # -- 3. backup

    def backup_dir(self, old: str) -> str:
        return os.path.join(self.backups, f"v{old}")

    def make_backup(self, p: Plan, fresh: bool, staged: str, changes: dict[str, str]) -> str:
        if os.path.islink(self.backups):
            raise Refused(f"{self.backups} is a symlink")
        os.makedirs(self.backups, mode=0o700, exist_ok=True)
        os.chmod(self.backups, 0o700)
        d = self.backup_dir(p.old)
        if fresh:
            for name in os.listdir(self.backups):       # one step back: only the newest backup is kept
                shutil.rmtree(os.path.join(self.backups, name), ignore_errors=True)
        os.makedirs(os.path.join(d, "files"), mode=0o700, exist_ok=True)
        for rel in p.backup:
            dst = os.path.join(d, "files", rel)
            if not os.path.lexists(dst):               # a resumed run never backs up what it already replaced
                _copy(os.path.join(self.checkout, rel), dst, None, lambda *a: None)
        if not os.path.lexists(os.path.join(d, MANIFEST)):
            _copy(os.path.join(self.checkout, MANIFEST), os.path.join(d, MANIFEST), None, lambda *a: None)
        before = self.settings()
        _write_json(os.path.join(d, "update.json"), {
            "from": p.old, "to": p.new, "write": p.write, "remove": p.remove, "added": p.added,
            "old_hash": p.old_hash, "new_hash": p.new_hash,
            "settings_before": {k: before.get(k) for k in changes}})
        return d

    # -- 4. write

    def stop_writers(self) -> None:
        running = [s for s, (state, _) in self.services().items() if s in WRITERS and state == "running"]
        if running:
            self.out(f"Stopping {', '.join(sorted(running))} while the files change...")
            self.command([self.stack, "stop", *sorted(running)], "stopping " + ", ".join(sorted(running)))

    def write(self, p: Plan, staged: str, changes: dict[str, str]) -> None:
        """The new files, the dropped ones removed, the new settings, then VERSION and MANIFEST.sha256: until
        those two are in, the checkout still says the old release, and a run that stopped half way resumes."""
        owner = self.owner()
        for rel in [r for r in p.write if r != "VERSION"]:
            self._put(staged, rel, p, owner)
        for rel in p.remove:
            dst = os.path.join(self.checkout, rel)
            got = entry_hash(dst)
            if got is None:
                continue
            if got != p.old_hash[rel]:
                raise Refused(f"{rel} changed while the update ran; nothing more was written. Run the update again")
            os.unlink(dst)
            _prune(self.checkout, os.path.dirname(rel))
        if changes:
            path = os.path.join(self.checkout, "config", "instance.env")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if any(parse_env(text).get(k) != v for k, v in changes.items()):
                _write_like(path, merge_env(text, changes), self.chown)
            self.out("  settings: " + ", ".join(f"{k}={v}" for k, v in changes.items()))
        if "VERSION" in p.write:
            self._put(staged, "VERSION", p, owner)
        _copy(os.path.join(staged, MANIFEST), os.path.join(self.checkout, MANIFEST), owner, self.chown)

    def _put(self, staged: str, rel: str, p: Plan, owner: tuple[int, int]) -> None:
        dst = os.path.join(self.checkout, rel)
        got = entry_hash(dst)
        if got == p.new_hash[rel]:
            return                                               # a resumed run: already in
        if got is not None and got != p.old_hash.get(rel):
            raise Refused(f"{rel} changed while the update ran; nothing more was written. Run the update again")
        _copy(os.path.join(staged, rel), dst, owner, self.chown)

    # -- the update

    def update(self, staged: str) -> int:
        self.lock()
        try:
            return self._update(staged.rstrip("/"))
        finally:
            self.unlock()

    def finish(self) -> int:
        self.lock()
        try:
            return self._finish()
        finally:
            self.unlock()

    def rollback(self) -> int:
        self.lock()
        try:
            return self._rollback()
        finally:
            self.unlock()

    def _update(self, staged: str) -> int:
        self.check_install()
        j = self.journal()
        new_v = read_version(staged)
        if j and (j.get("to") != new_v or j.get("staged") != staged):
            if _step(j) >= WRITING:
                raise Refused(f"an update to v{j.get('to')} stopped half way: run its own command again to finish it, "
                              f"or roll back: {self.rollback_command()}")
            j = None                                             # nothing was written: start this one afresh
        fresh = j is None
        if fresh:
            self.out(f"Planning the update of {self.checkout} to v{new_v}...")
            p = plan(self.checkout, staged)
            if not p.write and not p.remove and p.old == p.new:
                self.out(f"This server is already at v{new_v}.")
                return 0
            changes = self.preflight(p, staged)
            states = self.services()
            bad = sorted(s for s, (st, h) in states.items() if st != "running" or h not in ("", "healthy"))
            if bad:
                self.out(f"  note: not healthy before the update: {', '.join(bad)}")
            j = {"from": p.old, "to": p.new, "staged": staged, "phase": PLANNED, "plan": p._asdict(), "changes": changes}
            self.save(j)
            self.out(f"  v{p.old} -> v{p.new}: {len(p.write)} files to write, {len(p.remove)} to remove")
        else:
            self.out(f"Resuming the update to v{new_v} (it stopped after step {_step(j) + 1} of 5)...")
            p, changes = Plan(**j["plan"]), j.get("changes") or {}
        if _step(j) < PULLED:
            self.images(staged)
            j["phase"] = PULLED
            self.save(j)
        if _step(j) < BACKED_UP:
            j["backup"] = self.make_backup(p, fresh, staged, changes)
            j["phase"] = BACKED_UP
            self.save(j)
            self.out(f"  the files it replaces are kept in {j['backup']}")
        if _step(j) < WRITTEN:
            self.stop_writers()
            j["phase"] = WRITING
            self.save(j)
            self.out(f"Writing the files of v{p.new}...")
            self.write(p, staged, changes)
            j["phase"] = WRITTEN
            self.save(j)
        self.unlock()
        # The rest runs the new code of the checkout itself (ROOT = the checkout).
        self.out("Applying it with the new release's own code...")
        self.execv(sys.executable, [sys.executable, os.path.join(self.checkout, "scripts", "update_release.py"),
                                    "--finish", "--checkout", self.checkout, "--state", self.state,
                                    "--data-root", self.data_root])
        return 0

    def _finish(self) -> int:
        j = self.journal()
        if not j or _step(j) != WRITTEN:
            raise Refused("there is no update to finish")
        if read_version(self.checkout) != j["to"]:
            raise Refused(f"{self.checkout} is not at v{j['to']}; run the update again")
        try:
            self.apply()
        except Refused as e:
            raise Refused(f"{e}\nThe files of v{j['to']} are in place. Put right what failed and run the same update "
                          f"command again (it finishes this update), or go back: {self.rollback_command()}") from None
        bad = self.wait_healthy()
        os.unlink(self.journal_path)
        staged = j.get("staged") or ""
        if staged.startswith(self.private + os.sep):
            shutil.rmtree(staged, ignore_errors=True)          # the unpacked release: no longer needed
        if bad:
            self.out(f"Updated v{j['from']} -> v{j['to']}, but not healthy after {HEALTH_WAIT // 60} minutes: {', '.join(bad)}")
            self.out(f"  Look at: {self.stack} logs <service>")
            self.out(f"  To go back to the previous release: {self.rollback_command()}")
            return 1
        self.out(f"Updated v{j['from']} -> v{j['to']}. The replaced files are kept in {j.get('backup', '')} "
                 f"({self.rollback_command()} goes back to them).")
        return 0

    # -- 5. and 6.

    def apply(self) -> None:
        """Render the generated config with the checkout's code and recreate every container."""
        home = self.settings().get("OPENCLAW_CONFIG_DIR") or self.settings().get("OPENCLAW_DIR") \
            or os.path.join(self.checkout, "openclaw")
        py = sys.executable
        self.command([py, os.path.join(self.checkout, "scripts", "stack-init.py")], "scripts/stack-init.py")
        self.command([py, "-c", TAKE_OWNERSHIP, self.checkout], "handing the new files to the containers' user")
        self.command([py, os.path.join(self.checkout, "scripts", "render-openclaw.py"), "--update",
                      os.path.join(home, "openclaw.json")], "scripts/render-openclaw.py --update")
        self.out("Recreating every container (a minute or two without the assistant)...")
        self.command([self.stack, "up", "-d", "--remove-orphans", "--force-recreate", "--no-build"], "starting the stack")

    def wait_healthy(self) -> list[str]:
        deadline, bad = self.clock() + HEALTH_WAIT, ["nothing started"]
        self.out(f"Waiting for the services to report healthy (up to {HEALTH_WAIT // 60} minutes)...")
        while True:
            states = self.services()
            bad = [f"{n} ({s}{'/' + h if h else ''})" for n, (s, h) in sorted(states.items())
                   if s != "running" or h not in ("", "healthy")]
            if states and not bad:
                for n, (s, h) in sorted(states.items()):
                    self.out(f"  {n}: {h or s}")
                return []
            if self.clock() >= deadline:
                return bad or ["nothing started"]
            self.sleep(POLL)

    # -- rollback

    def _rollback(self) -> int:
        self.check_install()
        j = self.journal()
        now = read_version(self.checkout)
        record, d = None, ""
        for name in sorted(os.listdir(self.backups)) if os.path.isdir(self.backups) else []:
            r = _read_json(os.path.join(self.backups, name, "update.json"))
            if r and (r.get("to") == now or (j and j.get("backup") == os.path.join(self.backups, name))):
                record, d = r, os.path.join(self.backups, name)
        if record is None:
            raise Refused(f"there is no update of v{now} to roll back (one step back only)")
        self.out(f"Rolling back v{record['to']} -> v{record['from']}...")
        self.stop_writers()
        owner = self.owner()
        new_hash, old_hash = record["new_hash"], record["old_hash"]
        files = os.path.join(d, "files")
        restore = [r for r in record["write"] + record["remove"] if os.path.lexists(os.path.join(files, r))]
        for rel in [r for r in restore if r != "VERSION"] + [r for r in restore if r == "VERSION"]:
            got = entry_hash(os.path.join(self.checkout, rel))
            if got not in (None, new_hash.get(rel), old_hash.get(rel)):
                self.out(f"  {rel} was changed since the update; putting the old release's copy back anyway")
            _copy(os.path.join(files, rel), os.path.join(self.checkout, rel), owner, self.chown)
        for rel in record["added"]:
            path = os.path.join(self.checkout, rel)
            if entry_hash(path) == new_hash.get(rel):
                os.unlink(path)
                _prune(self.checkout, os.path.dirname(rel))
            elif os.path.lexists(path):
                self.out(f"  {rel} was changed since the update; left in place")
        before = {k: v for k, v in (record.get("settings_before") or {}).items() if v is not None}
        if before:
            path = os.path.join(self.checkout, "config", "instance.env")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            _write_like(path, merge_env(text, before), self.chown)
        _copy(os.path.join(d, MANIFEST), os.path.join(self.checkout, MANIFEST), owner, self.chown)
        os.unlink(os.path.join(d, "update.json"))                # one step back only
        if os.path.exists(self.journal_path):
            os.unlink(self.journal_path)
        self.apply()
        bad = self.wait_healthy()
        if bad:
            self.out(f"Rolled back to v{record['from']}, but not healthy after {HEALTH_WAIT // 60} minutes: {', '.join(bad)}")
            return 1
        self.out(f"Rolled back to v{record['from']}. Data the newer release changed was not changed back "
                 "(restore a backup for that: docs/UPDATES.md).")
        return 0


# Which keys a release requires for these settings (its own scripts/installer.py, run with that tree as ROOT).
REQUIRED_SECRETS = ("import json, os, sys\nsys.path.insert(0, os.path.join(sys.argv[1], 'scripts'))\n"
                    "import installer\nprint(json.dumps(sorted(installer.required_secrets(json.load(sys.stdin)))))\n")
# The checkout and the data directories to the containers' user, as the installer does around stack-init.
TAKE_OWNERSHIP = ("import os, sys\nsys.path.insert(0, os.path.join(sys.argv[1], 'scripts'))\n"
                  "import installer\ninstaller.take_ownership(installer.settings_now())\n")


def _step(j: dict) -> int:
    step = j.get("phase", PLANNED)
    if not isinstance(step, int) or not PLANNED <= step <= WRITTEN:
        raise Refused("the update's journal names no step it knows; look at it, then remove it and run the update again")
    return step


def _lock(root: str):
    try:
        return images_lock.read(root)
    except (OSError, ValueError):
        return None


def _read_env(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as f:
            return parse_env(f.read())
    except FileNotFoundError:
        return {}


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _size(path: str) -> int:
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


def _copy(src: str, dst: str, owner: tuple[int, int] | None, chown) -> None:
    """`src` to `dst` through a temporary file beside it and a rename: a link as a link, a file with its mode."""
    parent = os.path.dirname(dst)
    _makedirs(parent, owner, chown)
    tmp = os.path.join(parent, f".{os.path.basename(dst)}.suslik-update")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    if os.path.islink(src):
        os.symlink(os.readlink(src), tmp)
    else:
        mode = os.lstat(src).st_mode & 0o777
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            shutil.copyfileobj(f, out)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
    if owner is not None:
        chown(tmp, *owner)
    os.replace(tmp, dst)


def _write_like(path: str, text: str, chown) -> None:
    """Replace a file of the server's own with new text, keeping its mode and owner."""
    st = os.stat(path)
    tmp = path + ".suslik-update"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, st.st_mode & 0o777)
    chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, path)


def _makedirs(path: str, owner, chown) -> None:
    if os.path.isdir(path):
        return
    _makedirs(os.path.dirname(path), owner, chown)
    os.mkdir(path)
    os.chmod(path, 0o755)                                  # whatever the umask of whoever started the update
    if owner is not None:
        chown(path, *owner)


def _prune(root: str, rel_dir: str) -> None:
    """Remove directories left empty by a removed file, up to the checkout."""
    while rel_dir:
        try:
            os.rmdir(os.path.join(root, rel_dir))
        except OSError:
            return
        rel_dir = os.path.dirname(rel_dir)


def _active_services(root: str, profiles: set[str]) -> list[str]:
    return sorted(n for n, svc in pins.compose_services(root).items() if not svc["profiles"] or set(svc["profiles"]) & profiles)


def _third_party(root: str, profiles: set[str]) -> list[str]:
    """The pinned images of the services that run here and are not the stack's own."""
    mine = images_lock.own_images(root)
    services = pins.compose_services(root)
    refs = [pins.defaults(services[n].get("image") or "") for n in _active_services(root, profiles)
            if n not in mine and not services[n].get("build")]
    return list(dict.fromkeys(r for r in refs if re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}", r)))


def main(argv: list[str], **effects) -> int:
    opts = {"--checkout": CHECKOUT, "--state": STATE, "--data-root": DATA_ROOT}
    flags, words, it = set(), [], iter(argv)
    for a in it:
        if a in ("--checkout", "--state", "--data-root", "--staged", "--manifest"):
            opts[a] = next(it, "")
        elif a in ("--finish", "--rollback"):
            flags.add(a)
        else:
            words.append(a)
    try:
        if words[:1] == ["manifest"] and len(words) == 2:
            sys.stdout.write(make_manifest(words[1]))
            return 0
        if words[:1] == ["drift"] and len(words) == 2:
            with open(opts.get("--manifest") or os.path.join(words[1], MANIFEST), encoding="utf-8") as f:
                changed = drift(words[1], parse_manifest(f.read()))
            for rel in changed:
                print(rel)
            return 1 if changed else 0
    except (OSError, ValueError) as e:
        print(f"update: {e}", file=sys.stderr, flush=True)
        return 1
    if not (flags or opts.get("--staged")) or words:
        print(__doc__, file=sys.stderr)
        return 2
    u = Updater(opts["--checkout"], opts["--state"], opts["--data-root"], **effects)
    try:
        if "--rollback" in flags:
            rc = u.rollback()
        elif "--finish" in flags:
            rc = u.finish()
        else:
            rc = u.update(opts["--staged"])
    except (Refused, OSError, ValueError) as e:
        print(f"update: {e}", file=sys.stderr, flush=True)
        rc = 1
    u.result(rc)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
