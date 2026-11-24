# SPDX-License-Identifier: AGPL-3.0-only
"""Re-embed the graph with the stack's embedder (voyage-4-nano, 1024 dimensions), with no lost data.

For a graph whose vectors were made by another model (OpenAI's text-embedding-3, before voyage-4-nano
became the only embedder). Graphiti keeps one vector per entity name (Entity.name_embedding) and one
per fact (RELATES_TO.fact_embedding); both are replaced. Every phase is resumable and logs progress;
the vectors live in a SQLite store (REEMBED_DIR/vectors.sqlite) until the swap.

    graph_reembed.py status       what the store and the graph hold
    graph_reembed.py export-old   the graph's current vectors -> the store (the rollback copy)
    graph_reembed.py embed        new vectors for every name and fact -> the store; the graph is untouched
                                  (run it again to catch up with what was added meanwhile)
    graph_reembed.py swap         with the graph's writers stopped: the old vectors out of the graph, the
                                  vector indexes re-created at the new size (seconds)
    graph_reembed.py fill         the new vectors from the store into the graph (resumable); facts first.
                                  Then embeds and writes whatever is still without a vector
    graph_reembed.py verify       counts, sizes, and a sample compared with the store
    graph_reembed.py rollback     swap + fill back to the exported vectors and their size

Order for a live graph: export-old, embed (hours, while the old vectors keep serving); stop the writers;
export-old and embed again (the catch-up); swap; restart graphiti-mcp and graph-tools on the new
embedder; fill (minutes: searches answer from a growing index meanwhile); verify; start the writers.

Memgraph keeps an indexed vector only in its vector index. Dropping an index that still holds vectors
writes them all back into the property store as lists of doubles (about 9 KB each at 1024 dimensions):
on a large graph that is more than its memory limit. So swap removes the vectors while the index
exists and drops it only when it is empty.

Settings: NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD (the graph), EMBEDDER_URL (default
http://embedder:8000/v1), REEMBED_DIR (default /state), REEMBED_WRITERS (parallel writers, default 4).
Texts and vectors are never logged.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sqlite3
import struct
import sys
import time
import urllib.error
import urllib.request

DIMENSIONS = 1024
MODEL = "voyage-4-nano"
EMBED_BATCH = 64
READ_CHUNK = 500
WRITE_CHUNK = 250

# What graphiti stores a vector for: the text it embeds (graphiti-core: name / fact, newlines as
# spaces), the property, its vector index (graphiti/memgraph driver.py) and how to find one by uuid.
KINDS = {
    "fact": {"match": "MATCH ()-[x:RELATES_TO]->()", "by_uuid": "MATCH ()-[x:RELATES_TO {uuid: r.u}]->()",
             "text": "fact", "prop": "fact_embedding", "index": "edge_fact_embedding",
             "on": "EDGE INDEX edge_fact_embedding ON :RELATES_TO(fact_embedding)", "capacity": 600_000},
    "entity": {"match": "MATCH (x:Entity)", "by_uuid": "MATCH (x:Entity {uuid: r.u})",
               "text": "name", "prop": "name_embedding", "index": "entity_name_embedding",
               "on": "INDEX entity_name_embedding ON :Entity(name_embedding)", "capacity": 400_000},
}
ORDER = ("fact", "entity")          # facts first: they are what searches mostly return


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} graph_reembed: {msg}", flush=True)


def embed_text(text: str | None) -> str:
    """What graphiti-core embeds for a name or a fact."""
    return (text or "").replace("\n", " ")


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def pack(vector, half: bool = False) -> bytes:
    return struct.pack(f"<{len(vector)}{'e' if half else 'f'}", *vector)


def unpack(blob: bytes, half: bool = False) -> list[float]:
    size = 2 if half else 4
    return list(struct.unpack(f"<{len(blob) // size}{'e' if half else 'f'}", blob))


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def index_ddl(kind: str, dimension: int) -> str:
    k = KINDS[kind]
    return (f'CREATE VECTOR {k["on"]} WITH CONFIG {{"dimension": {dimension}, "capacity": {k["capacity"]}, '
            f'"metric": "cos", "scalar_kind": "f16"}}')


# ── the store ──────────────────────────────────────────────────────────────────────────────────
def open_store(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS new (kind TEXT, uuid TEXT, sha TEXT, vec BLOB, PRIMARY KEY (kind, uuid))")
    db.execute("CREATE TABLE IF NOT EXISTS old (kind TEXT, uuid TEXT, dim INTEGER, vec BLOB, PRIMARY KEY (kind, uuid))")
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    return db


def stored_shas(db, kind: str) -> dict[str, str]:
    return dict(db.execute("SELECT uuid, sha FROM new WHERE kind = ?", (kind,)))


def to_embed(items: list[tuple[str, str]], have: dict[str, str]) -> list[tuple[str, str, str]]:
    """(uuid, text, sha) of the items whose text the store has no vector for (new, or changed since)."""
    out = []
    for uuid, raw in items:
        text = embed_text(raw)
        sha = text_sha(text)
        if have.get(uuid) != sha:
            out.append((uuid, text, sha))
    return out


# ── the embedder ───────────────────────────────────────────────────────────────────────────────
def embed_batch(url: str, texts: list[str], attempts: int = 8) -> list[list[float]]:
    """Document vectors (the embedder's default prompt, as graphiti-core stores them)."""
    body = json.dumps({"model": MODEL, "input": [t if t.strip() else " " for t in texts],
                       "dimensions": DIMENSIONS}).encode()
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url.rstrip("/") + "/embeddings", data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.loads(resp.read())["data"]
            vectors = [d["embedding"] for d in sorted(data, key=lambda d: d["index"])]
            if len(vectors) != len(texts) or any(len(v) != DIMENSIONS for v in vectors):
                raise ValueError("the embedder answered with the wrong number or size of vectors")
            return vectors
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            if attempt == attempts - 1:
                raise
            wait = min(60, 2 ** attempt)
            log(f"embedder: {type(e).__name__}; retrying in {wait}s")
            time.sleep(wait)
    return []


# ── the graph ──────────────────────────────────────────────────────────────────────────────────
def driver():
    from neo4j import GraphDatabase
    return GraphDatabase.driver(os.environ.get("NEO4J_URI") or "bolt://memgraph:7687",
                                auth=(os.environ.get("NEO4J_USER") or "", os.environ.get("NEO4J_PASSWORD") or ""),
                                max_connection_pool_size=8)


def query(drv, cypher: str, attempts: int = 10, **params) -> list[dict]:
    for attempt in range(attempts):
        try:
            with drv.session() as s:
                return [dict(r) for r in s.run(cypher, params)]
        except Exception as e:                      # conflicts and "Cannot get unique access" pass; others repeat
            if attempt == attempts - 1:
                raise
            time.sleep(min(30, 1 + attempt))
            if "conflict" not in str(e).lower() and "unique access" not in str(e).lower():
                log(f"graph: {type(e).__name__}: {str(e)[:160]}; retrying")
    return []


def list_items(drv, kind: str) -> list[tuple[str, str]]:
    k = KINDS[kind]
    rows = query(drv, f"{k['match']} RETURN x.uuid AS u, x.{k['text']} AS t")
    return [(r["u"], r["t"]) for r in rows if r["u"]]


def vector_indexes(drv) -> dict[str, dict]:
    rows = query(drv, "CALL vector_search.show_index_info() YIELD index_name, dimension, size "
                      "RETURN index_name, dimension, size")
    return {r["index_name"]: r for r in rows}


def counts(drv) -> dict:
    out = {}
    for kind in ORDER:
        k = KINDS[kind]
        r = query(drv, f"{k['match']} RETURN count(x) AS n, count(x.{k['prop']}) AS v")[0]
        out[kind] = {"items": r["n"], "with_vector": r["v"]}
    return out


# ── phases ─────────────────────────────────────────────────────────────────────────────────────
def phase_embed(drv, db, url: str) -> None:
    for kind in ORDER:
        todo = to_embed(list_items(drv, kind), stored_shas(db, kind))
        log(f"embed {kind}: {len(todo)} to embed")
        t0, done = time.time(), 0
        for i in range(0, len(todo), EMBED_BATCH):
            batch = todo[i:i + EMBED_BATCH]
            vectors = embed_batch(url, [t for _, t, _ in batch])
            db.executemany("INSERT OR REPLACE INTO new VALUES (?, ?, ?, ?)",
                           [(kind, u, sha, pack(v)) for (u, _, sha), v in zip(batch, vectors)])
            db.commit()
            done += len(batch)
            if done % (EMBED_BATCH * 50) < EMBED_BATCH or done == len(todo):
                rate = done / max(1e-9, time.time() - t0)
                log(f"embed {kind}: {done}/{len(todo)} ({rate:.1f}/s, {(len(todo) - done) / max(rate, 1e-9) / 60:.0f} min left)")


def phase_export_old(drv, db) -> None:
    for kind in ORDER:
        k = KINDS[kind]
        have = {u for (u,) in db.execute("SELECT uuid FROM old WHERE kind = ?", (kind,))}
        todo = [u for u, _ in list_items(drv, kind) if u not in have]
        log(f"export-old {kind}: {len(todo)} to export")
        t0 = time.time()
        for i in range(0, len(todo), READ_CHUNK):
            rows = query(drv, f"UNWIND $ids AS u WITH {{u: u}} AS r {k['by_uuid']} "
                              f"WHERE x.{k['prop']} IS NOT NULL RETURN r.u AS u, x.{k['prop']} AS v",
                         ids=todo[i:i + READ_CHUNK])
            db.executemany("INSERT OR REPLACE INTO old VALUES (?, ?, ?, ?)",
                           [(kind, r["u"], len(r["v"]), pack(r["v"], half=True)) for r in rows])
            db.commit()
            n = min(i + READ_CHUNK, len(todo))
            if n % (READ_CHUNK * 40) < READ_CHUNK or n == len(todo):
                log(f"export-old {kind}: {n}/{len(todo)} ({n / max(1e-9, time.time() - t0):.0f}/s)")


def phase_swap(drv, dimension: int) -> None:
    """Old vectors out while their index still exists, the emptied index dropped, a new one made."""
    have = vector_indexes(drv)
    for kind in ORDER:
        k = KINDS[kind]
        current = have.get(k["index"])
        if current and int(current["dimension"]) == dimension:
            log(f"swap {kind}: {k['index']} is already {dimension}")
            continue
        t0, removed = time.time(), 0
        while True:
            if current is None:
                # no index: a vector here would go to the property store; refuse rather than guess
                left = query(drv, f"{k['match']} WHERE x.{k['prop']} IS NOT NULL RETURN count(x) AS c")[0]["c"]
                if left:
                    raise SystemExit(f"swap {kind}: {left} vectors but no index {k['index']}; create it at their "
                                     "size first (or restore the backup)")
                break
            c = query(drv, f"{k['match']} WHERE x.{k['prop']} IS NOT NULL WITH x LIMIT 5000 "
                           f"REMOVE x.{k['prop']} RETURN count(x) AS c")[0]["c"]
            removed += c
            if not c:
                break
        log(f"swap {kind}: removed {removed} vectors in {time.time() - t0:.0f}s")
        if current is not None:
            query(drv, f"DROP VECTOR INDEX {k['index']}")
        query(drv, index_ddl(kind, dimension))
        log(f"swap {kind}: {k['index']} re-created at {dimension} dimensions")
    query(drv, "FREE MEMORY")


def _write_chunk(args) -> int:
    kind, ids, table, store_path = args
    k = KINDS[kind]
    db = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True, timeout=60)
    half = table == "old"
    marks = ",".join("?" * len(ids))
    rows = [{"u": u, "v": unpack(blob, half)} for u, blob in
            db.execute(f"SELECT uuid, vec FROM {table} WHERE kind = ? AND uuid IN ({marks})", (kind, *ids))]
    db.close()
    if rows:
        drv = _worker_driver()
        query(drv, f"UNWIND $rows AS r {k['by_uuid']} WHERE x.{k['prop']} IS NULL SET x.{k['prop']} = r.v", rows=rows)
    return len(rows)


_DRV = None


def _worker_driver():
    global _DRV
    if _DRV is None:
        _DRV = driver()
    return _DRV


def phase_fill(drv, db, store_path: str, table: str, url: str | None) -> None:
    from multiprocessing import Pool
    writers = int(os.environ.get("REEMBED_WRITERS") or "4")
    for kind in ORDER:
        k = KINDS[kind]
        missing = [r["u"] for r in query(drv, f"{k['match']} WHERE x.{k['prop']} IS NULL AND x.uuid IS NOT NULL "
                                              f"RETURN x.uuid AS u")]
        if table == "new" and url:
            # what the store lacks or has for an older text: embed it now (writers are stopped, so few)
            wanted = set(missing)
            items = [(u, t) for u, t in list_items(drv, kind) if u in wanted]
            todo = to_embed(items, stored_shas(db, kind))
            for i in range(0, len(todo), EMBED_BATCH):
                batch = todo[i:i + EMBED_BATCH]
                vectors = embed_batch(url, [t for _, t, _ in batch])
                db.executemany("INSERT OR REPLACE INTO new VALUES (?, ?, ?, ?)",
                               [(kind, u, sha, pack(v)) for (u, _, sha), v in zip(batch, vectors)])
                db.commit()
            if todo:
                log(f"fill {kind}: embedded {len(todo)} the store did not have")
        log(f"fill {kind}: {len(missing)} without a vector")
        chunks = [(kind, missing[i:i + WRITE_CHUNK], table, store_path) for i in range(0, len(missing), WRITE_CHUNK)]
        t0, done, last = time.time(), 0, 0.0
        with Pool(writers) as pool:
            for n in pool.imap_unordered(_write_chunk, chunks):
                done += n
                if time.time() - last > 30:
                    last = time.time()
                    log(f"fill {kind}: {done}/{len(missing)} ({done / max(1e-9, last - t0):.0f}/s)")
        log(f"fill {kind}: wrote {done} in {time.time() - t0:.0f}s")


def phase_verify(drv, db, table: str = "new", sample: int = 300) -> bool:
    ok = True
    c, idx = counts(drv), vector_indexes(drv)
    want = DIMENSIONS if table == "new" else None
    for kind in ORDER:
        k = KINDS[kind]
        info = idx.get(k["index"]) or {}
        log(f"verify {kind}: {c[kind]['with_vector']}/{c[kind]['items']} with a vector; index "
            f"{k['index']} dimension {info.get('dimension')} size {info.get('size')}")
        missing = c[kind]["items"] - c[kind]["with_vector"]
        if missing and table == "new":
            ok = False
        elif missing:       # rollback: what was added after the swap never had an old vector
            log(f"verify {kind}: {missing} added after the swap have no old vector (re-embed them with the old model)")
        if want and int(info.get("dimension") or 0) != want:
            ok = False
        uuids = [u for (u,) in db.execute(f"SELECT uuid FROM {table} WHERE kind = ?", (kind,))]
        pick = random.sample(uuids, min(sample, len(uuids)))
        rows = query(drv, f"UNWIND $ids AS u WITH {{u: u}} AS r {k['by_uuid']} RETURN r.u AS u, x.{k['prop']} AS v",
                     ids=pick)
        stored = dict(db.execute(f"SELECT uuid, vec FROM {table} WHERE kind = ? AND uuid IN ({','.join('?' * len(pick))})",
                                 (kind, *pick))) if pick else {}
        bad = [r["u"] for r in rows if not r["v"] or len(r["v"]) != len(unpack(stored[r["u"]], table == "old"))
               or cosine(r["v"], unpack(stored[r["u"]], table == "old")) < 0.999]
        log(f"verify {kind}: {len(rows) - len(bad)}/{len(rows)} sampled vectors match the store")
        ok = ok and not bad
    log("verify: " + ("OK" if ok else "FAILED"))
    return ok


def phase_status(drv, db) -> None:
    for kind in ORDER:
        n_new = db.execute("SELECT count(*) FROM new WHERE kind = ?", (kind,)).fetchone()[0]
        n_old = db.execute("SELECT count(*) FROM old WHERE kind = ?", (kind,)).fetchone()[0]
        log(f"store {kind}: {n_new} new vectors, {n_old} old")
    log(f"graph: {json.dumps(counts(drv))}")
    log(f"indexes: {json.dumps({n: {'dimension': i['dimension'], 'size': i['size']} for n, i in vector_indexes(drv).items()})}")


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("status", "export-old", "embed", "swap", "fill", "verify", "rollback"):
        print(__doc__, file=sys.stderr)
        return 2
    store_path = os.path.join(os.environ.get("REEMBED_DIR") or "/state", "vectors.sqlite")
    url = os.environ.get("EMBEDDER_URL") or "http://embedder:8000/v1"
    drv, db = driver(), open_store(store_path)
    cmd = argv[0]
    if cmd == "status":
        phase_status(drv, db)
    elif cmd == "export-old":
        phase_export_old(drv, db)
    elif cmd == "embed":
        phase_embed(drv, db, url)
    elif cmd == "swap":
        phase_swap(drv, DIMENSIONS)
    elif cmd == "fill":
        phase_fill(drv, db, store_path, "new", url)
        return 0 if phase_verify(drv, db) else 1
    elif cmd == "verify":
        return 0 if phase_verify(drv, db) else 1
    elif cmd == "rollback":
        dims = {d for (d,) in db.execute("SELECT DISTINCT dim FROM old")}
        if len(dims) != 1:
            log(f"rollback: the exported vectors have sizes {sorted(dims)}; expected one")
            return 1
        phase_swap(drv, dims.pop())
        phase_fill(drv, db, store_path, "old", None)
        return 0 if phase_verify(drv, db, table="old") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
