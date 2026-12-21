# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate's checks (frontdesk/gate.py), each on its own: every request, decision and narrowing here is signed
correctly over exactly what it carries and is well formed except for the one thing under test, so only that check can
refuse it, and a clean one goes through beside it. Each test is the one that fails against its mutant in
tests/test_frontdesk_gate_mutants.py's review set. Invented owner, asker and keys only."""
import hashlib
import json
import os
import shutil

import pytest

import chains as CH
import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, Server, World, told

ASK = {"text": "Are you free on Friday?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def _signed_ask(auth, c, ask=ASK, ts=None):
    ts = c["ts"] if ts is None else ts
    a = auth.assert_(P.webauthn_challenge(c["nonce"], ts, P.ask_sha256(ask)))
    return {"ask": ask, "assertion": {**a, "gate_nonce": c["nonce"], "ts": ts}}


def _asked(w):
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    return auth, sess, doc["ask"], ask


def _login(w, auth, c):
    x = auth.assert_(P.unb64u(c["nonce"]))
    return w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})


# ---------------------------------------------------------------------------------------------------- challenges

def test_an_ask_signed_over_another_time_than_its_challenges_is_refused(w):
    """The assertion is over H(gate_nonce ‖ ts ‖ ask), and ts must be the one the gate issued with that nonce."""
    auth, sess, _ = w.register(named=True)
    c = w.gate.challenge("ask", session=sess["id"])
    with pytest.raises(G.Refuse, match="assertion"):
        w.gate.ask(sess, _signed_ask(auth, c, ts=c["ts"] + 1))
    c = w.gate.challenge("ask", session=sess["id"])
    assert w.gate.ask(sess, _signed_ask(auth, c))["state"] == "sent"


def test_a_challenge_is_taken_only_for_its_own_kind(w):
    """A subscription's nonce signs no ask, and a registration's opens no sign-in."""
    auth, sess, _ = w.register()
    with pytest.raises(G.Refuse, match="assertion"):
        w.gate.ask(sess, _signed_ask(auth, w.gate.challenge("push", session=sess["id"])))
    with pytest.raises(G.Refuse, match="link"):
        _login(w, auth, w.gate.challenge("register", size=32, token_sha256=hashlib.sha256(w.token).hexdigest()))
    assert _login(w, auth, w.gate.challenge("login", size=32))[1] == "as_dana"


def test_a_challenge_used_after_its_time_is_refused(w):
    auth, sess, _ = w.register(named=True)
    c, login = w.gate.challenge("ask", session=sess["id"]), w.gate.challenge("login", size=32)
    w.clock.t += G.CHALLENGE_TTL_S + 1
    with pytest.raises(G.Refuse, match="assertion"):
        w.gate.ask(sess, _signed_ask(auth, c))
    with pytest.raises(G.Refuse, match="link"):
        _login(w, auth, login)
    assert w.gate.ask(sess, _signed_ask(auth, w.gate.challenge("ask", session=sess["id"])))["state"] == "sent"


def test_a_registration_challenge_opens_only_the_invite_it_was_issued_for(w):
    other = w.invite()
    auth = W.SoftAuthenticator(RP, ORIGIN)
    c = w.gate.challenge("register", size=32, token_sha256=hashlib.sha256(w.token).hexdigest())
    with pytest.raises(G.Refuse, match="link"):
        w.gate.register({"invite": P.b64u(other), "nonce": c["nonce"], **auth.register(P.unb64u(c["nonce"]))})
    assert w.gate.store.q("SELECT * FROM creds") == []
    assert w.register(token=other)[1]["asker"] == "as_eli"            # the other invite is not used up


def test_a_passkey_registers_once(w):
    """The same credential under a second invite is refused, and that invite stays usable for a new passkey."""
    auth, sess, _ = w.register()
    tok = w.invite()
    with pytest.raises(G.Refuse, match="link"):
        w.register(auth=auth, token=tok)
    assert w.gate.store.one("SELECT COUNT(*) FROM creds")[0] == 1
    assert w.register(token=tok)[1]["asker"] == "as_eli"



def test_a_registration_that_fails_midway_leaves_nothing_and_the_invite_usable(w, monkeypatch):
    """register in one transaction (the #131 review's L7): a failure after the passkey is written (here, queueing
    the item for desk-core) takes the passkey and the used-up invite back with it, and the same link registers later."""
    def down(*a, **k):
        raise OSError("disk full")
    tok = w.invite()
    monkeypatch.setattr(w.gate, "enqueue", down)
    with pytest.raises(OSError):
        w.register(token=tok)
    assert w.gate.store.q("SELECT 1 FROM creds") == [] and w.gate.store.q("SELECT 1 FROM invites_used") == []
    monkeypatch.undo()
    assert w.register(token=tok)[1]["asker"] == "as_eli"

def test_a_session_ends_after_its_time(w):
    auth, sess, cookie = w.register()
    w.clock.t += G.SESSION_S - 1
    assert w.gate.session(cookie)["asker"] == "as_dana"
    w.clock.t += 2
    assert w.gate.session(cookie) is None


# ---------------------------------------------------------------------------------------------------- an ask's fields

@pytest.mark.parametrize("field,value", [("owner_only", 1), ("owner_only", "false"), ("owner_only", None),
                                         ("lang", "e"), ("lang", 5)])
def test_an_ask_field_of_the_wrong_kind_is_refused_however_well_signed(w, field, value):
    """Refused as an ask, never let through to fail further on. A value of the wrong type has no canonical form at all
    (proto.ask_sha256 raises), so its assertion is over the ask with that field as it should be."""
    auth, sess, _ = w.register()
    typed = isinstance(value, bool) if field == "owner_only" else isinstance(value, str)
    with pytest.raises(G.Refuse) as e:
        w.ask(auth, sess, **{field: value}, tamper=None if typed else {field: ASK[field]})
    assert e.value.why == "ask"


@pytest.mark.parametrize("tz", ["", None, "missing", "Mars/Olympus", "Etc/Unknown", "Europe", "A" * 64, "/Berlin",
                                "../UTC", "Europe/Lisbon ", 3600, ["UTC"]])
def test_an_ask_without_a_time_zone_that_exists_is_refused_and_nothing_is_kept(w, tz):
    """By a code of its own, so that the page can say what is wrong. The same signed try still counts afterwards."""
    auth, sess, _ = w.register(named=True)
    c = w.gate.challenge("ask", session=sess["id"])
    a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.ask_sha256(ASK)))
    body = {"ask": {**ASK, "tz": tz}, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}
    if tz == "missing":
        del body["ask"]["tz"]
    with pytest.raises(G.Refuse) as e:
        w.gate.ask(sess, body)
    assert e.value.why == "tz" and w.gate.asks(sess) == []
    assert w.gate.store.one("SELECT COUNT(*) FROM inbound WHERE kind='ask'")[0] == 0
    assert w.gate.ask(sess, {**body, "ask": ASK})["state"] == "sent"


@pytest.mark.parametrize("tz", ["Europe/Berlin", "UTC", "Asia/Calcutta", "Europe/Kiev", "Etc/GMT+3", "US/Eastern",
                                "America/Argentina/Buenos_Aires"])
def test_every_time_zone_that_exists_is_taken_by_its_old_name_too(w, tz):
    auth, sess, _ = w.register(named=True)
    assert w.ask(auth, sess, tz=tz)[0]["state"] == "sent"


def test_the_refusal_of_a_time_zone_reaches_the_page_by_its_own_code(w):
    _, _, cookie = w.register()
    srv = Server(w.gate)
    try:
        got = srv.call("POST", "/v1/asks", {"ask": {**ASK, "tz": ""}, "assertion": {}}, cookie=cookie)
    finally:
        srv.close()
    assert got[::2] == (400, {"error": "tz"})


# ---------------------------------------------------------------------------------------------------- decisions

DECISIONS = {
    "another op": (dict(op="asks.undo"), "op"),
    "an approvers head the chain never had": ("head", "head"),
    "a page leaf under another approvers head": (dict(page_tamper={"heads_approvers": "ab" * 32}), "leaves"),
    "a page leaf of another type": (dict(page_tamper={"t": "text"}), "leaves"),
    "a sender leaf of another type": (dict(sender_tamper={"t": "text"}), "leaves"),
    "a page leaf for another ask of the same text": (dict(page_tamper={"ask": "ak_AAAAAAAAAAAAAAAA"}), "leaves"),
    "a page leaf naming no ask": (dict(page_drop=("ask",)), "leaves"),
    "a page leaf with a field more": (dict(page_tamper={"note": "Ask Dana first."}), "leaves"),
    "a sender leaf to another person": (dict(sender_tamper={"to": {"channel": "link", "asker": "as_dana",
                                                                   "person": "pe_eli"}}), "recipient"),
}


@pytest.mark.parametrize("why", list(DECISIONS), ids=list(DECISIONS))
def test_a_signed_decision_wrong_in_one_part_is_refused(w, why):
    kw, code = DECISIONS[why]
    auth, sess, ask_id, ask = _asked(w)
    if kw == "head":
        kw = dict(heads={**w.owner.state().heads, "approvers": "ab" * 32})
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask, **kw))
    assert e.value.why == code
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_minimum_heads_the_chain_has_not_reached_refuse_everything(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow("heads.min", {"heads": {"release": "cd" * 32}}))
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "heads.min ahead of the chain"


def _without_a_slice(w, ask_id, ask, **kw):
    """As desk-core sends what no slice was computed for: no rows and no manifest (core_decide._answer_item)."""
    return {**w.answer(ask_id, ask, rows=[], **kw), "manifest": None}


@pytest.mark.parametrize("kind", ["owner", "refusal"])
def test_an_answer_computed_from_no_slice_needs_only_the_chain_to_have_reached_the_minimum(w, kind):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow("heads.min", {"heads": dict(w.owner.state().heads)}))
    ahead = w.narrow("heads.min", {"heads": {"release": "cd" * 32}})
    w.gate.narrow(ahead)
    with pytest.raises(G.Refuse, match="heads.min ahead of the chain"):
        w.gate.accept_answer(_without_a_slice(w, ask_id, ask, kind=kind))
    w.owner.commit("release", "lift.stop", "stop", {"stop": P.leaf_hash(ahead["leaves"][0]["leaf"]).hex()})
    w.gate.accept_answer(_without_a_slice(w, ask_id, ask, kind=kind))


def test_an_answer_from_slices_is_not_let_past_the_minimum_by_leaving_them_out(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.narrow(w.narrow("heads.min", {"heads": dict(w.owner.state().heads)}))
    with pytest.raises(G.Refuse, match="^heads.min$"):
        w.gate.accept_answer(_without_a_slice(w, ask_id, ask))
    w.gate.accept_answer(w.answer(ask_id, ask))


@pytest.mark.parametrize("heads", [None, "x", ["release"], {"nonsense": "cd" * 32}, {"release": 1}, {"release": "cd"},
                                   {"release": "CD" * 32}], ids=str)
def test_a_minimum_nobody_can_read_is_refused_and_one_already_kept_stops_nothing(w, heads):
    auth, sess, ask_id, ask = _asked(w)
    signed = w.narrow("heads.min", {"heads": heads})
    with pytest.raises(G.Refuse, match="^heads$"):
        w.gate.narrow(signed)
    assert w.gate.store.q("SELECT 1 FROM narrow") == []
    w.gate.store.q("INSERT INTO narrow(hash, op, body, page, at, ts) VALUES('ab', 'heads.min', ?, '{}', 0, 0)",
                   (json.dumps({"heads": heads}),))
    w.gate.accept_answer(w.answer(ask_id, ask))


# ---------------------------------------------------------------------------------------------------- the narrowing path

def test_an_approver_revoked_on_the_direct_path_signs_no_narrowing(w):
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.accept_heads()
    w.gate.narrow(w.narrow("approver.revoke", {"key": P.key_id(P.pub_of(w.owner.phone))}, chain="approvers",
                           key=tablet))
    with pytest.raises(G.Refuse, match="key"):
        w.gate.narrow(w.narrow("stop.all", {"on": True}))
    assert w.gate.narrow(w.narrow("stop.all", {"on": True}, key=tablet)) == 1


def test_a_narrowing_leaf_that_is_not_a_change_is_refused(w):
    leaf = {**w.owner.change("release", "stop.all", "narrow:stop.all", {"on": True}), "t": "text"}
    signed = P.sign_envelope(w.owner.phone, w.owner.envelope("stop.all"), [leaf])
    with pytest.raises(G.Refuse, match="op"):
        w.gate.narrow(signed)
    assert w.gate.narrowings() == []


# ---------------------------------------------------------------------------------------------------- nonces, invites

def test_a_nonce_in_the_chain_for_this_device_under_another_asker_is_not_shown(w):
    auth, sess, _ = w.register()
    w.owner.commit("askers", "asker.nonce", "as_eli", {"asker": "as_eli", "cred_sha256": sess["cred"],
                                                       "nonce": P.b64u(os.urandom(8)), "ts": 1})
    assert w.gate.nonce_for(sess) is None


def test_a_relayed_nonce_for_this_device_under_another_asker_is_not_shown(w):
    auth, sess, _ = w.register()
    signed = w.narrow("asker.nonce", {"asker": "as_eli", "cred_sha256": sess["cred"], "nonce": P.b64u(os.urandom(8)),
                                      "ts": 1}, chain="askers")
    w.gate.handle_outbound({"type": "nonce", "signed": signed})
    assert w.gate.nonce_for(sess) is None


def test_a_link_from_before_a_revoke_stays_dead_after_a_re_invite(w):
    old = w.invite(asker="as_eli", person="pe_eli")
    w.owner.commit("askers", "asker.revoke", "as_eli", {"asker": "as_eli"})
    w.owner.now_ms += 60_000
    new = w.invite(asker="as_eli", person="pe_eli")
    assert w.gate.invite(P.b64u(old)) is None
    assert w.gate.invite(P.b64u(new))["asker"] == "as_eli"


def test_the_old_link_after_a_re_invite_opens_nothing_and_the_new_one_does(w):
    """A re-invite ("Send again", say after a copied passkey) cuts off every earlier link of that asker, unused and
    unexpired as it is: only her newest asker.invite's token opens anything, as core_fold keeps one token per asker.
    Her devices so far and her suspension stay as they were."""
    auth, sess, cookie = w.register()                           # as_dana, through w.token
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    old = w.invite(asker="as_eli", person="pe_eli")
    w.owner.now_ms += 60_000
    new = w.invite(asker="as_eli", person="pe_eli")
    w.owner.now_ms += 60_000
    again = w.invite(asker="as_dana", person="pe_dana")         # as_dana re-invited: her device and hold kept
    for tok in (old, w.token):
        assert w.gate.invite(P.b64u(tok)) is None
        with pytest.raises(G.Refuse, match="link"):
            w.register(token=tok)
    assert w.gate.invite(P.b64u(new))["asker"] == "as_eli"
    assert w.gate.invite(P.b64u(again))["asker"] == "as_dana"
    v = w.gate.view()
    assert "as_dana" in v.suspended_askers and sess["cred"] not in v.revoked_creds
    assert w.gate.session(cookie)["asker"] == "as_dana"         # her device from before still reads
    assert w.register(token=new)[1]["asker"] == "as_eli"


def test_an_asker_peer_cuts_off_her_earlier_links(w):
    """A peer asker never signs in here: an asker.peer of someone invited before leaves no link of hers open."""
    old = w.invite(asker="as_kim", person="pe_kim")
    assert w.gate.invite(P.b64u(old))["asker"] == "as_kim"
    w.owner.commit("askers", "asker.peer", "as_kim", {"person": "pe_kim", "root": "ab" * 32})
    assert w.gate.invite(P.b64u(old)) is None
    with pytest.raises(G.Refuse, match="link"):
        w.register(token=old)
    assert w.gate.invite(P.b64u(w.token))["asker"] == "as_dana"   # another asker's link still opens


# ---------------------------------------------------------------------------------------------------- delivery

def _delivered(w, sess, ask_id):
    return {a["id"]: a for a in w.gate.asks(sess)}[ask_id]


def test_an_answer_never_shows_before_its_slot_on_the_gates_clock(w):
    """Released at its slot, then the clock steps back: the page reads it as not yet answered again."""
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    deliver_at = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    w.clock.t = deliver_at
    w.gate.tick()
    assert _delivered(w, sess, ask_id)["state"] == "answered"
    w.clock.t = deliver_at - 1
    assert "answer" not in _delivered(w, sess, ask_id)


def test_a_closed_ask_loses_its_text_at_its_close(w):
    auth, sess, ask_id, ask = _asked(w)
    close_at = w.gate.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]
    w.clock.t = close_at - 1
    w.gate.tick()
    assert w.gate.store.one("SELECT ask FROM asks WHERE id=?", (ask_id,))[0] is not None
    w.clock.t = close_at
    w.gate.tick()
    assert w.gate.store.one("SELECT ask, assertion FROM asks WHERE id=?", (ask_id,)) == (None, None)
    assert _delivered(w, sess, ask_id)["state"] == "closed"


def test_no_notice_goes_out_for_an_answer_its_slot_has_not_let_go(w):
    """At the slot the chains cannot be read (the marks are gone): the answer is neither released nor announced."""
    auth, sess, ask_id, ask = _asked(w)
    w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                   (sess["cred"], "as_dana", json.dumps({"endpoint": "https://a.push.example.test/x"}), 0))
    w.gate.accept_answer(w.answer(ask_id, ask))
    shutil.rmtree(os.path.join(w.circles, "marks", "desk-gate"))
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    # its release comes later than the hour after the genesis, when marks that are gone read as a restore, not a set-up
    w.clock.t += CH.FIRST_MARKS_MS / 1000 + 1
    w.gate.tick()
    assert w.push.sent == [] and "answer" not in _delivered(w, sess, ask_id)


def test_an_undo_after_the_answer_left_takes_nothing_back(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    w.gate.tick()
    w.gate.narrow(w.narrow("asks.undo", {"ask": ask_id}))
    assert _delivered(w, sess, ask_id)["state"] == "answered"
    assert len(w.gate.store.q("SELECT * FROM ledger")) == 1


@pytest.mark.parametrize("cursor", [-5, True, "7"])
def test_desk_cores_cursor_is_taken_only_as_a_whole_number_not_below_zero(w, cursor):
    w.gate.store.set_kv("outbound_cursor", "3")
    w.core.outbound = lambda c, wait_s: ([], cursor)
    w.gate.poll_outbound(wait_s=0)
    assert w.gate.store.kv("outbound_cursor") == "3"
    w.core.outbound = lambda c, wait_s: ([], 0)
    w.gate.poll_outbound(wait_s=0)
    assert w.gate.store.kv("outbound_cursor") == "0"


def test_the_approvers_doc_carries_only_approver_revokes_from_the_direct_path(w):
    auth, sess, _ = w.register()
    w.gate.narrow(w.narrow("stop.all", {"on": True}))
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_eli"}, chain="askers"))
    assert w.gate.approvers_doc()["narrowed"] == []


class _Fixed:
    """A stand-in for the gate's randomness: always the same fraction of the range."""

    def __init__(self, f):
        self.f = f

    def uniform(self, a, b):
        return a + (b - a) * self.f


@pytest.mark.parametrize("f", [0.0, 0.9])
def test_the_holding_reply_adds_its_random_part(w, monkeypatch, f):
    auth, sess, cookie = w.register()
    srv = Server(w.gate)
    try:
        w.gate.rand = _Fixed(f)
        waits = []
        monkeypatch.setattr(G.time, "sleep", waits.append)
        _, _, c = srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)
        st, _, _ = srv.call("POST", "/v1/asks", _signed_ask(auth, {"nonce": c["gate_nonce"], "ts": c["ts"]}),
                            cookie=cookie)
    finally:
        srv.close()
    assert st == 200
    (wait,) = waits
    assert G.HOLD_S + G.JITTER_S * f - 0.5 < wait <= G.HOLD_S + G.JITTER_S * f


def test_an_invite_of_a_revoked_asker_opens_nothing_whatever_the_view_holds(w, monkeypatch):
    """invite() on its own, with a view built by hand that still holds an invite for an asker it marks revoked (the
    fold never makes one: it drops her invites as it marks her). The token opens nothing until the mark is gone."""
    tok = os.urandom(16)
    h = hashlib.sha256(tok).hexdigest()
    v = G.View(state=w.gate.view().state, invites={h: {"asker": "as_eli", "person": "pe_eli",
                                                       "expires_ms": int(w.clock() * 1000) + 3_600_000, "rec": "r"}},
               revoked_askers={"as_eli"})
    monkeypatch.setattr(w.gate, "view", lambda: v)
    assert w.gate.invite(P.b64u(tok)) is None
    v.revoked_askers.clear()
    assert w.gate.invite(P.b64u(tok))["asker"] == "as_eli"


def test_a_second_answer_for_one_ask_is_refused_and_the_first_stays(w):
    """_deliver on its own, twice for one ask (two fetches past _open_ask at once): the second is refused as answered,
    and the first answer, its slot and its one ledger row stay as they were."""
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    before = w.gate.store.one("SELECT deliver_at, answer FROM asks WHERE id=?", (ask_id,))
    with pytest.raises(G.Refuse, match="answered"):
        w.gate._deliver({"ask": ask_id, "rows": []}, w.gate.view(), "as_dana", w.clock(), before[0] + 60,
                        {"body": {"text": "Busy all week."}})
    assert w.gate.store.one("SELECT deliver_at, answer FROM asks WHERE id=?", (ask_id,)) == before
    assert len(w.gate.store.q("SELECT * FROM ledger")) == 1


def test_a_challenge_is_taken_once(w):
    """take_challenge on its own: the same nonce twice gives the challenge once. (A replayed assertion also fails the
    sign count, which must not be the only thing that stops it.)"""
    for kind, size in (("login", 32), ("ask", 16)):
        c = w.gate.challenge(kind, size=size)
        assert w.gate.take_challenge(c["nonce"], kind) is not None
        assert w.gate.take_challenge(c["nonce"], kind) is None


def test_an_answer_for_an_ask_past_its_close_finds_no_open_ask(w):
    """_open_ask on its own: up to the close the ask is open; at and after it, closed."""
    auth, sess, ask_id, ask = _asked(w)
    close_at = w.gate.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]
    w.clock.t = close_at - 1
    assert w.gate._open_ask({"ask": ask_id})[0] == ask_id
    w.clock.t = close_at
    with pytest.raises(G.Refuse, match="closed"):
        w.gate._open_ask({"ask": ask_id})


@pytest.mark.parametrize("body", ["", None, 7])
def test_an_automatic_answer_with_no_text_is_refused(w, body):
    """_auto_text on its own: the senders' rendering must be a non-empty text, even one whose hash the bind names."""
    item = {"bind": {"obj": {"body_sha256": P.dhash({"text": body})}}}
    with pytest.raises(G.Refuse, match="no body"):
        w.gate._auto_text(item, {"body": body})
    assert w.gate._auto_text({"bind": {"obj": {"body_sha256": P.dhash({"text": "Free."})}}}, {"body": "Free."}) == "Free."


def test_desk_gate_does_not_start_on_a_malformed_push_list_however_healthy(monkeypatch):
    """main on its own, with a healthy queue: a push list it cannot read stops it, a good one does not."""
    monkeypatch.setattr(G, "healthy", lambda d: 0)
    monkeypatch.setenv("DESK_ASKER_HOST", "ask.example.test")      # the process's own environment, which main reads
    monkeypatch.setenv("DESK_PUSH_HOSTS", "*")
    assert G.main(["--check"]) == 2
    monkeypatch.setenv("DESK_PUSH_HOSTS", "fcm.example.test")
    assert G.main(["--check"]) == 0


def test_a_new_genesis_voids_the_nonces_relayed_under_the_old(w):
    """_after_fold on its own: a new genesis empties the relayed nonces; the same genesis keeps them."""
    _, sess, _ = w.register()
    w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": sess["cred"],
                                                "nonce": P.b64u(os.urandom(8)), "ts": 1}, chain="askers"))
    v = w.gate.view()
    w.gate._after_fold(v)
    assert w.gate.store.q("SELECT asker FROM nonces") == [("as_dana",)]
    w.gate.store.set_kv("genesis", "00" * 32)
    w.gate._after_fold(v)
    assert w.gate.store.q("SELECT asker FROM nonces") == []


@pytest.mark.parametrize("cred", ["", "AB" * 32, "ab" * 31 + "a", "ab" * 32 + "\n", 7, None],
                         ids=["empty", "upper", "short", "newline", "number", "none"])
def test_a_device_record_naming_no_key_hash_changes_nothing(w, cred):
    """fold on its own: an asker.pending, asker.nonce or asker.confirm whose cred_sha256 is not 64 lowercase hex names
    no device a passkey can be, so it changes nothing, not even under one asker after another (fail closed); an
    asker.revoke with such a cred revokes the whole asker."""
    before = w.gate.view()
    for asker in ("as_dana", "as_eli"):
        for op in ("asker.pending", "asker.nonce", "asker.confirm"):
            w.owner.commit("askers", op, asker, {"asker": asker, "cred_sha256": cred, "nonce": P.b64u(os.urandom(8)),
                                                 "ts": 1})
    v = w.gate.view()
    for f in ("known_creds", "confirmed", "nonces", "revoked_creds", "shared", "revoked_askers"):
        assert getattr(v, f) == getattr(before, f), f
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    assert "as_dana" in w.gate.view().revoked_askers


def test_the_newest_signed_head_is_kept_whatever_the_file_says_later(w):
    """signed_heads on its own (the #131 review's L9): a head put back to an older export_seq, or one not signed by the
    key the approver chain enrolled for its signer, never replaces the newest kept one; a newer one does."""
    d = os.path.join(w.circles, "days-head")
    os.makedirs(d, exist_ok=True)

    def publish(seq, key=None):
        obj = {"v": 1, "k": "head", "signer": "day-signer", "export_seq": seq, "heads": dict(w.owner.state().heads),
               "at": int(w.clock() * 1000), "not_after": int(w.clock() * 1000) + 3_600_000}
        doc = {"obj": obj, "sig": P.component_sign(key or w.owner.comp_keys["day-signer"], "day-signer", "head", obj),
               "by": "day-signer"}
        with open(os.path.join(d, "head.json"), "w") as f:
            json.dump(doc, f)

    def seq():
        return w.gate.signed_heads()["day-signer"]["obj"]["export_seq"]
    publish(5)
    assert seq() == 5
    publish(3)
    assert seq() == 5
    publish(9, key=P.new_key())
    assert seq() == 5
    publish(7)
    assert seq() == 7


# ---------------------------------------------------------------------------------------------------- the approver rules

def _kid(k):
    return P.key_id(P.pub_of(k))


def _on_the_gates_clock(w, hours):
    """The owner signs on the gate's clock, `hours` on (a change signed far from it is refused: chains.approver_rule)."""
    w.clock.t += hours * 3600
    w.owner.clock = lambda: int(w.clock.t * 1000)


def test_a_device_the_recovery_key_added_revokes_no_older_approver_on_the_direct_path(w):
    """The #131 review's L2, as chains.approver_rule has it: for 72 hours a device added through recovery revokes no
    approver older than itself, on the narrowing path as in the chain; the refused revoke is kept nowhere."""
    _on_the_gates_clock(w, 0)
    found = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{_kid(found)}",
                   {"key": _kid(found), "pub": P.pub_of(found), "kind": "hardware"}, key=w.owner.recovery)
    w.accept_heads()
    with pytest.raises(G.Refuse, match="provisional"):
        w.gate.narrow(w.narrow("approver.revoke", {"key": _kid(w.owner.phone)}, chain="approvers", key=found))
    assert w.gate.narrowings("approver.revoke") == []
    assert w.gate.narrow(w.narrow("stop.all", {"on": True})) == 1            # the phone still signs


def test_a_waiting_revocation_on_the_direct_path_suspends_its_target_at_once(w):
    """A recovery-key revocation of a device enrolled more than 72 hours ago waits that long (chains.approver_rule):
    desk-gate suspends the device at once. It signs nothing that leaves (no decision), still signs what only
    narrows (chains.SUSPENDED_MAY), and is not served to the page as revoked."""
    auth, sess, ask_id, ask = _asked(w)
    _on_the_gates_clock(w, 73)
    w.accept_heads()
    w.gate.narrow(w.narrow("approver.revoke", {"key": _kid(w.owner.phone)}, chain="approvers", key=w.owner.recovery))
    assert w.gate.narrow_suspended_keys() == {_kid(w.owner.phone)} and w.gate.narrow_revoked_keys() == set()
    with pytest.raises(G.Refuse, match="key"):
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert w.gate.narrow(w.narrow("stop.all", {"on": True})) == 1
    with pytest.raises(G.Refuse, match="key"):
        w.gate.narrow(w.narrow("heads.min", {"heads": {}}))
    assert w.gate.approvers_doc()["narrowed"] == []


def _second_device(w):
    mac = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{_kid(mac)}",
                   {"key": _kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})
    return mac


def test_a_cancel_in_the_chain_ends_the_suspension_of_every_copy_posted_before_it(w):
    """The app posts a recovery-key revocation here before desk-core answers. desk-core refuses the first, so the app
    signs another: this path holds both, the chain only the second. The owner's other device cancels that one, and
    his phone signs answers again. A revocation signed after the cancel suspends it again; another key's cancel lifts
    nothing here."""
    auth, sess, ask_id, ask = _asked(w)
    mac, pad = _second_device(w), _second_device(w)
    _on_the_gates_clock(w, 73)
    w.accept_heads()
    phone = {"key": _kid(w.owner.phone)}

    def revoked():
        return w.narrow("approver.revoke", phone, chain="approvers", obj=f"revoke:{phone['key']}", key=w.owner.recovery)
    first, second = revoked(), revoked()
    w.gate.narrow(first)
    w.gate.narrow(second)
    assert len(w.gate.narrowings("approver.revoke")) == 2
    assert w.gate.narrow_suspended_keys() == {phone["key"]}
    w.owner.commit("approvers", "approver.revoke", f"revoke:{_kid(pad)}", {"key": _kid(pad)}, key=w.owner.recovery)
    w.owner.commit("approvers", "recovery.cancel", "recovery", {"seq": w.owner.state().seq("approvers")}, key=mac)
    assert w.gate.narrow_suspended_keys() == {phone["key"]}                     # the pad's cancel
    second = revoked()
    w.gate.narrow(second)
    CH.append(w.circles, second)
    assert w.gate.narrow_suspended_keys() == {phone["key"]}
    w.owner.commit("approvers", "recovery.cancel", "recovery", {"seq": w.owner.state().seq("approvers")}, key=mac)
    w.accept_heads()
    assert w.gate.narrow_suspended_keys() == set()
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.gate.narrow(revoked())
    assert w.gate.narrow_suspended_keys() == {phone["key"]}


# ---------------------------------------------------------------------------------------------------- undo, and the slot

def _queued(w, kind):
    return told([json.loads(i) for (i,) in w.gate.store.q("SELECT item FROM inbound ORDER BY seq")], kind)


def _undo(w, ask_id):
    return w.narrow("asks.undo", {"ask": ask_id}, obj=f"undo:{ask_id}")


def test_an_undo_in_the_chain_stops_what_was_signed_before_it_only(w):
    """By its place in the chain, not by `ts`, and the newest one counts (PROTOCOL.md §4); another ask's stops nothing."""
    auth, sess, ask_id, ask = _asked(w)
    for _ in range(2):
        before = w.answer(ask_id, ask)
        w.owner.commit("release", "asks.undo", "undo:ak_other", {"ask": "ak_other"})
        assert not w.gate.undone(before, w.gate.view())
        CH.append(w.circles, _undo(w, ask_id))
        with pytest.raises(G.Refuse, match="undone"):
            w.gate.accept_answer(before)
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_an_undo_on_the_direct_path_alone_stops_every_decision_until_the_chain_has_it(w):
    auth, sess, ask_id, ask = _asked(w)
    signed = _undo(w, ask_id)
    w.gate.narrow(signed)
    with pytest.raises(G.Refuse, match="undone"):
        w.gate.accept_answer(w.answer(ask_id, ask))
    CH.append(w.circles, signed)
    w.gate.accept_answer(w.answer(ask_id, ask))


def _undo_at(w, ask_id, heads):
    """An undo signed by a device that last saw the chains at `heads`."""
    leaf = w.owner.change("release", "asks.undo", f"undo:{ask_id}", {"ask": ask_id})
    return P.sign_envelope(w.owner.phone, w.owner.envelope("asks.undo", heads=heads), [leaf])


def test_a_second_copy_of_an_undo_counts_only_until_the_chain_has_one_newer_than_the_head_it_was_signed_at(w):
    auth, sess, ask_id, ask = _asked(w)
    heads = dict(w.owner.state().heads)
    first, second = _undo_at(w, ask_id, heads), _undo_at(w, ask_id, heads)
    w.gate.narrow(first)
    w.gate.narrow(second)                                          # desk-core takes the first and refuses this one
    with pytest.raises(G.Refuse, match="undone"):
        w.gate.accept_answer(w.answer(ask_id, ask))
    CH.append(w.circles, first)
    later = _undo_at(w, ask_id, dict(w.owner.state().heads))       # signed with the first in sight, and not in the chain
    item = w.answer(ask_id, ask)
    assert not w.gate.undone(item, w.gate.view())
    w.gate.narrow(later)
    assert w.gate.undone(item, w.gate.view())


@pytest.mark.parametrize("head", ["ab" * 32, None], ids=["unknown", "not_kept"])
def test_a_second_copy_signed_at_a_head_the_chain_does_not_have_counts_on(w, head):
    auth, sess, ask_id, ask = _asked(w)
    signed = _undo_at(w, ask_id, {**w.owner.state().heads, "release": "ab" * 32})
    w.gate.narrow(signed)
    w.gate.store.q("UPDATE narrow SET release=?", (head,))
    CH.append(w.circles, _undo(w, ask_id))
    with pytest.raises(G.Refuse, match="undone"):
        w.gate.accept_answer(w.answer(ask_id, ask))


def test_an_undo_takes_back_the_answer_held_here_for_good_whatever_head_it_was_signed_at(w):
    """A device whose logs are behind: its undo names no answer, and its head is from before the first undo."""
    auth, sess, ask_id, ask = _asked(w)
    old = dict(w.owner.state().heads)
    CH.append(w.circles, _undo(w, ask_id))
    item = w.answer(ask_id, ask)
    w.gate.accept_answer(item)
    stale = _undo_at(w, ask_id, old)
    w.gate.narrow(stale)
    assert _queued(w, "undone") == [{"type": "undone", "ask": ask_id}]
    with pytest.raises(G.Refuse, match="undone"):
        w.gate.accept_answer(json.loads(json.dumps(item)))        # the same signed decision, sent again
    again = G.Gate(w.gate.cfg, clock=w.clock, sender=w.gate.sender)
    assert again.undone(item, again.view())
    w.gate.accept_answer(w.answer(ask_id, ask))                    # another decision has another commitment
    w.gate.narrow(stale)                                           # and only an undo's first arrival takes one back
    again.narrow(stale)
    assert len(_queued(w, "undone")) == 1
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 1


def test_an_undone_ask_gets_no_automatic_answer_ever(w):
    """No one signs an automatic answer for its ask, so none can have the undo in sight."""
    item = {"type": "auto", "ask": "ak_1", "decision": w.answer("ak_1", ASK)["decision"]}
    assert not w.gate.undone(item, w.gate.view())
    CH.append(w.circles, _undo(w, "ak_1"))
    item["decision"] = w.answer("ak_1", ASK)["decision"]                        # one it has no business carrying
    assert w.gate.undone(item, w.gate.view())
    assert not w.gate.undone({**item, "type": "answer"}, w.gate.view())


def test_an_undo_at_the_slot_before_the_answer_was_let_go_takes_it_back_and_says_so(w):
    """Its time has come and the clock has not let it go yet: no page shows it, so the undo is in time, and desk-core
    is told once. After it was let go it is told nothing: `sent` says it went."""
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    at = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert _queued(w, "slot") == [{"type": "slot", "ask": ask_id, "slot_at": int(at * 1000)}]
    w.clock.t = at + 5
    signed = _undo(w, ask_id)
    w.gate.narrow(signed)
    w.gate.narrow(signed)
    assert _queued(w, "undone") == [{"type": "undone", "ask": ask_id}]
    w.gate.tick()
    assert "answer" not in _delivered(w, sess, ask_id) and _queued(w, "sent") == []
    CH.append(w.circles, signed)
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.gate.narrow(signed)                                           # a late copy: this answer was signed after it
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    w.gate.tick()
    assert _delivered(w, sess, ask_id)["state"] == "answered" and len(_queued(w, "sent")) == 1
    w.gate.narrow(_undo(w, ask_id))
    assert len(_queued(w, "undone")) == 1 and _delivered(w, sess, ask_id)["state"] == "answered"


def test_an_undo_first_seen_here_after_the_chain_had_it_leaves_the_answer_signed_after_it(w):
    """desk-core had the undo while the direct post could not get through; he decided again, and only then does the
    direct copy arrive, new to desk-gate: it is about the earlier answer, so the new one stays and leaves."""
    auth, sess, ask_id, ask = _asked(w)
    signed = _undo(w, ask_id)
    CH.append(w.circles, signed)
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.gate.narrow(signed)
    assert _queued(w, "undone") == []
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    w.gate.tick()
    assert _delivered(w, sess, ask_id)["state"] == "answered" and len(_queued(w, "sent")) == 1


def test_a_device_suspended_in_the_chain_signs_no_decision_through_the_gate(w):
    """The same suspension as the chain holds it (a pending recovery-key revocation, State.key_valid): its decisions
    are refused at the gate; a device's own at-once revocation is not needed for that."""
    auth, sess, ask_id, ask = _asked(w)
    mac = P.new_key()                                  # the owner's other device, which accepts the heads after
    w.owner.commit("approvers", "approver.add", f"approver:{_kid(mac)}",
                   {"key": _kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})
    _on_the_gates_clock(w, 73)
    w.owner.commit("approvers", "approver.revoke", f"revoke:{_kid(w.owner.phone)}", {"key": _kid(w.owner.phone)},
                   key=w.owner.recovery)
    w.accept_heads(key=mac)
    assert w.owner.state().suspended(_kid(w.owner.phone))
    with pytest.raises(G.Refuse, match="key"):
        w.gate.accept_answer(w.answer(ask_id, ask))
