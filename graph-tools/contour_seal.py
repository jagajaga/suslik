# SPDX-License-Identifier: AGPL-3.0-only
"""contour-seal: moves items of the owner's `separate_storage` contours out of the main graph (docs/CIRCLES.md §11,
§18 step 6). A run-on-demand job, like contour-label: Bolt on `graph`, the keyring through its own socket, with a
**wrap-only** grant, so it can seal and check what it sealed but never read anything back.

One pass:

1. **Select.** From `labels/labels.db` and the owner's definitions: every fact, conversation or raw-text unit of the
   vault whose contours (its own labels down to the low floor 0.2, its source's floor, the owner's own labels, and for
   a fact its conversations') include a separate contour. Strictest wins: an unsure label to a separate contour counts.
   An item with no label at all is not selected (W1: labelling comes first).
2. **Copy.** Its text, embedding and the rest of its properties, as one JSON document, sealed by the keyring under
   every separate contour it carries. A unit (`path#unit` in labels.db) is read from the vault (VAULT_DIR, read-only)
   and cut as graph-tools/rawindex.py cuts it; its document is its text, note, number and day, and its key in the store
   the note and the hash of its text, so a later unit with its number never takes its place. Items already sealed with
   the same text and contours are skipped, so a pass resumes where the last stopped; one whose text changed since it
   was labelled waits for the labeller. A sealed unit is dropped only when its text is nowhere in the vault, or sealed
   again in the note it moved to, and every unit of its note is labelled (`_stale`).
3. **Check.** The keyring confirms each envelope holds exactly what was sent (by hash, without returning it). A count
   that does not match stops the pass before anything is deleted.
4. **Delete** (only with --delete, and never on an instance whose graph is a read-only copy: GRAPH_READ_ONLY_COPY=1,
   the experimental instance): the checked facts and conversations are deleted from the main graph. Units are never
   deleted: the vault is not changed (docs/CIRCLES.md D14). Until this step, `--undo` drops the sealed copies and
   nothing else changed. On a read-only copy every pass ends instead with sealed_copy.run_pass,
   which deletes every sealed item from the copy, in that Memgraph's memory only, and blanks or deletes the entities
   they touched (sealed_copy.py); `--prune` runs that alone (scripts/experimental.py refresh-graph, after each reload).

`--rewrap` (after `krcli rotate`): every envelope re-wrapped to its contours' current keys; then `krcli retire`. Every
pass also re-wraps the envelopes still under a generation that is not its contour's current one: after the keyring
re-locked every key for a new recovery code, the next pass moves the whole store to the new generations (and new data
keys), and the keyring retires the old ones once this status no longer lists them.

Writes `sealed/sealed.db` (renamed into place) and `sealed/status.json`: counts, and the key generations still in use,
which `krcli retire` reads. Never a text in a log.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

import contours as C
import rawindex as R
import sealed_copy as SC
import sealed_store as S

BATCH = 200

EDGE_Q = ("UNWIND $keys AS k MATCH (a:Entity)-[r:RELATES_TO {uuid: k}]->(b:Entity) RETURN r.uuid AS key, "
          "r.fact AS text, r.fact_embedding AS embedding, r.name AS name, r.group_id AS g, r.episodes AS episodes, "
          "toString(r.valid_at) AS valid_at, toString(r.invalid_at) AS invalid_at, toString(r.created_at) AS created_at, "
          "a.uuid AS src, b.uuid AS dst")
EPISODE_Q = ("UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) RETURN e.uuid AS key, e.content AS text, e.name AS name, "
             "e.group_id AS g, e.source_description AS source_description, e.source AS source, "
             "toString(e.valid_at) AS valid_at, toString(e.created_at) AS created_at")
DELETE_EDGE = "UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() DELETE r RETURN count(*) AS n"
DELETE_EPISODE = "UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) DETACH DELETE e RETURN count(*) AS n"


class SealError(Exception):
    pass


def log(msg: str) -> None:
    print(f"contour-seal: {msg}", file=sys.stderr, flush=True)


def separate_of(rows: dict, defs: C.Defs) -> dict:
    """{(kind, key): frozenset of separate contours} for every labelled item that carries any. rows: (kind, key) -> Row."""
    sep = {c.id for c in defs.live() if c.separate_storage}
    if not sep:
        return {}
    own = {k: C.own(r, defs).contours for k, r in rows.items()}
    out = {}
    for (kind, key), row in rows.items():
        cs = set(own[(kind, key)])
        if kind == "edge":
            for u in row.episodes:
                cs |= own.get(("episode", u), frozenset())
        hit = frozenset(cs & sep)
        if hit:
            out[(kind, key)] = hit
    return out


def plaintext(kind: str, rec: dict) -> bytes:
    doc = {k: v for k, v in rec.items() if v is not None}
    doc["kind"] = kind
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Graph:
    def __init__(self, driver=None):
        if driver is None:
            from neo4j import GraphDatabase
            driver = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://memgraph:7687"),
                                          auth=(os.environ.get("NEO4J_USER", ""), os.environ.get("NEO4J_PASSWORD", "")))
        self.driver = driver

    def fetch(self, kind: str, keys: list) -> dict:
        out = {}
        q = EDGE_Q if kind == "edge" else EPISODE_Q
        with self.driver.session() as s:
            for i in range(0, len(keys), BATCH):
                for r in s.run(q, keys=keys[i:i + BATCH]):
                    rec = dict(r)
                    if rec.get("embedding") is not None:
                        rec["embedding"] = [float(x) for x in rec["embedding"]]
                    out[rec["key"]] = rec
        return out

    def delete(self, kind: str, keys: list) -> int:
        n = 0
        q = DELETE_EDGE if kind == "edge" else DELETE_EPISODE
        with self.driver.session() as s:
            for i in range(0, len(keys), BATCH):
                n += int(s.run(q, keys=keys[i:i + BATCH]).single()["n"])
        return n


def read_only_copy() -> bool:
    return os.environ.get("GRAPH_READ_ONLY_COPY", "") in ("1", "true", "yes")


def note_units(vault: str | None, path: str):
    """A vault note's units as rawindex.py cuts it; None when there is no vault, or the note is not in it."""
    if not vault or not os.path.isdir(vault):
        return None
    full = os.path.join(vault, path)
    if os.path.relpath(os.path.realpath(full), os.path.realpath(vault)).startswith(".."):
        return None                             # a key that names a note outside the vault names none
    try:
        return R.note_units(path, R.read_note(full))
    except OSError:
        return None


def fetch_units(vault: str | None, keys: list) -> dict:
    """{key: record} of the raw-text units that are in the vault now (label keys, "path#unit": the note cut as
    rawindex.py cuts it). A note that is not there, or has fewer units, has none to give."""
    out: dict = {}
    notes: dict = {}
    for key in keys:
        path = key.rpartition("#")[0]
        if path not in notes:
            notes[path] = {f"{path}#{u.n}": u for u in note_units(vault, path) or ()}
        u = notes[path].get(key)
        if u is not None:
            out[key] = unit_record(path, u)
    return out


def unit_record(path: str, u) -> dict:
    return {"key": f"{path}#{u.n}", "text": u.body, "path": path, "unit": u.n, "day": u.day or None,
            "text_sha": R.text_sha(u.text)}


def find_texts(vault: str, shas: set) -> dict | None:
    """{hash of a unit's text: its records, one per note} of `shas` in the vault; None when a note cannot be read. A
    link that leads to no note of the vault is none (nothing serves what it names)."""
    out: dict = {}
    for path in R.own_files(vault):
        units = note_units(vault, path)
        if units is None:
            return None
        here = {R.text_sha(u.text): u for u in units}
        for sha in shas & set(here):
            u = here[sha]
            out.setdefault(sha, []).append(unit_record(path, u))
    return out


class Sealer:
    def __init__(self, circles_dir: str, graph, keyring, clock=time.time, vault: str | None = None):
        self.dir = circles_dir
        self.graph, self.kr, self.clock = graph, keyring, clock
        self.vault = vault if vault is not None else os.environ.get("VAULT_DIR", "/vault")

    def _labels(self) -> dict:
        con = C.open_snapshot(os.path.join(self.dir, "labels", "labels.db"))
        if con is None:
            return {}
        try:
            return {(r["kind"], r["key"]): C.row_from(r) for r in con.execute("SELECT * FROM label")}
        finally:
            con.close()

    def run(self, delete: bool = False, undo: bool = False, rewrap: bool = False) -> dict:
        if delete and read_only_copy():
            raise SealError("this instance's graph is a read-only copy: nothing is deleted from it")
        defs = C.load_defs(os.path.join(self.dir, "defs", "defs.json"))
        store = S.Writer(os.path.join(self.dir, "sealed"))
        try:
            stats = self._pass(store, defs, delete, undo, rewrap)
            store.publish()
        except BaseException:
            store.abandon()
            raise
        self._status(stats)
        if read_only_copy():
            stats["pruned"] = SC.run_pass(os.path.join(self.dir, "sealed"), self.graph.driver)["items"]
        return stats

    def _pass(self, store, defs, delete, undo, rewrap) -> dict:
        have = store.rows()
        stats = {"selected": 0, "sealed": 0, "checked": 0, "kept": 0, "deleted": 0, "undone": 0, "rewrapped": 0,
                 "gone": 0, "released": 0}
        if undo:
            for (kind, key), r in have.items():
                if r["state"] == "sealed":
                    store.drop(kind, key)
                    stats["undone"] += 1
            return stats
        if rewrap:
            self._rewrap(store, have, stats)
            return stats
        rows = self._labels()
        want = separate_of(rows, defs)
        stats["selected"] = len(want)
        fresh, stale = [], []
        for kind in ("edge", "episode", "unit"):
            keys = sorted(k for (kd, k) in want if kd == kind)
            texts = fetch_units(self.vault, keys) if kind == "unit" else self.graph.fetch(kind, keys)
            contours = {key: want[(kind, key)] for key in keys}
            if kind == "unit":
                stats["gone"] += len(keys) - len(texts)
                texts, contours = self._by_text(texts, contours, rows)
                stale = self._stale(have, texts, contours, rows, defs)
                keys = sorted(texts)
            for key in keys:
                rec = texts.get(key)
                prior = have.get((kind, key))
                if rec is None:
                    if prior is None:
                        stats["gone"] += 1      # labelled, but no longer in the graph: nothing to seal
                    continue
                sha = rec["text_sha"] if kind == "unit" else C.sha256(rec.get("text") or "")
                cs = sorted(contours[key])
                if prior is not None and prior["sha256"] == sha and prior["contours"] == cs:
                    stats["kept"] += 1
                    continue
                if kind != "unit" and sha != rows[(kind, key)].sha256:
                    continue                    # the text changed since it was labelled: wait for the labeller
                plain = plaintext(kind, rec)
                env = self.kr.seal(S.ref(kind, key), cs, plain)
                psha = hashlib.sha256(plain).hexdigest()
                store.put(kind, key, sha, psha, cs, gens_of(env), env, "sealed", int(self.clock()))
                fresh.append((kind, key, env, psha))
                stats["sealed"] += 1
        for key in stale:
            store.drop("unit", key)
        stats["released"] = len(stale)
        # check everything just sealed, by hash only
        for i in range(0, len(fresh), BATCH):
            part = fresh[i:i + BATCH]
            ok = self.kr.check([(S.ref(k, key), env, psha) for k, key, env, psha in part])
            stats["checked"] += sum(1 for k, key, _, _ in part if ok.get(S.ref(k, key)))
        if stats["checked"] != stats["sealed"]:
            raise SealError(f"only {stats['checked']} of {stats['sealed']} sealed items check out: nothing is deleted")
        # what a rotation or a re-lock left under an old key generation, so the keyring can retire it
        self._rewrap_stale(store, stats)
        if delete:
            now = store.rows()
            for kind in ("edge", "episode"):
                # "deleted" too: a graph restored from an older backup has them in clear again
                keys = sorted(key for (k, key), r in now.items() if k == kind and r["state"] in ("sealed", "deleted"))
                if not keys:
                    continue
                present = set(self.graph.fetch(kind, keys))
                n = self.graph.delete(kind, sorted(present))
                if n != len(present):
                    raise SealError(f"{kind}: deleted {n} of {len(present)}")
                for key in keys:
                    store.set_state(kind, key, "deleted")
                stats["deleted"] += n
        return stats

    @staticmethod
    def _by_text(texts: dict, contours: dict, rows: dict) -> tuple:
        """The units to seal, by their key in the store (`path#<hash of the text>`): the record of each, and the
        contours of every unit of the note with that text. One whose text changed since it was labelled is left out:
        it waits for the labeller."""
        out, cs = {}, {}
        for key, rec in sorted(texts.items()):
            if C.sha256(rec["text"]) == rows[("unit", key)].sha256:
                to = f"{rec['path']}#{rec['text_sha']}"
                out.setdefault(to, rec)
                cs[to] = cs.get(to, frozenset()) | contours[key]
        return out, cs

    def _stale(self, have: dict, texts: dict, contours: dict, rows: dict, defs) -> list:
        """The sealed units to drop: their text is not in their note any more, and the labeller has labelled every unit
        the note holds now (until then a read-only copy withholds the whole note, rawindex.Withheld). Where the text is
        in another note now, it is sealed there first, under the same contours (added to `texts` and `contours`): a
        locked text stays locked wherever it goes; if those contours are not separate any more, the labeller must have
        labelled it there. Of a note that is gone or empty (it may be being written), only such a moved text is
        dropped. Nothing is while it cannot be told (no vault, a note that cannot be read)."""
        if not self.vault or not os.path.isdir(self.vault):
            return []
        away, notes = {}, {}
        for (kind, key), r in sorted(have.items()):
            if kind != "unit" or r["state"] != "sealed" or key in texts:
                continue
            path = key.rpartition("#")[0]
            if path not in notes:
                notes[path] = note_units(self.vault, path) or None
            units = notes[path]
            if units is not None:
                if any(R.text_sha(u.text) == r["sha256"] for u in units):
                    continue
                labels = [(rows.get(("unit", f"{path}#{u.n}")), u) for u in units]
                if not all(row is not None and row.sha256 == C.sha256(u.body) for row, u in labels):
                    continue
            away[key] = r
        found = find_texts(self.vault, {r["sha256"] for r in away.values()}) if away else {}
        if found is None:
            return []
        separate = {c.id for c in defs.live() if c.separate_storage}
        out = []
        for key, r in away.items():
            places = found.get(r["sha256"], [])
            cs = frozenset(filter(None, (defs.resolve(c) for c in r["contours"]))) & separate
            if not places and notes[key.rpartition("#")[0]] is None:
                continue                        # the note is gone, or not readable now: it may come back
            if any(f"{rec['path']}#{rec['text_sha']}" == key for rec in places):
                continue                        # its note could not be read a moment ago: it is still there
            if not cs and not all((row := rows.get(("unit", rec["key"]))) is not None
                                  and row.sha256 == C.sha256(rec["text"]) for rec in places):
                continue                        # nothing to seal it under, and nobody has judged it where it is now
            for rec in places if cs else ():
                to = f"{rec['path']}#{rec['text_sha']}"
                texts.setdefault(to, rec)
                contours[to] = contours.get(to, frozenset()) | cs
            out.append(key)
        return out

    def _rewrap(self, store, rows: dict, stats: dict) -> None:
        """Every envelope of `rows` re-wrapped to its contours' current keys (keyring rewrap: a new data key too)."""
        items = [(S.ref(k, key), r["envelope"]) for (k, key), r in rows.items()]
        named = {S.ref(k, key): (k, key) for (k, key) in rows}
        done = 0
        for i in range(0, len(items), BATCH):
            got = self.kr.rewrap(items[i:i + BATCH])
            for refx, env in got.items():
                kind, key = named[refx]
                r = rows[(kind, key)]
                store.put(kind, key, r["sha256"], r["psha"], r["contours"], gens_of(env), env, r["state"], int(self.clock()))
                done += 1
        stats["rewrapped"] += done
        if done != len(items):
            raise SealError(f"only {done} of {len(items)} envelopes were re-wrapped")

    def _rewrap_stale(self, store, stats: dict) -> None:
        """The envelopes still under a generation that is no longer its contour's current one (after `krcli rotate`, or
        the re-lock that follows a change of the recovery code), re-wrapped, so the keyring can retire it."""
        current = {k["contour"]: k["gen"] for k in (self.kr.status().get("keys") or []) if k.get("current")}
        rows = {ck: r for ck, r in store.rows().items()
                if any(c in current and current[c] != g for c, g in gens_of(r["envelope"]).items())}
        if rows:
            self._rewrap(store, rows, stats)

    def _status(self, stats: dict) -> None:
        rows = S.Reader(os.path.join(self.dir, "sealed")).rows()
        gens: dict = {}
        for r in rows.values():
            for c, g in gens_of(r["envelope"]).items():
                gens.setdefault(c, set()).add(g)
        status = {"updated": int(self.clock()), "run": stats, "items": len(rows),
                  "deleted": sum(1 for r in rows.values() if r["state"] == "deleted"),
                  "generations": {c: sorted(g) for c, g in sorted(gens.items())},
                  "read_only_copy": read_only_copy()}
        path = os.path.join(self.dir, "sealed", "status.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(status, f)
        os.replace(path + ".tmp", path)


def gens_of(envelope: bytes) -> dict:
    """{contour: generation} of an envelope's layers (its header is in clear; no key is needed)."""
    try:
        d = json.loads(envelope)
        return {str(c): int(g) for c, g in d.get("layers") or []}
    except (ValueError, TypeError):
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="contour-seal")
    ap.add_argument("--delete", action="store_true", help="also delete the checked items from the main graph")
    ap.add_argument("--undo", action="store_true", help="drop sealed copies not yet deleted from the graph")
    ap.add_argument("--rewrap", action="store_true", help="re-wrap every envelope to the current keys")
    ap.add_argument("--prune", action="store_true",
                    help="on a read-only copy only: delete every sealed item from it (in memory) and mark it clean")
    a = ap.parse_args(argv)
    circles = os.environ.get("CIRCLES_DIR", "/circles")
    if a.prune:
        if not read_only_copy():
            log("--prune is for a read-only copy only; the main graph's items are deleted by --delete")
            return 2
        try:
            got = SC.run_pass(os.path.join(circles, "sealed"), Graph().driver)
        except Exception as e:  # noqa: BLE001 - any failure leaves the copy unmarked: graph-tools serves nothing
            log(f"prune failed: {type(e).__name__}: {e}")
            return 1
        if "skipped" in got:
            log(f"the copy is as the last pass left it ({got['items']} sealed items, none new): nothing to do")
            return 0
        log(f"pruned the copy: {got['items']} sealed items, {got['edge']} facts and {got['episode']} conversations "
            f"deleted; {got['blanked']} summaries blanked, {got['dropped']} entities deleted"
            + (f"; {got['unknown']} sealed items not in the copy, so every summary was blanked" if got["unknown"] else ""))
        return 0
    import keyring_client as KC
    kr = KC.Client()
    if not kr.available:
        log("no keyring socket: nothing to do")
        return 0
    try:
        stats = Sealer(circles, Graph(), kr).run(delete=a.delete, undo=a.undo, rewrap=a.rewrap)
    except (SealError, KC.Unavailable, SC.NotClean) as e:
        log(str(e))
        return 1
    log(" ".join(f"{k} {v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
