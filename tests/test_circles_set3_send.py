# SPDX-License-Identifier: AGPL-3.0-only
"""Send, undo, a removed device and the release hold, in a circle of ticked facts (policy.set3): what the calendar
answers used to carry, kept for the answers there are now. He sends his own words (the app signs Suslik's draft, edited
or not, as his words); an undo before the answer leaves takes it back, and his next answer leaves once; a device he
removed approves nothing, and an answer it approved never leaves; five questions in an hour hold the fifth until he
lifts it, and one lift is spent once. Invented names, keys and data only."""
import pytest

import proto as P
from circles_undo_kit import answered, asked, far_past_any_slot, fetched, front, leaves_once, pass_the_slot, \
    taken_back  # noqa: F401  (front: the fixture)
from frontdesk_core_kit import Kit
from test_circles_e2e import CIRCLE

MIN = 60_000
FIRST, SECOND = "We play tennis at the club on Sundays.", "Sundays at the club, usually in the morning."


def ticks_nothing(kit, circle):
    """His circle signed as the editor signs it now: policy.set3, nothing ticked (his own words need no facts)."""
    kit.owner.commit("release", "policy.set3", f"policy:{circle}",
                     {"circle": circle, "parts": [], "facts_off": None, "facts_on": None})


def send(kit, ask_id, text, **kw):
    """The owner's Send of these words: (status, the response)."""
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id, kind="owner", body_text=text, preview_text=text,
                                                 extra={"body": {"text": text}}), **kw)
    return s, out


def queued(got) -> bool:
    s, out = got
    return s == 200 and out["results"][0]["state"] == "queued"


def kid(key) -> str:
    return P.key_id(P.pub_of(key))


def second_device(k, ts):
    tablet = P.new_key()
    s, out = k.call("POST", "/v1/approvers", k.signed([("approvers", "approver.add", f"approver:{kid(tablet)}", {
        "key": kid(tablet), "pub": P.pub_of(tablet), "kind": "hardware"})], ts=ts))
    assert s == 200, out
    return tablet


def remove_phone(k, by, ts):
    """The tablet removes the phone, whose key is returned; what the kit signs by itself is the tablet's now."""
    old, phone = k.owner.phone, kid(k.owner.phone)
    s, out = k.call("DELETE", f"/v1/approvers/{phone}", k.signed(
        [("approvers", "approver.revoke", f"approver:{phone}", {"key": phone})], key=by, ts=ts))
    assert s == 200, out
    k.owner.phone = by
    return old


@pytest.fixture
def set3_front(front):  # noqa: F811
    ticks_nothing(front.kit, CIRCLE)
    front.release_store()
    return front


def test_an_answer_taken_back_before_it_left_never_arrives_and_his_next_one_leaves_once(set3_front):
    f = set3_front
    a = asked(f)
    assert queued(send(f.kit, a, FIRST, ts=f.now_ms))
    fetched(f, a)                                              # desk-gate holds it until its time
    taken_back(f, a)
    assert not answered(f, a)
    assert queued(send(f.kit, a, SECOND, ts=f.now_ms))
    leaves_once(f, a)
    told = repr(f.page_asks()[a])
    assert SECOND in told and FIRST not in told


def test_an_answer_a_removed_device_sent_never_leaves_and_the_other_device_sends_his(set3_front):
    f, k = set3_front, set3_front.kit
    tablet = second_device(k, f.now_ms)
    f.gate.tick()
    a = asked(f)
    assert queued(send(k, a, FIRST, ts=f.now_ms))
    fetched(f, a)
    f.at(f.now_ms + 60_000)
    phone = remove_phone(k, tablet, f.now_ms)                  # before desk-gate's own check at its time
    pass_the_slot(f, f.now_ms)
    assert not f.gate.store.q("SELECT * FROM ledger WHERE ask=?", (a,))
    f.gate_round()                                             # desk-gate's refusal reaches desk-core
    assert f.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    far_past_any_slot(f)
    assert f.page_asks()[a]["state"] == "waiting" and FIRST not in repr(f.page_asks()[a])
    s, out = send(k, a, SECOND, key=phone, ts=f.now_ms)
    assert (s, out["code"]) == (403, "not_approver"), out
    assert queued(send(k, a, SECOND, key=tablet, ts=f.now_ms))
    pass_the_slot(f, fetched(f, a))
    assert answered(f, a) and SECOND in repr(f.page_asks()[a])


# ------------------------------------------------------------------------------------------------------ release hold

@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    k.setup_person()
    ticks_nothing(k, k.circle)
    return k


def ask(kit):
    """A question about him a minute after the one before: (its id, its card)."""
    kit.clock.t += MIN
    a = kit.ask(text="What do you do on Sundays?")[0]
    kit.desk.process_pending()
    return a, kit.card(a)[0]


def held(kit):
    row = kit.desk.db.one("SELECT reason FROM holds WHERE person=?", kit.person)
    return row and row["reason"]


def lift(kit, a, signed):
    return kit.call("POST", f"/v1/asks/{a}/release-hold", signed)


def test_five_in_an_hour_hold_the_fifth_and_one_lift_lets_five_more_through_once(kit):
    asks = [ask(kit) for _ in range(5)]
    assert held(kit) == "rate" and [c["ready_reason"] == "hold" for _, c in asks] == [False] * 4 + [True]
    signed = kit.signed([("changes", "hold.lift", f"hold:{kit.person}", {"person": kit.person})])
    s, out = lift(kit, asks[4][0], signed)
    assert s == 200 and asks[4][0] in out["released"], out
    assert held(kit) is None and kit.card(asks[4][0])[0]["ready_reason"] != "hold"
    for i in range(4):                                         # what raised the hold raises no other
        assert ask(kit)[1]["ready_reason"] != "hold" and held(kit) is None, i
    a, card = ask(kit)
    assert card["ready_reason"] == "hold" and held(kit) == "rate"
    assert lift(kit, a, signed)[0] == 409 and held(kit) == "rate"    # the same signature lifts nothing again
