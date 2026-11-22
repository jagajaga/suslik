#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools `ask` on Neo4j vs Memgraph over the Life-QA questions, judged blind.

    ask_ab.py QA_JSONL OUT_DIR neo4j=bolt://neo4j:7687 memgraph=bolt://mg-stage:7687 [--ids p01,m03]

`ask` is the bot's first call for any question about the owner's life (AGENTS.md): one evidence
pack from the people registry, notes, meetings, calendar, mail, chats, the diary, full-text and the
graph. This runs it with the SAME code, vault and registry on both graphs, so only the graph differs,
then a judge model sees the question, its MUST facts and the two packs as A and B in random order
and marks which MUST facts each pack supports. Run it in the graph-tools image with the service's
mounts (vault, roster, people registry, config) and this checkout's graph-tools/ on PYTHONPATH.
Sessions are read-only. Writes OUT_DIR/ask_ab.jsonl (personal data: keep it off git) and a summary.
Env: NEO4J_USER/NEO4J_PASSWORD, ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import functools
import json
import os
import random
import statistics
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "graph-tools"))

from neo4j import READ_ACCESS  # noqa: E402

import ask as A  # noqa: E402
import engine as E  # noqa: E402
import vault_search as V  # noqa: E402

JUDGE_MODEL = os.environ.get("AB_JUDGE_MODEL", "claude-sonnet-5-5")
SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["a_must_hit", "b_must_hit", "a_relevance", "b_relevance", "why"],
          "properties": {"a_must_hit": {"type": "array", "items": {"type": "boolean"}},
                         "b_must_hit": {"type": "array", "items": {"type": "boolean"}},
                         "a_relevance": {"type": "integer", "enum": [0, 1, 2, 3]},
                         "b_relevance": {"type": "integer", "enum": [0, 1, 2, 3]},
                         "why": {"type": "string"}}}
SYSTEM = ("You grade two evidence packs an assistant retrieved from the owner's personal data to answer a "
          "question. For each pack, mark a MUST fact supported only if the pack states it or directly "
          "implies it. Relevance: 0 nothing useful, 1 marginal, 2 useful, 3 enough to answer. Judge each "
          "pack on its own; position and length are not quality.")


def judge(q: dict, a: str, b: str) -> dict:
    must = "\n".join(f"{i + 1}. {m}" for i, m in enumerate(q["must"]))
    prompt = (f"Question: {q['question']}\n\nMUST facts:\n{must}\n\nPack A:\n<<<\n{a[:60000]}\n>>>\n\n"
              f"Pack B:\n<<<\n{b[:60000]}\n>>>\n\nReturn a_must_hit and b_must_hit as one boolean per MUST fact.")
    body = {"model": JUDGE_MODEL, "max_tokens": 3000, "system": SYSTEM,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(), headers={
        "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
        "content-type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=240) as r:
                d = json.loads(r.read())
            text = "".join(c.get("text", "") for c in d.get("content", []) if c.get("type") == "text")
            return json.loads(text[text.find("{"): text.rfind("}") + 1])
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                return {"error": str(e)[:200]}
            time.sleep(5 * (attempt + 1))
    return {"error": "retries"}


def asker(backend: str, uri: str) -> A.Asker:
    os.environ["GRAPH_BACKEND"] = backend
    eng = E.Engine(uri, os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", ""),
                   os.environ.get("GRAPH_TOOLS_ROSTER", "/roster/roster.json"), self_name=E.SELF_NAME,
                   people_factory=E._people_factory)
    eng.driver.session = functools.partial(eng.driver.session, default_access_mode=READ_ACCESS)
    return A.Asker(V.vault_dir(), engine=eng)


def main(argv: list[str]) -> int:
    qa_path, out_dir = argv[0], argv[1]
    targets = [t.split("=", 1) for t in argv[2:4]]
    qs = [json.loads(line) for line in open(qa_path, encoding="utf-8") if line.strip()]
    if "--ids" in argv:
        want = set(argv[argv.index("--ids") + 1].split(","))
        qs = [q for q in qs if q["id"] in want]
    os.makedirs(out_dir, exist_ok=True)
    askers = {b: asker(b, uri) for b, uri in targets}
    rnd = random.Random(11)
    out = open(os.path.join(out_dir, "ask_ab.jsonl"), "a", encoding="utf-8")
    rows = []
    for q in qs:
        row = {"id": q["id"], "category": q["category"]}
        for b, ak in askers.items():
            os.environ["GRAPH_BACKEND"] = b
            t = time.time()
            try:
                row[b] = {"pack": ak.ask(q["question"]), "ms": round((time.time() - t) * 1000)}
            except Exception as e:  # noqa: BLE001
                row[b] = {"pack": "", "error": repr(e)[:300], "ms": round((time.time() - t) * 1000)}
        (na, pa), (nb, pb) = [(b, row[b]["pack"]) for b in askers]
        row["identical"] = pa == pb
        flip = rnd.random() < 0.5
        j = judge(q, pb, pa) if flip else judge(q, pa, pb)
        if "error" not in j:
            sa, sb = ("b", "a") if flip else ("a", "b")
            row["judge"] = {f"{na}_must": j[f"{sa}_must_hit"], f"{nb}_must": j[f"{sb}_must_hit"],
                            f"{na}_rel": j[f"{sa}_relevance"], f"{nb}_rel": j[f"{sb}_relevance"], "why": j["why"][:500]}
        else:
            row["judge"] = j
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
        out.flush()
        rows.append(row)
        jj = row["judge"]
        print(f"{q['id']} identical={row['identical']} ms {na}={row[na]['ms']} {nb}={row[nb]['ms']} "
              f"must {na}={sum(jj.get(f'{na}_must', []))} {nb}={sum(jj.get(f'{nb}_must', []))} of {len(q['must'])} "
              f"rel {na}={jj.get(f'{na}_rel')} {nb}={jj.get(f'{nb}_rel')}", flush=True)
    names = list(askers)
    js = [r["judge"] for r in rows if "error" not in r["judge"]]
    summary = {"n": len(rows), "identical": sum(r["identical"] for r in rows), "judged": len(js)}
    for b in names:
        hits = sum(sum(j[f"{b}_must"]) for j in js)
        total = sum(len(j[f"{b}_must"]) for j in js)
        summary[f"{b}_must_cov"] = round(hits / max(1, total), 3)
        summary[f"{b}_relevance"] = round(statistics.mean(j[f"{b}_rel"] for j in js), 2) if js else None
        summary[f"{b}_ms_p50"] = statistics.median(r[b]["ms"] for r in rows)
        summary[f"{b}_errors"] = sum(1 for r in rows if "error" in r[b])
    wins = {b: sum(1 for j in js if sum(j[f"{b}_must"]) > sum(j[f"{o}_must"])) for b, o in (names, names[::-1])}
    summary["more_must_facts"] = wins
    by_cat = {}
    for c in sorted({r["category"] for r in rows}):
        cj = [r["judge"] for r in rows if r["category"] == c and "error" not in r["judge"]]
        by_cat[c] = {b: round(sum(sum(j[f"{b}_must"]) for j in cj) / max(1, sum(len(j[f"{b}_must"]) for j in cj)), 2)
                     for b in names}
    summary["by_category"] = by_cat
    print("SUMMARY", json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
