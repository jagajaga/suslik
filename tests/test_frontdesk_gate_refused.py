# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate's refusal notice (frontdesk/PROTOCOL.md §12): an `answer` or `auto` item that does not leave is reported
to desk-core as `{type: "refused", ask, code}` over the inbound queue, so desk-core can send the same signed
decision again with fresh rows or put the card back to the owner. Nothing of it reaches the asker: the page sees the
ask as any ask not yet answered, and a later item for it is checked afresh. An inbound item desk-core can never take
(a 4xx) is dropped, so it holds up nothing behind it. Invented names and ids only."""
import json

import pytest

import gate as G
import proto as P
from gate_kit import World, Yes, told


class Says(Yes):
    """The senders' check saying no with a code, until told otherwise."""

    def __init__(self, code="older_than_head"):
        super().__init__(ok=False)
        self.code = code

    def __call__(self, item, state, ledger, now):
        self.calls.append((item, ledger, now))
        return {"ok": self.ok, "code": None if self.ok else self.code}


def _asked(w):
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    w.gate.push_inbound()
    w.auth = auth
    return sess, doc["ask"], ask


def _notices(w):
    return told(w.core.got, "refused")


def _page(w, sess):
    return [{k: v for k, v in a.items()} for a in w.gate.asks(sess)]


def test_a_refused_answer_tells_desk_core_why_and_a_reissue_is_checked_afresh(tmp_path):
    w = World(tmp_path, sender=Says())
    sess, ask_id, ask = _asked(w)
    before = _page(w, sess)
    item = w.answer(ask_id, ask)
    w.core.items.append(item)
    w.gate.poll_outbound(wait_s=0)
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    assert w.gate.store.q("SELECT * FROM ledger") == []
    assert _page(w, sess) == before                        # the asker sees nothing of the refusal
    w.gate.push_inbound()
    assert _notices(w) == [{"type": "refused", "ask": ask_id, "code": "older_than_head"}]
    # desk-core sends the same signed decision again (fresh rows): the gate checks it as any other and lets it leave
    w.sender.ok = True
    w.core.items.append(item)
    w.gate.poll_outbound(wait_s=0)
    delivered, deliver_at = w.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert delivered == 1 and deliver_at >= w.clock.t
    w.gate.push_inbound()
    assert len(_notices(w)) == 1                           # a delivered item sends no notice


@pytest.mark.parametrize("code, want", [("older_than_head", "older_than_head"), ("flagged", "flagged"),
                                        ("Not A Code!", "refused"), (None, "refused"), ("x" * 41, "refused"),
                                        ("heads.min", "refused"), ("_x", "refused"), ("9x", "refused")])
def test_the_senders_code_reaches_desk_core_only_in_its_fixed_form(tmp_path, code, want):
    w = World(tmp_path, sender=Says(code))
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    assert _notices(w) == [{"type": "refused", "ask": ask_id, "code": want}]


def test_a_senders_check_that_fails_is_reported_as_an_error(tmp_path):
    def boom(item, state, ledger, now):
        raise ValueError("invented")
    w = World(tmp_path, sender=boom)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    assert _notices(w) == [{"type": "refused", "ask": ask_id, "code": "error"}]


def test_the_gates_own_refusals_are_reported_by_the_gate_as_slugs(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask, body_text="Free all week."))     # not the body the owner signed
    w.core.items.append({"type": "auto", "ask": ask_id})                       # no switch, rows or moment
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    got = [i for i in w.core.got if i.get("type") == "refused"]
    assert [n["ask"] for n in got] == [ask_id, ask_id] and all(set(n) == {"type", "ask", "C", "code"} for n in got)
    assert got[0]["C"] == P.item_commitment(w.core.items[0]) and got[1]["C"] is None       # this one names no decision
    assert got[0]["code"] == "gate_body_hash" and all(G.NOTICE_CODE_RE.fullmatch(n["code"]) for n in got)
    assert got[1]["code"].startswith("gate_") and got[1]["code"] != "gate_body_hash"


def test_a_suspended_askers_answer_is_held_by_desk_core_not_voided(tmp_path):
    """Suspended after the owner decided: the gate holds the answer back at its slot and tells desk-core
    asker_suspended, the one code it keeps the signed decision on until the lift (PROTOCOL.md §12)."""
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] + 1
    w.gate.tick()
    w.gate.push_inbound()
    assert _notices(w) == [{"type": "refused", "ask": ask_id, "code": "asker_suspended"}]
    assert G.notice_code(G.Refuse("suspended", by="sender", code="older_than_head")) == "older_than_head"


def test_a_gate_reason_never_reads_as_a_senders_code():
    """desk-core sends the same decision again only on the senders' freshness codes (PROTOCOL.md §12)."""
    assert G.notice_code(G.Refuse("heads.min")) == "gate_heads_min"
    assert G.notice_code(G.Refuse("stale")) == "gate_stale"
    assert G.notice_code(G.Refuse("x" * 60)) == "gate_" + "x" * 35
    assert G.notice_code(G.Refuse("sender refused", by="sender", code="stale")) == "stale"


def test_items_that_are_not_answers_send_no_notice(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items += [{"type": "nonce", "signed": None}, {"type": "mystery", "ask": ask_id},
                     {"type": "answer", "ask": None}, {"type": "answer", "ask": "a" * 65}]
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    assert _notices(w) == []


class PickyCore:
    """desk-core taking asks, refusing notices outright (an older desk-core: 400 bad_type), or down."""

    def __init__(self, core):
        self.core, self.up, self.seen = core, True, []

    def inbound(self, item):
        self.seen.append(item["type"])
        if not self.up:
            return False
        return "refused" if item["type"] == "refused" else self.core.inbound(item)

    def outbound(self, cursor, wait_s):
        return self.core.outbound(cursor, wait_s)


def test_an_item_desk_core_can_never_take_is_dropped_and_holds_up_nothing(tmp_path):
    w = World(tmp_path, sender=Says())
    sess, ask_id, ask = _asked(w)
    w.gate.core = picky = PickyCore(w.core)
    w.core.items.append(w.answer(ask_id, ask))
    w.gate.poll_outbound(wait_s=0)
    w.clock.t += 120                                       # past the per-device rate
    w.ask(w.auth, sess, text="And on Saturday?")
    assert w.gate.push_inbound() == 1                      # the notice dropped, the ask behind it taken
    assert picky.seen == ["refused", "ask"] and w.gate.store.q("SELECT * FROM inbound") == []
    # down: nothing is dropped, everything waits in order
    picky.up = False
    w.core.items.append(w.answer(ask_id, ask))
    w.gate.poll_outbound(wait_s=0)
    assert w.gate.push_inbound() == 0
    assert [k for (k,) in w.gate.store.q("SELECT kind FROM inbound")] == ["refused"]


@pytest.mark.parametrize("status, want", [(200, True), (202, True), (400, "refused"), (404, "refused"),
                                          (408, False), (429, False), (500, False), (503, False), (None, False)])
def test_desk_cores_answer_to_an_inbound_item(status, want, monkeypatch):
    c = G.CoreClient("http://desk-core.example.test:8793", "b" * 43)
    monkeypatch.setattr(c, "_call", lambda *a, **k: None if status is None else (status, json.dumps({}).encode()))
    assert c.inbound({"type": "refused", "ask": "ak_X"}) == want


@pytest.mark.parametrize("when", ["stored", "gone out"])
def test_a_second_copy_of_a_stored_answer_is_no_refusal(tmp_path, when):
    """desk-core queues a decision again whenever it hears a stale refusal, also one it had heard before: the second
    copy stores nothing and says nothing, for the answer still goes. Another decision's answer is refused."""
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    item = w.answer(ask_id, ask)
    w.core.items += [item, {**item, "rows": item["rows"] * 2}]
    if when == "gone out":
        w.gate.accept_answer(item)
        w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] + 1
        w.gate.tick()
    assert w.gate.poll_outbound(wait_s=0) == 2 and w.gate.store.kv("outbound_cursor") == "2"
    w.gate.push_inbound()
    assert _notices(w) == [] and w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 1
    other = w.answer(ask_id, ask)
    w.core.items.append(other)
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    (n,) = [i for i in w.core.got if i.get("type") == "refused"]
    assert n == {"type": "refused", "ask": ask_id, "C": P.commitment(other["decision"]["env"]).hex(),
                 "code": "gate_answered"}


def test_each_notice_names_the_decision_it_is_about(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    first, second = w.answer(ask_id, ask), w.answer(ask_id, ask)
    w.gate.accept_answer(first)
    signed = w.narrow("asks.undo", {"ask": ask_id}, obj=f"undo:{ask_id}")
    w.gate.narrow(signed, forward=False)
    w.core.items.append(second)                                             # signed before the undo: refused
    w.gate.poll_outbound(wait_s=0)
    w.gate.push_inbound()
    c1, c2 = (P.commitment(i["decision"]["env"]).hex() for i in (first, second))
    assert [(i["type"], i["C"]) for i in w.core.got if "C" in i] == [("slot", c1), ("undone", c1), ("refused", c2)]
