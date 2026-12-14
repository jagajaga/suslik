# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee of a read-only copy can fail (graph-tools/sealed_copy.py, scripts/experimental.py): each mutant
breaks one in a copy of the tree, and each test it names must then fail on an assertion. A test that errors, or fails
on an exception the code raised, does not count: it says nothing about the guarantee.

The copy runs tests/test_sealed_copy_routes.py over the scratch Memgraph, so this needs one too:
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_sealed_copy_mutants.py
The unbroken copy must pass every test it runs first, and skip none.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
ROOT = Path(__file__).resolve().parent.parent
COPY = ["graph-tools", "config", "scripts", "openclaw/skills", "tests/fixtures"]
TESTS = ["conftest.py", "test_sealed_copy_routes.py", "test_sealed_copy.py", "test_experimental.py"]

sys.path.insert(0, str(ROOT / "tests"))
from test_sealed_copy_routes import ROUTES, TOOLS  # noqa: E402

R = "test_sealed_copy_routes.py::"
ROUTE_TESTS = [f"{R}test_a_route_serves_the_copy_only_as_the_main_instance_answers[{p}]" for p in sorted(ROUTES)]
TOOL_TESTS = [f"{R}test_a_tool_serves_the_copy_only_as_the_main_instance_answers[{n}]" for n in sorted(TOOLS)]
U = "test_sealed_copy.py::"
SERVER = "graph-tools/server.py"

# (what breaks, file, text, replacement, the tests that must each fail on an assertion)
MUTANTS = [
    ("the pass skips the delete", "graph-tools/sealed_copy.py",
     "        s.execute_write(delete)", "        pass",
     ROUTE_TESTS + TOOL_TESTS + [f"{R}test_the_text_index_has_no_sealed_word_after_the_pass"]),
    ("the gate drops its own check", "graph-tools/sealed_copy.py",
     '        if left:\n            raise NotClean(f"{left} sealed item(s) are back in the copy")\n', "",
     ROUTE_TESTS + TOOL_TESTS),
    ("a reload is served without the pass", "scripts/experimental.py",
     '    r = run("run", "--rm", "--no-deps", "contour-seal", "--prune", check=False, capture=True)',
     "    r = subprocess.CompletedProcess([], 0)", ROUTE_TESTS + TOOL_TESTS),
    ("the tools skip the gate", "graph-tools/profiles.py",
     "            if copy_gate is not None:", "            if False:", TOOL_TESTS),
    ("the pass skips the blanking", "graph-tools/sealed_copy.py",
     '        stats["blanked"] = blank(tx, sorted(touched - dropped))', '        stats["blanked"] = 0',
     [f"{R}test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding",
      f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"]),
    ("the pass keeps the entities seen only in sealed items", "graph-tools/sealed_copy.py",
     '            dropped.update(tx.run(DROP, ids=ids[i:i + BATCH]).single()["ids"])', "            pass",
     [f"{R}test_an_entity_seen_only_in_sealed_items_is_dropped"]),
    ("the pass blanks only what it can see when it cannot tell", "graph-tools/sealed_copy.py",
     '        if stats["unknown"]:                         # cannot tell what a missing item touched: every entity',
     "        if False:",
     [f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"]),
    ("the pass skips its own check", "graph-tools/sealed_copy.py",
     '        if left:\n            raise NotClean(f"{left} sealed item(s) are still in the copy")\n', "",
     [f"{U}test_the_pass_checks_that_nothing_sealed_is_left"]),
    ("the pass does not ask Memgraph whether it writes to disk", "graph-tools/sealed_copy.py",
     "    if require_ephemeral:", "    if False:",
     [f"{U}test_the_pass_refuses_a_memgraph_that_could_write_a_deletion_to_disk[{s}-{v}]" for s, v in
      (("storage_wal_enabled", "true"), ("storage_snapshot_interval_sec", "300"), ("storage_snapshot_on_exit", "true"))]
     + [f"{R}test_the_pass_refuses_a_memgraph_that_logs"]),
    ("the snapshot directory is not checked", "scripts/experimental.py",
     "    if (why := snapshot_mount_problem(memgraph_mounts() if mounts is None else mounts)) is not None:\n"
     "        return why\n", "",
     [f"{R}test_graph_tools_is_started_only_after_the_pass"]),
] + [
    # one per route: the route without its gate
    (f"{path} without the gate", SERVER, f'@mcp.custom_route("{path}", methods=["{m}"])\n@_served\n',
     f'@mcp.custom_route("{path}", methods=["{m}"])\n',
     [f"{R}test_a_route_serves_the_copy_only_as_the_main_instance_answers[{path}]"])
    for path, m in [(p, ROUTES[p][0][0]) for p in sorted(ROUTES)]
]


def run_copy(tmp_path: Path, mutate=None, only=None) -> dict:
    """{test id: (outcome, message)} of the copy's run: passed, skipped, error or failure."""
    for d in COPY:
        shutil.copytree(ROOT / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc"))
    (tmp_path / "tests").mkdir(exist_ok=True)
    for t in TESTS:
        shutil.copy(ROOT / "tests" / t, tmp_path / "tests" / t)
    shutil.copy(ROOT / "pytest.ini", tmp_path / "pytest.ini")
    if mutate:
        mutate(tmp_path)
    for cache in tmp_path.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    files = sorted({t.split("::")[0] for t in only}) if only else TESTS[1:]
    ids = [str(tmp_path / "tests" / t) for t in (only or files)]
    report = tmp_path / "report.xml"
    # the copy runs only what it is given: never the outer run's selection or shard (PYTEST_ADDOPTS, PYTEST_SHARD)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in ("PEOPLE_GRAPH_TEST_BOLT", "PEOPLE_GRAPH_TEST_USER", "PEOPLE_GRAPH_TEST_PASSWORD"):
        if k in os.environ:
            env[k] = os.environ[k]
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore",
                    f"--junitxml={report}", *ids], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=280)
    out = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        tid = f"{Path(case.get('file') or case.get('classname').replace('.', '/') + '.py').name}::{case.get('name')}"
        kind = next((c.tag for c in case if c.tag in ("failure", "error", "skipped")), "passed")
        msg = next((c.get("message") or "" for c in case if c.tag in ("failure", "error", "skipped")), "")
        out[tid] = (kind, msg)
    return out


def _killed(kind: str, msg: str) -> bool:
    """A failure on an assertion of the test (or an expected exception that did not come), not an error. pytest
    reports an assert with a message as "AssertionError: …" and a bare one as "assert …"."""
    return kind == "failure" and msg.startswith(("AssertionError", "assert ", "Failed: DID NOT RAISE"))


@pytest.fixture(autouse=True)
def _graph():
    if not SCRATCH_URI:
        pytest.skip("set PEOPLE_GRAPH_TEST_BOLT to a scratch Memgraph to run the mutants")
    pytest.importorskip("mcp", reason="graph-tools's own requirements (mcp) are not installed")


def test_every_route_has_its_mutant():
    assert {m[0] for m in MUTANTS} >= {f"{p} without the gate" for p in ROUTES}


def cases(group: str) -> list:
    """The mutants' runs of one group: `routes` (the route tests and every test that is neither a route's nor a
    tool's) or `tools` (the tool tests, tests/test_sealed_copy_mutants_tools.py). A mutant whose tests are in both
    runs once in each, so no run holds every route and tool test at once (each run stays well under pytest.ini's
    faulthandler_timeout on a busy CI box)."""
    out = []
    for what, file, text, repl, tests in MUTANTS:
        mine = [t for t in tests if (t in TOOL_TESTS) == (group == "tools")]
        if mine:
            split = len(mine) < len(tests)
            out.append(pytest.param(what, file, text, repl, mine, id=f"{what}, {group}" if split else what))
    return out


def baselines(group: str) -> list:
    if group == "tools":
        return [pytest.param(TOOL_TESTS, id="tools")]
    return [pytest.param(ROUTE_TESTS + [f"{R}test_the_pass_refuses_a_memgraph_that_logs",
                                        f"{R}test_graph_tools_is_started_only_after_the_pass",
                                        f"{R}test_the_text_index_has_no_sealed_word_after_the_pass",
                                        f"{R}test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding",
                                        f"{R}test_an_entity_seen_only_in_sealed_items_is_dropped",
                                        f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"],
                         id="routes"),
            pytest.param(["test_sealed_copy.py"], id="unit")]


def test_every_mutant_test_is_run_in_one_of_the_groups():
    every = {(c.values[0], t) for g in ("routes", "tools") for c in cases(g) for t in c.values[4]}
    assert every == {(m[0], t) for m in MUTANTS for t in m[4]}


def check_baseline(tmp_path, part):
    got = run_copy(tmp_path, only=part)
    assert got and all(k == "passed" for k, _ in got.values()), {t: v for t, v in got.items() if v[0] != "passed"}


def check_mutant(tmp_path, what, file, text, repl, tests):
    def mutate(root):
        p = root / file
        src = p.read_text(encoding="utf-8")
        assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
        p.write_text(src.replace(text, repl), encoding="utf-8")
    got = run_copy(tmp_path, mutate, only=tests)
    missed = {t: got.get(t, ("not run", "")) for t in tests if not _killed(*got.get(t, ("not run", "")))}
    assert not missed, f"{what}: not caught on an assertion by {missed}"


@pytest.mark.parametrize("part", baselines("routes"))
def test_the_unbroken_copy_passes_and_skips_nothing(tmp_path, part):
    check_baseline(tmp_path, part)


@pytest.mark.parametrize("what, file, text, repl, tests", cases("routes"))
def test_mutant_is_caught_by_each_test_it_names(tmp_path, what, file, text, repl, tests):
    check_mutant(tmp_path, what, file, text, repl, tests)
