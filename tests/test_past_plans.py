# SPDX-License-Identifier: AGPL-3.0-only
"""Past plans (graph-tools/past_plans.py, scripts/past_plans.py, past-plans.sh): facts dated ahead of when they were
said, whose day has passed, sorted by the model into plans that are over and lasting facts. What the model says is
checked, every write is guarded, nothing is written for an unsure answer, and the cap stops a run keeping what it
decided. Memgraph and the model are faked; invented data only."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "graph-tools"))

import graphs_api as GA  # noqa: E402
import memory_consolidate as C  # noqa: E402
import past_plans as G  # noqa: E402  (graph-tools: the graph's side)

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("past_plans_host", ROOT / "scripts" / "past_plans.py")
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)

NOW = datetime(2026, 12, 9, 18, tzinfo=timezone.utc)
U1 = "0b3e7a52-55f1-4b7e-9d1c-3f0a2d9c1e77"
U2 = "1c4f8b63-66a2-4c8f-ae2d-4a1b3eaa2f88"
U3 = "2d5a9c74-77b3-4d9a-bf3e-5b2c4fbb3a99"


# ── a fake Memgraph session ──────────────────────────────────────────────────────────────────────
class _Result:
    def __init__(self, rows):
        self.rows = rows

    def data(self):
        return list(self.rows)

    def single(self):
        return self.rows[0] if self.rows else None


class _Native:
    """A neo4j DateTime: has to_native()."""

    def __init__(self, d):
        self.d = d

    def to_native(self):
        return self.d


class FakeGraph:
    def __init__(self, rows=(), edges=None):
        self.rows = list(rows)
        self.edges = edges or {}          # uuid -> {"invalid_at", "valid_at", "date_ok"}
        self.queries = []

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **p):
        self.queries.append((q, p))
        if q == G.CANDIDATES:
            return _Result([r for r in self.rows if r["uuid"] not in p["skip"]][:p["k"]])
        for verdict, wq in G.WRITE.items():
            if q == wq:
                e = self.edges.get(p["u"])
                ok = e is not None and e.get("invalid_at") is None and e.get("valid_at") is not None \
                    and not e.get("date_ok")
                if ok:
                    if verdict == "over":
                        e["invalid_at"] = e["valid_at"]
                    else:
                        e["date_ok"] = True
                    e.update(past_by="ai-plan" if verdict == "over" else "ai-lasting", past_why=p["why"])
                return _Result([{"n": 1 if ok else 0}])
        raise AssertionError("unexpected query: " + q[:80])


# ── the graph's side ─────────────────────────────────────────────────────────────────────────────
def test_candidates_are_what_the_memory_page_counts_as_past_plans():
    """The list is graphs_api's pastPlans count, row by row: every condition of the count is in the list's query."""
    import inspect
    counted = inspect.getsource(GA.Graphs._history)
    for cond in ("e.invalid_at IS NULL", "e.valid_at IS NOT NULL", "e.valid_at < $now", "e.valid_at > $ahead",
                 "coalesce(e.date_ok, false) = false", "UNWIND e.episodes AS ep MATCH (x:Episodic {uuid: ep})",
                 "e.valid_at > said + duration({day: 1})"):
        assert cond in counted and cond in G.CANDIDATES, cond
    assert G.PAST_PLAN_YEARS == GA.PAST_PLAN_YEARS


def test_candidates_map_rows_and_pass_only_wellformed_skips():
    g = FakeGraph(rows=[
        {"uuid": U1, "fact": "Ada flies to Brenwal", "name": "TRAVELS_TO", "a": "Ada", "b": "Brenwal",
         "valid": _Native(datetime(2026, 3, 3, tzinfo=timezone.utc)), "said": datetime(2026, 3, 1, tzinfo=timezone.utc)},
        {"uuid": U2, "fact": "Ada starts at the clinic", "name": "WORKS_AT", "a": "Ada", "b": "clinic",
         "valid": "2025-01-10T00:00:00Z", "said": "2025-01-02T00:00:00Z"},
    ])
    rows = G.candidates(g, 10, [U2, "not a uuid; MATCH (n) DELETE n", 7], NOW)
    q, p = g.queries[0]
    assert "AND NOT e.uuid IN $skip" in q                 # unsure facts wait in the query, not after it
    assert p["skip"] == [U2] and p["k"] == 10 and p["now"] == NOW
    assert [r["uuid"] for r in rows] == [U1]
    assert rows[0]["day"] == "2026-03-03" and rows[0]["said"] == "2026-03-01" and rows[0]["fact"] == "Ada flies to Brenwal"


def test_candidates_want_is_bounded():
    g = FakeGraph()
    assert G.candidates(g, 0, [], NOW) == [] and g.queries == []
    G.candidates(g, 10 ** 9, [], NOW)
    assert g.queries[0][1]["k"] == G.MAX_WANT


def test_apply_writes_over_and_lasting_and_leaves_what_changed_meanwhile():
    v = datetime(2026, 3, 3, tzinfo=timezone.utc)
    edges = {U1: {"valid_at": v, "invalid_at": None},
             U2: {"valid_at": v, "invalid_at": None},
             U3: {"valid_at": v, "invalid_at": None, "date_ok": True}}      # the owner pressed "Keep as is" meanwhile
    g = FakeGraph(edges=edges)
    got = G.apply(g, G.parse_decisions([
        json.dumps({"uuid": U1, "verdict": "over", "why": "a flight on that day"}),
        json.dumps({"uuid": U2, "verdict": "lasting", "why": "a new job"}),
        json.dumps({"uuid": U3, "verdict": "over", "why": "x"}),
    ]), NOW)
    assert got == {"over": 1, "lasting": 1, "gone": 1}
    assert edges[U1]["invalid_at"] == v and edges[U1]["valid_at"] == v and edges[U1]["past_by"] == "ai-plan"
    assert edges[U2]["date_ok"] is True and edges[U2]["invalid_at"] is None and edges[U2]["past_by"] == "ai-lasting"
    assert edges[U3].get("past_by") is None and edges[U3]["invalid_at"] is None


def test_every_write_is_guarded_and_keeps_the_start_date():
    for verdict, q in G.WRITE.items():
        assert G.STILL_CANDIDATE in q, verdict
        assert "e.valid_at =" not in q and "DELETE" not in q.upper()
        assert "past_by" in q and "past_checked_at" in q
    assert "SET e.invalid_at = e.valid_at" in G.WRITE["over"]
    assert "invalid_at" not in G.WRITE["lasting"].split("SET", 1)[1]


def test_parse_decisions_drops_anything_malformed():
    lines = ["", "not json", json.dumps([1]),
             json.dumps({"uuid": "bad id!", "verdict": "over"}),
             json.dumps({"uuid": U1, "verdict": "unsure"}),           # unsure is never written to the graph
             json.dumps({"uuid": U1, "verdict": "delete"}),
             json.dumps({"uuid": U2, "verdict": "over", "why": "w" * 999}),
             json.dumps({"uuid": U2, "verdict": "lasting"})]          # second answer for the same fact
    got = G.parse_decisions(lines)
    assert got == [{"uuid": U2, "verdict": "over", "why": "w" * G.MAX_WHY}]


# ── the model's side ─────────────────────────────────────────────────────────────────────────────
BATCH = [{"uuid": U1, "fact": "Ada flies to Brenwal", "day": "2026-03-03", "said": "2026-03-01"},
         {"uuid": U2, "fact": "Ada starts at the clinic", "day": "2025-01-10", "said": "2025-01-02"},
         {"uuid": U3, "fact": "Ada meets Blake", "day": "2024-05-05", "said": "2024-05-01"}]


def test_prompt_numbers_each_fact_with_both_days():
    p = H.prompt(BATCH)
    assert "[1] dated 2026-03-03 · said 2026-03-01 · Ada flies to Brenwal" in p
    assert "[3] dated 2024-05-05" in p and U1 not in p        # the model sees numbers, never ids


def test_check_keeps_only_answers_for_the_facts_given():
    answer = "```json\n" + json.dumps({"items": [
        {"id": "1", "verdict": "over", "why": "a  flight\non that day"},
        {"id": "1", "verdict": "lasting"},                  # twice: the first answer stands
        {"id": "2", "verdict": "forever"},                  # unknown verdict
        {"id": "4", "verdict": "over"},                     # not given
        {"id": "x", "verdict": "over"},
        {"id": 3, "verdict": "unsure"},
    ]}) + "\n```"
    got, dropped = H.check(answer, BATCH)
    assert got == [{"uuid": U1, "verdict": "over", "why": "a flight on that day"},
                   {"uuid": U3, "verdict": "unsure", "why": ""}]
    assert dropped == 1
    assert H.check("no json here", BATCH) == ([], 3)
    assert H.check(json.dumps({"items": "x"}), BATCH) == ([], 3)


def _decide(tmp_path, answers, batch_size=2):
    st = H.load_state(tmp_path / "s.json")
    out, logs, calls = io.StringIO(), [], []

    def ask(user):
        calls.append(user)
        a = answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a

    done, stop = H.decide(st, BATCH, ask, batch_size, 1000.0, lambda: H.save_state(tmp_path / "s.json", st),
                          out, logs.append)
    return st, [json.loads(x) for x in out.getvalue().splitlines()], done, stop, logs, calls


def test_decide_writes_over_and_lasting_and_keeps_unsure_in_the_state(tmp_path):
    a1 = json.dumps({"items": [{"id": "1", "verdict": "over", "why": "trip"}, {"id": "2", "verdict": "lasting"}]})
    a2 = json.dumps({"items": [{"id": "1", "verdict": "unsure"}]})
    st, out, done, stop, _, calls = _decide(tmp_path, [a1, a2])
    assert stop is None and done == 3 and len(calls) == 2
    assert [(d["uuid"], d["verdict"]) for d in out] == [(U1, "over"), (U2, "lasting")]
    assert st["unsure"] == {U3: 1000.0} and st["totals"]["unsure"] == 1
    saved = json.loads((tmp_path / "s.json").read_text())
    assert saved["unsure"] == {U3: 1000.0}


def test_the_cap_stops_the_run_keeping_what_was_decided(tmp_path):
    a1 = json.dumps({"items": [{"id": "1", "verdict": "over"}, {"id": "2", "verdict": "over"}]})
    st, out, done, stop, _, calls = _decide(tmp_path, [a1, C.Paused("feeders' share used")])
    assert done == 2 and stop and "paused by the subscription cap" in stop
    assert [d["uuid"] for d in out] == [U1, U2]


def test_a_failed_call_skips_its_batch_only(tmp_path):
    a2 = json.dumps({"items": [{"id": "1", "verdict": "lasting"}]})
    st, out, done, stop, logs, _ = _decide(tmp_path, [RuntimeError("HTTP 500"), a2])
    assert stop is None and done == 1 and out == [{"uuid": U3, "verdict": "lasting", "why": ""}]
    assert any("RuntimeError" in m for m in logs)


def test_unsure_facts_wait_then_are_asked_again():
    st = H.load_state(Path("/nonexistent/x.json"))
    st["unsure"] = {U1: 0.0, U2: 100 * 86400.0}
    req = H.request(st, 400, 30, 110 * 86400.0)
    assert req == {"want": 400, "skip": [U2]} and st["unsure"] == {U2: 100 * 86400.0}


def test_state_is_private(tmp_path):
    p = tmp_path / "past-plans" / "state.json"
    H.save_state(p, H.load_state(p))
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700


def test_record_adds_the_graph_counts_and_prints_the_result(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PAST_PLANS_STATE", str(tmp_path / "s.json"))
    assert H.main(["record", "--applied", json.dumps({"over": 3, "lasting": 2, "gone": 1})]) == 0
    assert H.main(["record", "--applied", "not json"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "RESULT 5 fact" in lines and sum(1 for x in lines if x.startswith("RESULT")) == 1
    t = json.loads((tmp_path / "s.json").read_text())["totals"]
    assert (t["over"], t["lasting"], t["gone"]) == (3, 2, 1)


def test_model_override_is_this_jobs_own(monkeypatch):
    monkeypatch.setenv("GRAPH_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("GRAPH_LLM_MODEL", "graph-model")
    monkeypatch.setenv("MEMORY_CONSOLIDATE_MODEL", "consolidate-model")
    monkeypatch.delenv("PAST_PLANS_MODEL", raising=False)
    assert H.llm_config()["model"] == "graph-model"
    monkeypatch.setenv("PAST_PLANS_MODEL", "plans-model")
    assert H.llm_config()["model"] == "plans-model"


# ── the job ──────────────────────────────────────────────────────────────────────────────────────
def test_job_is_scheduled_capped_and_in_the_image():
    sh = (ROOT / "past-plans.sh").read_text()
    assert os.access(ROOT / "past-plans.sh", os.X_OK)
    assert "feeder_cap_paused" in sh and "flock -n" in sh and "umask 077" in sh and "trap 'rm -f" in sh
    assert 'PAST_PLANS:-1}" != 0' in sh
    conn = json.loads((ROOT / "connectors" / "platform" / "graph" / "connector.json").read_text())
    run = [r for r in conn["runs"] if r["job"] == "past-plans"]
    assert run and run[0]["run"] == ["./past-plans.sh"]
    assert "past_plans.py" in (ROOT / "graph-tools" / "Dockerfile").read_text()
    env = (ROOT / "config" / "instance.example.env").read_text()
    for k in ("PAST_PLANS", "PAST_PLANS_MODEL", "PAST_PLANS_PASS", "PAST_PLANS_BATCH", "PAST_PLANS_ROUNDS",
              "PAST_PLANS_UNSURE_DAYS"):
        assert f"\n{k}=" in env, k
