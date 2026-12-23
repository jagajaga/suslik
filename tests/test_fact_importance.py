# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/fact_importance.py: how much each fact of a topic matters, 1 to 5. Free rules first (call records, older
repeats), the model for the rest in batches whose answers are only the numbers, checked for their count (a miscounted
answer scores nothing and is asked again in halves), a budget over all runs kept in the store, scores kept by uuid and
text, and published with the labels for contours.important. A stand-in graph and model; invented facts only."""
import io
import json
import re
import threading
import urllib.error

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
    """Scores a fact by its text ("noise" 1, "key" 5, else 3), read by the id in front of it; leaves out the facts
    whose text holds one of `skip` the first time it sees them, and answers an id it was not given (never a score)."""

    def __init__(self, skip=(), cost=0.01):
        super().__init__("anthropic", "claude-haiku-5-5")
        self.batches, self.skip, self.cost, self.seen = [], tuple(skip), cost, set()

    def call(self, system, user, schema, max_tokens=400):
        assert "nobody would ever ask" in system and "who someone is" in system
        pairs = re.findall(r"^\[([a-z]+)\] (.*)$", user, re.M)
        assert schema["required"] == [i for i, _ in pairs] and set(schema["properties"]) == {i for i, _ in pairs}
        self.batches.append([t for _, t in pairs])
        self.usage.add(self.model, {}, self.price)
        with self.usage.lock:
            self.usage.usd += self.cost
        got = {"zzzz": 5}
        for i, t in pairs:
            if any(x in t for x in self.skip) and t not in self.seen:
                self.seen.add(t)
                continue
            got[i] = 1 if "noise" in t else 5 if "key" in t else 3
        return got, self.cost


def work(tmp, facts, topic=True):
    w = L.Work(tmp / "state" / "work.db")
    w.db.execute("PRAGMA synchronous = OFF")         # a commit a fact below: no waiting for the disk in a test
    for f in facts:
        w.put("edge", f["key"], C.sha256(f["text"]), [["ct_tennis", 1.0]] if topic else [], {}, 0, False, False,
              False, "chats", [], 0, 1, [])
    return w


def scores(w):
    return {k: (s, by) for k, s, by in w.db.execute("SELECT key, score, by FROM importance")}


def test_a_score_is_read_by_its_facts_id_and_a_fact_left_out_is_asked_again_alone(tmp_path):
    facts = [fact(f"f{i:03d}", f"Alex said key thing {i}" if i % 7 == 0 else f"Alex said thing {i}",
                  at=f"2026-11-{1 + i % 28:02d}T10:00:00Z") for i in range(FI.BATCH * 2 + 5)]
    m = Model(skip=("thing 3", "thing 40"))
    w = work(tmp_path, facts)
    st = FI.Job(Graph(facts), m, w, workers=2).run()
    got = scores(w)
    assert st["scored"] == len(facts) and st["left"] == 0 and st["failed"] == 0 and "zzzz" not in got
    assert all(got[f["key"]] == (5 if "key" in f["text"] else 3, FI.BY_MODEL) for f in facts)
    assert max(len(b) for b in m.batches) == FI.BATCH
    skipped = {f["text"] for f in facts if "thing 3" in f["text"] or "thing 40" in f["text"]}
    asked = [t for b in m.batches for t in b]
    assert {t for t in asked if asked.count(t) == 2} == skipped and max(asked.count(t) for t in asked) == 2
    assert [b for b in m.batches if set(b) <= skipped]          # those, asked again on their own


def test_the_parts_he_names_go_first(tmp_path):
    facts = [fact(f"f{i}", f"Alex said thing {i}", at=f"2026-11-{10 + i:02d}T10:00:00Z") for i in range(4)]
    w = work(tmp_path, facts[:3])
    w.put("edge", "f3", C.sha256(facts[3]["text"]), [["ct_kites", 1.0]], {}, 0, False, False, False, "chats", [], 0,
          1, [])
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels" / "parts.json").write_text('{"parts": [{"id": "ct_kites", "name": "Kite flying"}]}')
    m = Model()
    FI.Job(Graph(facts), m, w, first=FI.part_ids(tmp_path, [" kite FLYING", "No such part"])).run()
    assert m.batches[0] == ["Alex said thing 3", "Alex said thing 2", "Alex said thing 1", "Alex said thing 0"]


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


def test_each_topic_keeps_one_copy_of_a_text_and_an_older_copy_steps_in_for_one_replaced(tmp_path):
    say = "Alex's key: he runs Northwind Labs"
    facts = [fact("a_old", say, at="2026-01-01T10:00:00Z"), fact("a_new", say, at="2026-02-01T10:00:00Z"),
             fact("b_newer", say, at="2026-03-01T10:00:00Z"), fact("no_topic", say, at="2026-04-01T10:00:00Z")]
    w = work(tmp_path, facts[:2])
    w.put("edge", "b_newer", C.sha256(say), [["ct_kites", 1.0]], {}, 0, False, False, False, "chats", [], 0, 1, [])
    FI.Job(Graph(facts), Model(), w).run()
    assert scores(w) == {"a_old": (1, FI.BY_RULE), "a_new": (5, FI.BY_MODEL), "b_newer": (5, FI.BY_MODEL)}
    m = Model()
    FI.Job(Graph([facts[0], *facts[2:]]), m, w).run()                      # a newer fact replaced a_new
    assert scores(w)["a_old"] == (5, FI.BY_MODEL) and m.batches == [[say]]


def test_a_fact_dated_before_1970_is_scored_as_any_other(tmp_path):
    facts = [fact("k1", "Alex's key: his grandmother Ilse was born", at="1938-05-01T00:00:00Z"),
             fact("r_old", "Ilse taught at the Belmont school", at="1961-01-01T00:00:00Z"),
             fact("r_new", "Ilse taught at the Belmont school", at="1964-01-01T00:00:00Z")]
    w = work(tmp_path, facts)
    FI.Job(Graph(facts), Model(), w).run()
    assert scores(w) == {"k1": (5, FI.BY_MODEL), "r_old": (1, FI.BY_RULE), "r_new": (3, FI.BY_MODEL)}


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


def test_many_workers_share_the_store(tmp_path):
    """At its real pace: 8 calls at a time book their dollars while the run reads what is spent and keeps scores."""
    facts = [fact(f"f{i:05d}", f"Alex said thing {i}") for i in range(4_000)]
    w = work(tmp_path, [])
    w.db.execute("PRAGMA synchronous=OFF")          # no waiting for the disk: the threads meet more often
    w.db.executemany("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                     "states_detail, source, labelled_at) VALUES ('edge', ?, ?, '[[\"ct_tennis\", 1.0]]', 'auto', 1, "
                     "'{}', 0, 0, 0, 'chats', 1)", [(f["key"], C.sha256(f["text"])) for f in facts])
    st = FI.Job(Graph(facts), Model(cost=0.0001), w, workers=8).run()
    assert st["scored"] == len(facts) == len(scores(w)) and st["failed"] == 0
    assert st["usd_total"] == round(len(facts) / FI.BATCH * 0.0001, 4)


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


def test_on_the_key_alone_it_never_asks_the_subscription(monkeypatch):
    sub = L.Model("claude-subscription", "claude-haiku-5-5", subscription=object(), env={})
    monkeypatch.delenv("FACT_IMPORTANCE_KEY", raising=False)
    assert FI.key_model(sub) is sub
    monkeypatch.setenv("FACT_IMPORTANCE_KEY", "1")
    monkeypatch.setenv("DESK_LLM_API_KEY", "sk-invented")
    m = FI.key_model(sub)
    assert (m.provider, m.model, m.key) == ("anthropic", "claude-haiku-5-5", "sk-invented") and m.subscription is None
    monkeypatch.setenv("DESK_LLM_API_KEY", "")
    assert FI.key_model(sub) is None                 # on, with no key: the free rules only


class Busy:
    """api.anthropic.com over its calls a minute: 429 (or `code`) to the first `times` sends of each batch."""

    def __init__(self, times, code=429, every=1):
        self.times, self.code, self.every, self.seen, self.sends = times, code, every, {}, 0
        self.forms, self.lock = set(), threading.Lock()

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        user = body["messages"][0]["content"]
        with self.lock:
            self.sends += 1
            self.forms.add(json.dumps(body["output_config"]["format"]))
            batch = self.seen.setdefault(user, [len(self.seen), 0])
            batch[1] += 1
            refused = batch[0] % self.every == 0 and batch[1] <= self.times
        if refused:
            raise urllib.error.HTTPError(req.full_url, self.code, "later", {"retry-after": "7"}, None)
        ids = re.findall(r"^\[([a-z]+)\] ", user, re.M)
        return io.BytesIO(json.dumps({"content": [{"type": "text", "text": json.dumps({i: 3 for i in ids})}],
                                      "usage": {"input_tokens": 10, "output_tokens": 10}}).encode())


def many(n):
    return [fact(f"f{i:05d}", f"Alex said thing {i}") for i in range(n)]


def test_a_busy_provider_is_waited_for_and_no_fact_is_left(tmp_path):
    facts, busy, slept = many(FI.BATCH * 60), Busy(times=2), []
    m = L.Model("anthropic", "claude-haiku-5-5", key="k", opener=busy, waits=FI.WAITS, sleep=slept.append)
    w = work(tmp_path, facts)
    st = FI.Job(Graph(facts), m, w, workers=4).run()
    assert st["scored"] == len(facts) == len(scores(w)) and st["left"] == st["failed"] == 0 and st["notes"] == []
    assert len(busy.forms) == 1                       # one answer form for every full batch, not one a call
    assert len(slept) == 120 and all(7 <= s <= 7 + 1 + 7 / 4 for s in slept)      # as long as the provider asked for


def test_failures_spread_over_a_run_do_not_end_it_but_a_refused_key_does_and_is_named(tmp_path):
    facts = many(FI.BATCH * 150)
    w = work(tmp_path / "a", facts)
    m = L.Model("anthropic", "claude-haiku-5-5", key="k", opener=Busy(times=1, code=400, every=5))
    st = FI.Job(Graph(facts), m, w, workers=1).run()
    assert st["failed"] == 30 and st["left"] == 30 * FI.BATCH
    no, slept = Busy(times=9, code=401), []
    m = L.Model("anthropic", "claude-haiku-5-5", key="k", opener=no, waits=FI.WAITS, sleep=slept.append)
    st = FI.Job(Graph(facts), m, work(tmp_path / "b", facts), workers=1).run()
    assert st["scored"] == 0 and FI.FAILED_ROW <= no.sends < FI.FAILED_ROW + 3 and slept == []
    assert st["notes"] == ["importance: the provider answered 401"]
