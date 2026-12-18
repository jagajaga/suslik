#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One gate shard's unit tests in GATE_PROCS pytest processes side by side (scripts/ci-changes.py).

A gate shard ("gI/J", tests/conftest.py) holds every test file dealt to it. On the CI box a shard spends most of its
time waiting (sleeps, subprocesses, sockets: 58 s of CPU in 139 s on 18 Dec), so fewer, fatter jobs that run several
processes each answer as soon as eight thin ones and hold far fewer of the quick runners: two or three pull requests'
gates fit beside each other. Each process gets the files of one part (dealt by weight, longest first), a HOME of its
own, no PYTEST_SHARD (its files are named) and a pytest temporary directory of its own, `--basetemp=$TMPDIR/pI`: with
one shared, each process cleaned up the numbered directories the others were using. TMPDIR itself stays the job's: a
longer path breaks the tests' unix sockets (108 bytes at most; a TMPDIR per process did, 18 Dec), and basetemp is
shorter than pytest's own `pytest-of-USER/pytest-N`. A file longer than SPLIT_S is dealt by its tests (node ids),
so that one long file does not set the shard's time. Every test file that reads the scratch graph goes to the
first part, so no two processes write to the one Memgraph of the job. The first part also runs the node tests
(`scripts/dev test`), once per job. Every part's output is printed whole, in order; the exit status is the first
failing part's.

usage: PYTEST_SHARD=gI/J ci-unit-parallel.py [--plan]   (--plan: print the parts, run nothing)
"""
import ast
import importlib.util
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# a module that reads the scratch graph (test.yml's step "Does this shard hold the tests that need the scratch graph")
READS_GRAPH = re.compile(r'^[A-Z_]+ = os\.environ\.get\("PEOPLE_GRAPH_TEST_BOLT"\)', re.M)
# A file measured longer than this is dealt by its tests (its top-level test functions and Test classes, each a pytest
# node id) instead of whole: one such file alone held a part for 2.5 min on experimental's gate (18 Dec)
SPLIT_S = 40.0


def tests_of(path: str) -> list[str]:
    """The names of `path`'s top-level tests, or [] when they cannot all be named so (a test imported or made at run
    time, a fixture of a wider scope than a test, which splitting would start again in every process)."""
    with open(os.path.join(ROOT, path), encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and any(a.name.startswith("test") for a in n.names):
            return []
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "globals":
            return []
        if isinstance(n, ast.keyword) and n.arg == "scope" and not (isinstance(n.value, ast.Constant)
                                                                     and n.value.value == "function"):
            return []
    return [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
            or isinstance(n, ast.ClassDef) and n.name.startswith("Test")]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parts(spec: str, procs: int) -> list[list[str]]:
    """The files of the gate shard `spec`, in `procs` parts (fewer when there are fewer files); graph readers first."""
    conftest = _load("ci_conftest", "tests/conftest.py")
    kind, index, total = conftest.shard_spec(spec)
    assert kind == "g", f"not a gate shard: {spec}"
    every = conftest._test_files(kind)
    dealt = conftest.shards_of(every, total)
    files = sorted(f for f in every if dealt[f] == index)
    measured = conftest.weights()

    def weight(f):
        # a file is a second at least: 82 files measured at 0 s (on another branch) went to one part, 3.6 min (18 Dec)
        return max(measured.get(f, 1.0), 1.0)

    def reads_graph(f):
        with open(os.path.join(ROOT, f), encoding="utf-8", errors="replace") as fh:
            return bool(READS_GRAPH.search(fh.read()))
    readers = [f for f in files if reads_graph(f)]
    units = []                                          # (pytest argument, seconds): a file, or one test of a long one
    for f in (f for f in files if f not in readers):
        names = tests_of(f) if weight(f) > SPLIT_S else []
        # a test's own measured time when the weights name it ("file::test"), else an equal share of the file's
        units += [(f"{f}::{n}", measured.get(f"{f}::{n}", weight(f) / len(names))) for n in names] if len(names) > 1 \
            else [(f, weight(f))]
    out = [[] for _ in range(max(1, min(procs, len(units) + bool(readers))))]
    load = [0.0] * len(out)
    for f in readers:
        out[0].append(f)
        load[0] += weight(f)
    for u, w in sorted(units, key=lambda u: (-u[1], u[0])):
        i = min(range(len(out)), key=lambda k: (load[k], k))
        out[i].append(u)
        load[i] += w
    return [p for p in out if p]


def main(argv: list[str]) -> int:
    spec = os.environ.get("PYTEST_SHARD", "")
    procs = _load("ci_changes", "scripts/ci-changes.py").GATE_PROCS
    plan = parts(spec, procs)
    if argv[1:] == ["--plan"]:
        for i, p in enumerate(plan, 1):
            print(f"part {i}: {' '.join(p)}")
        return 0
    python = os.environ.get("PYTHON", sys.executable)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_SHARD"}
    home, tmp = env.get("HOME", "/tmp"), env.get("TMPDIR", "/tmp")
    running = []
    for i, files in enumerate(plan, 1):
        own = {**env, "HOME": os.path.join(home, f"p{i}"),
               "PYTEST_ADDOPTS": f"{env.get('PYTEST_ADDOPTS', '')} --basetemp={os.path.join(tmp, f'p{i}')}".strip()}
        os.makedirs(own["HOME"], exist_ok=True)
        cmd = ["scripts/dev", "test", *files] if i == 1 else [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files]
        log = open(os.path.join(tmp, f"part{i}.log"), "w+", encoding="utf-8")
        running.append((i, files, log, subprocess.Popen(cmd, cwd=ROOT, env=own, stdout=log, stderr=subprocess.STDOUT)))
    status = 0
    for i, files, log, proc in running:
        rc = proc.wait()
        log.seek(0)
        print(f"===== part {i} of {len(running)}: {len(files)} files, exit {rc} =====", flush=True)
        sys.stdout.write(log.read())
        sys.stdout.flush()
        log.close()
        status = status or rc
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
