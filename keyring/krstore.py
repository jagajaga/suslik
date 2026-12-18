# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring's store: per-contour key-encryption keys, grants and envelopes (docs/CIRCLES.md §11).

Everything here is local and synchronous; krserver.py serves it on one Unix socket per caller and krcli.py drives it
from the host. No model, no network.

**Keys.**

- The **master key** (32 random bytes) is the file `master.key`, mode 600, in the keyring's own directory, which only
  the keyring mounts. It is never backed up in clear: a backup holds an *escrow*, the master key sealed with HPKE to
  the newest effective recovery public key of the approvers chain (X-Wing, frontdesk/PROTOCOL.md §6), and restoring
  needs the recovery key.
- A **key-encryption key** (KEK) per `separate_storage` contour and *generation*: 32 random bytes, stored only sealed
  under the master key (AES-256-GCM, bound to the contour and generation). Rotating a contour makes a new generation,
  which new envelopes use; old generations open old envelopes until every envelope has been re-wrapped, and are then
  retired: their sealed key is erased, so whatever still needs them (an old backup of the sealed store) can never be
  opened again.

**Envelopes.** An item of separate contours is sealed under a fresh data key (DEK, AES-256-GCM), bound to the item's
reference and its contour list. The DEK is wrapped by the KEK of **every** separate contour the item carries, in turn
(innermost first, by contour id), so opening it needs a grant for each of them. Rank decides nothing.

**Grants.** `grant(principal, contour, unwrap)`. A principal is `component:<name>` (a service; its socket says who it
is) or `profile:<id>` (one of the owner's agent's task profiles, §12b, acting through graph-tools with a token the
gateway signed). `unwrap = 0` may seal and re-wrap (and check a hash) but never read; `unwrap = 1` may read. Grants
change only by an owner-signed `keyring.grant` / `keyring.revoke` change in the `release` chain once the instance has a
genesis (krchain.py), or, before any genesis exists, from the host's own terminal (krcli.py). A host grant never
counts once a genesis exists.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

V = 1
KEK_LABEL = b"suslik-keyring-kek-v1"
WRAP_LABEL = b"suslik-keyring-wrap-v1"
SEAL_LABEL = b"suslik-sealed-v1"
ESCROW_PURPOSE = "keyring"        # HPKE info "suslik-seal-keyring-v1" (frontdesk/PROTOCOL.md §6)
MAX_LAYERS = 16
MAX_ITEM = 4 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS kek (contour TEXT NOT NULL, gen INTEGER NOT NULL, sealed BLOB, created_at INTEGER NOT NULL,
  retired_at INTEGER, PRIMARY KEY (contour, gen));
CREATE TABLE IF NOT EXISTS current (contour TEXT PRIMARY KEY, gen INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants (principal TEXT NOT NULL, contour TEXT NOT NULL, unwrap INTEGER NOT NULL,
  source TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (principal, contour, source));
CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, principal TEXT NOT NULL,
  op TEXT NOT NULL, contours TEXT NOT NULL, ok INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

AUDIT_KEEP = 20_000      # rows; ids and outcomes only, never content


class KeyringError(Exception):
    """A refusal. status is the HTTP status the server answers with; the message names no content."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def b64d(s: str) -> bytes:
    try:
        return base64.b64decode(str(s), validate=True)
    except Exception as e:  # noqa: BLE001 - one refusal for every malformed field
        raise KeyringError(400, "malformed envelope") from e


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class Envelope:
    ref: str
    layers: tuple            # ((contour, gen), ...) sorted by contour id
    wnonces: tuple           # one 12-byte nonce per layer
    wk: bytes                # the DEK, wrapped by every layer in turn
    nonce: bytes
    ct: bytes

    def header(self) -> bytes:
        return canonical({"v": V, "ref": self.ref, "layers": [list(x) for x in self.layers]})

    def dump(self) -> bytes:
        return canonical({"v": V, "ref": self.ref, "layers": [list(x) for x in self.layers],
                          "wn": [b64e(n) for n in self.wnonces], "wk": b64e(self.wk), "n": b64e(self.nonce),
                          "ct": b64e(self.ct)})

    @classmethod
    def load(cls, raw: bytes) -> "Envelope":
        try:
            d = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as e:
            raise KeyringError(400, "malformed envelope") from e
        if not isinstance(d, dict) or d.get("v") != V:
            raise KeyringError(400, "malformed envelope")
        layers = d.get("layers")
        if (not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS
                or not all(isinstance(x, list) and len(x) == 2 and isinstance(x[0], str) and isinstance(x[1], int)
                           and not isinstance(x[1], bool) for x in layers)):
            raise KeyringError(400, "malformed envelope")
        layers = tuple((str(c), int(g)) for c, g in layers)
        if list(layers) != sorted(layers) or len({c for c, _ in layers}) != len(layers):
            raise KeyringError(400, "malformed envelope")
        wn = d.get("wn")
        if not isinstance(wn, list) or len(wn) != len(layers):
            raise KeyringError(400, "malformed envelope")
        return cls(ref=str(d.get("ref") or ""), layers=layers, wnonces=tuple(b64d(n) for n in wn),
                   wk=b64d(d.get("wk", "")), nonce=b64d(d.get("n", "")), ct=b64d(d.get("ct", "")))

    def contours(self) -> list:
        return [c for c, _ in self.layers]


def _file_id(path: str) -> tuple:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _wrap_aad(header: bytes, i: int) -> bytes:
    return WRAP_LABEL + b"|" + header + b"|" + str(i).encode()


class Keyring:
    """One keyring directory: `master.key` (600), `keyring.db`. Thread-safe; one process writes it."""

    def __init__(self, directory: str, defs_path: str | None = None, clock=time.time):
        self.dir = directory
        self.defs_path = defs_path
        self.clock = clock
        self._lock = threading.RLock()
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(directory, "keyring.db"), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)
        self._db_id = _file_id(os.path.join(directory, "keyring.db"))
        self._master = None
        self.genesis = False          # set by the owner of the process: an anchor exists, so only chain grants count

    # ── the master key ───────────────────────────────────────────────────────────────────────────────────────────
    @property
    def master_path(self) -> str:
        return os.path.join(self.dir, "master.key")

    def has_master(self) -> bool:
        return os.path.exists(self.master_path)

    def init_master(self) -> bool:
        """Makes the master key if there is none (and no sealed key, which would then be lost). True if made."""
        with self._lock:
            if self.has_master():
                return False
            if self.db.execute("SELECT count(*) FROM kek WHERE sealed IS NOT NULL").fetchone()[0]:
                raise KeyringError(409, "sealed keys exist without a master key: restore it from the escrow")
            self._write_master(secrets.token_bytes(32))
            return True

    def _write_master(self, key: bytes):
        tmp = self.master_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.master_path)
        self._master = key

    def _read_master(self) -> bytes:
        try:
            with open(self.master_path, "rb") as f:
                key = f.read()
        except FileNotFoundError as e:
            raise KeyringError(503, "the keyring has no master key") from e
        if len(key) != 32:
            raise KeyringError(503, "the master key is damaged")
        return key

    def master(self) -> bytes:
        if self._master is None:
            self._master = self._read_master()
        return self._master

    # ── KEKs ─────────────────────────────────────────────────────────────────────────────────────────────────────
    def _kek_aad(self, contour: str, gen: int) -> bytes:
        return KEK_LABEL + b"|" + contour.encode() + b"|" + str(gen).encode()

    def _new_kek(self, contour: str) -> int:
        self.check_master(every=False)
        row = self.db.execute("SELECT max(gen) FROM kek WHERE contour = ?", (contour,)).fetchone()
        gen = int(row[0] or 0) + 1
        key = secrets.token_bytes(32)
        nonce = secrets.token_bytes(12)
        sealed = nonce + AESGCM(self.master()).encrypt(nonce, key, self._kek_aad(contour, gen))
        self.db.execute("INSERT INTO kek (contour, gen, sealed, created_at) VALUES (?, ?, ?, ?)",
                        (contour, gen, sealed, int(self.clock())))
        self.db.execute("INSERT OR REPLACE INTO current (contour, gen) VALUES (?, ?)", (contour, gen))
        return gen

    def _kek(self, contour: str, gen: int) -> bytes:
        row = self.db.execute("SELECT sealed, retired_at FROM kek WHERE contour = ? AND gen = ?", (contour, gen)).fetchone()
        if row is None or row[0] is None or row[1] is not None:
            raise KeyringError(410, "that key no longer exists")
        sealed = bytes(row[0])
        try:
            return AESGCM(self.master()).decrypt(sealed[:12], sealed[12:], self._kek_aad(contour, gen))
        except InvalidTag as e:
            raise KeyringError(503, "a sealed key does not open with this master key") from e

    def current_gen(self, contour: str, create: bool = False) -> int:
        row = self.db.execute("SELECT gen FROM current WHERE contour = ?", (contour,)).fetchone()
        if row is not None:
            return int(row[0])
        if not create:
            raise KeyringError(404, "no key for that contour")
        return self._new_kek(contour)

    def rotate(self, contour: str) -> int:
        """A new generation for a contour that has a key. New envelopes use it; the old ones still open until retired."""
        with self._lock:
            self.current_gen(contour)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                gen = self._new_kek(contour)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self._audit("host", "rotate", [contour], True)
            return gen

    def retire(self, contour: str, gen: int, shred: bool = False) -> None:
        """Erase a generation's sealed key. The current generation only with shred=True: then nothing of the contour
        opens any more (a crypto-shred), and a new key is made the next time something is sealed under it."""
        with self._lock:
            cur = self.db.execute("SELECT gen FROM current WHERE contour = ?", (contour,)).fetchone()
            if cur is not None and int(cur[0]) == gen and not shred:
                raise KeyringError(409, "that is the contour's current key: rotate first, or shred")
            n = self.db.execute("UPDATE kek SET sealed = NULL, retired_at = ? WHERE contour = ? AND gen = ? AND sealed IS NOT NULL",
                                (int(self.clock()), contour, gen)).rowcount
            if not n:
                raise KeyringError(404, "no such key")
            if cur is not None and int(cur[0]) == gen:
                self.db.execute("DELETE FROM current WHERE contour = ?", (contour,))
            self.db.execute("VACUUM")
            self._audit("host", "shred" if shred else "retire", [contour], True)

    def keys(self) -> list:
        """Every generation: [{contour, gen, current, retired}], no key material."""
        cur = dict(self.db.execute("SELECT contour, gen FROM current").fetchall())
        return [{"contour": c, "gen": g, "current": cur.get(c) == g, "retired": r is not None, "created_at": at}
                for c, g, r, at in self.db.execute("SELECT contour, gen, retired_at, created_at FROM kek ORDER BY contour, gen")]

    # ── grants ───────────────────────────────────────────────────────────────────────────────────────────────────
    def set_grant(self, principal: str, contour: str, unwrap: bool, source: str = "host") -> None:
        _check_principal(principal)
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO grants (principal, contour, unwrap, source, at) VALUES (?, ?, ?, ?, ?)",
                            (principal, contour, 1 if unwrap else 0, source, int(self.clock())))

    def revoke(self, principal: str, contour: str, source: str = "host") -> int:
        with self._lock:
            return self.db.execute("DELETE FROM grants WHERE principal = ? AND contour = ? AND source = ?",
                                   (principal, contour, source)).rowcount

    def replace_chain_grants(self, grants: list) -> None:
        """The grants the release chain says, as a whole (krchain.py replays it from the genesis each time)."""
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM grants WHERE source = 'chain'")
                for g in grants:
                    _check_principal(g["principal"])
                    self.db.execute("INSERT OR REPLACE INTO grants (principal, contour, unwrap, source, at) VALUES (?, ?, ?, 'chain', ?)",
                                    (g["principal"], g["contour"], 1 if g.get("unwrap") else 0, int(self.clock())))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def grants(self, principal: str | None = None) -> dict:
        """principal -> {contour: unwrap} as they count now: chain grants once there is a genesis, else host grants."""
        src = "chain" if self.genesis else "host"
        q = "SELECT principal, contour, unwrap FROM grants WHERE source = ?"
        args = [src]
        if principal is not None:
            q += " AND principal = ?"
            args.append(principal)
        out: dict = {}
        for p, c, u in self.db.execute(q, args):
            out.setdefault(p, {})[c] = bool(u)
        return out

    def _need(self, principal: str, contours, unwrap: bool) -> None:
        held = self.grants(principal).get(principal, {})
        for c in contours:
            if c not in held or (unwrap and not held[c]):
                raise KeyringError(403, "no grant")

    # ── separate contours (the gateway's definitions) ────────────────────────────────────────────────────────────
    def separate_contours(self) -> set | None:
        """Live contours the owner marked separate_storage, from defs.json; None when definitions are not available."""
        if not self.defs_path:
            return None
        try:
            with open(self.defs_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return None
        return {c["id"] for c in raw.get("contours") or [] if c.get("separate_storage") and not c.get("deleted")}

    # ── envelopes ────────────────────────────────────────────────────────────────────────────────────────────────
    def seal(self, principal: str, ref: str, contours, data: bytes) -> bytes:
        """A new envelope for one item, under the current key of each contour. The caller needs a grant (wrap or
        unwrap) for every one, and each must be a live separate contour."""
        ref = _check_ref(ref)
        cs = sorted({str(c) for c in contours or []})
        if not cs or len(cs) > MAX_LAYERS:
            raise KeyringError(400, "an envelope needs 1 to 16 contours")
        if len(data) > MAX_ITEM:
            raise KeyringError(413, "item too large")
        with self._lock:
            try:
                self._need(principal, cs, unwrap=False)
                sep = self.separate_contours()
                if sep is None or not set(cs) <= sep:
                    raise KeyringError(409, "not a separate contour")
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    layers = tuple((c, self.current_gen(c, create=True)) for c in cs)
                    keks = [self._kek(c, g) for c, g in layers]
                    self.db.execute("COMMIT")
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
            except KeyringError:
                self._audit(principal, "seal", cs, False)
                raise
        dek = secrets.token_bytes(32)
        env = _wrap(ref, layers, keks, dek)
        nonce = secrets.token_bytes(12)
        env = Envelope(env.ref, env.layers, env.wnonces, env.wk, nonce, AESGCM(dek).encrypt(nonce, data, SEAL_LABEL + env.header()))
        self._audit(principal, "seal", cs, True)
        return env.dump()

    def _dek(self, env: Envelope) -> bytes:
        keks = [self._kek(c, g) for c, g in env.layers]
        w = env.wk
        header = env.header()
        try:
            for i in reversed(range(len(env.layers))):
                w = AESGCM(keks[i]).decrypt(env.wnonces[i], w, _wrap_aad(header, i))
        except InvalidTag as e:
            raise KeyringError(422, "the envelope does not open") from e
        if len(w) != 32:
            raise KeyringError(422, "the envelope does not open")
        return w

    def _plain(self, env: Envelope) -> bytes:
        dek = self._dek(env)
        try:
            return AESGCM(dek).decrypt(env.nonce, env.ct, SEAL_LABEL + env.header())
        except InvalidTag as e:
            raise KeyringError(422, "the envelope does not open") from e

    def open(self, principal: str, ref: str, raw: bytes) -> bytes:
        """The item's plaintext, for a principal holding an unwrap grant for every contour of the envelope."""
        env = self._load(ref, raw)
        with self._lock:
            try:
                self._need(principal, env.contours(), unwrap=True)
                out = self._plain(env)
            except KeyringError:
                self._audit(principal, "open", env.contours(), False)
                raise
        self._audit(principal, "open", env.contours(), True)
        return out

    def check(self, principal: str, ref: str, raw: bytes, sha256: str) -> bool:
        """Whether the envelope holds exactly the text whose sha256 is given; for a wrap-only caller (the migration
        verifies what it sealed without ever reading it back)."""
        env = self._load(ref, raw)
        with self._lock:
            self._need(principal, env.contours(), unwrap=False)
            plain = self._plain(env)
        return secrets.compare_digest(hashlib.sha256(plain).hexdigest(), str(sha256 or ""))

    def rewrap(self, principal: str, ref: str, raw: bytes) -> bytes:
        """The same envelope with its data key wrapped by each contour's current key (after a rotation). The content
        is not touched and the caller learns nothing new."""
        env = self._load(ref, raw)
        with self._lock:
            self._need(principal, env.contours(), unwrap=False)
            dek = self._dek(env)
            layers = tuple((c, self.current_gen(c)) for c, _ in env.layers)
            if layers == env.layers:
                return env.dump()
            keks = [self._kek(c, g) for c, g in layers]
        # the content is bound to the header (with the generations), so it is sealed again under the same DEK
        plain = AESGCM(dek).decrypt(env.nonce, env.ct, SEAL_LABEL + env.header())
        new = _wrap(env.ref, layers, keks, dek)
        nonce = secrets.token_bytes(12)
        self._audit(principal, "rewrap", env.contours(), True)
        return Envelope(new.ref, new.layers, new.wnonces, new.wk, nonce,
                        AESGCM(dek).encrypt(nonce, plain, SEAL_LABEL + new.header())).dump()

    def _load(self, ref: str, raw: bytes) -> Envelope:
        env = Envelope.load(raw)
        if env.ref != _check_ref(ref):
            raise KeyringError(422, "the envelope is for another item")
        return env

    # ── escrow (backup of the master key) ────────────────────────────────────────────────────────────────────────
    def escrow(self, recovery_pub: str) -> bytes:
        """The master key sealed to the recovery public key (frontdesk/PROTOCOL.md §6: HPKE, X-Wing, purpose
        "keyring"), with the master key's and the recovery key's fingerprints beside it."""
        import proto as P
        return canonical({"v": V, "fp": fingerprint(self.master()), "rp": hashlib.sha256(recovery_pub.encode()).hexdigest()[:32],
                          "sealed": P.seal(recovery_pub, ESCROW_PURPOSE, self.master())})

    def _unopened(self, db, key: bytes) -> tuple[list[str], int]:
        """(the sealed KEKs in `db` that do not open with the master key `key`, as "contour generation"; how many
        sealed ones there are)."""
        bad, total = [], 0
        for c, g, sealed in db.execute("SELECT contour, gen, sealed FROM kek WHERE sealed IS NOT NULL"):
            total += 1
            sealed = bytes(sealed)
            try:
                AESGCM(key).decrypt(sealed[:12], sealed[12:], self._kek_aad(c, g))
            except (InvalidTag, ValueError):
                bad.append(f"{c} {g}")
        return bad, total

    def check_master(self, every: bool = True) -> None:
        """Raises unless the master key this process uses is the one in master.key and opens the sealed keys in
        keyring.db (`every` one; else it is enough that some open), both as they are on disk now: a backup restored
        over this keyring, or `krcli restore` beside a running one, changes the files and not what this process holds.
        Asked before the escrow is replaced, which may be the only copy of the master key those keys need, and before
        a new key is made: under a wrong master key it would be lost, or keep the right one from being restored."""
        path = os.path.join(self.dir, "keyring.db")
        with self._lock:
            if self._read_master() != self.master():
                raise KeyringError(409, "master.key is not the one this keyring started with: restart the keyring")
            try:
                if _file_id(path) != self._db_id:
                    raise KeyringError(409, "keyring.db was replaced while this keyring ran: restart the keyring")
                db = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True)
                try:
                    bad, total = self._unopened(db, self.master())
                finally:
                    db.close()
            except (sqlite3.Error, OSError) as e:
                raise KeyringError(503, f"keyring.db cannot be read: {e}") from e
            if total and len(bad) == total:
                raise KeyringError(409, "master.key opens none of the sealed keys in keyring.db (a backup restored over this "
                                        "keyring?): stop the keyring, rename master.key to master.key.old and run `krcli "
                                        "restore`; if that fails, rename it back")
            if every and bad:
                raise KeyringError(409, f"{len(bad)} of the {total} sealed keys in keyring.db do not open, the rest do: leave "
                                        f"master.key where it is. Damaged (contour generation): {', '.join(sorted(bad))}. A "
                                        "backup's keyring.db may still have them, but lacks every key made after it")

    def restore(self, escrow: bytes, recovery_seed: bytes) -> None:
        """Takes the master key back from an escrow, with the recovery key's 32-byte seed: only into a keyring that has
        none, and only if every sealed KEK in the restored keyring.db opens with it."""
        import proto as P
        with self._lock:
            if self.has_master():
                raise KeyringError(409, "this keyring already has a master key")
            try:
                d = json.loads(escrow)
                key = P.open_sealed(recovery_seed, ESCROW_PURPOSE, d["sealed"])
            except Exception as e:  # noqa: BLE001 - a wrong seed, a damaged escrow: one refusal
                raise KeyringError(422, "the escrow does not open with this recovery key") from e
            if len(key) != 32 or fingerprint(key) != d.get("fp"):
                raise KeyringError(422, "the escrow does not open with this recovery key")
            bad, _ = self._unopened(self.db, key)
            if bad:
                raise KeyringError(422, "the escrow is from another keyring")
            self._write_master(key)
            self._audit("host", "restore", [], True)

    # ── the audit (ids and outcomes only) ────────────────────────────────────────────────────────────────────────
    def _audit(self, principal: str, op: str, contours, ok: bool) -> None:
        with self._lock:
            self.db.execute("INSERT INTO audit (at, principal, op, contours, ok) VALUES (?, ?, ?, ?, ?)",
                            (int(self.clock()), principal, op, json.dumps(sorted(contours)), 1 if ok else 0))
            self.db.execute("DELETE FROM audit WHERE seq <= (SELECT max(seq) FROM audit) - ?", (AUDIT_KEEP,))


def _wrap(ref: str, layers, keks, dek: bytes) -> Envelope:
    shell = Envelope(ref, tuple(layers), (), b"", b"", b"")
    header = shell.header()
    w, nonces = dek, []
    for i, k in enumerate(keks):
        n = secrets.token_bytes(12)
        w = AESGCM(k).encrypt(n, w, _wrap_aad(header, i))
        nonces.append(n)
    return Envelope(ref, tuple(layers), tuple(nonces), w, b"", b"")


def _check_ref(ref) -> str:
    ref = str(ref or "")
    if not ref or len(ref) > 300 or any(ord(ch) < 32 for ch in ref):
        raise KeyringError(400, "a reference is required")
    return ref


def _check_principal(p: str) -> None:
    kind, _, name = str(p or "").partition(":")
    if kind not in ("component", "profile") or not name or len(name) > 64 or not all(ch.isalnum() or ch in "-_." for ch in name):
        raise KeyringError(400, "a principal is component:<name> or profile:<id>")


def fingerprint(key: bytes) -> str:
    return hashlib.sha256(b"suslik-keyring-master-fp-v1|" + key).hexdigest()[:32]
