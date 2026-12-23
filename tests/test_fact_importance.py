# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/fact_importance.py: how much each fact of a topic matters, 1 to 5. Free rules first (call records, older
repeats), the model for the rest in batches whose answers are only the numbers, checked for their count (a miscounted
answer scores nothing and is asked again in halves), a budget over all runs kept in the store, scores kept by uuid and
text, and published with the labels for contours.important. A stand-in graph and model; invented facts only."""
import re

import contour_label as L
import contours as C
import fact_importance as FI


def fact(key, text, at="2026-11-01T10:00:00Z", name="SAID"):
    return {"key": key, "name": name, "text": text, "at": at}


class Graph:
    def __init__(self, facts):
        self.facts = facts

    def stream(self, query, **params):
        assert query == FI.FACTS and "expired_at IS NULL" in query      # replaced facts never come
        return iter([dict(f) for f in self.facts])


class Model(L.Model):
    """Scores a fact by its text ("noise" 1, "key" 5, else 3); answers one score too many for a batch longer than
    `miscount` facts."""

    def __init__(self, miscount=None, cost=0.01):
        super().__init__("anthropic", "claude-haiku-5-5")
        self.batches, self.miscount, self.cost = [], miscount, cost

    def call(self, system, user, schema, max_tokens=400):
        assert schema == FI.SCHEMA and "1 noise" in system and "5 key" in system
        texts = re.findall(r"^\d+\. (.*)$", user, re.M)
        self.batches.append(texts)
        self.usage.add(self.model, {}, self.price)
        with self.usage.lock:
            self.usage.usd += self.cost
        got = [1 if "noise" in t else 5 if "key" in t else 3 for t in texts]
        if self.miscount is not None and len(texts) > self.miscount:
            got.append(3)
        return {"scores": got}, self.cost


def work(tmp, facts, topic=True):
    w = L.Work(tmp / "state" / "work.db")
    for f in facts:
        w.put("edge", f["key"], C.sha256(f["text"]), [["ct_tennis", 1.0]] if topic else [], {}, 0, False, False,
              False, "chats", [], 0, 1, [])
    return w


def scores(w):
    return {k: (s, by) for k, s, by in w.db.execute("SELECT key, score, by FROM importance")}


def test_a_miscounted_answer_puts_no_score_anywhere_and_its_halves_are_asked_again(tmp_path):
    facts = [fact(f"f{i:03d}", f"Alex said key thing {i}" if i % 7 == 0 else f"Alex said thing {i}",
                  at=f"2026-11-{1 + i % 28:02d}T10:00:00Z") for i in range(FI.BATCH + 20)]
    m = Model(miscount=12)                           # a batch longer than 12 is miscounted, as Haiku does at 100
    w = work(tmp_path, facts)
    st = FI.Job(Graph(facts), m, w, workers=2).run()
    got = scores(w)
    assert st["scored"] == len(facts) and st["left"] == 0 and st["failed"] == 0
    assert all(got[f["key"]] == (5 if "key" in f["text"] else 3, FI.BY_MODEL) for f in facts)
    answered = [t for b in m.batches if len(b) <= 12 for t in b]      # the batches answered with the right count
    assert max(len(b) for b in m.batches) == FI.BATCH and sorted(answered) == sorted(f["text"] for f in facts)


def test_call_records_and_a_text_a_newer_fact_repeats_are_noise_without_the_model(tmp_path):
    facts = [fact("c1", "Alex called Dana", name="CALLED"), fact("c2", "Dana missed a call", name="MISSED_CALL_FROM"),
             fact("r_old", "Alex likes the Belmont club", at="2026-01-01T10:00:00Z"),
             fact("r_new", "Alex likes the Belmont club", at="2026-06-01T10:00:00Z"),
             fact("k1", "Alex's key: his sister Dana lives in Harbourtown")]
    m = Model()
    w = work(tmp_path, facts)
    FI.Job(Graph(facts), m, w).run()
    got = scores(w)
    assert got["c1"] == got["c2"] == got["r_old"] == (1, FI.BY_RULE)
    assert got["r_new"] == (3, FI.BY_MODEL) and got["k1"] == (5, FI.BY_MODEL)
    assert sorted(t for b in m.batches for t in b) == sorted(["Alex likes the Belmont club",
                                                              "Alex's key: his sister Dana lives in Harbourtown"])


def test_only_a_topics_facts_are_scored_once_and_again_when_their_text_changes(tmp_path):
    facts = [fact("a", "Alex said thing a"), fact("b", "Alex said thing b")]
    w = work(tmp_path, facts[:1])
    work(tmp_path, facts[1:], topic=False)           # in no topic: no circle can have it, so it costs nothing
    m = Model()
    FI.Job(Graph(facts), m, w).run()
    assert set(scores(w)) == {"a"} and m.batches == [["Alex said thing a"]]
    FI.Job(Graph(facts), m, w).run()
    assert len(m.batches) == 1                       # scored: never asked again
    changed = [fact("a", "Alex said a noise thing")]
    w.put("edge", "a", C.sha256(changed[0]["text"]), [["ct_tennis", 1.0]], {}, 0, False, False, False, "chats", [],
          0, 1, [])
    FI.Job(Graph(changed), m, w).run()
    assert scores(w)["a"] == (1, FI.BY_MODEL) and m.batches[-1] == ["Alex said a noise thing"]


def test_the_budget_holds_over_all_runs_and_is_kept_in_the_store(tmp_path):
    facts = [fact(f"f{i:03d}", f"Alex said thing {i}", at=f"2026-11-{1 + i % 28:02d}T10:00:00Z")
             for i in range(FI.BATCH * 6)]
    w = work(tmp_path, facts)
    cost = FI.Job(Graph([]), Model(), w).per_call()   # each call costs what the job reckons a batch costs
    total = 3.5 * cost
    first = FI.Job(Graph(facts), Model(cost=cost), w, total_usd=total, workers=2).run()
    assert first["scored"] == 3 * FI.BATCH and first["usd_total"] <= total
    again = FI.Job(Graph(facts), Model(cost=cost), L.Work(tmp_path / "state" / "work.db"), total_usd=total).run()
    assert again["scored"] == 0 and again["usd_total"] == first["usd_total"]      # a new run, the same store: spent


def test_the_snapshot_carries_a_score_only_for_the_text_it_was_made_for_and_the_rule_reads_it(tmp_path):
    facts = [fact("n", "Alex said a noise thing"), fact("k", "Alex's key fact"), fact("u", "Alex said thing u")]
    w = work(tmp_path, facts)
    FI.Job(Graph(facts), Model(), w).run()
    w.put("edge", "k", C.sha256("Alex's key fact, rewritten"), [["ct_tennis", 1.0]], {}, 0, False, False, False,
          "chats", [], 0, 1, [])                     # the labeller saw a new text: that score is not its
    w.db.execute("DELETE FROM importance WHERE key = 'u'")
    w.publish(tmp_path / "labels.db")
    con = C.open_snapshot(str(tmp_path / "labels.db"))
    rows = {r["key"]: C.row_from(r) for r in con.execute("SELECT * FROM label")}
    con.close()
    assert rows["n"].importance == 1 and rows["k"].importance is None and rows["u"].importance is None
    assert not C.important(rows["n"]) and C.important(rows["k"]) and C.important(rows["u"])
    assert [C.important(C.Row("edge", "x", "", [], {}, 0, "chats", importance=n)) for n in FI.SCORES] == [
        False, False, True, True, True]
