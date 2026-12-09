#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Past plans, the graph's side (no AI): the facts to sort and the answers written back (past-plans.sh).

A past plan is a fact still current that was dated ahead of the first message that said it, and whose day has passed
(graphs_api's health.history.pastPlans counts them: "we fly to Golvik on the 3rd", said on the 1st). Some are plans
that are over (the flight); others are lasting facts that began that day ("she starts at the clinic on Monday").
The model tells which (scripts/past_plans.py); this module only reads the candidates and writes its answers:

  * over: the fact ends on its own day (invalid_at = valid_at, valid_at kept): history, never current again;
  * lasting: date_ok = true, the mark the owner's "Keep as is" sets: it is not asked about again.

Both record who decided (past_by = "ai-plan" / "ai-lasting", past_why, past_checked_at), so one query undoes them:
    MATCH ()-[e:RELATES_TO]->() WHERE e.past_by = 'ai-plan' SET e.invalid_at = null
    MATCH ()-[e:RELATES_TO]->() WHERE e.past_by = 'ai-lasting' SET e.date_ok = null
Each write is guarded: it changes a fact only while it is still a candidate (no end, not marked fine), so an answer
never overrides the owner's own fix made in between.

    past_plans.py candidates     stdin {"want": N, "skip": [uuid, ...]} -> one JSON fact per line on stdout
    past_plans.py apply          stdin: one decision per line {"uuid", "verdict": "over"|"lasting", "why"}
                                 -> {"over": n, "lasting": n, "gone": n} on stdout
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

# the same window as graphs_api.PAST_PLAN_YEARS: older history is left as it is
PAST_PLAN_YEARS = 10
MAX_WANT = 2000
MAX_WHY = 200
UUID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$")
VERDICTS = ("over", "lasting")

# graphs_api._history's pastPlans, listed instead of counted (most recent first: the ones he is likeliest to see)
CANDIDATES = (
    "MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) WHERE e.invalid_at IS NULL AND e.valid_at IS NOT NULL "
    "AND e.valid_at < $now AND e.valid_at > $ahead AND coalesce(e.date_ok, false) = false "
    "AND NOT e.uuid IN $skip "
    "UNWIND e.episodes AS ep MATCH (x:Episodic {uuid: ep}) "
    "WITH e, a, b, min(x.valid_at) AS said "
    "WHERE said IS NOT NULL AND e.valid_at > said + duration({day: 1}) "
    "RETURN e.uuid AS uuid, e.fact AS fact, e.name AS name, a.name AS a, b.name AS b, "
    "e.valid_at AS valid, said ORDER BY valid DESC LIMIT $k")

STILL_CANDIDATE = "e.invalid_at IS NULL AND e.valid_at IS NOT NULL AND coalesce(e.date_ok, false) = false"
WRITE = {
    "over": ("MATCH ()-[e:RELATES_TO {uuid: $u}]->() WHERE " + STILL_CANDIDATE + " "
             "SET e.invalid_at = e.valid_at, e.past_by = 'ai-plan', e.past_why = $why, e.past_checked_at = $now "
             "RETURN count(e) AS n"),
    "lasting": ("MATCH ()-[e:RELATES_TO {uuid: $u}]->() WHERE " + STILL_CANDIDATE + " "
                "SET e.date_ok = true, e.past_by = 'ai-lasting', e.past_why = $why, e.past_checked_at = $now "
                "RETURN count(e) AS n"),
}


def _day(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "to_native"):
        v = v.to_native()
    if hasattr(v, "isoformat"):
        return v.isoformat()[:10]
    return str(v)[:10]


def candidates(driver, want: int, skip, now: datetime) -> list[dict]:
    want = max(0, min(int(want), MAX_WANT))
    if not want:
        return []
    skip = sorted({u for u in (skip or []) if isinstance(u, str) and UUID_RE.match(u)})
    with driver.session() as s:
        rows = s.run(CANDIDATES, now=now, ahead=now - timedelta(days=PAST_PLAN_YEARS * 365), skip=skip,
                     k=want).data()
    return [{"uuid": r["uuid"], "fact": r.get("fact") or "", "name": r.get("name") or "",
             "a": r.get("a") or "", "b": r.get("b") or "", "day": _day(r.get("valid")), "said": _day(r.get("said"))}
            for r in rows if r.get("uuid")]


def parse_decisions(lines) -> list[dict]:
    """Decisions the host step wrote; anything malformed is dropped, never guessed at."""
    out, seen = [], set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        u, v = d.get("uuid"), d.get("verdict")
        if not isinstance(u, str) or not UUID_RE.match(u) or v not in VERDICTS or u in seen:
            continue
        seen.add(u)
        why = d.get("why") if isinstance(d.get("why"), str) else ""
        out.append({"uuid": u, "verdict": v, "why": why.strip()[:MAX_WHY]})
    return out


def apply(driver, decisions: list[dict], now: datetime) -> dict:
    counts = {"over": 0, "lasting": 0, "gone": 0}
    with driver.session() as s:
        for d in decisions:
            n = s.run(WRITE[d["verdict"]], u=d["uuid"], why=d["why"], now=now).single()["n"]
            counts[d["verdict"] if n else "gone"] += 1
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="past_plans")
    ap.add_argument("cmd", choices=("candidates", "apply"))
    args = ap.parse_args(argv)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import engine as E
    driver = E.from_env().driver
    now = datetime.now(timezone.utc)
    if args.cmd == "candidates":
        try:
            req = json.load(sys.stdin)
        except ValueError:
            req = {}
        req = req if isinstance(req, dict) else {}
        rows = candidates(driver, req.get("want") or 0, req.get("skip") or [], now)
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        print(f"past_plans: {len(rows)} candidates", file=sys.stderr)
        return 0
    counts = apply(driver, parse_decisions(sys.stdin), now)
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
