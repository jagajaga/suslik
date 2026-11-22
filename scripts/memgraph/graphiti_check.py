#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise graphiti-core against a live graph: every search recipe, the lookups the MCP tools use,
and (writable targets only) add_episode end to end with a stub LLM. Prints one line per check with
its timing; exit 1 if any check fails.

    graphiti_check.py [--write] [--groups g1,g2] [--repeat 3]

Run it in the mybot/graphiti-memgraph image. The backend comes from GRAPH_BACKEND (memgraph|neo4j)
and the target from NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD, exactly like the MCP server. Without
--write nothing is written (safe against production Neo4j: no DDL, no add_episode). Query vectors
are real embeddings taken from the graph, so no embedding API is called.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
import typing
from datetime import datetime, timezone

os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")

from graphiti_core import Graphiti  # noqa: E402
from graphiti_core.cross_encoder.client import CrossEncoderClient  # noqa: E402
from graphiti_core.edges import EntityEdge  # noqa: E402
from graphiti_core.embedder.client import EmbedderClient  # noqa: E402
from graphiti_core.llm_client.client import LLMClient  # noqa: E402
from graphiti_core.llm_client.config import LLMConfig  # noqa: E402
from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode  # noqa: E402
from graphiti_core.search.search_config import (  # noqa: E402
    EdgeReranker, EdgeSearchConfig, EdgeSearchMethod, NodeReranker, NodeSearchConfig, NodeSearchMethod,
    SearchConfig)
from graphiti_core.search.search_config_recipes import (  # noqa: E402
    COMBINED_HYBRID_SEARCH_RRF, EDGE_HYBRID_SEARCH_EPISODE_MENTIONS, EDGE_HYBRID_SEARCH_NODE_DISTANCE,
    EDGE_HYBRID_SEARCH_RRF, NODE_HYBRID_SEARCH_RRF)
from graphiti_core.search.search_filters import SearchFilters  # noqa: E402

QVEC: dict[str, list[float]] = {}


class StubEmbedder(EmbedderClient):
    async def create(self, input_data):
        # Graphiti passes [text]; a stringified list would miss the real vectors and match nothing
        t = input_data if isinstance(input_data, str) else str(input_data[0]) if isinstance(input_data, list) and \
            len(input_data) == 1 else str(input_data)
        if t in QVEC:
            return QVEC[t]
        import random
        rnd = random.Random(int(hashlib.sha256(t.encode()).hexdigest()[:8], 16))
        v = [rnd.gauss(0, 1) for _ in range(1536)]
        n = sum(x * x for x in v) ** 0.5
        return [x / n for x in v]

    async def create_batch(self, xs):
        return [await self.create(x) for x in xs]


class StubRanker(CrossEncoderClient):
    async def rank(self, query, passages):
        return [(p, 1.0 / (i + 1)) for i, p in enumerate(passages)]


def default_for(model) -> dict:
    out = {}
    for name, f in model.model_fields.items():
        a = f.annotation
        o = typing.get_origin(a)
        out[name] = [] if o is list else "" if a is str else 0 if a is int else False if a is bool else None
    return out


class StubLLM(LLMClient):
    calls: list[str] = []
    existing = ""

    async def _generate_response(self, messages, response_model=None, max_tokens=0, model_size=None):
        n = response_model.__name__ if response_model else "None"
        self.calls.append(n)
        if n == "ExtractedEntities":
            return {"extracted_entities": [{"name": self.existing, "entity_type_id": 0},
                                           {"name": "Memgraph Check Entity", "entity_type_id": 0}]}
        if n == "ExtractedEdges":
            return {"edges": [{"source_entity_name": self.existing, "target_entity_name": "Memgraph Check Entity",
                               "relation_type": "CHECKS", "fact": f"{self.existing} checks Memgraph Check Entity",
                               "valid_at": "2026-11-18T10:00:00Z", "invalid_at": None}]}
        return default_for(response_model) if response_model else {}


async def main(argv: list[str]) -> int:
    write = "--write" in argv
    if not write:   # the driver schedules index DDL on construction; keep a read-only run read-only
        from graphiti_core.driver.neo4j_driver import Neo4jDriver

        async def no_ddl(self, delete_existing=False):
            return None
        Neo4jDriver.build_indices_and_constraints = no_ddl
    repeat = int(argv[argv.index("--repeat") + 1]) if "--repeat" in argv else 3
    g = Graphiti(os.environ["NEO4J_URI"], os.environ.get("NEO4J_USER", ""), os.environ.get("NEO4J_PASSWORD", ""),
                 llm_client=StubLLM(LLMConfig(api_key="x")), embedder=StubEmbedder(), cross_encoder=StubRanker())
    drv = g.driver
    print("driver:", type(drv).__name__, flush=True)
    if "--groups" in argv:
        groups = argv[argv.index("--groups") + 1].split(",")
    else:   # the two largest tg_ namespaces with entities
        recs, _, _ = await drv.execute_query(
            "MATCH (n:Entity) WHERE n.group_id STARTS WITH 'tg_' RETURN n.group_id AS g, count(n) AS c "
            "ORDER BY c DESC LIMIT 2")
        groups = [r["g"] for r in recs]
    g1 = groups[0]
    recs, _, _ = await drv.execute_query(
        "MATCH (n:Entity {group_id: $g}) RETURN n.name AS name, n.name_embedding AS v, n.uuid AS uuid "
        "ORDER BY n.created_at LIMIT 3", g=g1)
    for r in recs:
        QVEC[r["name"]] = list(r["v"])
    q = recs[0]["name"]
    StubLLM.existing = q
    hub, _, _ = await drv.execute_query(
        "MATCH (n:Entity {group_id: $g})-[r:RELATES_TO]->() WITH n, count(r) AS d ORDER BY d DESC LIMIT 1 "
        "RETURN n.uuid AS u", g=g1)
    center = hub[0]["u"]
    print(f"groups={groups} query={q!r} center={center}", flush=True)
    results: dict[str, str] = {}
    failed = []
    sf = SearchFilters()
    cases = {
        "edge_hybrid_rrf_1ns": (EDGE_HYBRID_SEARCH_RRF, [g1], None),
        "edge_hybrid_rrf_2ns": (EDGE_HYBRID_SEARCH_RRF, groups, None),
        "node_hybrid_rrf_1ns": (NODE_HYBRID_SEARCH_RRF, [g1], None),
        "combined_hybrid_rrf_2ns": (COMBINED_HYBRID_SEARCH_RRF, groups, None),
        "edge_node_distance": (EDGE_HYBRID_SEARCH_NODE_DISTANCE, [g1], center),
        "edge_episode_mentions": (EDGE_HYBRID_SEARCH_EPISODE_MENTIONS, [g1], None),
        "edge_bfs_only": (SearchConfig(edge_config=EdgeSearchConfig(search_methods=[EdgeSearchMethod.bfs],
                                                                     reranker=EdgeReranker.rrf), limit=10), [g1], center),
        "node_bfs_only": (SearchConfig(node_config=NodeSearchConfig(search_methods=[NodeSearchMethod.bfs],
                                                                     reranker=NodeReranker.rrf), limit=10), [g1], center),
        "edge_bm25_1ns": (SearchConfig(edge_config=EdgeSearchConfig(search_methods=[EdgeSearchMethod.bm25],
                                                                     reranker=EdgeReranker.rrf), limit=10), [g1], None),
        "edge_cosine_1ns": (SearchConfig(edge_config=EdgeSearchConfig(search_methods=[EdgeSearchMethod.cosine_similarity],
                                                                       reranker=EdgeReranker.rrf), limit=10), [g1], None),
        "edge_cosine_all_ns": (SearchConfig(edge_config=EdgeSearchConfig(search_methods=[EdgeSearchMethod.cosine_similarity],
                                                                          reranker=EdgeReranker.rrf), limit=10), None, None),
        "edge_bm25_all_ns": (SearchConfig(edge_config=EdgeSearchConfig(search_methods=[EdgeSearchMethod.bm25],
                                                                        reranker=EdgeReranker.rrf), limit=10), None, None),
        "node_cosine_all_ns": (SearchConfig(node_config=NodeSearchConfig(search_methods=[NodeSearchMethod.cosine_similarity],
                                                                          reranker=NodeReranker.rrf), limit=10), None, None),
    }
    for name, (cfg, gids, c) in cases.items():
        times, err, ids = [], None, []
        for _ in range(repeat):
            t = time.time()
            try:
                r = await g.search_(q, config=cfg, group_ids=gids, center_node_uuid=c,
                                    bfs_origin_node_uuids=[c] if c else None, search_filter=sf)
                times.append((time.time() - t) * 1000)
                ids = [x.uuid for x in r.edges] + [x.uuid for x in r.nodes] + [x.uuid for x in r.episodes]
                hits = (len(r.edges), len(r.nodes), len(r.episodes))
            except Exception as e:  # noqa: BLE001
                err = repr(e)[:300]
                break
        if err:
            failed.append(name)
            results[name] = "FAIL " + err
        else:
            results[name] = f"OK hits(e,n,ep)={hits} ms={[round(x) for x in times]}"
            print("IDS", name, json.dumps(ids), flush=True)
        print(f"{name:26} {results[name]}", flush=True)
    # lookups behind the MCP tools
    lookups = {
        "episodes_by_group": lambda: EpisodicNode.get_by_group_ids(drv, [g1], limit=10),
        "entity_by_uuid": lambda: EntityNode.get_by_uuid(drv, center),
        "edges_by_node": lambda: EntityEdge.get_by_node_uuid(drv, center),
        "retrieve_episodes": lambda: g.retrieve_episodes(datetime.now(timezone.utc), 5, group_ids=[g1]),
    }
    for name, fn in lookups.items():
        t = time.time()
        try:
            out = await fn()
            n = len(out) if isinstance(out, list) else 1
            results[name] = f"OK n={n} ms={round((time.time() - t) * 1000)}"
            if name == "edges_by_node" and out:
                e = await EntityEdge.get_by_uuid(drv, out[0].uuid)
                assert e.uuid == out[0].uuid
        except Exception as e:  # noqa: BLE001
            failed.append(name)
            results[name] = "FAIL " + repr(e)[:300]
        print(f"{name:26} {results[name]}", flush=True)
    if write:
        t = time.time()
        try:
            r = await g.add_episode(name="memgraph-check", episode_body=f"{q} is checking Memgraph.",
                                    source=EpisodeType.message, source_description="graphiti_check",
                                    reference_time=datetime.now(timezone.utc), group_id=g1)
            assert r.episode and r.edges, "add_episode produced no edge"
            found = await g.search_(f"{q} checks Memgraph Check Entity", config=EDGE_HYBRID_SEARCH_RRF, group_ids=[g1])
            results["add_episode"] = (f"OK {round((time.time() - t) * 1000)} ms nodes={len(r.nodes)} "
                                      f"edges={len(r.edges)} findable={any(e.uuid == r.edges[0].uuid for e in found.edges)}")
            await g.remove_episode(r.episode.uuid)
            results["add_episode"] += " removed"
        except Exception as e:  # noqa: BLE001
            failed.append("add_episode")
            results["add_episode"] = "FAIL " + str(e)[:600] + f" llm={StubLLM.calls}"
            import traceback
            traceback.print_exc(limit=6)
        print(f"{'add_episode':26} {results['add_episode']}", flush=True)
    await g.close()
    print("FAILED: " + ", ".join(failed) if failed else "ALL OK", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
