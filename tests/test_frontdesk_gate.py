# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate (frontdesk/gate.py): passkeys, asks, the holding reply, the sender's side of a release, the direct
narrowing path, the nonce relay and push (docs/CIRCLES.md §7.1, §9.1, §14.2, §16.1 "Release", §16.3 "Passkeys and
the page"). Invented owner, asker and keys only."""
import http.client
import io
import json
import os
import threading
import time
from contextlib import redirect_stderr

import pytest

import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, Server, World, Yes, sha


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# ---------------------------------------------------------------------------------------------------- passkeys

def test_a_registration_verifies_only_es256_user_verified_from_the_exact_origin_and_rp():
    a = W.SoftAuthenticator(RP, ORIGIN)
    chal = os.urandom(32)
    reg = a.register(chal)
    cid, sec1 = W.verify_registration(P.unb64u(reg["attestationObject"]), P.unb64u(reg["clientDataJSON"]), chal,
                                      ORIGIN, RP)
    assert cid == a.cred_id and sec1 == a.sec1
    bad = [
        (W.SoftAuthenticator(RP, ORIGIN, uv=False), RP, ORIGIN, chal),             # no user verification
        (W.SoftAuthenticator(RP, ORIGIN, alg=-8), RP, ORIGIN, chal),               # EdDSA
        (W.SoftAuthenticator(RP, ORIGIN, alg=-257), RP, ORIGIN, chal),             # RS256 label on an EC key
        (W.SoftAuthenticator("example.test", "https://example.test"), RP, ORIGIN, chal),   # a parent domain's RP
        (W.SoftAuthenticator(RP, "https://evil.example.test"), RP, ORIGIN, chal),  # another origin
    ]
    for auth, rp, origin, c in bad:
        r = auth.register(c)
        with pytest.raises(W.WebAuthnError):
            W.verify_registration(P.unb64u(r["attestationObject"]), P.unb64u(r["clientDataJSON"]), c, origin, rp)
    with pytest.raises(W.WebAuthnError):                                           # another challenge
        W.verify_registration(P.unb64u(reg["attestationObject"]), P.unb64u(reg["clientDataJSON"]), os.urandom(32),
                              ORIGIN, RP)


def test_an_assertion_is_checked_for_type_origin_rp_uv_and_signature():
    a = W.SoftAuthenticator(RP, ORIGIN)
    chal = os.urandom(32)
    x = a.assert_(chal)
    args = [P.unb64u(x["authenticatorData"]), P.unb64u(x["clientDataJSON"]), P.unb64u(x["signature"])]
    W.verify_assertion(a.sec1, *args, chal, ORIGIN, RP)
    with pytest.raises(W.WebAuthnError):
        W.verify_assertion(W.SoftAuthenticator(RP, ORIGIN).sec1, *args, chal, ORIGIN, RP)
    with pytest.raises(W.WebAuthnError):
        W.verify_assertion(a.sec1, *args, os.urandom(32), ORIGIN, RP)
    for auth in (W.SoftAuthenticator(RP, ORIGIN, uv=False),):
        y = auth.assert_(chal)
        with pytest.raises(W.WebAuthnError):
            W.verify_assertion(auth.sec1, P.unb64u(y["authenticatorData"]), P.unb64u(y["clientDataJSON"]),
                               P.unb64u(y["signature"]), chal, ORIGIN, RP)
    y = a.assert_(chal, origin="https://evil.example.test")
    with pytest.raises(W.WebAuthnError):
        W.verify_assertion(a.sec1, P.unb64u(y["authenticatorData"]), P.unb64u(y["clientDataJSON"]),
                           P.unb64u(y["signature"]), chal, ORIGIN, RP)
    y = a.assert_(chal, rp_id="other.example.test")
    with pytest.raises(W.WebAuthnError):
        W.verify_assertion(a.sec1, P.unb64u(y["authenticatorData"]), P.unb64u(y["clientDataJSON"]),
                           P.unb64u(y["signature"]), chal, ORIGIN, RP)
    reg = a.register(chal)                                                       # a create is not a get
    with pytest.raises(W.WebAuthnError):
        W.verify_assertion(a.sec1, P.unb64u(x["authenticatorData"]), P.unb64u(reg["clientDataJSON"]),
                           P.unb64u(x["signature"]), chal, ORIGIN, RP)


def test_the_invite_is_consumed_only_once_the_passkey_exists_and_only_once(w):
    tok = P.b64u(w.token)
    # a failed attempt (an in-app browser without user verification) does not burn the token
    with pytest.raises(G.Refuse):
        w.register(auth=W.SoftAuthenticator(RP, ORIGIN, uv=False))
    assert w.gate.invite(tok) is not None
    auth, sess, cookie = w.register(named=True)
    assert sess["asker"] == "as_dana"
    assert w.gate.invite(tok) is None
    with pytest.raises(G.Refuse) as e:
        w.register()
    assert e.value.why == "link"
    # desk-core learns the new device: the credential id its assertions will name, and its public key (desk-core
    # computes the key hash the askers chain binds from that itself)
    w.gate.push_inbound()
    reg = [i for i in w.core.got if i["type"] == "register"]
    assert reg and reg[0]["asker"] == "as_dana" and reg[0]["cred"] == sess["cred_id"]
    assert W.cred_sha256(P.unb64u(reg[0]["cred_pub"])) == sess["cred"] == W.cred_sha256(auth.sec1)
    _, ask = w.ask(auth, sess)
    w.gate.push_inbound()
    (sent,) = [i for i in w.core.got if i["type"] == "ask"]
    assert sent["assertion"]["cred"] == reg[0]["cred"]


def test_expired_revoked_and_unknown_invites_get_the_same_answer(w):
    old = w.invite("as_old", "pe_old", expires_at=int(w.clock.t * 1000) - 1)
    gone = w.invite("as_gone", "pe_gone")
    w.owner.commit("askers", "asker.revoke", "as_gone", {"asker": "as_gone", "cred_sha256": None})
    for tok in (old, gone, os.urandom(16)):
        with pytest.raises(G.Refuse) as e:
            w.register(token=tok)
        assert e.value.why == "link"


def test_sign_in_with_the_passkey_and_a_revoked_device_cannot(w):
    auth, sess, _ = w.register()
    c = w.gate.challenge("login", size=32)
    x = auth.assert_(P.unb64u(c["nonce"]))
    cookie, asker = w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    assert asker == "as_dana" and w.gate.session(cookie)["asker"] == "as_dana"
    # a replayed login challenge fails
    with pytest.raises(G.Refuse):
        w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana", "cred_sha256": W.cred_sha256(auth.sec1)})
    assert w.gate.session(cookie) is None
    c = w.gate.challenge("login", size=32)
    x = auth.assert_(P.unb64u(c["nonce"]))
    with pytest.raises(G.Refuse) as e:
        w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    assert e.value.why == "link"


# ---------------------------------------------------------------------------------------------------- asks

def test_an_ask_needs_its_own_assertion_over_exactly_its_canonical_form(w):
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    assert doc["state"] == "sent" and doc["ask"].startswith("ak_")
    w.gate.push_inbound()
    sent = [i for i in w.core.got if i["type"] == "ask"]
    assert sent[0]["ask"] == ask and sent[0]["ask_id"] == doc["ask"]
    # a gate stand-in cannot strip owner_only or reword: the assertion would be over another ask
    for tamper in ({"owner_only": True}, {"text": "Where are you on Friday?"}, {"lang": "pt"}, {"tz": "UTC"}):
        with pytest.raises(G.Refuse) as e:
            w.ask(auth, sess, tamper=tamper)
        assert e.value.why == "assertion"
    # another device's passkey on this session, or a replayed gate nonce
    other = W.SoftAuthenticator(RP, ORIGIN)
    with pytest.raises(G.Refuse):
        w.ask(other, sess)
    c = w.gate.challenge("ask", session=sess["id"])
    ask = {"text": "Free on Monday?", "owner_only": False, "lang": "en", "tz": "UTC"}
    a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.ask_sha256(ask)))
    body = {"ask": ask, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}
    w.gate.ask(sess, body)
    with pytest.raises(G.Refuse):
        w.gate.ask(sess, body)


def test_an_ask_id_is_in_the_one_form_desk_core_takes(w):
    """PROTOCOL.md §12: `ak_` and 16 upper-case base32 characters (desk-core refuses any other as bad_ask_id)."""
    auth, sess, _ = w.register(named=True)
    ids = [w.ask(auth, sess, text=f"Free on day {i}?")[0]["ask"] for i in range(3)]
    assert all(G.ASK_ID_RE.fullmatch(i) for i in ids) and len(set(ids)) == 3
    assert [json.loads(x)["ask_id"] for (x,) in w.gate.store.q("SELECT item FROM inbound WHERE kind='ask'")] == ids


def test_ask_text_limits(w):
    auth, sess, _ = w.register()
    with pytest.raises(G.Refuse) as e:
        w.ask(auth, sess, text="x" * 1001)
    assert e.value.why == "too_long"
    w.ask(auth, sess, text="x" * 1000)
    with pytest.raises(G.Refuse):                                   # not NFC
        w.gate.ask(sess, {"ask": {"text": "cafe\u0301", "owner_only": False, "lang": "en", "tz": "UTC"},
                          "assertion": {}})
    with pytest.raises(G.Refuse):
        w.ask(auth, sess, lang="english please")


def test_the_queue_holds_asks_while_desk_core_is_down_up_to_its_cap(w, monkeypatch):
    auth, sess, _ = w.register(named=True)
    w.core.up = False
    monkeypatch.setattr(G, "QUEUE_CAP", 3)
    ids = [w.ask(auth, sess, text=f"Free on day {i}?")[0]["ask"] for i in range(3)]
    with pytest.raises(G.Refuse) as e:
        w.ask(auth, sess, text="One more?")
    assert e.value.why == "busy"
    assert w.gate.push_inbound() == 0
    w.core.up = True
    w.gate.push_inbound()
    assert [i["ask_id"] for i in w.core.got if i["type"] == "ask"] == ids


def test_states_change_on_the_gates_clock_alone(w):
    auth, sess, _ = w.register(named=True)
    t0 = w.clock.t
    ask_id = w.ask(auth, sess)[0]["ask"]
    state = lambda: {a["id"]: a for a in w.gate.asks(sess)}[ask_id]["state"]  # noqa: E731
    assert state() == "sent"
    w.clock.t = t0 + G.SENT_FOR_S + 1
    assert state() == "waiting"
    # desk-core's close (the owner's Deny) drops the text but changes nothing the page sees
    w.gate.handle_outbound({"type": "close", "ask": ask_id})
    assert state() == "waiting"
    assert w.gate.store.one("SELECT ask FROM asks WHERE id=?", (ask_id,))[0] is None
    w.clock.t = t0 + 7 * 86400 - 1
    assert state() == "waiting"
    w.clock.t = t0 + 7 * 86400 + G.SLOT_S + 1
    assert state() == "closed"


def test_closes_fall_at_ask_ttl_plus_a_random_offset_within_a_slot(w):
    auth, sess, _ = w.register(named=True)
    offsets = []
    for i in range(30):
        ask_id = w.ask(auth, sess, text=f"Free on day {i}?")[0]["ask"]
        close_at, received = w.gate.store.one("SELECT close_at, received FROM asks WHERE id=?", (ask_id,))
        offsets.append(close_at - received - 7 * 86400)
    assert all(0 <= o < G.SLOT_S for o in offsets) and len({round(o) for o in offsets}) > 20


# ---------------------------------------------------------------------------------------------------- release

def _asked(w):
    auth, sess, _ = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    return auth, sess, doc["ask"], ask


def test_a_verified_answer_is_delivered_at_once_with_a_signed_receipt_and_one_notice(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                   (sess["cred"], "as_dana", json.dumps({"endpoint": "https://a.push.example.test/x"}), 0))
    t0 = w.clock.t
    w.gate.accept_answer(w.answer(ask_id, ask))
    deliver_at = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert deliver_at == t0                            # the owner sent it: no slot, no wait after the ask
    by_id = lambda: {a["id"]: a for a in w.gate.asks(sess)}[ask_id]  # noqa: E731
    assert by_id()["state"] in ("sent", "waiting") and "answer" not in by_id()   # nothing shows before the re-check
    assert w.push.sent == []
    w.gate.tick()                                      # the gate's next pass: the re-check lets it go
    a = by_id()
    assert a["state"] == "answered" and a["answer"]["body"]["text"] == "Mostly free on Friday."
    assert set(a["answer"]) == {"C", "key", "op", "heads_approvers", "leaf", "index", "path", "sig", "body"}
    assert a["answer"]["leaf"]["t"] == "decision.page"                  # never the sender leaf
    pa = a["answer"]
    assert P.verify_page_leaf(pa["C"], pa["heads_approvers"], pa["op"], pa["leaf"], pa["index"], pa["path"],
                              pa["sig"], P.pub_of(w.owner.phone))
    w.gate.tick()
    w.gate.tick()
    assert len(w.push.sent) == 1
    (receipt,) = w.gate.store.q("SELECT receipt FROM ledger")
    r = json.loads(receipt[0])
    assert r["obj"]["k"] == "receipt" and r["obj"]["released_days"] == 1 and r["obj"]["person"] == "pe_dana"
    assert P.component_verify(P.pub_of(w.gate.key), "desk-gate", "receipt", r["obj"], r["sig"])
    with open(os.path.join(w.circles, "pub", "desk-gate", "key.pub")) as f:
        assert f.read() == P.pub_of(w.gate.key)
    # the text of the question is gone once it is decided
    assert w.gate.store.one("SELECT ask FROM asks WHERE id=?", (ask_id,))[0] is None
    # each ask is answered once
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask))


def test_outbound_items_come_in_desk_cores_shape_and_the_cursor_moves_on(w):
    """GET /v1/outbound answers {items: [{cursor, item}], cursor} (PROTOCOL.md §12): each item handled once, in order,
    the integer cursor kept, and anything else refused without stopping the queue."""
    auth, sess, ask_id, ask = _asked(w)
    w.core.items += [w.answer(ask_id, ask), {"type": "close", "ask": ask_id}]
    assert w.gate.poll_outbound(wait_s=0) == 2
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 1
    assert w.gate.store.kv("outbound_cursor") == "2"
    assert len(w.sender.calls) == 1
    assert w.gate.poll_outbound(wait_s=0) == 0 and len(w.sender.calls) == 1        # after the cursor: nothing again
    # a bare item (not desk-core's {cursor, item}) is refused, and the queue goes on past it
    d2, ask2 = w.ask(auth, sess, text="And on Saturday?")
    d3, ask3 = w.ask(auth, sess, text="And on Sunday?")
    real = w.core.outbound
    w.core.outbound = lambda cursor, wait_s: ([w.answer(d2["ask"], ask2),
                                               {"cursor": 4, "item": w.answer(d3["ask"], ask3)}], 4)
    w.gate.poll_outbound(wait_s=0)
    w.core.outbound = real
    delivered = dict(w.gate.store.q("SELECT id, delivered FROM asks"))
    assert delivered[d2["ask"]] == 0 and delivered[d3["ask"]] == 1
    assert w.gate.store.kv("outbound_cursor") == "4"


def test_the_outbound_round_that_takes_an_answer_lets_it_go_at_once(w):
    """The owner chose "send immediately": the round that fetched his answer releases it, not the next tick."""
    auth, sess, ask_id, ask = _asked(w)
    w.core.items += [w.answer(ask_id, ask)]
    real = w.gate.poll_outbound

    def once(*a, **k):
        w.gate.stop.set()
        return real(wait_s=0)
    w.gate.poll_outbound = once
    next(t for t in G.workers(w.gate) if t.name == "outbound").run()
    a = {a["id"]: a for a in w.gate.asks(sess)}[ask_id]
    assert a["state"] == "answered" and a["answered_at"] == int(w.clock.t * 1000)


REFUSALS = {
    "no senders' check": dict(sender=None),
    "the senders' check says no": dict(sender_no=True),
    "another asker": dict(to={"channel": "link", "asker": "as_eli", "person": "pe_dana"}),
    "another person": dict(to={"channel": "link", "asker": "as_dana", "person": "pe_eli"}),
    "another channel": dict(to={"channel": "group", "asker": "as_dana", "person": "pe_dana"}),
    "a body desk-core changed": dict(body_text="Free all week."),
    "another ask's hash": dict(page_tamper={"ask_sha256": "1" * 64}),
    "a sender leaf for another page leaf": dict(sender_tamper={"page_leaf": "2" * 64}),
    "a sender leaf for another ask": dict(sender_tamper={"ask": "ak_other"}),
    "a page leaf for another body": dict(page_tamper={"body_sha256": sha("Busy.")}),
}


@pytest.mark.parametrize("why", list(REFUSALS), ids=list(REFUSALS))
def test_the_gate_refuses_before_anything_leaves(tmp_path, why):
    kw = dict(REFUSALS[why])
    sender = None if "sender" in kw and kw.pop("sender") is None else Yes(ok=not kw.pop("sender_no", False))
    w = World(tmp_path, sender=sender if sender is not None else False)
    if sender is None:
        w.gate.sender = None
    auth, sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask, **kw))
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    assert w.gate.store.q("SELECT * FROM ledger") == []


def test_a_forged_signature_and_a_key_revoked_since_are_refused(w):
    auth, sess, ask_id, ask = _asked(w)
    forger = P.new_key()
    item = w.answer(ask_id, ask)
    item["decision"]["sig"] = P.sign_raw(forger, b"x")
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(item)
    # a decision signed by the phone, which the owner revoked before it reached the gate (a stash)
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(tablet))}",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    item = w.answer(ask_id, ask)
    w.owner.commit("approvers", "approver.revoke", "revoke:phone", {"key": P.key_id(P.pub_of(w.owner.phone))},
                   key=tablet)
    w.owner.phone = tablet
    w.accept_heads()
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(item)
    assert e.value.why == "key"


def test_nothing_is_released_while_the_marks_are_missing(tmp_path):
    w = World(tmp_path)
    auth, sess, ask_id, ask = _asked(w)
    import shutil
    shutil.rmtree(os.path.join(w.circles, "marks", "desk-gate"))
    w.clock.t += 60                                        # found missing after the heads.accept of the start
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})    # any change re-reads the chains
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "chains"


def test_a_closed_ask_gets_no_answer(w):
    auth, sess, ask_id, ask = _asked(w)
    w.clock.t += 7 * 86400 + G.SLOT_S + 1
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "closed"


def test_the_senders_check_gets_the_item_the_state_and_the_gates_own_ledger(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    ask2 = w.ask(auth, sess, text="And Saturday?")
    w.gate.accept_answer(w.answer(ask2[0]["ask"], ask2[1]))
    item, ledger, now = w.sender.calls[-1]
    assert item["ask"] == ask2[0]["ask"] and [r["ask"] for r in ledger] == [ask_id]
    assert ledger[0]["dates"] == ["2031-01-10"] and isinstance(now, int)


def test_a_rendering_the_senders_check_makes_must_equal_the_body(tmp_path):
    def other(item, state, ledger, now):
        return {"ok": True, "body": "Free on Friday."}
    w = World(tmp_path, sender=other)
    auth, sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask))


@pytest.mark.parametrize("rendered, ok", [("Mostly free on Friday.", True), ("Free all week.", False), (None, False)])
def test_a_template_body_is_the_senders_own_rendering_bound_by_the_owners_signature(tmp_path, rendered, ok):
    """desk-core need not send the text (PROTOCOL.md §12): the senders' check renders it from the signed rows, and only
    a rendering whose hash the owner signed leaves; desk-core's copy, when it sends one, must be the same text."""
    w = World(tmp_path, sender=lambda item, st, ledger, now: {"ok": True, "body": rendered})
    auth, sess, ask_id, ask = _asked(w)
    item = w.answer(ask_id, ask)
    del item["body"]
    if not ok:
        with pytest.raises(G.Refuse) as e:
            w.gate.accept_answer(item)
        assert e.value.why == "body hash"
        return
    w.gate.accept_answer(item)
    assert json.loads(w.gate.store.one("SELECT answer FROM asks WHERE id=?", (ask_id,))[0])["body"]["text"] == rendered


def test_an_owner_answer_needs_its_text_in_the_signed_leaf_and_the_leaves_one_body(w):
    auth, sess, ask_id, ask = _asked(w)
    with pytest.raises(G.Refuse) as e:                     # signed, but with no text: desk-core's copy is not enough
        w.gate.accept_answer(w.answer(ask_id, ask, kind="owner", owner_text=False))
    assert e.value.why == "body hash"
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask, sender_tamper={"body_sha256": sha("Free all week.")}))
    assert e.value.why == "body hash"
    w.gate.accept_answer(w.answer(ask_id, ask, kind="owner", text="Yes, all evening."))


# ---------------------------------------------------------------------------------------------------- the narrowing path

def test_narrowings_on_the_direct_path_stop_releases_and_are_sticky(w):
    auth, sess, ask_id, ask = _asked(w)
    stop = w.narrow("stop.all", {"on": True})
    assert w.gate.narrow(stop) == 1
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "stop.all"
    # posting it twice changes nothing; desk-core is told so it can append it
    w.gate.narrow(stop)
    w.gate.push_inbound()
    assert [i["type"] for i in w.core.got].count("narrow") == 2
    # only an in-chain lift naming it by hash undoes it
    h = P.leaf_hash(stop["leaves"][0]["leaf"]).hex()
    w.owner.commit("release", "lift.stop", "stop", {"stop": h})
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_a_revoked_asker_or_device_on_the_direct_path(w):
    auth, sess, ask_id, ask = _asked(w)
    c = w.gate.challenge("login", size=32)
    x = auth.assert_(P.unb64u(c["nonce"]))
    cookie, _ = w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana", "cred_sha256": sess["cred"]}, chain="askers"))
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert w.gate.session(cookie) is None


def test_an_approver_revoked_on_the_direct_path_signs_nothing_that_leaves(w):
    auth, sess, ask_id, ask = _asked(w)
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.accept_heads()
    w.gate.narrow(w.narrow("approver.revoke", {"key": P.key_id(P.pub_of(w.owner.phone))}, chain="approvers",
                           key=tablet))
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "key"
    doc = w.gate.approvers_doc()
    assert doc["narrowed"] and doc["narrowed"][0]["leaf"]["body"]["key"] == P.key_id(P.pub_of(w.owner.phone))


def test_a_lifted_approver_revoke_is_neither_kept_nor_served(w):
    """The #131 review's L1: once an in-chain lift.stop names a direct-path approver.revoke, the gate takes the key's
    answers again and no longer serves the revoke to the page, which would refuse them for good."""
    auth, sess, ask_id, ask = _asked(w)
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.accept_heads()
    signed = w.narrow("approver.revoke", {"key": P.key_id(P.pub_of(w.owner.phone))}, chain="approvers", key=tablet)
    w.gate.narrow(signed)
    assert len(w.gate.approvers_doc()["narrowed"]) == 1
    w.owner.commit("release", "lift.stop", "stop", {"stop": P.leaf_hash(signed["leaves"][0]["leaf"]).hex()},
                   key=tablet)
    w.accept_heads(key=tablet)
    assert w.gate.approvers_doc()["narrowed"] == []
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_undo_before_the_slot_keeps_the_answer_in(w):
    auth, sess, ask_id, ask = _asked(w)
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.gate.narrow(w.narrow("asks.undo", {"ask": ask_id}))
    assert w.gate.store.one("SELECT delivered FROM asks WHERE id=?", (ask_id,))[0] == 0
    assert w.gate.store.q("SELECT * FROM ledger") == []
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(ask_id, ask))
    assert e.value.why == "undone"


def test_minimum_heads_refuse_older_slices(w):
    auth, sess, ask_id, ask = _asked(w)
    old = w.answer(ask_id, ask)
    w.owner.commit("release", "policy.set", "policy:ci_friends", {"circle": "ci_friends", "intents": []})
    st = w.owner.state()
    w.gate.narrow(w.narrow("heads.min", {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}}))
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(old)
    assert e.value.why == "heads.min"
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_the_narrowing_path_takes_only_narrowings_signed_by_a_valid_approver(w):
    with pytest.raises(G.Refuse):
        w.gate.narrow(w.narrow("policy.widen", {"circle": "ci_friends"}))
    with pytest.raises(G.Refuse):
        w.gate.narrow(w.narrow("auto_switch.set", {"circle": "ci_friends", "intent": "availability", "on": True}))
    assert w.gate.narrow(w.narrow("auto_switch.set", {"circle": "ci_friends", "intent": "availability",
                                                      "on": False})) == 1
    with pytest.raises(G.Refuse):
        w.gate.narrow(w.narrow("stop.all", {}, key=P.new_key()))
    s = w.narrow("stop.all", {})
    s["leaves"][0]["leaf"]["body"] = {"x": 1}
    with pytest.raises(G.Refuse):
        w.gate.narrow(s)


# ---------------------------------------------------------------------------------------------------- nonce, push

def test_the_confirmation_nonce_reaches_only_its_own_device(w):
    auth, sess, _ = w.register()
    nonce = P.b64u(os.urandom(8))
    signed = w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": sess["cred"], "nonce": nonce,
                                      "ts": int(time.time() * 1000)}, chain="askers")
    w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                   (sess["cred"], "as_dana", json.dumps({"endpoint": "https://a.push.example.test/y"}), 0))
    w.gate.handle_outbound({"type": "nonce", "signed": signed})
    got = w.gate.nonce_for(sess)
    assert got["leaf"]["body"]["nonce"] == nonce and "env" not in got
    assert P.verify_page_leaf(got["C"], got["heads_approvers"], got["op"], got["leaf"], got["index"], got["path"],
                              got["sig"], P.pub_of(w.owner.phone))
    assert len(w.push.sent) == 1                                    # "your number is ready"
    other = W.SoftAuthenticator(RP, ORIGIN)
    tok = w.invite()
    _, sess2, _ = w.register(auth=other, token=tok)
    assert w.gate.nonce_for(sess2) is None
    forged = dict(signed, sig=P.sign_raw(P.new_key(), b"x"))
    with pytest.raises(G.Refuse):
        w.gate.relay_nonce(forged)


def test_push_subscriptions_are_signed_by_the_passkey_and_only_to_named_hosts(w):
    auth, sess, _ = w.register()

    def sub(endpoint, sign_other=None):
        s = {"endpoint": endpoint, "p256dh": "BPk", "auth": "QQ"}
        c = w.gate.challenge("push", session=sess["id"])
        a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.dhash(sign_other or s)))
        return {"subscription": s, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}
    w.gate.subscribe(sess, sub("https://fcm.push.example.test/send/abc"))
    for bad in ("https://evil.example.test/x", "http://fcm.push.example.test/x", "https://push.example.test.evil/x",
                "https://fcm.push.example.test:8443/x"):
        with pytest.raises(G.Refuse):
            w.gate.subscribe(sess, sub(bad))
    with pytest.raises(G.Refuse):
        w.gate.subscribe(sess, sub("https://fcm.push.example.test/a",
                                   sign_other={"endpoint": "https://fcm.push.example.test/b", "p256dh": "BPk",
                                               "auth": "QQ"}))
    assert G.host_matches("a.push.example.test", ["*.push.example.test"])
    assert not G.host_matches("a.b.push.example.test", ["*.push.example.test"])     # one label, as desk-egress
    assert not G.host_matches("push.example.test", ["*.push.example.test"])
    assert not G.host_matches("xpush.example.test", ["*.push.example.test"])


def test_a_push_notice_is_content_free_and_goes_through_desk_egress_only(tmp_path, monkeypatch):
    cfg = G.Config(rp_id=RP, egress="desk-egress:3128", egress_bearer="t" * 43, push_hosts=["*.push.example.test"])
    seen = {}

    class Conn:
        def __init__(self, host, port, timeout):
            seen["proxy"] = (host, port)

        def set_tunnel(self, host, port, headers):
            seen["tunnel"] = (host, port, headers)

        def request(self, method, path, body, headers):
            seen["req"] = (method, path, body, headers)

        def getresponse(self):
            return type("R", (), {"status": 201, "read": lambda self, n: b""})()

        def close(self):
            pass
    monkeypatch.setattr(G.http.client, "HTTPSConnection", Conn)
    p = G.Pusher(cfg, P.new_key())
    assert p.post({"endpoint": "https://fcm.push.example.test/send/abc?x=1"})
    assert seen["proxy"] == ("desk-egress", 3128) and seen["tunnel"][:2] == ("fcm.push.example.test", 443)
    method, path, body, headers = seen["req"]
    assert method == "POST" and body == b"" and headers["Content-Length"] == "0"
    assert headers["Authorization"].startswith("vapid t=") and "Encryption" not in headers
    import base64
    assert base64.b64decode(seen["tunnel"][2]["Proxy-Authorization"].split()[1]).decode() == "desk-gate:" + "t" * 43
    assert not p.post({"endpoint": "https://evil.example.test/x"})


# ---------------------------------------------------------------------------------------------------- HTTP

@pytest.fixture
def srv(w):
    s = Server(w.gate)
    yield s
    s.close()


def test_every_v1_answer_is_json_nosniff_and_sandboxed_and_strangers_get_404(w, srv):
    for method, path in (("GET", "/v1/asks"), ("GET", "/v1/nonce"), ("POST", "/v1/asks"), ("GET", "/v1/approvers"),
                         ("GET", "/nothing"), ("POST", "/v1/push")):
        st, h, doc = srv.call(method, path, {} if method == "POST" else None)
        assert h["Content-Type"] == "application/json" and h["X-Content-Type-Options"] == "nosniff"
        assert h["Content-Security-Policy"] == "sandbox; default-src 'none'" and "Service-Worker-Allowed" not in h
    assert srv.call("GET", "/v1/asks")[0] == srv.call("GET", "/nothing")[0] == 404


def test_the_session_cookie_is_a_host_cookie(w, srv):
    auth = W.SoftAuthenticator(RP, ORIGIN)
    st, _, opt = srv.call("POST", "/v1/webauthn/register/options", {"invite": P.b64u(w.token)})
    assert st == 200 and opt["rp_id"] == RP
    reg = auth.register(P.unb64u(opt["nonce"]))
    st, h, doc = srv.call("POST", "/v1/webauthn/register", {"invite": P.b64u(w.token), "nonce": opt["nonce"], **reg})
    assert st == 200 and doc == {"asker": "as_dana"}
    cookie = h["Set-Cookie"]
    assert cookie.startswith("__Host-desk=") and "; Path=/;" in cookie and "Secure" in cookie and \
        "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Domain" not in cookie


def test_logs_carry_no_question_answer_token_or_query(w, srv):
    canary = "CANARY-Q-7f3a"
    auth = W.SoftAuthenticator(RP, ORIGIN)
    err = io.StringIO()
    with redirect_stderr(err):
        st, _, opt = srv.call("POST", "/v1/webauthn/register/options", {"invite": P.b64u(w.token)})
        reg = auth.register(P.unb64u(opt["nonce"]))
        st, h, _ = srv.call("POST", "/v1/webauthn/register", {"invite": P.b64u(w.token), "nonce": opt["nonce"], **reg})
        cookie = h["Set-Cookie"].split(";")[0].split("=", 1)[1]
        st, _, c = srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)
        ask = {"text": f"Is {canary} free?", "owner_only": False, "lang": "en", "tz": "UTC"}
        a = auth.assert_(P.webauthn_challenge(c["gate_nonce"], c["ts"], P.ask_sha256(ask)))
        st, _, doc = srv.call("POST", "/v1/asks", {"ask": ask, "assertion": {**a, "gate_nonce": c["gate_nonce"],
                                                                             "ts": c["ts"]}}, cookie=cookie)
        assert st == 200
        srv.call("GET", f"/v1/asks?secret={canary}", cookie=cookie)
        w.gate.accept_answer(w.answer(doc["ask"], ask, text=f"Yes {canary}."))
        w.gate.push_inbound()
        w.gate.tick()
    out = err.getvalue()
    assert canary not in out and P.b64u(w.token) not in out and cookie not in out and "secret" not in out
    assert "POST /v1/asks 200" in out


def test_the_holding_reply_comes_after_two_to_three_seconds_whatever_happens(w, srv):
    auth = W.SoftAuthenticator(RP, ORIGIN)
    _, _, opt = srv.call("POST", "/v1/webauthn/register/options", {"invite": P.b64u(w.token)})
    reg = auth.register(P.unb64u(opt["nonce"]))
    _, h, _ = srv.call("POST", "/v1/webauthn/register", {"invite": P.b64u(w.token), "nonce": opt["nonce"], **reg})
    cookie = h["Set-Cookie"].split(";")[0].split("=", 1)[1]
    times = []
    for good in (True, False):
        _, _, c = srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)
        ask = {"text": "Free on Friday?", "owner_only": False, "lang": "en", "tz": "UTC"}
        a = auth.assert_(P.webauthn_challenge(c["gate_nonce"], c["ts"], P.ask_sha256(ask if good else
                                                                                         {**ask, "owner_only": True})))
        t0 = time.monotonic()
        st, _, doc = srv.call("POST", "/v1/asks", {"ask": ask, "assertion": {**a, "gate_nonce": c["gate_nonce"],
                                                                             "ts": c["ts"]}}, cookie=cookie)
        times.append(time.monotonic() - t0)
        assert (st == 200) == good
    assert all(G.HOLD_S <= t < G.HOLD_S + G.JITTER_S + 0.5 for t in times), times


def test_a_re_invite_signed_after_a_direct_path_revoke_lets_the_asker_back(w):
    """A revoke of the whole asker on the direct path holds until the owner signs a re-invite of that asker after it,
    as the chain's own revoke does (review P1): before, the new invite was used up and no session ever worked."""
    _, _, cookie = w.register()
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana"}, chain="askers", obj="as_dana"))
    assert w.gate.session(cookie) is None
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana"})
    w.owner.now_ms += 60_000                                       # the owner re-invites her a minute later
    w.clock.t += 60
    tok = w.invite(asker="as_dana", person="pe_dana")
    _, sess, cookie2 = w.register(token=tok)
    assert sess is not None and sess["asker"] == "as_dana" and w.gate.session(cookie) is None


def test_a_re_invite_signed_before_the_revoke_lifts_nothing(w):
    """The order is the owner's signed one: an invite he signed before the revoke never undoes it (and is not used
    up trying), and a narrowing kept by a store from before the gate kept its time is never lifted."""
    _, _, cookie = w.register()                                    # before the re-invite: it cuts off w.token
    tok = w.invite(asker="as_dana", person="pe_dana")              # signed at now_ms
    w.owner.now_ms += 60_000
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana"}, chain="askers", obj="as_dana"))
    w.clock.t += 60
    with pytest.raises(G.Refuse) as e:
        w.register(token=tok)
    assert e.value.why == "link" and w.gate.session(cookie) is None
    assert w.gate.invite(P.b64u(tok)) is not None                  # refused before it was used up
    w.gate.store.q("UPDATE narrow SET ts=NULL")                     # a row from an older store
    w.owner.now_ms += 60_000
    w.clock.t += 60
    with pytest.raises(G.Refuse):
        w.register(token=w.invite(asker="as_dana", person="pe_dana"))


def test_after_a_revoke_and_a_re_invite_only_new_devices_act(w):
    """fold() lets a re-invite lift the chain's revoke of a whole asker, but only for devices that come after it: one
    the chain named before the revoke, one it named while she was revoked (a stray pending), and one the gate had
    registered before the revoke stay cut off; a device from the new invite works."""
    w.owner.now_ms = int(w.clock.t * 1000) - 60_000          # the owner's clock a minute behind the gate's
    _, named, c_named = w.register()
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": named["cred"]})
    tok2 = w.invite(asker="as_dana", person="pe_dana")
    _, local, c_local = w.register(token=tok2)                # registered at the gate, never named in the chain
    tok3 = w.invite(asker="as_dana", person="pe_dana")
    _, stray, c_stray = w.register(token=tok3)
    w.clock.t += 600
    w.owner.now_ms = int(w.clock.t * 1000)
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana"})
    w.owner.now_ms += 1000
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": stray["cred"]})
    w.clock.t += 600
    w.owner.now_ms = int(w.clock.t * 1000)
    tok = w.invite(asker="as_dana", person="pe_dana")
    w.clock.t += 60
    _, fresh, _ = w.register(token=tok)
    assert fresh is not None
    v = w.gate.view()
    assert named["cred"] in v.revoked_creds and stray["cred"] in v.revoked_creds
    assert w.gate.session(c_named) is None and w.gate.session(c_stray) is None and w.gate.session(c_local) is None


def test_the_chain_keeps_its_cut_off_devices_whatever_the_clocks(w):
    """With the owner's clock an hour behind the gate's, the signed times cannot order a device against the revoke;
    the chain still can: a device it named before the revoke, or while she was revoked, never acts again."""
    w.owner.now_ms = int(w.clock.t * 1000) - 3_600_000
    _, named, c_named = w.register()
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": named["cred"]})
    _, stray, c_stray = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    w.owner.now_ms += 1000
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana"})
    w.owner.now_ms += 1000
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": stray["cred"]})
    w.owner.now_ms += 1000
    w.owner.commit("askers", "asker.invite", "as_dana",
                   {"asker": "as_dana", "person": "pe_dana", "token_sha256": "0" * 64, "fingerprint": ""})
    assert w.gate.session(c_named) is None and w.gate.session(c_stray) is None


def test_a_confirm_counts_only_after_the_devices_nonce(w):
    """The owner confirms a device by the code its nonce makes: an asker.confirm with no asker.nonce before it for
    that device confirms nothing (fail closed). One under another asker names the device for two askers, which
    revokes it under both (tests/test_frontdesk_gate_batch.py)."""
    _, sess, _ = w.register()
    cred = sess["cred"]
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    w.owner.commit("askers", "asker.confirm", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    assert ("as_dana", cred) not in w.gate.view().confirmed
    w.owner.commit("askers", "asker.nonce", "as_dana", {"asker": "as_dana", "cred_sha256": cred,
                                                              "nonce": P.b64u(os.urandom(8)), "ts": 1})
    w.owner.commit("askers", "asker.confirm", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    assert ("as_dana", cred) in w.gate.view().confirmed


@pytest.mark.parametrize("on", ["missing", "yes", "no", None, 1, 0])
def test_a_suspend_whose_on_is_not_a_boolean_changes_nothing(w, on):
    """`on` must be true or false; any other asker.suspend changes nothing, held or not."""
    body = {"asker": "as_dana"} if on == "missing" else {"asker": "as_dana", "on": on}
    w.owner.commit("askers", "asker.suspend", "as_dana", body)
    assert "as_dana" not in w.gate.view().suspended_askers
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    w.owner.commit("askers", "asker.suspend", "as_dana", body)
    assert "as_dana" in w.gate.view().suspended_askers
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": False})
    assert "as_dana" not in w.gate.view().suspended_askers


def test_a_device_the_owner_has_not_confirmed_sees_only_its_own_asks(w):
    """Every device of an asker may ask; only one the owner confirmed in the chain reads her other devices' asks and
    answers. So a device the chain never named (one a re-invite could revive by the clocks alone) reads nothing more."""
    auth, sess, _ = w.register()
    first, _ = w.ask(auth, sess)
    auth2, sess2, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    second, _ = w.ask(auth2, sess2, text="And on Saturday?")
    assert [a["id"] for a in w.gate.asks(sess2)] == [second["ask"]]
    assert [a["id"] for a in w.gate.asks(sess)] == [first["ask"]]
    w.owner.commit("askers", "asker.nonce", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"],
                                                              "nonce": P.b64u(os.urandom(8)), "ts": 1})
    w.owner.commit("askers", "asker.confirm", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"]})
    assert [a["id"] for a in w.gate.asks(sess)] == [first["ask"], second["ask"]]
    assert [a["id"] for a in w.gate.asks(sess2)] == [second["ask"]]


def test_a_store_from_before_keeps_its_narrowings_and_gains_their_time(tmp_path):
    import sqlite3
    path = tmp_path / "old" / "gate.sqlite"
    path.parent.mkdir()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE narrow (hash TEXT PRIMARY KEY, op TEXT NOT NULL, body TEXT NOT NULL, page TEXT NOT NULL, "
               "at REAL NOT NULL)")
    db.execute("INSERT INTO narrow VALUES('h', 'asker.revoke', '{\"asker\": \"as_dana\"}', '{}', 1.0)")
    db.commit()
    db.close()
    st = G.Store(str(path))
    assert st.q("SELECT hash, ts FROM narrow") == [("h", None)]


def test_a_device_revoke_holds_through_a_re_invite(w):
    auth, sess, cookie = w.register()
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana", "cred_sha256": sess["cred"]}, chain="askers",
                           obj="as_dana"))
    assert w.gate.session(cookie) is None
    w.owner.now_ms += 60_000
    w.clock.t += 60
    w.invite(asker="as_dana", person="pe_dana")
    assert w.gate.session(cookie) is None and w.gate.narrowed_out("as_dana", sess["cred"])


def test_strangers_starting_sign_ins_never_lock_out_signed_in_askers(w, srv, monkeypatch):
    """Anyone may ask for a sign-in challenge. A flood of them only pushes the oldest out of their own table: the
    newest still signs in, and a signed-in asker's ask and subscription challenges are untouched (review P7)."""
    monkeypatch.setattr(G, "OPEN_CHALLENGES", 50)
    auth, sess, cookie = w.register()
    first = w.gate.challenge("login", size=32)["nonce"]
    for _ in range(60):
        st, _, doc = srv.call("POST", "/v1/webauthn/login/options", {"x": 1})
        assert st == 200
    assert len(w.gate._open_challenges) == 50 and first not in w.gate._open_challenges
    assert w.gate.take_challenge(first, "login") is None                      # the oldest went first
    x = auth.assert_(P.unb64u(doc["nonce"]))                                  # the newest still works
    assert w.gate.login({"id": x["cred"], "nonce": doc["nonce"], **x})[1] == "as_dana"
    st, _, c = srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)
    assert st == 200 and c["gate_nonce"] in w.gate._challenges


def test_a_full_table_of_signed_in_challenges_answers_busy(w, srv, monkeypatch):
    """Only sessions fill it, each within RATE_MAX; were it full, the asker still gets an answer: 503 `busy`."""
    monkeypatch.setattr(G, "SIGNED_IN_CHALLENGES", 3)
    _, sess, cookie = w.register()
    got = [srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)[0] for _ in range(4)]
    assert got == [200, 200, 200, 503]
    assert srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)[2] == {"error": "busy"}
    w.clock.t += G.CHALLENGE_TTL_S + 1                                         # expired ones leave
    assert srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)[0] == 200


def test_the_approvers_doc_is_for_signed_in_askers_only(w, srv):
    """The doc names the owner and carries his chain: a stranger, or a cookie no session has, gets the same 404 (status,
    body and headers) as any unknown path, and the doc comes only with a session (CIRCLES.md §7.1 step 1)."""
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    unknown = srv.call("GET", "/nothing")
    for cookie in (None, "x" * 43):
        st, h, doc = srv.call("GET", "/v1/approvers", cookie=cookie)
        assert (st, doc) == (unknown[0], unknown[2]) == (404, {"error": "not_found"})
        assert {k: v for k, v in h.items() if k != "Date"} == {k: v for k, v in unknown[1].items() if k != "Date"}
    auth = W.SoftAuthenticator(RP, ORIGIN)
    _, _, opt = srv.call("POST", "/v1/webauthn/register/options", {"invite": P.b64u(w.token)})
    reg = auth.register(P.unb64u(opt["nonce"]))
    _, h, _ = srv.call("POST", "/v1/webauthn/register", {"invite": P.b64u(w.token), "nonce": opt["nonce"], **reg})
    st, _, doc = srv.call("GET", "/v1/approvers", cookie=h["Set-Cookie"].split(";")[0].split("=", 1)[1])
    assert st == 200 and {x["leaf"]["op"] for x in doc["words"]} == {"owner.name"}


def test_approvers_doc_holds_the_genesis_the_chain_and_the_signed_words(w):
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    w.owner.commit("release", "wording.set", "wording:en", {"lang": "en", "templates": {"holding": "One moment."}})
    doc = w.gate.approvers_doc()
    assert P.hx(P.unb64u(doc["genesis"])) == w.owner.state().fingerprint
    assert {x["leaf"]["op"] for x in doc["words"]} == {"owner.name", "wording.set"}
    for x in doc["words"]:
        assert "env" not in x and P.verify_page_leaf(x["C"], x["heads_approvers"], x["op"], x["leaf"], x["index"],
                                                     x["path"], x["sig"], P.pub_of(w.owner.phone))


def _walk(v, out):
    """Every dict a served value holds, base64url dCBOR included (the genesis and the records)."""
    if isinstance(v, dict):
        out.append(v)
        for x in v.values():
            _walk(x, out)
    elif isinstance(v, list):
        for x in v:
            _walk(x, out)
    elif isinstance(v, str) and len(v) > 8:
        try:
            _walk(P.dcbor_decode(P.unb64u(v)), out)
        except (P.ProtoError, ValueError, TypeError, IndexError):
            pass
    return out


def test_approvers_doc_serves_the_committed_forms_and_no_time(w):
    """PROTOCOL.md §4: the page gets the committed genesis and committed records, whose hashes are the fingerprint and
    the heads; no field of the owner's envelope or of the genesis's opening (when, how often) reaches it."""
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(tablet))}",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.owner.commit("approvers", "approver.revoke", "revoke:tablet", {"key": P.key_id(P.pub_of(tablet))})
    tablet2 = P.new_key()
    w.owner.commit("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(tablet2))}",
                   {"key": P.key_id(P.pub_of(tablet2)), "pub": P.pub_of(tablet2), "kind": "hardware"})
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    # a live key revoked on the direct path (a revoked one again is refused, as the chain refuses it)
    w.gate.narrow(w.narrow("approver.revoke", {"key": P.key_id(P.pub_of(tablet2))}, chain="approvers",
                           obj="revoke:tablet2"), forward=False)
    st = w.owner.state()
    doc = w.gate.approvers_doc()
    assert len(doc["narrowed"]) == 1
    raw = P.unb64u(doc["genesis"])
    assert P.dcbor_decode(raw) == P.genesis_committed(st.genesis) and P.hx(raw) == st.fingerprint
    assert len(doc["records"]) == len(st.records["approvers"]) == 3
    prev = st.fingerprint
    for rec, served in zip(st.records["approvers"], doc["records"]):
        with open(G.CH.record_path(w.circles, "approvers", rec.seq), "rb") as f:
            assert P.dcbor_decode(P.unb64u(served)) == G.CH.committed(P.dcbor_decode(f.read()))
        assert P.hx(P.unb64u(served)) == rec.hash and P.dcbor_decode(P.unb64u(served))["prev"] == prev
        prev = rec.hash
    # what C hides: the envelope's fields not in the committed form, and the genesis's opening; but a salt, which
    # every leaf has of its own
    opening = ((set(st.records["approvers"][0].env) - {"key", "op", "heads"})
               | (set(st.genesis) - set(P.dcbor_decode(raw)))) - {"salt"}
    assert opening >= {"ts", "ctr", "nonce", "id"}
    seen = _walk(doc, [])
    assert len(seen) > 10 and not [d for d in seen if opening & set(d) or "env" in d]


def test_the_gate_mounts_no_changes_log_and_never_reads_it(w):
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    os.makedirs(os.path.join(w.circles, "log", "changes"), exist_ok=True)
    with open(os.path.join(w.circles, "log", "changes", "0000000001.cbor"), "wb") as f:
        f.write(b"garbage")
    w.gate._view.sig = ()
    assert w.gate.view().state is not None and w.gate.view().marks_ok


def test_the_nonce_in_the_askers_chain_reaches_the_page_without_a_relay(w):
    auth, sess, _ = w.register()
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"]})
    w.owner.commit("askers", "asker.nonce", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"],
                                                              "nonce": P.b64u(os.urandom(8)), "ts": 1})
    got = w.gate.nonce_for(sess)
    assert got["leaf"]["op"] == "asker.nonce" and P.verify_page_leaf(
        got["C"], got["heads_approvers"], got["op"], got["leaf"], got["index"], got["path"], got["sig"],
        P.pub_of(w.owner.phone))


def test_a_stop_desk_core_appended_is_lifted_by_its_record_hash(w):
    auth, sess, ask_id, ask = _asked(w)
    rec = w.owner.commit("release", "stop.all", "stop", {"on": True})
    stop = {"env": rec.env, "leaves": [{"leaf": rec.leaf, "index": rec.index, "path": rec.path}], "sig": rec.sig}
    w.gate.narrow(stop)
    with pytest.raises(G.Refuse):
        w.gate.accept_answer(w.answer(ask_id, ask))
    w.owner.commit("release", "lift.stop", "stop", {"stop": rec.hash})
    w.gate.accept_answer(w.answer(ask_id, ask))


def test_a_suspended_asker_is_held_and_never_shown_it(w):
    """asker.suspend (a registry merge or split, a reset, a quiet thief) holds the asker; it does not revoke her
    (review P8). She stays signed in, asks and gets the holding reply, and keeps the answers already delivered. A new
    answer is refused (asker_suspended, a hold) at the fetch and again at its release, so her ask reads like any ask not yet
    answered. Once lifted, answers go out again."""
    auth, sess, cookie = w.register(named=True)
    doc, ask = w.ask(auth, sess)
    done = doc["ask"]
    w.gate.accept_answer(w.answer(done, ask))
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (done,))[0] + 1
    w.gate.tick()
    doc, ask2 = w.ask(auth, sess, text="And on Saturday?")
    held = doc["ask"]
    w.gate.accept_answer(w.answer(held, ask2))                    # fetched before the suspension: due at once
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    assert w.gate.session(cookie) is not None
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (held,))[0] + 1
    w.gate.tick()                                                 # the release's re-check refuses it
    page = {a["id"]: a for a in w.gate.asks(sess)}
    assert page[done]["state"] == "answered" and page[held]["state"] in ("sent", "waiting")
    doc, ask3 = w.ask(auth, sess, text="Free on Sunday?")         # she can still ask
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_answer(w.answer(doc["ask"], ask3))
    assert e.value.why == "suspended" and G.notice_code(e.value) == "asker_suspended"
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": False})
    w.gate.accept_answer(w.answer(doc["ask"], ask3))


def test_a_suspended_asker_signs_in_and_registers(w):
    """Nothing on the page tells a suspended asker apart: sign-in works, and so does a new device's invite."""
    auth, sess, _ = w.register()
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    c = w.gate.challenge("login", size=32)
    x = auth.assert_(P.unb64u(c["nonce"]))
    cookie, _ = w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    assert w.gate.session(cookie) is not None
    _, sess2, _ = w.register(token=w.invite(asker="as_dana", person="pe_dana"))
    assert sess2 is not None


def test_an_assertion_names_this_sessions_own_device(w):
    auth, sess, _ = w.register()
    c = w.gate.challenge("ask", session=sess["id"])
    ask = {"text": "Free on Monday?", "owner_only": False, "lang": "en", "tz": "UTC"}
    a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.ask_sha256(ask)))
    with pytest.raises(G.Refuse):                  # signed by this device, labelled as another one's credential
        w.gate.ask(sess, {"ask": ask, "assertion": {**a, "cred": P.b64u(os.urandom(32)), "gate_nonce": c["nonce"],
                                                    "ts": c["ts"]}})


def test_an_answer_the_owner_sends_a_second_after_the_ask_leaves_then(w):
    auth, sess, ask_id, ask = _asked(w)
    w.clock.t += 1
    w.gate.accept_answer(w.answer(ask_id, ask))
    assert w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] == w.clock.t
    w.gate.push_inbound()
    assert [i["slot_at"] for i in w.core.got if i.get("type") == "slot"] == [int(w.clock.t * 1000)]


# ── the asker host: no host, no desk-gate; the origin is https:// and the host, nothing else ──
def test_without_an_asker_host_desk_gate_does_not_start(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(G, "serve", lambda g: started.append(g))
    monkeypatch.setattr(G, "Gate", lambda cfg: started.append(cfg))
    monkeypatch.setenv("DESK_QUEUE_DIR", str(tmp_path))
    (tmp_path / "heartbeat").write_text("1")
    for value in (None, "", "   "):
        if value is None:
            monkeypatch.delenv("DESK_ASKER_HOST", raising=False)
        else:
            monkeypatch.setenv("DESK_ASKER_HOST", value)
        err = io.StringIO()
        with redirect_stderr(err):
            assert G.main([]) != 0, value
            assert G.main(["--check"]) != 0, value        # the healthcheck shows it too, heartbeat or not
        assert "no asker host" in err.getvalue()
    assert started == []


def test_an_asker_host_with_a_scheme_port_path_or_junk_is_refused(monkeypatch):
    monkeypatch.setattr(G, "Gate", lambda cfg: pytest.fail("desk-gate started with a bad asker host"))
    for bad in ("https://ask.example.test", "ask.example.test:443", "ask.example.test/v1", "ask.example.test.",
                "Ask.Example.Test", "ask.example.test?x=1", "ask.example.test#x", "ask..example.test",
                "-ask.example.test", "ask_example.test", "ask", "ask.example.test x", "user@ask.example.test"):
        monkeypatch.setenv("DESK_ASKER_HOST", bad)
        assert G.asker_host_problem() != "", bad
        assert G.Config.from_env({"DESK_ASKER_HOST": bad}).rp_id == "", bad
        with redirect_stderr(io.StringIO()):
            assert G.main([]) != 0, bad
    for good in ("ask.example.test", "a-1.b2.example.org"):
        assert G.asker_host_problem({"DESK_ASKER_HOST": good}) == "", good
        assert G.Config.from_env({"DESK_ASKER_HOST": good}).rp_id == good


def test_the_origin_is_https_and_the_asker_host_and_nothing_else():
    cfg = G.Config.from_env({"DESK_ASKER_HOST": "ask.example.test", "DESK_ASKER_ORIGIN": "https://other.example.org"})
    assert (cfg.rp_id, cfg.origin) == ("ask.example.test", "https://ask.example.test")
    assert G.Config.from_env({}).origin == ""
