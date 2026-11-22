#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Retrieval A/B of Graphiti search on Neo4j vs Memgraph over the Life-QA questions.

    retrieval_ab.py QA_JSONL OUT_DIR [--ids p01,m03] [--no-judge] [--k 10]

For each question (eval/data/life_qa.jsonl: question + MUST facts), with ONE real query embedding
(OpenAI text-embedding-3-small, as the MCP server uses) shared by both backends:
  * facts:  Graphiti search() = EDGE_HYBRID_SEARCH_RRF, what the MCP's search_memory_facts runs;
  * nodes:  NODE_HYBRID_SEARCH_RRF, what search_nodes runs;
in two scopes: `all` namespaces, and `ns` = the namespaces of Neo4j's top facts for the question
(at most 6; this exercises the small-namespace path). Neo4j is opened read-only (no index DDL).
A judge model then sees the question, its MUST facts and the two fact lists as A and B in random
order, and marks which MUST facts each list supports and how relevant each list is (0-3).

Writes OUT_DIR/ab.jsonl (one row per question and scope) and prints a summary: must-fact coverage
and relevance per backend, top-10 overlap, latency. Personal data stays in OUT_DIR (not in git).
Env: NEO4J_URI/USER/PASSWORD (Neo4j), MEMGRAPH_URI, OPENAI_API_KEY, ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import sys
import time
import urllib.request

os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")

from graphiti_core import Graphiti  # noqa: E402
from graphiti_core.cross_encoder.client import CrossEncoderClient  # noqa: E402
from graphiti_core.driver.neo4j_driver import Neo4jDriver  # noqa: E402
from graphiti_core.embedder.client import EmbedderClient  # noqa: E402
from graphiti_core.llm_client.client import LLMClient  # noqa: E402
from graphiti_core.llm_client.config import LLMConfig  # noqa: E402
from graphiti_core.search.search_config_recipes import EDGE_HYBRID_SEARCH_RRF, NODE_HYBRID_SEARCH_RRF  # noqa: E402

from graphiti_memgraph.driver import MemgraphDriver  # noqa: E402

JUDGE_MODEL = os.environ.get("AB_JUDGE_MODEL", "claude-sonnet-5-5")
EMBED: dict[str, list[float]] = {}


class ReadOnlyNeo4j(Neo4jDriver):
    async def build_indices_and_constraints(self, delete_existing: bool = False):
        return None


class CachedEmbedder(EmbedderClient):
    async def create(self, input_data):
        t = input_data if isinstance(input_data, str) else str(input_data)
        if t not in EMBED:
            body = json.dumps({"model": "text-embedding-3-small", "input": t, "dimensions": 1536}).encode()
            req = urllib.request.Request("https://api.openai.com/v1/embeddings", data=body, headers={
                "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"], "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                EMBED[t] = json.loads(r.read())["data"][0]["embedding"]
        return EMBED[t]

    async def create_batch(self, xs):
        return [await self.create(x) for x in xs]


class NoLLM(LLMClient):
    async def _generate_response(self, *a, **k):
        raise RuntimeError("no LLM in a search A/B")


class NoRanker(CrossEncoderClient):
    async def rank(self, query, passages):
        return [(p, 1.0) for p in passages]


def graphiti(driver) -> Graphiti:
    return Graphiti(graph_driver=driver, llm_client=NoLLM(LLMConfig(api_key="x")), embedder=CachedEmbedder(),
                    cross_encoder=NoRanker())


JUDGE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["a_must_hit", "b_must_hit", "a_relevance", "b_relevance", "why"],
    "properties": {
        "a_must_hit": {"type": "array", "items": {"type": "boolean"}},
        "b_must_hit": {"type": "array", "items": {"type": "boolean"}},
        "a_relevance": {"type": "integer", "enum": [0, 1, 2, 3]},
        "b_relevance": {"type": "integer", "enum": [0, 1, 2, 3]},
        "why": {"type": "string"},
    },
}
JUDGE_SYSTEM = ("You grade two lists of facts retrieved from a personal knowledge graph for a question. "
                "For each list, mark every MUST fact as supported only if a fact in that list states or "
                "directly implies it. Relevance: 0 nothing useful, 1 marginal, 2 useful, 3 answers the question. "
                "Judge each list on its own; do not prefer either position.")


def judge(q: dict, a: list[str], b: list[str]) -> dict:
    must = "\n".join(f"{i + 1}. {m}" for i, m in enumerate(q["must"]))
    fmt = lambda xs: "\n".join(f"- {x}" for x in xs) or "(empty)"  # noqa: E731
    prompt = (f"Question: {q['question']}\n\nMUST facts:\n{must}\n\nList A:\n{fmt(a)}\n\nList B:\n{fmt(b)}\n\n"
              "Return a_must_hit and b_must_hit as one boolean per MUST fact, in order.")
    body = {"model": JUDGE_MODEL, "max_tokens": 3000, "system": JUDGE_SYSTEM,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": JUDGE_SCHEMA}}}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(), headers={
        "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
        "content-type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                d = json.loads(r.read())
            text = "".join(c.get("text", "") for c in d.get("content", []) if c.get("type") == "text")
            return json.loads(text[text.find("{"): text.rfind("}") + 1])
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                return {"error": str(e)[:200]}
            time.sleep(5 * (attempt + 1))
    return {"error": "retries"}


async def timed(coro):
    t = time.time()
    r = await coro
    return r, round((time.time() - t) * 1000)


async def main(argv: list[str]) -> int:
    qa_path, out_dir = argv[0], argv[1]
    k = int(argv[argv.index("--k") + 1]) if "--k" in argv else 10
    qs = [json.loads(line) for line in open(qa_path, encoding="utf-8") if line.strip()]
    if "--ids" in argv:
        want = set(argv[argv.index("--ids") + 1].split(","))
        qs = [q for q in qs if q["id"] in want]
    os.makedirs(out_dir, exist_ok=True)
    neo = graphiti(ReadOnlyNeo4j(os.environ["NEO4J_URI"], os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    mg = graphiti(MemgraphDriver(os.environ["MEMGRAPH_URI"], os.environ.get("MEMGRAPH_USER", ""),
                                 os.environ.get("MEMGRAPH_PASSWORD", "")))
    rows = []
    out = open(os.path.join(out_dir, "ab.jsonl"), "a", encoding="utf-8")
    rnd = random.Random(7)
    for q in qs:
        text = q["question"]
        await CachedEmbedder().create(text)
        # scope `ns`: namespaces of Neo4j's top facts across all namespaces
        base, _ = await timed(neo.search(text, group_ids=None, num_results=20))
        ns = []
        for e in base:
            if e.group_id not in ns:
                ns.append(e.group_id)
        scopes = {"all": None, "ns": ns[:6] or None}
        for scope, gids in scopes.items():
            row = {"id": q["id"], "category": q["category"], "scope": scope, "groups": gids}
            for name, g in (("neo4j", neo), ("memgraph", mg)):
                try:
                    facts, ms_f = await timed(g.search(text, group_ids=gids, num_results=k))
                    nodes, ms_n = await timed(g.search_(text, config=NODE_HYBRID_SEARCH_RRF, group_ids=gids))
                    row[name] = {"facts": [[e.uuid, e.fact] for e in facts],
                                 "nodes": [[n.uuid, n.name] for n in nodes.nodes[:k]],
                                 "ms_facts": ms_f, "ms_nodes": ms_n}
                except Exception as ex:  # noqa: BLE001
                    row[name] = {"error": repr(ex)[:300], "facts": [], "nodes": []}
            a_ids = {u for u, _ in row["neo4j"]["facts"]}
            b_ids = {u for u, _ in row["memgraph"]["facts"]}
            row["overlap_facts"] = len(a_ids & b_ids) / max(1, k)
            na = {u for u, _ in row["neo4j"]["nodes"]}
            nb = {u for u, _ in row["memgraph"]["nodes"]}
            row["overlap_nodes"] = len(na & nb) / max(1, k)
            if "--no-judge" not in argv:
                flip = rnd.random() < 0.5
                fa = [f for _, f in row["neo4j"]["facts"]]
                fb = [f for _, f in row["memgraph"]["facts"]]
                j = judge(q, fb, fa) if flip else judge(q, fa, fb)
                if "error" not in j:
                    neo_side, mg_side = ("b", "a") if flip else ("a", "b")
                    row["judge"] = {"neo4j_must": j[f"{neo_side}_must_hit"], "memgraph_must": j[f"{mg_side}_must_hit"],
                                    "neo4j_rel": j[f"{neo_side}_relevance"], "memgraph_rel": j[f"{mg_side}_relevance"],
                                    "why": j["why"][:400]}
                else:
                    row["judge"] = j
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            rows.append(row)
            jj = row.get("judge", {})
            print(f"{q['id']} {scope:3} overlap f={row['overlap_facts']:.1f} n={row['overlap_nodes']:.1f} "
                  f"ms neo={row['neo4j'].get('ms_facts')}/{row['neo4j'].get('ms_nodes')} "
                  f"mg={row['memgraph'].get('ms_facts')}/{row['memgraph'].get('ms_nodes')} "
                  f"rel neo={jj.get('neo4j_rel')} mg={jj.get('memgraph_rel')}", flush=True)
    await neo.close()
    await mg.close()
    summarize(rows)
    return 0


def summarize(rows: list[dict]) -> None:
    for scope in ("all", "ns"):
        rs = [r for r in rows if r["scope"] == scope]
        if not rs:
            continue
        line = {"scope": scope, "n": len(rs),
                "overlap_facts": round(statistics.mean(r["overlap_facts"] for r in rs), 2),
                "overlap_nodes": round(statistics.mean(r["overlap_nodes"] for r in rs), 2)}
        for b in ("neo4j", "memgraph"):
            line[f"{b}_ms_facts_p50"] = statistics.median(r[b].get("ms_facts", 0) or 0 for r in rs)
            line[f"{b}_ms_nodes_p50"] = statistics.median(r[b].get("ms_nodes", 0) or 0 for r in rs)
            js = [r["judge"] for r in rs if "judge" in r and "error" not in r["judge"]]
            if js:
                hits = sum(sum(j[f"{b}_must"]) for j in js)
                total = sum(len(j[f"{b}_must"]) for j in js)
                line[f"{b}_must_cov"] = round(hits / max(1, total), 3)
                line[f"{b}_relevance"] = round(statistics.mean(j[f"{b}_rel"] for j in js), 2)
            line[f"{b}_errors"] = sum(1 for r in rs if "error" in r[b])
        print("SUMMARY", json.dumps(line), flush=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
