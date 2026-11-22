#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Bulk-load an export_neo4j.py export into an EMPTY Memgraph, then build Graphiti's indexes.

    load_memgraph.py EXPORT_DIR [--uri bolt://memgraph:7687] [--limit N] [--vectors first|last|none]
                                [--no-text] [--batch 200] [--workers 6] [--keep-analytical] [--only entities,...] [--snapshot] [--finish] [--delta]

Steps (each timed and printed; the summary goes to EXPORT_DIR/load-<time>.json):
  1. refuse unless the database is empty; STORAGE MODE IN_MEMORY_ANALYTICAL (no MVCC deltas: the
     bulk load needs a fraction of the memory and time; nothing else may use the DB meanwhile);
  2. uuid indexes on :Entity and :Episodic (the edge load looks endpoints up by uuid);
  3. --vectors first: the two HNSW indexes before the data, so vectors go straight into the f16
     index instead of first sitting in the graph as 1536-double lists (~15 KB each);
  4. nodes, then RELATES_TO and MENTIONS, in UNWIND batches;
  5. the remaining range indexes, the Tantivy text indexes and (--vectors last) the HNSW indexes,
     exactly as graphiti_memgraph.driver.ddl() defines them;
  6. back to IN_MEMORY_TRANSACTIONAL, then counts per label, per type and per namespace compared
     with the export. Exit status 1 on any mismatch.
Run it in the mybot/graphiti-memgraph image (/app/mcp/.venv/bin/python), which has the adapter whose
index definitions it uses (graphiti/memgraph/graphiti_memgraph/driver.py).
"""
from __future__ import annotations

import array
import base64
import collections
import datetime as dt
import json
import multiprocessing
import os
import re
import sys
import time

from neo4j import GraphDatabase

FILES = [("entities", "Entity"), ("episodes", "Episodic"), ("relates_to", "RELATES_TO"), ("mentions", "MENTIONS")]
ENDPOINTS = {"RELATES_TO": ("Entity", "Entity"), "MENTIONS": ("Episodic", "Entity")}
_NANOS = re.compile(r"(\.\d{6})\d+")


def decode(v):
    if isinstance(v, dict):
        if "$f32" in v:
            return array.array("f", base64.b64decode(v["$f32"])).tolist()
        if "$dt" in v:
            s = _NANOS.sub(r"\1", v["$dt"]).replace("Z", "+00:00")
            s = re.sub(r"\[[^\]]*\]$", "", s)          # named zones: the offset is kept, the name dropped
            return dt.datetime.fromisoformat(s)
        if "$date" in v:
            return dt.date.fromisoformat(v["$date"])
    if isinstance(v, list):
        return [decode(x) for x in v]
    return v


def rows(path: str, limit: int | None, part: int = 0, parts: int = 1):
    """Decoded rows of a JSONL file; only lines i with i % parts == part (decode only those)."""
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f):
            if limit is not None and i >= limit:
                return
            if i % parts == part:
                yield {k: decode(v) for k, v in json.loads(line).items()}


def batched(it, n):
    buf = []
    for x in it:
        buf.append(x)
        if len(buf) == n:
            yield buf
            buf = []
    if buf:
        yield buf


def index_ddl(vectors: bool, text: bool) -> list[tuple[str, str]]:
    from graphiti_memgraph.driver import ddl   # the image's adapter: the same indexes Graphiti expects
    return ddl(include_vector=vectors, include_text=text)


def load_part(job) -> tuple[collections.Counter, int, list]:
    """One worker: every `workers`-th line of a file, starting at `k`, in UNWIND batches."""
    uri, auth, path, label, k, workers, limit, batch, vectors = job
    counter: collections.Counter = collections.Counter()
    made, warnings = 0, []
    # MERGE on uuid, not CREATE: analytical mode has no rollback, so a batch retried after an error
    # could otherwise apply twice (a scratch load once came out with 25 extra facts in one namespace).
    # Rows without a uuid (stub nodes some tools left behind) are created as they are.
    if label in ENDPOINTS:
        a, b = ENDPOINTS[label]
        q = (f"UNWIND $rows AS r MATCH (a:{a} {{uuid: r.a}}) MATCH (b:{b} {{uuid: r.b}}) "
             f"MERGE (a)-[e:{label} {{uuid: r.p.uuid}}]->(b) SET e = r.p")
    else:
        q = (f"UNWIND $rows AS p WITH p WHERE p.uuid IS NOT NULL MERGE (n:{label} {{uuid: p.uuid}}) SET n = p "
             f"UNION ALL UNWIND $rows AS p WITH p WHERE p.uuid IS NULL CREATE (n:{label}) SET n = p")
    mine = rows(path, limit, k, workers)
    drv = GraphDatabase.driver(uri, auth=auth)
    with drv.session() as s:
        for chunk in batched(mine, batch):
            for p in chunk:
                if vectors == "none":
                    p.pop("name_embedding", None)
                    p.pop("fact_embedding", None)
                counter[p.get("group_id")] += 1
            payload = [{"a": p.pop("_a"), "b": p.pop("_b"), "p": p} for p in chunk] if label in ENDPOINTS else chunk
            for attempt in range(5):
                try:
                    c = s.run(q, rows=payload).consume().counters
                    break
                except Exception as e:  # noqa: BLE001  (transient conflicts between workers)
                    print(f"{label}: worker {k} batch retry {attempt + 1}: {str(e)[:200]}", flush=True)
                    if attempt == 4:
                        raise
                    warnings.append(str(e)[:120])
                    time.sleep(1 + attempt)
            made += len(chunk)       # MERGE re-runs create nothing; the per-namespace verify is the check
            if k == 0 and sum(counter.values()) % (batch * 40) == 0:
                print(f"{label}: worker 0 at {sum(counter.values())} rows", flush=True)
    drv.close()
    return counter, made, warnings[:3]


def count_groups(path: str, limit: int | None) -> collections.Counter:
    """Rows per group_id in an export file (for --finish, where nothing is loaded here)."""
    c: collections.Counter = collections.Counter()
    pat = re.compile(r'"group_id":"((?:[^"\\]|\\.)*)"')
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f):
            if limit is not None and i >= limit:
                break
            m = pat.search(line)
            c[json.loads('"' + m.group(1) + '"') if m else None] += 1
    return c


def run(s, q, **p):
    return list(s.run(q, **p))


def mem(s) -> dict:
    info = {r["storage info"]: r["value"] for r in s.run("SHOW STORAGE INFO")}
    return {k: info.get(k) for k in ("vertex_count", "edge_count", "memory_res", "peak_memory_res",
                                     "vector_index_memory_tracked", "text_index_memory_tracked",
                                     "graph_memory_tracked")}


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    src = argv[0]

    def opt(name, default=None):
        return argv[argv.index(name) + 1] if name in argv else default

    uri = opt("--uri", "bolt://memgraph:7687")
    limit = int(opt("--limit")) if opt("--limit") else None
    vectors = opt("--vectors", "first")
    batch = int(opt("--batch", "200"))
    workers = int(opt("--workers", "6"))
    text = "--no-text" not in argv
    # The production Memgraph's user is the stack's NEO4J_USER/NEO4J_PASSWORD (docker-compose.stack.yml);
    # a scratch Memgraph without users accepts anything.
    auth = (os.environ.get("MEMGRAPH_USER") or os.environ.get("NEO4J_USER", ""),
            os.environ.get("MEMGRAPH_PASSWORD") or os.environ.get("NEO4J_PASSWORD", ""))
    report: dict = {"export": src, "limit": limit, "vectors": vectors, "steps": {}, "memory": {}}
    t_all = time.time()
    all_ddl = index_ddl(vectors=True, text=text)
    vector_ddl = [(k, q) for k, q in all_ddl if k.startswith("vector:")]
    other_ddl = [(k, q) for k, q in all_ddl if not k.startswith("vector:")]
    drv = GraphDatabase.driver(uri, auth=auth)
    expected = {name: collections.Counter() for name, _ in FILES}
    finish = "--finish" in argv
    # --delta: rows exported with --since into a LIVE database (transactional, indexes in place).
    # MERGE on uuid makes it safe to overlap with what is already there; no namespace verify.
    delta = "--delta" in argv
    only = opt("--only")
    with drv.session() as s:
        n = run(s, "MATCH (n) RETURN count(n) AS c")[0]["c"]
        if n and not (finish or delta):
            print(f"REFUSING: the target already holds {n} nodes", flush=True)
            return 1
        if finish:   # data already loaded by an earlier run: only indexes, verify, snapshot
            for name, _ in FILES:
                if not only or name in only.split(","):
                    expected[name] = count_groups(os.path.join(src, f"{name}.jsonl"), limit)
            print("expected counts read from the export", flush=True)
    if delta:
        for name, label in FILES:
            t0 = time.time()
            jobs = [(uri, auth, os.path.join(src, f"{name}.jsonl"), label, k, 1, None, batch, "first") for k in range(1)]
            counter, made, warnings = load_part(jobs[0])
            print(f"delta {name}: {sum(counter.values())} rows in {time.time() - t0:.1f}s {warnings}", flush=True)
        drv.close()
        print("DELTA LOADED", flush=True)
        return 0
    with drv.session() as s:
        if not finish:
            run(s, "STORAGE MODE IN_MEMORY_ANALYTICAL")
            for q in ("CREATE INDEX ON :Entity(uuid)", "CREATE INDEX ON :Episodic(uuid)"):
                run(s, q)
            if vectors == "first":
                for _, q in vector_ddl:
                    run(s, q)
            report["memory"]["start"] = mem(s)
            for name, label in FILES:
                if only and name not in only.split(","):
                    continue
                t0 = time.time()
                path = os.path.join(src, f"{name}.jsonl")
                jobs = [(uri, auth, path, label, k, workers, limit, batch, vectors) for k in range(workers)]
                with multiprocessing.get_context("spawn").Pool(workers) as pool:
                    parts = pool.map(load_part, jobs)
                count = 0
                for counter, made, warnings in parts:
                    expected[name].update(counter)
                    count += sum(counter.values())
                    if made != sum(counter.values()):
                        print(f"WARNING {name}: created {made} of {sum(counter.values())} ({warnings})", flush=True)
                report["steps"][f"load_{name}"] = {"rows": count, "s": round(time.time() - t0, 1)}
                report["memory"][f"after_{name}"] = mem(s)
                print(f"{name}: {count} rows in {time.time() - t0:.0f}s, {report['memory'][f'after_{name}']}", flush=True)
        # Range/edge (and --vectors last) indexes: fine in analytical mode. Text indexes are refused
        # there ("Text index is not supported in analytical storage mode"): after the switch back.
        todo = [(k, q) for k, q in other_ddl if not k.startswith("text:")] + (vector_ddl if vectors == "last" else [])
        text_ddl = [(k, q) for k, q in other_ddl if k.startswith("text:")]
        have = {f"label+property:{r['label']}:{r['property'][0] if isinstance(r['property'], list) else r['property']}"
                for r in s.run("SHOW INDEX INFO") if r["index type"] == "label+property"}
        have |= {f"edge-type+property:{r['label']}:{r['property'][0] if isinstance(r['property'], list) else r['property']}"
                 for r in s.run("SHOW INDEX INFO") if r["index type"] == "edge-type+property"}

        def build(items):
            for key, q in items:
                if key in have:
                    continue
                t0 = time.time()
                try:
                    run(s, q)
                except Exception as e:  # noqa: BLE001
                    if "exist" not in str(e).lower():
                        raise
                report["steps"][f"index {key}"] = round(time.time() - t0, 1)
                print(f"index {key}: {time.time() - t0:.1f}s", flush=True)
        build(todo)
        if "--keep-analytical" not in argv:
            run(s, "STORAGE MODE IN_MEMORY_TRANSACTIONAL")
            build(text_ddl)
            if "--snapshot" in argv:     # analytical mode wrote no WAL: persist the load now
                t0 = time.time()
                run(s, "CREATE SNAPSHOT")
                report["steps"]["snapshot_s"] = round(time.time() - t0, 1)
                print(f"snapshot: {time.time() - t0:.0f}s", flush=True)
        run(s, "FREE MEMORY")
        report["memory"]["end"] = mem(s)
        # verify
        problems = []
        checks = {
            "entities": "MATCH (n:Entity) RETURN n.group_id AS g, count(n) AS c",
            "episodes": "MATCH (n:Episodic) RETURN n.group_id AS g, count(n) AS c",
            "relates_to": "MATCH ()-[e:RELATES_TO]->() RETURN e.group_id AS g, count(e) AS c",
            "mentions": "MATCH ()-[e:MENTIONS]->() RETURN e.group_id AS g, count(e) AS c",
        }
        for name, q in checks.items():
            if only and name not in only.split(","):
                continue
            got = {r["g"]: r["c"] for r in s.run(q)}
            exp = dict(expected[name])
            if got != exp:
                diff = {g: (exp.get(g), got.get(g)) for g in set(got) | set(exp) if exp.get(g) != got.get(g)}
                problems.append(f"{name}: {len(diff)} namespaces differ, e.g. {list(diff.items())[:5]}")
            report.setdefault("counts", {})[name] = {"rows": sum(got.values()), "namespaces": len(got)}
        report["counts"]["group_ids"] = len(set().union(*[set(expected[n]) for n in expected]))
    drv.close()
    report["problems"] = problems
    report["total_s"] = round(time.time() - t_all, 1)
    out = os.path.join(src, f"load-{time.strftime('%Y%m%dT%H%M%S')}.json")
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1, default=str)
    except OSError as e:
        print("could not write report:", e, flush=True)
    print("REPORT", json.dumps(report, default=str), flush=True)
    print("PROBLEMS" if problems else "VERIFIED", problems, flush=True)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
