# SPDX-License-Identifier: AGPL-3.0-only
"""People registry: the single authority on WHO is who across every source.

SQLite (WAL) so the Telegram bot (gateway container) and host jobs share it safely.
- person:      one human; merged people keep a row pointing at the survivor (merged_into)
- identifier:  (kind, value) -> person. kinds: tg, email, phone, voice, wa. A value belongs to one person.
               Two records sharing an identifier ARE the same person (the only automatic merge).
- alias:       every name a person goes by (any script); `norm` = people_names.key
- not_same:    pairs the user said are different people (never suggested or merged again)
- candidate:   suggested merges waiting for the user (daily queue)
- event:       append-only log of merges/splits/edits (undo + propagation to graph/notes)
"""
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

import people_names as N

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS person (
  id TEXT PRIMARY KEY, display_name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
  merged_into TEXT, is_owner INTEGER NOT NULL DEFAULT 0, note TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS identifier (
  kind TEXT NOT NULL, value TEXT NOT NULL, person_id TEXT NOT NULL REFERENCES person(id),
  source TEXT, verified INTEGER NOT NULL DEFAULT 0, added_at REAL, PRIMARY KEY (kind, value));
CREATE INDEX IF NOT EXISTS identifier_person ON identifier(person_id);
CREATE TABLE IF NOT EXISTS alias (
  person_id TEXT NOT NULL REFERENCES person(id), text TEXT NOT NULL, norm TEXT NOT NULL, source TEXT,
  PRIMARY KEY (person_id, text));
CREATE INDEX IF NOT EXISTS alias_norm ON alias(norm);
CREATE TABLE IF NOT EXISTS not_same (a TEXT NOT NULL, b TEXT NOT NULL, decided_at REAL, PRIMARY KEY (a, b));
CREATE TABLE IF NOT EXISTS candidate (
  id INTEGER PRIMARY KEY AUTOINCREMENT, a TEXT NOT NULL, b TEXT NOT NULL, score REAL NOT NULL,
  rule TEXT, evidence TEXT, state TEXT NOT NULL DEFAULT 'pending', created_at REAL, asked_at REAL, decided_at REAL,
  UNIQUE (a, b));
CREATE TABLE IF NOT EXISTS question (
  id INTEGER PRIMARY KEY AUTOINCREMENT, members TEXT NOT NULL, cids TEXT NOT NULL, asked_at REAL, answered_at REAL, answer TEXT);
CREATE TABLE IF NOT EXISTS event (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, op TEXT, payload TEXT);
"""

KINDS = ("tg", "email", "phone", "voice", "wa", "gcontact")  # gcontact = <account>/<resourceName>


def default_db() -> Path:
    if os.environ.get("PEOPLE_DB"):
        return Path(os.environ["PEOPLE_DB"])
    container = Path("/home/node/.openclaw/people-registry")
    if container.parent.is_dir():
        return container / "people.db"
    return Path(__file__).resolve().parents[2] / "people-registry" / "people.db"


def norm_identifier(kind: str, value: str) -> str:
    v = (value or "").strip()
    if kind == "email":
        return v.lower()
    if kind in ("phone", "wa"):
        digits = re.sub(r"\D", "", v)
        if len(digits) == 11 and digits.startswith("8"):   # Russian trunk prefix 8XXXXXXXXXX -> 7XXXXXXXXXX
            digits = "7" + digits[1:]
        return digits
    return v


class Registry:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else default_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------------------ basics
    def _log(self, op: str, **payload) -> None:
        self.db.execute("INSERT INTO event(at, op, payload) VALUES (?,?,?)", (time.time(), op, json.dumps(payload, ensure_ascii=False)))

    def resolve(self, pid: str | None) -> str | None:
        """Follow merges to the surviving person."""
        seen = set()
        while pid and pid not in seen:
            seen.add(pid)
            row = self.db.execute("SELECT merged_into FROM person WHERE id=?", (pid,)).fetchone()
            if not row or not row["merged_into"]:
                return pid
            pid = row["merged_into"]
        return pid

    def person(self, pid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM person WHERE id=?", (self.resolve(pid),)).fetchone()

    def new_person(self, name: str, source: str, owner: bool = False) -> str:
        pid = "p_" + uuid.uuid4().hex[:10]
        now = time.time()
        self.db.execute("INSERT INTO person(id, display_name, is_owner, created_at, updated_at) VALUES (?,?,?,?,?)",
                        (pid, name.strip() or "?", int(owner), now, now))
        self.add_alias(pid, name, source)
        self._log("create", person=pid, name=name, source=source)
        return pid

    def add_alias(self, pid: str, text: str, source: str) -> None:
        text = (text or "").strip()
        if text and "@" not in text and N.tokens(text):  # an email is an identifier, not a name
            self.db.execute("INSERT OR IGNORE INTO alias(person_id, text, norm, source) VALUES (?,?,?,?)",
                            (self.resolve(pid), text, N.key(text), source))

    def remove_alias(self, pid: str, text: str) -> None:
        """Forget a name (the display name always stays an alias)."""
        pid = self.resolve(pid)
        if text.strip() != self.person(pid)["display_name"]:
            self.db.execute("DELETE FROM alias WHERE person_id=? AND text=?", (pid, text.strip()))
            self._log("unalias", person=pid, text=text)

    def link_voice(self, voice_id: str, name: str, source: str = "meeting-sync") -> str:
        """A meeting voice was named: attach it to the one person with that full name/alias, else a new
        person (name-only overlaps then become questions). Re-naming a linked voice moves it."""
        name = name.strip()
        current = self.by_identifier("voice", voice_id)
        if current and N.key(name) in {r["norm"] for r in self.db.execute("SELECT norm FROM alias WHERE person_id=?", (current,))}:
            return current
        exact = [r["id"] for r in self.db.execute(
            "SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id WHERE p.status='active' AND a.norm=?",
            (N.key(name),))]
        if len(exact) == 1 and len(N.tokens(name)) >= 2:
            pid = exact[0]
        elif current and len(self.db.execute("SELECT 1 FROM identifier WHERE person_id=?", (current,)).fetchall()) == 1:
            pid = current            # a voice-only person: just renamed
            self.rename(pid, name)
            return pid
        else:
            pid = self.new_person(name, "voice")
        if current and current != pid:
            self.db.execute("DELETE FROM identifier WHERE kind='voice' AND value=?", (voice_id,))
        return self.add_identifier(pid, "voice", voice_id, source, verified=True)

    def by_identifier(self, kind: str, value: str) -> str | None:
        row = self.db.execute("SELECT person_id FROM identifier WHERE kind=? AND value=?",
                              (kind, norm_identifier(kind, value))).fetchone()
        return self.resolve(row["person_id"]) if row else None

    def add_identifier(self, pid: str, kind: str, value: str, source: str, verified: bool = False) -> str:
        """Attach an identifier. If another person already has it, the two are the same: merge.
        Returns the surviving person id."""
        assert kind in KINDS, kind
        value = norm_identifier(kind, value)
        if not value:
            return self.resolve(pid)
        pid = self.resolve(pid)
        owner = self.by_identifier(kind, value)
        if owner and owner != pid:
            if self.is_not_same(owner, pid):
                return pid  # the user said they differ: keep the identifier where it was
            return self.merge(pid, owner, reason=f"shared {kind}", auto=True)
        self.db.execute("INSERT OR IGNORE INTO identifier(kind, value, person_id, source, verified, added_at) VALUES (?,?,?,?,?,?)",
                        (kind, value, pid, source, int(verified), time.time()))
        return pid

    # ------------------------------------------------------------------ merge / split
    def is_not_same(self, a: str, b: str) -> bool:
        a, b = sorted((self.resolve(a), self.resolve(b)))
        return self.db.execute("SELECT 1 FROM not_same WHERE a=? AND b=?", (a, b)).fetchone() is not None

    def mark_not_same(self, a: str, b: str) -> None:
        a, b = sorted((self.resolve(a), self.resolve(b)))
        self.db.execute("INSERT OR IGNORE INTO not_same(a, b, decided_at) VALUES (?,?,?)", (a, b, time.time()))
        self.db.execute("UPDATE candidate SET state='rejected', decided_at=? WHERE ((a=? AND b=?) OR (a=? AND b=?)) AND state='pending'",
                        (time.time(), a, b, b, a))
        self._log("not_same", a=a, b=b)

    def merge(self, src: str, dst: str, reason: str = "user", auto: bool = False) -> str:
        """Fold person src into dst; returns dst. The owner always survives."""
        src, dst = self.resolve(src), self.resolve(dst)
        if src == dst:
            return dst
        ps, pd = self.person(src), self.person(dst)
        if ps["is_owner"] and not pd["is_owner"]:
            src, dst, ps, pd = dst, src, pd, ps
        if len(N.tokens(ps["display_name"])) > len(N.tokens(pd["display_name"])) and not pd["is_owner"]:
            self.db.execute("UPDATE person SET display_name=? WHERE id=?", (ps["display_name"], dst))
        now = time.time()
        self.db.execute("BEGIN")
        try:
            self.db.execute("UPDATE identifier SET person_id=? WHERE person_id=?", (dst, src))
            self.db.execute("INSERT OR IGNORE INTO alias(person_id, text, norm, source) SELECT ?, text, norm, source FROM alias WHERE person_id=?", (dst, src))
            self.db.execute("DELETE FROM alias WHERE person_id=?", (src,))
            for col in ("a", "b"):
                self.db.execute(f"UPDATE OR IGNORE candidate SET {col}=? WHERE {col}=?", (dst, src))
            self.db.execute("DELETE FROM candidate WHERE a=b")
            self.db.execute("DELETE FROM candidate WHERE a=? OR b=?", (src, src))
            for col, other in (("a", "b"), ("b", "a")):
                self.db.execute(f"INSERT OR IGNORE INTO not_same(a, b, decided_at) SELECT MIN(?, {other}), MAX(?, {other}), decided_at FROM not_same WHERE {col}=?", (dst, dst, src))
            self.db.execute("DELETE FROM not_same WHERE a=? OR b=?", (src, src))
            self.db.execute("UPDATE person SET status='merged', merged_into=?, updated_at=? WHERE id=?", (dst, now, src))
            self.db.execute("UPDATE person SET updated_at=? WHERE id=?", (now, dst))
            self._log("merge", src=src, dst=dst, reason=reason, auto=auto)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return dst

    def split_identifier(self, kind: str, value: str, name: str | None = None) -> str:
        """'This email isn't Sasha's': move one identifier to a new person, never to be merged back."""
        value = norm_identifier(kind, value)
        old = self.by_identifier(kind, value)
        if old is None:
            raise KeyError(f"{kind}:{value}")
        new = self.new_person(name or value, "split")
        self.db.execute("UPDATE identifier SET person_id=? WHERE kind=? AND value=?", (new, kind, value))
        self.mark_not_same(old, new)
        self._log("split", kind=kind, value=value, src=old, dst=new)
        return new

    def rename(self, pid: str, name: str) -> None:
        pid = self.resolve(pid)
        self.db.execute("UPDATE person SET display_name=?, updated_at=? WHERE id=?", (name.strip(), time.time(), pid))
        self.add_alias(pid, name, "user")
        self._log("rename", person=pid, name=name)

    # ------------------------------------------------------------------ queries
    def find(self, query: str, limit: int = 8) -> list[sqlite3.Row]:
        """People whose alias matches a name (folded, any script/order) or an identifier."""
        q = query.strip()
        for kind in ("email", "phone", "tg", "voice"):
            pid = self.by_identifier(kind, q)
            if pid:
                return [self.person(pid)]
        k = N.key(q)
        rows = self.db.execute(
            "SELECT DISTINCT p.* FROM alias a JOIN person p ON p.id=a.person_id WHERE p.status='active' AND (a.norm=? OR a.norm LIKE ? OR a.norm LIKE ?) LIMIT ?",
            (k, k + " %", "% " + k, limit)).fetchall()
        if not rows and k:
            firsts = {N.fold(t) for t in N.tokens(q)}
            rows = [r for r in self.db.execute("SELECT * FROM person WHERE status='active'").fetchall()
                    if any(N.fold(t) in firsts for t in N.tokens(r["display_name"]))][:limit]
        return rows

    def card(self, pid: str) -> dict:
        pid = self.resolve(pid)
        p = self.person(pid)
        ids = self.db.execute("SELECT kind, value, source, verified FROM identifier WHERE person_id=? ORDER BY kind", (pid,)).fetchall()
        aliases = [r["text"] for r in self.db.execute("SELECT text FROM alias WHERE person_id=? ORDER BY text", (pid,))]
        return {"id": pid, "name": p["display_name"], "owner": bool(p["is_owner"]), "aliases": aliases,
                "identifiers": [dict(r) for r in ids]}

    def stats(self) -> dict:
        one = lambda sql: self.db.execute(sql).fetchone()[0]
        return {"people": one("SELECT COUNT(*) FROM person WHERE status='active'"),
                "merged": one("SELECT COUNT(*) FROM person WHERE status='merged'"),
                "identifiers": one("SELECT COUNT(*) FROM identifier"),
                "pending": one("SELECT COUNT(*) FROM candidate WHERE state='pending'")}
