#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Remove chosen Gmail episodes from the graph, reversibly: export, delete, restore.

Run in the graph-tools container (it has the Bolt driver and NEO4J_URI / NEO4J_USER /
NEO4J_PASSWORD); gmail-importer/recheck_vault.py copies it in and calls it.

    prune_episodes.py count   --plan PLAN                  how many episodes the plan names
    prune_episodes.py delete  --plan PLAN --backup FILE    export them, then delete them
    prune_episodes.py restore --backup FILE                put back what a delete exported

PLAN is {"alone": [{group_id, day, account}], "shared": [...]}: the Gmail feeder writes one episode
per correspondent (group_id gmail_<address>) and day, named "… · <day>" (" (n/m)" when the day was
split), with "(account: <address>)" in its source description. Only "alone" is ever deleted.

What a delete removes is what graphiti's own remove_episode removes, for the whole set at once: the
episodes; the facts (RELATES_TO) an episode created (its first episode); the entities that no other
episode mentions. Every removed node and relationship is written to the backup first, with all its
properties, so restore can put them back as they were. The last line of output is JSON.
"""
import argparse
import datetime as _dt
import json
import os
import re
import sys

_DAY_RE = re.compile(r" · (\d{4}-\d\d-\d\d)(?: \((?:cont\.)?\s*(?:\d+/\d+)?\))?$")
_ACCOUNT_RE = re.compile(r"\(account: ([^)]+)\)")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def episode_key(name, source_description):
    """(day, account) of a Gmail episode from its name and source description, or None."""
    m = _DAY_RE.search(name or "")
    a = _ACCOUNT_RE.search(source_description or "")
    return (m.group(1), a.group(1)) if m and a else None


def select(rows, plan):
    """The episode uuids the plan names. rows: [{uuid, group_id, name, source_description}]."""
    want = {(p["group_id"], p["day"], p["account"]) for p in plan}
    out = []
    for r in rows:
        k = episode_key(r["name"], r["source_description"])
        if k and (r["group_id"], *k) in want:
            out.append(r["uuid"])
    return out


# ---------- values <-> JSON (dates keep their type) ----------
def to_json(v):
    if isinstance(v, (list, tuple)):
        return [to_json(x) for x in v]
    if isinstance(v, dict):
        return {k: to_json(x) for k, x in v.items()}
    if hasattr(v, "to_native"):                       # neo4j.time.DateTime / Date / Time
        v = v.to_native()
    if isinstance(v, _dt.datetime):
        return {"$dt": v.isoformat()}
    if isinstance(v, _dt.date):
        return {"$date": v.isoformat()}
    return v


def from_json(v):
    if isinstance(v, list):
        return [from_json(x) for x in v]
    if isinstance(v, dict):
        if set(v) == {"$dt"}:
            return _dt.datetime.fromisoformat(v["$dt"])
        if set(v) == {"$date"}:
            return _dt.date.fromisoformat(v["$date"])
        return {k: from_json(x) for k, x in v.items()}
    return v


# ---------- the graph ----------
def _driver():
    from neo4j import GraphDatabase
    return GraphDatabase.driver(os.environ["NEO4J_URI"],
                                auth=(os.environ.get("NEO4J_USER", ""), os.environ.get("NEO4J_PASSWORD", "")))


def _episodes(s, plan):
    gids = sorted({p["group_id"] for p in plan})
    rows = []
    for i in range(0, len(gids), 500):
        rows += [dict(r) for r in s.run(
            "MATCH (e:Episodic) WHERE e.group_id IN $g "
            "RETURN e.uuid AS uuid, e.group_id AS group_id, e.name AS name, "
            "e.source_description AS source_description", g=gids[i:i + 500])]
    return select(rows, plan)


def count(plan):
    with _driver() as d, d.session() as s:
        return {"alone": len(_episodes(s, plan.get("alone", []))), "shared": len(_episodes(s, plan.get("shared", [])))}


def _node(n):
    return {"t": "node", "labels": sorted(n.labels), "props": to_json(dict(n))}


def _rel(r, start_uuid, end_uuid, start_labels, end_labels):
    return {"t": "rel", "type": r.type, "props": to_json(dict(r)), "start": start_uuid, "end": end_uuid,
            "start_label": "Episodic" if "Episodic" in start_labels else "Entity",
            "end_label": "Episodic" if "Episodic" in end_labels else "Entity"}


def delete(plan, backup):
    with _driver() as d, d.session() as s:
        eps = _episodes(s, plan.get("alone", []))
        if not eps:
            return {"episodes": 0, "entities": 0, "facts": 0}
        # entities no episode outside the set mentions
        orphans = [r["u"] for r in s.run(
            "MATCH (e:Episodic)-[:MENTIONS]->(n:Entity) WHERE e.uuid IN $eps WITH DISTINCT n "
            "OPTIONAL MATCH (o:Episodic)-[:MENTIONS]->(n) WHERE NOT o.uuid IN $eps "
            "WITH n, count(o) AS others WHERE others = 0 RETURN n.uuid AS u", eps=eps)]
        # facts an episode of the set created (graphiti: the first of their episodes)
        facts = [r["u"] for r in s.run(
            "MATCH (e:Episodic) WHERE e.uuid IN $eps UNWIND coalesce(e.entity_edges, []) AS fu "
            "MATCH ()-[f:RELATES_TO {uuid: fu}]->() WHERE f.episodes[0] IN $eps RETURN DISTINCT f.uuid AS u",
            eps=eps)]
        gone = set(eps) | set(orphans)
        seen = set()
        with open(backup, "w", encoding="utf-8") as out:
            for label, uuids in (("Episodic", eps), ("Entity", orphans)):
                for i in range(0, len(uuids), 500):
                    for r in s.run(f"MATCH (n:{label}) WHERE n.uuid IN $u RETURN n", u=uuids[i:i + 500]):
                        out.write(json.dumps(_node(r["n"]), ensure_ascii=False) + "\n")
            # every relationship touching a removed node, and the removed facts between kept entities
            for label, uuids in (("Episodic", eps), ("Entity", orphans)):
                for i in range(0, len(uuids), 500):
                    for r in s.run(f"MATCH (n:{label})-[x]-(m) WHERE n.uuid IN $u "
                                   "RETURN x, startNode(x) AS a, endNode(x) AS b", u=uuids[i:i + 500]):
                        if r["x"].element_id in seen:
                            continue
                        seen.add(r["x"].element_id)
                        out.write(json.dumps(_rel(r["x"], r["a"]["uuid"], r["b"]["uuid"], r["a"].labels,
                                                  r["b"].labels), ensure_ascii=False) + "\n")
            for i in range(0, len(facts), 500):
                for r in s.run("MATCH (a)-[x:RELATES_TO]->(b) WHERE x.uuid IN $u RETURN x, a, b", u=facts[i:i + 500]):
                    if r["x"].element_id in seen or r["a"]["uuid"] in gone or r["b"]["uuid"] in gone:
                        continue
                    seen.add(r["x"].element_id)
                    out.write(json.dumps(_rel(r["x"], r["a"]["uuid"], r["b"]["uuid"], r["a"].labels,
                                              r["b"].labels), ensure_ascii=False) + "\n")
        # delete only once the backup is complete
        for i in range(0, len(facts), 500):
            s.run("MATCH ()-[x:RELATES_TO]->() WHERE x.uuid IN $u DELETE x", u=facts[i:i + 500]).consume()
        for label, uuids in (("Entity", orphans), ("Episodic", eps)):
            for i in range(0, len(uuids), 500):
                s.run(f"MATCH (n:{label}) WHERE n.uuid IN $u DETACH DELETE n", u=uuids[i:i + 500]).consume()
        return {"episodes": len(eps), "entities": len(orphans), "facts": len(facts), "backup": backup}


def restore(backup):
    nodes, rels = [], []
    for line in open(backup, encoding="utf-8"):
        r = json.loads(line)
        (nodes if r["t"] == "node" else rels).append(r)
    with _driver() as d, d.session() as s:
        for n in nodes:
            labels = [x for x in n["labels"] if _NAME_RE.match(x)]
            props = from_json(n["props"])
            s.run(f"MERGE (n:{labels[0]} {{uuid: $u}}) SET n = $p" + "".join(f" SET n:{x}" for x in labels[1:]),
                  u=props["uuid"], p=props).consume()
        for r in rels:
            if not all(_NAME_RE.match(x) for x in (r["type"], r["start_label"], r["end_label"])):
                continue
            s.run(f"MATCH (a:{r['start_label']} {{uuid: $s}}), (b:{r['end_label']} {{uuid: $e}}) "
                  f"CREATE (a)-[x:{r['type']}]->(b) SET x = $p", s=r["start"], e=r["end"],
                  p=from_json(r["props"])).consume()
    return {"nodes": len(nodes), "rels": len(rels)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["count", "delete", "restore"])
    ap.add_argument("--plan")
    ap.add_argument("--backup")
    a = ap.parse_args(argv)
    if a.cmd == "restore":
        out = restore(a.backup)
    else:
        plan = json.load(open(a.plan, encoding="utf-8"))
        out = count(plan) if a.cmd == "count" else delete(plan, a.backup)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
