# SPDX-License-Identifier: AGPL-3.0-only
"""Every kind of question a question can be read as (render.INTENTS), through the real desk-core, day signer,
desk-export, draft-check, desk-gate with the senders' check, and the asker page's own check, up to an answer on the
page: the drafted answer where desk-core drafts one, the owner's own words, and the polite no. A kind it cannot draft
says why on its card. On the desks of tests/test_circles_e2e.py; invented names, places and days only."""
from __future__ import annotations

import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core_decide as D  # noqa: E402
import draftcheck as DC  # noqa: E402
import proto as P  # noqa: E402
import render as R  # noqa: E402
from frontdesk_core_kit import _write_key  # noqa: E402
from test_circles_e2e import CALENDAR, CIRCLE, PERSON, Front, NoGraph, _registered, page_verdict  # noqa: E402

DAYS = {"from": "2027-01-20", "to": "2027-01-22"}
SLOT = {"start": "2027-01-21T10:00", "minutes": 60}
STATEMENT = "I mostly read sailing novels."
# the match weighs a word by how few of his statements hold it: with one or two marked, a single word never counts
OTHERS = ("My coffee is always black.", "I cycle to the harbour.", "I learn the cello.", "Mondays are for pottery.")
MAY = {"availability": "free_busy_day", "whereabouts": "city", "plans": "free_busy_travel_day",
       "meeting_request": "free_busy_day", "recommendation": "quotable", "preference": "quotable", "status": "quotable"}


# three whole days around the 21st that an event no label has sorted yet fills: a run of hidden busy days, which the
# day signer flags (a change he has not looked at flags nothing any more)
NEW = {"account": "personal", "calendar_id": CALENDAR, "id": "ev-new", "uid": "ev-new",
       "start": "2027-01-20", "end": "2027-01-23", "all_day": True, "status": "confirmed",
       "organizer_self": True, "event_type": "default", "transparency": "opaque", "self_response": "accepted",
       "updated": "1", "assistant": False, "others": 0, "summary": "Invented event", "location": "", "time_zone": "UTC"}


@pytest.fixture
def desks(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    k = f.kit
    DC.look(k.dir, now=f.now_ms)                           # as the minute job does while draft-check has no marks
    k.owner.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": [], "intents": MAY, "trip_lead_days": 3, "quotes_auto": False})
    k.circle = CIRCLE
    for text in (STATEMENT, *OTHERS):
        k.quote(text)
    _write_key(k.dir, "draft-check", k.owner.comp_keys["draft-check"])
    f.vault = str(tmp_path / "vault")
    os.makedirs(f.vault)
    f.desk.llm = k.llm                                     # the parse as each test sets it
    f.release_store()
    yield f
    f.close()


def part(intent: str, **kw) -> dict:
    """One part of a question as the parser returns it: a quote kind names its topic, not days."""
    days = None if intent in (*R.QUOTE_INTENTS, "other") else DAYS
    return {"intent": intent, "range": days, "slot": SLOT if intent == "meeting_request" else None,
            "topic": [[4, 18]] if intent in R.QUOTE_INTENTS else None, **kw}


def asked(f: Front, text: str, *parts) -> tuple[str, dict]:
    """(ask id, the question) once its card is final: drafted, the flag asked for and answered, drafted again."""
    f.at(f.now_ms + 2 * 3_600_000)                         # no repeat of the question before, and fresh rows
    f.release_store()
    f.kit.parse = {"asks": list(parts), "about": "owner", "lang": "en"}
    ask_id, ask = f.ask(text)
    f.gate_round()
    f.gate_round()
    return ask_id, ask


def arrives(f: Front, tmp, ask_id: str, ask: dict, leaves: list) -> dict:
    """The owner signs; desk-gate takes it at the first fetch, and at its slot the asker's page shows and checks it."""
    queued(f, leaves)
    f.gate.push_inbound()
    f.gate.poll_outbound(wait_s=0)
    delivered, at = f.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert delivered == 1, "the senders' check refused it"
    f.at(int(at * 1000) + 1000)
    f.gate.tick()
    item = f.page_asks()[ask_id]
    assert item["state"] == "answered"
    assert page_verdict(f, item, ask, tmp) in ("", None)
    return item["answer"]["body"]


def queued(f: Front, leaves: list) -> None:
    (s, out), _ = f.kit.decide(leaves, ts=f.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out


def own_words(f: Front, ask_id: str, text: str) -> list:
    """His own text, through the real draft-check, as the leaves he signs alone."""
    sha = P.dhash({"text": text})
    s, out = f.kit.call("POST", f"/v1/asks/{ask_id}/check", {**f.kit.text_signed("draft.check", sha), "text": text})
    assert s == 200, out
    DC.run(f.kit.dir, NoGraph(), f.vault, now=f.now_ms)
    s, out = f.kit.call("GET", f"/v1/asks/{ask_id}/check")
    assert out["state"] == "done" and out["verdict"]["obj"]["class"] == "proceed", out
    return f.kit.decision_leaves(ask_id, kind="owner", body_text=text, preview_text=text, extra={
        "body": {"text": text}, "check": P.dhash(out["verdict"]["obj"])})


@pytest.mark.parametrize("intent", R.INTENTS)
def test_every_kind_of_question_can_be_answered_three_ways(desks, tmp_path, intent):
    f = desks
    ask_id, ask = asked(f, "Any sailing novels you would read? Where will Alex be then?", part(intent))
    card, _ = f.kit.card(ask_id)
    (p,) = card["parts"]
    if intent == "other":                                  # no template for it: the card says so
        assert (p["status"], p["reason"], card["body"], card["ready_reason"]) == ("no_draft", "other", None, "no_draft")
    else:
        assert p["status"] == "draft" and card["body"], (p["reason"], card["ready_reason"])
        body = arrives(f, tmp_path, ask_id, ask, f.kit.decision_leaves(ask_id))
        assert body["text"] == card["body"]["text"]
        assert (STATEMENT in body["text"]) == (intent in R.QUOTE_INTENTS)
    ask_id, ask = asked(f, "And what about another time?", part(intent))
    assert arrives(f, tmp_path, ask_id, ask, own_words(f, ask_id, "I will tell you on the phone."))["text"] \
        == "I will tell you on the phone."
    ask_id, ask = asked(f, "One more question, then?", part(intent))
    r = f.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id)
    no = f.desk.refusal_body(r)
    leaves = f.kit.decision_leaves(ask_id, kind="refusal", body_text=no["text"], preview_text=no["preview"])
    assert arrives(f, tmp_path, ask_id, ask, leaves)["text"] == no["text"]


def test_one_answer_tells_free_days_and_places(desks, tmp_path):
    """Two questions in one: its flag statement covers the days of both parts, and the one answer holds both."""
    f = desks
    ask_id, ask = asked(f, "Is Alex free then, and where?", part("availability"),
                        part("whereabouts", range={"from": "2027-01-22", "to": "2027-01-25"}))
    card, _ = f.kit.card(ask_id)
    assert [p["status"] for p in card["parts"]] == ["draft", "draft"]
    assert (card["flag"]["obj"]["from"], card["flag"]["obj"]["to"]) == ("2027-01-20", "2027-01-25")
    assert arrives(f, tmp_path, ask_id, ask, f.kit.decision_leaves(ask_id))["text"] == card["body"]["text"]


@pytest.mark.parametrize("intent", ["availability", "whereabouts"])
def test_an_answer_about_a_flagged_day_goes_only_signed_alone_with_its_flag(desks, tmp_path, intent):
    """His calendar changed on a day since he last looked: the day signer flags it, for places as for free days. The
    card says to check it on its own; signed like any other it is refused, with the flag line signed it arrives."""
    f = desks
    f.events = [NEW]
    ask_id, ask = asked(f, "What about the 21st?", part(intent))
    card, _ = f.kit.card(ask_id)
    assert card["flag"]["obj"]["flag"] is True and card["ready_reason"] == "blocking" and card["body"]
    (s, out), _ = f.kit.decide(f.kit.decision_leaves(ask_id), ts=f.now_ms)
    assert (out["results"][0]["state"], out["results"][0]["code"]) == ("refused", "flagged"), out
    leaves = f.kit.decision_leaves(ask_id, extra={"flagged": True})
    assert arrives(f, tmp_path, ask_id, ask, leaves)["text"] == card["body"]["text"]


@pytest.mark.parametrize("intent", [i for i in R.INTENTS if i not in (*R.QUOTE_INTENTS, "other")])
def test_days_past_the_calendar_are_never_told_and_the_card_says_why(desks, tmp_path, intent):
    """The calendar Suslik can see ends on 21 February. A question that goes past that day gets no draft, not even for
    the days before it, and a reason of its own; his own words still go, and hold nothing of the reason."""
    f = desks
    days = {"from": "2027-02-20", "to": "2027-02-23"}
    ask_id, ask = asked(f, "And in late February?", part(intent, range=days, slot={"start": "2027-02-23T10:00",
                        "minutes": 60} if intent == "meeting_request" else None))
    card, _ = f.kit.card(ask_id)
    (p,) = card["parts"]
    assert (p["status"], p["reason"], p["rows"], card["body"]) == ("no_draft", "beyond_calendar", [], None)
    assert card["ready_reason"] == "no_draft" and card["flag"] is None
    body = arrives(f, tmp_path, ask_id, ask, own_words(f, ask_id, "I will tell you on the phone."))
    assert body["text"] == "I will tell you on the phone."


def test_a_part_left_out_goes_with_the_statement_of_the_whole_card(desks, tmp_path):
    """He sends only the free days of an answer that would also tell where he is: the statement stays the card's, over
    more days than the answer tells, and that covers it."""
    f = desks
    ask_id, ask = asked(f, "Is Alex free then, and where?", part("availability"),
                        part("whereabouts", range={"from": "2027-01-22", "to": "2027-01-25"}))
    card, _ = f.kit.card(ask_id)
    desk, r = f.desk, f.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id)
    mat, only = D.material(desk, r, desk.read_open(ask_id), card), [{"n": 0}]
    b = desk.render_body(mat["parse"], only, mat["policy"], mat["quotes"], mat["first_day"], mat["rows"], mat["rel"], r)
    assert b["text"] != card["body"]["text"] and card["flag"]["obj"]["to"] == "2027-01-25"
    leaves = f.kit.decision_leaves(ask_id, body_text=b["text"], preview_text=b["preview"], extra={"parts": only})
    assert arrives(f, tmp_path, ask_id, ask, leaves)["text"] == b["text"]


@pytest.mark.parametrize("intent", ["availability", "whereabouts"])
def test_a_flag_that_comes_after_he_signed_brings_the_card_back(desks, tmp_path, intent):
    """He signed a card with no flag line. Before desk-gate fetches the answer his calendar changes on a day it tells,
    and the day signer says so: nothing leaves, and the ask is in front of him again, with the line. Signed alone with
    it, it arrives."""
    f = desks
    ask_id, ask = asked(f, "What about the 21st?", part(intent))
    card, _ = f.kit.card(ask_id)
    assert card["flag"]["obj"]["flag"] is False and card["ready_reason"] != "blocking"
    queued(f, f.kit.decision_leaves(ask_id))
    f.events = [NEW]
    f.release_store()
    f.gate.poll_outbound(wait_s=0)
    assert f.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,)) == (0,)
    f.gate_round()
    card, _ = f.kit.card(ask_id)
    assert f.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "open"
    assert card["flag"]["obj"]["flag"] is True and card["ready_reason"] == "blocking"
    leaves = f.kit.decision_leaves(ask_id, extra={"flagged": True})
    assert arrives(f, tmp_path, ask_id, ask, leaves)["text"] == card["body"]["text"]


@pytest.mark.parametrize("flagged", [False, True], ids=["no statement", "flagged"])
@pytest.mark.parametrize("way", ["own words", "polite no"])
def test_his_own_words_and_the_polite_no_never_wait_for_a_flag(desks, tmp_path, way, flagged):
    """A question about days, and the day signer has said nothing about them, or has flagged one: the draft cannot go,
    what he writes himself and the polite no can. They tell nothing of his calendar."""
    f = desks
    f.events = [NEW] if flagged else []
    ask_id, ask = asked(f, "What about the 21st?", part("availability"))
    if not flagged:
        shutil.rmtree(os.path.join(f.kit.dir, "days", "flags"))
        f.desk.draft_and_sign(ask_id)
    card, _ = f.kit.card(ask_id)
    assert (card["flag"] is not None) == flagged
    (s, out), _ = f.kit.decide(f.kit.decision_leaves(ask_id), ts=f.now_ms)
    assert out["results"][0]["state"] == ("refused" if flagged else "changed"), out
    if way == "own words":
        leaves, text = own_words(f, ask_id, "I will tell you on the phone."), "I will tell you on the phone."
    else:
        no = f.desk.refusal_body(f.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id))
        leaves, text = f.kit.decision_leaves(ask_id, kind="refusal", body_text=no["text"],
                                             preview_text=no["preview"]), no["text"]
    assert arrives(f, tmp_path, ask_id, ask, leaves)["text"] == text


@pytest.mark.parametrize("intent", R.QUOTE_INTENTS)
def test_a_quote_never_waits_for_a_flag(desks, tmp_path, intent):
    """No days in it: desk-core asks for no statement, and the answer goes with none in the store at all."""
    f = desks
    flags = os.path.join(f.kit.dir, "days", "flags")
    shutil.rmtree(flags, ignore_errors=True)
    ask_id, ask = asked(f, "Any sailing novels you would read?", part(intent))
    card, _ = f.kit.card(ask_id)
    assert not os.path.isdir(flags) or not os.listdir(flags)
    assert card["flag"] is None and card["ready_reason"] != "checking"
    assert STATEMENT in arrives(f, tmp_path, ask_id, ask, f.kit.decision_leaves(ask_id))["text"]
