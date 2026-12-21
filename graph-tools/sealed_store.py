# SPDX-License-Identifier: AGPL-3.0-only
"""The sealed store: items of the owner's `separate_storage` contours, encrypted (docs/CIRCLES.md §11, §18 step 6).

`DATA_DIR/circles/sealed/sealed.db` has one writer, the contour-seal job (contour_seal.py), which builds a new copy and
renames it into place, so readers (graph-tools) open it immutable and reopen it when its inode changes. Each row is one
item (a fact, a conversation, or a raw-text unit of the vault, `path#<hash of its text>`: its number changes when its
note grows, and a later unit must not take its row) whose effective contours include a separate one: its keys and the hash of its text in clear (as `labels/labels.db` already has them), and its content, embedding
included, only as the keyring's envelope (keyring/krstore.py), wrapped by the key of every separate contour it carries.
Nothing here holds a key.

    state  sealed    copied and checked; still in the main graph (or, on an instance whose graph is a read-only copy,
                     deleted from that copy in memory by every pass of sealed_copy.py, never from its files). A unit
                     stays in this state: the vault is not changed (docs/CIRCLES.md D14); on a read-only copy
                     graph-tools neither indexes nor serves it (sealed_copy.withheld)
           deleted   also deleted from the main graph (the step that is not reversible)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS item (kind TEXT NOT NULL, key TEXT NOT NULL, sha256 TEXT NOT NULL, psha TEXT NOT NULL,
  contours TEXT NOT NULL, gens TEXT NOT NULL, envelope BLOB NOT NULL, state TEXT NOT NULL, at INTEGER NOT NULL,
  PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def ref(kind: str, key: str) -> str:
    """The keyring's name for an item. A raw-text unit's key is its note's path, which can name a person and can be
    longer than the keyring takes: its hash stands for it."""
    if kind == "unit":
        return "unit:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"{kind}:{key}"


def path_of(directory: str) -> str:
    return os.path.join(directory, "sealed.db")


class Writer:
    """A working copy of the store; publish() renames it into place."""

    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.work = os.path.join(directory, ".work.db")
        if os.path.exists(self.work):
            os.unlink(self.work)
        if os.path.exists(path_of(directory)):
            shutil.copyfile(path_of(directory), self.work)
        self.db = sqlite3.connect(self.work)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)

    def rows(self) -> dict:
        return {(k, key): {"sha256": s, "psha": p, "contours": json.loads(c), "gens": json.loads(g), "envelope": bytes(e),
                           "state": st}
                for k, key, s, p, c, g, e, st in self.db.execute(
                    "SELECT kind, key, sha256, psha, contours, gens, envelope, state FROM item")}

    def put(self, kind, key, sha256, psha, contours, gens, envelope: bytes, state: str, at: int):
        self.db.execute("INSERT OR REPLACE INTO item VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (kind, key, sha256, psha, json.dumps(sorted(contours)), json.dumps(gens), envelope, state, at))

    def set_state(self, kind, key, state):
        self.db.execute("UPDATE item SET state = ? WHERE kind = ? AND key = ?", (state, kind, key))

    def drop(self, kind, key):
        self.db.execute("DELETE FROM item WHERE kind = ? AND key = ?", (kind, key))

    def publish(self):
        self.db.commit()
        self.db.execute("VACUUM")
        self.db.close()
        os.chmod(self.work, 0o640)
        os.replace(self.work, path_of(self.dir))

    def abandon(self):
        self.db.close()
        if os.path.exists(self.work):
            os.unlink(self.work)


class Reader:
    """The published store, read-only and immutable, reread when it is replaced."""

    def __init__(self, directory: str):
        self.dir = directory
        self._key, self._rows = None, {}
        self._lock = threading.Lock()

    def rows(self, strict: bool = False) -> dict:
        """strict (sealed_copy.py): only a store that is not there yet reads as empty; any other failure raises."""
        path = path_of(self.dir) if self.dir else ""
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return {}
        except OSError:
            if strict:
                raise
            return {}
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
        with self._lock:
            if key != self._key:
                con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
                con.execute("PRAGMA trusted_schema=OFF")
                try:
                    self._rows = {(k, key_): {"contours": json.loads(c), "envelope": bytes(e), "state": s, "sha256": h}
                                  for k, key_, c, e, s, h in con.execute(
                                      "SELECT kind, key, contours, envelope, state, sha256 FROM item")}
                finally:
                    con.close()
                self._key = key
            return self._rows

    def masked(self) -> set:
        """Every (kind, key) that is sealed: graph-tools never serves these from the main graph in clear."""
        return set(self.rows())

    def prefixes(self, n: int = 12) -> set:
        """The citation prefixes (graph-tools/engine.py _cite) of sealed facts."""
        return {key[:n] for (kind, key) in self.rows() if kind == "edge"}
