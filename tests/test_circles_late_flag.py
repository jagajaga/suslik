# SPDX-License-Identifier: AGPL-3.0-only
"""A day is flagged after the owner signed an answer about it: his calendar changed, and the day signer says so. The
answer does not leave on the old signature, wherever it is by then, and the card is in front of him again with the line
(PROTOCOL.md §12, `withdraw`). The real desk-core, day signer and desk-gate; invented names and events only."""
from __future__ import annotations

import json
import os
import shutil

import pytest

import core_decide as D
import core_sched as S
import gate as G
from test_circles_every_question import NEW
from test_circles_e2e import CALENDAR, Front, _registered
from test_circles_undo import answered, fetched, pass_the_slot, sign_undo, to_core, to_gate


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def sent(front, flagged: bool | None = None) -> tuple[str, int]:
    """(ask, the ms its answer will leave at): asked, signed, and held by desk-gate."""
    ask_id, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    front.gate_round()
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id, extra={"flagged": True} if flagged else None),
                                   ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return ask_id, fetched(front, ask_id)


def flag(front, on: bool = True) -> None:
    """His calendar changes (or the event he had not seen is gone), and the day signer runs again."""
    front.events = [NEW] if on else []
    front.release_store()


def relayed(front) -> list:
    return [x for x in (json.loads(r["item"]) for r in front.desk.db.q("SELECT item FROM outbound ORDER BY cursor"))
            if x.get("type") == "withdraw"]


def decision(front, ask_id) -> str:
    return front.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask_id)["state"]


def test_a_flag_after_desk_gate_took_the_answer_brings_the_card_back(front):
    a, slot = sent(front)
    flag(front)
    S.tick(front.desk)
    (w,) = relayed(front)
    assert set(w) == {"type", "ask", "C"} and (w["ask"], w["C"]) == (a, front.kit.commitment(a))
    front.gate.poll_outbound(wait_s=0)
    pass_the_slot(front, slot)
    assert not answered(front, a)
    front.gate.push_inbound()
    card, _ = front.kit.card(a)
    assert decision(front, a) == "changed" and card["flag"]["obj"]["flag"] is True
    assert front.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert card["ready_reason"] == "blocking"
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(a, extra={"flagged": True}), ts=front.now_ms)
    assert out["results"][0]["state"] == "queued", out
    slot = fetched(front, a)
    S.tick(front.desk)                                     # signed with the line: the same flag takes nothing back
    front.gate.poll_outbound(wait_s=0)
    pass_the_slot(front, slot)
    assert answered(front, a)


def test_an_answer_that_has_gone_stays_sent(front):
    a, slot = sent(front)
    pass_the_slot(front, slot)
    assert answered(front, a)
    flag(front)
    S.tick(front.desk)                                     # desk-gate's notice is not here yet: desk-core still asks
    assert len(relayed(front)) == 1
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    assert answered(front, a) and decision(front, a) == "sent"
    S.tick(front.desk)
    assert len(relayed(front)) <= 1


def test_an_answer_signed_with_the_warning_stays(front):
    flag(front)
    a, slot = sent(front, flagged=True)
    flag(front)                                            # signed again by a later run: no news
    S.tick(front.desk)
    assert relayed(front) == []
    pass_the_slot(front, slot)
    assert answered(front, a)


@pytest.mark.parametrize("what", ["the same again", "none", "the polite no"])
def test_nothing_but_a_new_flag_takes_an_answer_back(front, what):
    """The same statement signed by a later run, with a new end; no statement at all; and a new flag
    on a day of an ask that got the polite no."""
    if what == "the polite no":
        a, _ = front.ask("Is Alex free on the 21st?")
        front.gate_round()
        no = front.desk.refusal_body(front.desk.db.one("SELECT * FROM asks WHERE id=?", a))
        (s, out), _ = front.kit.decide(front.kit.decision_leaves(a, kind="refusal", body_text=no["text"],
                                                                 preview_text=no["preview"]), ts=front.now_ms)
        assert out["results"][0]["state"] == "queued", out
        slot = fetched(front, a)
        flag(front)
    else:
        a, slot = sent(front)
        front.at(front.now_ms + 1000)
        if what == "none":
            shutil.rmtree(os.path.join(front.kit.dir, "days", "flags"))
        else:
            front.release_store()
    S.tick(front.desk)
    assert relayed(front) == []
    pass_the_slot(front, slot)
    assert answered(front, a)


def test_desk_core_asks_once_and_a_second_request_for_it_changes_nothing(front):
    a, _ = sent(front)
    c = front.kit.commitment(a)
    flag(front)
    for _ in range(3):
        S.tick(front.desk)
    (w,) = relayed(front)
    front.gate.poll_outbound(wait_s=0)
    for _ in range(2):
        front.gate.handle_outbound(dict(w))
    assert front.gate.store.q("SELECT COUNT(*) FROM pending") == [(0,)]
    notices = [json.loads(x[0]) for x in front.gate.store.q("SELECT item FROM inbound")]
    assert [x for x in notices if x["type"] == "refused"] == [
        {"type": "refused", "ask": a, "C": c, "code": "gate_withdrawn"}]


def test_a_request_about_the_answer_before_never_takes_back_the_new_one(front):
    a, _ = sent(front)
    flag(front)
    S.tick(front.desk)
    (old,) = relayed(front)
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(a, extra={"flagged": True}), ts=front.now_ms)
    slot = fetched(front, a)
    front.gate.handle_outbound(old)
    for bad in ({"type": "withdraw", "ask": a}, {**old, "x": 1}, {**old, "C": None}):
        with pytest.raises(G.Refuse):
            front.gate.handle_outbound(bad)
    pass_the_slot(front, slot)
    assert answered(front, a)


@pytest.mark.parametrize("first", ["undo", "withdraw"])
def test_an_undo_and_a_new_flag_at_once_end_in_one_open_ask(front, first):
    """Whichever desk-gate hears first: the answer never leaves, it says so once, and the ask is open."""
    a, slot = sent(front)
    signed = sign_undo(front, a)
    flag(front)
    S.tick(front.desk)
    if first == "undo":
        to_gate(front, signed)                             # the app's direct path
        front.gate.poll_outbound(wait_s=0)
    else:
        front.gate.poll_outbound(wait_s=0)
        to_gate(front, signed)
    s, out = to_core(front, a, signed)
    assert s == 200, out
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    pass_the_slot(front, slot)
    assert not answered(front, a)
    assert front.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert decision(front, a) == "undone"


def test_a_restart_in_between_loses_no_request(front):
    """desk-core asked and stopped; desk-gate took the answer back and stopped before it could say so: both go on."""
    from core_desk import Desk
    a, slot = sent(front)
    flag(front)
    S.tick(front.desk)
    again = Desk(front.kit.dir, host=front.desk.host, llm=front.kit.llm, clock=front.kit.clock, auto_answers=True)
    assert D.withdraw_flagged(again) == 0, "asked twice"
    front.gate.poll_outbound(wait_s=0)
    g = G.Gate(front.gate.cfg, clock=front.gate.clock, core=front.gate.core)
    assert g.store.q("SELECT COUNT(*) FROM pending") == [(0,)]
    g.push_inbound()
    assert again.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "changed"


def test_a_flag_elsewhere_in_the_calendar_takes_nothing_back(front):
    a, slot = sent(front)
    front.events = [{**NEW, "start": "2027-02-11T08:00:00Z", "end": "2027-02-11T18:00:00Z", "calendar_id": CALENDAR}]
    front.release_store()
    S.tick(front.desk)
    assert relayed(front) == []
    pass_the_slot(front, slot)
    assert answered(front, a)
