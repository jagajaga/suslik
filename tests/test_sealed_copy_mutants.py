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
COPY = ["graph-tools", "config", "scripts", "openclaw/skills", "tests/fixtures", "connectors"]
# the last three: what test_experimental.py checks the asker's host block against
COPY_FILES = ["pytest.ini", "docs/modules/circles.md", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml",
              "stack/public/Caddyfile.tmpl"]
COPIED = ("graph-tools/sealed_copy.py", "graph-tools/server.py", "graph-tools/profiles.py", "graph-tools/engine.py",
          "graph-tools/graphs_api.py", "scripts/experimental.py")   # what it breaks, for the planner (MUTANT_TARGETS)
TESTS = ["conftest.py", "test_sealed_copy_routes.py", "test_sealed_copy.py", "test_experimental.py",
         "test_graphtools_graphs_api.py", "test_graphtools_network.py"]

sys.path.insert(0, str(ROOT / "tests"))
from test_sealed_copy_routes import ROUTES, TOOLS  # noqa: E402

R = "test_sealed_copy_routes.py::"
ROUTE_TESTS = [f"{R}test_a_route_serves_the_copy_only_as_the_main_instance_answers[{p}]" for p in sorted(ROUTES)]
TOOL_TESTS = [f"{R}test_a_tool_serves_the_copy_only_as_the_main_instance_answers[{n}]" for n in sorted(TOOLS)]
U = "test_sealed_copy.py::"
G = "test_graphtools_graphs_api.py::"
X = "test_experimental.py::"
SERVER = "graph-tools/server.py"
PASS = "graph-tools/sealed_copy.py"
CACHE_DROP = f"{R}test_a_new_pass_drops_every_answer_cached_from_the_copy_before"
SKIP = f"{U}test_a_pass_with_nothing_new_to_do_leaves_the_copy_and_its_mark_alone"
ENTITY_TESTS = [f"{R}test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding",
                f"{R}test_an_entity_a_sealed_conversation_mentions_loses_its_summary_and_name_embedding",
                f"{R}test_an_entity_seen_only_in_sealed_items_is_dropped",
                f"{R}test_a_saga_and_a_community_over_a_sealed_item_lose_their_summaries",
                f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked",
                f"{R}test_the_vector_indexes_find_nothing_sealed_after_the_pass"]
CACHE_UNITS = [f"{G}test_a_value_built_while_a_pass_ran_is_not_kept",
               f"{G}test_a_build_from_before_a_pass_is_not_joined_after_it",
               f"{G}test_an_answer_names_its_pass_and_one_across_a_pass_is_refused",
               f"{G}test_the_main_instance_s_answers_name_no_pass",
               f"{G}test_the_network_built_while_a_pass_ran_is_not_kept",
               f"{G}test_a_bad_date_count_read_across_a_pass_is_not_kept"]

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
     "            if copy_gate is None:", "            if True:", TOOL_TESTS),
    ("the pass skips the blanking", PASS,
     '        stats["blanked"] = sum(blank(tx, label, sorted(ids)) for label, ids in to_blank().items())',
     '        stats["blanked"] = 0',
     [f"{R}test_an_entity_with_a_sealed_fact_loses_its_summary_and_name_embedding",
      f"{R}test_an_entity_a_sealed_conversation_mentions_loses_its_summary_and_name_embedding",
      f"{R}test_a_saga_and_a_community_over_a_sealed_item_lose_their_summaries",
      f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"]),
    ("the pass ignores what a sealed conversation mentions", PASS,
     '    "episode": "UNWIND $keys AS k MATCH (:Episodic {uuid: k})-[:MENTIONS]->(n:Entity) RETURN collect(DISTINCT '
     'n.uuid) AS ids",', '    "episode": "RETURN [] AS ids",',
     [f"{R}test_an_entity_a_sealed_conversation_mentions_loses_its_summary_and_name_embedding",
      f"{R}test_an_entity_seen_only_in_sealed_items_is_dropped"]),
    ("the pass leaves the sagas of sealed conversations", PASS,
     '                    wider["Saga"].update(tx.run(SAGAS, keys=ks).single()["ids"])', "                    pass",
     [f"{R}test_a_saga_and_a_community_over_a_sealed_item_lose_their_summaries"]),
    ("the pass leaves the communities of touched entities", PASS,
     '            wider["Community"].update(tx.run(COMMUNITIES, ids=ids[i:i + BATCH]).single()["ids"])',
     "            pass", [f"{R}test_a_saga_and_a_community_over_a_sealed_item_lose_their_summaries"]),
    ("the pass blanks only entities when it cannot tell", PASS,
     '            return int(tx.run(blank_query(label, every=True)).single()["n"])',
     '            return int(tx.run(blank_query("Entity", every=True)).single()["n"])',
     [f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"]),
    ("the pass keeps the entities seen only in sealed items", "graph-tools/sealed_copy.py",
     '            dropped.update(tx.run(DROP, ids=ids[i:i + BATCH]).single()["ids"])', "            pass",
     [f"{R}test_an_entity_seen_only_in_sealed_items_is_dropped"]),
    ("the pass blanks only what it can see when it cannot tell", "graph-tools/sealed_copy.py",
     '        if stats["unknown"]:                         # cannot tell what a missing item touched: every summary',
     "        if False:",
     [f"{R}test_when_the_pass_cannot_tell_what_a_sealed_item_touched_every_entity_is_blanked"]),
    ("the pass skips its own check", "graph-tools/sealed_copy.py",
     '        if left:\n            raise NotClean(f"{left} sealed item(s) are still in the copy")\n', "",
     [f"{U}test_the_pass_checks_that_nothing_sealed_is_left"]),
    ("the pass does not ask Memgraph whether it writes to disk", "graph-tools/sealed_copy.py",
     "    if require_ephemeral:", "    if False:",
     [f"{U}test_the_pass_refuses_a_memgraph_that_could_write_a_deletion_to_disk[{s}-{v}]" for s, v in
      (("storage_wal_enabled", "true"), ("storage_snapshot_interval_sec", "300"), ("storage_snapshot_interval", "300"),
       ("storage_snapshot_on_exit", "true"))]
     + [f"{R}test_the_pass_refuses_a_memgraph_that_logs"]),
    ("the pass does not ask about Memgraph's snapshot schedule", PASS, '"storage_snapshot_interval": "",', "",
     [f"{U}test_the_pass_refuses_a_memgraph_that_could_write_a_deletion_to_disk[storage_snapshot_interval-300]"]),
    ("the refresh keeps the text indexes of the last load", "scripts/experimental.py",
     "    if why := discard_text_indexes(data):        # rebuilt from this snapshot alone: "
     "none from an older one is kept\n"
     '        log(f"failed, and this graph stays stopped: {why}")\n        return 1\n',
     "", [f"{X}test_the_refresh_deletes_the_text_indexes_of_the_last_load_before_it_loads",
          f"{X}test_a_refresh_skipped_for_memory_leaves_no_text_index_behind",
          f"{X}test_a_refresh_that_cannot_delete_the_text_indexes_does_not_load"]),
    ("the refresh loads over text indexes it could not delete", "scripts/experimental.py",
     '        log(f"failed, and this graph stays stopped: {why}")\n        return 1\n    with open("/proc/meminfo"',
     '        log(f"failed, and this graph stays stopped: {why}")\n    with open("/proc/meminfo"',
     [f"{X}test_a_refresh_that_cannot_delete_the_text_indexes_does_not_load"]),
    ("the delete stops at the first file it cannot delete", "scripts/experimental.py",
     "    shutil.rmtree(where, ignore_errors=True)     # all it can, past the first file it cannot\n", "",
     [f"{X}test_what_can_be_deleted_is_deleted_past_what_cannot"]),
    ("a failed load keeps its text indexes", "scripts/experimental.py",
     '    stack("stop", "graph-tools", "memgraph", check=False)\n    if why := discard_text_indexes(data):\n'
     '        log(f"failed, and this graph stays stopped: {why}")\n',
     '    stack("stop", "graph-tools", "memgraph", check=False)\n    if why := None:\n'
     '        log(f"failed, and this graph stays stopped: {why}")\n',
     [f"{X}test_a_failed_load_leaves_no_text_index_behind[{step}]" for step in ("healthy", "nodes", "pass")]
     + [f"{X}test_a_failed_load_says_when_its_text_indexes_could_not_be_deleted"]),
    ("a delete of the text indexes that fails is not said", "scripts/experimental.py",
     '    except OSError as e:\n        return f"the text indexes in {where} could not be deleted: {e}"\n',
     '    except OSError:\n        pass\n',
     [f"{X}test_a_refresh_that_cannot_delete_the_text_indexes_does_not_load"]),
    ("text indexes still there after the delete are not looked for", "scripts/experimental.py",
     '    return f"the text indexes in {where} are still there" if os.path.lexists(where) else None\n',
     "    return None\n", [f"{X}test_text_indexes_still_there_after_the_delete_are_reported"]),
    ("the pass keeps the text indexes a copy does not read", PASS,
     "    drop_unused_text_indexes(driver)             # first: their files hold the sealed texts as loaded",
     "    pass", [f"{U}test_the_pass_drops_the_text_indexes_a_copy_does_not_read",
                  f"{R}test_after_a_load_only_the_text_index_recall_reads_is_left",
                  f"{R}test_the_dropped_text_indexes_leave_no_file_behind"]),
    ("the pass drops recall's text index too", PASS,
     'UNUSED_TEXT_INDEXES = ("episode_content", "node_name_and_summary", "community_name")',
     'UNUSED_TEXT_INDEXES = ("episode_content", "node_name_and_summary", "community_name", "edge_name_and_fact")',
     [f"{U}test_the_pass_drops_the_text_indexes_a_copy_does_not_read",
      f"{R}test_recall_still_ranks_by_the_text_index_after_the_pass"]),
    ("the drop is not checked", PASS,
     '    if left:\n        raise NotClean(f"text indexes still there after the drop: {\', \'.join(left)}")\n', "",
     [f"{U}test_a_text_index_that_will_not_drop_fails_the_pass"]),
    ("a fact's embedding stays in its vector index", PASS, "SET r.fact_embedding = null DELETE r", "DELETE r",
     [f"{R}test_the_vector_indexes_find_nothing_sealed_after_the_pass"]),
    ("a dropped entity's embedding stays in its vector index", PASS,
     "WITH n, n.uuid AS gone SET n.name_embedding = null DETACH DELETE n", "WITH n, n.uuid AS gone DETACH DELETE n",
     [f"{R}test_the_vector_indexes_find_nothing_sealed_after_the_pass"]),
    ("a seal pass with nothing new runs anyway", PASS,
     "        skip = _still_holds(before, keys, driver)", "        skip = False",
     [SKIP, f"{U}test_a_new_pass_drops_what_was_cached_from_the_last"]),
    ("the pass skips with newly sealed keys", PASS, ' or before.get("keys") != digest(keys):', ":", [SKIP]),
    ("the pass skips on a reloaded copy", PASS,
     '        if [r["id"] for r in s.run(f"MATCH (m:{MARK}) RETURN m.id AS id")] != [before["id"]]:\n'
     '            return False\n', "", [SKIP]),
    ("the pass skips with a sealed item back in the copy", PASS,
     "        return count_left(s, keys) == 0", "        return True", [SKIP]),
    ("a route checks the gate before the caller", SERVER,
     "        if (refused := refuse(request)) is not None:\n            return refused\n        if await",
     "        if await", [f"{R}test_a_caller_without_the_bearer_learns_nothing_not_even_whether_the_copy_is_ready"]),
    ("a new pass leaves the views cached before it", "graph-tools/graphs_api.py",
     '            if self._cache.get("_epoch") != epoch:         # another graph: nothing cached from the last one is kept',
     "            if False:", [CACHE_DROP]),
    ("a new pass leaves the engine's network", SERVER, "    ENG.forget_network()", "    pass", [CACHE_DROP]),
    ("a view built across a pass is kept", "graph-tools/graphs_api.py",
     '                if self._cache.get("_epoch") == epoch:   # not if a pass came while it was built: that is the old graph',
     "                if True:", [f"{G}test_a_value_built_while_a_pass_ran_is_not_kept"]),
    ("a build from before a pass is joined", "graph-tools/graphs_api.py",
     "            flight = flights.get((epoch, key))           # a build from the graph before is not joined",
     "            flight = next((f for (_, k), f in flights.items() if k == key), None)",
     [f"{G}test_a_build_from_before_a_pass_is_not_joined_after_it"]),
    ("an answer across a pass is served", "graph-tools/graphs_api.py",
     "            if self._epoch_now() != before:", "            if False:",
     [f"{G}test_an_answer_names_its_pass_and_one_across_a_pass_is_refused"]),
    ("an answer does not name its pass", "graph-tools/graphs_api.py",
     '            out["copyPass"] = before', "            pass",
     [f"{G}test_an_answer_names_its_pass_and_one_across_a_pass_is_refused"]),
    ("a tool read across a pass is served", "graph-tools/profiles.py",
     "            if after != before:", "            if False:",
     [f"{U}test_a_tool_whose_call_a_pass_ran_through_is_refused"]),
    ("a bad-date count read across a pass is kept", "graph-tools/graphs_api.py",
     '            if self._cache.get("_epoch") == epoch:       # not over a newer pass\'s: this count is from the graph before',
     "            if True:", [f"{G}test_a_bad_date_count_read_across_a_pass_is_not_kept"]),
    ("the network built across a pass is kept", "graph-tools/engine.py",
     '                if self.__dict__.get("_net_gen", 0) == gen:   # not if the graph was replaced while it was built',
     "                if True:", [f"{G}test_the_network_built_while_a_pass_ran_is_not_kept"]),
    ("the snapshot directory is not checked", "scripts/experimental.py",
     "    if (why := snapshot_mount_problem(memgraph_mounts() if mounts is None else mounts)) is not None:\n"
     "        return why\n", "",
     [f"{R}test_graph_tools_is_started_only_after_the_pass"]),
] + [
    # one per route: the route without its gate (the /graphs views have a second one in graphs_api, which reads the
    # gate before any view: their mutant takes both away)
    (f"{path} without the gate", SERVER,
     [(f'@mcp.custom_route("{path}", methods=["{m}"])\n@_served\n', f'@mcp.custom_route("{path}", methods=["{m}"])\n')]
     + ([("    _GRAPHS.epoch = _COPY_GATE.check\n", "")] if path == "/graphs/{view}" else []), None,
     [f"{R}test_a_route_serves_the_copy_only_as_the_main_instance_answers[{path}]"])
    for path, m in [(p, ROUTES[p][0][0]) for p in sorted(ROUTES)]
]


def run_copy(tmp_path: Path, mutate=None, only=None, tests=None, dirs=None) -> dict:
    """{test id: (outcome, message)} of the copy's run: passed, skipped, error or failure. `tests`: the test files
    the copy holds (TESTS); `dirs`: the tree's directories it holds (COPY)."""
    tests = TESTS if tests is None else tests
    for d in COPY if dirs is None else dirs:
        shutil.copytree(ROOT / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc"))
    (tmp_path / "tests").mkdir(exist_ok=True)
    for t in tests:
        shutil.copy(ROOT / "tests" / t, tmp_path / "tests" / t)
    for f in COPY_FILES:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / f, tmp_path / f)
    if mutate:
        mutate(tmp_path)
    for cache in tmp_path.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    files = sorted({t.split("::")[0] for t in only}) if only else tests[1:]
    ids = [str(tmp_path / "tests" / t) for t in (only or files)]
    report = tmp_path / "report.xml"
    # the copy runs only what it is given: never the outer run's selection or shard (PYTEST_ADDOPTS, PYTEST_SHARD)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in ("PEOPLE_GRAPH_TEST_BOLT", "PEOPLE_GRAPH_TEST_USER", "PEOPLE_GRAPH_TEST_PASSWORD"):
        if k in os.environ:
            env[k] = os.environ[k]
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore",
                        f"--junitxml={report}", *ids], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=280)
    # no report: the copy's pytest stopped before its tests (exit 3, 4: the harness, not a mutant). Say so, or every
    # mutant reads as a survivor
    assert report.exists(), (f"the copy's pytest did not run its tests (exit {r.returncode}): the harness is broken, "
                             f"no mutant can be judged\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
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
    return [pytest.param(ROUTE_TESTS + ENTITY_TESTS + [
                f"{R}test_the_pass_refuses_a_memgraph_that_logs", f"{R}test_graph_tools_is_started_only_after_the_pass",
                f"{R}test_the_text_index_has_no_sealed_word_after_the_pass", CACHE_DROP,
                f"{R}test_after_a_load_only_the_text_index_recall_reads_is_left",
                f"{R}test_the_dropped_text_indexes_leave_no_file_behind",
                f"{R}test_recall_still_ranks_by_the_text_index_after_the_pass",
                f"{R}test_a_caller_without_the_bearer_learns_nothing_not_even_whether_the_copy_is_ready"], id="routes"),
            pytest.param(["test_sealed_copy.py", "test_experimental.py"] + CACHE_UNITS, id="unit")]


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
        for old, new in (text if repl is None else [(text, repl)]):    # repl None: text is (old, new) pairs
            assert src.count(old) == 1, f"the mutant's text is in {file} once: {old!r}"
            src = src.replace(old, new)
        p.write_text(src, encoding="utf-8")
    got = run_copy(tmp_path, mutate, only=tests)
    missed = {t: got.get(t, ("not run", "")) for t in tests if not _killed(*got.get(t, ("not run", "")))}
    assert not missed, f"{what}: not caught on an assertion by {missed}"


@pytest.mark.parametrize("part", baselines("routes"))
def test_the_unbroken_copy_passes_and_skips_nothing(tmp_path, part):
    check_baseline(tmp_path, part)


@pytest.mark.parametrize("what, file, text, repl, tests", cases("routes"))
def test_mutant_is_caught_by_each_test_it_names(tmp_path, what, file, text, repl, tests):
    check_mutant(tmp_path, what, file, text, repl, tests)
