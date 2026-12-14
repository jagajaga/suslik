# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's outbound queue is acknowledged by the cursor (frontdesk/PROTOCOL.md §12): asking for what follows `N`
tells desk-core every item up to `N` was taken, and it deletes them. So desk-gate moves its cursor past an answer only
in the transaction that stored it for its slot, or queued its refusal notice. A crash before that commit fetches the
item again on restart; a crash after it never does (no second store, no stray notice that would void the decision).
Invented names and ids only."""
import json
import sqlite3

import gate as G
from gate_kit import World, Yes


class Crash(BaseException):
    """The process dying where it stands: nothing after it runs, nothing catches it."""


def _asked(w):
    auth, sess, _ = w.register()
    doc, ask = w.ask(auth, sess)
    w.gate.push_inbound()
    return sess, doc["ask"], ask


def _restart(w):
    """A new desk-gate on the same disk, as after a crash."""
    w.gate = G.Gate(w.gate.cfg, clock=w.clock, sender=w.sender, core=w.core, push=w.push)
    return w.gate


def _stored_once(w, ask_id):
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 1
    assert [a for (a,) in w.gate.store.q("SELECT ask FROM ledger")] == [ask_id]
    assert [a for (a,) in w.gate.store.q("SELECT ask FROM pending")] == [ask_id]
    w.gate.push_inbound()
    assert [i for i in w.core.got if i.get("type") == "refused"] == []


def test_a_crash_after_the_fetch_and_before_the_store_fetches_the_answer_again(tmp_path, monkeypatch):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))

    def dies(item):
        raise Crash()
    monkeypatch.setattr(w.gate, "accept_answer", dies)
    try:
        w.gate.poll_outbound(wait_s=0)
    except Crash:
        pass
    assert w.gate.store.kv("outbound_cursor", "") == ""     # nothing acknowledged
    _restart(w).poll_outbound(wait_s=0)
    _stored_once(w, ask_id)
    assert w.gate.store.kv("outbound_cursor") == "1"


def test_a_crash_halfway_through_the_store_leaves_nothing_and_fetches_it_again(tmp_path):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    store, real = w.gate.store, w.gate.store.q

    def q(sql, args=()):
        if sql.startswith("INSERT INTO ledger"):
            raise Crash()
        return real(sql, args)
    store.q = q
    try:
        w.gate.poll_outbound(wait_s=0)
    except Crash:
        pass
    store.q = real
    assert store.one("SELECT delivered, answer FROM asks WHERE id=?", (ask_id,)) == (0, None)
    assert store.q("SELECT * FROM pending") == [] and store.kv("outbound_cursor", "") == ""
    _restart(w).poll_outbound(wait_s=0)
    _stored_once(w, ask_id)


def test_a_crash_after_the_store_never_fetches_the_answer_again(tmp_path, monkeypatch):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    real = w.gate.handle_outbound

    def stores_then_dies(item):
        real(item)
        raise Crash()
    monkeypatch.setattr(w.gate, "handle_outbound", stores_then_dies)
    try:
        w.gate.poll_outbound(wait_s=0)
    except Crash:
        pass
    _restart(w).poll_outbound(wait_s=0)                    # a second fetch would be refused as "answered"
    _stored_once(w, ask_id)


def test_a_crash_after_a_refusal_notice_is_queued_sends_it_once(tmp_path, monkeypatch):
    w = World(tmp_path, sender=Yes(ok=False))
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    real = w.gate.notify_refused

    def notifies_then_dies(item, r):
        real(item, r)
        raise Crash()
    monkeypatch.setattr(w.gate, "notify_refused", notifies_then_dies)
    try:
        w.gate.poll_outbound(wait_s=0)
    except Crash:
        pass
    _restart(w).poll_outbound(wait_s=0)
    w.gate.push_inbound()
    assert [i for i in w.core.got if i.get("type") == "refused"] == [{"type": "refused", "ask": ask_id,
                                                                     "code": "refused"}]


def test_a_failing_database_acknowledges_nothing_and_the_answer_comes_again(tmp_path, monkeypatch):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items.append(w.answer(ask_id, ask))
    real = w.gate.accept_answer

    def locked(item):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(w.gate, "accept_answer", locked)
    try:
        w.gate.poll_outbound(wait_s=0)
    except sqlite3.Error:
        pass
    assert w.gate.store.kv("outbound_cursor", "") == ""
    w.gate.push_inbound()
    assert [i for i in w.core.got if i.get("type") == "refused"] == []    # not refused: it was never looked at
    monkeypatch.setattr(w.gate, "accept_answer", real)
    w.gate.poll_outbound(wait_s=0)
    _stored_once(w, ask_id)


def test_an_item_that_fails_for_another_reason_is_reported_and_passed(tmp_path, monkeypatch):
    w = World(tmp_path)
    sess, ask_id, ask = _asked(w)
    w.core.items += [w.answer(ask_id, ask), {"type": "close", "ask": "ak_OTHER"}]

    def broken(item):
        raise KeyError("x")
    monkeypatch.setattr(w.gate, "accept_answer", broken)
    assert w.gate.poll_outbound(wait_s=0) == 2
    assert w.gate.store.kv("outbound_cursor") == "2"
    w.gate.push_inbound()
    assert [i for i in w.core.got if i.get("type") == "refused"] == [{"type": "refused", "ask": ask_id,
                                                                     "code": "gate_failed"}]


def test_transactions_nest(tmp_path):
    w = World(tmp_path)
    s = w.gate.store
    try:
        with s.tx():
            s.set_kv("a", "1")
            with s.tx():
                s.set_kv("b", "2")
            raise Crash()
    except Crash:
        pass
    assert (s.kv("a", ""), s.kv("b", "")) == ("", "")
    with s.tx():
        with s.tx():
            s.set_kv("c", json.dumps(3))
    assert s.kv("c") == "3"


def test_a_round_acknowledges_up_to_desk_cores_cursor_past_rows_it_left_out(tmp_path, monkeypatch):
    """desk-core leaves out rows it can no longer form, and its cursor still runs past them: so must the gate's."""
    w = World(tmp_path)
    monkeypatch.setattr(w.core, "outbound", lambda cursor, wait_s: ([{"cursor": 3, "item": {"type": "close",
                                                                                             "ask": "ak_GONE"}}], 5))
    assert w.gate.poll_outbound(wait_s=0) == 1
    assert w.gate.store.kv("outbound_cursor") == "5"
