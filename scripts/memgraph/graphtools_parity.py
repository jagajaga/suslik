#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools on two backends, same inputs: do the answers agree, and how fast is each?

    graphtools_parity.py neo4j=bolt://neo4j:7687 memgraph=bolt://mg-stage:7687 [--people 8] [--seed 7]
                         [--topics "Berlin,Берлин;doctor,врач"] [--show] [--save out.json]
    graphtools_parity.py neo4j=bolt://neo4j:7687 --save before.json      # just record the answers
    graphtools_parity.py neo4j=bolt://neo4j:7687 --baseline before.json  # against a saved run

Runs people_for, recall, relationship, about, trajectory (plain and with a kind), staleness,
verify, context_pointers and the vault-free part of ask (an empty vault: only the graph answers)
on both targets and compares the text the bot would get. Every session is opened READ-only, so
pointing it at production is safe. Inputs: --people contacts drawn with a fixed seed from the
roster (GRAPH_TOOLS_ROSTER) among those with at least 10 facts in their own chat on the first
target, and the --topics list; no personal data lives in this file. Output: one line per call
(same / differs, line overlap, both timings) and a summary; --show prints both answers of every
call that differs. --save keeps the first target's answers; --baseline compares with them, e.g.
the same graph before and after a code change. Run it in the graph-tools image, the repo as the
working directory (mount another checkout's graph-tools/ over it to run that code).

What is expected to differ between Neo4j and Memgraph:
  * full-text ranking: Lucene and Tantivy score near-ties differently, so recall/people_for may
    order and cut facts differently. fulltext_set shows the overlap of the top-200 hit sets.
  * the substring scan returns rows in each engine's storage order; with more matches than the
    limit, each engine keeps a different subset. scan_set compares ALL matches, without a limit.
  * data drift: a copy of production differs from the live graph by whatever was ingested since.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "graph-tools"))

from neo4j import READ_ACCESS  # noqa: E402

import engine as E  # noqa: E402

DEFAULT_TOPICS = "Berlin,Берлин;Riga,Рига;garden,сад;book,книга"
_TIMING = re.compile(r"\n?_\(ask: [\d.]+s\)_$")


def make_engine(backend: str, uri: str, roster: str):
    os.environ["GRAPH_BACKEND"] = backend
    eng = E.Engine(uri, os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", ""), roster,
                   people_factory=E._people_factory)
    # read-only sessions, whatever the target: graph-tools only reads
    eng.driver.session = functools.partial(eng.driver.session, default_access_mode=READ_ACCESS)
    return eng


def call(backend: str, fn):
    os.environ["GRAPH_BACKEND"] = backend          # graph_backend reads it per call
    t0 = time.monotonic()
    try:
        out = fn()
    except Exception as exc:  # noqa: BLE001
        out = f"ERROR {type(exc).__name__}: {exc}"
    if isinstance(out, list):                       # one item per line, so overlap is per item
        out = "\n".join(map(str, out))
    elif not isinstance(out, str):
        out = json.dumps(out, ensure_ascii=False, sort_keys=True, default=str)
    return _TIMING.sub("", out), time.monotonic() - t0


def lines(text: str) -> set:
    return {ln.strip() for ln in text.splitlines() if ln.strip()}


def overlap(a: str, b: str) -> float:
    la, lb = lines(a), lines(b)
    return 1.0 if not (la | lb) else len(la & lb) / len(la | lb)


def pick_people(eng, backend: str, roster_path: str, n: int, seed: int) -> list[str]:
    roster = json.load(open(roster_path, encoding="utf-8"))
    by_ns = {f"tg_{uid}": e["canonical"] for uid, e in roster.items()
             if isinstance(e, dict) and not e.get("is_group") and len(e.get("canonical") or "") >= 3}

    def counts():
        with eng.driver.session() as s:
            return {r["g"]: r["c"] for r in s.run(
                "UNWIND $gs AS g MATCH ()-[e:RELATES_TO {group_id: g}]->() RETURN g, count(e) AS c",
                gs=sorted(by_ns))}
    rich, _ = call(backend, lambda: counts())
    names = sorted({by_ns[g] for g, c in json.loads(rich).items() if c >= 10})
    return random.Random(seed).sample(names, min(n, len(names)))


def cases(people: list[str], topics: list[list[str]], refs: list[str]):
    """(tool, label, fn(engine, asker, gazetteer)); labels never contain the inputs themselves."""
    import context_reflex as cr
    out = []
    for i, t in enumerate(topics):
        out.append(("people_for", f"topic{i}", lambda e, a, g, t=t: e.people_for(t)))
        out.append(("recall", f"topic{i}", lambda e, a, g, t=t: e.recall(t)))
        out.append(("fulltext_set", f"topic{i}",
                    lambda e, a, g, t=t: sorted(r["uuid"] for r in e._fulltext_rows(t, 200))))
        out.append(("scan_set", f"topic{i}",
                    lambda e, a, g, t=t: sorted(r["uuid"] for r in e._scan_rows(t, 100000))))
    for i, p in enumerate(people):
        out.append(("about", f"person{i}", lambda e, a, g, p=p: e.about(p)))
        out.append(("trajectory", f"person{i}", lambda e, a, g, p=p: e.trajectory(p)))
        out.append(("context_pointers", f"person{i}", lambda e, a, g, p=p: cr.pointers(f"I talked to {p} today", g, e)))
        out.append(("ask", f"person{i}", lambda e, a, g, p=p: a.ask(f"what do I know about {p}?")))
    for i in range(min(4, len(people) - 1)):
        p, q = people[i], people[i + 1]
        out.append(("relationship", f"person{i}+{i + 1}", lambda e, a, g, p=p, q=q: e.relationship(p, q)))
    for i, p in enumerate(people[:len(topics)]):
        out.append(("trajectory_kind", f"person{i}/topic{i}", lambda e, a, g, p=p, i=i: e.trajectory(p, kind=topics[i][0])))
    for i, t in enumerate(topics[:2]):
        out.append(("ask", f"topic{i}", lambda e, a, g, t=t: a.ask(f"{t[0]} in 2025", terms=t)))
    out.append(("staleness", "90d", lambda e, a, g: e.staleness(90)))
    out.append(("verify", "refs", lambda e, a, g: e.verify(refs)))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("targets", nargs="+", help="backend=bolt://host:7687, twice (or once with --baseline)")
    ap.add_argument("--people", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--topics", default=DEFAULT_TOPICS)
    ap.add_argument("--show", action="store_true", help="print both answers of every differing call")
    ap.add_argument("--save", help="write the first target's answers here (JSON)")
    ap.add_argument("--baseline", help="compare the first target with answers saved by --save")
    a = ap.parse_args(argv)
    if len(a.targets) != 2 and not (len(a.targets) == 1 and (a.baseline or a.save)):
        ap.error("give two targets, or one with --baseline or --save")
    roster = os.environ.get("GRAPH_TOOLS_ROSTER", "/roster/roster.json")
    topics = [[t.strip() for t in grp.split(",") if t.strip()] for grp in a.topics.split(";") if grp.strip()]

    import ask as _ask
    import context_reflex as _cr
    gaz = _cr.build_gaz_from_roster_path(roster)
    vault = tempfile.mkdtemp()                      # empty: ask answers from the graph only
    targets = []
    for t in a.targets:
        backend, uri = t.split("=", 1)
        eng = make_engine(backend, uri, roster)
        targets.append((backend, eng, _ask.Asker(vault, engine=eng)))
    ba, ea, aa = targets[0]
    people = pick_people(ea, ba, roster, a.people, a.seed)
    # citations to verify: real refs from the first topic as the first target sees them, plus a bogus one
    refs = re.findall(r"⟦([0-9a-f-]{4,})⟧", call(ba, lambda: ea.recall(topics[0]))[0])[:10] + ["deadbeef"]
    for backend, eng, _ in targets:                 # warm caches and the registry
        call(backend, lambda e=eng: e.recall(topics[0]))
    saved = json.load(open(a.baseline, encoding="utf-8")) if a.baseline else None
    bb = "baseline" if saved is not None else targets[1][0] if len(targets) > 1 else None

    rows, answers = [], {}
    for tool, label, fn in cases(people, topics, refs):
        key = f"{tool} {label}"
        oa, ta = call(ba, lambda: fn(ea, aa, gaz))
        answers[key] = oa
        if saved is not None:
            ob, tb = saved.get(key, "<missing in baseline>"), 0.0
        elif bb is None:                            # one target, --save only
            ob, tb = oa, 0.0
        else:
            _, eb, ab = targets[1]
            ob, tb = call(bb, lambda: fn(eb, ab, gaz))
        same, ov = lines(oa) == lines(ob), overlap(oa, ob)
        rows.append({"tool": tool, "same": same, "overlap": ov, "ta": ta, "tb": tb})
        ratio = tb / ta if ta else 0.0
        flag = "  <-- >2x" if saved is None and bb and (ratio > 2 or ratio < 0.5) and max(ta, tb) > 0.05 else ""
        print(f"{tool:17} {label:16} {'same   ' if same else 'differs'} overlap={ov:4.2f}  "
              f"A={ta * 1000:7.0f}ms B={tb * 1000:7.0f}ms{flag}", flush=True)
        if a.show and not same:
            print(f"--- A ({ba}):\n{oa}\n--- B ({bb}):\n{ob}\n---")
    if a.save:
        json.dump(answers, open(a.save, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print(f"\nA = {ba}, B = {bb}. Per tool: identical / calls, mean line overlap, median ms A / B:")
    for tool in dict.fromkeys(r["tool"] for r in rows):
        rs = [r for r in rows if r["tool"] == tool]
        print(f"  {tool:17} {sum(r['same'] for r in rs):2d}/{len(rs):<2d} overlap={statistics.mean(r['overlap'] for r in rs):4.2f}"
              f"  A={statistics.median(r['ta'] for r in rs) * 1000:7.0f}ms B={statistics.median(r['tb'] for r in rs) * 1000:7.0f}ms")
    print(f"TOTAL {sum(r['same'] for r in rows)}/{len(rows)} identical, mean overlap "
          f"{statistics.mean(r['overlap'] for r in rows):.2f}")
    for _, eng, _ in targets:
        eng.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
