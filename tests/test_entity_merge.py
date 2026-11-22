# SPDX-License-Identifier: AGPL-3.0-only
"""tests/test_entity_merge.py — entity_merge.py unit + live-graph smoke tests.

Unit tests use a fake in-memory driver that records every Cypher statement issued
(no graph, no I/O).  Live-graph tests run DRY-RUN ONLY against the eval graph:

  NEO4J_URI=bolt://localhost:7690
  NEO4J_USER=neo4j
  NEO4J_PASSWORD=mybench_local_pw

Safety invariants:
  • No Cypher issued by entity_merge.py may contain DELETE, DETACH, or REMOVE.
  • The live smoke never calls merge_group(write=True).
  • The eval graph node count is identical before and after the smoke.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ── path: ensure graphiti-feeder is importable ────────────────────────────────
_FEEDER_DIR = str(Path(__file__).parent.parent / "graphiti-feeder")
if _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

from entity_merge import find_dup_entities, merge_group, _pick_keeper  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# Fake driver infrastructure
# ─────────────────────────────────────────────────────────────────────────────

class _FakeResult:
    """Minimal neo4j Result substitute."""

    def __init__(self, rows: list[dict]):
        self._rows = rows

    def data(self) -> list[dict]:
        return list(self._rows)

    def single(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    """Records every (cypher, params) pair passed to .run().

    Pre-program responses via the `responses` dict: key = cypher substring trigger,
    value = list of dicts to return.  First match wins.  Falls back to empty list.
    """

    def __init__(self, responses: dict[str, list[dict]], log: list[tuple[str, dict]]):
        self._responses = responses
        self._log = log

    def run(self, cypher: str, *args: Any, **kwargs: Any) -> _FakeResult:
        # Merge positional dict arg (neo4j style) and kwargs.
        params: dict[str, Any] = {}
        if args and isinstance(args[0], dict):
            params.update(args[0])
        params.update(kwargs)
        self._log.append((cypher, params))

        for trigger, rows in self._responses.items():
            if trigger in cypher:
                return _FakeResult(rows)
        return _FakeResult([])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class FakeDriver:
    """Creates a new _FakeSession on every .session() call, sharing log + responses."""

    def __init__(self, responses: dict[str, list[dict]] | None = None):
        self.responses: dict[str, list[dict]] = responses or {}
        self.log: list[tuple[str, dict]] = []

    def session(self):
        return _FakeSession(self.responses, self.log)

    def close(self):
        pass

    @property
    def cypher_statements(self) -> list[str]:
        return [cypher for cypher, _ in self.log]


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────

def _make_dup_group(
    name: str = "Лена Флорист",
    group_id: str = "tg_100",
    uuids: list[str] | None = None,
    edge_counts: dict[str, int] | None = None,
) -> dict:
    uuids = uuids or ["uuid-A", "uuid-B", "uuid-C"]
    edge_counts = edge_counts or {"uuid-A": 3, "uuid-B": 10, "uuid-C": 1}
    return {
        "name": name,
        "group_id": group_id,
        "node_uuids": uuids,
        "edge_counts": edge_counts,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Unit: keeper selection
# ─────────────────────────────────────────────────────────────────────────────

class TestPickKeeper:
    """_pick_keeper must choose the node with the most edges."""

    def _make_driver_with_summaries(self, summaries: dict[str, str | None]) -> FakeDriver:
        """Driver whose summary query returns the given map."""
        def build_response(uid):
            summary = summaries.get(uid)
            return [{"summary": summary}]

        # We create a driver that returns the right summary for each uuid queried.
        driver = FakeDriver()

        class _SmartSession(_FakeSession):
            def run(self, cypher, *args, **kwargs):
                params: dict[str, Any] = {}
                if args and isinstance(args[0], dict):
                    params.update(args[0])
                params.update(kwargs)
                self._log.append((cypher, params))
                if "n.summary" in cypher:
                    uid = params.get("uuid", "")
                    return _FakeResult([{"summary": summaries.get(uid)}])
                return _FakeResult([])

        driver.session = lambda: _SmartSession(driver.responses, driver.log)  # type: ignore[method-assign]
        return driver

    def test_most_edges_wins(self):
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B", "uuid-C"],
            edge_counts={"uuid-A": 3, "uuid-B": 10, "uuid-C": 1},
        )
        driver = self._make_driver_with_summaries({"uuid-A": None, "uuid-B": None, "uuid-C": None})
        keeper = _pick_keeper(group, driver)
        assert keeper == "uuid-B", "uuid-B has the most edges and should be keeper"

    def test_tiebreak_summary_wins(self):
        group = _make_dup_group(
            uuids=["uuid-X", "uuid-Y"],
            edge_counts={"uuid-X": 5, "uuid-Y": 5},  # tie in edges
        )
        # uuid-Y has a summary, uuid-X does not.
        driver = self._make_driver_with_summaries({"uuid-X": None, "uuid-Y": "She is a screenwriter."})
        keeper = _pick_keeper(group, driver)
        assert keeper == "uuid-Y", "uuid-Y has a summary and should win the tiebreak"

    def test_tiebreak_lex_uuid(self):
        group = _make_dup_group(
            uuids=["uuid-Z", "uuid-A"],
            edge_counts={"uuid-Z": 5, "uuid-A": 5},  # tie; neither has summary
        )
        driver = self._make_driver_with_summaries({"uuid-Z": None, "uuid-A": None})
        keeper = _pick_keeper(group, driver)
        assert keeper == "uuid-A", "Lexicographically lowest uuid wins when all else ties"


# ─────────────────────────────────────────────────────────────────────────────
# Unit: find_dup_entities
# ─────────────────────────────────────────────────────────────────────────────

class TestFindDupEntities:
    """find_dup_entities must query for nodes with same (name, group_id) and count > 1."""

    def test_returns_groups_when_dups_exist(self):
        dup_rows = [
            {"name": "Лена Флорист", "gid": "tg_100", "uuids": ["uuid-A", "uuid-B", "uuid-C"]},
        ]
        # Edge count query returns 5 for any node queried.
        driver = FakeDriver(responses={
            "cnt > 1": dup_rows,
            "total": [{"total": 5}],
        })
        groups = find_dup_entities(driver)
        assert len(groups) == 1
        g = groups[0]
        assert g["name"] == "Лена Флорист"
        assert g["group_id"] == "tg_100"
        assert set(g["node_uuids"]) == {"uuid-A", "uuid-B", "uuid-C"}
        assert all(v == 5 for v in g["edge_counts"].values())

    def test_returns_empty_when_no_dups(self):
        driver = FakeDriver(responses={"cnt > 1": []})
        groups = find_dup_entities(driver)
        assert groups == []

    def test_group_id_filter_passes_param(self):
        driver = FakeDriver(responses={"cnt > 1": []})
        find_dup_entities(driver, group_id="tg_42")
        # The gid param must appear in at least one logged call.
        gid_used = any(
            params.get("gid") == "tg_42"
            for _, params in driver.log
        )
        assert gid_used, "group_id filter must pass gid=$gid to the query"


# ─────────────────────────────────────────────────────────────────────────────
# Unit: merge_group dry-run
# ─────────────────────────────────────────────────────────────────────────────

class TestMergeGroupDryRun:
    """In dry-run mode merge_group must NOT issue any write Cypher."""

    def _summary_driver(self, summaries: dict[str, str | None]) -> FakeDriver:
        driver = FakeDriver()

        class _SmartSession(_FakeSession):
            def run(self, cypher, *args, **kwargs):
                params: dict[str, Any] = {}
                if args and isinstance(args[0], dict):
                    params.update(args[0])
                params.update(kwargs)
                self._log.append((cypher, params))
                if "n.summary" in cypher:
                    uid = params.get("uuid", "")
                    return _FakeResult([{"summary": summaries.get(uid)}])
                return _FakeResult([])

        driver.session = lambda: _SmartSession(driver.responses, driver.log)  # type: ignore[method-assign]
        return driver

    def test_dry_run_produces_no_writes(self):
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B"],
            edge_counts={"uuid-A": 2, "uuid-B": 8},
        )
        driver = self._summary_driver({"uuid-A": None, "uuid-B": None})
        result = merge_group(driver, group, write=False)

        assert result["dry_run"] is True
        assert result["edges_redirected"] == 0
        assert result["keeper"] == "uuid-B"
        assert result["merged"] == ["uuid-A"]

        # No write Cypher should have been issued.
        write_keywords = re.compile(r"\b(CREATE|SET|MERGE)\b", re.IGNORECASE)
        write_statements = [
            cypher for cypher in driver.cypher_statements
            if write_keywords.search(cypher)
        ]
        assert write_statements == [], (
            f"Dry-run issued write Cypher statements: {write_statements}"
        )

    def test_idempotency_skips_already_merged_nodes(self):
        """find_dup_entities already filters merged_into IS NULL, but merge_group
        must also be safe if a node somehow slips through: merged list excludes keeper."""
        group = _make_dup_group(
            uuids=["uuid-KEEPER"],  # single node — nothing to merge
            edge_counts={"uuid-KEEPER": 5},
        )
        driver = self._summary_driver({"uuid-KEEPER": None})
        result = merge_group(driver, group, write=False)
        assert result["merged"] == [], "No non-keeper nodes → merged list is empty"
        assert result["edges_redirected"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# Unit: merge_group write — edge redirection assertions
# ─────────────────────────────────────────────────────────────────────────────

class TestMergeGroupWrite:
    """In write mode, merge_group must:
      - CREATE new edges on the keeper (for each incident edge on dup nodes).
      - SET redirected_to + invalid_at on original edges.
      - SET merged_into + merged_at on dup nodes.
      - NEVER issue DELETE, DETACH, or REMOVE.
    """

    def _make_write_driver(
        self,
        out_edges: list[dict] | None = None,
        in_edges: list[dict] | None = None,
    ) -> FakeDriver:
        """Driver pre-programmed with outgoing and incoming edges for the dup node."""
        out_edges = out_edges or [
            {"r": {"uuid": "edge-1", "fact": "She writes scripts.", "group_id": "tg_100"}, "target_uuid": "uuid-TARGET"}
        ]
        in_edges = in_edges or [
            {"r": {"uuid": "edge-2", "fact": "Works with Таня.", "group_id": "tg_100"}, "source_uuid": "uuid-SOURCE"}
        ]
        driver = FakeDriver()

        class _WriteSession(_FakeSession):
            def run(self, cypher, *args, **kwargs):
                params: dict[str, Any] = {}
                if args and isinstance(args[0], dict):
                    params.update(args[0])
                params.update(kwargs)
                self._log.append((cypher, params))

                if "n.summary" in cypher:
                    uid = params.get("uuid", "")
                    return _FakeResult([{"summary": None}])
                if "-[r:RELATES_TO]->(target)" in cypher and "redirected_to IS NULL" in cypher:
                    return _FakeResult(out_edges)
                if "(source)-[r:RELATES_TO]->" in cypher and "redirected_to IS NULL" in cypher:
                    return _FakeResult(in_edges)
                # All MENTIONS / GAZ_MENTIONS queries return empty (no such edges in this fixture).
                return _FakeResult([])

        driver.session = lambda: _WriteSession(driver.responses, driver.log)  # type: ignore[method-assign]
        return driver

    def test_write_creates_edges_on_keeper(self):
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B"],
            edge_counts={"uuid-A": 2, "uuid-B": 8},
        )
        driver = self._make_write_driver()
        result = merge_group(driver, group, write=True)

        assert result["dry_run"] is False
        assert result["keeper"] == "uuid-B"
        assert result["merged"] == ["uuid-A"]
        # At least 1 edge redirected (out-edge + in-edge = 2).
        assert result["edges_redirected"] >= 1

        # There must be at least one CREATE statement in the log.
        create_stmts = [c for c in driver.cypher_statements if "CREATE" in c]
        assert create_stmts, "Write mode must CREATE edges on the keeper"

    def test_write_sets_redirected_to_on_original_edges(self):
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B"],
            edge_counts={"uuid-A": 2, "uuid-B": 8},
        )
        driver = self._make_write_driver()
        merge_group(driver, group, write=True)

        # At least one statement must SET redirected_to.
        set_redirect = [c for c in driver.cypher_statements if "redirected_to" in c and "SET" in c]
        assert set_redirect, "Write mode must SET redirected_to on original edges"

    def test_write_sets_merged_into_on_dup_node(self):
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B"],
            edge_counts={"uuid-A": 2, "uuid-B": 8},
        )
        driver = self._make_write_driver()
        merge_group(driver, group, write=True)

        set_merged = [c for c in driver.cypher_statements if "merged_into" in c and "SET" in c]
        assert set_merged, "Write mode must SET merged_into on dup nodes"

    def test_no_destructive_cypher_in_write_mode(self):
        """No DELETE, DETACH, or REMOVE should ever appear in any Cypher statement."""
        group = _make_dup_group(
            uuids=["uuid-A", "uuid-B"],
            edge_counts={"uuid-A": 2, "uuid-B": 8},
        )
        driver = self._make_write_driver()
        merge_group(driver, group, write=True)

        destructive = re.compile(r"\b(DELETE|DETACH|REMOVE)\b", re.IGNORECASE)
        bad = [c for c in driver.cypher_statements if destructive.search(c)]
        assert bad == [], (
            f"Destructive Cypher keywords found in write mode: {bad}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Static safety check: no DELETE/DETACH/REMOVE in entity_merge.py source
# ─────────────────────────────────────────────────────────────────────────────

class TestSourceSafetyStaticCheck:
    """grep the source file itself for forbidden Cypher keywords.

    Comments are acceptable (the file documents the guarantee).  We strip comment
    lines before checking.
    """

    def test_no_destructive_keywords_in_non_comment_lines(self):
        source_path = Path(__file__).parent.parent / "graphiti-feeder" / "entity_merge.py"
        assert source_path.exists(), f"Source not found: {source_path}"

        source = source_path.read_text(encoding="utf-8")
        destructive = re.compile(r"\b(DELETE|DETACH|REMOVE)\b", re.IGNORECASE)

        bad_lines = []
        in_docstring = False
        docstring_char = ""
        for lineno, line in enumerate(source.splitlines(), start=1):
            stripped = line.strip()

            # Track triple-quoted docstring blocks (they are documentation, not executable Cypher).
            if not in_docstring:
                for marker in ('"""', "'''"):
                    count = stripped.count(marker)
                    if count >= 2:
                        # Opens and closes on same line — not a block, skip entirely.
                        break
                    if count == 1:
                        in_docstring = True
                        docstring_char = marker
                        break
                if in_docstring:
                    continue  # this line opens the docstring — skip it
            else:
                if docstring_char in stripped:
                    in_docstring = False
                continue  # inside docstring — skip

            # Skip pure comment lines.
            if stripped.startswith("#"):
                continue

            # Strip inline comments before checking.
            code_part = stripped.split("#")[0]
            if destructive.search(code_part):
                bad_lines.append((lineno, line.rstrip()))

        assert bad_lines == [], (
            "entity_merge.py contains destructive Cypher keywords outside comments/docstrings:\n"
            + "\n".join(f"  line {n}: {l}" for n, l in bad_lines)
        )


# ─────────────────────────────────────────────────────────────────────────────
# Live smoke: eval graph DRY-RUN ONLY
# ─────────────────────────────────────────────────────────────────────────────

EVAL_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7690")
EVAL_USER = os.environ.get("NEO4J_USER", "neo4j")
EVAL_PASSWORD = os.environ.get("NEO4J_PASSWORD", "mybench_local_pw")

# Mark live tests so they can be skipped without the eval graph running.
_live = pytest.mark.skipif(
    os.environ.get("SKIP_LIVE_TESTS", "0") == "1",
    reason="SKIP_LIVE_TESTS=1 set — skipping eval-graph smoke tests",
)


def _eval_driver():
    from neo4j import GraphDatabase  # type: ignore[import]
    return GraphDatabase.driver(EVAL_URI, auth=(EVAL_USER, EVAL_PASSWORD))


def _count_entity_nodes(driver) -> int:
    with driver.session() as s:
        result = s.run("MATCH (n:Entity) RETURN count(n) AS cnt").single()
        return result["cnt"] if result else 0


@pytest.mark.live
class TestLiveSmokeEvalGraph:
    """DRY-RUN ONLY smoke against the eval graph (bolt://localhost:7690).

    These tests MUST NOT mutate the graph.  --write is never passed.
    """

    @_live
    def test_find_dup_entities_returns_results(self):
        """find_dup_entities should return at least 1 dup group on the eval graph
        (the eval baseline is known to contain duplicates from Graphiti ingestion)."""
        driver = _eval_driver()
        try:
            groups = find_dup_entities(driver)
        finally:
            driver.close()

        # The eval graph is expected to have entity dups; warn if none found.
        # We do NOT hard-assert len >= 1 because a freshly reset graph might have none.
        # Instead we assert the return type is correct.
        assert isinstance(groups, list), "find_dup_entities must return a list"
        for g in groups:
            assert "name" in g
            assert "group_id" in g
            assert "node_uuids" in g
            assert "edge_counts" in g
            assert isinstance(g["node_uuids"], list) and len(g["node_uuids"]) > 1

    @_live
    def test_dry_run_does_not_mutate_eval_graph(self):
        """merge_group(write=False) must leave the Entity node count unchanged."""
        driver = _eval_driver()
        try:
            count_before = _count_entity_nodes(driver)
            groups = find_dup_entities(driver)

            if not groups:
                pytest.skip("No dup groups found on eval graph — nothing to smoke-test")

            # Run dry-run on the first group only.
            result = merge_group(driver, groups[0], write=False)
            count_after = _count_entity_nodes(driver)
        finally:
            driver.close()

        assert result["dry_run"] is True
        assert result["edges_redirected"] == 0, "Dry-run must redirect zero edges"
        assert count_before == count_after, (
            f"Eval graph Entity count changed during dry-run: {count_before} → {count_after}"
        )
        # Keeper must be one of the group's node uuids.
        assert result["keeper"] in groups[0]["node_uuids"]

    @_live
    def test_dry_run_computes_keeper_without_writing(self):
        """merge_group(write=False) returns a valid keeper uuid and non-empty merged list."""
        driver = _eval_driver()
        try:
            groups = find_dup_entities(driver)
            if not groups:
                pytest.skip("No dup groups found on eval graph")

            first_group = groups[0]
            result = merge_group(driver, first_group, write=False)
        finally:
            driver.close()

        assert result["keeper"] in first_group["node_uuids"]
        assert isinstance(result["merged"], list)
        # keeper must NOT be in merged list.
        assert result["keeper"] not in result["merged"]
        # merged + keeper = full set.
        assert set(result["merged"]) | {result["keeper"]} == set(first_group["node_uuids"])
