# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/fact_sorting.py: the current facts the parts left in no part, sorted by the model into the part they are
about (only when it is also their nearest part), or into Everything else, with a score and private categories, on its
own budget over all runs, asked again when off the form, never guessed. The parts pass's stand-in graph and model
(tests/test_contour_parts.py), and a stand-in sorting model. Invented people, places and companies only."""
import json
import re

import pytest

np = pytest.importorskip("numpy")

import contour_label as L
import contour_parts as P
import contours as C
import fact_importance as FI
import fact_sorting as FS
from test_contour_parts import FakeGraph, FakeModel, corpus, fact, gateway_adds, parts_json, rows, sources

COST = 0.01


class SortModel(L.Model):
    """Answers by the fact's text: `answers` {a word in the text: "topic | score | private"}, else "none | 3 | none";
    a text in `off` gets an answer off the form."""

    def __init__(self, answers=None, off=()):
        super().__init__("anthropic", "claude-haiku-5-5")
        self.answers, self.off, self.requests = dict(answers or {}), set(off), []
        self.cost = COST

    def call(self, system, user, schema, max_tokens=400):
        self.requests.append({"system": system, "user": user, "schema": schema})
        out = {}
        for i, text in re.findall(r"^\[([a-z]+)\] (.*)$", user, re.M):
            if any(o in text for o in self.off):
                out[i] = "Tennis | 9 | none"
                continue
            out[i] = next((a for w, a in self.answers.items() if w in text), "none | 3 | none")
        return out, self.cost

    def asked(self):
        return [t for r in self.requests for t in re.findall(r"^\[[a-z]+\] (.*)$", r["user"], re.M)]


def job(tmp, facts, sort_model=None, model=None, sorting="new", importance=True):
    return P.Job(FakeGraph(facts), model or FakeModel(), sources(), circles=tmp / "circles", state=tmp / "state",
                 owner="Alex", vault=None, workers=2, sorting=sorting, sort_model=sort_model, importance=importance)


def noise_keys(facts):
    """The facts the parts leave in no part, each with the part number it is nearest (as the pass computes them)."""
    fs = P.read_facts(FakeGraph(facts), sources())
    cl = P.cluster(fs.x, fs.ends, np.argsort(np.asarray(fs.keys, dtype=object)))
    out = [i for i in range(len(fs.keys)) if cl.member[i] < 0]
    near = FS.nearest_part(fs.x, out, cl.centroids)
    tennis = int(cl.member[fs.keys.index("t000")])
    return {fs.keys[i]: int(n) == tennis for i, n in zip(out, near)}


def store(tmp):
    return L.Work(tmp / "state" / "work.db")


def test_the_daily_pass_and_the_ship_sort_nothing_until_the_first_run_by_hand(tmp_path):
    facts = corpus(noise=6)
    s = SortModel()
    st = job(tmp_path, facts, s).run()
    assert s.requests == [] and st["sorting"] is None
    assert [p["name"] for p in parts_json(tmp_path / "circles")] != [] and \
        FS.EVERYTHING_ELSE not in [p["name"] for p in parts_json(tmp_path / "circles")]
    assert not any(k.startswith("n") for _, k in rows(tmp_path / "circles"))       # an unsorted fact: in no topic


def test_a_topic_is_taken_only_where_it_is_the_facts_nearest_part_else_everything_else(tmp_path):
    facts = corpus(noise=12)
    near_tennis = noise_keys(facts)
    assert any(near_tennis.values()) and not all(near_tennis.values())
    s = SortModel(answers={"A thing happened": "Tennis | 4 | none"})
    st = job(tmp_path, facts, s, sorting="all").run()
    ps = parts_json(tmp_path / "circles")
    assert ps[-1]["name"] == FS.EVERYTHING_ELSE and ps[-1]["facts"] == sum(1 for v in near_tennis.values() if not v)
    ids = {p["name"]: p["id"] for p in ps}
    rs = rows(tmp_path / "circles")
    for key, tennis in near_tennis.items():
        r = rs[("edge", key)]
        assert r.contours == [[ids["Tennis"] if tennis else ids[FS.EVERYTHING_ELSE], 1.0]], key
        assert r.tier == FS.TIER and r.never == [] and r.importance == 4 and r.by == P.AUTO
    assert st["sorting"]["sorted"] == len(near_tennis) and st["sorting"]["left"] == 0
    assert store(tmp_path).meta(FS.DONE) is True
    # the topics offered are the parts with their descriptions; the example of the form is no part of his
    system = s.requests[0]["system"]
    assert "- Tennis: Matches, practice and the club." in system and "- Company budgets:" in system
    assert FS.EVERYTHING_ELSE not in system and '"Kite flying | 5 | money"' in system
    # the same id every pass; the gateway adds it as a part, ticked in no circle
    gateway_adds(tmp_path / "circles")
    job(tmp_path, facts, SortModel()).run()
    assert parts_json(tmp_path / "circles")[-1] == ps[-1]


def test_private_categories_are_kept_in_the_row_so_a_ticked_part_holds_them_back(tmp_path):
    facts = corpus(noise=4) + [fact("n_door", "The door code of the Eastport flat is 4821", None,
                                    np.random.default_rng(9), ("e_x9", None))]
    s = SortModel(answers={"door code": "none | 4 | credentials, money"})
    job(tmp_path, facts, s, sorting="all").run()
    gateway_adds(tmp_path / "circles")
    defs = C.load_defs(str(tmp_path / "circles" / "defs" / "defs.json"))
    r = rows(tmp_path / "circles")[("edge", "n_door")]
    assert r.never == ["credentials", "money"] and r.tier == FS.TIER
    other = {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")}[FS.EVERYTHING_ELSE]
    # what desk-export reads: in Everything else, and private (a circle that ticks the part has it only where he
    # ticked the fact by itself)
    assert C.part_fact(r, defs, C.release_defs(defs, [r]), {}, C.sha256("The door code of the Eastport flat is 4821")) \
        == ([other], True)
    plain = rows(tmp_path / "circles")[("edge", "n000")]
    assert C.part_fact(plain, defs, C.release_defs(defs, [plain]), {}, C.sha256(
        next(f["text"] for f in facts if f["key"] == "n000")))[1] is False


def test_an_answer_off_the_form_is_asked_again_and_never_guessed(tmp_path):
    facts = corpus(noise=4)
    s = SortModel(off={"happened, 2"})
    st = job(tmp_path, facts, s, sorting="all").run()
    assert s.asked().count("A thing happened, 2") == FS.TRIES
    assert ("edge", "n002") not in rows(tmp_path / "circles")                      # in no topic
    assert st["sorting"]["left"] == 1 and store(tmp_path).meta(FS.DONE) is True      # every fact was asked about
    s = SortModel()
    job(tmp_path, facts, s).run()                         # so the daily pass asks for the one left, and only it
    assert s.asked() == ["A thing happened, 2"] and ("edge", "n002") in rows(tmp_path / "circles")
    for bad in ("Tennis | 4", "Sailing | 4 | none", "none | 6 | none", "none | 3 | passwords", "none|3|"):
        assert FS.parse_sorts({"abc": bad}, ["abc"], ["Tennis"]) == {}
    assert FS.parse_sorts({"abc": " tennis | 4 | Money ", "abd": "none | 1 | none"}, ["abc", "abd"], ["Tennis"]) == \
        {"abc": (0, 4, ["money"]), "abd": (None, 1, [])}


class Refusing(SortModel):
    """Refuses a whole call when one of its facts holds `word`; `dead`: the provider refuses every call."""

    def __init__(self, word="", dead=False):
        super().__init__()
        self.word, self.dead = word, dead

    def call(self, system, user, schema, max_tokens=400):
        got = super().call(system, user, schema, max_tokens)
        if self.dead:
            raise L.ModelError("the provider answered 401")
        if self.word in user:
            raise L.NoAnswer("the model refused")
        return got


def test_one_refused_fact_costs_no_other_fact_its_answer(tmp_path):
    facts = corpus(noise=FS.BATCH + 5)
    s = Refusing("happened, 7")
    st = job(tmp_path / "a", facts, s, sorting="all").run()
    left = [k for k in noise_keys(facts) if ("edge", k) not in rows(tmp_path / "a" / "circles")]
    assert left == ["n007"] and st["sorting"]["left"] == 1 and store(tmp_path / "a").meta(FS.DONE) is True
    s = Refusing(dead=True)                               # no answer about any text: never halved, and not done
    st = job(tmp_path / "b", corpus(noise=FS.BATCH * 1), s, sorting="all").run()
    assert len(s.requests) == 1 and st["sorting"]["sorted"] == 0


def test_the_budget_over_all_runs_stops_the_sorting_and_says_so(tmp_path, monkeypatch):
    facts = corpus(noise=4) + [fact(f"m{i:03d}", f"Something else came up, {i}", None, np.random.default_rng(i),
                                    (f"e_m{i}", None)) for i in range(60)]
    s, s2 = SortModel(), SortModel()
    cost = s.cost = s2.cost = FS.Sorter(s, store(tmp_path)).per_call(2)    # each call costs what is reckoned
    monkeypatch.setattr(FS, "TOTAL_USD", cost * 2.5)
    st = job(tmp_path, facts, s, sorting="all").run()
    # one call, or two (a second is started only while the first's dollars are not yet booked): never a third
    assert len(s.requests) in (1, 2) and "budget" in st["sorting"]["stopped"] and st["sorting"]["left"] > 0
    assert any("sorting stopped" in n for n in st["sorting"]["notes"])
    # another run starts from what every run spent: two calls fit in all, and the dollars never pass the budget
    st = job(tmp_path, facts, s2, sorting="all").run()
    assert len(s.requests) + len(s2.requests) == 2 and "budget" in st["sorting"]["stopped"]
    spent = store(tmp_path).meta(FS.SPENT)
    assert spent == pytest.approx(2 * cost) and spent <= FS.TOTAL_USD


def test_a_fact_whose_text_changed_is_asked_again_and_no_other(tmp_path):
    facts = corpus(noise=6)
    job(tmp_path, facts, SortModel(), sorting="all").run()
    changed = [dict(f, text="A thing happened later, 3") if f["key"] == "n003" else f for f in facts]
    s = SortModel()
    job(tmp_path, changed, s).run()                                  # the daily pass, after the run by hand
    assert s.asked() == ["A thing happened later, 3"]


def test_the_parts_pass_asks_nothing_again_about_sorted_facts(tmp_path):
    facts = corpus(noise=6)
    job(tmp_path, facts, SortModel(), sorting="all").run()
    m, s = FakeModel(), SortModel()
    job(tmp_path, facts, s, model=m).run()
    assert s.requests == [] and m.requests == []                  # no sorting, no check, no importance call
    # a sorted fact that joins a part later is not checked again: its sha256 is in the check's store
    assert {r[0] for r in store(tmp_path).db.execute("SELECT sha256 FROM fact_check")} >= {
        C.sha256(f["text"]) for f in facts if f["key"].startswith("n")}


def test_call_records_are_not_asked_and_a_part_mostly_of_them_is_not_offered(tmp_path):
    rng = np.random.default_rng(4)
    calls_v = rng.normal(size=64)
    calls_v /= np.linalg.norm(calls_v)
    facts = corpus(noise=4)
    facts += [dict(fact(f"c{i:03d}", f"Alex called Dana, call {i}", calls_v, rng, ("e_owner", "e_dana")),
                   name="CALLED") for i in range(30)]
    facts += [dict(fact("c_stray", "Alex missed a call from Sam", None, rng, ("e_y", None)), name="MISSED_CALL_VOICE")]
    names = {"tennis": "Tennis", "budget": "Company budgets"}

    class Named(FakeModel):
        def call(self, system, user, schema, max_tokens=400):
            if schema is P.NAME_SCHEMA and "called" in user:
                self.requests.append({"system": system, "user": user, "schema": schema})
                return {"name": "Calls", "description": "Calls made and missed."}, 0.0
            return super().call(system, user, schema, max_tokens)

    s = SortModel()
    job(tmp_path, facts, s, model=Named(names=names), sorting="all").run()
    assert "Calls" in [p["name"] for p in parts_json(tmp_path / "circles")]
    system = s.requests[0]["system"]
    assert "- Calls:" not in system and "- Tennis:" in system
    assert not any("missed a call" in t for t in s.asked())
    assert ("edge", "c_stray") not in rows(tmp_path / "circles")


def test_a_repeat_takes_the_answer_of_the_newer_copy_and_the_score_one(tmp_path):
    rng = np.random.default_rng(11)
    facts = corpus(noise=4)
    text = "Dana's bank PIN is 9921"
    facts += [fact("n_old", text, None, rng, ("e_z", None), at="2026-01-01T10:00:00Z"),
              fact("n_new", text, None, rng, ("e_w", None), at="2026-12-01T10:00:00Z")]
    s = SortModel(answers={"PIN": "none | 4 | credentials"})
    job(tmp_path, facts, s, sorting="all").run()
    assert s.asked().count(text) == 1
    rs = rows(tmp_path / "circles")
    assert rs[("edge", "n_old")].never == rs[("edge", "n_new")].never == ["credentials"]
    assert rs[("edge", "n_new")].importance == 4 and rs[("edge", "n_old")].importance == 1
    assert dict(store(tmp_path).db.execute("SELECT key, by FROM importance WHERE key IN ('n_old', 'n_new')")) == \
        {"n_old": FI.BY_RULE, "n_new": FS.BY_MODEL}


def test_the_prompt_shares_importances_words_and_offers_the_answer_form():
    assert FI.SCORE_LINES in FS.SORT_PROMPT and FI.SCORE_LINES in FI.IMPORTANCE_PROMPT
    assert "{never}" in FS.SORT_PROMPT and "{topics}" in FS.SORT_PROMPT
    assert FS.schema(["abc"]) == {"type": "object", "additionalProperties": False, "required": ["abc"],
                                  "properties": {"abc": {"type": "string"}}}
    assert json.dumps(FS.topic_name(" Boats |  sails "), ensure_ascii=False) == '"Boats / sails"'


# what must stay private may be the last thing a fact says: the model reads all of it
LONG = "Alex wrote down how to get into the house in Eastport. " * 5 + "The door code is 4821."


def test_old_dates_no_date_no_text_and_a_long_text_are_sorted_without_a_failure(tmp_path):
    """Real facts: some dated before 1970 (a time below 0), one with no date, one with no text, one long and one too long
    for the model to read whole, which stays in no part."""
    rng = np.random.default_rng(13)
    facts = corpus(noise=2)
    old = "Alex's grandfather was born in Eastport"
    facts += [fact("o_single", "Alex's grandmother kept bees in Eastport", None, rng, ("e_o1", None),
                   at="1931-05-02T00:00:00Z"),
              fact("o_first", old, None, rng, ("e_o2", None), at="1912-03-01T00:00:00Z"),
              fact("o_again", old, None, rng, ("e_o3", None), at="1950-03-01T00:00:00Z"),
              dict(fact("o_nodate", "Alex once visited Northport", None, rng, ("e_o4", None)), at=None),
              fact("o_empty", "   ", None, rng, ("e_o5", None)),
              fact("o_long", LONG, None, rng, ("e_o6", None)),
              fact("o_too_long", "Alex wrote a very long note. " * 400, None, rng, ("e_o7", None))]
    s = SortModel(answers={"grandfather": "none | 5 | none"})
    # (the importance pass at the end is fixed for old dates on its own: fact_importance.todo)
    st = job(tmp_path, facts, s, sorting="all", importance=False).run()
    asked = s.asked()
    assert asked.count(old) == 1 and "Alex's grandmother kept bees in Eastport" in asked
    assert "Alex once visited Northport" in asked and not any(not t.strip() for t in asked)
    assert FI.LINE_CHARS < len(LONG) <= FS.CHARS and LONG in asked and all(len(t) <= FS.CHARS for t in asked)
    rs = rows(tmp_path / "circles")
    assert rs[("edge", "o_again")].importance == 5 and rs[("edge", "o_first")].importance == 1   # the newer is asked
    assert not {("edge", "o_empty"), ("edge", "o_too_long")} & set(rs)
    assert ("edge", "o_long") in rs and ("edge", "o_nodate") in rs
    assert st["sorting"]["left"] == 0


def test_a_failed_run_says_only_the_exceptions_type_and_where(monkeypatch, capsys):
    """Its container is removed with it: the run's last line is all that is left, and never a fact's text."""
    def boom(argv):
        {}["Dana's door code is 4821"]
    monkeypatch.setattr(P, "main", boom)
    assert L.main(["sort"]) == 1
    out = capsys.readouterr().out
    assert re.fullmatch(r"FAILED KeyError at contour_label\.py:\d+\n", out) and "4821" not in out
