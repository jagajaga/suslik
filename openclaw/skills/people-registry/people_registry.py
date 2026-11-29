# SPDX-License-Identifier: AGPL-3.0-only
"""People registry: the single authority on WHO is who across every source.

SQLite (WAL) so the Telegram bot (gateway container) and host jobs share it safely.
- person:      one human; merged people keep a row pointing at the survivor (merged_into)
- identifier:  (kind, value) -> person. kinds: tg, email, phone, voice, wa. A value belongs to one person.
               Two records sharing an identifier ARE the same person (the only automatic merge).
- alias:       every name a person goes by (any script); `norm` = people_names.key
- not_same:    pairs the user said are different people (never suggested or merged again)
- candidate:   suggested merges waiting for the user (daily queue)
- not_person:  records the user said are not a person (a bot, a channel, a group, junk), with what they are.
               Their person row has status 'not_person': every query that lists or links people (status
               'active') leaves them out, while their identifiers keep pointing at them, so a re-import
               finds the marked record instead of creating the "person" again. Reversible (unmark_not_person).
- event:       append-only log of merges/splits/edits (undo + propagation to graph/notes)
"""
import json
import os
import re
import sqlite3
import sys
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
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS not_person (person_id TEXT PRIMARY KEY, what TEXT NOT NULL, decided_at REAL);
CREATE TABLE IF NOT EXISTS spelling_verdict (
  name_norm TEXT NOT NULL, alias_norm TEXT NOT NULL, same INTEGER NOT NULL, judge TEXT, at REAL,
  PRIMARY KEY (name_norm, alias_norm));
"""

# Alias source of a spelling the registry learned (a link already made, or a judged spelling variant).
# Such aliases make the name resolve; they are not shown as the person's names in their note.
SPELLING_SOURCE = "spelling"

KINDS = ("tg", "email", "phone", "voice", "wa", "gcontact")  # gcontact = <account>/<resourceName>

# person.status of a record the user said is not a person, and what it can be instead.
NOT_PERSON = "not_person"
NOT_PERSON_KINDS = ("bot", "channel", "group", "junk")


class NotAPerson(ValueError):
    """A merge that would make a person of a record the user said is not one (or hide a person in it)."""


def _host_home() -> Path:
    """The assistant's home on the host (config/instance_settings.py openclaw_home): OPENCLAW_CONFIG_DIR, else this
    checkout's openclaw/."""
    here = Path(__file__).resolve()
    try:
        sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(here.parents[3] / "config"))
        import instance_settings
        return Path(instance_settings.openclaw_home(here.parents[3]))
    except ImportError:
        return here.parents[2]


def default_db() -> Path:
    if os.environ.get("PEOPLE_DB"):
        return Path(os.environ["PEOPLE_DB"])
    container = Path("/home/node/.openclaw/people-registry")
    if container.parent.is_dir():
        return container / "people.db"
    return _host_home() / "people-registry" / "people.db"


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
        self._renorm()

    def _renorm(self) -> None:
        """Stored alias norms follow the current people_names.key (recomputed once when it changes)."""
        row = self.db.execute("SELECT v FROM meta WHERE k='norm_scheme'").fetchone()
        if row and row["v"] == N.NORM_SCHEME:
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            rows = self.db.execute("SELECT rowid, text FROM alias").fetchall()
            self.db.executemany("UPDATE alias SET norm=? WHERE rowid=?", [(N.key(r["text"]), r["rowid"]) for r in rows])
            self.db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('norm_scheme', ?)", (N.NORM_SCHEME,))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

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
            if source != SPELLING_SOURCE:  # a learned spelling someone now names them by is a name of theirs
                self.db.execute("UPDATE alias SET source=? WHERE person_id=? AND text=? AND source=?",
                                (source, self.resolve(pid), text, SPELLING_SOURCE))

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
            if self.is_not_same(owner, pid) or self.is_not_person(owner) != self.is_not_person(pid):
                return pid  # the user said they differ, or that one of them is no person: keep it where it was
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
        if NOT_PERSON in (ps["status"], pd["status"]) and ps["status"] != pd["status"]:
            gone = ps if ps["status"] == NOT_PERSON else pd
            raise NotAPerson(f"«{gone['display_name']}» is marked as not a person; unmark it first")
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

    # ------------------------------------------------------------------ not a person
    def is_not_person(self, pid: str | None) -> bool:
        p = self.person(pid) if pid else None
        return p is not None and p["status"] == NOT_PERSON

    def is_person(self, pid: str | None) -> bool:
        """An active person record (not merged away, not marked as a bot, channel, group or junk)."""
        p = self.person(pid) if pid else None
        return p is not None and p["status"] == "active"

    def mark_not_person(self, pid: str, what: str = "junk") -> str:
        """The user says this record is not a person but a bot, a channel, a group or junk. It leaves every list
        of people and every link to one, and stays marked across re-imports. Returns the record's id."""
        if what not in NOT_PERSON_KINDS:
            raise ValueError(f"what must be one of {', '.join(NOT_PERSON_KINDS)}")
        pid = self.resolve(pid)
        p = self.person(pid)
        if p is None:
            raise KeyError(pid)
        if p["is_owner"]:
            raise ValueError("the owner is a person")
        now = time.time()
        self.db.execute("BEGIN")
        try:
            self.db.execute("UPDATE person SET status=?, updated_at=? WHERE id=?", (NOT_PERSON, now, pid))
            self.db.execute("INSERT OR REPLACE INTO not_person(person_id, what, decided_at) VALUES (?,?,?)", (pid, what, now))
            # "same person?" questions about it are moot; they come back by themselves if it is unmarked
            self.db.execute("DELETE FROM candidate WHERE state='pending' AND (a=? OR b=?)", (pid, pid))
            self._log("not_person", person=pid, what=what)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return pid

    def unmark_not_person(self, pid: str) -> str:
        """Undo mark_not_person: a person again, listed and linked as before. Returns the record's id."""
        pid = self.resolve(pid)
        p = self.person(pid)
        if p is None:
            raise KeyError(pid)
        if p["status"] == NOT_PERSON:
            self.db.execute("UPDATE person SET status='active', updated_at=? WHERE id=?", (time.time(), pid))
            self.db.execute("DELETE FROM not_person WHERE person_id=?", (pid,))
            self._log("is_person", person=pid)
        return pid

    def not_people(self) -> list[dict]:
        """Every record marked as not a person, newest first: {id, name, what, decided_at}."""
        return [dict(r) for r in self.db.execute(
            "SELECT p.id, p.display_name AS name, coalesce(n.what, 'junk') AS what, n.decided_at FROM person p "
            "LEFT JOIN not_person n ON n.person_id=p.id WHERE p.status=? ORDER BY n.decided_at DESC, p.id", (NOT_PERSON,))]

    def find_not_person(self, query: str) -> list[sqlite3.Row]:
        """Marked records by id, identifier or exact (folded) name: how the user finds one to unmark."""
        q = query.strip()
        pid = self.resolve(q) if q.startswith("p_") else None
        for kind in ("email", "phone", "tg", "voice"):
            pid = pid or self.by_identifier(kind, q)
        if pid:
            return [self.person(pid)] if self.is_not_person(pid) else []
        return self.db.execute("SELECT DISTINCT p.* FROM alias a JOIN person p ON p.id=a.person_id "
                               "WHERE p.status=? AND a.norm=?", (NOT_PERSON, N.key(q))).fetchall()

    # ------------------------------------------------------------------ learned spellings
    def _holders(self, norm: str) -> set[str]:
        return {self.resolve(r["person_id"]) for r in self.db.execute(
            "SELECT a.person_id FROM alias a JOIN person p ON p.id=a.person_id WHERE p.status='active' AND a.norm=?", (norm,))}

    def remember_spellings(self, pairs) -> int:
        """Keep (name, person id) pairs a resolver already linked as that person's spelling aliases, so the
        link survives a change of key() and other stages resolve the same spelling. Only full names (2+
        words), only active people, never a name another person already goes by. Returns how many were added."""
        added = 0
        for name, pid in pairs:
            pid = self.resolve(pid)
            k = N.key(name or "")
            if len(k.split()) < 2 or not pid:
                continue
            p = self.person(pid)
            if p is None or p["status"] != "active":
                continue
            holders = self._holders(k)
            if holders and holders != {pid}:
                continue
            if holders == {pid}:
                continue                       # already resolves to them
            self.db.execute("INSERT OR IGNORE INTO alias(person_id, text, norm, source) VALUES (?,?,?,?)",
                            (pid, name.strip(), k, SPELLING_SOURCE))
            added += 1
        return added

    def remember_links_once(self, pairs) -> int | None:
        """remember_spellings for the links a resolver made under an older key scheme, once per scheme
        (people_names.NORM_SCHEME): the links survive the change of key, and afterwards a link removed on
        purpose (an alias the owner deleted) is not brought back. Names the owner removed are skipped.
        Returns how many were added, or None when this scheme's links were already remembered."""
        row = self.db.execute("SELECT v FROM meta WHERE k='links_remembered'").fetchone()
        if row and row["v"] == N.NORM_SCHEME:
            return None
        removed = set()
        for r in self.db.execute("SELECT payload FROM event WHERE op='unalias'"):
            p = json.loads(r["payload"])
            removed.add((self.resolve(p.get("person")), N.key(p.get("text") or "")))
        added = self.remember_spellings((n, p) for n, p in pairs if (self.resolve(p), N.key(n or "")) not in removed)
        self.db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('links_remembered', ?)", (N.NORM_SCHEME,))
        return added

    def spelling_candidates(self, names, max_edits: int = 4, min_ratio: float = 0.6) -> list[dict]:
        """Full names (2-3 words) no active person goes by, each with the full-name aliases it could be a
        spelling of: same number of words, one word identical or every first letter the same, at most
        `max_edits` letter edits in all and every word at least `min_ratio` similar (difflib).
        On a real registry this keeps nearly all the names the old phonetic folds resolved,
        in about 800 pairs over 58k graph names. Pairs already judged are left out.
        Returns [{"name", "alias", "person_id"}]."""
        import difflib
        import itertools
        aliases = []
        for r in self.db.execute("SELECT a.person_id, a.text FROM alias a JOIN person p ON p.id=a.person_id "
                                 "WHERE p.status='active'"):
            t = [N.fold(x) for x in N.tokens(r["text"])]
            if 2 <= len(t) <= 3:
                aliases.append((self.resolve(r["person_id"]), r["text"], t))
        held = {" ".join(sorted(t)) for _, _, t in aliases}
        by_word, by_initials = {}, {}
        for i, (_, _, t) in enumerate(aliases):
            for w in t:
                by_word.setdefault((len(t), w), set()).add(i)
            by_initials.setdefault(tuple(sorted(w[0] for w in t)), set()).add(i)
        judged = {(r["name_norm"], r["alias_norm"]) for r in self.db.execute("SELECT name_norm, alias_norm FROM spelling_verdict")}

        def close(q, c):
            for perm in itertools.permutations(c):
                if sum(N.edits(a, b) for a, b in zip(q, perm)) <= max_edits and \
                        all(difflib.SequenceMatcher(None, a, b).ratio() >= min_ratio for a, b in zip(q, perm)):
                    return True
            return False

        out, seen = [], set()
        for name in names:
            q = [N.fold(x) for x in N.tokens(name or "")]
            qk = " ".join(sorted(q))
            if not 2 <= len(q) <= 3 or qk in held or qk in seen:
                continue
            seen.add(qk)
            idx = set(by_initials.get(tuple(sorted(w[0] for w in q)), ()))
            for w in q:
                idx |= by_word.get((len(q), w), set())
            for i in sorted(idx):
                pid, text, t = aliases[i]
                if len(t) == len(q) and (qk, N.key(text)) not in judged and close(q, t):
                    out.append({"name": name, "alias": text, "person_id": pid})
        return out

    def learn_spellings(self, verdicts, judge: str = "") -> int:
        """Record judged candidates ({"name", "alias", "person_id", "same": True/False}; None = no verdict,
        asked again next time) and add each name judged the same as exactly one person's alias as that
        person's spelling alias. Returns how many aliases were added."""
        now = time.time()
        same_as: dict[str, set[str]] = {}
        names: dict[str, str] = {}
        for v in verdicts:
            if v.get("same") is None:
                continue
            nk, ak = N.key(v["name"]), N.key(v["alias"])
            self.db.execute("INSERT OR REPLACE INTO spelling_verdict(name_norm, alias_norm, same, judge, at) VALUES (?,?,?,?,?)",
                            (nk, ak, int(bool(v["same"])), judge, now))
            if v["same"]:
                same_as.setdefault(nk, set()).add(self.resolve(v["person_id"]))
                names[nk] = v["name"]
        return self.remember_spellings((names[k], next(iter(p))) for k, p in same_as.items() if len(p) == 1)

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
        what = None
        if p["status"] == NOT_PERSON:
            row = self.db.execute("SELECT what FROM not_person WHERE person_id=?", (pid,)).fetchone()
            what = row["what"] if row else "junk"
        return {"id": pid, "name": p["display_name"], "owner": bool(p["is_owner"]), "aliases": aliases,
                "identifiers": [dict(r) for r in ids], "not_person": what}

    def stats(self) -> dict:
        one = lambda sql: self.db.execute(sql).fetchone()[0]
        return {"people": one("SELECT COUNT(*) FROM person WHERE status='active'"),
                "merged": one("SELECT COUNT(*) FROM person WHERE status='merged'"),
                "not_people": one(f"SELECT COUNT(*) FROM person WHERE status='{NOT_PERSON}'"),
                "identifiers": one("SELECT COUNT(*) FROM identifier"),
                "pending": one("SELECT COUNT(*) FROM candidate WHERE state='pending'")}
