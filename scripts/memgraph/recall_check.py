#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Recall@10 of the Memgraph adapter's vector search against Neo4j's exact search, per namespace size.

    recall_check.py [--queries 15] [--seed 1]

For namespaces in size buckets (tiny .. huge, a few multi-namespace sets, and all namespaces), runs
Graphiti's edge_similarity_search and node_similarity_search with the same query vectors on both:
Neo4j (brute-force cosine: the exact answer, read-only) and Memgraph (graphiti_memgraph: exact for
small namespaces, oversampled HNSW otherwise). Query vectors are real fact/entity embeddings taken
from OTHER namespaces, so a query is never its own answer. min_score is Graphiti's default (0.6 on
the normalised scale). Prints recall@10 and latency per bucket and path.
Env: NEO4J_URI/USER/PASSWORD, MEMGRAPH_URI. Run in the mybot/graphiti-memgraph image.
"""
from __future__ import annotations

import asyncio
import os
import random
import statistics
import sys
import time

from graphiti_core.driver.neo4j_driver import Neo4jDriver
from graphiti_core.search.search_filters import SearchFilters
from graphiti_core.search.search_utils import DEFAULT_MIN_SCORE, edge_similarity_search, node_similarity_search

from graphiti_memgraph import search as mgsearch
from graphiti_memgraph.driver import MemgraphDriver

BUCKETS = [("tiny<50", 1, 50), ("small<500", 50, 500), ("mid<3k", 500, 3000), ("big<6k", 3000, 6000),
           ("huge>=6k", 6000, 10**9)]


class ReadOnlyNeo4j(Neo4jDriver):
    async def build_indices_and_constraints(self, delete_existing: bool = False):
        return None


async def main(argv: list[str]) -> int:
    nq = int(argv[argv.index("--queries") + 1]) if "--queries" in argv else 15
    rnd = random.Random(int(argv[argv.index("--seed") + 1]) if "--seed" in argv else 1)
    neo = ReadOnlyNeo4j(os.environ["NEO4J_URI"], os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"])
    mg = MemgraphDriver(os.environ["MEMGRAPH_URI"], "", "")
    recs, _, _ = await mg.execute_query("MATCH ()-[e:RELATES_TO]->() RETURN e.group_id AS g, count(e) AS c")
    edge_sizes = {r["g"]: r["c"] for r in recs}
    recs, _, _ = await mg.execute_query("MATCH (n:Entity) RETURN n.group_id AS g, count(n) AS c")
    node_sizes = {r["g"]: r["c"] for r in recs}
    total_e = sum(edge_sizes.values())
    print(f"namespaces: {len(edge_sizes)} with facts, total facts {total_e}; EXACT_MAX={mgsearch.EXACT_MAX}", flush=True)
    # query vectors from random facts/entities
    qe, _, _ = await mg.execute_query("MATCH ()-[e:RELATES_TO]->() WITH e, rand() AS r ORDER BY r LIMIT $n "
                                      "RETURN e.group_id AS g, e.fact_embedding AS v", n=nq * 4)
    qn, _, _ = await mg.execute_query("MATCH (n:Entity) WITH n, rand() AS r ORDER BY r LIMIT $n "
                                      "RETURN n.group_id AS g, n.name_embedding AS v", n=nq * 4)
    sets: list[tuple[str, list[str] | None]] = []
    for name, lo, hi in BUCKETS:
        cands = [g for g, c in edge_sizes.items() if lo <= c < hi]
        for g in rnd.sample(cands, min(3, len(cands))):
            sets.append((name, [g]))
    big = sorted(edge_sizes, key=edge_sizes.get, reverse=True)
    smalls = [g for g, c in edge_sizes.items() if 50 <= c < 500]
    sets.append(("multi:2 small", rnd.sample(smalls, 2)))
    sets.append(("multi:5 small", rnd.sample(smalls, 5)))
    sets.append(("multi:big+small", [big[0]] + rnd.sample(smalls, 2)))
    sets.append(("all", None))
    sf = SearchFilters()
    results: dict[str, dict[str, list]] = {}
    for bucket, gids in sets:
        size = sum(edge_sizes.get(g, 0) for g in gids) if gids else total_e
        for kind, qs, fn in (("edge", qe, edge_similarity_search), ("node", qn, node_similarity_search)):
            pool = [list(r["v"]) for r in qs if not gids or r["g"] not in gids][:nq]
            recall, text_recall, t_neo, t_mg = [], [], [], []
            for v in pool:
                args = (v, None, None, sf, gids, 10, DEFAULT_MIN_SCORE) if kind == "edge" else (v, sf, gids, 10, DEFAULT_MIN_SCORE)
                t = time.time()
                a = await fn(neo, *args)
                t_neo.append((time.time() - t) * 1000)
                t = time.time()
                b = await fn(mg, *args)
                t_mg.append((time.time() - t) * 1000)
                ea = [x.uuid for x in a]
                if ea:
                    recall.append(len(set(ea) & {x.uuid for x in b}) / len(ea))
                    # the same fact/name text in another namespace (or a re-extracted duplicate) has the
                    # same embedding: a tie the two engines may break differently
                    txt = (lambda x: x.fact) if kind == "edge" else (lambda x: x.name)
                    ta = [txt(x) for x in a]
                    text_recall.append(sum(1 for t in ta if t in {txt(x) for x in b}) / len(ta))
            path = "exact" if gids and size <= mgsearch.EXACT_MAX else "hnsw"
            key = f"{bucket}/{kind}"
            results.setdefault(key, {"recall": [], "text": [], "neo": [], "mg": [], "sizes": [], "path": path})
            r = results[key]
            r["recall"] += recall
            r["text"] += text_recall
            r["neo"] += t_neo
            r["mg"] += t_mg
            r["sizes"].append(size if kind == "edge" else (sum(node_sizes.get(g, 0) for g in gids) if gids else sum(node_sizes.values())))
            print(f"{key:24} size={r['sizes'][-1]:>7} path={path:5} recall@10={statistics.mean(recall) if recall else float('nan'):.2f} "
                  f"(n={len(recall)}) ms neo={statistics.median(t_neo):.0f} mg={statistics.median(t_mg):.0f}", flush=True)
    print("\nbucket/kind               recall@10  min  text-recall  min   ms neo p50  ms mg p50  path")
    for key, r in results.items():
        if r["recall"]:
            print(f"{key:24} {statistics.mean(r['recall']):9.2f} {min(r['recall']):5.2f} {statistics.mean(r['text']):11.2f} "
                  f"{min(r['text']):5.2f} {statistics.median(r['neo']):11.0f} {statistics.median(r['mg']):10.0f}  {r['path']}")
    await neo.close()
    await mg.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
