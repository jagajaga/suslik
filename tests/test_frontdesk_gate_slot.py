# SPDX-License-Identifier: AGPL-3.0-only
"""The delivery slot (frontdesk/PROTOCOL.md §12): an answer desk-gate fetched and stored is checked again when its
slot (or release moment) comes, on the chains as they are then, before anyone sees it. Stop all, a revoked asker or
device, a narrowed circle or an approver key revoked since all hold it back. One taken back is un-counted from the
gate's ledger, desk-core gets the refusal notice, and the asker sees what any unanswered ask shows. Invented names,
ids and keys only."""
import json
import threading
import time

import pytest

import chains as CH
import gate as G
import proto as P
from gate_kit import World, Yes, told


class ChainSender(Yes):
    """The senders' check as a stand-in that reads the release chain it is handed, as the real one does: it refuses
    once the circle's newest policy no longer allows availability, or a stop.all on the chain holds (with their
    codes). The gate's own checks never see a policy."""

    def __call__(self, item, state, ledger, now):
        self.calls.append((item, ledger, now))
        policy, stopped = None, False
        for rec in state.records["release"]:
            if rec.op == "policy.set" and rec.body.get("circle") == "ci_friends":
                policy = rec.body
            elif rec.op == "stop.all":
                stopped = True
        if stopped:
            return {"ok": False, "code": "stopped"}
        if policy is not None and "availability" not in (policy.get("intents") or {}):
            return {"ok": False, "code": "policy"}
        return {"ok": True}


def _fetched(w):
    """An approved answer desk-gate has fetched and stored for its slot, not yet seen by anyone."""
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    ask_id = doc["ask"]
    w.gate.push_inbound()
    w.gate.accept_answer(w.answer(ask_id, ask))
    deliver_at = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,))
    return sess, ask_id, ask, deliver_at


def _page(w, sess, ask_id):
    return {a["id"]: a for a in w.gate.asks(sess)}[ask_id]


def _at_slot(w, deliver_at):
    w.clock.t = deliver_at
    w.gate.tick()


def _taken_back(w, sess, ask_id):
    """Nothing went out: no answer, no ledger row, no notice to the asker's devices, and the page shows what it shows
    for an ask no one answered."""
    assert w.gate.store.one("SELECT delivered, answer FROM asks WHERE id=?", (ask_id,)) == (0, None)
    assert w.gate.store.q("SELECT * FROM ledger WHERE ask=?", (ask_id,)) == []
    assert w.gate.store.q("SELECT * FROM pending WHERE ask=?", (ask_id,)) == []
    assert w.push.sent == []
    a = _page(w, sess, ask_id)
    assert a["state"] in ("sent", "waiting") and "answer" not in a      # what it reads at this time, unanswered
    w.gate.push_inbound()
    return told(w.core.got, "refused", ask_id)


def _with_push(w, sess):
    w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                   (sess["cred"], sess["asker"], json.dumps({"endpoint": "https://a.push.example.test/x"}), 0))


def test_an_answer_shows_only_after_its_slot_let_it_go(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    _with_push(w, sess)
    w.clock.t = deliver_at
    assert _page(w, sess, ask_id)["state"] in ("sent", "waiting")   # its time has come, but nothing shows unchecked
    w.gate.tick()
    a = _page(w, sess, ask_id)
    assert a["state"] == "answered" and a["answered_at"] == int(deliver_at * 1000) and len(w.push.sent) == 1
    assert w.gate.store.q("SELECT * FROM pending") == [] and len(w.sender.calls) == 2
    item, ledger, now = w.sender.calls[-1]
    assert now == int(deliver_at * 1000) and [r["ask"] for r in ledger] == []   # the slot's clock, not itself


def test_desk_core_hears_once_that_an_answer_went_and_never_for_one_taken_back(tmp_path):
    """desk-core keeps a decided ask's question and card until the gate confirms delivery ({type: "sent", ask})."""
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    w.gate.push_inbound()
    assert not [i for i in w.core.got if i.get("type") == "sent"]          # stored is not sent
    _at_slot(w, deliver_at)
    w.gate.tick()
    w.gate.push_inbound()
    assert told(w.core.got, "sent") == [{"type": "sent", "ask": ask_id}]
    w2 = World(tmp_path / "b")
    sess2, ask2, _, at2 = _fetched(w2)
    w2.gate.narrow(w2.narrow("stop.all", {"on": True}), forward=False)
    _at_slot(w2, at2)
    w2.gate.push_inbound()
    assert not [i for i in w2.core.got if i.get("type") == "sent"]


def test_a_crash_at_the_slot_takes_back_and_tells_or_does_neither(tmp_path, monkeypatch):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    w.gate.narrow(w.narrow("stop.all", {"on": True}), forward=False)

    class Crash(BaseException):
        pass

    def dies(item, r):
        raise Crash()
    monkeypatch.setattr(w.gate, "notify_refused", dies)
    w.clock.t = deliver_at
    try:
        w.gate.tick()
    except Crash:
        pass
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,))     # rolled back: still to be checked
    monkeypatch.undo()
    w.gate.tick()
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_stop_all"}]


def test_stop_all_after_the_fetch_holds_the_answer_back(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    _with_push(w, sess)
    assert w.gate.narrow(w.narrow("stop.all", {"on": True}), forward=False) == 1     # the app, on the direct path
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_stop_all"}]


def test_stop_all_on_the_chain_after_the_fetch_holds_the_answer_back(tmp_path):
    w = World(tmp_path, sender=ChainSender())
    sess, ask_id, ask, deliver_at = _fetched(w)
    w.owner.commit("release", "stop.all", "stop", {"on": True})
    w.accept_heads()
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "stopped"}]


def test_an_asker_revoked_after_the_fetch_gets_nothing(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana"})
    w.accept_heads()
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_revoked"}]


def test_a_device_revoked_after_the_fetch_gets_nothing(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    assert w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana", "cred_sha256": sess["cred"]},
                                  chain="askers"), forward=False) == 1
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_revoked"}]


def test_a_circle_narrowed_after_the_fetch_holds_the_answer_back(tmp_path):
    w = World(tmp_path, sender=ChainSender())
    sess, ask_id, ask, deliver_at = _fetched(w)
    w.owner.commit("release", "policy.set", "policy:ci_friends", {"circle": "ci_friends", "contours": [],
                                                                   "intents": {}, "trip_lead_days": 3,
                                                                   "quotes_auto": False})
    w.accept_heads()
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "policy"}]


def test_an_approver_key_revoked_after_the_fetch_holds_its_decision_back(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)                # signed by the phone
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(tablet))}",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.owner.commit("approvers", "approver.revoke", "revoke:phone", {"key": P.key_id(P.pub_of(w.owner.phone))},
                   key=tablet)
    w.owner.phone = tablet
    w.accept_heads()
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_key"}]


def test_an_approver_removed_on_the_direct_path_after_the_fetch_holds_its_decision_back(tmp_path):
    """The removal has reached desk-gate alone: no chain shows it yet. The answer the removed phone signed was already
    stored for its slot, and the senders' check, which reads only chains, would still let it go."""
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)                # signed by the phone
    _with_push(w, sess)
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(tablet))}",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.accept_heads()
    phone = P.key_id(P.pub_of(w.owner.phone))
    assert w.gate.narrow(w.narrow("approver.revoke", {"key": phone}, chain="approvers", key=tablet)) == 1
    assert w.gate.view().state.key_valid(phone)                # on the chains the phone is still an approver
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_key"}]


def test_a_senders_refusal_at_the_slot_uncounts_the_answer_and_a_decision_sent_again_leaves(tmp_path):
    sender = Yes()
    w = World(tmp_path, sender=sender)
    sess, ask_id, ask, deliver_at = _fetched(w)
    item = json.loads(w.gate.store.one("SELECT item FROM pending WHERE ask=?", (ask_id,))[0])
    sender.ok = False
    _at_slot(w, deliver_at)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "refused"}]
    sender.ok = True
    w.gate.accept_answer(item)                             # desk-core sends the same signed decision again
    again = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert again >= w.clock.t
    _at_slot(w, again)
    assert _page(w, sess, ask_id)["state"] == "answered"
    assert [r for (r,) in w.gate.store.q("SELECT ask FROM ledger")] == [ask_id]


def test_chains_that_cannot_be_read_at_the_slot_hold_it_and_refuse_nothing(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    import shutil
    shutil.rmtree(f"{w.circles}/marks/desk-gate")
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    # past the hour after the genesis, when marks that are gone read as a restore, not a fresh set-up
    _at_slot(w, deliver_at + CH.FIRST_MARKS_MS / 1000 + 1)
    assert _page(w, sess, ask_id)["state"] == "waiting"
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,))
    w.gate.push_inbound()
    assert not [i for i in w.core.got if i.get("type") == "refused"]
    w.accept_heads()
    w.gate.tick()
    assert _page(w, sess, ask_id)["state"] == "answered"


def test_an_automatic_answer_is_checked_again_at_its_release_moment(tmp_path):
    w = World(tmp_path)
    sw = w.switch()
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    ask_id = doc["ask"]
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    at = w.moment()
    from gate_kit import AutoYes
    w.gate.sender = AutoYes()
    w.gate.accept_auto(w.auto(ask_id, [sw], at))
    assert w.gate.narrow(w.narrow("auto_switch.set", {"circle": "ci_friends", "intent": "availability",
                                                      "on": False}, obj="auto:ci_friends:availability"),
                         forward=False) == 1
    _at_slot(w, at / 1000)
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "gate_auto_off"}]


def test_the_take_back_uncounts_the_answer_from_the_senders_ledger_too(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    # what the senders' check recorded at the fetch (module_sender keeps it in the pending row), and a later answer's
    before = {"released": [], "asks": {}, "receipts": {}}
    after = {"released": [{"person": "pe_dana", "days": 1, "at": 1}], "asks": {ask_id: 1}, "receipts": {"pe_dana": 1}}
    ctx = json.loads(w.gate.store.one("SELECT ctx FROM pending WHERE ask=?", (ask_id,))[0])
    ctx["delta"] = G.ledger_delta(before, after)
    w.gate.store.q("UPDATE pending SET ctx=? WHERE ask=?", (json.dumps(ctx), ask_id))
    now = {**after, "asks": {ask_id: 1, "ak_LATER": 2}}
    w.gate.store.set_kv("sender_ledger", json.dumps(now))
    w.gate.sender.ok = False
    _at_slot(w, deliver_at)
    assert json.loads(w.gate.store.kv("sender_ledger")) == {"released": [], "asks": {"ak_LATER": 2}, "receipts": {}}


def test_no_answer_shows_after_its_ask_closed(tmp_path):
    """An ask closes on the gate's clock unless a verified answer went first (§7.1 step 11). An answer fetched a second
    before the close goes then; one fetched at the close is refused at the fetch (closed); one whose re-check comes
    only after the close (the gate was down) is refused there. The page never goes from closed to answered."""
    w = World(tmp_path)
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    ask_id = doc["ask"]
    close_at = w.gate.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]
    w.clock.t = close_at - 1
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.gate.tick()
    assert _page(w, sess, ask_id)["state"] == "answered"

    w1 = World(tmp_path / "at_close")
    auth1, sess1, _ = w1.register(named=True)
    doc1, ask1 = w1.ask(auth1, sess1)
    w1.clock.t = w1.gate.store.one("SELECT close_at FROM asks WHERE id=?", (doc1["ask"],))[0]
    with pytest.raises(G.Refuse) as e:
        w1.gate.accept_answer(w1.answer(doc1["ask"], ask1))
    assert G.notice_code(e.value) == "gate_closed"
    assert w1.gate.store.one("SELECT delivered FROM asks WHERE id=?", (doc1["ask"],)) == (0,)
    w1.clock.t += 3600
    w1.gate.tick()
    assert _page(w1, sess1, doc1["ask"])["state"] == "closed"

    # an automatic answer fetched before the close whose release moment falls after it is refused at the fetch
    from gate_kit import AutoYes
    w3 = World(tmp_path / "auto")
    sw = w3.switch()
    auth3, sess3, _ = w3.register(named=True)
    doc3, ask3 = w3.ask(auth3, sess3)
    close3 = w3.gate.store.one("SELECT close_at FROM asks WHERE id=?", (doc3["ask"],))[0]
    w3.clock.t = close3 - 30
    w3.gate.sender = AutoYes()
    with pytest.raises(G.Refuse) as e:
        w3.gate.accept_auto(w3.auto(doc3["ask"], [sw], w3.moment(close3)))
    assert G.notice_code(e.value) == "gate_closed"
    assert w3.gate.store.one("SELECT delivered FROM asks WHERE id=?", (doc3["ask"],)) == (0,)

    w2 = World(tmp_path / "late")
    sess2, ask2, _, deliver_at = _fetched(w2)
    close2 = w2.gate.store.one("SELECT close_at FROM asks WHERE id=?", (ask2,))[0]
    assert deliver_at < close2
    _at_slot(w2, close2)                              # the slot's tick comes only at the close
    a = _page(w2, sess2, ask2)
    assert a["state"] == "closed" and "answer" not in a
    w2.gate.push_inbound()
    assert told(w2.core.got, "refused") == [{"type": "refused", "ask": ask2, "code": "gate_closed"}]


def test_an_undo_that_meets_the_slot_waits_for_it_and_one_thing_is_said(tmp_path):
    """The undo arrives while the slot's check runs: the answer goes, or is taken back, and desk-core never hears
    both."""
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    signed = w.narrow("asks.undo", {"ask": ask_id}, obj=f"undo:{ask_id}")
    undo = threading.Thread(target=w.gate.narrow, args=(signed,))

    def during(item, state, ledger, now):
        undo.start()
        undo.join(0.5)                  # held by the slot's lock until this check and its release have ended
        return {"ok": True}
    w.gate.sender = during
    w.clock.t = deliver_at
    w.gate.release_due()
    undo.join(10)
    w.gate.push_inbound()
    said = [i["type"] for i in w.core.got if i.get("type") in ("sent", "undone")]
    assert said == ["sent"] and _page(w, sess, ask_id)["state"] == "answered"


def test_two_clocks_at_one_slot_take_an_answer_back_once(tmp_path):
    """Each slot is checked once even when two ticks meet (a worker and a restart's first tick): one notice."""
    w = World(tmp_path)
    sess, ask_id, ask, deliver_at = _fetched(w)
    inner = w.gate.sender

    def slow(item, state, ledger, now):
        time.sleep(0.2)
        return {"ok": False, "code": "stale"}
    w.gate.sender = slow
    w.clock.t = deliver_at
    ts = [threading.Thread(target=w.gate.release_due) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    w.gate.sender = inner
    assert _taken_back(w, sess, ask_id) == [{"type": "refused", "ask": ask_id, "code": "stale"}]


@pytest.mark.parametrize("before, after, want", [
    ({}, {"released": [{"person": "p", "days": 1, "at": 1}], "asks": {"ak_A": 1}, "receipts": {"p": 1}},
     {"released": [], "asks": {}, "receipts": {}}),
    ({"released": [{"person": "p", "days": 2, "at": 0}], "asks": {"ak_B": 0}, "receipts": {"p": 1}},
     {"released": [{"person": "p", "days": 2, "at": 0}, {"person": "p", "days": 1, "at": 1}],
      "asks": {"ak_B": 0, "ak_A": 1}, "receipts": {"p": 2}},
     {"released": [{"person": "p", "days": 2, "at": 0}], "asks": {"ak_B": 0}, "receipts": {"p": 1}}),
])
def test_one_record_is_taken_out_of_the_senders_ledger_and_nothing_else(before, after, want):
    delta = G.ledger_delta(before, after)
    # later records of other answers stay
    later = json.loads(json.dumps(after))
    later.setdefault("asks", {})["ak_C"] = 2
    later["released"].append({"person": "q", "days": 3, "at": 2})
    got = G.ledger_unapply(later, delta)
    assert got["asks"] == {**want["asks"], "ak_C": 2}
    assert got["released"] == want["released"] + [{"person": "q", "days": 3, "at": 2}]
    assert got["receipts"] == want["receipts"]


def test_a_count_one_record_started_keeps_what_later_records_added():
    """The person's first answer starts `receipts[p]` at 1, a later one raises it to 2: taking back the first leaves 1
    (so the person's next answer is not taken for a first one), and an ask's own key still goes whole."""
    delta = G.ledger_delta({}, {"asks": {"ak_A": 5}, "receipts": {"p": 1}})
    got = G.ledger_unapply({"asks": {"ak_A": 5, "ak_B": 9}, "receipts": {"p": 2}}, delta)
    assert got == {"asks": {"ak_B": 9}, "receipts": {"p": 1}}
