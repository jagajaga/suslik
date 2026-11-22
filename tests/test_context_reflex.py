# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for graph-tools/context_reflex.py (Move #7).

Unit tests use FAKE gazetteer + FAKE engine that record calls and return canned
one-liners.  One live-graph smoke test runs against bolt://localhost:7690 and is
skipped when the eval roster or env vars are absent.
"""

from __future__ import annotations

import os
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

# ── ensure graph-tools/ and graphiti-feeder/ are on sys.path ────────────────
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_GRAPH_TOOLS = os.path.join(_PROJECT_ROOT, "graph-tools")
_FEEDER = os.path.join(_PROJECT_ROOT, "graphiti-feeder")

for _d in (_GRAPH_TOOLS, _FEEDER):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import gazetteer as _gz
import context_reflex as cr

# ---------------------------------------------------------------------------
# Fake helpers
# ---------------------------------------------------------------------------

FAKE_ROSTER = {
    "uid_alice": {
        "canonical": "Alice",
        "aliases": ["Alya"],
        "is_group": False,
        "group_id": "tg_uid_alice",
    },
    "uid_bob": {
        "canonical": "Bob Smith",
        "aliases": ["Bobby"],
        "is_group": False,
        "group_id": "tg_uid_bob",
    },
    "uid_carol": {
        "canonical": "Carol",
        "aliases": [],
        "is_group": False,
        "group_id": "tg_uid_carol",
    },
    "uid_dave": {
        "canonical": "Dave",
        "aliases": [],
        "is_group": False,
        "group_id": "tg_uid_dave",
    },
}

CANNED_SUMMARIES = {
    "uid_alice": "Frontend engineer at Acme, lives in Berlin",
    "uid_bob": "Person A, partner at Org A",
    "uid_carol": "Product designer, based in Madrid",
    "uid_dave": "Data scientist, into cycling",
}


class FakeSession:
    """Minimal fake that mimics neo4j session.run().single() for summary lookup."""

    def __init__(self, uid_summaries: dict[str, str]) -> None:
        self._uid_summaries = uid_summaries
        self.calls: list[tuple] = []

    def run(self, cypher: str, **params: Any):
        self.calls.append((cypher, params))
        # Extract uid from the group_id param "tg_<uid>"
        g = params.get("g", "")
        uid = g[3:] if g.startswith("tg_") else g
        summary = self._uid_summaries.get(uid)

        result = MagicMock()
        if summary:
            single = MagicMock()
            single.__getitem__ = MagicMock(
                side_effect=lambda k: summary if k == "summ" else None
            )
            result.single.return_value = single
        else:
            result.single.return_value = None
        return result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class FakeEngine:
    """Fake engine that returns canned one-liners via a FakeSession."""

    def __init__(self, uid_summaries: dict[str, str], uid_canon: dict[str, str]) -> None:
        self._session = FakeSession(uid_summaries)
        self.uid2canon: dict[str, str] = uid_canon
        # Expose a driver.session() context-manager compatible object.
        self.driver = MagicMock()
        self.driver.session.return_value = self._session


class ErrorEngine:
    """Engine whose driver.session() always raises — for fail-open tests."""

    def __init__(self) -> None:
        self.uid2canon: dict[str, str] = {"uid_alice": "Alice"}
        driver = MagicMock()
        driver.session.side_effect = RuntimeError("DB exploded")
        self.driver = driver


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def gaz():
    return _gz.build_gazetteer(FAKE_ROSTER)


@pytest.fixture()
def engine():
    uid_canon = {uid: v["canonical"] for uid, v in FAKE_ROSTER.items()}
    return FakeEngine(CANNED_SUMMARIES, uid_canon)


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------

class TestPointersHit:
    def test_single_mention_returns_block(self, gaz, engine):
        result = cr.pointers("I need to meet Alice tomorrow", gaz, engine)
        assert result != ""
        assert "Alice" in result
        assert "Frontend engineer" in result

    def test_block_has_expected_header(self, gaz, engine):
        result = cr.pointers("Talk to Alice about the project", gaz, engine)
        assert result.startswith("Known contacts mentioned")

    def test_alias_resolves_to_canonical(self, gaz, engine):
        result = cr.pointers("Bobby sent me a message", gaz, engine)
        # Bobby is alias for Bob Smith
        assert "Bob Smith" in result
        assert "partner at Org A" in result

    def test_multiple_mentions_all_in_block(self, gaz, engine):
        result = cr.pointers("Alice and Bob Smith are both invited", gaz, engine)
        assert "Alice" in result
        assert "Bob Smith" in result

    def test_mention_order_preserved(self, gaz, engine):
        result = cr.pointers("Bob Smith then Alice joined", gaz, engine)
        lines = [l for l in result.splitlines() if l.startswith("-")]
        names = [l.split("—")[0].strip("- ").strip() for l in lines]
        assert names[0] == "Bob Smith"
        assert names[1] == "Alice"


class TestPointersNoHit:
    def test_no_roster_mention_returns_empty(self, gaz, engine):
        result = cr.pointers("The weather is nice today", gaz, engine)
        assert result == ""

    def test_empty_text_returns_empty(self, gaz, engine):
        assert cr.pointers("", gaz, engine) == ""

    def test_empty_gaz_returns_empty(self, engine):
        empty_gaz = _gz.build_gazetteer({})
        result = cr.pointers("Alice is here", empty_gaz, engine)
        assert result == ""


class TestFailOpen:
    def test_engine_raises_returns_empty(self, gaz):
        bad_engine = ErrorEngine()
        # Should NOT raise; returns "" instead.
        result = cr.pointers("Alice is here", gaz, bad_engine)
        assert result == ""

    def test_none_engine_returns_empty(self, gaz):
        result = cr.pointers("Alice is here", gaz, None)  # type: ignore[arg-type]
        assert result == ""

    def test_none_gaz_returns_empty(self, engine):
        result = cr.pointers("Alice is here", None, engine)  # type: ignore[arg-type]
        assert result == ""


class TestMaxPointers:
    def test_capped_at_max_pointers(self, engine):
        """When 4 contacts are named but max_pointers=2, only 2 lines returned."""
        all_four_roster = {**FAKE_ROSTER}
        big_gaz = _gz.build_gazetteer(all_four_roster)
        text = "Alice, Bob Smith, Carol, and Dave should all attend"
        result = cr.pointers(text, big_gaz, engine, max_pointers=2)
        lines = [l for l in result.splitlines() if l.startswith("-")]
        assert len(lines) == 2

    def test_max_pointers_default_is_three(self, engine):
        """Default cap is 3."""
        big_gaz = _gz.build_gazetteer(FAKE_ROSTER)
        text = "Alice, Bob Smith, Carol and Dave should all attend"
        result = cr.pointers(text, big_gaz, engine)
        lines = [l for l in result.splitlines() if l.startswith("-")]
        assert len(lines) == 3

    def test_max_pointers_one_returns_one_line(self, engine):
        big_gaz = _gz.build_gazetteer(FAKE_ROSTER)
        text = "Alice and Bob Smith are here"
        result = cr.pointers(text, big_gaz, engine, max_pointers=1)
        lines = [l for l in result.splitlines() if l.startswith("-")]
        assert len(lines) == 1


class TestOneLinerFallback:
    def test_no_summary_still_returns_name(self, gaz):
        """When the graph has no summary, the line shows just the canonical name."""
        uid_canon = {uid: v["canonical"] for uid, v in FAKE_ROSTER.items()}
        no_summary_engine = FakeEngine({}, uid_canon)
        result = cr.pointers("Talk to Alice", gaz, no_summary_engine)
        assert "Alice" in result
        assert result != ""  # block still returned (name without one-liner)


# ---------------------------------------------------------------------------
# Live smoke test (eval graph)
# ---------------------------------------------------------------------------

_LIVE_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7690")
_LIVE_USER = os.environ.get("NEO4J_USER", "neo4j")
_LIVE_PASS = os.environ.get("NEO4J_PASSWORD", "mybench_local_pw")
_EVAL_ROSTER = os.environ.get(
    "GRAPH_TOOLS_ROSTER",
    os.path.join(_PROJECT_ROOT, "eval", "data", "roster.eval.json"),
)

_SKIP_LIVE = not (
    os.path.isfile(_EVAL_ROSTER)
    and os.environ.get("NEO4J_URI", "bolt://localhost:7690")  # always truthy if set
)


@pytest.mark.live
@pytest.mark.skipif(_SKIP_LIVE, reason="eval roster or NEO4J_URI not available")
def test_live_smoke_known_eval_person():
    """Build gaz from eval roster + real Engine, message naming a roster contact → non-empty block.

    The messages and the names they must produce are the owner's data and come from the environment:
      EVAL_SMOKE_MESSAGES="<message>|<message>"   EVAL_SMOKE_NAMES="<canonical>|<canonical>"
    """
    messages = [m for m in os.environ.get("EVAL_SMOKE_MESSAGES", "").split("|") if m.strip()]
    known_canonicals = {n for n in os.environ.get("EVAL_SMOKE_NAMES", "").split("|") if n.strip()}
    if not messages or not known_canonicals:
        pytest.skip("set EVAL_SMOKE_MESSAGES and EVAL_SMOKE_NAMES for the eval roster")
    import importlib

    # import engine from graph-tools (already on sys.path)
    engine_mod = importlib.import_module("engine")
    live_engine = engine_mod.Engine(
        uri=_LIVE_URI,
        user=_LIVE_USER,
        password=_LIVE_PASS,
        roster_path=_EVAL_ROSTER,
    )
    try:
        gaz = cr.build_gaz_from_roster_path(_EVAL_ROSTER)
        # Try every message to catch whichever name is in the eval graph.
        hit = ""
        for msg in messages:
            result = cr.pointers(msg, gaz, live_engine)
            if result:
                hit = result
                break
        assert hit != "", (
            "Live smoke failed: no block returned for any known eval-roster contact. "
            f"Checked messages against roster at {_EVAL_ROSTER}. "
            "Verify the eval graph has data for the contacts named in EVAL_SMOKE_MESSAGES."
        )
        # Block must mention at least one known canonical name.
        found = any(name in hit for name in known_canonicals)
        assert found, f"Block did not contain any expected canonical name.\nBlock:\n{hit}"
    finally:
        live_engine.close()
