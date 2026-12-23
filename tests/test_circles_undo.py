# SPDX-License-Identifier: AGPL-3.0-only
"""When an approved answer leaves, and an undo of it (docs/CIRCLES.md §7.3, §8.3; frontdesk/PROTOCOL.md §4, §12), with
desk-core, desk-gate, the day signer and desk-export all real, as in test_circles_e2e.py. What the owner reads must be
what happened: the one time is desk-gate's own, and "taken back" is never said of an answer that went out. Invented
names and data only."""
import json

import pytest

from test_circles_e2e import Front, _registered

QUESTION = "Is Alex free on the 21st?"


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def decide(front, ask_id, **kw):
    """The owner's approval of the ask's card; its signed envelope."""
    (s, out), signed = front.kit.decide(front.kit.decision_leaves(ask_id), ts=kw.pop("ts", front.now_ms), **kw)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return signed


def asked(front):
    ask_id, _ = front.ask(QUESTION)
    front.gate_round()
    return ask_id


def fetched(front, ask_id) -> int:
    """desk-gate stores the answer: the ms it will leave at."""
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    row = front.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert row[0] == 1, "desk-gate refused the approved answer"
    return int(row[1] * 1000)


def sign_undo(front, ask_id) -> dict:
    s = front.kit.signed([("release", "asks.undo", f"undo:{ask_id}", {"ask": ask_id})], ts=front.now_ms)
    return {k: s[k] for k in ("env", "leaves", "sig")}


def to_core(front, ask_id, signed) -> tuple:
    return front.kit.call("POST", f"/v1/asks/{ask_id}/undo", json.loads(json.dumps(signed)))


def to_gate(front, signed) -> None:
    status, doc, _ = front.http("POST", "/v1/narrow", {"signed": signed})
    assert status == 202, doc


def shown(front, ask_id) -> dict:
    """What became of the decision: as the owner's app reads it, and for an ask that is open again, where the app reads
    none (`decided` null), as desk-core wrote it down."""
    for state in ("open", "closed"):
        s, page = front.kit.call("GET", "/v1/asks", query={"state": state})
        assert s == 200
        for c in page["cards"]:
            if (c.get("ask") or c["card"]["obj"]["ask"]) == ask_id:
                return c["decided"] or dict(front.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", ask_id))
    raise AssertionError("no decision to read")


def answered(front, ask_id) -> bool:
    return front.page_asks()[ask_id]["state"] == "answered"


def pass_the_slot(front, at_ms: int) -> None:
    front.at(at_ms + 1000)
    front.gate.tick()


def far_past_any_slot(front) -> None:
    for _ in range(6):
        front.at(front.now_ms + 30 * 60_000)
        front.gate_round()


# ----------------------------------------------------------------------------------------------- one delivery time

def test_the_owner_reads_the_time_desk_gate_drew_and_the_answer_leaves_then(front):
    ask_id = asked(front)
    decide(front, ask_id)
    d = shown(front, ask_id)
    assert d["state"] == "queued" and d["slot_at"] is None and "{time}" not in d["line"]     # nobody knows it yet
    at = fetched(front, ask_id)
    assert shown(front, ask_id)["slot_at"] is None
    front.gate.push_inbound()
    d = shown(front, ask_id)
    assert d["slot_at"] == at and "{time}" in d["line"]
    assert front.desk.db.one("SELECT sent_at FROM released WHERE ask_id=?", ask_id)["sent_at"] == at
    front.at(at - 1)
    front.gate.tick()
    assert not answered(front, ask_id)
    front.at(at + 1)
    front.gate.tick()
    assert answered(front, ask_id) and front.page_asks()[ask_id]["answered_at"] == at
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "sent"


def test_an_answer_sent_again_shows_its_new_time_only(front):
    """The day signer ran between the approval and the fetch: desk-gate refuses the older rows, desk-core sends the
    same decision with fresh ones, and the time shown is the one drawn for that."""
    ask_id = asked(front)
    decide(front, ask_id)
    first = fetched(front, ask_id)
    front.gate.push_inbound()
    item, ctx = front.gate.store.one("SELECT item, ctx FROM pending WHERE ask=?", (ask_id,))
    front.gate.notify_refused(json.loads(item), _stale())
    with front.gate.store.tx():
        front.gate._take_back(ask_id, json.loads(ctx))
    assert shown(front, ask_id)["slot_at"] == first
    front.gate.push_inbound()
    assert shown(front, ask_id) == {"state": "queued", "slot_at": None, "line": shown(front, ask_id)["line"]}
    again = fetched(front, ask_id)
    front.gate.push_inbound()
    assert shown(front, ask_id)["slot_at"] == again


def _stale():
    import gate as G
    return G.Refuse("sender refused", by="sender", code="stale")


# ------------------------------------------------------------------------------------------- an undo, and the truth

def test_an_undo_just_before_the_time_takes_the_answer_back(front):
    """The direct path is down: the undo goes through desk-core alone, a second before the time. Until desk-gate has
    said so, the owner reads that it is being taken back, not that it was."""
    ask_id = asked(front)
    decide(front, ask_id)
    at = fetched(front, ask_id)
    front.gate.push_inbound()
    front.at(at - 1000)
    s, out = to_core(front, ask_id, sign_undo(front, ask_id))
    assert s == 200 and out["decided"]["state"] == "undoing" and out["decided"]["line"], out
    assert front.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "decided"
    front.gate.poll_outbound(wait_s=0)
    assert shown(front, ask_id)["state"] == "undoing"
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "undone"
    assert front.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "open"
    assert front.desk.db.one("SELECT COUNT(*) n FROM released")["n"] == 0
    far_past_any_slot(front)
    assert not answered(front, ask_id) and not front.gate.store.q("SELECT 1 FROM ledger")


def test_an_undo_after_the_answer_left_but_before_desk_core_heard_never_reads_taken_back(front):
    """The answer left a moment ago, and desk-gate's notice has not reached desk-core. The undo is taken, since
    desk-core cannot know; every reading until the end says "taking back" or "sent", never "taken back"."""
    ask_id = asked(front)
    decide(front, ask_id)
    at = fetched(front, ask_id)
    front.gate.push_inbound()
    pass_the_slot(front, at)
    assert answered(front, ask_id) and shown(front, ask_id)["state"] == "queued"
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)                                                   # on both paths, as the app does
    s, out = to_core(front, ask_id, signed)
    read = [out["decided"]["state"], shown(front, ask_id)["state"]]
    for step in (lambda: front.gate.poll_outbound(wait_s=0), front.gate.push_inbound, front.gate.tick,
                 front.gate_round):
        step()
        read.append(shown(front, ask_id)["state"])
    assert read[0] == "undoing" and read[-1] == "sent" and set(read) == {"undoing", "sent"}, read
    assert answered(front, ask_id)
    s, out = to_core(front, ask_id, sign_undo(front, ask_id))
    assert (s, out["code"]) == (422, "too_late")


def test_an_undo_at_the_time_itself_before_desk_gate_let_the_answer_go_takes_it_back(front):
    """The slot has come but its check has not run (a busy minute): no page shows the answer, so it can be taken
    back, and desk-core hears of that once and of nothing else."""
    ask_id = asked(front)
    decide(front, ask_id)
    at = fetched(front, ask_id)
    front.at(at + 1000)
    to_gate(front, sign_undo(front, ask_id))
    front.gate.tick()
    assert not answered(front, ask_id)
    told = [json.loads(i)["type"] for (i,) in front.gate.store.q("SELECT item FROM inbound ORDER BY seq")]
    assert [t for t in told if t in ("sent", "refused", "undone")] == ["undone"], told


def test_an_undo_before_desk_gate_fetched_the_answer(front):
    """The direct path is faster than the answer itself: desk-gate refuses the answer when it comes, and desk-core
    reads that as the undo it is, not as an answer that needs another look."""
    ask_id = asked(front)
    decide(front, ask_id)
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "undone"
    assert not front.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")
    s, out = to_core(front, ask_id, signed)                                  # desk-core's own copy comes last
    assert s == 200 and out["decided"]["state"] == "undone", out
    far_past_any_slot(front)
    assert not answered(front, ask_id)


# --------------------------------------------------------------------------------------- deciding again after an undo

def taken_back(front, ask_id) -> None:
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)
    s, out = to_core(front, ask_id, signed)
    assert s == 200, out
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"


def leaves_once(front, ask_id) -> None:
    pass_the_slot(front, fetched(front, ask_id))
    assert answered(front, ask_id)
    front.gate_round()
    assert shown(front, ask_id)["state"] == "sent"
    assert front.gate.store.one("SELECT COUNT(*) FROM ledger WHERE ask=?", (ask_id,))[0] == 1


def queued_item(front, ask_id) -> dict:
    import core_decide as D
    (cur,) = [r["cursor"] for r in front.desk.db.q("SELECT cursor, item FROM outbound")
              if json.loads(r["item"]).get("ask") == ask_id and json.loads(r["item"])["type"] == "answer"]
    return D.outbound_item(front.desk, cur)


def test_after_an_undo_the_owner_answers_again_and_it_leaves_once(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    decide(front, ask_id)
    leaves_once(front, ask_id)


@pytest.mark.parametrize("ahead_ms", [0, 5 * 60_000], ids=["same clock", "a phone 5 minutes ahead"])
def test_the_decision_taken_back_never_leaves_when_desk_core_sends_it_again(front, ahead_ms):
    """A desk-core that replays the taken-back decision, also one a phone with a fast clock dated after the undo: the
    order is the chain's, so desk-gate's own check and the senders' check each refuse it."""
    import gate as G
    ask_id = asked(front)
    decide(front, ask_id, ts=front.now_ms + ahead_ms)
    item = queued_item(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    with pytest.raises(G.Refuse) as e:
        front.gate.accept_answer(json.loads(json.dumps(item)))
    assert e.value.why == "undone"
    v = front.gate.view()
    front.gate.undone = lambda *a: False                                      # the senders' check alone
    with pytest.raises(G.Refuse) as e:
        front.gate._senders_check(json.loads(json.dumps(item)), v, front.gate.clock())
    assert e.value.code == "undone"


def test_an_undo_on_the_direct_path_alone_stops_every_decision_until_the_chain_has_it(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)                                                   # desk-core never got it
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id)
    front.gate_round()
    front.gate_round()
    assert front.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    assert shown(front, ask_id)["state"] == "undone"
    s, out = to_core(front, ask_id, signed)                                  # the app's retry: the same signed record
    assert s == 200, out
    front.gate_round()
    decide(front, ask_id)
    leaves_once(front, ask_id)


def test_a_decision_signed_before_the_undo_was_seen_is_signed_again_and_taken_once(front):
    """409 `heads` names the heads to sign at: no card bounces back from desk-gate."""
    ask_id = asked(front)
    old = dict(front.kit.owner.state().heads)
    decide(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms, heads=old)
    assert (s, out["code"]) == (409, "heads"), out
    assert out["heads"] == front.kit.owner.state().heads and out["seqs"]["release"] > 0
    assert shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id, heads=out["heads"])
    leaves_once(front, ask_id)


def test_the_undo_s_own_response_names_the_heads_to_decide_at(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    s, out = to_core(front, ask_id, sign_undo(front, ask_id))
    heads = out["applied"]["heads"]
    front.gate_round()
    front.gate_round()
    decide(front, ask_id, heads=heads)
    leaves_once(front, ask_id)


def refused_by_core(front, ask_id, signed) -> None:
    s, out = to_core(front, ask_id, signed)
    assert (s, out["code"]) == (409, "stale"), out


def test_an_undo_tapped_on_two_devices_lets_his_next_answer_leave(front):
    """Both signed at one version and both posted on the direct path; desk-core can take only one."""
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    first, second = sign_undo(front, ask_id), sign_undo(front, ask_id)
    to_gate(front, first)
    to_gate(front, second)
    s, out = to_core(front, ask_id, first)
    assert s == 200, out
    refused_by_core(front, ask_id, second)
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id)
    leaves_once(front, ask_id)


def test_an_undo_refused_as_stale_and_signed_again_lets_his_next_answer_leave(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    stale = sign_undo(front, ask_id)
    taken_back(front, ask_id)                                                # the other device was faster
    decide(front, ask_id)
    fetched(front, ask_id)
    refused_by_core(front, ask_id, stale)
    again = sign_undo(front, ask_id)                                         # his app replayed the logs
    for signed in (stale, again):
        to_gate(front, signed)
    s, out = to_core(front, ask_id, again)
    assert s == 200, out
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id)
    leaves_once(front, ask_id)


def restarted(front) -> None:
    """desk-gate's process ends and starts again on the same queue."""
    import random

    import gate as G
    old = front.gate
    front.gate = G.Gate(old.cfg, clock=old.clock, core=old.core, rand=random.Random(8))


def test_an_undo_from_a_device_with_old_logs_takes_back_the_newer_answer_desk_gate_holds(front):
    """D1, an undo, D2, and an undo whose signature still names a head from before the first. It is in no chain and
    older than the undo there, yet D2 is what the owner wants back: it never leaves, also when desk-core sends the same
    signed decision again and after a restart. His next decision does."""
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    behind = sign_undo(front, ask_id)
    taken_back(front, ask_id)
    decide(front, ask_id)
    item = queued_item(front, ask_id)
    fetched(front, ask_id)
    front.gate.push_inbound()
    to_gate(front, behind)
    refused_by_core(front, ask_id, behind)
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "undone"                         # what he reads, on every device
    import gate as G
    for gate in ("running", "restarted"):
        if gate == "restarted":
            restarted(front)
        with pytest.raises(G.Refuse, match="undone"):
            front.gate.accept_answer(json.loads(json.dumps(item)))
    far_past_any_slot(front)
    assert front.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    decide(front, ask_id)
    fetched(front, ask_id)
    front.gate.narrow(behind)                                                # the app's retry of what was taken: no news
    row = front.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))
    front.at(int(row[0] * 1000) + 1000)
    front.gate.tick()
    assert front.gate.store.one("SELECT COUNT(*) FROM ledger WHERE ask=?", (ask_id,))[0] == 1
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "sent"


def test_a_late_copy_of_the_undo_the_chain_has_leaves_the_next_answer_alone(front):
    """The asker host could not be reached when he tapped: the direct post comes once he has decided again."""
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    signed = sign_undo(front, ask_id)
    s, out = to_core(front, ask_id, signed)
    assert s == 200, out
    front.gate_round()
    front.gate_round()
    assert shown(front, ask_id)["state"] == "undone"
    front.gate.store.q("DELETE FROM narrow")                                 # as if desk-core's copy had not come either
    decide(front, ask_id)
    at = fetched(front, ask_id)
    to_gate(front, signed)
    pass_the_slot(front, at)
    assert answered(front, ask_id)


def test_a_late_second_copy_takes_the_next_answer_back_and_he_can_decide_again(front):
    """desk-gate cannot tell it from an undo of the newer answer, so it holds that one back and says so."""
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    second = sign_undo(front, ask_id)
    taken_back(front, ask_id)
    refused_by_core(front, ask_id, second)
    decide(front, ask_id)
    fetched(front, ask_id)
    to_gate(front, second)
    front.gate.push_inbound()
    assert shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id)
    leaves_once(front, ask_id)


def test_two_undos_and_the_newest_counts(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    between = dict(front.kit.owner.state().heads)
    decide(front, ask_id)
    item = queued_item(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms, heads=between)
    assert (s, out["code"]) == (409, "heads"), out
    assert front.gate.undone(item, front.gate.view())
    decide(front, ask_id)
    leaves_once(front, ask_id)


def test_a_late_copy_of_an_earlier_undo_does_not_take_back_the_new_answer(front):
    """The app retries the direct path on its own: the first undo comes once more after the second answer is stored."""
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)
    to_core(front, ask_id, signed)
    front.gate_round()
    front.gate_round()
    decide(front, ask_id)
    at = fetched(front, ask_id)
    to_gate(front, signed)
    pass_the_slot(front, at)
    assert answered(front, ask_id)


def test_an_undone_ask_gets_no_automatic_answer(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    assert front.gate.undone({"type": "auto", "ask": ask_id}, front.gate.view())
    assert not front.gate.undone({"type": "auto", "ask": "ak_" + "A" * 16}, front.gate.view())


# ------------------------------------------------------------------------- a notice that comes again after a new answer

def losing_acks(front, kind):
    """desk-core takes desk-gate's notices of one kind, but its answer to them is lost on the way: desk-gate keeps the
    notice, and everything behind it, to send again. Returns what it kept sending, and a function that ends the loss."""
    real, kept = front.gate.core.inbound, []

    def inbound(item):
        took = real(item)
        if item.get("type") != kind:
            return took
        kept.append(json.loads(json.dumps(item)))
        return False
    front.gate.core.inbound = inbound
    return kept, lambda: setattr(front.gate.core, "inbound", real)


def test_an_undone_notice_whose_answer_was_lost_does_not_undo_the_next_decision(front):
    ask_id = asked(front)
    decide(front, ask_id)
    fetched(front, ask_id)
    kept, heal = losing_acks(front, "undone")
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)
    s, out = to_core(front, ask_id, signed)
    assert s == 200, out
    front.gate.push_inbound()
    assert len(kept) == 1 and shown(front, ask_id)["state"] == "undone"
    decide(front, ask_id)                                                    # the owner answers again
    heal()
    front.gate.push_inbound()                                                # and the same notice comes again
    assert not front.gate.store.q("SELECT 1 FROM inbound")                   # taken as done: desk-gate stops sending it
    assert shown(front, ask_id)["state"] == "queued"
    leaves_once(front, ask_id)


def test_a_refused_notice_whose_answer_was_lost_does_not_void_the_next_decision(front):
    ask_id = asked(front)
    decide(front, ask_id)
    signed = sign_undo(front, ask_id)
    to_gate(front, signed)                                                   # before desk-gate fetched the answer
    kept, heal = losing_acks(front, "refused")
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    assert [k["code"] for k in kept] == ["gate_undone"] and shown(front, ask_id)["state"] == "undone"
    s, out = to_core(front, ask_id, signed)
    assert s == 200, out
    decide(front, ask_id)
    heal()
    front.gate.push_inbound()
    assert not front.gate.store.q("SELECT 1 FROM inbound") and shown(front, ask_id)["state"] == "queued"
    assert not front.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")
    leaves_once(front, ask_id)


def test_a_slot_notice_of_the_decision_before_never_gives_its_time_to_the_next(front):
    """desk-gate sends in order, so the old time comes late only when desk-gate itself goes back, as one restored from
    a copy does: the notice is the real one, sent once more."""
    ask_id = asked(front)
    decide(front, ask_id)
    sent = []
    real = front.gate.core.inbound
    front.gate.core.inbound = lambda item: sent.append(json.loads(json.dumps(item))) or real(item)
    fetched(front, ask_id)
    taken_back(front, ask_id)
    decide(front, ask_id)
    (old,) = [i for i in sent if i["type"] == "slot"]
    assert real(old) is True
    assert shown(front, ask_id).get("slot_at") is None                       # no time until desk-gate draws its own
    front.at(front.now_ms + 60_000)                                          # sent at once: a minute later, its own
    at = fetched(front, ask_id)
    front.gate.push_inbound()
    assert real(old) is True and shown(front, ask_id)["slot_at"] == at != old["slot_at"]
    leaves_once(front, ask_id)


def test_a_stale_refusal_heard_twice_still_sends_the_answer_once(front):
    """desk-core queues the same decision again for each time it hears the refusal, so desk-gate gets two copies: it
    stores the first, and the second is no refusal, for the answer still goes."""
    ask_id = asked(front)
    decide(front, ask_id)
    front.release_store()                                                    # a newer signer run: the copy is stale
    kept, heal = losing_acks(front, "refused")
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    front.gate.push_inbound()
    assert len(kept) == 1 and kept[0]["code"] == "older_than_head"
    heal()
    front.gate.push_inbound()                                                # heard again: a second copy
    assert len([i for i in front.desk.db.q("SELECT item FROM outbound") if json.loads(i["item"])["type"] == "answer"]) >= 2
    leaves_once(front, ask_id)
    far_past_any_slot(front)
    assert shown(front, ask_id)["state"] == "sent" and not front.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
