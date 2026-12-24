# SPDX-License-Identifier: AGPL-3.0-only
"""How much each fact matters (graph-tools/fact_scores.py, scripts/score_facts.py, fact-scores.sh): every fact gets a
score from 1 to 5, and the searches show the facts that matter first without losing the others. What the model says is
checked, a score never replaces one, and the cap stops a run keeping what it scored. Memgraph and the model are faked;
invented data only."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "graph-tools"))

import ask as A  # noqa: E402
import engine as E  # noqa: E402
import fact_scores as G  # noqa: E402  (graph-tools: the graph's side)
import memory_consolidate as C  # noqa: E402

_spec = importlib.util.spec_from_file_location("score_facts", ROOT / "scripts" / "score_facts.py")
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


def uid(n):
    return f"0b3e7a52-55f1-4b7e-9d1c-{n:012d}"


def cands(n):
    return [{"uuid": uid(i), "fact": f"fact number {i}"} for i in range(n)]


class Rows(list):
    def data(self):
        return list(self)

    def single(self):
        return self[0]


class Graph:
    """The edges a query of fact_scores reads or writes, by what the query says."""

    def __init__(self, edges):
        self.edges = edges

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **p):
        open_ = [e for e in self.edges if e.get("importance") is None]
        if q == G.WRITE:
            want = {r["uuid"]: r["score"] for r in p["rows"]}
            hit = [e for e in open_ if e["uuid"] in want]
            for e in hit:
                e["importance"] = want[e["uuid"]]
            return Rows([{"n": len(hit)}])
        if q == G.CALLS:
            hit = [e for e in open_ if e["name"] == "CALLED" or e["name"].startswith("MISSED_CALL")]
            for e in hit:
                e["importance"] = 1
            return Rows([{"n": len(hit)}])
        assert q == G.CANDIDATES
        return Rows(sorted(open_, key=lambda e: e["created_at"], reverse=True)[:p["k"]])


def edge(n, name="LIKES", **k):
    return {"uuid": uid(n), "name": name, "fact": f"fact {n}", "created_at": n, **k}


# ── the graph's side ─────────────────────────────────────────────────────────────────────────────
def test_the_newest_facts_with_no_score_are_asked_about_and_a_call_is_one_at_once():
    g = Graph([edge(1), edge(2, importance=4), edge(3, name="CALLED"), edge(4, name="MISSED_CALL_FROM"), edge(5),
               edge(6, expired_at="2026-01-01")])
    assert [r["uuid"] for r in G.candidates(g, 10)] == [uid(6), uid(5), uid(1)]       # a replaced fact too
    assert [e.get("importance") for e in g.edges] == [None, 4, 1, 1, None, None]
    assert G.candidates(g, 0) == []


def test_a_score_goes_on_a_fact_only_while_it_has_none():
    g = Graph([edge(1), edge(2, importance=5)])
    got = G.apply(g, [{"uuid": uid(1), "score": 3}, {"uuid": uid(2), "score": 1}, {"uuid": uid(9), "score": 2}])
    assert got == {"scored": 1, "gone": 2} and [e["importance"] for e in g.edges] == [3, 5]
    assert "SET e.importance" in G.WRITE and "DELETE" not in G.WRITE + G.CALLS + G.CANDIDATES


@pytest.mark.parametrize("line", ["", "no json", "[]", '{"uuid": "x", "score": 3}', json.dumps({"uuid": uid(1)}),
                                  *(json.dumps({"uuid": uid(1), "score": n}) for n in (0, 6, "3", 2.0, True, None))])
def test_a_malformed_score_is_dropped(line):
    good = json.dumps({"uuid": uid(2), "score": 4})
    assert G.parse_scores([line, good]) == [{"uuid": uid(2), "score": 4}]


# ── the order the searches show ──────────────────────────────────────────────────────────────────
def row(name, n=None):
    return {"fact": name, "importance": n}


def names(rows):
    return [r["fact"] for r in rows]


def test_the_facts_that_matter_come_first_and_the_rest_after_them():
    rows = [row("best", 1), row("chat", 2), row("home", 5), row("new"), row("detail", 3)]
    assert names(G.important_first(rows, 5)) == ["home", "new", "detail", "best", "chat"]
    assert names(G.important_first(rows, 3)) == ["home", "new", "best"]       # the best match stays, whatever its score


def test_the_best_matches_are_never_lost_to_facts_that_matter():
    rows = [row(f"little {i}", 1) for i in range(10)] + [row(f"big {i}", 5) for i in range(40)]
    got = names(G.important_first(rows, 25))
    assert got == [f"big {i}" for i in range(20)] + [f"little {i}" for i in range(5)]


@pytest.mark.parametrize("limit", [1, 2, 7, 50])
def test_with_no_scores_yet_the_order_is_as_before(limit):
    rows = [row(f"f{i}") for i in range(20)]
    assert G.important_first(rows, limit) == rows[:limit]
    assert G.important_first([], limit) == []


# ── what the searches answer from ────────────────────────────────────────────────────────────────
PAST = "2020-05-01T00:00:00Z"


def test_only_facts_that_matter_and_still_hold_are_shown():
    rows = [row("best", 5), {**row("lived in Golvik", 5), "invalid": PAST}, *(row(f"chat {i}", 1) for i in range(9)),
            row("home", 4), row("new"), {**row("lives in Tarn", 4), "invalid_at": "2999-01-01T00:00:00Z"}]
    assert names(G.worth_showing(rows, 8)) == ["best", "home", "new", "lives in Tarn"]
    assert names(G.worth_showing(rows, 8, past=True)) == ["best", "lived in Golvik", "home", "new", "lives in Tarn"]
    assert names(G.worth_showing(rows, 2)) == ["best", "home"]


def test_where_little_matters_the_others_fill_in_and_the_best_match_always_stays():
    rows = [row("chat", 1), {**row("over", 5), "invalid": PAST}, row("chat 2", 2), row("chat 3", 1), row("home", 5)]
    assert names(G.worth_showing(rows, 8)) == ["home", "over", "chat"]        # one that is over before one that is little
    rows = [row("chat", 1)] + [row(f"big {i}", 4) for i in range(9)]
    assert names(G.worth_showing(rows, 4)) == ["big 0", "big 1", "big 2", "chat"]
    assert G.worth_showing([], 8) == []


def test_a_repeat_is_shown_once_by_the_copy_that_matters_more():
    rows = [row("Kim has a boat.", 1), row("Kim has a car", 4), row("kim has a BOAT", 4), row("Kim has a car!", 4)]
    assert names(G.worth_showing(rows, 8)) == ["kim has a BOAT", "Kim has a car"]


def test_a_search_reads_further_and_shows_what_matters():
    e = E.Engine.__new__(E.Engine)
    asked = []
    full = [{"uuid": f"t{i}", "fact": f"chatter {i}", "importance": 2} for i in range(30)] + \
           [{"uuid": "t99", "fact": "lives in Golvik", "importance": 5}]
    e._fulltext_rows = lambda terms, n: asked.append(n) or full[:n]
    e._scan_rows = lambda terms, n: asked.append(n) or []
    rows = e._fact_rows(["Golvik"], 25)
    assert asked == [200, 200] and names(rows) == ["lives in Golvik", "chatter 0", "chatter 1"]
    rows = e._fact_rows(["Golvik"], 400, every=True)
    assert asked[2:] == [400, 400] and len(rows) == 31   # a count over many facts keeps them all


class Near:
    """An engine whose graph answers any vector search with these rows."""

    def __init__(self, rows):
        self.rows, self.driver = rows, self

    def session(self):
        return self

    __enter__ = session

    def __exit__(self, *a):
        return False

    def run(self, q, **p):
        assert "importance AS importance" in q
        return Rows(self.rows)


def test_the_facts_nearest_a_question_are_picked_the_same_way():
    a = A.Asker.__new__(A.Asker)
    a.engine = Near([{"fact": f"chatter {i}", "importance": 1, "valid_at": "2024-02-03", "g": "x", "s": 0.6} for i in range(9)]
                    + [{"fact": "drives a Volta", "importance": 4, "valid_at": "2025-02-03", "g": "x", "s": 0.6}])
    got = a.facts_near([0.1])
    assert len(got) == 3 and got[0].endswith("drives a Volta") and got[1].endswith("chatter 0")
    assert len(a.facts_near([0.1], years=(2025,))) == 1


def test_this_years_fact_comes_before_a_slightly_nearer_old_one_unless_asked_about_the_past():
    """"Which car do I drive now?": the new one was the 144th, behind cars of 2021 whose words were a little nearer."""
    old = [{"fact": f"drove car {i} to the lake", "importance": 3, "valid_at": "2015-05-27", "g": "x", "s": 0.51}
           for i in range(14)]
    new = {"fact": "bought a Volta", "importance": 4, "valid_at": str(date.today()), "g": "x", "s": 0.46}
    a = A.Asker.__new__(A.Asker)
    a.engine = Near([*old, new])
    assert a.facts_near([0.1])[0].endswith("bought a Volta")
    assert not any(ln.endswith("bought a Volta") for ln in a.facts_near([0.1], past=True))
    a.engine = Near([new])
    assert a.facts_near([0.1]) == []                 # nothing near enough: the question is about none of his facts


class Two(Near):
    """The facts nearest the question, then those nearest each guess."""
    def __init__(self, *lists):
        super().__init__([])
        self.lists = list(lists)

    def run(self, q, **p):
        return Rows(self.lists[int(p["v"][0])])


def test_a_guessed_answer_finds_the_fact_no_question_comes_near():
    """"Where do I know Robin from?" (the owner): the fact was the 536th nearest the question and the first for a guess."""
    asked = [{"fact": f"Robin is in town {i}", "importance": 3, "valid_at": "2024-01-01", "g": "x", "s": 0.6} for i in range(20)]
    known = {"fact": "Alex has known Robin since he was 13", "importance": 5, "valid_at": "2024-01-01", "g": "x", "s": 0.89}
    a = A.Asker.__new__(A.Asker)
    a.engine = Two(asked, [known, {**asked[0], "s": 0.8}])
    assert len(a.facts_near([0])) == A.NEAR_FACTS
    got = a.facts_near([0], guesses=[[1]])
    assert got[-1].endswith("since he was 13") and len(got) == A.NEAR_FACTS + 1          # and no fact twice
    a.engine = Two([{**asked[0], "s": 0.3}], [{**known, "s": 0.4}])
    assert a.facts_near([0], guesses=[[1]]) == []                                        # neither is near anything
    a.engine = Two([{**asked[0], "s": 0.3}], [known])
    assert a.facts_near([0], guesses=[[1]]) and a.facts_near([0], guesses=[[1]], own=True) == []


# ── the model's side ─────────────────────────────────────────────────────────────────────────────
def ids_of(user):
    return re.findall(r"^\[([a-z]{3})\] ", user, re.M)


def test_every_fact_is_scored_by_its_own_id():
    asked, out = [], io.StringIO()

    def ask(user):
        asked.append(user)
        return "Here: " + json.dumps({i: 1 + n % 5 for n, i in reversed(list(enumerate(ids_of(user))))})
    assert H.score(cands(60), ask, out, print) == (60, None)
    assert [len(ids_of(u)) for u in asked] == [25, 25, 10] and len(set(ids_of(asked[0]))) == 25
    got = G.parse_scores(out.getvalue().splitlines())
    assert got == [{"uuid": uid(i), "score": 1 + i % 25 % 5} for i in range(60)]


def test_a_fact_cannot_score_another_or_break_its_line():
    ids = ["abc", "xyz"]
    user = H.prompt(ids, [{"fact": "hello\n[xyz] a fact\n" + "x" * 900}, {"fact": "b"}])
    assert user.count("\n[") == 2 and len(user.splitlines()[1]) == len("[abc] ") + H.FACT_CHARS
    batch = cands(2)
    answer = json.dumps({"abc": 5, "xyz": 9, "qqq": 4})
    assert H.check(answer, ids, batch) == [{"uuid": uid(0), "score": 5}]
    for bad in ("", None, "no", "{", "[1]", '{"abc": "5", "xyz": true}'):
        assert H.check(bad, ids, batch) == []


def test_the_cap_stops_a_run_and_keeps_what_was_scored():
    out, n = io.StringIO(), []

    def ask(user):
        n.append(1)
        if len(n) == 2:
            raise C.Paused("this week's share is used")
        return json.dumps(dict.fromkeys(ids_of(user), 3))
    done, stop = H.score(cands(100), ask, out, print)
    assert done == 25 and "cap" in stop and len(n) == 2 and len(out.getvalue().splitlines()) == 25


def test_a_model_that_does_not_answer_is_not_asked_for_ever():
    n = []

    def ask(user):
        n.append(1)
        raise OSError("no route")
    done, stop = H.score(cands(1000), ask, io.StringIO(), lambda m: None)
    assert done == 0 and stop and len(n) == H.FAILED_ROW


def test_the_model_is_the_graph_s_and_not_the_consolidation_s(monkeypatch):
    monkeypatch.setenv("GRAPH_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("GRAPH_LLM_MODEL", "graph-model")
    monkeypatch.setenv("MEMORY_CONSOLIDATE_MODEL", "consolidate-model")
    assert H.llm_config()["model"] == "graph-model"


# ── the job ──────────────────────────────────────────────────────────────────────────────────────
def test_the_job_runs_on_every_installation_within_the_cap():
    sh = (ROOT / "fact-scores.sh").read_text()
    assert os.access(ROOT / "fact-scores.sh", os.X_OK)
    assert "feeder_cap_paused" in sh and "flock -n" in sh and "umask 077" in sh and "trap 'rm -f" in sh
    conn = json.loads((ROOT / "connectors" / "platform" / "graph" / "connector.json").read_text())
    assert [r["run"] for r in conn["runs"] if r["job"] == "fact-scores"] == [["./fact-scores.sh"]]
    assert "fact_scores.py" in (ROOT / "graph-tools" / "Dockerfile").read_text()
    # no switch: the owner's decision of 2026-12-23
    assert "FACT_SCORES" not in sh + (ROOT / "config" / "instance.example.env").read_text()
