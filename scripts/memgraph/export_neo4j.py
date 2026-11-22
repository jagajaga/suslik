#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only streaming export of the Graphiti graph from Neo4j to JSONL files (for load_memgraph.py).

    export_neo4j.py OUT_DIR [--since ISO]      env: NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD

Writes OUT_DIR/{entities,episodes,relates_to,mentions}.jsonl and OUT_DIR/meta.json (counts, start
time). One JSON object per line: node/edge properties as stored, datetimes as {"$dt": iso}, the
1536-float embeddings as {"$f32": base64 little-endian float32} (the Memgraph vector index keeps
them at f16 anyway). Edges carry their endpoints' uuids in "_a"/"_b".

--since keeps only rows created after ISO (a delta for the switch-over; deletions and updates are
NOT caught by a delta, so the cutover runs a full export while writers are stopped).

The session is opened READ-ONLY, so this cannot change the source graph.
"""
from __future__ import annotations

import array
import base64
import json
import os
import sys
import time

from neo4j import GraphDatabase
from neo4j.time import Date, DateTime

VECTOR_KEYS = {"name_embedding", "fact_embedding"}

QUERIES = {
    "entities": "MATCH (n:Entity) {where} RETURN properties(n) AS n",
    "episodes": "MATCH (n:Episodic) {where} RETURN properties(n) AS n",
    "relates_to": "MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity) {where} RETURN a.uuid AS a, b.uuid AS b, properties(r) AS r",
    "mentions": "MATCH (a:Episodic)-[r:MENTIONS]->(b:Entity) {where} RETURN a.uuid AS a, b.uuid AS b, properties(r) AS r",
}
COUNTS = {
    "entities": "MATCH (n:Entity) RETURN count(n) AS c",
    "episodes": "MATCH (n:Episodic) RETURN count(n) AS c",
    "relates_to": "MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS c",
    "mentions": "MATCH ()-[r:MENTIONS]->() RETURN count(r) AS c",
    "nodes": "MATCH (n) RETURN count(n) AS c",
    "relationships": "MATCH ()-[r]->() RETURN count(r) AS c",
}


def encode_vector(v: list[float]) -> dict:
    return {"$f32": base64.b64encode(array.array("f", v).tobytes()).decode("ascii")}


def encode(key: str, v):
    if v is None:
        return None
    if key in VECTOR_KEYS and isinstance(v, list):
        return encode_vector(v)
    if isinstance(v, DateTime):
        return {"$dt": v.iso_format()}
    if isinstance(v, Date):
        return {"$date": v.iso_format()}
    if isinstance(v, list):
        return [encode("", x) for x in v]
    return v


def props(entity: dict) -> dict:
    # Rows are property maps, not Node/Relationship objects: the driver keeps every hydrated
    # entity in the result's graph, which grew the exporter by ~40 KB per row until it thrashed.
    return {k: encode(k, v) for k, v in entity.items()}


def export(uri: str, auth: tuple[str, str], out_dir: str, since: str | None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    drv = GraphDatabase.driver(uri, auth=auth)
    meta: dict = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "since": since,
                  "counts_before": {}, "rows": {}, "seconds": {}}
    with drv.session(default_access_mode="READ") as s:
        for k, q in COUNTS.items():
            meta["counts_before"][k] = s.run(q).single()["c"]
        print("counts", meta["counts_before"], flush=True)
        for name, q in QUERIES.items():
            var = "n" if name in ("entities", "episodes") else "r"
            where = f"WHERE {var}.created_at > datetime($since)" if since else ""
            t0, n = time.time(), 0
            tmp = os.path.join(out_dir, f"{name}.jsonl.part")
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in s.run(q.format(where=where), since=since):
                    if var == "n":
                        row = props(rec["n"])
                    else:
                        row = props(rec["r"])
                        row["_a"], row["_b"] = rec["a"], rec["b"]
                    f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                    n += 1
                    if n % 50000 == 0:
                        print(f"{name}: {n} rows, {time.time() - t0:.0f}s", flush=True)
            os.replace(tmp, os.path.join(out_dir, f"{name}.jsonl"))
            meta["rows"][name], meta["seconds"][name] = n, round(time.time() - t0, 1)
            print(f"{name}: done {n} rows in {time.time() - t0:.0f}s", flush=True)
        meta["counts_after"] = {k: s.run(q).single()["c"] for k, q in COUNTS.items()}
    drv.close()
    meta["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    return meta


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    since = None
    if "--since" in argv:
        since = argv[argv.index("--since") + 1]
    meta = export(os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
                  (os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]), argv[0], since)
    changed = {k: (meta["counts_before"][k], meta["counts_after"][k])
               for k in meta["counts_before"] if meta["counts_before"][k] != meta["counts_after"][k]}
    print("meta", json.dumps(meta), flush=True)
    if changed:
        print("WARNING: the graph changed during the export:", changed, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
