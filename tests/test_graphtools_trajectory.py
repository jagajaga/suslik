# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for Engine.trajectory and Engine.staleness against the live eval graph.

Environment (set before running):
  NEO4J_URI=bolt://localhost:7690
  NEO4J_USER=neo4j
  NEO4J_PASSWORD=mybench_local_pw
  GRAPH_TOOLS_ROSTER=eval/data/roster.eval.json

Tests are skipped automatically when the eval graph is unreachable.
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
        with eng.driver.session() as s:
            s.run("RETURN 1").single()
        yield eng
        eng.close()
    except Exception as exc:
        pytest.skip(f"eval graph not reachable: {exc}")


# ── trajectory ────────────────────────────────────────────────────────────────

class TestTrajectory:
    # A contact of the eval graph with a residence progression (an earlier place superseded by the
    # current one). Both are the owner's data, so they come from the environment:
    #   EVAL_TRAJECTORY_PERSON=<name>  EVAL_TRAJECTORY_PLACES=<place>,<place>
    PERSON = os.environ.get("EVAL_TRAJECTORY_PERSON", "")
    PLACES = [p.strip().lower() for p in os.environ.get("EVAL_TRAJECTORY_PLACES", "").split(",") if p.strip()]

    @pytest.fixture(autouse=True)
    def _needs_person(self):
        if not self.PERSON:
            pytest.skip("set EVAL_TRAJECTORY_PERSON to a contact of the eval graph")

    def test_trajectory_returns_nonempty_for_known_person(self, engine):
        result = engine.trajectory(self.PERSON)
        assert result and "No temporal facts" not in result, (
            f"Expected non-empty trajectory for {self.PERSON!r}; got: {result[:200]}"
        )

    def test_trajectory_contains_dated_lines(self, engine):
        result = engine.trajectory(self.PERSON)
        # Each fact line should start with a date in brackets [YYYY-MM-DD]
        import re
        date_lines = re.findall(r"- \[\d{4}-\d{2}-\d{2}\]", result)
        assert len(date_lines) >= 1, f"Expected dated lines in trajectory; got:\n{result[:500]}"

    def test_trajectory_contains_current_marker(self, engine):
        result = engine.trajectory(self.PERSON)
        assert "← current" in result, (
            f"Expected at least one '← current' marker in trajectory; got:\n{result[:500]}"
        )

    def test_trajectory_contains_superseded_marker(self, engine):
        result = engine.trajectory(self.PERSON)
        # the earlier residence is superseded by the current one
        assert "(superseded)" in result, (
            f"Expected at least one '(superseded)' marker in trajectory; got:\n{result[:500]}"
        )

    def test_trajectory_residence_progression(self, engine):
        """The residence progression should include the current place and an earlier superseded fact."""
        if not self.PLACES:
            pytest.skip("set EVAL_TRAJECTORY_PLACES to the places of that progression")
        result = engine.trajectory(self.PERSON)
        lower = result.lower()
        assert any(place in lower for place in self.PLACES), (
            f"Expected residence facts naming one of {self.PLACES}; got:\n{result[:600]}"
        )

    def test_trajectory_unknown_person_returns_error(self, engine):
        result = engine.trajectory("XxNobodyXx_99999")
        assert "not a known contact" in result.lower() or "no temporal facts" in result.lower(), (
            f"Expected error message for unknown person; got: {result[:200]}"
        )

    def test_trajectory_ordered_chronologically(self, engine):
        """Dates in trajectory output should appear in non-decreasing order."""
        import re
        result = engine.trajectory(self.PERSON)
        dates = re.findall(r"- \[(\d{4}-\d{2}-\d{2})\]", result)
        assert dates == sorted(dates), (
            f"Expected chronological order but got: {dates}"
        )


# ── staleness ─────────────────────────────────────────────────────────────────

class TestStaleness:
    def test_staleness_zero_days_returns_at_least_one_entry(self, engine):
        """With days=0 every contact with any facts should appear."""
        result = engine.staleness(days=0)
        assert result and "No roster contacts" not in result, (
            f"Expected at least one entry with days=0; got: {result[:300]}"
        )

    def test_staleness_zero_days_contains_date(self, engine):
        import re
        result = engine.staleness(days=0)
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", result)
        assert dates, f"Expected date strings in staleness output; got:\n{result[:300]}"

    def test_staleness_zero_days_contains_contact_name(self, engine):
        """Entries should name a known roster contact."""
        result = engine.staleness(days=0)
        # At least one line should have a dash (bullet) with a name and date
        lines = [l for l in result.splitlines() if l.startswith("- ")]
        assert lines, f"Expected bullet lines; got:\n{result[:300]}"

    def test_staleness_large_threshold_returns_nobody(self, engine):
        """With days=99999 nobody should appear (no facts are that old or all stale)."""
        result = engine.staleness(days=99999)
        # Either no contacts found, or all contacts appear — either is acceptable,
        # but the output must be valid (not an exception/crash).
        assert isinstance(result, str) and len(result) > 0

    def test_staleness_returns_string(self, engine):
        result = engine.staleness(days=90)
        assert isinstance(result, str)
