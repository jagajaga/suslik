# SPDX-License-Identifier: AGPL-3.0-only
"""What desk-gate keeps of its own over `./install module login circles --reset-approvers`: its database stays, and
nothing the old set-up's devices signed may hold the new one's answers, nor may an old answer go out under it. Only a
genesis the gate reads from its own read-only anchor changes which narrowings count. Invented data only."""
import gc
import os
import shutil
import sqlite3

import frontdesk_kit
import gate as G
import proto as P
import pytest
from frontdesk_kit import Owner
from gate_kit import AutoYes, Server, World, Yes

TO = {"channel": "link", "asker": "as_dana", "person": "pe_dana"}
PARTS = ("desk-core", "day-signer", "desk-llm-proxy")
CD = "cd" * 32


def _away(w, to) -> None:
    """The old set-up's chains, keys' list and marks put aside, as the start-over puts them."""
    for d in os.listdir(w.circles):
        if d != "pub":
            shutil.move(os.path.join(w.circles, d), os.path.join(to, d))


def _set_up(w, monkeypatch, circles=None) -> Owner:
    """A new genesis, naming the same phone and the same parts' keys as the old one, with a new recovery key."""
    old, real = w.owner, P.new_key
    keys = iter([old.phone, real(), *(old.comp_keys[c] for c in PARTS)])
    with monkeypatch.context() as m:
        m.setattr(frontdesk_kit.P, "new_key", lambda: next(keys, None) or real())
        new = Owner(circles or w.circles, components=PARTS)
    assert P.pub_of(new.phone) == P.pub_of(old.phone) and new.comp_keys == old.comp_keys
    return new


def _start_over(w, monkeypatch, tmp_path) -> bytes:
    """The start-over run on the host: the chains put aside (in `tmp_path`/before), a new set-up beside the gate's own
    store, and the same person invited again. Returns her token."""
    (tmp_path / "before").mkdir()
    _away(w, str(tmp_path / "before"))
    w.owner = _set_up(w, monkeypatch)
    w.clock.t += 60                                  # the new genesis is in the gate's past
    tok = w.invite(asker="as_dana", person="pe_dana")
    assert w.gate.view().marks_ok
    return tok


def _restart(w) -> None:
    w.gate = G.Gate(w.gate.cfg, clock=w.clock, core=w.core, push=w.push, sender=w.sender)


def _asked(w, tok=None):
    auth, sess, _ = w.register(token=tok)
    doc, ask = w.ask(auth, sess)
    return doc["ask"], ask


def _slot(w, ask_id) -> bool:
    """The answer's slot passes, if it has one: whether it went out."""
    w.clock.t = max(w.clock.t, w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] or 0) + 1
    w.gate.tick()
    return _out(w, ask_id)


def _out(w, ask_id) -> bool:
    """Released: past its slot and no longer waiting for the check there, as the page reads it."""
    delivered, at = w.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    waits = w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,)) is not None
    return bool(delivered) and at <= w.clock.t and not waits


def _answer_goes(w, tok) -> None:
    w.gate.sender = w.sender = Yes()
    ask_id, ask = _asked(w, tok)
    w.gate.accept_answer(w.answer(ask_id, ask, to=TO))
    assert _slot(w, ask_id)


def _narrowing(w, op):
    return w.narrow(op, {"heads": dict(w.owner.state().heads)} if op == "heads.min" else {"on": True})


def _why(w, item) -> str:
    with pytest.raises(G.Refuse) as e:
        w.gate.handle_outbound(item)
    return e.value.why


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("op", ["heads.min", "stop.all"])
def test_a_narrowing_of_the_old_set_up_does_not_hold_the_new_one_s_answers(tmp_path, monkeypatch, op, restarted):
    w = World(tmp_path)
    w.gate.narrow(_narrowing(w, op))
    tok = _start_over(w, monkeypatch, tmp_path)
    if restarted:
        _restart(w)
    _answer_goes(w, tok)
    assert w.gate.store.one("SELECT COUNT(*) FROM narrow")[0] == 1                   # kept, and not deleted


@pytest.mark.parametrize("op, why", [("heads.min", "heads.min ahead of the chain"), ("stop.all", "stop.all")])
def test_one_of_the_new_set_up_counts_also_after_a_restart(tmp_path, monkeypatch, op, why):
    w = World(tmp_path)
    ask_id, ask = _asked(w, _start_over(w, monkeypatch, tmp_path))
    w.gate.narrow(w.narrow(op, {"heads": {"release": CD}} if op == "heads.min" else {"on": True}))
    for _ in range(2):
        assert _why(w, w.answer(ask_id, ask, to=TO)) == why
        _restart(w)


def test_the_very_narrowing_signed_again_under_the_new_set_up_counts_there(tmp_path, monkeypatch):
    """The same phone, the same leaf: kept for the old set-up already, it is still kept for the new one."""
    w = World(tmp_path)
    signed = w.narrow("stop.all", {"on": True})
    w.gate.narrow(signed)
    ask_id, ask = _asked(w, _start_over(w, monkeypatch, tmp_path))
    for _ in range(2):
        w.gate.narrow(signed)
    assert _why(w, w.answer(ask_id, ask, to=TO)) == "stop.all"
    assert w.gate.store.one("SELECT COUNT(*), COUNT(DISTINCT genesis) FROM narrow") == (2, 2)


def test_a_device_removed_under_the_old_set_up_is_one_of_the_new_where_that_names_it(tmp_path, monkeypatch):
    """Its removal on the direct path stays the old set-up's: not in what the page is served, nor in who may sign."""
    w = World(tmp_path)
    tablet = P.new_key()
    kid = P.key_id(P.pub_of(tablet))
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    w.gate.narrow(w.narrow("approver.revoke", {"key": kid}, chain="approvers"))
    assert len(w.gate.approvers_doc()["narrowed"]) == 1 and kid in w.gate.narrow_revoked_keys()
    _start_over(w, monkeypatch, tmp_path)
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    assert w.gate.approvers_doc()["narrowed"] == [] and kid not in w.gate.narrow_revoked_keys()
    assert not w.gate.standing(w.gate.view()).held


# ------------------------------------------------------------------- a set-up nobody started on the host clears nothing

@pytest.mark.parametrize("restarted", [False, True])
def test_a_set_up_desk_core_writes_or_offers_clears_no_stop_and_nothing_goes_out(tmp_path, monkeypatch, restarted):
    """desk-core writes the chains' folder, and what it sends is read: with another set-up's chains there, its genesis
    in `enrol-in` and in the items it offers, the gate's own anchor still says which narrowings count."""
    w = World(tmp_path)
    ask_id, ask = _asked(w)
    queued = w.answer(ask_id, ask)
    w.gate.accept_answer(queued)
    w.gate.narrow(w.narrow("stop.all", {"on": True}))
    other = str(tmp_path / "other")
    new = _set_up(w, monkeypatch, other)
    log = os.path.join(w.circles, "log")
    shutil.move(log, str(tmp_path / "log"))
    shutil.copytree(os.path.join(other, "log"), log)
    os.makedirs(os.path.join(w.circles, "enrol-in"), exist_ok=True)
    shutil.copy(os.path.join(other, "anchor", "genesis.cbor"), os.path.join(w.circles, "enrol-in", "genesis.cbor"))
    lift = P.sign_envelope(new.phone, new.envelope("lift.stop"),
                           [new.change("release", "lift.stop", "x", {"stop": CD})])
    for item in ({"type": "narrow", "signed": lift}, {"type": "genesis", "genesis": P.b64u(P.dcbor(new.genesis))},
                 {"type": "reset"}):
        with pytest.raises(G.Refuse):
            w.gate.handle_outbound(item)
    if restarted:
        _restart(w)
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert not _slot(w, ask_id)
    shutil.rmtree(log)
    shutil.move(str(tmp_path / "log"), log)
    assert len(w.gate.narrowings("stop.all")) == 1
    assert not _slot(w, ask_id)                                                      # read again: refused at the slot
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,)) is None
    assert _why(w, queued) == "stop.all"


def test_the_old_set_up_put_back_has_its_stops_again(tmp_path, monkeypatch):
    w = World(tmp_path)
    old = w.owner
    ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow("stop.all", {"on": True}))
    _answer_goes(w, _start_over(w, monkeypatch, tmp_path))
    (tmp_path / "after").mkdir()
    _away(w, str(tmp_path / "after"))
    for d in os.listdir(tmp_path / "before"):
        shutil.move(str(tmp_path / "before" / d), os.path.join(w.circles, d))
    w.owner = old
    assert w.gate.view().state is not None
    assert _why(w, w.answer(ask_id, ask)) == "stop.all"


def test_the_old_chains_under_the_new_anchor_are_not_read(tmp_path, monkeypatch):
    w = World(tmp_path)
    ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow("stop.all", {"on": True}))
    item = w.answer(ask_id, ask)
    _start_over(w, monkeypatch, tmp_path)
    shutil.rmtree(os.path.join(w.circles, "log"))
    shutil.copytree(str(tmp_path / "before" / "log"), os.path.join(w.circles, "log"))
    assert w.gate.view().state is None
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(item)
    assert not _out(w, ask_id)


# ---------------------------------------------------------------------- an old answer never goes out under the new one

@pytest.mark.parametrize("op", ["stop.all", "heads.min", None])
@pytest.mark.parametrize("held", ["waiting for its slot", "offered again", "offered first"])
@pytest.mark.parametrize("kind", ["signed", "auto"])
def test_an_old_answer_never_goes_out_after_the_start_over(tmp_path, monkeypatch, kind, held, op):
    """The new genesis names the same phone and the same parts, and the same asker is invited and registered again: the
    stop no longer counts, and the answer signed before it still goes nowhere (its device is the old set-up's)."""
    w = World(tmp_path, sender=AutoYes() if kind == "auto" else None)
    ask_id, ask = _asked(w)
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    ahead = min(120, G.RELEASE_AHEAD_S - 60)
    item = w.auto(ask_id, [w.switch()], w.moment(w.clock.t + ahead)) if kind == "auto" else w.answer(ask_id, ask)
    if held != "offered first":
        w.gate.handle_outbound(item)
        assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,))
    if op:
        w.gate.narrow(_narrowing(w, op))
    tok = _start_over(w, monkeypatch, tmp_path)
    w.register(token=tok)
    if kind == "auto":
        w.switch()
    if held != "waiting for its slot":
        assert _why(w, item)
    assert not _slot(w, ask_id)
    w.clock.t += 86400
    w.gate.tick()
    assert not _out(w, ask_id)
    assert w.gate.store.one("SELECT answer FROM asks WHERE id=?", (ask_id,))[0] is None


# -------------------------------------------------------------- the new set-up's narrowing, before the gate has read it

@pytest.mark.parametrize("restarted", [False, True])
def test_a_stop_that_comes_before_the_gate_has_read_the_new_set_up_is_kept_for_it(tmp_path, monkeypatch, restarted):
    """While no genesis is there, nothing can be checked: it is not kept, and "busy" has the app post it again. From the
    moment one is, the stop is verified and kept under it: the gate reads before it keeps."""
    w = World(tmp_path)
    w.gate.narrow(_narrowing(w, "heads.min"))
    (tmp_path / "before").mkdir()
    _away(w, str(tmp_path / "before"))
    assert w.gate.view().state is None
    if restarted:
        _restart(w)
    early = P.sign_envelope(w.owner.phone, {"salt": P.salt(), "id": "ab" * 10, "op": "stop.all", "ts": 1,
                                            "nonce": P.salt(), "key": P.key_id(P.pub_of(w.owner.phone)), "ctr": 9,
                                            "heads": {c: CD for c in P.CHAINS}},
                            [{"t": "change", "salt": P.salt(), "chain": "release", "op": "stop.all", "obj": "stop.all",
                              "base_version": 0, "body": {"on": True}}])
    srv = Server(w.gate)
    try:
        assert srv.call("POST", "/v1/narrow", {"signed": early})[::2] == (503, {"error": "busy"})
    finally:
        srv.close()
    assert w.gate.store.one("SELECT COUNT(*) FROM narrow")[0] == 1
    w.owner = _set_up(w, monkeypatch)
    w.clock.t += 60
    was = w.gate.store.kv("genesis")
    w.gate.narrow(w.narrow("stop.all", {"on": True}))                                # nothing has read the chains yet
    assert w.gate.store.kv("genesis") != was
    _restart(w)
    ask_id, ask = _asked(w, w.invite(asker="as_dana", person="pe_dana"))
    assert _why(w, w.answer(ask_id, ask, to=TO)) == "stop.all"


def test_what_desk_core_hands_over_while_the_chains_go_is_fetched_again(tmp_path, monkeypatch):
    """Its answer to the long poll comes up to 25 s later, when the chains may be put aside: a stop in it is neither
    kept unchecked nor passed over, and a decision is not refused."""
    w = World(tmp_path)
    ask_id, ask = _asked(w)
    undo = w.narrow("asks.undo", {"ask": "ak_" + "A" * 16})
    w.core.items = [{"type": "narrow", "signed": undo}, w.answer(ask_id, ask)]
    log, real = os.path.join(w.circles, "log"), w.core.outbound

    def slow(cursor, wait_s):
        got = real(cursor, wait_s)
        shutil.move(log, str(tmp_path / "log"))
        return got
    with monkeypatch.context() as m:
        m.setattr(w.core, "outbound", slow)
        assert w.gate.poll_outbound() == 0
    shutil.move(str(tmp_path / "log"), log)
    assert w.gate.store.one("SELECT COUNT(*) FROM narrow")[0] == 0 and not w.gate.store.kv("outbound_cursor")
    w.gate.push_inbound()
    assert [i for i in w.core.got if i.get("type") == "refused"] == []
    assert w.gate.poll_outbound() == 2
    assert len(w.gate.narrowings("asks.undo")) == 1
    assert w.gate.store.one("SELECT 1 FROM pending WHERE ask=?", (ask_id,))


def test_a_stop_checked_while_the_start_over_happens_is_the_set_up_s_that_signed_it(tmp_path, monkeypatch):
    """Another request reads the new chains between this one's check and its keeping: it is kept under the genesis it
    was checked against, so the old set-up's stop holds nothing of the new one's."""
    w = World(tmp_path)
    was, real, tok = w.gate.view().state.fingerprint, w.gate._verify_owner, []

    def checked(*args):
        out = real(*args)
        tok.append(_start_over(w, monkeypatch, tmp_path))
        return out
    with monkeypatch.context() as m:
        m.setattr(w.gate, "_verify_owner", checked)
        w.gate.narrow(w.narrow("stop.all", {"on": True}))
    assert w.gate.store.q("SELECT genesis FROM narrow") == [(was,)] and w.gate.narrowings("stop.all") == []
    _answer_goes(w, tok[0])


# ------------------------------------------------------------------------------------------------ a store from before

def _before(w, *, known: bool) -> None:
    """The gate's store as the version before wrote it: one table by hash, no genesis."""
    path = w.gate.store.db.execute("PRAGMA database_list").fetchone()[2]
    w.gate.store.db.close()
    db = sqlite3.connect(path)
    cols = "hash, op, body, page, at, ts, effective, release, heads"
    db.executescript(
        "CREATE TABLE old (hash TEXT PRIMARY KEY, op TEXT NOT NULL, body TEXT NOT NULL, page TEXT NOT NULL, "
        "at REAL NOT NULL, ts INTEGER, effective INTEGER, release TEXT, heads TEXT);"
        f"INSERT INTO old SELECT {cols} FROM narrow; DROP TABLE narrow; ALTER TABLE old RENAME TO narrow;"
        + ("" if known else "DELETE FROM kv WHERE k='genesis';"))
    db.close()


@pytest.mark.parametrize("known", [True, False])
def test_a_store_from_before_gives_its_narrowings_the_genesis_it_last_read(tmp_path, monkeypatch, known):
    w = World(tmp_path)
    ask_id, ask = _asked(w)
    fp = w.gate.view().state.fingerprint
    signed = w.narrow("stop.all", {"on": True})
    w.gate.narrow(signed)
    was = w.gate.store.q("SELECT hash, op, body, page, at, ts, effective, release, heads FROM narrow")
    _before(w, known=known)
    for _ in range(2):
        _restart(w)
        assert w.gate.store.q("SELECT hash, op, body, page, at, ts, effective, release, heads FROM narrow") == was
        assert w.gate.store.q("SELECT genesis FROM narrow") == [(fp if known else "",)]
        assert w.gate.store.q("SELECT name FROM sqlite_master WHERE name='narrow_before'") == []
    assert _why(w, w.answer(ask_id, ask)) == "stop.all"
    w.gate.narrow(signed)
    assert w.gate.store.one("SELECT COUNT(*) FROM narrow")[0] == 1                   # known already: not twice
    tok = _start_over(w, monkeypatch, tmp_path)
    if known:
        _answer_goes(w, tok)
        return
    ask_id, ask = _asked(w, tok)                                                     # its set-up unknown, it counts on
    assert _why(w, w.answer(ask_id, ask, to=TO)) == "stop.all"


def test_a_store_s_change_that_stops_half_way_leaves_every_narrowing(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.gate.narrow(w.narrow("stop.all", {"on": True}))
    _before(w, known=True)
    path = os.path.join(w.gate.cfg.queue_dir, "gate.db")
    assert os.path.exists(path), os.listdir(w.gate.cfg.queue_dir)
    with monkeypatch.context() as m:
        m.setattr(G, "SCHEMA", G.SCHEMA.replace("PRIMARY KEY (genesis, hash)",
                                                "PRIMARY KEY (genesis, hash), CHECK (op='x')"))
        with pytest.raises(sqlite3.Error):
            G.Store(path)
    gc.collect()                                     # its connection goes, as with the process
    _restart(w)
    assert len(w.gate.narrowings("stop.all")) == 1
