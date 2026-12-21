# SPDX-License-Identifier: AGPL-3.0-only
"""Suslik answers any question that fits the circle (the owner, 2026-12-21: "suslik must answer on any question that
fits the circle"). A circle shares topic parts (contours: "Tennis", "Northwind budgets"); a question of any kind, about
the owner or about someone else, is drafted from the facts of the parts the person's circles share: his memory and
the facts taken from his mail, sorted into those parts. Nothing of a part they do not share reaches the writer. A
question no shared fact touches gets a card with no draft, and nothing goes to the model. Blocked still wins. No
per-day question limit holds a question back. Invented names, ids and keys only."""
import json
import os
import sqlite3

import pytest

import export as EX
import frontdesk_core_kit as K
import ticks as TK
from test_frontdesk_drafter import ANSWER, Model, asked_card, d, w  # noqa: F401  (fixtures)

TENNIS = "Alex plays tennis with Rafa at the Belem club on Sundays."               # names someone else
TENNIS_MAIL = "An email from the Belem club confirms the tennis court booking for Sunday."
NORTHWIND = "The Northwind budget for the 2027 platform team is approved."
FACTS = {"u1": (TENNIS, "ct_tennis", "chats", 1), "u2": (TENNIS_MAIL, "ct_tennis", "gmail", 0),
         "u3": (NORTHWIND, "ct_northwind", "gmail", 0)}
OTHER = {"asks": [{"intent": "other", "range": None, "slot": None, "topic": None}], "about": "owner", "lang": "en"}
ABOUT_RAFA = {**OTHER, "about": "someone_else"}


@pytest.fixture
def p(d, monkeypatch):
    """Two parts of his, each sorted from his memory and his mail: Tennis (an interest) and Northwind budgets (work)."""
    kit, proxy, model, calls = d

    class Graph(K._NoGraph):
        def run(self, q, **kw):
            if "RELATES_TO" in q:
                return [{"uuid": k, "fact": FACTS[k][0], "envelope": None} for k in kw["keys"] if k in FACTS]
            return []
    monkeypatch.setattr(K, "_NoGraph", Graph)
    # the registry names Rafa: the old people check would have kept the tennis fact from every circle
    names = os.path.join(kit.dir, "registry", "names.json")
    with open(names, encoding="utf-8") as f:
        reg = json.load(f)
    with open(names, "w", encoding="utf-8") as f:
        json.dump({**reg, "others": ["rafa"]}, f)
    C = EX.contours_rule()
    path = os.path.join(kit.dir, "labels", "labels.db")
    old = sqlite3.connect(path)
    events = old.execute("SELECT key, contours, conf, mentions_others, by FROM label WHERE kind='event'").fetchall()
    old.close()
    os.unlink(path)
    con = sqlite3.connect(path)
    con.executescript(C.SCHEMA)
    C.add_tier_columns(con)
    con.executemany("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                    "states_detail, source, labelled_at) VALUES ('event', ?, '', ?, ?, ?, '{}', 0, ?, 0, 'calendar', 1)",
                    [(k, cs, by, conf, mo) for k, cs, conf, mo, by in events])
    for i, (key, (text, part, source, others)) in enumerate(FACTS.items()):
        con.execute("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                    "states_detail, source, episodes, at, labelled_at, tier, never) VALUES ('edge', ?, ?, ?, 'model', "
                    "0.9, ?, 0, ?, 0, ?, '[]', ?, 1, 1, '[]')",
                    (key, C.sha256(text), json.dumps([[part, 0.9]]), json.dumps({part: 1}), others, source, i))
    con.commit()
    con.close()
    with open(os.path.join(kit.dir, "defs", "defs.json"), "w", encoding="utf-8") as f:
        json.dump({"seq": 1, "floors": {"chats": [], "gmail": []}, "contours": [
            {"id": "ct_tennis", "name": "Tennis", "version": 1},
            {"id": "ct_northwind", "name": "Northwind budgets", "version": 1}]}, f)
    kit.owner.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False, "kind": k} for c, k in (("ct_tennis", "interests"), ("ct_northwind", "work"))]})
    return kit, proxy, model, calls


def share(kit, parts: dict, blocked: bool = False):
    """The person's circle signed with policy.set2: these parts on, his days at free/busy, nothing else."""
    kit.owner.commit("release", "policy.set2", f"policy:{kit.circle}", TK.set2_body(kit.circle, {
        "levels": {} if blocked else {"availability": 1}, "parts": parts, **({"blocked": True} if blocked else {})},
        {c: {"kind": k} for c, k in (("ct_tennis", "interests"), ("ct_northwind", "work"))}))
    kit.clock.t += 120_000
    kit.release_run()


def drafted(kit, model, text, parse, answer=None, topic=None):
    """(the card, the system prompt the writer read or None when nothing went to the model). `topic`: the words of
    the question its reading marks as what it is about (the parse's topic span)."""
    if topic:
        at = text.index(topic)
        parse = {**parse, "asks": [{**parse["asks"][0], "topic": [[at, at + len(topic)]]}]}
    kit.parse = parse
    model.answers = [answer or {**ANSWER, "text": "From what I have: see the facts.", "used": []}]
    before = len(model.bodies)
    a = asked_card(kit, text=text)
    kit.desk.suggest_again()
    card, _ = kit.card(a)
    return card, (model.bodies[-1]["system"] if len(model.bodies) > before else None)


def test_a_tennis_circle_answers_where_he_knows_rafa_from_its_memory_and_mail_and_shows_the_quotes(p):
    kit, proxy, model, calls = p
    share(kit, {"ct_tennis": 1})
    card, system = drafted(kit, model, "Where do you know Rafa from?", ABOUT_RAFA,
                           {**ANSWER, "text": "We play tennis together at the Belem club on Sundays.", "used": ["p1"]},
                           topic="Rafa")
    assert system is not None and TENNIS in system and TENNIS_MAIL in system
    assert NORTHWIND not in system and "Northwind" not in json.dumps(calls)        # the writer's whole input
    assert {p["reason"] for p in card["parts"]} == {"other"}                       # no about_other refusal
    s = card["suggestion"]
    assert s["state"] == "ready" and s["signed"]["obj"]["kind"] == "answer"
    assert len(s["quotes"]) == 1 and s["quotes"][0]["text"] in (TENNIS, TENNIS_MAIL)   # what the draft tells


def test_a_tennis_circle_does_not_answer_a_northwind_budget_question(p):
    kit, proxy, model, calls = p
    share(kit, {"ct_tennis": 1})
    card, system = drafted(kit, model, "Find me the email about the Northwind budget for 2027", OTHER,
                           topic="Northwind budget")
    assert system is None and calls == []                                         # nothing went to the model
    assert card["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None}
    assert card["parts"][0]["status"] == "no_draft"


def test_a_northwind_circle_answers_the_budget_email_question_and_not_the_tennis_one(p):
    kit, proxy, model, calls = p
    share(kit, {"ct_northwind": 1})
    card, system = drafted(kit, model, "Find me the email about the Northwind budget for 2027", OTHER,
                           {**ANSWER, "text": "The 2027 platform budget is approved.", "used": ["p1"]},
                           topic="Northwind budget")
    assert system is not None and NORTHWIND in system
    assert TENNIS not in json.dumps(calls) and TENNIS_MAIL not in json.dumps(calls)
    assert card["suggestion"]["state"] == "ready" and [q["text"] for q in card["suggestion"]["quotes"]] == [NORTHWIND]
    n = len(model.bodies)
    card, system = drafted(kit, model, "Who do you play tennis with on Sundays?", OTHER, topic="tennis")
    assert system is None and len(model.bodies) == n
    assert card["suggestion"]["why"] == "no_facts"


def test_a_question_the_shared_facts_do_not_answer_gets_no_holding_draft(p):
    kit, proxy, model, calls = p
    share(kit, {"ct_tennis": 1})
    card, system = drafted(kit, model, "Which tennis racket brand do you use?", OTHER,
                           {**ANSWER, "kind": "holding", "text": "Let me come back to you on that.", "used": []},
                           topic="tennis racket")
    assert system is not None                                     # tennis facts touch it, so the writer looked
    assert card["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None}


def test_a_circle_sharing_only_availability_gets_no_draft_for_memory_questions(p):
    kit, proxy, model, calls = p
    share(kit, {})
    for text, parse in (("Where do you know Rafa from?", ABOUT_RAFA),
                        ("Find me the email about the Northwind budget for 2027", OTHER)):
        card, system = drafted(kit, model, text, parse)
        assert system is None and card["suggestion"]["why"] == "no_facts"
    assert calls == []


def test_a_blocked_person_gets_only_the_polite_no_and_nothing_reaches_a_model(p):
    kit, proxy, model, calls = p
    share(kit, {}, blocked=True)
    n = len(kit.llm_calls)
    card, system = drafted(kit, model, "Where do you know Rafa from?", ABOUT_RAFA)
    assert system is None and calls == [] and len(kit.llm_calls) == n
    assert card["ready_reason"] == "blocked" and card["suggestion"]["why"] == "blocked"


def test_no_daily_or_first_week_question_limit_holds_a_question_back(p):
    """A new person asking more than the old first-week limit (5 a day) in a day: each is read and drafted."""
    kit, proxy, model, calls = p
    share(kit, {"ct_tennis": 1})
    kit.parse = OTHER
    n = len(kit.llm_calls)
    reasons = []
    for i in range(8):
        kit.clock.t += 20 * 60_000                                # spread out: no burst for the abuse probe
        a = asked_card(kit, text=f"Who do you play tennis with, question {i}?")
        card, _ = kit.card(a)
        reasons.append(card["ready_reason"])
    assert len(kit.llm_calls) == n + 8
    assert "over_budget" not in reasons and "hold" not in reasons, reasons
