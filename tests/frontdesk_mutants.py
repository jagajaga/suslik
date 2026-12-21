# SPDX-License-Identifier: AGPL-3.0-only
"""The release path's mutant harness, shared by tests/test_frontdesk_release_mutants_*.py: one file per test file the
mutants are held by, so CI's shards spread them.

Each mutant breaks one rule in a copy of frontdesk/ and names the test nodes that must then fail. Only those nodes
run, not their whole file. A selector that names no test, or a test that fails on the unbroken copy, fails the
harness itself, so a renamed test cannot turn a mutant into a silent pass."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cpus import usable_cpus

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"


def copy_tree(dest: Path) -> None:
    shutil.copytree(FD, dest / "frontdesk", ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(dest / "tests", exist_ok=True)
    # as desk-export's mount has it: the one rule for an item's effective contours (export.contours_rule)
    os.makedirs(dest / "graph-tools", exist_ok=True)
    shutil.copy(ROOT / "graph-tools" / "contours.py", dest / "graph-tools" / "contours.py")
    # its own empty config, so pytest's rootdir and collection start here: with `-c /dev/null` collection starts at
    # the temp directory's top and lists every entry there, which on a shared CI box costs a mutant tens of seconds
    (dest / "pytest.ini").write_text("[pytest]\n", encoding="ascii")


def run_copy(dest: Path, tests: str, nodes: list[str], stop_first: bool = True) -> subprocess.CompletedProcess:
    """pytest over `nodes` (names in `tests`, e.g. "test_x" or "test_x[case3]") in the copy at `dest`."""
    shutil.copy(ROOT / "tests" / tests, dest / "tests" / tests)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(dest / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))
    args = [f"{dest / 'tests' / tests}::{n}" for n in nodes]
    return subprocess.run([sys.executable, "-m", "pytest", "-q", *(["-x"] if stop_first else []), "-p",
                           "no:cacheprovider", "--rootdir", str(dest), "-c", str(dest / "pytest.ini"), *args], cwd=dest, env=env,
                          capture_output=True, text=True, timeout=240)


def selectors_hold(tmp: Path, tests: str, nodes: list[str]) -> tuple[bool, str]:
    """Every node exists and passes on the unbroken copy: pytest ran them all (a missing one is a usage error) and
    passed at least one test per node (a parametrized name selects all of its cases). The nodes run in a few copies
    side by side."""
    nodes = sorted(set(nodes))
    k = max(1, min(_workers(), len(nodes)))

    def one(i: int) -> tuple[bool, str]:
        part = nodes[i::k]
        copy_tree(tmp / f"s{i}")
        r = run_copy(tmp / f"s{i}", tests, part, stop_first=False)
        m = re.search(r"(\d+) passed", r.stdout)
        return r.returncode == 0 and int(m.group(1) if m else 0) >= len(part), (r.stdout + r.stderr)[-3000:]

    with ThreadPoolExecutor(max_workers=k) as ex:
        got = list(ex.map(one, range(k)))
    return all(ok for ok, _ in got), "\n".join(out for ok, out in got if not ok)


def _workers() -> int:
    return min(8, usable_cpus())                    # the CPUs this job has, never the host's count


def _mutate_and_run(dest: Path, tests: str, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in the file exactly once; else ('ran', caught, output tail). Caught is a
    failed test: a copy that does not compile fails its collection instead, and proves nothing."""
    what, file, text, repl, nodes = mutant
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(dest, tests, nodes)
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", int(r.returncode == 1 and " failed" in r.stdout), r.stdout[-2000:]


CHUNK = 8      # mutants per test: on a busy box, capped at 2 CPUs, a chunk stays near half the per-test watchdog


def harness(tests: str, mutants: list) -> tuple:
    """The tests for one file's mutants, (what breaks, file, text, replacement, [test nodes]): each test runs a chunk
    of CHUNK mutants side by side, each its own copy and its own pytest process, and names any that no test caught."""
    chunks = [mutants[i:i + CHUNK] for i in range(0, len(mutants), CHUNK)]

    def test_names_are_unique():
        assert len({m[0] for m in mutants}) == len(mutants)

    def test_every_selector_passes_unbroken(tmp_path):
        assert all(m[4] and all(isinstance(n, str) for n in m[4]) for m in mutants)
        ok, out = selectors_hold(tmp_path, tests, [n for m in mutants for n in m[4]])
        assert ok, out

    @pytest.mark.parametrize("chunk", range(len(chunks)))
    def test_mutants_are_caught(tmp_path, chunk):
        part = chunks[chunk]
        with ThreadPoolExecutor(max_workers=min(_workers(), len(part))) as ex:
            got = list(ex.map(lambda im: _mutate_and_run(tmp_path / f"m{im[0]}", tests, im[1]), enumerate(part)))
        miscounted = [f"{m[0]} ({m[1]}: {code} times)" for m, (kind, code, _) in zip(part, got) if kind != "ran"]
        survived = [f"{m[0]}\n{out}" for m, (kind, code, out) in zip(part, got) if kind == "ran" and code == 0]
        assert not miscounted, "the mutant's text is not in its file exactly once: " + "; ".join(miscounted)
        assert not survived, "no test caught: " + "\n\n".join(survived)

    return test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught
