#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Write or delete a note in the vault only when this job can prove it wrote that note itself.

The proof is a content hash: every time a job writes a note it records the sha256 of the bytes in a ledger on
its own data volume (never in the vault). Later it may overwrite or delete that note only while the note
still has one of the recorded hashes. A note the user edited, a user's own file at the same path, a link, a
folder, or a file where the job wants a folder is left alone and counted (no names in the log: they can be
the owner's own titles).

Notes written before the ledger existed are adopted only with proof the caller supplies (`legacy`): see
grew_from() for append-only chat notes. Unproven ones are kept.

Crash order: the new hash is added and the ledger saved before the note is replaced, and the old hash is
dropped only at save(). A crash leaves both hashes accepted, never a note of ours that looks edited.

STDLIB only. A byte-identical copy lives in telegram-backup/bin/ (that image's build context is that
folder); tests/test_owned_notes_contract.py fails when they differ.

CLI (telegram-backup/bin/daily.sh, restore-worker.sh, import-p2.sh):
  owned_notes.py hashes SRC                       sha256 of every file under SRC, as JSON, to stdout
  owned_notes.py copy SRC DST --ledger L [--before F] [--exclude-dir media]
      copy every regular file under SRC to DST: new files are created, files of ours are replaced, nothing
      is ever deleted and nothing of the user's is replaced. --only DIR: just that folder under SRC. --before: the hashes of SRC from before this
      run's render, so a note equal to what the last plain copy wrote is adopted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import sys

LEDGER_VERSION = 1


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _version(st: os.stat_result) -> tuple:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


_COUNT = re.compile(rb"\xc2\xb7 [0-9]+ messages \xc2\xb7 oldest first\n")


def grew_from(old: bytes, new: bytes) -> bool:
    """Proof that `old` is an earlier render of the chat note `new`: the same header except the message count,
    and old's messages an exact prefix of new's. Chat notes only grow at the end, so any edit by hand (also
    text added at the end, or changed line endings) breaks it."""
    mo, mn = _COUNT.search(old), _COUNT.search(new)
    if not mo or not mn or old[:mo.start()] != new[:mn.start()]:
        return False
    return new[mn.end():].startswith(old[mo.end():])


class OwnedNotes:
    """Notes of one job under `root`, with its ledger at `ledger` (a JSON file outside the vault)."""

    def __init__(self, root: str, ledger: str):
        self.root = os.path.abspath(root)
        self.ledger = ledger
        self.kept = 0                      # files left alone because they aren't provably ours
        self.notes: dict[str, list[str]] = {}
        try:
            with open(ledger, encoding="utf-8") as f:
                obj = json.load(f)
            if obj.get("version") == LEDGER_VERSION and isinstance(obj.get("notes"), dict):
                self.notes = {k: [h for h in v if isinstance(h, str)] for k, v in obj["notes"].items()
                              if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            # An unreadable ledger proves nothing: every note is then treated as the user's (kept), and it is
            # not overwritten, so the next run can read it again once fixed.
            raise SystemExit(f"owned_notes: cannot read the ledger {ledger} ({e.__class__.__name__}); "
                             "fix or remove it (removing it only makes old notes need proof again)")

    # -- paths ---------------------------------------------------------------------------------------------
    def _rel(self, path: str) -> str | None:
        """`path` relative to root, or None when it would leave root or pass through a link or a non-folder."""
        full = os.path.abspath(path)
        rel = os.path.relpath(full, self.root)
        if rel.startswith(".."):                   # the same folder named through the link above root
            rel = os.path.relpath(full, os.path.realpath(self.root))
        if rel == "." or rel.startswith(".." + os.sep) or rel == ".." or os.path.isabs(rel):
            return None
        try:
            st = os.stat(self.root)                # links above root (a vault on another disk) are the owner's setup
        except FileNotFoundError:
            return rel                             # nothing on the way yet: makedirs() creates it
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
        cur = self.root
        for part in rel.split(os.sep)[:-1]:
            cur = os.path.join(cur, part)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                return rel                         # the rest doesn't exist yet: makedirs() creates it
            if not stat.S_ISDIR(st.st_mode):
                return None                        # a link or a file on the way
        return rel

    def makedirs(self, path: str) -> bool:
        """Create the folder `path` inside root. False (and nothing changed) when a link or file is on the way."""
        if os.path.abspath(path) == self.root:
            os.makedirs(self.root, exist_ok=True)
            return os.path.isdir(self.root)
        if self._rel(os.path.join(path, "x")) is None:
            self.kept += 1
            return False
        cur = self.root
        os.makedirs(cur, exist_ok=True)
        for part in os.path.relpath(os.path.abspath(path), self.root).split(os.sep):
            cur = os.path.join(cur, part)
            try:
                os.mkdir(cur)
            except FileExistsError:
                if not stat.S_ISDIR(os.lstat(cur).st_mode):
                    self.kept += 1
                    return False
        return True

    # -- proof ---------------------------------------------------------------------------------------------
    def _read(self, path: str) -> tuple[bytes, tuple] | None:
        """(bytes, version) of a regular file read without following a link; None when it isn't one."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None
            with open(fd, "rb", closefd=False) as f:
                data = f.read()
            if _version(os.fstat(fd)) != _version(before):
                return None
            return data, _version(before)
        except OSError:
            return None                            # can't be read: proves nothing, so it is kept
        finally:
            os.close(fd)

    def _unchanged(self, path: str, version: tuple) -> bool:
        try:
            return _version(os.lstat(path)) == version
        except OSError:
            return False

    def owns(self, path: str, legacy=None) -> tuple[bool, tuple | None, bytes | None]:
        """(ours, version, bytes). ours: a regular file inside root whose bytes have a recorded hash, or that
        `legacy(bytes)` proves to be ours (it is then recorded)."""
        rel = self._rel(path)
        if rel is None:
            return False, None, None
        got = self._read(path)
        if got is None:
            return False, None, None
        data, version = got
        h = sha256(data)
        if h in self.notes.get(rel, ()):
            return True, version, data
        if legacy is not None and rel not in self.notes and legacy(data):
            self.notes[rel] = [h]
            return True, version, data
        return False, version, data

    # -- changes -------------------------------------------------------------------------------------------
    def write(self, path: str, content: bytes, legacy=None) -> str:
        """'written', 'same' (already these bytes, recorded), or 'kept' (not ours: left alone)."""
        rel = self._rel(path)
        if rel is None:
            self.kept += 1
            return "kept"
        try:
            st = os.lstat(path)
            exists = True
        except FileNotFoundError:
            exists = False
        version = None
        if exists:
            if not stat.S_ISREG(st.st_mode):
                self.kept += 1
                return "kept"
            ours, version, data = self.owns(path, legacy)
            if not ours:
                if data == content and data is not None and rel not in self.notes:
                    self.notes[rel] = [sha256(data)]       # what we'd write anyway: identical, so ours to keep
                    return "same"
                self.kept += 1
                return "kept"
            if data == content:
                return "same"
        h = sha256(content)
        self.notes[rel] = list(dict.fromkeys(self.notes.get(rel, []) + [h]))
        self._save_ledger()
        d = os.path.dirname(os.path.abspath(path))
        tmp = os.path.join(d, f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            if exists:
                if not self._unchanged(path, version):     # changed since it was checked: leave it
                    os.unlink(tmp)
                    self.kept += 1
                    return "kept"
                os.replace(tmp, path)
            else:
                if os.path.lexists(path):                  # something appeared there meanwhile: leave it
                    os.unlink(tmp)
                    self.kept += 1
                    return "kept"
                os.replace(tmp, path)
        except BaseException:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            raise
        return "written"

    def remove(self, path: str) -> bool:
        """Delete `path` only if it is ours and unchanged since the check. False when it was left alone."""
        ours, version, _ = self.owns(path)
        if not ours or not self._unchanged(path, version):
            if os.path.lexists(path):
                self.kept += 1
            return False
        os.unlink(path)
        self.notes.pop(os.path.relpath(os.path.abspath(path), self.root), None)
        return True

    def save(self) -> None:
        """Drop the hashes a note no longer has (the old ones after a rewrite) and write the ledger."""
        for rel in list(self.notes):
            got = self._read(os.path.join(self.root, rel))
            if got is None:
                if not os.path.lexists(os.path.join(self.root, rel)):
                    del self.notes[rel]
                continue
            h = sha256(got[0])
            if h in self.notes[rel]:
                self.notes[rel] = [h]
        self._save_ledger()

    def _save_ledger(self) -> None:
        d = os.path.dirname(os.path.abspath(self.ledger))
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, f".{os.path.basename(self.ledger)}.{secrets.token_hex(6)}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": LEDGER_VERSION, "notes": self.notes}, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.ledger)


# -- CLI -------------------------------------------------------------------------------------------------------
def _walk(src: str, exclude: set[str], only: str = ""):
    top = os.path.join(src, only) if only else src
    if only and (os.path.islink(top) or not os.path.isdir(top)):
        return
    for d, dirs, files in os.walk(top):
        dirs[:] = sorted(x for x in dirs if x not in exclude and not os.path.islink(os.path.join(d, x)))
        for f in sorted(files):
            p = os.path.join(d, f)
            if not f.startswith(".") and not f.endswith(".tmp") and stat.S_ISREG(os.lstat(p).st_mode):
                yield os.path.relpath(p, src)


def hashes(src: str, exclude: set[str]) -> dict[str, str]:
    out = {}
    for rel in _walk(src, exclude):
        with open(os.path.join(src, rel), "rb") as f:
            out[rel] = sha256(f.read())
    return out


def copy(src: str, dst: str, ledger: str, before: dict[str, str] | None, exclude: set[str],
         only: str = "") -> dict[str, int]:
    notes = OwnedNotes(dst, ledger)
    counts = {"written": 0, "same": 0, "kept": 0}
    if not notes.makedirs(dst):
        raise SystemExit(f"owned_notes: {dst} is not a folder")
    for rel in _walk(src, exclude, only):
        with open(os.path.join(src, rel), "rb") as f:
            content = f.read()
        target = os.path.join(dst, rel)
        prev = (before or {}).get(rel)

        def legacy(old: bytes, prev=prev, content=content) -> bool:
            return (prev is not None and sha256(old) == prev) or grew_from(old, content)

        if not notes.makedirs(os.path.dirname(target)):
            counts["kept"] += 1
            continue
        counts[notes.write(target, content, legacy)] += 1
    notes.save()
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hashes")
    h.add_argument("src")
    h.add_argument("--exclude-dir", action="append", default=[])
    c = sub.add_parser("copy")
    c.add_argument("src")
    c.add_argument("dst")
    c.add_argument("--ledger", required=True)
    c.add_argument("--before", default="")
    c.add_argument("--exclude-dir", action="append", default=[])
    c.add_argument("--only", default="", help="copy only this folder under SRC (one chat)")
    a = ap.parse_args(argv)
    exclude = set(a.exclude_dir)
    if a.cmd == "hashes":
        json.dump(hashes(a.src, exclude) if os.path.isdir(a.src) else {}, sys.stdout)
        return 0
    s, d = os.path.realpath(a.src), os.path.realpath(a.dst)
    if s == d or d.startswith(s + os.sep) or s.startswith(d + os.sep):
        print("owned_notes: the staging folder and the notes folder are the same or inside each other; "
              "set them apart (nothing copied)", file=sys.stderr)
        return 2
    before = None
    if a.before:
        try:
            with open(a.before, encoding="utf-8") as f:
                before = json.load(f)
        except (OSError, ValueError):
            before = None
    if a.only and (os.path.isabs(a.only) or ".." in a.only.split(os.sep)):
        print("owned_notes: --only must be a folder inside SRC", file=sys.stderr)
        return 2
    n = copy(a.src, a.dst, a.ledger, before, exclude, a.only)
    print(f"  notes: {n['written']} written, {n['same']} unchanged, {n['kept']} kept as they are "
          "(not provably this job's)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
