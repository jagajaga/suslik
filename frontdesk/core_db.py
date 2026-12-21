# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's own database, circles/desk/circles.db (docs/CIRCLES.md §6.1, §7.6), and its sealed audit chain.

Only desk-core opens it. Open asks' clear text is not here: it lives in circles/desk-open/<ask>.json (not backed up)
until the ask is decided or closed. The audit rows' `sealed` column is HPKE (X-Wing) to the owner's audit key:
desk-core writes history and cannot read it back."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

import chains as CH
import proto as P

SCHEMA = """
CREATE TABLE IF NOT EXISTS asks(id TEXT PRIMARY KEY, asker TEXT, person TEXT, cred_sha TEXT, ask_sha256 TEXT,
  owner_only INTEGER, lang TEXT, tz TEXT, received_at INTEGER, expires_at INTEGER, state TEXT, card_id TEXT,
  card_sha TEXT, decided_at INTEGER, collapsed INTEGER DEFAULT 0, range_key TEXT, urgent INTEGER DEFAULT 0,
  channel TEXT DEFAULT 'link');
CREATE INDEX IF NOT EXISTS asks_person ON asks(person, received_at);
CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, ask TEXT, obj BLOB, sig TEXT, sha TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS replay(key TEXT PRIMARY KEY, until INTEGER);
CREATE TABLE IF NOT EXISTS creds(cred_sha TEXT PRIMARY KEY, cred_id TEXT, asker TEXT, cred_pub TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS copied(cred_sha TEXT PRIMARY KEY, at INTEGER);
CREATE TABLE IF NOT EXISTS held_asks(cred_sha TEXT PRIMARY KEY, asker TEXT, n INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS released(ask_id TEXT, person_id TEXT, intent TEXT, contour_ids TEXT, row_ids TEXT,
  values_json TEXT, sent_at INTEGER);
CREATE INDEX IF NOT EXISTS released_person ON released(person_id, sent_at);
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY, at INTEGER, prev_hash TEXT, hash TEXT, kind TEXT,
  person_id TEXT, ask_id TEXT, sealed TEXT);
CREATE TABLE IF NOT EXISTS holds(person TEXT PRIMARY KEY, since INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS lifts(person TEXT PRIMARY KEY, at INTEGER);
CREATE TABLE IF NOT EXISTS decisions(ask TEXT PRIMARY KEY, env_id TEXT, payload TEXT, state TEXT, slot_at INTEGER,
  at INTEGER, kind TEXT, person TEXT, intents TEXT, unedited INTEGER);
CREATE TABLE IF NOT EXISTS outbound(cursor INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS peer_out(id TEXT PRIMARY KEY, ask TEXT, at INTEGER, done INTEGER DEFAULT 0,
  tries INTEGER DEFAULT 0, next_at INTEGER DEFAULT 0, outcome TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, dedupe TEXT, at INTEGER,
  deliver_at INTEGER, through_quiet INTEGER);
CREATE TABLE IF NOT EXISTS seen_env(id TEXT PRIMARY KEY, key TEXT, ctr INTEGER, nonce TEXT, until INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS seen_env_ctr ON seen_env(key, ctr);
CREATE TABLE IF NOT EXISTS checks(ask TEXT PRIMARY KEY, body_sha256 TEXT, signed TEXT, verdict TEXT, state TEXT,
  at INTEGER);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS auto_shown(ask TEXT PRIMARY KEY, body_sha256 TEXT, since INTEGER);
"""


class DB:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA secure_delete=ON")
        self.c.execute("PRAGMA trusted_schema=OFF")
        self.c.executescript(SCHEMA)

    def q(self, sql: str, *args) -> list:
        with self.lock:
            return self.c.execute(sql, args).fetchall()

    def one(self, sql: str, *args):
        r = self.q(sql, *args)
        return r[0] if r else None

    def x(self, sql: str, *args) -> int:
        with self.lock:
            cur = self.c.execute(sql, args)
            return cur.lastrowid

    def tx(self):
        return _Tx(self)

    def meta(self, k: str, default=None):
        r = self.one("SELECT v FROM meta WHERE k=?", k)
        return json.loads(r["v"]) if r else default

    def set_meta(self, k: str, v) -> None:
        self.x("INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)", k, json.dumps(v))


class _Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.db.c.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, et, *a):
        try:
            self.db.c.execute("ROLLBACK" if et else "COMMIT")
        finally:
            self.db.lock.release()


# -------------------------------------------------------------------------------------------------- the audit chain

AUDIT_KINDS = ("ask.received", "ask.parsed", "policy.decided", "release.selected", "draft.made", "card.signed",
               "owner.decided", "message.sent", "change.applied", "binding.changed", "peer.paired", "peer.verified",
               "peer.removed", "peer.invite", "peer.ask.sent", "peer.answer.sent", "peer.answer", "probe.alert",
               "export.ran")


class Audit:
    """Append-only, hash-chained; texts sealed to the audit key (§7.6). `audit_pub()` gives the effective key."""

    def __init__(self, db: DB, audit_pub, priv=None, circles_dir: str | None = None):
        self.db, self.audit_pub, self.priv, self.dir = db, audit_pub, priv, circles_dir

    def append(self, kind: str, person: str | None = None, ask: str | None = None, texts: dict | None = None,
               now_ms: int | None = None) -> int:
        if kind not in AUDIT_KINDS:
            raise ValueError(f"unknown audit kind {kind}")
        at = now_ms if now_ms is not None else int(time.time() * 1000)
        sealed = P.seal(self.audit_pub(), "audit", P.dcbor(texts)) if texts else ""
        with self.db.tx() as db:
            last = db.one("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1")
            seq = (last["seq"] + 1) if last else 1
            prev = last["hash"] if last else db.meta("audit_base", "00" * 32)
            row = {"seq": seq, "at": at, "prev": prev, "kind": kind, "person": person or "", "ask": ask or "",
                   "sealed": sealed}
            h = P.dhash(row)
            db.x("INSERT INTO audit(seq, at, prev_hash, hash, kind, person_id, ask_id, sealed) VALUES(?,?,?,?,?,?,?,?)",
                 seq, at, prev, h, kind, person or "", ask or "", sealed)
        return seq

    def verify(self) -> bool:
        prev = None
        for r in self.db.q("SELECT * FROM audit ORDER BY seq"):
            row = {"seq": r["seq"], "at": r["at"], "prev": r["prev_hash"], "kind": r["kind"],
                   "person": r["person_id"], "ask": r["ask_id"], "sealed": r["sealed"]}
            if P.dhash(row) != r["hash"] or (prev is not None and r["prev_hash"] != prev):
                return False
            prev = r["hash"]
        return True

    def head(self) -> dict:
        r = self.db.one("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1")
        return {"seq": r["seq"] if r else 0, "hash": r["hash"] if r else self.db.meta("audit_base", "00" * 32)}

    def sign_head(self, now_ms: int) -> dict:
        """The daily signed head (kind `audit`); the gateway and every approver device keep a copy (§7.6)."""
        h = self.head()
        obj = {"v": 1, "k": "audit", "seq": h["seq"], "hash": h["hash"], "at": now_ms}
        signed = {"obj": obj, "sig": P.component_sign(self.priv, "desk-core", "audit", obj), "by": "desk-core"}
        if self.dir:
            CH.write_atomic(os.path.join(self.dir, "audit-head.json"), json.dumps(signed).encode())
        return signed

    def prune(self, before_ms: int) -> int:
        """Rows older than audit_days go, with secure_delete; the chain keeps going from the oldest row kept."""
        with self.db.tx() as db:
            old = db.q("SELECT seq, hash FROM audit WHERE at < ? ORDER BY seq", before_ms)
            if not old:
                return 0
            db.set_meta("audit_base", old[-1]["hash"])
            db.x("DELETE FROM audit WHERE seq <= ?", old[-1]["seq"])
        return len(old)
