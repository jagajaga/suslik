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

0. if nothing was sealed since the last pass, the copy still holds that pass's mark node (no reload since) and none
   of the sealed keys is in it, there is nothing to do: the pass ends there, and graph-tools keeps its caches;
1. otherwise its previous mark (`sealed/copy-pass.json`) is removed first, so graph-tools refuses while it runs;
2. Memgraph must be ephemeral (above), or nothing happens; then the text indexes nothing on a copy reads
   (UNUSED_TEXT_INDEXES) are dropped, with their files, and checked gone;
3. every key in the sealed store (`sealed/sealed.db`; all of them, whatever their state) is deleted from the copy, in
   one transaction with what it says about people and things (docs/CIRCLES.md §11): an entity a sealed item touched
   (an end of a sealed fact, or one a sealed conversation mentions) loses its summary and its name embedding, which
   the graph wrote from those facts and may restate; one that only sealed items touched is deleted. So does the
   summary of a saga holding a sealed conversation and of a community with a touched member. A sealed key the copy
   does not hold means the pass cannot tell what it touched, and then every entity, saga and community is blanked;
   embeddings are cleared before a node or fact is deleted, so no vector index keeps them;
4. **the check**: none of them is left, by uuid, as a fact or a conversation, nothing it blanked has a summary or
   an embedding, and no entity it deleted is there;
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
import re
import secrets
import time

import rawindex as R
import sealed_store as S

PASS_FILE = "copy-pass.json"
MARK = "SuslikSealedPass"
BATCH = 500
# Memgraph's own settings (SHOW CONFIG) that keep a deletion in memory: no write-ahead log, no periodic snapshot,
# none on exit. Its snapshot directory, mounted read-only, is checked by scripts/experimental.py (docker inspect).
EPHEMERAL = {"storage_wal_enabled": "false", "storage_snapshot_interval_sec": "0", "storage_snapshot_interval": "",
             "storage_snapshot_on_exit": "false"}

DELETE = {
    "edge": "UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() SET r.fact_embedding = null DELETE r "
            "RETURN count(*) AS n",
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
# (its name embedding is taken out of the vector index first: a deleted node's vector stays there for a while)
DROP = ("UNWIND $ids AS u MATCH (n:Entity {uuid: u}) WHERE NOT (n)-[:RELATES_TO]-() AND NOT ()-[:MENTIONS]->(n) "
        "WITH n, n.uuid AS gone SET n.name_embedding = null DETACH DELETE n RETURN collect(gone) AS ids")
STILL_THERE = "UNWIND $ids AS u MATCH (n:Entity {uuid: u}) RETURN count(n) AS n"
# The summaries the graph writes over many items: a saga's over its conversations, a community's over its members.
SAGAS = "UNWIND $keys AS k MATCH (s:Saga)-[:HAS_EPISODE]->(:Episodic {uuid: k}) RETURN collect(DISTINCT s.uuid) AS ids"
COMMUNITIES = ("UNWIND $ids AS u MATCH (c:Community)-[:HAS_MEMBER]->(:Entity {uuid: u}) "
               "RETURN collect(DISTINCT c.uuid) AS ids")


def blank_query(label: str, every: bool = False) -> str:
    """Blanks the summary and name embedding of the `label` nodes in $ids (`every`: of all of them)."""
    match = f"MATCH (n:{label})" if every else f"UNWIND $ids AS u MATCH (n:{label} {{uuid: u}})"
    return f"{match} SET n.summary = '', n.name_embedding = null RETURN count(n) AS n"


def loud_query(label: str, every: bool = False) -> str:
    """Counts the `label` nodes in $ids (`every`: of all) that still have a summary or a name embedding."""
    match = f"MATCH (n:{label})" if every else f"UNWIND $ids AS u MATCH (n:{label} {{uuid: u}})"
    return f"{match} WHERE n.summary <> '' OR n.name_embedding IS NOT NULL RETURN count(n) AS n"


# The text indexes nothing reads on a copy: only Graphiti's own search uses them (graphiti_memgraph/search.py, through
# graphiti-mcp and graphiti-proxy, which a copy does not run). graph-tools's recall ranks with edge_name_and_fact, kept.
# A load rebuilds every index the snapshot names; the pass drops these at once: their files hold every text of the
# copy as loaded, sealed ones included (an index keeps a deleted text in its files until it merges them).
UNUSED_TEXT_INDEXES = ("episode_content", "node_name_and_summary", "community_name")
_TEXT_INDEX = re.compile(r"_text \(name: ([^)]+)\)$")


def text_indexes(session) -> set:
    """The names of the text indexes this Memgraph has (SHOW INDEX INFO: 'label_text (name: episode_content)')."""
    out = set()
    for r in session.run("SHOW INDEX INFO"):
        m = _TEXT_INDEX.search(str(r.data().get("index type", "")))
        if m:
            out.add(m.group(1))
    return out


def drop_unused_text_indexes(driver) -> list[str]:
    """Drops UNUSED_TEXT_INDEXES where they are, and checks that none is left. Raises NotClean."""
    with driver.session() as s:
        here = sorted(text_indexes(s) & set(UNUSED_TEXT_INDEXES))
        for name in here:
            s.run(f"DROP TEXT INDEX {name}").consume()
        left = sorted(text_indexes(s) & set(UNUSED_TEXT_INDEXES))
    if left:
        raise NotClean(f"text indexes still there after the drop: {', '.join(left)}")
    return here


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


def withheld(rows) -> R.Withheld:
    """The raw-text units of the sealed store (rows: (kind, key) -> row with its sha256), per note, as the raw-text
    index and the vault's readers withhold them on a read-only copy (rawindex.Withheld)."""
    notes: dict = {}
    for (kind, key), row in rows.items():
        path, _, n = key.rpartition("#")
        if kind == "unit" and n.isdigit():
            notes.setdefault(path, set()).add((int(n), str(row.get("sha256") or "")))
    return R.Withheld({p: frozenset(u) for p, u in notes.items()}, digest(k for k in rows if k[0] == "unit"))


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


def _still_holds(before, keys, driver) -> bool:
    """The last pass's mark is for exactly these keys, the copy still holds its node (no reload since), and not one
    of the keys is in it."""
    if not isinstance(before, dict) or not before.get("id") or before.get("keys") != digest(keys):
        return False
    with driver.session() as s:
        if [r["id"] for r in s.run(f"MATCH (m:{MARK}) RETURN m.id AS id")] != [before["id"]]:
            return False
        return count_left(s, keys) == 0


def run_pass(sealed_dir: str, driver, *, require_ephemeral: bool = True, clock=time.time) -> dict:
    """Deletes every sealed item from the copy, checks that none is left, and marks the copy. Raises NotClean."""
    try:
        with open(_mark_path(sealed_dir), encoding="utf-8") as f:
            before = json.load(f)
    except (OSError, ValueError):
        before = None
    skip = False
    try:
        keys = sealed_keys(sealed_dir)
        # nothing was sealed since and the copy is the one that pass cleaned: graph-tools keeps serving, caches and all
        skip = _still_holds(before, keys, driver)
    finally:
        if not skip:
            try:
                os.unlink(_mark_path(sealed_dir))
            except FileNotFoundError:
                pass
    if skip:
        return {"skipped": before["id"], "items": len(keys)}
    if require_ephemeral:
        problems = ephemeral_problems(driver)
        if problems:
            raise NotClean("this Memgraph could write a deletion to disk: " + "; ".join(problems))
    drop_unused_text_indexes(driver)             # first: their files hold the sealed texts as loaded
    stats = {"edge": 0, "episode": 0, "blanked": 0, "dropped": 0, "unknown": 0}
    touched, dropped = set(), set()
    # what else they wrote summaries into: the sagas of sealed conversations, the communities of touched entities
    wider = {"Saga": set(), "Community": set()}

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
                if kind == "episode":
                    wider["Saga"].update(tx.run(SAGAS, keys=ks).single()["ids"])
        ids = sorted(touched)
        for i in range(0, len(ids), BATCH):
            wider["Community"].update(tx.run(COMMUNITIES, ids=ids[i:i + BATCH]).single()["ids"])
        for kind in ("edge", "episode"):
            for ks in batches(kind):
                stats[kind] += int(tx.run(DELETE[kind], keys=ks).single()["n"])
        for i in range(0, len(ids), BATCH):
            dropped.update(tx.run(DROP, ids=ids[i:i + BATCH]).single()["ids"])
        stats["dropped"] = len(dropped)
        stats["blanked"] = sum(blank(tx, label, sorted(ids)) for label, ids in to_blank().items())

    def to_blank():
        return {"Entity": touched - dropped, **wider}

    def by_batch(session, query, ids):
        return sum(int(session.run(query, ids=ids[i:i + BATCH]).single()["n"]) for i in range(0, len(ids), BATCH))

    def blank(tx, label, ids):
        if stats["unknown"]:                         # cannot tell what a missing item touched: every summary
            return int(tx.run(blank_query(label, every=True)).single()["n"])
        return by_batch(tx, blank_query(label), ids)

    with driver.session() as s:
        s.execute_write(delete)                      # one transaction: committed together, or not at all
        # the check, after the commit: by uuid, none of them is left, and what they said about entities is gone
        left = count_left(s, keys)
        if left:
            raise NotClean(f"{left} sealed item(s) are still in the copy")
        if stats["unknown"]:
            loud = sum(int(s.run(loud_query(label, every=True)).single()["n"]) for label in to_blank())
        else:
            loud = sum(by_batch(s, loud_query(label), sorted(ids)) for label, ids in to_blank().items())
        back = by_batch(s, STILL_THERE, sorted(dropped))
        if loud or back:
            raise NotClean(f"{loud} entit(ies), saga(s) or communit(ies) a sealed item touched still have a summary "
                           f"or an embedding, {back} entit(ies) seen only in sealed items are still in the copy")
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
        self._units = (None, None)

    def units(self) -> R.Withheld:
        """The raw-text units the sealed store holds, as the copy's raw-text index and its readers of the vault
        withhold them. Raises NotClean when the store cannot be read (they then serve nothing)."""
        if not os.path.isdir(self.dir):
            raise NotClean("the sealed store's directory is not there")
        try:
            rows = self._reader.rows(strict=True)
        except Exception as e:  # noqa: BLE001 - any failure to read the list is a refusal
            raise NotClean(f"the sealed store cannot be read ({type(e).__name__})") from e
        if self._units[0] is not rows:
            self._units = (rows, withheld(rows))
        return self._units[1]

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
