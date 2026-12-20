# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate's side of phase 3's automatic answers (frontdesk/gate.py `accept_auto`; docs/CIRCLES.md §7.2, §19
phase 3): the owner's switches as the gate verified them, the senders' `check_auto`, delivery only at a digest's
release moment and never at a slot, and the envelope the asker page verifies. Invented owner, asker and keys only."""
import json
import random

import pytest

import gate as G
import proto as P
from gate_kit import AutoYes, World, Yes


@pytest.fixture
def w(tmp_path):
    return World(tmp_path, sender=AutoYes())


def _asked(w, wait_s=G.MIN_AFTER_ASK_S + 60):
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    w.clock.t += wait_s
    return sess, doc["ask"], ask


def _state(w, sess, ask_id):
    return {a["id"]: a for a in w.gate.asks(sess)}[ask_id]


def test_an_automatic_answer_leaves_at_its_release_moment_exactly_with_its_envelope(w):
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    at = w.moment()
    item = w.auto(ask_id, [sw], at)
    for part in (item["parse"], item["flag"], *item["rows"]):
        part["note"] = "Ask Dana first."                 # beside a signed part: never relayed to the page
    w.gate.accept_auto(item)
    deliver_at = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert deliver_at == at / 1000                     # the moment itself: no slot, no random offset
    assert _state(w, sess, ask_id)["state"] in ("sent", "waiting")
    w.clock.t = at / 1000
    w.gate.tick()                                      # the release moment's re-check
    a = _state(w, sess, ask_id)
    assert a["state"] == "answered" and a["answered_at"] == at
    ans = a["answer"]
    assert set(ans) == {"auto", "ask_sha256", "body", "switches", "parse", "flag", "rows", "bind", "cosig"}
    assert ans["bind"] == item["bind"] and ans["cosig"] == item["cosig"]   # relayed unchanged: the gate signs none
    assert ans["auto"] is True and ans["body"] == {"text": "Free on Friday."} and ans["ask_sha256"] == P.ask_sha256(ask)
    # the switch as a page form the page checks against the approver chain itself
    (pf,) = ans["switches"]
    assert pf["leaf"]["op"] == "auto_switch.set" and pf["leaf"]["body"]["on"] is True
    assert P.verify_page_leaf(pf["C"], pf["heads_approvers"], pf["op"], pf["leaf"], pf["index"], pf["path"],
                              pf["sig"], P.pub_of(w.owner.phone))
    # component-signed parts travel as {obj, sig, by} and nothing more; the manifest stays with the gate
    assert all(set(x) == {"obj", "sig", "by"} for x in [ans["parse"], ans["flag"], *ans["rows"]])
    (receipt,) = w.gate.store.q("SELECT receipt FROM ledger")
    assert json.loads(receipt[0])["obj"]["released_days"] == 1
    assert w.gate.store.one("SELECT ask FROM asks WHERE id=?", (ask_id,))[0] is None
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], at))
    assert e.value.why == "answered"


def test_suslik_s_written_answer_reaches_the_page_as_text_without_a_row(w):
    """The rows a draft was written from stay with the gate (the senders check them): the page gets the text, the
    draft that says Suslik wrote it for this ask, and the bindings, as of an answer the owner signs himself."""
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    at = w.moment()
    item = w.auto(ask_id, [sw], at, draft={}, ask_sha256=P.ask_sha256(ask))
    quote = "I swim at the Northside pool every Sunday at seven."
    item["rows"].append({"obj": {"v": 1, "k": "quote", "id": "q:pe_dana:st_1", "person": "pe_dana", "text": quote},
                         "sig": "s" * 86, "by": "desk-export"})
    w.gate.accept_auto(item)
    w.clock.t = at / 1000
    w.gate.tick()
    a = _state(w, sess, ask_id)
    assert a["state"] == "answered", a
    ans = a["answer"]
    assert ans["rows"] == [] and ans["draft"] == item["draft"] and ans["body"] == {"text": "Free on Friday."}
    assert quote not in json.dumps(a) and "2031-01-10" not in json.dumps(ans["rows"])


def test_automatic_answers_of_one_digest_all_leave_at_the_same_moment(w):
    sw = w.switch()
    auth, sess, _ = w.register()
    ids = [w.ask(auth, sess, text=f"Are you free on day {i}?")[0]["ask"] for i in range(5)]
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    at = w.moment()
    for ask_id in ids:
        w.gate.accept_auto(w.auto(ask_id, [sw], at))
    assert {r[0] for r in w.gate.store.q("SELECT deliver_at FROM asks")} == {at / 1000}


@pytest.mark.parametrize("why", ["off in the chain", "the off record itself", "on, but not exactly true",
                                 "off on the direct path", "unknown",
                                 "not a switch", "an older switch", "two circles", "none", "not a list"])
def test_without_the_owners_switch_on_nothing_leaves(w, why):
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    switches = [sw]
    if why == "off in the chain":
        w.switch(on=False)
    elif why == "the off record itself":
        switches = [w.switch(on=False)]
    elif why == "on, but not exactly true":
        switches = [w.switch(on="yes")]
    elif why == "off on the direct path":
        assert w.gate.narrow(w.narrow("auto_switch.set", {"circle": "ci_friends", "intent": "availability",
                                                          "on": False})) == 1
    elif why == "unknown":
        switches = ["ab" * 32]
    elif why == "not a switch":
        w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        switches = [w.owner.state().records["release"][-1].hash]
    elif why == "an older switch":
        w.switch()                                          # the item names the first one, no longer the newest
    elif why == "two circles":
        switches = [sw, w.switch(circle="ci_work")]
    elif why == "none":
        switches = []
    w.gate._view.sig = ()
    item = w.auto(ask_id, switches, w.moment())
    if why == "not a list":
        item["switches"] = sw
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(item)
    assert e.value.why == "auto_off"
    assert w.sender.calls == [] and w.gate.store.q("SELECT * FROM ledger") == []


def test_the_owners_switch_on_the_direct_path_is_sticky_until_lifted(w):
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    off = w.narrow("auto_switch.set", {"circle": "ci_friends", "intent": "availability", "on": False})
    w.gate.narrow(off)
    with pytest.raises(G.Refuse):
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    w.owner.commit("release", "lift.stop", "stop", {"stop": P.leaf_hash(off["leaves"][0]["leaf"]).hex()})
    w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))


@pytest.mark.parametrize("why", ["a slot, not a whole minute", "far ahead", "long past", "too soon after the ask",
                                 "missing", "a bool", "a string"])
def test_only_a_release_moment_within_the_gates_bounds(w, why):
    sw = w.switch()
    sess, ask_id, ask = _asked(w, wait_s=0 if why == "too soon after the ask" else G.MIN_AFTER_ASK_S + 60)
    at = w.moment()
    at = {"a slot, not a whole minute": at + 17_345, "far ahead": at + (G.RELEASE_AHEAD_S + 60) * 1000,
          "long past": at - (G.RELEASE_LATE_S + 120) * 1000, "missing": None, "a bool": True,
          "a string": str(at)}.get(why, at)
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], at))
    assert e.value.why in ("not a release moment", "too soon after the ask")
    assert w.sender.calls == []


def test_a_moment_a_little_late_or_early_is_taken_as_it_is(w):
    sw = w.switch()
    auth, sess, _ = w.register()
    a1, a2 = (w.ask(auth, sess, text=t)[0]["ask"] for t in ("Free on Monday?", "Free on Tuesday?"))
    w.clock.t += G.MIN_AFTER_ASK_S + 600
    late, early = w.moment() - 4 * 60_000, w.moment() + 4 * 60_000
    w.gate.accept_auto(w.auto(a1, [sw], late))
    w.gate.accept_auto(w.auto(a2, [sw], early))
    got = dict(w.gate.store.q("SELECT id, deliver_at FROM asks"))
    assert got == {a1: late / 1000, a2: early / 1000}


def test_a_faulty_desk_core_cannot_make_per_ask_moments(w):
    """At most MAX_MOMENTS_PER_DAY distinct moments in any 24 hours; a moment already taken is taken again."""
    sw = w.switch()
    auth, sess, _ = w.register()
    ids = [w.ask(auth, sess, text=f"Free on day {i}?")[0]["ask"] for i in range(G.MAX_MOMENTS_PER_DAY + 2)]
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    for ask_id in ids[:G.MAX_MOMENTS_PER_DAY]:
        w.clock.t += 3600
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ids[-2], [sw], w.moment(w.clock.t + 120)))
    assert e.value.why == "too many release moments"
    w.gate.accept_auto(w.auto(ids[-2], [sw], w.moment()))     # the newest moment, again
    # a day on, the window has room again
    w.clock.t += 86400 + 60
    for a in ids[-1:]:
        w.gate.store.q("UPDATE asks SET close_at=? WHERE id=?", (w.clock.t + 3600, a))
        w.gate.accept_auto(w.auto(a, [sw], w.moment()))


@pytest.mark.parametrize("res", [{"ok": False}, {"ok": True, "auto": False, "body": "Free."},
                                 {"ok": True, "body": "Free."}, {"ok": True, "auto": True, "body": ""},
                                 {"ok": True, "auto": True}, "yes"])
def test_only_the_senders_explicit_yes_to_an_automatic_answer_lets_it_out(tmp_path, res):
    w = World(tmp_path, sender=lambda item, st, ledger, now: res)
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse):
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0


def test_without_the_senders_module_nothing_automatic_leaves(tmp_path):
    w = World(tmp_path)
    w.gate.sender = None
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert e.value.why == "no sender check"


def test_a_signed_decision_the_sender_calls_automatic_is_refused(tmp_path):
    w = World(tmp_path, sender=AutoYes(body="Mostly free on Friday."))
    auth, sess, _ = w.register()
    doc, ask = w.ask(auth, sess)
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(doc["ask"], ask))


@pytest.mark.parametrize("why", ["stop.all", "undone", "revoked"])
def test_the_direct_narrowing_path_stops_automatic_answers_too(w, why):
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow(*{"stop.all": ("stop.all", {"on": True}), "undone": ("asks.undo", {"ask": ask_id}),
                             "revoked": ("asker.revoke", {"asker": "as_dana"})}[why], chain="release"
                           if why != "revoked" else "askers"))
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert e.value.why == why


def test_minimum_heads_hold_for_automatic_answers(w):
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    item = w.auto(ask_id, [sw], w.moment())                    # its slices name today's heads
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    st = w.owner.state()
    w.gate.narrow(w.narrow("heads.min", {"heads": {"release": st.heads["release"]}}))
    w.gate._view.sig = ()
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(item)
    assert e.value.why == "heads.min"


def test_the_module_sender_gets_the_asking_device_and_the_gates_own_chains(tmp_path, monkeypatch):
    """check_auto needs the device the ask came from, to answer only a confirmed one, and the senders' freshness checks
    the chains this reader verified (frontdesk/sender.py)."""
    got = {}

    class Stub:
        class SenderState:
            def __init__(self, **kw):
                got.update(kw)

        class Ledger:
            def record(self, out, now):
                pass

        @staticmethod
        def release_state(st):
            return st

        @staticmethod
        def check_outbound(item, state, ledger, now):
            return {"ok": False}

    monkeypatch.setattr(G, "SENDER", Stub)
    w = World(tmp_path)
    w.gate.sender = w.gate.module_sender
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse):
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert got["asks"][ask_id]["cred"] == sess["cred"] and got["channel"] == "link"
    assert got["chains"] == G.GATE_CHAINS                   # never `changes`, which the gate does not mount


def test_a_refused_automatic_answer_looks_like_every_no(tmp_path):
    """The switch off: the page sees exactly what it sees for a "no" (nothing leaves) or an ask the owner never
    decides, on the gate's clock alone (W4)."""
    seqs = {}
    for case in ("switch off", "no", "never decided"):
        w = World(tmp_path / case.replace(" ", "_"), sender=AutoYes())
        w.gate.rand = random.Random(7)              # one close offset for all three: only the outcome differs
        sw = w.switch()
        auth, sess, _ = w.register()
        t0 = w.clock.t
        doc, ask = w.ask(auth, sess)
        ask_id = doc["ask"]
        w.clock.t = t0 + G.MIN_AFTER_ASK_S + 60
        if case == "switch off":
            w.switch(on=False)
            w.gate._view.sig = ()
            with pytest.raises(G.Refuse):
                w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
        elif case == "no":
            w.gate.handle_outbound({"type": "close", "ask": ask_id})
        close_at = w.gate.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]
        seq = []
        for dt in (1, 60, 119, 121, 600, 3600, 86400, 3 * 86400, close_at - t0 - 1, close_at - t0 + 1):
            w.clock.t = t0 + dt
            a = _state(w, sess, ask_id)
            seq.append((dt if dt < close_at - t0 - 1 else "close", a["state"], "answer" in a))
        seqs[case] = (seq, close_at - t0)
    assert seqs["switch off"] == seqs["no"] == seqs["never decided"]


def test_yes_is_not_an_automatic_answer(tmp_path):
    """The default stand-in says only "ok": an automatic answer needs the sender's own word that it checked one."""
    w = World(tmp_path, sender=Yes())
    sw = w.switch()
    sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert e.value.why == "sender did not check an automatic answer"
