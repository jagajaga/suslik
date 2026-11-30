# SPDX-License-Identifier: AGPL-3.0-only
"""What the server saves so that later code can prove what happened, instead of guessing from leftovers.

Two small JSON files in the state directory the scheduler, the backup and the connector share
(MYBOT_STATE_DIR = DATA_DIR/home/.local/state/suslik):

server-identity.json   written by scripts/stack-init.py on every run, made on the first one
    {"version": 1, "id": <32 hex>, "created": <epoch>, "origin": "install" | "existing",
     "vaultKeyId": <16 hex> | null, "vaultKeyLost": {"at": <epoch>, "previous": <16 hex> | null}?,
     "vaultKeyExported": <epoch>?}   (when `export-vault-key` last copied this very key off the server)
    origin "install": made on a server with no earlier run (no NEO4J_PASSWORD in .env yet), so the server is new.
    origin "existing": made by an update on a server that ran before this file existed.
    vaultKeyId names the vault key (state/secrets/connector-vault.key) without revealing it. vaultKeyLost is set
    when the key that opens the saved logins is gone or was replaced (logins sealed before then cannot be opened),
    and stays until that same key is back (restored from a backup) or `server_proof.py forget-lost-key` is run.

backup-verified.json   written by scripts/backup.py only after a restore test of a snapshot found no problem
    {"version": 1, "serverId": <id> | null, "snapshotId", "snapshotTime", "verifiedAt": <epoch>,
     "repository": <16 hex>, "vaultKey": "same" | "different" | "absent" | "unknown"}
    It is never written for a failed run, so it always names the newest backup that is proved to restore.
    vaultKey says whether that snapshot holds the vault key in use now.

Nothing here holds a secret: a key's id is an HMAC of a fixed label with the key, and the repository is a hash.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import time

IDENTITY = "server-identity.json"
VERIFIED = "backup-verified.json"
_LABEL = b"suslik vault key id v1"
KEY_BYTES = 32


def key_id(path: str) -> str | None:
    """The id of the vault key at `path`, or None when there is no usable key there (missing, a directory, short)."""
    try:
        with open(path, "rb") as f:
            key = f.read(KEY_BYTES + 1)
    except OSError:
        return None
    if len(key) != KEY_BYTES:
        return None
    return hmac.new(key, _LABEL, hashlib.sha256).hexdigest()[:16]


def repository_id(repository: str) -> str:
    return hashlib.sha256(repository.encode("utf-8")).hexdigest()[:16]


def read(path: str) -> dict | None:
    """The record at `path`, or None when it is missing or unreadable (never a guessed default)."""
    try:
        with open(path, "rb") as f:
            doc = json.loads(f.read(1 << 16))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("version") == 1 else None


def write(path: str, doc: dict) -> None:
    """Atomically, mode 600, owned like its directory when run as root (the scheduler must read it)."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp-{secrets.token_hex(6)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        if os.getuid() == 0:
            owner = os.stat(d)
            os.chown(tmp, owner.st_uid, owner.st_gid)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def ensure_identity(state_dir: str, key_path: str, *, fresh: bool, key_made: bool, now: float | None = None) -> tuple[dict, str | None]:
    """Make or update server-identity.json. `fresh`: this server never ran before this run; `key_made`: the vault
    key was made by this run. Returns (identity, warning): the warning when the vault key is lost now."""
    now = time.time() if now is None else now
    path = os.path.join(state_dir, IDENTITY)
    kid = key_id(key_path)
    doc = read(path)
    warning = None
    if doc is None:
        if os.path.lexists(path):
            # unreadable: never replaced by a new identity (that would make an old server look new); kept aside
            os.replace(path, f"{path}.unreadable-{int(now)}")
        doc = {"version": 1, "id": secrets.token_hex(16), "created": int(now),
               "origin": "install" if fresh else "existing", "vaultKeyId": kid}
        if key_made and not fresh:
            doc["vaultKeyLost"] = {"at": int(now), "previous": None}
    else:
        known = doc.get("vaultKeyId")
        lost = doc.get("vaultKeyLost") if isinstance(doc.get("vaultKeyLost"), dict) else None
        if lost and kid and kid == lost.get("previous"):
            doc.pop("vaultKeyLost")                       # the old key is back (restored): its logins open again
        elif known and kid != known and not lost:
            doc["vaultKeyLost"] = {"at": int(now), "previous": known}
        elif not known and key_made and not lost and doc.get("origin") != "install":
            doc["vaultKeyLost"] = {"at": int(now), "previous": None}
        if kid != known:
            doc.pop("vaultKeyExported", None)            # a copy of another key is not a copy of this one
        doc["vaultKeyId"] = kid
    if doc.get("vaultKeyLost"):                           # said on every run until it is settled, never once
        warning = ("the vault key that opened the saved logins is gone, so a new one was made: logins saved before "
                   "now cannot be opened. Put the old state/secrets/connector-vault.key back from a backup, or sign "
                   "in to those services again (docs/modules/connectors.md)")
    write(path, doc)
    return doc, warning


def record_verified(state_dir: str, *, snapshot_id: str, snapshot_time: str, repository: str, vault_key: str,
                    now: float | None = None) -> dict:
    ident = read(os.path.join(state_dir, IDENTITY)) or {}
    doc = {"version": 1, "serverId": ident.get("id"), "snapshotId": snapshot_id, "snapshotTime": snapshot_time,
           "verifiedAt": int(time.time() if now is None else now), "repository": repository_id(repository),
           "vaultKey": vault_key if vault_key in ("same", "different", "absent") else "unknown"}
    write(os.path.join(state_dir, VERIFIED), doc)
    return doc


def export_vault_key(state_dir: str, key_path: str, dest: str, now: float | None = None) -> None:
    """Copy the vault key to `dest` (a new file, mode 600: never over an existing one) and record when, so the
    apps stop asking for an export of this key. A key that is not usable is refused, never copied."""
    kid = key_id(key_path)
    if kid is None:
        raise SystemExit(f"no usable vault key at {key_path}")
    with open(key_path, "rb") as f:
        key = f.read(KEY_BYTES)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
        f.flush()
        os.fsync(f.fileno())
    if key_id(dest) != kid:
        raise SystemExit(f"the copy at {dest} does not match the key: keep the original and try again")
    path = os.path.join(state_dir, IDENTITY)
    doc = read(path)
    if doc is not None and doc.get("vaultKeyId") == kid:
        doc["vaultKeyExported"] = int(time.time() if now is None else now)
        write(path, doc)


def main(argv: list[str]) -> int:
    """export-vault-key STATE_DIR KEY DEST: save a copy of the vault key off the server (keep it with the backup's
    password); forget-lost-key STATE_DIR: the owner has signed in again everywhere; stop warning about a lost key."""
    if len(argv) == 4 and argv[0] == "export-vault-key":
        export_vault_key(argv[1], argv[2], argv[3])
        print(f"the vault key is copied to {argv[3]} (mode 600). Move it off this server and keep it safe.")
        return 0
    if len(argv) == 2 and argv[0] == "forget-lost-key":
        path = os.path.join(argv[1], IDENTITY)
        doc = read(path)
        if doc is None:
            print(f"no readable {path}", file=sys.stderr)
            return 1
        doc.pop("vaultKeyLost", None)
        write(path, doc)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
