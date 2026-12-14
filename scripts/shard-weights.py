#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Refresh tests/shard-weights.json from the times one CI run measured.

    shard-weights.py --run RUN_ID [--repo OWNER/NAME]

Each unit-test shard of .github/workflows/test.yml uploads what its test files took (tests/conftest.py,
$SHARD_DURATIONS) as the artifact shard-durations-py<version>-<i>-of-<n>. This downloads one run's, takes each file's
longest time over the Pythons, and writes it as the file's weight. A file the run did not measure keeps its weight, a
file that no longer exists loses it, and one that took under a second is left out (it counts 1 s). Only a run of a
push or of the nightly schedule counts, never a pull request's (a pull request may run a subset or one Python), and
only when every shard of a Python wrote its times: a shard cut off at the job's timeout measured nothing."""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEIGHTS = os.path.join(ROOT, "tests", "shard-weights.json")
NAME = re.compile(r"^shard-durations-py(?P<python>[0-9.]+)-(?P<i>[0-9]+)-of-(?P<n>[0-9]+)$")
EVENTS = {"push", "schedule", "workflow_dispatch"}


class Refused(Exception):
    pass


def check_run(run):
    """The run's `gh run view --json event,status,headBranch` must be a finished push or scheduled run."""
    if run.get("event") not in EVENTS:
        raise Refused(f"a {run.get('event')} run: only a push or a scheduled run measures the whole suite")
    if run.get("status") != "completed":
        raise Refused(f"the run is {run.get('status')}, not completed")


def merge(artifacts):
    """{artifact name: {file: seconds}} -> {file: longest seconds}; refused unless every shard of each Python is there."""
    shards = {}
    for name in artifacts:
        m = NAME.match(name)
        if not m:
            raise Refused(f"not a shard's times: {name}")
        shards.setdefault((m["python"], int(m["n"])), set()).add(int(m["i"]))
    if not shards:
        raise Refused("the run has no shard-durations artifacts")
    for (python, n), got in sorted(shards.items()):
        missing = sorted(set(range(1, n + 1)) - got)
        if missing:
            raise Refused(f"python {python}: no times from shard(s) {', '.join(f'{i}/{n}' for i in missing)}")
    out = {}
    for times in artifacts.values():
        for f, s in times.items():
            out[f] = max(out.get(f, 0.0), float(s))
    return out


def render(old, measured, files):
    """The new tests/shard-weights.json text: measured files at their time (under 1 s left out), the rest as they were,
    files that are gone dropped."""
    files = set(files)
    new = {f: w for f, w in old.items() if f in files and f not in measured}
    new.update({f: round(s, 1) for f, s in measured.items() if f in files and s >= 1.0})
    return "{\n" + ",\n".join(f"{json.dumps(f)}: {json.dumps(float(new[f]))}" for f in sorted(new)) + "\n}\n"


def _gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run", required=True, help="the id of a finished push or nightly run of test.yml")
    ap.add_argument("--repo", default="jagajaga/suslik")
    a = ap.parse_args(argv)
    try:
        check_run(json.loads(_gh("run", "view", a.run, "-R", a.repo, "--json", "event,status,headBranch")))
        with tempfile.TemporaryDirectory() as tmp:
            _gh("run", "download", a.run, "-R", a.repo, "--pattern", "shard-durations-*", "--dir", tmp)
            artifacts = {}
            for name in sorted(os.listdir(tmp)):
                with open(os.path.join(tmp, name, "shard-durations.json"), encoding="utf-8") as f:
                    artifacts[name] = json.load(f)
        measured = merge(artifacts)
    except Refused as e:
        print(f"shard-weights: {e}", file=sys.stderr)
        return 1
    with open(WEIGHTS, encoding="utf-8") as f:
        old = json.load(f)
    files = [os.path.relpath(p, ROOT) for p in glob.glob(os.path.join(ROOT, "tests", "test_*.py"))]
    with open(WEIGHTS, "w", encoding="utf-8") as f:
        f.write(render(old, measured, files))
    print(f"shard-weights: {len(measured)} files measured by run {a.run}; wrote {os.path.relpath(WEIGHTS, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
