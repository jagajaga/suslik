#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One run per unit shard and head: which of a full tier's shards have passed already, for exactly its tree.

A push that needs the whole suite runs its eight shards in the fast tier, and the label full-ci on the same head runs
the same eight in the full tier (test.yml): from 14 to 17 Dec that was 332 of 1222 runner-minutes of such heads. Each
shard that passes leaves a mark in the cache, named by a hash of the tree, Python, shard, test list and weights
(scripts/ci-weights.py passed-key). This waits, on a quick runner, while the fast run of the same head still has
shards to finish, and prints the shards that have a mark:

    passed=["3.12 1/8", ...]

It decides only where a shard runs. Each shard's own job looks its mark up again and runs its tests when there is
none, so a shard that failed, was cancelled, never ran or ran for another merge tree is run, never taken as passed.
Anything unexpected here (GitHub not answering) prints what is known by then and exits 0.

Environment: GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_REF, GH_TOKEN (actions: read); HEAD_SHA, BASE_REF, PYTHONS, SHARDS,
PYTESTS and WEIGHTS (the plan's). Stdlib and gh only.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
POLL = 45               # seconds between two looks: one API call each, of the 1000 an hour the repository's runs share
LIMIT = 40 * 60         # a fast run with shards still queued after this: the rest run here
SHARD_JOB = re.compile(r"^unit tests \(python (\S+), shard ([gm]?\d+/\d+)\)$")   # the gate's "g" and "m" shards too


def passed_key(*args: str) -> str:
    spec = importlib.util.spec_from_file_location("ci_weights", os.path.join(HERE, "ci-weights.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.passed_key(*args)


def api(path: str) -> dict:
    r = subprocess.run(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"], check=True, capture_output=True,
                       text=True, timeout=60)
    return json.loads(r.stdout)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def marks(refs: list[str]) -> set[str]:
    """The marks this run's shards can read: its own pull request's and its base's."""
    out: set[str] = set()
    for ref in refs:
        page = 1
        while True:
            got = api(f"actions/caches?key=unit-passed-&ref={ref}&per_page=100&page={page}")["actions_caches"]
            out |= {c["key"] for c in got}
            if len(got) < 100:
                break
            page += 1
    return out


def shards_of(run: int) -> dict[str, dict]:
    """{"3.12 1/8": the job} of a run's unit shards."""
    jobs = api(f"actions/runs/{run}/jobs?per_page=100")["jobs"]
    return {f"{m[1]} {m[2]}": j for j in jobs if (m := SHARD_JOB.match(j["name"]))}


def other_run(want: dict[str, str]) -> int | None:
    """The unfinished run of the same head that runs the same shards, when its merge can be of the same base."""
    base_at = int(git("log", "-1", "--format=%ct", "HEAD^1"))
    runs = api(f"actions/workflows/test.yml/runs?event=pull_request&head_sha={os.environ['HEAD_SHA']}&per_page=20")
    for run in runs["workflow_runs"]:
        created = dt.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).timestamp()
        # the base moved after that run began: it tests another merge, whose marks are not this one's
        if str(run["id"]) == os.environ["GITHUB_RUN_ID"] or run["status"] == "completed" or created < base_at:
            continue
        if set(want) <= set(shards_of(run["id"])):
            return run["id"]
    return None


def wait(want: dict[str, str], sleep=time.sleep, now=time.monotonic) -> list[str]:
    """The shards of `want` ({name: its mark's key}) that have passed, once no other run is still at them."""
    mine = os.environ["GITHUB_REF"]
    have: set[str] = set()
    try:
        have = marks([mine, f"refs/heads/{os.environ['BASE_REF']}"])
        run = None if set(want.values()) <= have else other_run(want)
        end = now() + LIMIT
        finished, unmarked = 0, set()
        while run is not None:
            jobs = {k: j for k, j in shards_of(run).items() if k in want}
            done = [k for k, j in jobs.items() if j["status"] == "completed"]
            if len(done) > finished or unmarked:
                finished = len(done)
                have |= marks([mine])
            before, unmarked = unmarked, {k for k in done if jobs[k]["conclusion"] == "success" and want[k] not in have}
            if before & unmarked:       # two looks: the list of marks can lag a moment behind the job
                print("that run's shards passed for another tree or other weights: not waiting", file=sys.stderr)
                break
            if len(done) == len(jobs) and not unmarked:
                break
            if now() >= end:
                print("still not finished: the rest run here", file=sys.stderr)
                break
            print(f"run {run}: {len(done)} of {len(jobs)} shards finished", file=sys.stderr)
            sleep(POLL)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        print(f"GitHub did not answer ({e}): what is not known to have passed runs", file=sys.stderr)
    return sorted(k for k, key in want.items() if key in have)


def main() -> int:
    env = os.environ
    tree = git("rev-parse", "HEAD^{tree}")
    want = {f"{py} {shard}": passed_key(tree, py, shard, env.get("PYTESTS", ""), env.get("WEIGHTS", ""))
            for py in json.loads(env["PYTHONS"]) for shard in json.loads(env["SHARDS"])}
    print("passed=" + json.dumps(wait(want)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
