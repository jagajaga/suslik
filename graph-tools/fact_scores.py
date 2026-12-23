#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""How much each fact matters, the graph's side (no AI): the facts to score and the scores written back (fact-scores.sh).

A score is the fact's own `importance`, 1 (nobody would ask) to 5 (who someone is to the owner, home, family, job);
scripts/score_facts.py says what each means and asks the model. The searches show the facts that matter first
(important_first); a low score never removes a fact, and a fact with no score yet counts as one that matters.
A call record (the call log's import: CALLED, MISSED_CALL and its kinds) is 1 with no model.

One query undoes it all:  MATCH ()-[e:RELATES_TO]->() SET e.importance = null

    fact_scores.py candidates     stdin {"want": N} -> one JSON fact per line on stdout, newest first
    fact_scores.py apply          stdin: one score per line {"uuid", "score"} -> {"scored": n, "gone": n} on stdout
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

MAX_WANT = 5000
WRITE_ROWS = 1000
SCORES = (1, 2, 3, 4, 5)
UUID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$")

OPEN = "e.importance IS NULL"          # a replaced fact too: the searches show it as history
CALL = "(e.name = 'CALLED' OR e.name STARTS WITH 'MISSED_CALL')"
CALLS = f"MATCH ()-[e:RELATES_TO]->() WHERE {OPEN} AND {CALL} SET e.importance = 1 RETURN count(e) AS n"
CANDIDATES = (f"MATCH ()-[e:RELATES_TO]->() WHERE {OPEN} AND e.fact IS NOT NULL "
              "RETURN e.uuid AS uuid, e.fact AS fact ORDER BY e.created_at DESC LIMIT $k")
WRITE = ("UNWIND $rows AS r MATCH ()-[e:RELATES_TO {uuid: r.uuid}]->() WHERE e.importance IS NULL "
         "SET e.importance = r.score RETURN count(e) AS n")


UNIMPORTANT = 3             # a fact whose `importance` is below this matters little
BEST_KEPT = 5               # one in this many places goes to the best matches, whatever their score
LITTLE_LAST = f"CASE WHEN e.importance < {UNIMPORTANT} THEN 1 ELSE 0 END"      # in an ORDER BY
IMPORTANT_POOL = 3          # matches read for each fact shown, so that one that matters is among them
POOL_MAX = 150


def important_first(rows: list[dict], limit: int, key: str = "importance") -> list[dict]:
    """`limit` of `rows` (best match first): the facts that matter first, then the rest, each in the order they came.
    A fact with no score yet matters. The best matches keep their place in the pick even when they matter little, so
    a question about just such a fact still finds it."""
    def little(r):
        n = r.get(key)
        return n is not None and n < UNIMPORTANT
    kept = max(1, limit // BEST_KEPT)
    pick = rows[:kept] + sorted(rows[kept:], key=little)[:max(0, limit - kept)]
    return sorted(pick[:limit], key=little)


def candidates(driver, want) -> list[dict]:
    want = max(0, min(int(want), MAX_WANT))
    if not want:
        return []
    with driver.session() as s:
        s.run(CALLS).single()
        rows = s.run(CANDIDATES, k=want).data()
    return [{"uuid": r["uuid"], "fact": r["fact"]} for r in rows if UUID_RE.match(str(r.get("uuid") or ""))]


def parse_scores(lines) -> list[dict]:
    """The scores the host step wrote; anything malformed is dropped, never guessed at."""
    out = {}
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        u, n = d.get("uuid"), d.get("score")
        if isinstance(u, str) and UUID_RE.match(u) and type(n) is int and n in SCORES:
            out.setdefault(u, n)
    return [{"uuid": u, "score": n} for u, n in out.items()]


def apply(driver, scores: list[dict]) -> dict:
    done = 0
    with driver.session() as s:
        for i in range(0, len(scores), WRITE_ROWS):
            done += s.run(WRITE, rows=scores[i:i + WRITE_ROWS]).single()["n"]
    return {"scored": done, "gone": len(scores) - done}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fact_scores")
    ap.add_argument("cmd", choices=("candidates", "apply"))
    args = ap.parse_args(argv)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import engine as E
    driver = E.from_env().driver
    if args.cmd == "candidates":
        rows = candidates(driver, json.load(sys.stdin).get("want") or 0)
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        print(f"fact_scores: {len(rows)} candidates", file=sys.stderr)
        return 0
    print(json.dumps(apply(driver, parse_scores(sys.stdin))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
