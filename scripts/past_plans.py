#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Past plans, the model's side: sorts facts dated ahead of when they were said, whose day has passed, into plans
that are over and lasting facts (past-plans.sh; graph-tools/past_plans.py reads them and writes the answers).

The graph's model (GRAPH_LLM_*; PAST_PLANS_MODEL overrides the model) gets the facts in batches of
PAST_PLANS_BATCH (40), numbered, each with the day it is dated and the day it was first said, and answers per fact
"over", "lasting" or "unsure". What it writes is checked, not trusted: an answer for a number it was not given, a
verdict outside the three, or a fact answered twice is dropped, and a fact with no valid answer is simply asked
again next run. "unsure" writes nothing to the graph; the fact is left out of the requests for
PAST_PLANS_UNSURE_DAYS (30) and then asked again.

With GRAPH_LLM_PROVIDER=claude-subscription every call goes through the feeders' client and cap
(scripts/memory_consolidate.complete): it counts toward their weekly share and stops, keeping what was decided, the
moment the cap pauses them.

State ($MYBOT_STATE_DIR/past-plans/state.json, private): the unsure facts and when, and running totals.

    past_plans.py request                        the request for graph-tools/past_plans.py candidates, on stdout
    past_plans.py decide --candidates FILE       ask the model; decisions (one JSON line each) on stdout
    past_plans.py record --applied JSON          add the graph's counts to the totals; prints the RESULT line
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import memory_consolidate as C  # noqa: E402  (the graph's model, the cap, the private state file)

STATE_VERSION = 1
VERDICTS = ("over", "lasting", "unsure")
MAX_WHY = 200
MAX_FACT = 500
ID_RE = re.compile(r"^\d{1,4}$")

SYSTEM = (
    "You sort facts from a personal memory. Each fact was extracted from the owner's messages and is dated to a day "
    "AFTER the day it was first said, and that day has now passed. Decide for each one:\n"
    "- \"over\": a plan, appointment, trip, meeting, event, deadline, delivery, booking or other one-off thing "
    "planned for that day. Its day has passed, so it is history now, whatever happened.\n"
    "- \"lasting\": a state that began on that day and normally still holds afterwards: a new job, a move to a new "
    "home, a marriage, a membership, a subscription, an ongoing project, a relationship, a contract.\n"
    "- \"unsure\": the fact alone does not tell which.\n"
    "Judge only from the text and dates given; never guess beyond them. A state that clearly has its own end on or "
    "near that day (a one-week stay that started then, a single shift) is \"over\" once that day has passed only if "
    "the text says it was that short; otherwise prefer \"unsure\".\n"
    "Reply with JSON only: {\"items\": [{\"id\": \"1\", \"verdict\": \"over\", \"why\": \"a flight on that day\"}]}, "
    "one item per fact, \"why\" in at most ten English words, naming the kind of thing, never people's names."
)


def state_path(env=None) -> Path:
    env = env if env is not None else os.environ
    if env.get("PAST_PLANS_STATE"):
        return Path(env["PAST_PLANS_STATE"])
    base = env.get("MYBOT_STATE_DIR") or os.path.join(env.get("HOME") or "~", ".local", "state", "suslik")
    return Path(os.path.expanduser(base)) / "past-plans" / "state.json"


def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict) or st.get("version") != STATE_VERSION:
        st = {"version": STATE_VERSION}
    if not isinstance(st.get("unsure"), dict):
        st["unsure"] = {}
    if not isinstance(st.get("totals"), dict):
        st["totals"] = {}
    return st


def count(st: dict, key: str, n: int = 1) -> None:
    st["totals"][key] = int(st["totals"].get(key) or 0) + int(n)


def save_state(path: Path, st: dict) -> None:
    C.save_state(path, st)              # atomic, 0600 in a 0700 directory


def request(st: dict, want: int, unsure_days: float, now: float) -> dict:
    """Facts answered "unsure" within unsure_days stay out; older ones are asked again (and forgotten here)."""
    old = now - unsure_days * 86400
    st["unsure"] = {u: t for u, t in st["unsure"].items() if isinstance(t, (int, float)) and t >= old}
    return {"want": int(want), "skip": sorted(st["unsure"])}


def read_candidates(path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("uuid"), str) and row.get("day"):
                out.append(row)
    return out


def prompt(batch: list[dict]) -> str:
    lines = ["Facts (id · dated · first said · fact):"]
    for i, c in enumerate(batch, 1):
        text = " ".join(str(c.get("fact") or c.get("name") or "").split())[:MAX_FACT]
        lines.append(f"[{i}] dated {c['day']} · said {c.get('said') or 'unknown'} · {text}")
    return "\n".join(lines)


def check(answer: str, batch: list[dict]) -> tuple[list[dict], int]:
    """(decisions, dropped): only answers for the ids given, with a known verdict, each id once."""
    try:
        data = json.loads(_json_part(answer))
    except ValueError:
        return [], len(batch)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], len(batch)
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict):
            continue
        i, v = str(it.get("id", "")).strip(), it.get("verdict")
        if not ID_RE.match(i) or not 1 <= int(i) <= len(batch) or v not in VERDICTS or i in seen:
            continue
        seen.add(i)
        why = it.get("why") if isinstance(it.get("why"), str) else ""
        out.append({"uuid": batch[int(i) - 1]["uuid"], "verdict": v, "why": " ".join(why.split())[:MAX_WHY]})
    return out, len(batch) - len(out)


def _json_part(answer: str) -> str:
    """The JSON in a reply that may wrap it in a code fence or a sentence."""
    s = (answer or "").strip()
    a, b = s.find("{"), s.rfind("}")
    return s[a:b + 1] if a >= 0 and b > a else s


def decide(st: dict, cands: list[dict], ask, batch_size: int, now: float, save, out, log) -> tuple[int, str | None]:
    """Asks the model batch by batch; writes over/lasting decisions to out, keeps unsure ones in the state.
    (facts decided, why it stopped)."""
    done = 0
    for i in range(0, len(cands), batch_size):
        batch = cands[i:i + batch_size]
        try:
            answer = ask(prompt(batch))
        except C.Paused as exc:
            return done, f"paused by the subscription cap: {exc}"
        except Exception as exc:  # noqa: BLE001 — the batch is asked again next run
            log(f"  ! batch {i // batch_size + 1}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        decisions, dropped = check(answer, batch)
        count(st, "dropped", dropped)
        for d in decisions:
            if d["verdict"] == "unsure":
                st["unsure"][d["uuid"]] = now
                count(st, "unsure")
            else:
                out.write(json.dumps({"uuid": d["uuid"], "verdict": d["verdict"], "why": d["why"]}) + "\n")
                out.flush()
        save()
        done += len(decisions)
    return done, None


def llm_config(env=None) -> dict:
    env = env if env is not None else os.environ
    cfg = C.llm_config(env)
    model = env.get("PAST_PLANS_MODEL") or C.settings.get("PAST_PLANS_MODEL") or ""
    if model:
        cfg["model"] = model
    elif env.get("MEMORY_CONSOLIDATE_MODEL") or C.settings.get("MEMORY_CONSOLIDATE_MODEL"):
        # the consolidation's own model override is not this job's: back to the graph's model
        cfg["model"] = env.get("GRAPH_LLM_MODEL") or C.settings.get("GRAPH_LLM_MODEL") or ""
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="past_plans")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("request")
    d = sub.add_parser("decide")
    d.add_argument("--candidates", required=True)
    r = sub.add_parser("record")
    r.add_argument("--applied", required=True)
    args = ap.parse_args(argv)
    path = state_path()
    st = load_state(path)
    now = time.time()
    if args.cmd == "request":
        req = request(st, int(C._get("PAST_PLANS_PASS", "400")), float(C._get("PAST_PLANS_UNSURE_DAYS", "30")), now)
        save_state(path, st)
        json.dump(req, sys.stdout)
        return 0
    if args.cmd == "record":
        try:
            got = json.loads(args.applied)
        except ValueError:
            got = {}
        got = got if isinstance(got, dict) else {}
        for k, n in got.items():
            if isinstance(k, str) and isinstance(n, int):
                count(st, k, n)
        save_state(path, st)
        n = int(got.get("over") or 0) + int(got.get("lasting") or 0)
        t = st["totals"]
        print(f"past-plans: {got.get('over', 0)} over, {got.get('lasting', 0)} lasting, {got.get('gone', 0)} changed "
              f"meanwhile; totals {t.get('over', 0)} over, {t.get('lasting', 0)} lasting, {len(st['unsure'])} unsure")
        if n:
            print(f"RESULT {n} fact")
        return 0
    cands = read_candidates(args.candidates)
    cfg = llm_config()

    def ask(user):
        return C.complete(cfg, SYSTEM, user, max_tokens=4000)

    def log(msg):
        print(msg, file=sys.stderr)

    done, stop = decide(st, cands, ask, max(1, int(C._get("PAST_PLANS_BATCH", "40"))), now,
                        lambda: save_state(path, st), sys.stdout, log)
    save_state(path, st)
    log(f"past-plans: {done} of {len(cands)} facts answered" + (f"; stopped: {stop}" if stop else ""))
    return 3 if stop else 0


if __name__ == "__main__":
    raise SystemExit(main())
