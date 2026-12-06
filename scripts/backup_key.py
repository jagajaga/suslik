# SPDX-License-Identifier: AGPL-3.0-only
"""The backup key as a person saves it (the Backups page, docs/modules/backup.md "The backup key"): what restic reads
from the password file, as text, and the record that he confirmed it. The password file itself is only read: it is
never changed, moved or removed. Stdlib only. Hardened layout only (the live server's); the old layout keeps the key
on the command line.

The confirm record (CONFIRMED, beside the password file, which the backup leaves out) has nothing from the password,
not even a hash: it names the file by its inode and modification time. Another file, also the same password copied,
is not confirmed, and neither is a record that is missing or cannot be read. It only decides whether the apps ask to
confirm the key: no backup reads it.

Each signed request may show the key once. Its record (EXPORTS) is made and synced before the password file is read,
so a restart of any service does not show it again. Limits: where the filesystem cannot sync, a power cut can lose the
record, and the same request could then show the key twice. Putting an older copy of the disk back, or removing the
records' folder, can lose records too; then only the request's time (the gateway takes it within 5 minutes either
way) stops an old one.

The key is shaped for any further key the Backups page may show (the vault key later): `Key(path)` is all a caller
needs, and nothing here knows which key it is."""
from __future__ import annotations

import contextlib
import errno
import hmac
import json
import os
import re
import secrets
import stat
import time
from typing import Mapping

GROUP = 8                    # characters to a group on the screen
CONFIRM_GROUPS = 3           # how many groups the owner types back (all of them when the key has fewer)
AROUND = b"\t\n\v\f\r "      # what restic leaves out around a password, of the characters a saved one may have
CONFIRMED = "backup-key-confirmed.json"
READ_MAX = 1 << 16
EXPORTS = "backup-key-exports"   # beside the password file: one small file for each signed request, never removed
REQUEST = re.compile(r"[a-f0-9]{16,32}")         # a signed request's id (suslik/src/secrets.js ID): a plain file name
RECORD = b"1\n"
CANNOT_SYNC = (errno.EINVAL, errno.ENOTSUP)       # from fsync only: the filesystem cannot sync this at all (fsync(2))


class Spent(Exception):
    """This signed request was used before."""


class NotRecorded(Exception):
    """That this signed request is used cannot be put on the disk, so the key must not be shown for it."""


class NotText(Exception):
    """The password cannot be shown so that what a person saves is certain to open the backups."""


def saved_text(raw: bytes) -> str:
    """What to save, for a password file holding `raw`. Anything but one line of plain printable characters is
    refused, not changed: restic also reads other encodings and leaves out other kinds of space."""
    text = raw.strip(AROUND)
    if not text or not all(0x20 <= c <= 0x7e for c in text):
        raise NotText("the backup password is not one line of plain characters, so the apps cannot show it")
    return text.decode("ascii")


def groups(text: str) -> list[str]:
    return [text[i:i + GROUP] for i in range(0, len(text), GROUP)]


def password_file(settings: Mapping[str, str]) -> str | None:
    """The file scripts/backup.py reads on the hardened layout (its PASSWORD_FILE); None elsewhere."""
    if settings.get("STACK_LAYOUT") != "hardened" or not settings.get("DATA_DIR"):
        return None
    return os.path.join(settings["DATA_DIR"], "backups", "config", "restic-password")


def _which(st: os.stat_result) -> list[int]:
    return [st.st_ino, st.st_mtime_ns]


def read(path: str) -> tuple[bytes, list[int]]:
    """The password file's bytes, and which file they were read from. Raises OSError."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a file")
        return os.read(fd, READ_MAX), _which(st)
    finally:
        os.close(fd)


def problem(path: str | None) -> str | None:
    """Why the key cannot be shown now, as a code (no_key, unreadable, not_text), or None when it can. Reads the file
    and throws its bytes away: nothing of them leaves this function."""
    if not path:
        return "not_here"
    try:
        saved_text(read(path)[0])
    except FileNotFoundError:
        return "no_key"
    except OSError:
        return "unreadable"
    except NotText:
        return "not_text"
    return None


def _sync(fd: int) -> bool:
    """fsync; False where the filesystem cannot sync this (CANNOT_SYNC). Any other error is raised."""
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in CANNOT_SYNC:
            raise
        return False
    return True


@contextlib.contextmanager
def _opened(folder: str, flags: int = 0, above: int | None = None):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | flags, dir_fd=above)
    try:
        yield fd
    finally:
        os.close(fd)


def spend(path: str, request: str) -> bool:
    """Use up one signed request (its id, REQUEST) to see the key in the file at `path`: its record is made where none
    was, and it and the folders it is in are synced when this returns True. False: the filesystem cannot sync one of
    them, so a power cut could lose the record. Raises Spent when there is a record, NotRecorded for any real error in
    making, writing or syncing it, and FileNotFoundError when there is no password file. A record that was only partly
    made stays, and counts. Nothing removes one."""
    if not isinstance(request, str) or not REQUEST.fullmatch(request):
        raise NotRecorded
    os.stat(path)                                # nothing to show: the request is not used up. Its bytes are not read
    used, synced = False, []
    try:
        with _opened(os.path.dirname(path)) as above:
            with contextlib.suppress(FileExistsError):
                os.mkdir(EXPORTS, 0o700, dir_fd=above)
            with _opened(EXPORTS, os.O_NOFOLLOW, above) as folder:
                try:
                    fd = os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                except FileExistsError:
                    used = True
                else:
                    try:
                        if os.write(fd, RECORD) != len(RECORD):
                            raise OSError("a partial write")
                        synced.append(_sync(fd))
                    finally:
                        os.close(fd)
                    synced.append(_sync(folder))
                    synced.append(_sync(above))
    except OSError:
        raise NotRecorded from None
    if used:
        raise Spent
    return all(synced)


def export(path: str, request: str) -> tuple[str, bool]:
    """(the key as text, whether its record is synced) for one signed request: the record first, then the read.
    Raises as spend() and read(), and NotText."""
    synced = spend(path, request)
    return saved_text(read(path)[0]), synced


def confirmed_at(path: str | None) -> int | None:
    """When the owner confirmed the key in this very file (its record names the file's inode and mtime), else None."""
    if not path:
        return None
    try:
        with open(os.path.join(os.path.dirname(path), CONFIRMED), encoding="utf-8") as f:
            record = json.load(f)
        if record["v"] == 2 and record["file"] == _which(os.stat(path)) and isinstance(record["at"], int):
            return record["at"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def parse_typed(secret: object) -> dict[int, str] | None:
    """The groups the owner typed back: a JSON object of 1-based group number to text, as the apps send it beside the
    signed request. None when it is not one."""
    if not isinstance(secret, str) or len(secret) > 400:
        return None
    try:
        v = json.loads(secret)
    except ValueError:
        return None
    if not isinstance(v, dict) or not v or len(v) > CONFIRM_GROUPS:
        return None
    out = {}
    for k, g in v.items():
        if not isinstance(k, str) or not k.isdigit() or not isinstance(g, str) or len(g) > GROUP:
            return None
        out[int(k)] = g
    return out


def matches(text: str, typed: dict[int, str]) -> bool:
    """True when `typed` names min(CONFIRM_GROUPS, all) different groups of `text` and each one is that group."""
    have = groups(text)
    if len(typed) != min(CONFIRM_GROUPS, len(have)) or any(not 1 <= n <= len(have) for n in typed):
        return False
    ok = True
    for n, g in typed.items():                 # every group is compared, so the time says nothing of which one was wrong
        ok &= hmac.compare_digest(g.encode("utf-8", "replace"), have[n - 1].encode())
    return ok


def confirm(path: str, secret: object, now: float | None = None) -> bool:
    """Record that the owner confirmed the key, when `secret` (parse_typed) names the right groups. Raises OSError and
    NotText. False: a wrong group, or not what the apps send."""
    typed = parse_typed(secret)
    raw, which = read(path)
    if typed is None or not matches(saved_text(raw), typed):
        return False
    record = os.path.join(os.path.dirname(path), CONFIRMED)
    tmp = f"{record}.{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"v": 2, "file": which, "at": int(time.time() if now is None else now)}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, record)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    return True
