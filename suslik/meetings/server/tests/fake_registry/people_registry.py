# SPDX-License-Identifier: AGPL-3.0-only
"""Test stand-in for the bot's people_registry: the same schema and method signatures, simplified.

The meetings service never vendors the real registry; this fake only mirrors the interface app/people.py uses.
"""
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
  kind TEXT NOT NULL, value TEXT NOT NULL, person_id TEXT NOT NULL, source TEXT, verified INTEGER NOT NULL DEFAULT 0,
  added_at REAL, PRIMARY KEY (kind, value));
CREATE TABLE IF NOT EXISTS alias (person_id TEXT NOT NULL, text TEXT NOT NULL, norm TEXT NOT NULL, source TEXT,
  PRIMARY KEY (person_id, text));
CREATE TABLE IF NOT EXISTS not_same (a TEXT NOT NULL, b TEXT NOT NULL, decided_at REAL, PRIMARY KEY (a, b));
CREATE TABLE IF NOT EXISTS candidate (
  id INTEGER PRIMARY KEY AUTOINCREMENT, a TEXT NOT NULL, b TEXT NOT NULL, score REAL NOT NULL, rule TEXT, evidence TEXT,
  state TEXT NOT NULL DEFAULT 'pending', created_at REAL, asked_at REAL, decided_at REAL, UNIQUE (a, b));
"""
KINDS = ("tg", "email", "phone", "voice", "wa", "gcontact")


def norm_identifier(kind, value):
    v = (value or "").strip()
    return v.lower() if kind == "email" else re.sub(r"\D", "", v) if kind in ("phone", "wa") else v


class Registry:
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def resolve(self, pid):
        seen = set()
        while pid and pid not in seen:
            seen.add(pid)
            row = self.db.execute("SELECT merged_into FROM person WHERE id=?", (pid,)).fetchone()
            if not row or not row["merged_into"]:
                return pid
            pid = row["merged_into"]
        return pid

    def person(self, pid):
        return self.db.execute("SELECT * FROM person WHERE id=?", (self.resolve(pid),)).fetchone()

    def new_person(self, name, source, owner=False):
        pid = "p_" + uuid.uuid4().hex[:10]
        self.db.execute("INSERT INTO person(id, display_name, is_owner, created_at) VALUES (?,?,?,?)",
                        (pid, name.strip(), int(owner), time.time()))
        self.add_alias(pid, name, source)
        return pid

    def add_alias(self, pid, text, source):
        text = (text or "").strip()
        if text and "@" not in text and N.tokens(text):
            self.db.execute("INSERT OR IGNORE INTO alias VALUES (?,?,?,?)", (self.resolve(pid), text, N.key(text), source))

    def remove_alias(self, pid, text):
        pid = self.resolve(pid)
        if text.strip() != self.person(pid)["display_name"]:
            self.db.execute("DELETE FROM alias WHERE person_id=? AND text=?", (pid, text.strip()))

    def rename(self, pid, name):
        pid = self.resolve(pid)
        self.db.execute("UPDATE person SET display_name=? WHERE id=?", (name.strip(), pid))
        self.add_alias(pid, name, "user")

    def link_voice(self, voice_id, name, source="meeting-sync"):
        name = name.strip()
        current = self.by_identifier("voice", voice_id)
        if current and N.key(name) in {r["norm"] for r in self.db.execute("SELECT norm FROM alias WHERE person_id=?", (current,))}:
            return current
        exact = [r["id"] for r in self.db.execute(
            "SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id WHERE p.status='active' AND a.norm=?", (N.key(name),))]
        if len(exact) == 1 and len(N.tokens(name)) >= 2:
            pid = exact[0]
        elif current and len(self.db.execute("SELECT 1 FROM identifier WHERE person_id=?", (current,)).fetchall()) == 1:
            self.rename(current, name)
            return current
        else:
            pid = self.new_person(name, "voice")
        if current and current != pid:
            self.db.execute("DELETE FROM identifier WHERE kind='voice' AND value=?", (voice_id,))
        return self.add_identifier(pid, "voice", voice_id, source, verified=True)

    def by_identifier(self, kind, value):
        row = self.db.execute("SELECT person_id FROM identifier WHERE kind=? AND value=?",
                              (kind, norm_identifier(kind, value))).fetchone()
        return self.resolve(row["person_id"]) if row else None

    def add_identifier(self, pid, kind, value, source, verified=False):
        assert kind in KINDS, kind
        value, pid = norm_identifier(kind, value), self.resolve(pid)
        if not value:
            return pid
        owner = self.by_identifier(kind, value)
        if owner and owner != pid:
            return pid if self.is_not_same(owner, pid) else self.merge(pid, owner, reason=f"shared {kind}", auto=True)
        self.db.execute("INSERT OR IGNORE INTO identifier VALUES (?,?,?,?,?,?)", (kind, value, pid, source, int(verified), time.time()))
        return pid

    def is_not_same(self, a, b):
        a, b = sorted((self.resolve(a), self.resolve(b)))
        return self.db.execute("SELECT 1 FROM not_same WHERE a=? AND b=?", (a, b)).fetchone() is not None

    def mark_not_same(self, a, b):
        a, b = sorted((self.resolve(a), self.resolve(b)))
        self.db.execute("INSERT OR IGNORE INTO not_same VALUES (?,?,?)", (a, b, time.time()))
        self.db.execute("UPDATE candidate SET state='rejected' WHERE ((a=? AND b=?) OR (a=? AND b=?)) AND state='pending'", (a, b, b, a))

    def merge(self, src, dst, reason="user", auto=False):
        src, dst = self.resolve(src), self.resolve(dst)
        if src == dst:
            return dst
        if self.person(src)["is_owner"] and not self.person(dst)["is_owner"]:
            src, dst = dst, src
        self.db.execute("UPDATE identifier SET person_id=? WHERE person_id=?", (dst, src))
        self.db.execute("INSERT OR IGNORE INTO alias SELECT ?, text, norm, source FROM alias WHERE person_id=?", (dst, src))
        self.db.execute("DELETE FROM alias WHERE person_id=?", (src,))
        self.db.execute("DELETE FROM candidate WHERE a=? OR b=?", (src, src))
        self.db.execute("UPDATE person SET status='merged', merged_into=? WHERE id=?", (dst, src))
        return dst

    def split_identifier(self, kind, value, name=None):
        value = norm_identifier(kind, value)
        old = self.by_identifier(kind, value)
        if old is None:
            raise KeyError(f"{kind}:{value}")
        new = self.new_person(name or value, "split")
        self.db.execute("UPDATE identifier SET person_id=? WHERE kind=? AND value=?", (new, kind, value))
        self.mark_not_same(old, new)
        return new

    def mark_not_person(self, pid, what="junk"):
        pid = self.resolve(pid)
        self.db.execute("UPDATE person SET status='not_person', note=? WHERE id=?", (what, pid))
        return pid

    def unmark_not_person(self, pid):
        pid = self.resolve(pid)
        self.db.execute("UPDATE person SET status='active', note=NULL WHERE id=? AND status='not_person'", (pid,))
        return pid

    def not_people(self):
        return [{"id": r["id"], "name": r["display_name"], "what": r["note"], "decided_at": None}
                for r in self.db.execute("SELECT * FROM person WHERE status='not_person' ORDER BY id")]

    def card(self, pid):
        pid = self.resolve(pid)
        p = self.person(pid)
        ids = self.db.execute("SELECT kind, value, source, verified FROM identifier WHERE person_id=? ORDER BY kind", (pid,)).fetchall()
        aliases = [r["text"] for r in self.db.execute("SELECT text FROM alias WHERE person_id=? ORDER BY text", (pid,))]
        return {"id": pid, "name": p["display_name"], "owner": bool(p["is_owner"]), "aliases": aliases,
                "identifiers": [dict(r) for r in ids], "not_person": p["note"] if p["status"] == "not_person" else None}
