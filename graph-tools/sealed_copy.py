# SPDX-License-Identifier: AGPL-3.0-only
"""Sealed items on a read-only copy of the main graph (the experimental instance; docs/CHANNELS.md).

On the main instance contour-seal deletes the items of the owner's `separate_storage` contours from the graph once
their sealed copies check out (contour_seal.py, `--delete`). An instance whose graph is the main instance's snapshot
(GRAPH_READ_ONLY_COPY=1) cannot rely on that: every reload brings them back in clear. So there the same items are
deleted from the copy, which is only ever in this Memgraph's memory: its snapshot directory is the main instance's,
mounted read-only, and it writes no write-ahead log and no snapshot (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml;
`ephemeral_problems` checks it before every pass). Every reader then gets exactly what the main instance answers: the
items are absent, from every route, tool, count and text index alike.

**The pass** (`run_pass`, contour-seal `--prune`, run by `scripts/experimental.py refresh-graph` after each reload and
before graph-tools starts, and after each seal pass):

1. its previous mark (`sealed/copy-pass.json`) is removed first, so graph-tools refuses while it runs;
2. Memgraph must be ephemeral (above), or nothing happens;
3. every key in the sealed store (`sealed/sealed.db`; all of them, whatever their state) is deleted from the copy, in
   one transaction with what it says about people and things (docs/CIRCLES.md §11): an entity a sealed item touched
   (an end of a sealed fact, or one a sealed conversation mentions) loses its summary and its name embedding, which
   the graph wrote from those facts and may restate; one that only sealed items touched is deleted. A sealed key the
   copy does not hold means the pass cannot tell what it touched, and then every entity is blanked;
4. **the check**: none of them is left, by uuid, as a fact or a conversation, no entity it blanked has a summary or
   an embedding, and none it deleted is there;
5. a mark node (`:SuslikSealedPass {id}`) goes into the copy and the same id, with a digest of the keys, into
   `copy-pass.json`.

**The gate** (`Gate.check`, in graph-tools before anything is read, on every request and tool call): the mark file is
there, the sealed store's keys are the ones it was made for, the copy holds that mark node, and **its own check**: not
one sealed key is in the copy (by uuid; the graph's uuid indexes make it one cheap query), whatever put it back. A
reload (the node is gone: Memgraph keeps nothing), an error, an unreadable store, a newer sealed key or a sealed item
back in the copy all refuse, until a pass has run again. Nothing is served in part.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time

import sealed_store as S

PASS_FILE = "copy-pass.json"
MARK = "SuslikSealedPass"
BATCH = 500
# Memgraph's own settings (SHOW CONFIG) that keep a deletion in memory: no write-ahead log, no periodic snapshot,
# none on exit. Its snapshot directory, mounted read-only, is checked by scripts/experimental.py (docker inspect).
EPHEMERAL = {"storage_wal_enabled": "false", "storage_snapshot_interval_sec": "0", "storage_snapshot_on_exit": "false"}

DELETE = {
    "edge": "UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() DELETE r RETURN count(*) AS n",
    "episode": "UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) DETACH DELETE e RETURN count(*) AS n",
}
LEFT = {
    "edge": "UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() RETURN count(r) AS n",
    "episode": "UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) RETURN count(e) AS n",
}
# Which of the keys are in the copy.
PRESENT = {
    "edge": "UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() RETURN collect(DISTINCT k) AS ks",
    "episode": "UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) RETURN collect(DISTINCT k) AS ks",
}
# The entities a sealed item touches: the two ends of a fact, the entities a conversation mentions.
TOUCHED = {
    "edge": "UNWIND $keys AS k MATCH (n:Entity)-[:RELATES_TO {uuid: k}]-() RETURN collect(DISTINCT n.uuid) AS ids",
    "episode": "UNWIND $keys AS k MATCH (:Episodic {uuid: k})-[:MENTIONS]->(n:Entity) RETURN collect(DISTINCT n.uuid) AS ids",
}
# After the delete: a touched entity with no fact and no mention left was seen only in sealed items.
DROP = ("UNWIND $ids AS u MATCH (n:Entity {uuid: u}) WHERE NOT (n)-[:RELATES_TO]-() AND NOT ()-[:MENTIONS]->(n) "
        "WITH n, n.uuid AS gone DETACH DELETE n RETURN collect(gone) AS ids")
BLANK = "UNWIND $ids AS u MATCH (n:Entity {uuid: u}) SET n.summary = '', n.name_embedding = null RETURN count(n) AS n"
BLANK_ALL = "MATCH (n:Entity) SET n.summary = '', n.name_embedding = null RETURN count(n) AS n"
NOT_BLANK = ("UNWIND $ids AS u MATCH (n:Entity {uuid: u}) WHERE n.summary <> '' OR n.name_embedding IS NOT NULL "
             "RETURN count(n) AS n")
NOT_BLANK_ALL = "MATCH (n:Entity) WHERE n.summary <> '' OR n.name_embedding IS NOT NULL RETURN count(n) AS n"
STILL_THERE = "UNWIND $ids AS u MATCH (n:Entity {uuid: u}) RETURN count(n) AS n"


class NotClean(Exception):
    """The copy may hold sealed items in clear: nothing is served."""


def active() -> bool:
    return os.environ.get("GRAPH_READ_ONLY_COPY", "") in ("1", "true", "yes")


def sealed_keys(sealed_dir: str, reader=None) -> set:
    """Every (kind, key) in the sealed store. The directory must be there (an unmounted store is not an empty one);
    no store file yet means nothing is sealed; a store that cannot be read raises."""
    if not os.path.isdir(sealed_dir):
        raise NotClean("the sealed store's directory is not there")
    try:
        return set((reader or S.Reader(sealed_dir)).rows(strict=True))
    except Exception as e:  # noqa: BLE001 - any failure to read the list is a refusal
        raise NotClean(f"the sealed store cannot be read ({type(e).__name__})") from e


def digest(keys) -> str:
    return hashlib.sha256("\n".join(sorted(f"{k}:{key}" for k, key in keys)).encode()).hexdigest()


def ephemeral_problems(driver) -> list[str]:
    """What in this Memgraph's settings would let a deletion reach a file."""
    with driver.session() as s:
        cfg = {str(r["name"]): str(r["current_value"]).strip().strip('"').lower()
               for r in (x.data() for x in s.run("SHOW CONFIG"))}
    return [f"{k} is {cfg.get(k, 'not reported')}, not {v}" for k, v in EPHEMERAL.items() if cfg.get(k) != v]


def count_left(session, keys) -> int:
    """How many of the sealed keys are in the graph, as a fact or a conversation."""
    left = 0
    for kind in ("edge", "episode"):
        ks = sorted(key for k, key in keys if k == kind)
        for i in range(0, len(ks), BATCH):
            left += int(session.run(LEFT[kind], keys=ks[i:i + BATCH]).single()["n"])
    return left


def _mark_path(sealed_dir: str) -> str:
    return os.path.join(sealed_dir, PASS_FILE)


def run_pass(sealed_dir: str, driver, *, require_ephemeral: bool = True, clock=time.time) -> dict:
    """Deletes every sealed item from the copy, checks that none is left, and marks the copy. Raises NotClean."""
    try:
        with open(_mark_path(sealed_dir), encoding="utf-8") as f:
            before = json.load(f)
    except (OSError, ValueError):
        before = None
    try:
        os.unlink(_mark_path(sealed_dir))
    except FileNotFoundError:
        pass
    if require_ephemeral:
        problems = ephemeral_problems(driver)
        if problems:
            raise NotClean("this Memgraph could write a deletion to disk: " + "; ".join(problems))
    keys = sealed_keys(sealed_dir)
    stats = {"edge": 0, "episode": 0, "blanked": 0, "dropped": 0, "unknown": 0}
    touched, dropped = set(), set()

    def batches(kind):
        ks = sorted(key for k, key in keys if k == kind)
        return [ks[i:i + BATCH] for i in range(0, len(ks), BATCH)]

    def delete(tx):
        # what an earlier pass over this same load removed is accounted for (its mark is still in the copy); any
        # other sealed key the copy lacks is unknown
        marks = [r["id"] for r in tx.run(f"MATCH (m:{MARK}) RETURN m.id AS id")]
        done = set()
        if isinstance(before, dict) and before.get("id") and marks == [before["id"]]:
            done = {tuple(x.split(":", 1)) for x in before.get("handled", []) if isinstance(x, str) and ":" in x}
        tx.run(f"MATCH (m:{MARK}) DELETE m").consume()
        for kind in ("edge", "episode"):
            for ks in batches(kind):
                here = set(tx.run(PRESENT[kind], keys=ks).single()["ks"])
                stats["unknown"] += sum(1 for k in ks if k not in here and (kind, k) not in done)
                touched.update(tx.run(TOUCHED[kind], keys=ks).single()["ids"])
        for kind in ("edge", "episode"):
            for ks in batches(kind):
                stats[kind] += int(tx.run(DELETE[kind], keys=ks).single()["n"])
        ids = sorted(touched)
        for i in range(0, len(ids), BATCH):
            dropped.update(tx.run(DROP, ids=ids[i:i + BATCH]).single()["ids"])
        stats["dropped"] = len(dropped)
        stats["blanked"] = blank(tx, sorted(touched - dropped))

    def blank(tx, ids):
        if stats["unknown"]:                         # cannot tell what a missing item touched: every entity
            return int(tx.run(BLANK_ALL).single()["n"])
        return sum(int(tx.run(BLANK, ids=ids[i:i + BATCH]).single()["n"]) for i in range(0, len(ids), BATCH))

    with driver.session() as s:
        s.execute_write(delete)                      # one transaction: committed together, or not at all
        # the check, after the commit: by uuid, none of them is left, and what they said about entities is gone
        left = count_left(s, keys)
        if left:
            raise NotClean(f"{left} sealed item(s) are still in the copy")
        kept = sorted(touched - dropped)
        if stats["unknown"]:
            loud = int(s.run(NOT_BLANK_ALL).single()["n"])
        else:
            loud = sum(int(s.run(NOT_BLANK, ids=kept[i:i + BATCH]).single()["n"]) for i in range(0, len(kept), BATCH))
        gone = sorted(dropped)
        back = sum(int(s.run(STILL_THERE, ids=gone[i:i + BATCH]).single()["n"]) for i in range(0, len(gone), BATCH))
        if loud or back:
            raise NotClean(f"{loud} entit(ies) a sealed item touched still have a summary or an embedding, "
                           f"{back} seen only in sealed items are still in the copy")
        mark = secrets.token_hex(16)
        s.run(f"CREATE (:{MARK} {{id: $id}})", id=mark).consume()
    doc = {"id": mark, "keys": digest(keys), "items": len(keys), "at": int(clock()),
           "handled": sorted(f"{k}:{key}" for k, key in keys)}
    tmp = _mark_path(sealed_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.replace(tmp, _mark_path(sealed_dir))
    return {**stats, "items": len(keys)}


class Gate:
    """graph-tools's check before it reads the copy (see the module's docstring)."""

    def __init__(self, sealed_dir: str, driver, on_new_pass=None):
        self.dir, self.driver, self.on_new_pass = sealed_dir, driver, on_new_pass
        self._seen = None
        self._reader = S.Reader(sealed_dir)

    def check(self) -> str:
        try:
            with open(_mark_path(self.dir), encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            raise NotClean("no pass has cleaned this copy since it was loaded") from e
        keys = sealed_keys(self.dir, self._reader)
        if not isinstance(doc, dict) or not doc.get("id") or doc.get("keys") != digest(keys):
            raise NotClean("items were sealed after the last pass")
        try:
            with self.driver.session() as s:
                ids = [r["id"] for r in s.run(f"MATCH (m:{MARK}) RETURN m.id AS id")]
                if ids != [doc["id"]]:
                    raise NotClean("this copy was reloaded after the last pass")
                left = count_left(s, keys)
        except NotClean:
            raise
        except Exception as e:  # noqa: BLE001 - an unreachable graph serves nothing either
            raise NotClean(f"the graph cannot be checked ({type(e).__name__})") from e
        if left:
            raise NotClean(f"{left} sealed item(s) are back in the copy")
        if self._seen != doc["id"]:
            self._seen = doc["id"]
            if self.on_new_pass is not None:
                self.on_new_pass()
        return doc["id"]
