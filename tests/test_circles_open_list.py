# SPDX-License-Identifier: AGPL-3.0-only
"""GET /v1/asks?state=open as the owner's apps read it, over the real routes and the real desk-gate: an answer he has
sent stays in it, with its card and its time, until it has gone, so "Will send at" and Undo are within reach; an ask
that came back is as open as a new one (`decided` null). On the desks of tests/test_circles_e2e.py; invented names only."""
from __future__ import annotations

import pytest

import core_decide as D
from test_circles_e2e import Front, _registered
from test_circles_undo import answered, fetched, pass_the_slot, sign_undo, to_core


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def listed(front: Front, state: str = "open") -> dict:
    """{ask: its entry in that list}."""
    s, page = front.kit.call("GET", "/v1/asks", query={"state": state})
    assert s == 200, page
    return {c.get("ask") or c["card"]["obj"]["ask"]: c for c in page["cards"]}


def asked(front: Front, text: str = "Is Alex free on the 21st?") -> str:
    ask_id, _ = front.ask(text)
    front.gate_round()
    return ask_id


def approve(front: Front, ask_id: str) -> int:
    """He signs the card, and desk-gate stores the answer: the ms it will leave at."""
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return fetched(front, ask_id)


def test_a_sent_answer_stays_in_the_open_list_until_it_has_gone(front):
    a = asked(front)
    assert listed(front)[a]["decided"] is None
    waiting = D.digest(front.desk)["counts"]
    assert sum(waiting.values()) == 1
    slot = approve(front, a)
    entry = listed(front)[a]
    assert entry["card"]["obj"]["ask"] == a and entry["card"]["obj"]["body"]
    assert (entry["decided"]["state"], entry["decided"]["slot_at"]) == ("queued", None), "desk-gate's time not here yet"
    front.gate.push_inbound()                              # desk-gate's notice of the time it drew
    assert listed(front)[a]["decided"]["slot_at"] == slot
    assert sum(D.digest(front.desk)["counts"].values()) == 0, "an answer on its way is no ask that waits for him"
    pass_the_slot(front, slot)
    front.gate.push_inbound()
    assert answered(front, a) and a not in listed(front) and listed(front, "closed")[a]["decided"]["state"] == "sent"


def test_after_an_undo_the_ask_is_open_again_and_can_be_answered(front):
    """Through the real undo route (a merge once left `_decided` there with one argument too few)."""
    a = asked(front)
    approve(front, a)
    s, out = to_core(front, a, sign_undo(front, a))
    assert (s, out["decided"]["state"]) == (200, "undoing") and out["decided"]["line"], out
    assert listed(front)[a]["decided"]["state"] == "undoing"
    front.gate.poll_outbound(wait_s=0)                     # desk-gate takes it back
    front.gate.push_inbound()                              # and says so
    entry = listed(front)[a]
    assert entry["decided"] is None and entry["card"]["obj"]["body"]
    front.release_store()
    front.desk.redraft()
    slot = approve(front, a)
    assert listed(front)[a]["decided"]["state"] == "queued"
    pass_the_slot(front, slot)
    assert answered(front, a)


def test_after_a_late_refusal_the_ask_is_open_again(front):
    a = asked(front)
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(a), ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    r = front.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    D._back_to_owner(front.desk, r)                        # what any refusal that is no freshness code ends in
    entry = listed(front)[a]
    assert entry["decided"] is None and entry["card"]["obj"]["body"]
    assert front.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "changed"


def test_what_is_on_its_way_is_never_collapsed_and_an_automatic_answer_is_not_listed(front, monkeypatch):
    a, b = asked(front), asked(front, "Where is Alex on the 21st?")
    approve(front, a)
    front.desk.db.x("INSERT INTO decisions(ask, state, kind, payload) VALUES(?,'queued','template','{}')", b)
    front.desk.db.x("UPDATE asks SET state='decided' WHERE id=?", b)
    front.desk.db.x("UPDATE asks SET collapsed=1")
    real = front.desk.load_card
    monkeypatch.setattr(front.desk, "load_card", lambda i: (lambda c, *x: ({**c, "ready_reason": "over_budget"}, *x))(*real(i)))
    s, page = front.kit.call("GET", "/v1/asks", query={"state": "open"})
    assert len(page["cards"]) == 2 and page["collapsed"] == []
    front.desk.db.x("UPDATE decisions SET state='suspended' WHERE ask=?", a)
    assert listed(front)[a]["decided"]["state"] == "suspended"
    front.desk.db.x("UPDATE decisions SET state='queued', kind='auto' WHERE ask=?", a)
    assert a not in listed(front) and a in listed(front, "closed")


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
