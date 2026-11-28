# SPDX-License-Identifier: AGPL-3.0-only
"""Connector secrets sealed with AES-256-GCM (docs/superpowers/specs/2026-11-27-connectors-design.md §7).

A connector's long-lived credentials (an account password, a refresh token) are not kept in plain text: the
Secrets store's secrets.env is plain (mode 600), and a password next to the data it unlocks would travel in the
same backup. Each secret is one file, ROOT/<connector>/sealed/<name>.bin:

    b"cxv1" | nonce (12 bytes, fresh for every seal) | AES-256-GCM ciphertext and tag

with "<connector>/<name>" as the associated data, so a blob copied to another connector, or renamed to another
secret, does not open. The key is a random 32-byte file (state/secrets/connector-vault.key, made by
scripts/stack-init.py) in the secrets scope, which backups treat apart from data; it is refused unless it is
ours and private (mode 600), because a key anyone else can read seals nothing.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import time

# `cryptography` is imported where a Vault is made, not here: stack-init.py imports this module for
# fsync_dir on the installer's own python, which need not have it.

MAGIC = b"cxv1"
NONCE = 12
KEY_BYTES = 32
STALE_SECONDS = 60      # a temporary file older than this is a crash's leftover, not a seal in progress
# A connector id or a secret name is one path component of ours: lowercase, digits, "-" and "_", not starting
# with a dot, so it can neither climb out of ROOT nor collide with a temporary file.
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class VaultError(Exception):
    """The key or a blob is unusable. The message never holds a secret."""


def _read_key(path: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise VaultError(f"the vault key {path} cannot be opened ({e.__class__.__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise VaultError(f"the vault key {path} is not a regular file")
        if st.st_uid != os.geteuid():
            raise VaultError(f"the vault key {path} belongs to another user")
        if st.st_mode & 0o077:
            raise VaultError(f"the vault key {path} is readable by others (mode {st.st_mode & 0o777:o}); "
                             "it must be 600")
        with os.fdopen(os.dup(fd), "rb") as f:
            key = f.read(KEY_BYTES + 1)
    finally:
        os.close(fd)
    if len(key) != KEY_BYTES:
        raise VaultError(f"the vault key {path} is not {KEY_BYTES} bytes")
    return key


def _check(what: str, value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise VaultError(f"not a valid {what}: {value!r}")
    return value


def fsync_dir(path: str) -> None:
    """Make a rename, link or removal inside the directory durable (a file's own fsync does not cover that)."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_private(path: str, data: bytes) -> None:
    """Atomically: a new private file next to it (never through a link planted there), then a rename.

    The temporary name is random: a fixed one (the pid) left behind by a crash would block every later seal,
    as containers reuse pids."""
    d = os.path.dirname(path)
    for stale in os.listdir(d):
        if stale.startswith(".") and stale.endswith(".tmp"):
            try:
                full = os.path.join(d, stale)
                if time.time() - os.lstat(full).st_mtime > STALE_SECONDS:     # not a seal running right now
                    os.unlink(full)
            except OSError:
                pass
    tmp = os.path.join(d, f".{os.path.basename(path)}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(d)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


class Vault:
    def __init__(self, key_path: str, root: str):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self._aead = AESGCM(_read_key(key_path))
        self.root = root

    def _dir(self, cid: str) -> str:
        return os.path.join(self.root, _check("connector id", cid), "sealed")

    def _path(self, cid: str, name: str) -> str:
        return os.path.join(self._dir(cid), _check("secret name", name) + ".bin")

    def seal(self, cid: str, name: str, value: bytes) -> None:
        path = self._path(cid, name)
        d = os.path.dirname(path)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        nonce = os.urandom(NONCE)
        _write_private(path, MAGIC + nonce + self._aead.encrypt(nonce, bytes(value), f"{cid}/{name}".encode()))

    def open(self, cid: str, name: str) -> bytes | None:
        """The secret, or None when it was never sealed (or was forgotten)."""
        path = self._path(cid, name)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise VaultError(f"{cid}/{name} cannot be read ({e.__class__.__name__})") from None
        with os.fdopen(fd, "rb") as f:
            blob = f.read()
        if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + NONCE + 16:
            raise VaultError(f"{cid}/{name} is not a sealed secret")
        nonce = blob[len(MAGIC):len(MAGIC) + NONCE]
        from cryptography.exceptions import InvalidTag
        try:
            return self._aead.decrypt(nonce, blob[len(MAGIC) + NONCE:], f"{cid}/{name}".encode())
        except InvalidTag:
            raise VaultError(f"{cid}/{name} does not open with this key here (changed, moved or another key)") \
                from None

    def forget(self, cid: str, name: str | None = None) -> None:
        """Remove one sealed secret, or every secret of the connector (its sealed/ directory)."""
        if name is None:
            shutil.rmtree(self._dir(cid), ignore_errors=True)
            return
        try:
            os.unlink(self._path(cid, name))
        except FileNotFoundError:
            pass
