#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Move Garmin's plain-text login into the connector vault, in place (connectors spec §7).

Until now the apps' Garmin sign-in (garmin-sync/login.py) kept the owner's email and password in plain text in
MYBOT_STATE_DIR/garmin/credentials.json, next to the session in tokens/. The first run of the new Garmin
connector calls this once; every later call finds nothing to do:

    garmin_migrate.py --state-dir MYBOT_STATE_DIR/garmin --connectors-root MYBOT_STATE_DIR/connectors \\
                      --key STATE_DIR/secrets/connector-vault.key --sync 'COMMAND'

COMMAND is one run of the Garmin connector from the moved session and the vault (exit 0 = it worked). Prints
one line: `nothing`, `migrated` or `kept-old: <why>`; exits 1 on `kept-old`.

The order is what keeps the owner's live sign-in working whatever fails:
  1. credentials.json is copied to credentials.json.pre-vault (mode 600), the backup the owner asked for;
  2. email and password are sealed (garmin/email, garmin/password) and read back to compare;
  3. the session (tokens/) is copied to CONNECTORS/garmin/state/tokens/;
  4. one sync runs from the vault and the moved session;
  5. only then credentials.json, the old tokens/ and the backup are deleted (the backup is itself a plain
     password on disk, so it goes as soon as a run proved the vault works).
If any of 1-4 fails, credentials.json and tokens/ are untouched (the old sync keeps working), the copies and the
sealed secrets are removed again, the backup stays, and the next run tries again.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import secrets
import shutil
import subprocess
import sys
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector_vault import Vault, VaultError, fsync_dir  # noqa: E402

CID = "garmin"
CREDS = "credentials.json"
BACKUP = CREDS + ".pre-vault"
# Written (and fsynced) into the moved session only after a sync from the vault worked with it: the proof that
# what is there is a session to keep, not a half-done copy.
MARKER = ".from-vault-sync"


def _read_login(path: str) -> tuple[bytes, bytes] | None:
    """(email, password) from a credentials file login.py wrote, or None when it is not one."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        creds = json.loads(raw)
        email, password = creds["email"], creds["password"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        return None
    return email.encode(), password.encode()


def _copy_private(src: str, dst: str) -> None:
    """The bytes of src into dst, mode 600, written beside it and renamed over (never through a planted link)."""
    with open(src, "rb") as f:
        data = f.read()
    tmp = f"{dst}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
        fsync_dir(os.path.dirname(dst) or ".")
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _newest(root: str) -> float:
    """The latest modification time of a directory and everything in it."""
    newest = os.lstat(root).st_mtime
    for d, subdirs, files in os.walk(root):
        for name in subdirs + files:
            newest = max(newest, os.lstat(os.path.join(d, name)).st_mtime)
    return newest


def _sweep_backup_temps(state_dir: str) -> None:
    """Leftover temporary copies of the backup are plain passwords: none may outlive a crash. The migrator runs
    under one lock, so none of them is another run's."""
    for name in os.listdir(state_dir) if os.path.isdir(state_dir) else ():
        if name.startswith(BACKUP + ".") and name.endswith(".tmp"):
            try:
                os.unlink(os.path.join(state_dir, name))
            except OSError:
                pass


def _sweep_set_aside(new_tokens: str) -> None:
    """Sessions set aside by an attempt that did not finish (tokens.prev-*) are no longer needed."""
    parent = os.path.dirname(new_tokens)
    for name in os.listdir(parent) if os.path.isdir(parent) else ():
        if name.startswith(os.path.basename(new_tokens) + ".prev-"):
            shutil.rmtree(os.path.join(parent, name), ignore_errors=True)


def _fsync_tree(root: str) -> None:
    """Every file and directory under root (links are not followed) on disk, root last."""
    for d, subdirs, files in os.walk(root):
        for name in files:
            p = os.path.join(d, name)
            if os.path.islink(p):
                continue
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fsync_dir(d)


def _held(vault: Vault) -> tuple[bytes, bytes] | None:
    """The login the vault holds, or None when it holds none (or none that opens)."""
    try:
        email, password = vault.open(CID, "email"), vault.open(CID, "password")
    except VaultError:
        return None
    return (email, password) if email is not None and password is not None else None


def migrate(state_dir: str, vault: Vault, connectors_root: str, sync: Callable[[], bool]) -> str:
    creds, backup = os.path.join(state_dir, CREDS), os.path.join(state_dir, BACKUP)
    old_tokens = os.path.join(state_dir, "tokens")
    home = os.path.join(connectors_root, CID)
    new_tokens = os.path.join(home, "state", "tokens")

    if not os.path.exists(creds):
        if not os.path.exists(backup):
            return "nothing"
        # Only the backup is left: a run deleted credentials.json after the vault-backed sync and stopped before
        # the backup went. Delete it only when the vault holds this very login; otherwise it is the only copy.
        login = _read_login(backup)
        if login is None or _held(vault) != login:
            return f"kept-old: {BACKUP} is there but the vault does not hold its login; it was left in place"
        os.unlink(backup)
        _sweep_backup_temps(state_dir)
        _sweep_set_aside(new_tokens)
        shutil.rmtree(old_tokens, ignore_errors=True)
        return "migrated"

    login = _read_login(creds)
    if login is None:
        return f"kept-old: {CREDS} does not hold an email and a password; sign in to Garmin again in the apps"
    email, password = login

    before = _held(vault)               # what already worked before this attempt: undo must not take it away
    same_login = before == login
    # Keep the moved session only when a sync from the vault proved it (the marker) and the apps have not
    # written a newer one since (a re-sign-in); a copy without the marker may be half done: copy again. With no
    # old session left to copy, what is there is all there is.
    marker = os.path.join(new_tokens, MARKER)
    keep_tokens = os.path.isdir(new_tokens) and same_login and (
        not os.path.isdir(old_tokens)
        or (os.path.exists(marker) and _newest(old_tokens) <= os.stat(marker).st_mtime))
    aside = None                        # the working session of another login, set aside while we try this one
    made_tokens = False

    def undo() -> None:
        if before is None:
            vault.forget(CID, "email")
            vault.forget(CID, "password")
        elif not same_login:
            vault.seal(CID, "email", before[0])
            vault.seal(CID, "password", before[1])
        if made_tokens:
            shutil.rmtree(new_tokens, ignore_errors=True)
        if aside is not None:
            os.rename(aside, new_tokens)

    def fail(step: str, why: str) -> str:
        note = ""
        try:
            undo()
        except Exception as e:  # noqa: BLE001 — keep the step; the class only, the text may quote the login
            note = f" (putting things back also failed: {e.__class__.__name__})"
        return f"kept-old: {step} {why}; the old Garmin sign-in keeps working{note}"

    step = "backing up the login"
    try:
        _sweep_backup_temps(state_dir)
        _copy_private(creds, backup)
        step = "sealing the login"
        if not same_login:
            vault.seal(CID, "email", email)
            vault.seal(CID, "password", password)
            if vault.open(CID, "email") != email or vault.open(CID, "password") != password:
                raise VaultError("the sealed login does not read back the same")
        step = "moving the saved session"
        for sub in ("", "state", "out", "sealed"):
            _private_dir(os.path.join(home, sub))
        if not keep_tokens:
            if os.path.isdir(new_tokens) and before is not None:
                aside = f"{new_tokens}.prev-{secrets.token_hex(4)}"
                os.rename(new_tokens, aside)
            else:
                shutil.rmtree(new_tokens, ignore_errors=True)    # a copy left by an earlier attempt
            if os.path.isdir(old_tokens):
                made_tokens = True
                shutil.copytree(old_tokens, new_tokens, symlinks=True)
                os.chmod(new_tokens, 0o700)
        step = "the first sync from the vault"
        ok = sync()
    except Exception as e:  # noqa: BLE001 — the step and the error's class only: its text may quote the login
        return fail(step, f"failed ({e.__class__.__name__})")
    if not ok:
        return fail(step, "did not succeed")

    # The connector is on from here: a crash after the plain login is deleted must not leave the sync silently off.
    on = os.open(os.path.join(home, "on"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(on)
    finally:
        os.close(on)
    # The vault-backed run worked. Before the last plain copy goes, the new ones must be on disk, files and
    # directory entries alike: a power cut after the unlink must not leave neither.
    if os.path.isdir(new_tokens):
        _fsync_tree(new_tokens)                  # the files first: a marker must never sit on empty files
        mfd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.utime(mfd)                        # also when it exists: it dates the proof, not the first run
            os.fsync(mfd)
        finally:
            os.close(mfd)
        fsync_dir(new_tokens)
    for sub in ("state", "sealed", ""):
        fsync_dir(os.path.join(home, sub))
    fsync_dir(connectors_root)
    fsync_dir(os.path.dirname(os.path.abspath(connectors_root)))
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)
    _sweep_set_aside(new_tokens)
    os.unlink(creds)
    shutil.rmtree(old_tokens, ignore_errors=True)
    os.unlink(backup)
    _sweep_backup_temps(state_dir)
    fsync_dir(state_dir)
    return "migrated"


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--state-dir", required=True, help="the old Garmin state, MYBOT_STATE_DIR/garmin")
    p.add_argument("--connectors-root", required=True, help="MYBOT_STATE_DIR/connectors")
    p.add_argument("--key", required=True, help="the vault key, STATE_DIR/secrets/connector-vault.key")
    p.add_argument("--sync", required=True, help="the command of one Garmin run from the vault (exit 0 = done)")
    a = p.parse_args(argv)
    cmd = shlex.split(a.sync)

    def sync() -> bool:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL).returncode == 0

    try:
        result = migrate(a.state_dir, Vault(a.key, a.connectors_root), a.connectors_root, sync)
    except VaultError as e:
        result = f"kept-old: {e}"
    print(result, flush=True)
    return 1 if result.startswith("kept-old") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
