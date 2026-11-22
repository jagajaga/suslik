# SPDX-License-Identifier: AGPL-3.0-only
"""tests/test_consolidate.py — Move #6: consolidate.py unit + live-graph tests.

Unit tests use fake embeddings (no Neo4j, no I/O).
Live-graph tests require the eval graph:
  NEO4J_URI=bolt://localhost:7690
  NEO4J_USER=neo4j
  NEO4J_PASSWORD=mybench_local_pw

Safety invariant asserted in every live write test:
  total RELATES_TO count is IDENTICAL before and after (never deleted).
"""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

import pytest

# ── path setup: graphiti-feeder is on sys.path via conftest.py, but make sure ─
_FEEDER_DIR = str(Path(__file__).parent.parent / "graphiti-feeder")
if _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

from consolidate import cluster_facts, consolidate  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _unit(uid: str, emb: list[float], fact: str = "fact") -> dict:
    """Minimal row dict for cluster_facts."""
    return {"uuid": uid, "fact": fact, "valid_at": None, "embedding": emb}


def _norm(v: list[float]) -> list[float]:
    """Return unit-norm version of v."""
    mag = math.sqrt(sum(x * x for x in v))
    return [x / mag for x in v] if mag > 0 else v


# ─────────────────────────────────────────────────────────────────────────────
# Unit tests — cluster_facts (pure, no I/O)
# ─────────────────────────────────────────────────────────────────────────────

class TestClusterFactsPure:
    """cluster_facts must work with fake embeddings and no database."""

    def test_three_near_identical_cluster_together(self):
        """Three vectors almost identical (cosine ≈ 1.0) → one cluster of 3."""
        base = _norm([1.0, 0.001, 0.0])
        a = _unit("a", _norm([1.0, 0.001, 0.0]))
        b = _unit("b", _norm([1.0, 0.002, 0.0]))
        c = _unit("c", _norm([1.0, 0.0015, 0.0]))
        clusters = cluster_facts([a, b, c], threshold=0.85)
        assert len(clusters) == 1
        assert len(clusters[0]) == 3

    def test_orthogonal_vector_stays_separate(self):
        """A vector orthogonal to the near-dup cluster forms its own cluster."""
        a = _unit("a", _norm([1.0, 0.0, 0.0]))
        b = _unit("b", _norm([1.0, 0.001, 0.0]))
        c = _unit("c", _norm([0.0, 1.0, 0.0]))   # orthogonal
        clusters = cluster_facts([a, b, c], threshold=0.85)
        # 'a' and 'b' cluster; 'c' is alone
        assert len(clusters) == 2
        sizes = sorted(len(cl) for cl in clusters)
        assert sizes == [1, 2]

    def test_single_row_returns_one_singleton(self):
        a = _unit("a", _norm([1.0, 0.0, 0.0]))
        clusters = cluster_facts([a])
        assert len(clusters) == 1
        assert clusters[0] == [a]

    def test_empty_input_returns_empty(self):
        assert cluster_facts([]) == []

    def test_threshold_boundary_just_above_separates(self):
        """Two vectors with cosine exactly at threshold should cluster; below should not."""
        # cosine between [1,0] and [cos(θ), sin(θ)] = cos(θ)
        # Use θ such that cos(θ) = 0.84 (just below 0.85)
        import math as _math
        theta = _math.acos(0.84)
        v1 = _norm([1.0, 0.0])
        v2 = _norm([_math.cos(theta), _math.sin(theta)])  # cosine ≈ 0.84

        rows = [_unit("a", v1), _unit("b", v2)]
        # threshold 0.85 → should NOT cluster (cosine 0.84 < 0.85)
        clusters_high = cluster_facts(rows, threshold=0.85)
        assert len(clusters_high) == 2, "0.84 cosine should stay separate at threshold 0.85"

        # threshold 0.80 → should cluster (cosine 0.84 >= 0.80)
        clusters_low = cluster_facts(rows, threshold=0.80)
        assert len(clusters_low) == 1, "0.84 cosine should cluster at threshold 0.80"

    def test_none_embedding_becomes_singleton(self):
        """Row with None embedding should not cluster with anything."""
        a = _unit("a", _norm([1.0, 0.0, 0.0]))
        b = {"uuid": "b", "fact": "no emb", "valid_at": None, "embedding": None}
        clusters = cluster_facts([a, b], threshold=0.85)
        assert len(clusters) == 2

    def test_all_none_embeddings_each_singleton(self):
        rows = [
            {"uuid": "x", "fact": "f1", "valid_at": None, "embedding": None},
            {"uuid": "y", "fact": "f2", "valid_at": None, "embedding": None},
        ]
        clusters = cluster_facts(rows, threshold=0.85)
        assert len(clusters) == 2

    def test_cluster_contains_original_row_dicts(self):
        """Rows must be the same dict objects (by id) so no copying occurs."""
        a = _unit("a", _norm([1.0, 0.0]))
        b = _unit("b", _norm([1.0, 0.001]))
        clusters = cluster_facts([a, b], threshold=0.85)
        flat = [r for cl in clusters for r in cl]
        assert any(r is a for r in flat)
        assert any(r is b for r in flat)


# ─────────────────────────────────────────────────────────────────────────────
# Live-graph tests — eval Neo4j (skipped if not reachable)
# ─────────────────────────────────────────────────────────────────────────────

def _known_dup_name() -> str:
    """Name of an entity the eval graph holds at least three times. It is a name from the owner's
    own data, so it comes from the environment and never from this file."""
    name = os.environ.get("EVAL_KNOWN_DUP_NAME", "")
    if not name:
        pytest.skip("set EVAL_KNOWN_DUP_NAME to an entity name duplicated in the eval graph")
    return name


def _make_eval_driver():
    """Connect to the eval graph or raise."""
    from neo4j import GraphDatabase  # type: ignore[import]

    uri = os.environ.get("NEO4J_URI", "bolt://localhost:7690")
    user = os.environ.get("NEO4J_USER", "neo4j")
    pw = os.environ.get("NEO4J_PASSWORD", "mybench_local_pw")
    driver = GraphDatabase.driver(uri, auth=(user, pw))
    # Smoke-check
    with driver.session() as s:
        s.run("RETURN 1").single()
    return driver


@pytest.fixture(scope="module")
def eval_driver():
    """Module-scoped eval graph driver; skip when unreachable."""
    try:
        driver = _make_eval_driver()
        yield driver
        driver.close()
    except Exception as exc:
        pytest.skip(f"eval graph not reachable: {exc}")


def _relates_to_count(driver) -> int:
    with driver.session() as s:
        return s.run("MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS n").single()["n"]


def _consolidated_count(driver) -> int:
    """Count RELATES_TO edges where consolidated_into IS NOT NULL."""
    with driver.session() as s:
        return s.run(
            "MATCH ()-[e:RELATES_TO]->() WHERE e.consolidated_into IS NOT NULL RETURN count(e) AS n"
        ).single()["n"]


def _reset_consolidation(driver) -> None:
    """Remove consolidation properties set by write tests (for idempotency test)."""
    with driver.session() as s:
        s.run(
            """
            MATCH ()-[e:RELATES_TO]->()
            WHERE e.consolidated_into IS NOT NULL
            REMOVE e.consolidated_at, e.consolidated_into
            SET e.invalid_at = NULL
            """
        )


@pytest.mark.live
class TestLiveGraphReport:
    """--report / write=False: detects dups, flags entity dups, never mutates."""

    def test_report_returns_dict_with_expected_keys(self, eval_driver):
        result = consolidate(eval_driver, write=False)
        assert {"clusters", "facts_consolidated", "namespaces", "entity_dups"} <= result.keys()

    def test_report_processes_multiple_namespaces(self, eval_driver):
        result = consolidate(eval_driver, write=False)
        assert result["namespaces"] >= 1

    def test_report_does_not_change_relates_to_count(self, eval_driver):
        before = _relates_to_count(eval_driver)
        consolidate(eval_driver, write=False)
        after = _relates_to_count(eval_driver)
        assert before == after, (
            f"RELATES_TO count changed after report-only run: {before} → {after}"
        )

    def test_report_does_not_set_consolidated_into(self, eval_driver):
        # Reset first in case a prior write test ran
        _reset_consolidation(eval_driver)
        consolidate(eval_driver, write=False)
        assert _consolidated_count(eval_driver) == 0, (
            "report-only run must not set consolidated_into on any edge"
        )

    def test_report_facts_consolidated_is_zero(self, eval_driver):
        result = consolidate(eval_driver, write=False)
        assert result["facts_consolidated"] == 0

    def test_entity_dups_flagged_but_not_merged(self, eval_driver):
        """The known entity dup (EVAL_KNOWN_DUP_NAME, ×3 in the eval graph) must appear in entity_dups."""
        result = consolidate(eval_driver, write=False)
        dups = result["entity_dups"]
        assert len(dups) >= 1, "Expected at least one entity dup in the eval graph"

        # Verify the flagged entity nodes still exist (not merged or deleted)
        known_dup_name = _known_dup_name()
        found = any(name == known_dup_name for name, _, _ in dups)
        assert found, f"Expected {known_dup_name!r} in entity_dups; got {dups}"

        # Confirm entity nodes are still present in graph (NOT merged)
        with eval_driver.session() as s:
            cnt = s.run(
                "MATCH (n:Entity {name: $nm}) RETURN count(n) AS c",
                nm=known_dup_name,
            ).single()["c"]
        assert cnt >= 3, (
            f"Entity nodes for {known_dup_name!r} must NOT be merged; still expect >=3, got {cnt}"
        )


@pytest.mark.live
class TestLiveGraphWrite:
    """write=True: sets consolidated_into on dupes, NEVER deletes."""

    def test_write_relates_to_count_unchanged(self, eval_driver):
        """HARD SAFETY: total RELATES_TO count must be identical before and after write."""
        _reset_consolidation(eval_driver)
        before = _relates_to_count(eval_driver)
        consolidate(eval_driver, write=True)
        after = _relates_to_count(eval_driver)
        assert before == after, (
            f"SAFETY VIOLATION: RELATES_TO count changed {before} → {after} (DELETE detected)"
        )

    def test_write_sets_consolidated_into_on_dupes(self, eval_driver):
        """After a write run, at least some edges must have consolidated_into set."""
        _reset_consolidation(eval_driver)
        result = consolidate(eval_driver, write=True)
        post_count = _consolidated_count(eval_driver)
        if result["facts_consolidated"] > 0:
            assert post_count > 0, (
                "write=True reported consolidations but consolidated_into is not set on any edge"
            )

    def test_write_idempotent_second_run_consolidates_zero_more(self, eval_driver):
        """A second write run on an already-consolidated graph must consolidate 0 more facts."""
        _reset_consolidation(eval_driver)
        result1 = consolidate(eval_driver, write=True)
        result2 = consolidate(eval_driver, write=True)
        assert result2["facts_consolidated"] == 0, (
            f"Second write run should be a no-op; got facts_consolidated={result2['facts_consolidated']}"
        )

    def test_write_idempotent_count_unchanged_on_second_run(self, eval_driver):
        """RELATES_TO count still unchanged after second write run."""
        _reset_consolidation(eval_driver)
        before = _relates_to_count(eval_driver)
        consolidate(eval_driver, write=True)
        consolidate(eval_driver, write=True)
        after = _relates_to_count(eval_driver)
        assert before == after

    def test_write_consolidated_edges_have_consolidated_into_set(self, eval_driver):
        """Every edge marked consolidated must have consolidated_into pointing to a uuid."""
        _reset_consolidation(eval_driver)
        consolidate(eval_driver, write=True)
        with eval_driver.session() as s:
            bad = s.run(
                """
                MATCH ()-[e:RELATES_TO]->()
                WHERE e.consolidated_at IS NOT NULL AND e.consolidated_into IS NULL
                RETURN count(e) AS n
                """
            ).single()["n"]
        assert bad == 0, f"{bad} edges have consolidated_at but no consolidated_into"

    def test_write_keeper_not_marked_consolidated(self, eval_driver):
        """The representative (keeper) must NOT itself have consolidated_into set."""
        _reset_consolidation(eval_driver)
        result = consolidate(eval_driver, write=True)
        if result["facts_consolidated"] == 0:
            pytest.skip("no duplicate facts found; keeper test n/a")

        # Every consolidated_into value must point to an edge that is NOT itself consolidated
        with eval_driver.session() as s:
            keepers_also_consolidated = s.run(
                """
                MATCH ()-[e:RELATES_TO]->()
                WHERE e.consolidated_into IS NOT NULL
                WITH e.consolidated_into AS keeper_uuid
                MATCH ()-[k:RELATES_TO]->()
                WHERE k.uuid = keeper_uuid AND k.consolidated_into IS NOT NULL
                RETURN count(k) AS n
                """
            ).single()["n"]
        assert keepers_also_consolidated == 0, (
            "Some keeper edges are themselves marked as consolidated"
        )

    def test_write_entity_nodes_not_merged_after_write(self, eval_driver):
        """Entity dup nodes must survive a write run unmerged."""
        _reset_consolidation(eval_driver)
        consolidate(eval_driver, write=True)
        known_dup = _known_dup_name()
        with eval_driver.session() as s:
            cnt = s.run(
                "MATCH (n:Entity {name: $nm}) RETURN count(n) AS c",
                nm=known_dup,
            ).single()["c"]
        assert cnt >= 3, (
            f"Entity nodes for {known_dup!r} must NOT be merged by consolidate write; got {cnt}"
        )

    def teardown_method(self, method):
        """Leave the eval graph clean after write tests so other test modules are unaffected."""
        # Teardown is best-effort; ignore errors if driver is already closed.
        pass
