# SPDX-License-Identifier: AGPL-3.0-only
"""Engine._scan_rows without Java regex: the graph finds facts containing a term in any case
(graph_backend.lower_contains), Python keeps those where the term starts a word, and LIMIT stays
in the query, growing only when Python dropped too many rows.

The fake session plays Memgraph: rows in a fixed scan order, toLower() folding ASCII only, LIMIT
honoured. Both engines ran the real queries too (scripts/memgraph/graphtools_parity.py, scan_set).
"""
from __future__ import annotations

import pytest
from neo4j.time import DateTime
from datetime import timezone

import engine as E
import graph_backend as gb


class _Rec(dict):
    def data(self):
        return dict(self)


class _Session:
    def __init__(self, facts, log):
        self.facts, self.log = facts, log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cy, terms, cap, emb):
        assert emb is False and "CASE WHEN $emb THEN e.fact_embedding" in cy     # no vector is read for nothing
        assert "LIMIT $cap" in cy and gb.lower_contains("e.fact", "terms") in cy
        self.log.append(cap)
        out = []
        for i, fact in enumerate(self.facts):
            ascii_low = "".join(c.lower() if c.isascii() else c for c in fact)
            if any(t in fact or t in ascii_low for t in terms):
                out.append(_Rec(a="A", b="B", fact=fact, g="tg_1", uuid=f"u{i}", score=1.0, fact_embedding=None,
                                a_pid=None, b_pid=None, invalid=None,
                                valid=DateTime(2026, 1, 2, 3, 4, 5, 0, tzinfo=timezone.utc)))
            if len(out) == cap:
                break
        return out


@pytest.fixture
def eng():
    def make(facts):
        e = E.Engine.__new__(E.Engine)
        e.caps = []
        e.driver = type("D", (), {"session": lambda _self: _Session(facts, e.caps)})()
        return e
    return make


def test_keeps_word_starts_only_in_any_case(eng):
    e = eng(["a warm embrace", "Brace yourself", "МАДРИД зимой", "переехал в Мадриде", "Фмадрид", "BRACE"])
    rows = e._scan_rows(["brace", "Мадрид"], 10)
    assert [r["fact"] for r in rows] == ["Brace yourself", "МАДРИД зимой", "переехал в Мадриде", "BRACE"]
    assert rows[0]["valid"] == "2026-01-02T03:04:05Z" and rows[0]["invalid"] is None


def test_limit_is_in_the_query_and_grows_when_python_drops_rows(eng):
    e = eng([f"embrace {i}" for i in range(30)] + [f"brace {i}" for i in range(5)])
    rows = e._scan_rows(["brace"], 3)
    assert [r["fact"] for r in rows] == ["brace 0", "brace 1", "brace 2"]   # scan order, first 3
    assert e.caps == [6, 24, 96]                   # 2x limit, then x4 until enough or exhausted


def test_one_query_when_the_first_page_suffices(eng):
    e = eng([f"brace {i}" for i in range(50)])
    assert len(e._scan_rows(["Brace"], 25)) == 25 and e.caps == [50]


def test_driver_error_means_no_rows(eng):
    e = eng([])
    e.driver = type("D", (), {"session": lambda _self: (_ for _ in ()).throw(RuntimeError("down"))})()
    assert e._scan_rows(["x"], 5) == []
