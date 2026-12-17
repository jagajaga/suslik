# SPDX-License-Identifier: AGPL-3.0-only
"""A change signed inside a batch of decisions (`asks.decide`) is on its chain and applied by no reader (PROTOCOL.md
§3; the #131 review's M1): not by desk-gate's fold, not by its automatic answers' switches, and not on the direct
narrowing path, where the owner's app posts envelopes itself. Invented owner, askers and keys only."""
import os

import pytest

import chains as CH
import gate as G
import proto as P
from gate_kit import AutoYes, Server, World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def _batch(w, chain, op, obj, body):
    """One change leaf in an envelope signed as a batch of decisions, appended to its chain as desk-core would."""
    signed = w.owner.sign(P.DECIDE_BATCH, [w.owner.change(chain, op, obj, body)])
    CH.append(w.circles, signed)
    assert w.owner.state().records[chain][-1].in_batch
    return signed


def test_a_confirm_signed_in_a_batch_confirms_nothing(w):
    _, sess, _ = w.register()
    cred = sess["cred"]
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    w.owner.commit("askers", "asker.nonce", "as_dana", {"asker": "as_dana", "cred_sha256": cred,
                                                        "nonce": P.b64u(os.urandom(8)), "ts": 1})
    _batch(w, "askers", "asker.confirm", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    assert ("as_dana", cred) not in w.gate.view().confirmed
    w.owner.commit("askers", "asker.confirm", "as_dana", {"asker": "as_dana", "cred_sha256": cred})
    assert ("as_dana", cred) in w.gate.view().confirmed


def test_a_lift_signed_in_a_batch_lifts_no_stop(w):
    stop = w.narrow("stop.all", {"on": True})
    w.gate.narrow(stop)
    h = P.leaf_hash(stop["leaves"][0]["leaf"]).hex()
    _batch(w, "release", "lift.stop", "stop", {"stop": h})
    assert w.gate.narrowings("stop.all")
    w.owner.commit("release", "lift.stop", "stop", {"stop": h})
    assert not w.gate.narrowings("stop.all")


def test_an_undo_signed_in_a_batch_takes_nothing_back(w):
    """Nor does it count as the place in the chain a direct undo waits for."""
    item = w.answer("ak_1", {"text": "Are you free?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"})
    _batch(w, "release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    assert not w.gate.undone(item, w.gate.view())
    assert not w.gate.undone({"type": "auto", "ask": "ak_1"}, w.gate.view())        # which any undo of its ask stops
    assert CH.undo_seq(w.gate.view().state, "ak_1") == 0


def test_a_switch_signed_in_a_batch_turns_no_automatic_answer_on(tmp_path):
    w = World(tmp_path, sender=AutoYes())
    auth, sess, _ = w.register()
    ask_id = w.ask(auth, sess)[0]["ask"]
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    on = w.switch()
    # signed later, in a batch: neither the switch the answer names nor one that makes the real one older
    _batch(w, "release", "auto_switch.set", "auto:ci_friends:availability",
           {"circle": "ci_friends", "intent": "availability", "on": True})
    sw = w.owner.state().records["release"][-1].hash
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(w.auto(ask_id, [sw], w.moment()))
    assert e.value.why == "auto_off"
    w.gate.accept_auto(w.auto(ask_id, [on], w.moment()))


def test_the_narrowing_path_refuses_an_approver_revoke_signed_in_a_batch(w):
    """POST /v1/narrow with an approver.revoke the owner's phone signed inside a batch of decisions: refused, and the
    key still signs; the same revoke signed on its own is taken."""
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": P.key_id(P.pub_of(tablet)), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.accept_heads()
    body = {"key": P.key_id(P.pub_of(tablet))}
    leaf = w.owner.change("approvers", "approver.revoke", "approver:tablet", body)
    batched = P.sign_envelope(w.owner.phone, w.owner.envelope(P.DECIDE_BATCH), [leaf])
    srv = Server(w.gate)
    try:
        st, _, doc = srv.call("POST", "/v1/narrow", {"signed": batched})
        assert st == 400 and w.gate.narrowings() == [] and w.gate.approvers_doc()["narrowed"] == []
        st, _, doc = srv.call("POST", "/v1/narrow", {"signed": w.narrow("approver.revoke", body, chain="approvers")})
        assert st == 202 and doc == {"applied": 1}
    finally:
        srv.close()
    assert w.gate.narrow_revoked_keys() == {body["key"]}


@pytest.mark.parametrize("op", ["asker.pending", "asker.nonce", "asker.confirm"])
def test_a_key_named_for_two_askers_is_refused_for_both(w, op):
    """The fold's rule every reader shares (askers-fold.json): a device pending under as_lee and then named under
    as_kim, by a pending, a nonce or a confirm, is revoked under both, and neither asker's session on it works."""
    auth, sess_lee, cookie_lee = w.register(token=w.invite(asker="as_lee", person="pe_lee"))
    cred = sess_lee["cred"]
    w.invite(asker="as_kim", person="pe_kim")
    cid = P.b64u(os.urandom(32))
    w.gate.store.q("INSERT INTO creds(cred_id, cred, asker, pub, at, genesis) VALUES(?,?,?,?,?,?)",
                   (cid, cred, "as_kim", P.b64u(auth.sec1), w.clock(), w.gate.view().state.fingerprint))
    cookie_kim = w.gate.new_session("as_kim", cid)
    w.owner.commit("askers", "asker.pending", "as_lee", {"asker": "as_lee", "cred_sha256": cred})
    assert w.gate.session(cookie_lee) and w.gate.session(cookie_kim)
    w.owner.commit("askers", op, "as_kim", {"asker": "as_kim", "cred_sha256": cred,
                                           **({"nonce": P.b64u(os.urandom(8)), "ts": 1} if op == "asker.nonce" else {})})
    v = w.gate.view()
    assert v.shared == {cred: {"as_lee", "as_kim"}} and cred in v.revoked_creds
    assert w.gate.session(cookie_lee) is None and w.gate.session(cookie_kim) is None
