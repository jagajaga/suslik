# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools: facts whose dates cannot be right, and the owner's three answers from the apps' review screen
(graphs_api._dates, fact_action): the plain problem, the actions the apps run, an exact count, and what each answer
writes. Memgraph is faked: each query is matched by what it does and recorded."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

import graphs_api as GA

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
FACT = "0b3e7a52-55f1-4b7e-9d1c-3f0a2d9c1e77"


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(_Rec(r) for r in self.rows)

    def single(self):
        return _Rec(self.rows[0]) if self.rows else None

    def consume(self):
        return None


class _Rec(dict):
    def data(self):
        return dict(self)


class _Session:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **p):
        self.db.queries.append((q, p))
        if "count(DISTINCT e) AS n" in q:
            return _Result([{"n": self.db.plans}])
        if "count(e) AS n" in q and "invalid_at <= $now" in q:
            return _Result([{"n": self.db.ended}])
        if "count(e) AS n" in q:
            return _Result([{"n": self.db.total}])
        if "RETURN e.uuid AS uuid" in q:
            return _Result(self.db.rows)
        if "properties(e)" in q:
            e = self.db.edges.get(p["u"])
            return _Result([{"p": e, "a": "Blake", "b": "boat"}] if e is not None else [])
        if "DELETE e" in q:
            self.db.edges.pop(p["u"], None)
        elif "SET e.valid_at" in q:
            e = self.db.edges[p["u"]]
            e["valid_at"], e["date_ok"] = p["at"], True
            if e.get("invalid_at") is not None and e["invalid_at"] < p["at"]:
                e["invalid_at"] = None
        elif "SET e.date_ok" in q:
            self.db.edges[p["u"]]["date_ok"] = True
        return _Result([])


class _Db:
    def __init__(self, rows=(), total=0, edges=None):
        self.rows, self.total, self.edges, self.queries = list(rows), total, dict(edges or {}), []
        self.ended, self.plans = 39, 7

    def session(self):
        return _Session(self)


class _Eng:
    def __init__(self, db):
        self.driver = db


@pytest.fixture
def graphs(tmp_path, monkeypatch):
    def make(rows=(), total=0, edges=None):
        db = _Db(rows, total, edges)
        g = GA.Graphs.__new__(GA.Graphs)
        g.eng, g.vault_dir, g.titles = _Eng(db), None, None
        g.now = lambda: NOW
        g._cache, g._totals = {}, {}
        g._lock = __import__("threading").Lock()
        g.removed_file = str(tmp_path / "removed-facts.jsonl")
        monkeypatch.setattr(GA, "place", lambda eng, ns, titles=None: {"kind": "chat", "name": "a WhatsApp chat"})
        monkeypatch.setattr(GA, "place_text", lambda pl: pl["name"])
        return g, db
    return make


def _row(uuid, valid, invalid=None, fact="Blake rents the boat"):
    return {"uuid": uuid, "fact": fact, "g": "wachat_1", "valid": valid, "invalid": invalid}


def test_a_wrong_date_says_which_problem_and_offers_fix_remove_keep(graphs):
    g, db = graphs([_row(FACT, "2026-12-01T00:00:00Z", "2026-11-03T00:00:00Z")], total=3)
    [a] = g._dates()
    assert a["subject"]["problem"] == "ends_before_start"
    assert (a["subject"]["validAt"], a["subject"]["invalidAt"]) == ("2026-12-01", "2026-11-03")
    assert [x["kind"] for x in a["actions"]] == ["fix_date", "remove", "fine", "ask"]
    fix = a["actions"][0]
    assert fix == {"kind": "fix_date", "label": "Fix date", "available": True, "method": "POST",
                   "path": f"/api/v1/graphs/facts/{FACT}/date", "body": {"date": "2026-12-01"}, "input": "date"}
    assert a["actions"][2]["label"] == "Keep as is"
    assert g._totals["bad_date"] == 3


def test_only_a_recent_contradiction_is_asked_about(graphs):
    """A plan dated ahead is not an error, and an old fact that ends before it starts is history already (it has an
    end): only a contradiction of the last 60 days, not kept as it is, is listed and counted."""
    g, db = graphs([], total=0)
    g._dates()
    for q, p in db.queries:
        assert "e.invalid_at < e.valid_at" in q and "e.valid_at >= $recent" in q, q
        assert "$far" not in q and "coalesce(e.date_ok, false) = false" in q
        assert p["recent"] == NOW - GA.timedelta(days=60)
    assert GA.REVIEW_DAYS == 60


def test_issues_report_the_exact_count_past_the_list(graphs, monkeypatch):
    g, _ = graphs([_row(FACT, "2026-12-01T00:00:00Z", "2026-11-03T00:00:00Z")], total=180)
    monkeypatch.setattr(GA.Graphs, "_issues", lambda self: self._dates())
    monkeypatch.setattr(GA.Graphs, "_not_people", lambda self: frozenset())
    out = g.issues("bad_date")
    assert out["counts"]["bad_date"] == 180 and len(out["items"]) == 1


def test_a_fact_without_an_id_can_only_be_asked_about(graphs):
    g, _ = graphs([_row(None, "2026-12-01T00:00:00Z", "2026-11-03T00:00:00Z")], total=1)
    [a] = g._dates()
    assert [x["kind"] for x in a["actions"]] == ["ask"]


def test_fix_date_sets_the_day_and_drops_an_end_before_it(graphs):
    g, db = graphs(edges={FACT: {"uuid": FACT, "fact": "x", "valid_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                                 "invalid_at": datetime(2026, 3, 1, tzinfo=timezone.utc)}})
    g._cache = {"issues": (0, []), "health": (0, {})}
    out = g.fact_action(FACT, "date", {"date": "2026-11-20"})
    assert out == {"ok": True, "uuid": FACT, "action": "date", "date": "2026-11-20"}
    e = db.edges[FACT]
    assert e["valid_at"] == datetime(2026, 11, 20, 12, tzinfo=timezone.utc) and e["invalid_at"] is None and e["date_ok"]
    assert g._cache == {}, "issues and health are built again"
    # an end after the new day stays: it is a real span now
    e["invalid_at"] = datetime(2026, 12, 24, tzinfo=timezone.utc)
    g.fact_action(FACT, "date", {"date": "2026-12-01"})
    assert e["invalid_at"] == datetime(2026, 12, 24, tzinfo=timezone.utc)


def test_keep_as_is_marks_it_and_remove_keeps_a_copy_first(graphs):
    g, db = graphs(edges={FACT: {"uuid": FACT, "fact": "Blake rents the boat", "fact_embedding": [0.1] * 4,
                                 "valid_at": datetime(2029, 3, 15, tzinfo=timezone.utc)}})
    g.fact_action(FACT, "fine")
    assert db.edges[FACT]["date_ok"] is True
    g.fact_action(FACT, "remove")
    assert FACT not in db.edges
    [line] = open(g.removed_file, encoding="utf-8").read().splitlines()
    kept = json.loads(line)
    assert kept["fact"]["fact"] == "Blake rents the boat" and kept["fact"]["valid_at"] == "2029-03-15T00:00:00Z"
    assert "fact_embedding" not in kept["fact"] and kept["from"] == "Blake"


def test_remove_refuses_when_the_copy_cannot_be_written(graphs, tmp_path):
    g, db = graphs(edges={FACT: {"uuid": FACT, "fact": "x"}})
    (tmp_path / "file").write_text("")
    g.removed_file = str(tmp_path / "file" / "removed.jsonl")
    with pytest.raises(GA.ApiError) as e:
        g.fact_action(FACT, "remove")
    assert e.value.status == 503 and FACT in db.edges


@pytest.mark.parametrize("uuid,action,body,status", [
    ("../../x", "remove", None, 400), (FACT, "rewrite", None, 400), (FACT, "date", {"date": "15 March"}, 400),
    (FACT, "date", {"date": "2026-02-30"}, 400), (FACT, "date", {"date": "1850-01-01"}, 400),
    (FACT, "date", {"date": "2031-01-01"}, 400), ("a" * 9, "fine", None, 404)])
def test_bad_requests_change_nothing(graphs, uuid, action, body, status):
    g, db = graphs(edges={FACT: {"uuid": FACT, "fact": "x"}})
    with pytest.raises(GA.ApiError) as e:
        g.fact_action(uuid, action, body)
    assert e.value.status == status
    assert not any(("SET" in q or "DELETE" in q) for q, _ in db.queries)


def test_parse_fact_day_allows_a_plan_two_years_ahead():
    assert GA.parse_fact_day("2028-12-01", date(2026, 12, 7)) == date(2028, 12, 1)


def test_history_counts_what_ended_and_the_plans_whose_day_passed(graphs):
    g, db = graphs()
    with db.session() as s:
        h = g._history(s, NOW)
    assert h == {"ended": 39, "pastPlans": 7}
    plans = next(q for q, _ in db.queries if "count(DISTINCT e)" in q)
    # still current, dated more than a day after it was first said, its day gone: never one he kept as it is
    for part in ("e.invalid_at IS NULL", "e.valid_at < $now", "x.valid_at", "said + duration({day: 1})",
                 "coalesce(e.date_ok, false) = false"):
        assert part in plans, part
