# SPDX-License-Identifier: AGPL-3.0-only
"""The mutants of tests/test_sealed_copy_mutants.py, run against the tool tests (every MCP tool of graph-tools): a
file of their own, so the two halves are dealt to different CI shards (tests/conftest.py). Needs the scratch Memgraph
too (PEOPLE_GRAPH_TEST_BOLT)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_sealed_copy_mutants import _graph, baselines, cases, check_baseline, check_mutant  # noqa: E402,F401

COPIED = ("graph-tools/sealed_copy.py", "graph-tools/server.py", "graph-tools/profiles.py", "graph-tools/engine.py",
          "graph-tools/graphs_api.py", "scripts/experimental.py")   # what it breaks, for the planner (MUTANT_TARGETS)


@pytest.mark.parametrize("part", baselines("tools"))
def test_the_unbroken_copy_passes_and_skips_nothing(tmp_path, part):
    check_baseline(tmp_path, part)


@pytest.mark.parametrize("what, file, text, repl, tests", cases("tools"))
def test_mutant_is_caught_by_each_test_it_names(tmp_path, what, file, text, repl, tests):
    check_mutant(tmp_path, what, file, text, repl, tests)
