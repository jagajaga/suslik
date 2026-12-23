# SPDX-License-Identifier: AGPL-3.0-only
"""An answer one of the owner's devices approved, and that device is removed before the answer leaves: the question is
his again. desk-gate's and the senders' own refusals are in test_frontdesk_gate_slot.py and test_frontdesk_sender.py;
here it is what desk-core makes of them, and the whole way with every part real (test_circles_e2e.py). Invented names,
keys and data only."""
import pytest

import proto as P
from test_circles_undo import asked, decide, far_past_any_slot, fetched, front, pass_the_slot  # noqa: F401
from test_frontdesk_core import answers, kit, ready_ask  # noqa: F401


def kid(key) -> str:
    return P.key_id(P.pub_of(key))


def second_device(k, ts):
    """The owner adds a tablet with his phone."""
    tablet = P.new_key()
    s, out = k.call("POST", "/v1/approvers", k.signed([("approvers", "approver.add", f"approver:{kid(tablet)}", {
        "key": kid(tablet), "pub": P.pub_of(tablet), "kind": "hardware"})], ts=ts))
    assert s == 200, out
    return tablet


def remove_phone(k, by, ts):
    """The other device removes the phone, whose key is returned; what the kit signs by itself is the other's now."""
    old = k.owner.phone
    phone = kid(old)
    s, out = k.call("DELETE", f"/v1/approvers/{phone}", k.signed(
        [("approvers", "approver.revoke", f"approver:{phone}", {"key": phone})], key=by, ts=ts))
    assert s == 200, out
    (row,) = [a for a in k.call("GET", "/v1/approvers")[1]["approvers"] if a["key"] == phone]
    assert row["state"] == "revoked", row
    k.owner.phone = by
    return old


def state(desk, ask_id) -> tuple:
    return (desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"],
            desk.db.one("SELECT state FROM decisions WHERE ask=?", ask_id)["state"])


def released(desk, ask_id) -> int:
    return desk.db.one("SELECT COUNT(*) AS n FROM released WHERE ask_id=?", ask_id)["n"]


def to_answer(k, ask_id) -> bool:
    """His list of open questions has it, with no answer of his on its way."""
    cards = {c["card"]["obj"]["ask"]: c for c in k.call("GET", "/v1/asks", query={"state": "open"})[1]["cards"]}
    return ask_id in cards and cards[ask_id]["decided"] is None


@pytest.mark.parametrize("code", ["gate_key", "key_not_valid"])
def test_an_answer_a_removed_device_approved_is_his_question_again(kit, code):  # noqa: F811
    tablet = second_device(kit, kit.clock())
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    sent, seen = len(answers(kit, a)), kit.desk.events_after(0)[-1]["id"]
    assert sent == 1 and not to_answer(kit, a)
    phone = remove_phone(kit, tablet, kit.clock())
    s, out = kit.notice("refused", a, code=code)
    assert s == 200 and out["state"] == "changed", out
    assert state(kit.desk, a) == ("open", "changed") and to_answer(kit, a)
    assert released(kit.desk, a) == 0
    assert [e["kind"] for e in kit.desk.events_after(seen)].count("changed") == 1
    # heard again, and over the next hours' work: nothing is sent again
    assert kit.notice("refused", a, code=code)[1]["state"] == "unknown"
    import core_sched as S
    for _ in range(3):
        kit.clock.t += 20 * 60_000
        S.tick(kit.desk)
    assert len(answers(kit, a)) == sent and state(kit.desk, a) == ("open", "changed")
    # the removed phone approves nothing any more; the other device does
    kit.days(kit.person, "2027-01-20", 3)
    kit.desk.refresh_flags()
    (s, out), _ = kit.decide(kit.decision_leaves(a), key=phone)
    assert (s, out["code"]) == (403, "not_approver"), out
    assert len(answers(kit, a)) == sent and state(kit.desk, a) == ("open", "changed")
    (s, out), _ = kit.decide(kit.decision_leaves(a), key=tablet)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    assert len(answers(kit, a)) == sent + 1


def test_all_the_way_it_never_leaves_and_the_other_device_can_answer(front):  # noqa: F811
    k = front.kit
    tablet = second_device(k, front.now_ms)
    front.gate.tick()
    a = asked(front)
    decide(front, a)
    assert fetched(front, a) == front.now_ms                  # stored to go at once
    front.at(front.now_ms + 60_000)
    phone = remove_phone(k, tablet, front.now_ms)             # before its re-check runs
    pass_the_slot(front, front.now_ms)
    assert front.page_asks()[a]["state"] in ("sent", "waiting")
    assert not front.gate.store.q("SELECT * FROM ledger WHERE ask=?", (a,))
    front.gate_round()                                        # the gate's notice reaches desk-core
    assert state(front.desk, a) == ("open", "changed") and to_answer(k, a) and released(front.desk, a) == 0
    far_past_any_slot(front)
    page = front.page_asks()[a]
    assert page["state"] == "waiting" and not page.get("answer"), page
    assert state(front.desk, a) == ("open", "changed")
    front.release_store()
    front.gate_round()
    (s, out), _ = k.decide(k.decision_leaves(a), key=phone, ts=front.now_ms)
    assert (s, out["code"]) == (403, "not_approver"), out
    decide(front, a, key=tablet)
    pass_the_slot(front, fetched(front, a))
    assert front.page_asks()[a]["state"] == "answered"


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
