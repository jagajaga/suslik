#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Run our own WRITE paths on two scratch graphs (Neo4j and Memgraph) and compare what they leave.

    write_paths_check.py neo4j=bolt://neo4j-scratch:7687 memgraph=bolt://mg-scratch:7687

Each target is wiped, seeded with the same small synthetic graph (no real data), and then put
through: graphiti-feeder's mention_prepass (twice: a re-run must replace, not add), entity_merge,
consolidate, the feeder's day-key readers, scripts/salience.py and graph-ui's two read queries.
The graphs left behind are dumped in a normal form (random uuids and wall-clock stamps masked)
and must be equal. Exit 1 on any difference or error.

SCRATCH ONLY: it DELETES everything in each target, and refuses a target with more than 1000 nodes.
Credentials come from NEO4J_USER / NEO4J_PASSWORD (Memgraph ignores them). Run it in an image with
the neo4j driver, the repo at the working directory.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MYBOT_INSTANCE_ENV", os.path.join(ROOT, "tests", "fixtures", "instance.env"))
os.environ.setdefault("MYBOT_RULES_DIR", os.path.join(ROOT, "tests", "fixtures", "rules"))
for d in ("config", "graphiti-feeder", "graph-ui"):
    sys.path.insert(0, os.path.join(ROOT, d))

from neo4j import GraphDatabase  # noqa: E402

import graph_backend as gb  # noqa: E402

USER = os.environ.get("NEO4J_USER", "neo4j")
PASSWORD = os.environ.get("NEO4J_PASSWORD", "pgtestpassword")
G = "tg_1"

# (uuid, group, name, summary)
NODES = [
    ("n-a1", G, "Петя Рига", ""), ("n-a2", G, "Петя Рига", "Friend from Riga"),
    ("n-v", G, "Riga", ""), ("n-l", G, "Tallinn", ""), ("n-k", "tgchat_5", "Петя", ""),
]
# (uuid, from, to, fact, valid, invalid, embedding)
EDGES = [
    ("e1", "n-a1", "n-v", "Петя Рига lives in Riga", "2024-01-01T00:00:00Z", None, [1.0, 0.0, 0.0, 0.0]),
    ("e2", "n-a2", "n-v", "Петя Рига now lives in Riga", "2025-01-01T10:20:30.500Z", None, [0.99, 0.05, 0.0, 0.0]),
    ("e3", "n-a2", "n-l", "Петя Рига lived in Tallinn", "2020-01-01T00:00:00Z", "2024-01-01T00:00:00Z",
     [0.0, 1.0, 0.0, 0.0]),
    ("e4", "n-k", "n-k", "Петя visited Berlin", "2025-06-01T00:00:00Z", None, None),
]
# (uuid, group, name, mentioned node uuids)
EPISODES = [("ep1", G, "Alice Smith · 2026-01-01", ["n-a1", "n-v"]),
            ("ep2", G, "Alice Smith · 2026-02-03", ["n-a2"]),
            ("ep3", "tgchat_5", "Group · 2025-06-01", ["n-k"])]
ROSTER = {"999": {"canonical": "Alice Smith", "aliases": ["Alice"], "is_group": False},
          "888": {"canonical": "Bob Jones", "aliases": ["Bobby"], "is_group": False},
          "me": {"canonical": "Alex Example", "aliases": [], "is_group": False}}


def _load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed(drv) -> None:
    with drv.session() as s:
        n = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        if n > 1000:
            raise SystemExit(f"refusing: {n} nodes — not a scratch database")
        s.run("MATCH (n) DETACH DELETE n").consume()
        for u, g, name, summ in NODES:
            s.run("CREATE (:Entity {uuid:$u, group_id:$g, name:$n, summary:$s})", u=u, g=g, n=name, s=summ).consume()
        for u, a, b, fact, valid, invalid, emb in EDGES:
            s.run("MATCH (a:Entity {uuid:$a}), (b:Entity {uuid:$b}) "
                  "CREATE (a)-[:RELATES_TO {uuid:$u, group_id:a.group_id, name:'REL', fact:$f, "
                  "valid_at:datetime($v), invalid_at: CASE WHEN $i IS NULL THEN null ELSE datetime($i) END, "
                  "fact_embedding:$emb, episodes:['ep1']}]->(b)",
                  a=a, b=b, u=u, f=fact, v=valid, i=invalid, emb=emb).consume()
        for u, g, name, mentioned in EPISODES:
            s.run("CREATE (e:Episodic {uuid:$u, group_id:$g, name:$n}) WITH e "
                  "UNWIND $m AS mu MATCH (n:Entity {uuid:mu}) CREATE (e)-[:MENTIONS {uuid:$u + '-' + mu, group_id:$g}]->(n)",
                  u=u, g=g, n=name, m=mentioned).consume()


def _norm(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, list):
        return [_norm(x) for x in v]
    if hasattr(v, "utcoffset"):
        return gb.iso(v)
    return v


def dump(drv) -> dict:
    """The whole graph in a comparable form: generated uuids and wall-clock stamps masked."""
    seeded = {e[0] for e in EDGES} | {f"{u}-{m}" for u, _, _, ms in EPISODES for m in ms}
    out = {"nodes": [], "edges": []}
    with drv.session() as s:
        for r in s.run("MATCH (n) RETURN labels(n) AS l, properties(n) AS p"):
            p = {k: ("<now>" if k == "merged_at" else _norm(v)) for k, v in r["p"].items()}
            out["nodes"].append(json.dumps([sorted(r["l"]), p], ensure_ascii=False, sort_keys=True))
        for r in s.run("MATCH (a)-[e]->(b) RETURN type(e) AS t, a.uuid AS a, b.uuid AS b, properties(e) AS p"):
            p = {k: _norm(v) for k, v in r["p"].items()}
            if p.get("uuid") not in seeded and "uuid" in p:
                p["uuid"] = "<new>"
            for k in ("merged_at", "consolidated_at"):
                if k in p:
                    p[k] = "<now>"
            if isinstance(p.get("invalid_at"), str) and p["invalid_at"].startswith(str(datetime.now(timezone.utc).year)):
                p["invalid_at"] = p["invalid_at"][:4] + "<now or keeper>"
            out["edges"].append(json.dumps([r["t"], r["a"], r["b"], p], ensure_ascii=False, sort_keys=True))
    out["nodes"].sort()
    out["edges"].sort()
    return out


def run(backend: str, uri: str) -> dict:
    os.environ["GRAPH_BACKEND"] = backend
    drv = GraphDatabase.driver(uri, auth=(USER, PASSWORD))
    seed(drv)
    res: dict = {}
    t0 = time.monotonic()

    import feeder as fd
    import mention_prepass as mp
    doc = fd.ChatDoc(name="Alice Smith", chat_id=999, kind="private", messages=[
        fd.Message(dt=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc), sender="Alice Smith",
                   text="I talked with Bob Jones about the project"),
        fd.Message(dt=datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc), sender="Alex Example",
                   text="Tell Alice to confirm")])
    for _ in range(2):                                  # a re-run replaces counts (F-021)
        res["prepass"] = mp.prepass_chat(doc, ROSTER, drv, write=True)["mentions"]

    res["ingested_days"] = {k: sorted(v) for k, v in fd.graph_ingested_days(uri, USER, PASSWORD, G).items()}
    res["days_by_ns"] = {k: sorted(v) for k, v in fd.graph_days_by_namespace(uri, USER, PASSWORD).items()}

    os.environ["NEO4J_URI"] = uri
    ui = sys.modules.get("app") or _load("graph-ui/app.py", "app")
    ui._driver = drv
    res["ui_list"] = ui.list_people("", "facts", "", "", 0, 50)
    person = ui.get_person(G)
    res["ui_person"] = {k: person[k] for k in ("facts", "top_entities", "last_activity", "name")}
    res["ui_person"]["facts"].sort()                    # the query has no ORDER BY: scan order differs

    import entity_merge as em
    groups = em.find_dup_entities(drv, G)
    res["dups"] = [(g["name"], g["node_uuids"], g["edge_counts"]) for g in groups]
    res["merges"] = [em.merge_group(drv, g, write=True) for g in groups]
    for m in res["merges"]:
        m.pop("dry_run", None)
    res["dups_after"] = len(em.find_dup_entities(drv, G))

    import consolidate as co
    out = co.consolidate(drv, group_id=G, threshold=0.9, write=True)
    res["consolidate"] = {k: out[k] for k in ("clusters", "facts_consolidated", "namespaces")}
    res["consolidate_again"] = co.consolidate(drv, group_id=G, threshold=0.9, write=True)["facts_consolidated"]

    sal = _load("scripts/salience.py", "salience")
    sal.compute_and_store_salience(uri, USER, PASSWORD, G, datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())

    res["graph"] = dump(drv)
    res["seconds"] = round(time.monotonic() - t0, 2)
    drv.close()
    return res


def main(argv: list[str]) -> int:
    targets = [a.split("=", 1) for a in argv if "=" in a]
    if len(targets) != 2:
        print(__doc__)
        return 2
    results = {}
    for backend, uri in targets:
        try:
            results[backend] = run(backend, uri)
        except Exception as exc:  # noqa: BLE001
            print(f"{backend}: ERROR {type(exc).__name__}: {exc}")
            return 1
        print(f"{backend}: ok in {results[backend]['seconds']}s — "
              f"{len(results[backend]['graph']['nodes'])} nodes, {len(results[backend]['graph']['edges'])} edges")
    (a, ra), (b, rb) = results.items()
    bad = 0
    for k in ra:
        if k == "seconds":
            continue
        if k == "graph":
            only = [(x, sorted(set(ra[k][part]) - set(rb[k][part])), sorted(set(rb[k][part]) - set(ra[k][part])))
                    for part in ("nodes", "edges") for x in [part]]
            if any(oa or ob for _, oa, ob in only):
                bad += 1
                for part, oa, ob in only:
                    for row in oa:
                        print(f"DIFF graph {part} only on {a}: {row}")
                    for row in ob:
                        print(f"DIFF graph {part} only on {b}: {row}")
            else:
                print(f"same graph ({len(ra[k]['nodes'])} nodes, {len(ra[k]['edges'])} edges)")
        elif json.dumps(ra[k], sort_keys=True, default=str) != json.dumps(rb[k], sort_keys=True, default=str):
            bad += 1
            print(f"DIFF {k}:\n  {a}: {json.dumps(ra[k], ensure_ascii=False, default=str)[:1500]}\n"
                  f"  {b}: {json.dumps(rb[k], ensure_ascii=False, default=str)[:1500]}")
        else:
            print(f"same {k}")
    print("RESULT:", "identical" if not bad else f"{bad} differences")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
