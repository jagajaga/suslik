# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate's held and failed asks, and the device's steps on GET /v1/session (frontdesk/PROTOCOL.md §12, desk-gate's
details). desk-core takes an ask only from a device the askers chain names (pending or confirmed): an ask from a device
registered but not named yet is held in desk-gate, never sent to be refused and lost, and goes once the chain names
the device. A held ask that waits too long, and any ask desk-core refuses, has failed, and reads so on the page: never
as sent or waiting. The page learns each step of the device check from one read it repeats. Invented names only."""
import json
import os
import re
import sqlite3

import pytest

import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, Server, World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


class RefusingCore:
    """desk-core refusing every ask outright (a 4xx: replay, assertion, a revoked asker), taking everything else."""

    def __init__(self, core):
        self.core = core

    def inbound(self, item):
        return "refused" if item["type"] == "ask" else self.core.inbound(item)

    def outbound(self, cursor, wait_s):
        return self.core.outbound(cursor, wait_s)


def eli_device(w):
    """Another asker's device, registered and not named yet."""
    return w.register(auth=W.SoftAuthenticator(RP, ORIGIN), token=w.invite("as_eli", "pe_eli"))


def sent_asks(w):
    return [i for i in w.core.got if i["type"] == "ask"]


def page(w, sess, ask_id):
    return {a["id"]: a for a in w.gate.asks(sess)}[ask_id]


def stored(w, ask_id):
    return w.gate.store.one("SELECT unnamed, failed, ask IS NOT NULL, assertion IS NOT NULL FROM asks WHERE id=?",
                            (ask_id,))


def test_an_ask_from_a_device_the_chain_does_not_name_is_held_and_goes_once_it_does(w):
    auth, sess, _ = w.register()
    t0 = w.clock.t
    doc, ask = w.ask(auth, sess)
    assert doc["state"] == "held"
    assert w.gate.store.q("SELECT * FROM inbound WHERE kind='ask'") == []
    w.gate.push_inbound()
    assert sent_asks(w) == [] and page(w, sess, doc["ask"])["state"] == "held"
    w.clock.t = t0 + G.SENT_FOR_S + 1                       # held is held, however long it has been
    w.gate.push_inbound()
    assert sent_asks(w) == [] and page(w, sess, doc["ask"])["state"] == "held"
    w.name(sess)                                            # the owner's app records the device: pending
    w.gate.push_inbound()
    (sent,) = sent_asks(w)
    assert sent["ask_id"] == doc["ask"] and sent["ask"] == ask and sent["asker"] == "as_dana"
    assert sent["received_at"] == int(t0 * 1000)            # its own time, as if sent then
    assert sent["assertion"]["cred"] == sess["cred_id"]
    assert page(w, sess, doc["ask"])["state"] == "waiting" and stored(w, doc["ask"])[:2] == (0, None)
    w.gate.push_inbound()
    assert len(sent_asks(w)) == 1                           # once


def test_held_asks_go_in_the_order_they_were_asked_and_a_named_devices_ask_goes_at_once(w):
    auth, sess, _ = w.register()
    ids = []
    for i in range(3):
        ids.append(w.ask(auth, sess, text=f"Free on day {i}?")[0]["ask"])
        w.clock.t += 1
    w.name(sess)
    doc, _ = w.ask(auth, sess, text="And on Sunday?")
    assert doc["state"] == "sent"
    w.gate.push_inbound()
    assert [i["ask_id"] for i in sent_asks(w)] == ids + [doc["ask"]]


def test_a_confirmed_device_asks_straight_away(w):
    auth, sess, _ = w.register()
    w.name(sess, confirm=True)
    doc, _ = w.ask(auth, sess)
    assert doc["state"] == "sent" and page(w, sess, doc["ask"])["state"] == "sent"
    w.gate.push_inbound()
    assert [i["ask_id"] for i in sent_asks(w)] == [doc["ask"]]


def test_another_askers_record_of_the_key_names_nothing_for_this_one(w):
    auth, sess, _ = w.register()
    w.invite("as_eli", "pe_eli")
    w.owner.commit("askers", "asker.pending", "as_eli", {"asker": "as_eli", "cred_sha256": sess["cred"]})
    assert not G.Gate.named(w.gate.view(), "as_dana", sess["cred"])
    assert G.Gate.named(w.gate.view(), "as_eli", sess["cred"])


def test_a_held_ask_fails_when_its_device_is_not_named_in_time(w):
    auth, sess, _ = w.register()
    t0 = w.clock.t
    doc, _ = w.ask(auth, sess)
    late = t0 + 7 * 86400 - G.HELD_LATE_S
    w.clock.t = late - 1
    w.gate.push_inbound()
    assert page(w, sess, doc["ask"])["state"] == "held" and stored(w, doc["ask"]) == (1, None, 1, 1)
    w.clock.t = late
    # the page reads it as failed at once, before the queue's round has marked it
    item = page(w, sess, doc["ask"])
    assert (item["state"], item["why"]) == ("failed", "not_checked")
    w.gate.push_inbound()
    assert stored(w, doc["ask"]) == (0, "not_checked", 0, 0)   # its text gone with it
    w.name(sess)                                            # named too late: it stays failed and never goes
    w.gate.push_inbound()
    assert sent_asks(w) == []
    for t in (late + 1, t0 + 7 * 86400 + G.SLOT_S + 1):     # never "closed", as if the owner had seen it
        w.clock.t = t
        assert page(w, sess, doc["ask"])["state"] == "failed"


def test_a_device_named_too_late_does_not_send_what_it_held(w):
    """Named in the same moment its held ask ran out of time, before any round of the queue marked it: it fails."""
    auth, sess, _ = w.register()
    t0 = w.clock.t
    doc, _ = w.ask(auth, sess)
    w.clock.t = t0 + 7 * 86400 - G.HELD_LATE_S
    w.name(sess)
    w.gate.push_inbound()
    assert sent_asks(w) == [] and stored(w, doc["ask"])[:2] == (0, "not_checked")


def test_a_held_ask_goes_before_desk_core_would_find_its_assertion_too_old(w):
    """desk-core refuses an assertion older than ask_ttl (frontdesk/assertion.py): a held ask goes before that, or
    fails, so none is sent only to be refused."""
    auth, sess, _ = w.register()
    t0 = w.clock.t
    doc, _ = w.ask(auth, sess)
    w.clock.t = t0 + 7 * 86400 - G.HELD_LATE_S - 1
    w.name(sess)
    w.gate.push_inbound()
    (sent,) = sent_asks(w)
    # its assertion's age as desk-core reads it on arrival: under ask_ttl by more than HELD_LATE_S, ten minutes or more
    # for the queue to reach desk-core
    assert int(w.clock.t * 1000) - sent["assertion"]["ts"] < (7 * 86400 - G.HELD_LATE_S) * 1000
    assert G.HELD_LATE_S >= 600


def test_a_held_ask_of_a_device_cut_off_since_does_not_go(w):
    auth, sess, _ = w.register()
    doc, _ = w.ask(auth, sess)
    w.name(sess)
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"]})
    w.gate.push_inbound()
    assert sent_asks(w) == [] and stored(w, doc["ask"])[0] == 1


def test_an_ask_desk_core_refuses_has_failed_and_never_reads_as_waiting(w):
    auth, sess, _ = w.register()
    w.name(sess)
    t0 = w.clock.t
    doc, _ = w.ask(auth, sess)
    w.gate.core = RefusingCore(w.core)
    w.gate.push_inbound()
    assert w.gate.store.q("SELECT * FROM inbound") == []
    assert stored(w, doc["ask"]) == (0, "refused", 0, 0)
    for t in (t0, t0 + G.SENT_FOR_S + 1, t0 + 7 * 86400 + G.SLOT_S + 1):
        w.clock.t = t
        item = page(w, sess, doc["ask"])
        assert (item["state"], item["why"]) == ("failed", "refused"), t - t0
    # and its row goes when a closed one's would
    w.clock.t = t0 + 7 * 86400 + G.SLOT_S + G.VISIBLE_S + 1
    w.gate.tick()
    assert w.gate.store.one("SELECT 1 FROM asks WHERE id=?", (doc["ask"],)) is None


def test_a_refused_ask_marks_only_itself(w):
    auth, sess, _ = w.register()
    w.name(sess)
    first = w.ask(auth, sess)[0]["ask"]
    w.gate.core = RefusingCore(w.core)
    w.gate.push_inbound()
    w.gate.core = w.core
    second = w.ask(auth, sess, text="And on Saturday?")[0]["ask"]
    w.gate.push_inbound()
    assert page(w, sess, first)["state"] == "failed" and page(w, sess, second)["state"] == "sent"
    assert [i["ask_id"] for i in sent_asks(w)] == [second]


def test_desk_core_down_is_no_refusal(w):
    auth, sess, _ = w.register()
    w.name(sess)
    w.core.up = False
    doc, _ = w.ask(auth, sess)
    w.gate.push_inbound()
    assert page(w, sess, doc["ask"])["state"] == "sent" and stored(w, doc["ask"])[:2] == (0, None)


def test_one_asker_may_hold_only_so_many(w, monkeypatch):
    monkeypatch.setattr(G, "HELD_PER_ASKER", 2)
    auth, sess, _ = w.register()
    for i in range(2):
        w.ask(auth, sess, text=f"Free on day {i}?")
    with pytest.raises(G.Refuse) as e:
        w.ask(auth, sess, text="One more?")
    assert e.value.why == "busy"
    # another asker's device, named, is not held up by hers
    eli, eli_sess, _ = eli_device(w)
    w.name(eli_sess)
    assert w.ask(eli, eli_sess)[0]["state"] == "sent"
    # once hers go, she may ask again
    w.name(sess)
    w.gate.push_inbound()
    assert w.ask(auth, sess, text="One more?")[0]["state"] == "sent"


def test_held_asks_count_toward_the_queues_cap(w, monkeypatch):
    monkeypatch.setattr(G, "QUEUE_CAP", 2)
    auth, sess, _ = w.register()
    w.ask(auth, sess, text="Free on day 1?")
    eli, eli_sess, _ = eli_device(w)
    w.name(eli_sess)
    w.core.up = False
    w.ask(eli, eli_sess)
    with pytest.raises(G.Refuse) as e:
        w.ask(eli, eli_sess, text="And on Saturday?")
    assert e.value.why == "busy"


def test_a_store_from_before_held_asks_reads_as_before(tmp_path):
    """Its asks went into the queue as they came: none is held, none known to have failed."""
    w = World(tmp_path)
    path = os.path.join(w.gate.cfg.queue_dir, "gate.db")
    auth, sess, _ = w.register()
    w.name(sess)
    ask_id = w.ask(auth, sess)[0]["ask"]
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE asks DROP COLUMN failed")
    db.execute("ALTER TABLE asks DROP COLUMN unnamed")
    db.commit()
    db.close()
    w.gate.store = G.Store(path)
    assert stored(w, ask_id)[:2] == (0, None) and page(w, sess, ask_id)["state"] == "sent"


def test_the_session_tells_each_step_of_the_device_check_without_a_new_sign_in(w):
    """The page repeats GET /v1/session while the device is unconfirmed: from it alone, on the same cookie, it learns
    that the owner started the check, that its code is there, and that the owner confirmed the device."""
    srv = Server(w.gate)
    try:
        auth, sess, cookie = w.register()

        def session():
            st, _, doc = srv.call("GET", "/v1/session", cookie=cookie)
            assert st == 200, doc
            assert doc["asker"] == "as_dana" and doc["cred"] == sess["cred"], doc
            docs.append(doc)
            return doc["device"], doc["nonce"], doc["nonce_id"]
        docs = []
        assert session() == ("registered", False, None)
        body = {"asker": "as_dana", "cred_sha256": sess["cred"]}
        w.owner.commit("askers", "asker.pending", "as_dana", body)
        assert session() == ("pending", False, None)
        nonces = [P.b64u(os.urandom(8)) for _ in range(2)]
        w.owner.commit("askers", "asker.nonce", "as_dana", {**body, "nonce": nonces[0], "ts": 1})
        device, there, first = session()
        assert (device, there) == ("pending", True) and re.fullmatch(r"[0-9a-f]{16}", first), first
        assert session()[2] == first                         # the same nonce read again: the same id
        # "Send a new number": a new nonce for the same device has a new id, so an open page shows the new code
        w.owner.commit("askers", "asker.nonce", "as_dana", {**body, "nonce": nonces[1], "ts": 2})
        device, there, second = session()
        assert (device, there) == ("pending", True) and re.fullmatch(r"[0-9a-f]{16}", second) and second != first
        w.owner.commit("askers", "asker.confirm", "as_dana", body)
        assert session() == ("confirmed", False, None)       # GET /v1/nonce is null once confirmed
        # the session names the nonce, and never carries it or the code made from it
        pub = w.gate.store.one("SELECT pub FROM creds WHERE cred=?", (sess["cred"],))[0]
        secret = [*nonces, *(P.confirmation_code(pub, "as_dana", n) for n in nonces)]
        assert not [x for x in secret for d in docs if x in json.dumps(d)], docs
    finally:
        srv.close()


def test_a_relayed_code_shows_on_the_session_before_the_chain_has_it(w):
    srv = Server(w.gate)
    try:
        auth, sess, cookie = w.register()
        w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": sess["cred"],
                                                    "nonce": P.b64u(os.urandom(8)), "ts": 1}, chain="askers"))
        st, _, doc = srv.call("GET", "/v1/session", cookie=cookie)
        assert st == 200 and doc["nonce"] is True and re.fullmatch(r"[0-9a-f]{16}", doc["nonce_id"]), doc
    finally:
        srv.close()


# ── desk-core hears how many a device holds (the owner's "asked 1 question"), the count alone ──

def held_told(w):
    """The `held` items queued for desk-core, oldest first, as (asker, cred, n)."""
    items = [json.loads(x) for (x,) in w.gate.store.q("SELECT item FROM inbound WHERE kind='held' ORDER BY seq")]
    return [(i["asker"], i["cred_sha256"], i["n"]) for i in items]


def test_each_held_ask_tells_desk_core_how_many_that_device_holds_and_nothing_else(w):
    auth, sess, _ = w.register()
    eli, eli_sess, _ = eli_device(w)
    w.ask(auth, sess)
    w.ask(auth, sess, text="And on Saturday?")
    w.ask(eli, eli_sess)
    # her second phone, through a new link of hers: its own count, never the other phone's
    second, second_sess, _ = w.register(auth=W.SoftAuthenticator(RP, ORIGIN), token=w.invite("as_dana", "pe_dana"))
    w.ask(second, second_sess)
    assert held_told(w) == [("as_dana", sess["cred"], 1), ("as_dana", sess["cred"], 2),
                            ("as_eli", eli_sess["cred"], 1), ("as_dana", second_sess["cred"], 1)]
    for (x,) in w.gate.store.q("SELECT item FROM inbound WHERE kind='held'"):
        assert set(json.loads(x)) == {"type", "asker", "cred_sha256", "n"}    # no text, id or time
    w.name(eli_sess)
    w.ask(eli, eli_sess, text="Sunday?")
    assert held_told(w)[4:] == [("as_eli", eli_sess["cred"], 0)]              # named: what it held went, once
    w.ask(eli, eli_sess, text="Monday?")                       # sent at once: the count is not told again
    assert len(held_told(w)) == 5


def test_the_count_goes_to_zero_after_the_asks_it_sent_once_the_device_is_named(w):
    auth, sess, _ = w.register()
    for i in range(2):
        w.ask(auth, sess, text=f"Free on day {i}?")
    w.gate.push_inbound()
    assert [(i["type"], i.get("n")) for i in w.core.got if i["type"] in ("ask", "held")] == [("held", 1), ("held", 2)]
    w.name(sess)
    w.gate.push_inbound()
    told = [(i["type"], i.get("n")) for i in w.core.got if i["type"] in ("ask", "held")]
    assert told == [("held", 1), ("held", 2), ("ask", None), ("ask", None), ("held", 0)]     # the count after the asks
    w.gate.push_inbound()
    assert len([i for i in w.core.got if i["type"] == "held"]) == 3                       # once


def test_a_held_ask_that_fails_lowers_the_count(w):
    auth, sess, _ = w.register()
    t0 = w.clock.t
    w.ask(auth, sess)
    w.clock.t = t0 + 3600
    w.ask(auth, sess, text="And on Saturday?")
    w.clock.t = t0 + 7 * 86400 - G.HELD_LATE_S                  # the first one's time is up, the second's is not
    w.gate.push_inbound()
    assert held_told(w) == [] and [i["n"] for i in w.core.got if i["type"] == "held"] == [1, 2, 1]
    w.clock.t = t0 + 3600 + 7 * 86400 - G.HELD_LATE_S
    w.gate.push_inbound()
    assert [i["n"] for i in w.core.got if i["type"] == "held"] == [1, 2, 1, 0]


def test_a_count_desk_core_takes_is_the_shape_its_check_takes(w):
    """The held item, as it goes over the wire, goes through desk-core's own check (PROTOCOL.md §12): 400 bad_held for
    anything else."""
    auth, sess, _ = w.register()
    w.ask(auth, sess)
    w.gate.push_inbound()
    sent = [i for i in w.core.got if i["type"] == "held"][-1]
    assert sent == {"type": "held", "asker": "as_dana", "cred_sha256": sess["cred"], "n": 1}
    try:
        import core_desk
    except ImportError:
        return                                         # the mutants' copy of frontdesk/ holds desk-gate's files alone

    class NoDevices:
        def one(self, *a):
            return None
    assert core_desk.Desk._held(type("D", (), {"db": NoDevices()})(), sent) == {"ok": True}
