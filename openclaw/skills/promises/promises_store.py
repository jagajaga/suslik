# SPDX-License-Identifier: AGPL-3.0-only
"""Promises store: commitments the owner made (i_owe) or is waiting on (they_owe).

SQLite (WAL) shared by the bot's `promises` skill (gateway container) and the host's proactive
jobs (extraction from meetings and chats). Stdlib only, Python 3.11-compatible.

promise:  one commitment. status open -> done | dismissed (reopen allowed).
          (source_kind, source_key) is unique, so re-running an extractor never duplicates.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS promise (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL DEFAULT 'i_owe',      -- i_owe | they_owe
  text TEXT NOT NULL,
  person_id TEXT, person_name TEXT,
  due TEXT NOT NULL DEFAULT '',                  -- YYYY-MM-DD or ''
  due_text TEXT NOT NULL DEFAULT '',             -- as said ("next week")
  status TEXT NOT NULL DEFAULT 'open',           -- open | done | dismissed
  source_kind TEXT NOT NULL,                     -- meeting | telegram | whatsapp | manual
  source_key TEXT NOT NULL,
  source_title TEXT NOT NULL DEFAULT '',
  source_link TEXT NOT NULL DEFAULT '',          -- vault-relative note path
  source_date TEXT NOT NULL DEFAULT '',          -- YYYY-MM-DD the promise was made
  quote TEXT NOT NULL DEFAULT '',
  created_at REAL, updated_at REAL, closed_at REAL,
  UNIQUE (source_kind, source_key));
CREATE INDEX IF NOT EXISTS promise_status ON promise(status, due);
CREATE INDEX IF NOT EXISTS promise_person ON promise(person_id);
"""

DIRECTIONS = ("i_owe", "they_owe")
STATUSES = ("open", "done", "dismissed")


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


def state_dir() -> Path:
    """openclaw/proactive/ — the gateway sees it as /home/node/.openclaw/proactive."""
    if os.environ.get("PROACTIVE_DIR"):
        return Path(os.environ["PROACTIVE_DIR"])
    container = Path("/home/node/.openclaw")
    if container.is_dir():
        return container / "proactive"
    return _host_home() / "proactive"


def default_db() -> Path:
    if os.environ.get("PROMISES_DB"):
        return Path(os.environ["PROMISES_DB"])
    return state_dir() / "promises.db"


class Store:
    def __init__(self, path=None):
        p = Path(path) if path else default_db()
        p.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(p), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # ------------------------------------------------------------------ writes
    def add(self, *, text, source_kind, source_key, direction="i_owe", person_id=None, person_name=None,
            due="", due_text="", source_title="", source_link="", source_date="", quote="",
            status="open"):
        """Insert unless (source_kind, source_key) exists. Returns (id, created)."""
        if direction not in DIRECTIONS:
            raise ValueError("direction must be one of " + ", ".join(DIRECTIONS))
        if status not in STATUSES:
            raise ValueError("bad status " + status)
        row = self.db.execute("SELECT id FROM promise WHERE source_kind=? AND source_key=?",
                              (source_kind, source_key)).fetchone()
        if row:
            return row["id"], False
        now = time.time()
        cur = self.db.execute(
            "INSERT INTO promise (direction, text, person_id, person_name, due, due_text, status, source_kind,"
            " source_key, source_title, source_link, source_date, quote, created_at, updated_at, closed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (direction, text.strip(), person_id, person_name, due or "", due_text or "", status, source_kind,
             source_key, source_title or "", source_link or "", source_date or "", (quote or "")[:500],
             now, now, now if status != "open" else None))
        self.db.commit()
        return cur.lastrowid, True

    def set_status(self, pid, status):
        if status not in STATUSES:
            raise ValueError("bad status " + status)
        now = time.time()
        cur = self.db.execute("UPDATE promise SET status=?, updated_at=?, closed_at=? WHERE id=?",
                              (status, now, None if status == "open" else now, int(pid)))
        self.db.commit()
        return cur.rowcount == 1

    def set_due(self, pid, due):
        cur = self.db.execute("UPDATE promise SET due=?, updated_at=? WHERE id=?", (due, time.time(), int(pid)))
        self.db.commit()
        return cur.rowcount == 1

    # ------------------------------------------------------------------ reads
    def get(self, pid):
        return self.db.execute("SELECT * FROM promise WHERE id=?", (int(pid),)).fetchone()

    def open(self, direction=None, person_ids=None, limit=None):
        sql = "SELECT * FROM promise WHERE status='open'"
        args = []
        if direction:
            sql += " AND direction=?"
            args.append(direction)
        if person_ids is not None:
            ids = list(person_ids)
            if not ids:
                return []
            sql += " AND person_id IN (" + ",".join("?" * len(ids)) + ")"
            args += ids
        # overdue/dated first (earliest due), then undated newest first
        sql += " ORDER BY (due = ''), due, source_date DESC, id DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return self.db.execute(sql, args).fetchall()

    def due_by(self, day, direction="i_owe"):
        """Open promises with a due date on or before `day` (YYYY-MM-DD): due today + overdue."""
        return self.db.execute(
            "SELECT * FROM promise WHERE status='open' AND direction=? AND due != '' AND due <= ? ORDER BY due, id",
            (direction, day)).fetchall()

    def counts(self):
        return {r["status"]: r["n"] for r in
                self.db.execute("SELECT status, COUNT(*) n FROM promise GROUP BY status")}
