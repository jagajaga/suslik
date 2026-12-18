#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The unit tests' shard weights as measured: each test file's seconds in the nightly full runs.

tests/conftest.py deals the test files to the unit job's shards by their seconds, and scripts/ci-changes.py sizes
the fast tier by them. tests/shard-weights.json holds them as measured once by hand, and drifts: a new mutant file
had no weight, one weighed 165 s and ran 48 (14 Dec). So the nightly full run records every file's seconds
(PYTEST_FILE_TIMES, tests/conftest.py), and every later run deals by the median of the last three complete nights,
the json only where a file has no measured time (a new file, a fork, a laptop). One slow or partly failed night
moves no file's weight.

    ci-weights.py night DIR --expected N --out DIR     the nightly run: this night's shards' times (DIR, N files
                                                      expected) merged; with the two complete nights before it
                                                      (GitHub's API), their median: DIR/night.json, DIR/measured.json
    ci-weights.py snapshot FILE                        the plan: the measured weights to deal by (from the cache
                                                      the nightly run saved), or {} when there are none; one line
                                                      says which source the plan uses
    ci-weights.py drift MEASURED                       markdown: the files whose measured seconds are over 30% off
                                                      tests/shard-weights.json, and those it does not list
    ci-weights.py passed-key TREE PYTHON SHARD PYTESTS WEIGHTS
                                                      the unit job's mark that a shard passed (test.yml)

A run deals by one snapshot only: the plan job reads it once and hands it to every shard (SHARD_WEIGHTS, a file of
it), and the planner reads the same file.
"""

import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NIGHTS = 3            # the median of this many complete nightly runs
DRIFT = 0.30          # a file this far off the json is listed for a refresh by hand
ARTIFACT = "unit-file-times"


def merge(paths: list[str]) -> dict:
    """One run's seconds per file from its shards' files; a file timed under two Pythons, their mean."""
    seen: dict[str, list[float]] = {}
    for p in paths:
        with open(p, encoding="utf-8") as f:
            for name, s in json.load(f).items():
                seen.setdefault(name, []).append(float(s))
    return {name: round(sum(v) / len(v), 1) for name, v in sorted(seen.items())}


def median(nights: list[dict]) -> dict:
    """Each file's median over the nights that timed it, for a file timed in at least two of them; {} for fewer
    than NIGHTS nights (one night alone could be the slow one)."""
    if len(nights) < NIGHTS:
        return {}
    names = sorted({n for night in nights for n in night})
    out = {}
    for name in names:
        v = [night[name] for night in nights if name in night]
        if len(v) >= 2:
            out[name] = round(statistics.median(v), 1)
    return out


def load(path: str) -> dict:
    """A weights file: a JSON object of file -> seconds, or an error."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, (int, float)) for k, v in data.items()):
        raise ValueError(f"{path}: not a map of test file to seconds")
    return data


def snapshot(path: str) -> tuple[dict, str]:
    """(the measured weights, the line saying where they came from); never fails: {} and the json instead."""
    try:
        measured = load(path)
    except FileNotFoundError:
        return {}, "shard weights: tests/shard-weights.json (no measured times: no nightly snapshot in the cache)"
    except (OSError, ValueError) as e:
        return {}, f"shard weights: tests/shard-weights.json (the measured times are unreadable: {e})"
    if not measured:
        return {}, "shard weights: tests/shard-weights.json (fewer than three complete nightly runs measured yet)"
    return measured, f"shard weights: measured, the median of the last {NIGHTS} complete nightly runs ({len(measured)} files)"


def drift(measured: dict, listed: dict) -> list[str]:
    """Lines for the files the json should change: over DRIFT off, or not in it (and over its default 1 s)."""
    out = []
    for name, s in sorted(measured.items()):
        if name not in listed:
            if s > 1.5:
                out.append(f"- `{name}`: {s:g} s measured, not in tests/shard-weights.json")
        elif abs(s - listed[name]) > DRIFT * max(listed[name], 1.0):
            out.append(f"- `{name}`: {s:g} s measured, {listed[name]:g} s in tests/shard-weights.json")
    return out


def passed_key(tree: str, python: str, shard: str, pytests: str, weights: str) -> str:
    """The mark that a shard passed: for this tree, Python, shard, test list and weights. A shard's files are
    tests/conftest.py's deal of the tree's test files by the weights, so another snapshot can deal it other files:
    the weights are part of the key, and a mark is only ever read for the exact files that passed."""
    spec = json.dumps([tree, python, shard, pytests, json.loads(weights or "{}")], sort_keys=True)
    return "unit-passed-" + hashlib.sha256(spec.encode()).hexdigest()[:40]


def _gh(args: list[str]) -> bytes:
    return subprocess.run(["gh", "api", *args], check=True, capture_output=True, timeout=60).stdout


def previous_nights(repo: str, exclude: str, count: int, branch: str = "main") -> list[dict]:
    """The merged times of the last `count` complete nightly runs of `branch` before this one, newest first: main's
    are scheduled, experimental's dispatched by main's (a dispatched gate run keeps no times, so it is passed over)."""
    runs = [r for event in ("schedule", "workflow_dispatch") for r in json.loads(_gh(
        [f"repos/{repo}/actions/workflows/test.yml/runs?event={event}&branch={branch}&per_page=30"]))["workflow_runs"]]
    out = []
    for run in sorted(runs, key=lambda r: r["created_at"], reverse=True):
        if str(run["id"]) == str(exclude):
            continue
        arts = json.loads(_gh([f"repos/{repo}/actions/runs/{run['id']}/artifacts?name={ARTIFACT}"]))["artifacts"]
        arts = [a for a in arts if not a["expired"]]
        if not arts:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            z = os.path.join(tmp, "a.zip")
            with open(z, "wb") as f:
                f.write(_gh([f"repos/{repo}/actions/artifacts/{arts[0]['id']}/zip"]))
            with zipfile.ZipFile(z) as zf:
                out.append(json.loads(zf.read("night.json")))
        if len(out) == count:
            break
    return out


def night(src: str, expected: int, out_dir: str, repo: str, run_id: str, listed: dict, summary) -> bool:
    """The nightly job: True when this night was complete and its times are kept."""
    files = sorted(os.path.join(d, f) for d, _, fs in os.walk(src) for f in fs if f.endswith(".json"))
    if len(files) != expected:
        print(f"This night's unit times are incomplete ({len(files)} of {expected} shards passed and kept their "
              "times): nothing is kept, the plans go on dealing by the last snapshot.", file=summary)
        return False
    os.makedirs(out_dir, exist_ok=True)
    tonight = merge(files)
    with open(os.path.join(out_dir, "night.json"), "w", encoding="utf-8") as f:
        json.dump(tonight, f, indent=0, sort_keys=True)
    try:
        before = previous_nights(repo, run_id, NIGHTS - 1, os.environ.get("GITHUB_REF_NAME", "main"))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        print(f"The nights before this one could not be read ({e}): no new snapshot.", file=summary)
        return True
    measured = median([tonight, *before])
    if measured:
        with open(os.path.join(out_dir, "measured.json"), "w", encoding="utf-8") as f:
            json.dump(measured, f, indent=0, sort_keys=True)
    print(f"Unit test times: {len(tonight)} files tonight; {len(before) + 1} complete nights, "
          f"{'a new snapshot of ' + str(len(measured)) + ' files' if measured else 'too few for a snapshot'}.",
          file=summary)
    lines = drift(measured or tonight, listed)
    if lines:
        print(f"\nFiles over {DRIFT:.0%} off tests/shard-weights.json (refresh it by hand now and then; "
              "forks and laptops deal by it):\n" + "\n".join(lines), file=summary)
    return True


def main(argv: list[str]) -> int:
    cmd, args = argv[0], argv[1:]
    with open(os.path.join(ROOT, "tests", "shard-weights.json"), encoding="utf-8") as f:
        listed = json.load(f)
    if cmd == "night":
        src, expected, out_dir = args[0], int(args[args.index("--expected") + 1]), args[args.index("--out") + 1]
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        with open(summary_path, "a", encoding="utf-8") if summary_path else open(os.devnull, "w") as summary:
            kept = night(src, expected, out_dir, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"], listed,
                         summary)
        print(f"kept={'true' if kept else 'false'}")
        print(f"snapshot={'true' if os.path.exists(os.path.join(out_dir, 'measured.json')) else 'false'}")
        return 0
    if cmd == "snapshot":
        measured, line = snapshot(args[0])
        print(line, file=sys.stderr)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                print(line, file=f)
        print("weights=" + json.dumps(measured, sort_keys=True, separators=(",", ":")))
        return 0
    if cmd == "drift":
        print("\n".join(drift(load(args[0]), listed)) or "every measured file within 30% of tests/shard-weights.json")
        return 0
    if cmd == "passed-key":
        print(passed_key(*args))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
