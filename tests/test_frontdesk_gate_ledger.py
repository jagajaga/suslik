# SPDX-License-Identifier: AGPL-3.0-only
"""The senders' ledger in desk-gate (frontdesk/gate.py `module_sender`, `_take_back`): an answer that never leaves is
un-counted, whatever took it back (its slot's re-check refusing it, or the owner's undo before its slot), and an
un-count racing a fetch is never lost (review of #131, item 12). Both would over-count, so later answers that should
pass are refused as over budget.

The senders' module is a stand-in here, counting asks and released days the way frontdesk/sender.py's `Ledger` does
(a list it appends to, a count it raises), so what is checked is the gate's own bookkeeping around it."""
import json
import threading
import types

import pytest

import gate as G
from gate_kit import World


class Ledger:
    def __init__(self, asks=None, days=None):
        self.asks, self.days = asks or [], days or {}

    @classmethod
    def from_json(cls, s):
        d = json.loads(s)
        return cls(d["asks"], d["days"])

    def to_json(self):
        return json.dumps({"asks": self.asks, "days": self.days}, sort_keys=True)

    def record(self, out, now):
        self.asks.append(out.ask)
        self.days["pe_dana"] = self.days.get("pe_dana", 0) + 2


class Senders:
    """frontdesk/sender.py's surface as module_sender uses it; `during` runs inside the check, mid fetch."""

    def __init__(self):
        self.during = None
        self.SenderState = lambda **kw: types.SimpleNamespace(**kw)
        self.release_state = lambda st: None
        self.Ledger = Ledger

    def check_outbound(self, item, state, ledger, now):
        if self.during:
            self.during()
        return types.SimpleNamespace(ok=True, ask=item["ask"], body=None, auto=None, code=None)


@pytest.fixture
def w(tmp_path, monkeypatch):
    senders = Senders()
    monkeypatch.setattr(G, "SENDER", senders)
    w = World(tmp_path)
    w.gate.sender = w.gate.module_sender
    w.senders = senders
    return w


def counted(w):
    return json.loads(w.gate.store.kv("sender_ledger") or '{"asks": [], "days": {}}')


def fetched(w, text="Are you free on Friday?"):
    auth, sess, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    doc, ask = w.ask(auth, sess, text=text)
    w.gate.accept_answer(w.answer(doc["ask"], ask))
    return doc["ask"]


def test_an_undo_before_the_slot_un_counts_the_answer(w):
    first, second = fetched(w), fetched(w, "And on Saturday?")
    assert counted(w) == {"asks": [first, second], "days": {"pe_dana": 4}}
    w.gate.narrow(w.narrow("asks.undo", {"ask": first}))
    assert counted(w) == {"asks": [second], "days": {"pe_dana": 2}}
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (first,)) == (0,)
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (first,)) is None


def test_a_take_back_racing_a_fetch_is_never_lost(w):
    """The fetch reads the ledger, the senders check, and the fetch writes it back: a take-back in between (the slot's
    re-check, on the gate's clock thread) must not be overwritten by the fetch's stale copy."""
    first = fetched(w)
    ctx = json.loads(w.gate.store.one("SELECT ctx FROM pending WHERE ask=?", (first,))[0])
    gone = threading.Event()

    def take_back():
        w.gate._take_back(first, ctx)
        gone.set()
    t = threading.Thread(target=take_back)

    def during():
        w.senders.during = None
        t.start()
        gone.wait(0.5)                  # with the ledger held across the fetch, the take-back waits for it to end
    w.senders.during = during
    second = fetched(w, "And on Saturday?")
    t.join(10)
    assert gone.is_set()
    assert counted(w) == {"asks": [second], "days": {"pe_dana": 2}}


def test_an_answer_the_gate_refuses_after_the_senders_passed_it_is_not_counted(w):
    """The senders' check passes and records it, then the gate's own last check (here: the body the owner signed is not
    the text sent) refuses it: it never leaves, so it counts for nothing, and desk-core hears why."""
    kept = fetched(w)
    auth, sess, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    doc, ask = w.ask(auth, sess, text="And on Saturday?")
    item = w.answer(doc["ask"], ask, body_text="Free all week, come over.")
    w.core.items.append(item)
    w.gate.poll_outbound(0)
    assert counted(w) == {"asks": [kept], "days": {"pe_dana": 2}}
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (doc["ask"],)) == (0,)
    w.gate.push_inbound()
    assert [i["code"] for i in w.core.got if i.get("type") == "refused"] == ["gate_body_hash"]


def test_the_module_sender_gets_the_asking_device_and_the_gates_own_chains(w):
    """The senders' freshness check compares only the chains this reader verified (it never mounts `changes`), and is
    handed the ask as the gate received it, with the device it came from (frontdesk/sender.py SenderState)."""
    got = {}
    made = w.senders.SenderState
    w.senders.SenderState = lambda **kw: got.update(kw) or made(**kw)
    auth, sess, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    doc, ask = w.ask(auth, sess)
    w.gate.accept_answer(w.answer(doc["ask"], ask, kind="owner"))
    assert got["asks"][doc["ask"]]["cred"] == sess["cred"] and got["channel"] == "link"
    assert got["chains"] == G.GATE_CHAINS


def test_an_ask_that_closes_while_its_answer_is_checked_stores_nothing(w):
    """The ask was still open when the answer came, and its close falls before the answer is stored: it is refused as
    closed and counts for nothing, so the page that showed "closed" never turns to "answered" (§7.1 step 11)."""
    auth, sess, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    doc, ask = w.ask(auth, sess)
    close_at = w.gate.store.one("SELECT close_at FROM asks WHERE id=?", (doc["ask"],))[0]
    w.clock.t = close_at - 1
    found_open = w.gate._open_ask

    def then_closes(item):
        out = found_open(item)
        w.clock.t = close_at
        return out

    w.gate._open_ask = then_closes
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(doc["ask"], ask, kind="owner"))
    assert G.notice_code(e.value) == "gate_closed"
    assert w.gate.store.one("SELECT delivered, answer FROM asks WHERE id=?", (doc["ask"],)) == (0, None)
    assert w.gate.store.q("SELECT * FROM ledger WHERE ask=?", (doc["ask"],)) == []
