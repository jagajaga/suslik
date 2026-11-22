# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for Engine.verify against the live eval graph.

Environment (set before running):
  NEO4J_URI=bolt://localhost:7690
  NEO4J_USER=neo4j
  NEO4J_PASSWORD=mybench_local_pw
  GRAPH_TOOLS_ROSTER=eval/data/roster.eval.json

These tests are skipped automatically when NEO4J_URI is not pointing to the eval
graph or when the graph is unreachable.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.live      # needs the owner's eval graph; run with -m live

# Make graph-tools importable without installing it
_GRAPH_TOOLS = str(Path(__file__).parent.parent / "graph-tools")
if _GRAPH_TOOLS not in sys.path:
    sys.path.insert(0, _GRAPH_TOOLS)


@pytest.fixture(scope="module")
def engine():
    """Return a live Engine instance connected to the eval graph, or skip."""
    uri = os.environ.get("NEO4J_URI", "bolt://localhost:7690")
    user = os.environ.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD", "mybench_local_pw")
    roster = os.environ.get(
        "GRAPH_TOOLS_ROSTER",
        str(Path(__file__).parent.parent / "eval" / "data" / "roster.eval.json"),
    )
    try:
        import engine as _eng_mod  # type: ignore[import]
        eng = _eng_mod.Engine(uri=uri, user=user, password=password, roster_path=roster)
        # Smoke-check connectivity
        with eng.driver.session() as s:
            s.run("RETURN 1").single()
        yield eng
        eng.close()
    except Exception as exc:
        pytest.skip(f"eval graph not reachable: {exc}")


@pytest.fixture(scope="module")
def real_uuid(engine):
    """Pull a real RELATES_TO edge uuid from the eval graph."""
    with engine.driver.session() as s:
        row = s.run(
            "MATCH ()-[e:RELATES_TO]->() WHERE e.uuid IS NOT NULL "
            "RETURN e.uuid AS uuid LIMIT 1"
        ).single()
    if row is None:
        pytest.skip("no RELATES_TO edges with uuid in eval graph")
    return row["uuid"]


# ── verify: known-good id ────────────────────────────────────────────────────

class TestVerifyValid:
    def test_real_uuid_prefix_is_valid(self, engine, real_uuid):
        """8-char prefix of a real edge uuid must be returned as valid."""
        ref8 = real_uuid[:8]
        result = engine.verify([ref8])
        assert ref8 in result["valid"], f"Expected {ref8!r} to be valid; got {result}"

    def test_valid_list_contains_the_ref(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8])
        assert ref8 not in result["invalid"]

    def test_invalid_list_empty_for_known_good(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8])
        assert result["invalid"] == []

    def test_result_has_valid_and_invalid_keys(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8])
        assert "valid" in result and "invalid" in result


# ── verify: fabricated id ────────────────────────────────────────────────────

class TestVerifyInvalid:
    def test_fabricated_id_is_invalid(self, engine):
        result = engine.verify(["deadbeef"])
        assert "deadbeef" in result["invalid"]

    def test_fabricated_id_not_in_valid(self, engine):
        result = engine.verify(["deadbeef"])
        assert "deadbeef" not in result["valid"]

    def test_valid_list_empty_for_fabricated(self, engine):
        result = engine.verify(["deadbeef"])
        assert result["valid"] == []


# ── verify: mixed ────────────────────────────────────────────────────────────

class TestVerifyMixed:
    def test_mixed_valid_and_invalid(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8, "deadbeef"])
        assert ref8 in result["valid"]
        assert "deadbeef" in result["invalid"]

    def test_order_matches_valid_invalid_split(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8, "deadbeef"])
        # Both refs must appear exactly once across valid + invalid
        all_refs = result["valid"] + result["invalid"]
        assert sorted(all_refs) == sorted([ref8, "deadbeef"])


# ── verify: empty input ──────────────────────────────────────────────────────

class TestVerifyEmpty:
    def test_empty_refs_returns_empty_lists(self, engine):
        result = engine.verify([])
        assert result == {"valid": [], "invalid": []}

    def test_empty_refs_has_both_keys(self, engine):
        result = engine.verify([])
        assert "valid" in result and "invalid" in result


# ── verify: group_id scoping ─────────────────────────────────────────────────

class TestVerifyGroupId:
    def test_group_id_wrong_namespace_makes_valid_id_invalid(self, engine, real_uuid):
        """A valid uuid should NOT match under a non-existent group_id."""
        ref8 = real_uuid[:8]
        result = engine.verify([ref8], group_id="tg_nonexistent_ns_xyz")
        # With a wrong group_id the edge won't be found → invalid
        assert ref8 in result["invalid"]

    def test_group_id_none_still_works(self, engine, real_uuid):
        ref8 = real_uuid[:8]
        result = engine.verify([ref8], group_id=None)
        assert ref8 in result["valid"]
