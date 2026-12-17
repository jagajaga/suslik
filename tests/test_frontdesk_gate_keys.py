# SPDX-License-Identifier: AGPL-3.0-only
"""One passkey is one asker's (docs/CIRCLES.md §9.1, §14.2 "Who may read what"; the #131 review's H1). A registration
proves no private key (attestation is not used), so an asker can register a key she already holds, confirmed for
herself, under another asker's intercepted link. desk-gate refuses that key there, whether it holds it or the chain
names it; the chain naming one key for two askers cuts it off for both; and a device is confirmed for its asker, never
as a bare key, at every place that reads it: the asks, the nonce and the session. Invented askers and keys only."""
import os

import pytest

import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, Server, World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def _confirm(w, asker, cred):
    for op in ("asker.pending", "asker.nonce", "asker.confirm"):
        body = {"asker": asker, "cred_sha256": cred}
        if op == "asker.nonce":
            body.update(nonce=P.b64u(os.urandom(8)), ts=1)
        w.owner.commit("askers", op, asker, body)


def _answered(w, auth, sess, text="Are you free on Friday?"):
    doc, ask = w.ask(auth, sess, text=text)
    w.gate.accept_answer(w.answer(doc["ask"], ask, text="Mostly free on Friday."))
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (doc["ask"],))[0] + 1
    w.gate.tick()
    return doc["ask"]


def test_a_key_confirmed_for_one_asker_is_refused_under_anothers_intercepted_link(w):
    """The review's probe: Eli, confirmed with her own passkey, registers that key with a new credential id under
    Dana's 'Send again' link. Refused, and the link stays usable for Dana's own new device."""
    d_auth, d_sess, _ = w.register()
    _confirm(w, "as_dana", d_sess["cred"])
    _answered(w, d_auth, d_sess)
    e_auth, e_sess, _ = w.register(token=w.invite(asker="as_eli", person="pe_eli"))
    _confirm(w, "as_eli", e_sess["cred"])
    again = w.invite(asker="as_dana", person="pe_dana")
    e_auth.cred_id = os.urandom(32)
    with pytest.raises(G.Refuse, match="link"):
        w.register(auth=e_auth, token=again)
    assert w.gate.store.one("SELECT COUNT(*) FROM creds WHERE asker='as_dana'")[0] == 1
    assert w.register(token=again)[1]["asker"] == "as_dana"


def test_a_key_the_gate_holds_for_another_asker_is_refused_before_the_chain_names_it(w):
    e_auth, _, _ = w.register(token=w.invite(asker="as_eli", person="pe_eli"))
    e_auth.cred_id = os.urandom(32)
    with pytest.raises(G.Refuse, match="link"):
        w.register(auth=e_auth)


def test_a_key_the_chain_names_for_another_asker_is_refused_though_the_gate_never_held_it(w):
    other = W.SoftAuthenticator(RP, ORIGIN)
    w.owner.commit("askers", "asker.pending", "as_eli", {"asker": "as_eli", "cred_sha256": W.cred_sha256(other.sec1)})
    with pytest.raises(G.Refuse, match="link"):
        w.register(auth=other)
    assert w.register()[1]["asker"] == "as_dana"


def test_a_key_the_chain_names_for_two_askers_is_cut_off_for_both(w):
    auth, sess, cookie = w.register()
    w.owner.commit("askers", "asker.pending", "as_dana", {"asker": "as_dana", "cred_sha256": sess["cred"]})
    assert w.gate.session(cookie) is not None
    w.owner.commit("askers", "asker.pending", "as_eli", {"asker": "as_eli", "cred_sha256": sess["cred"]})
    v = w.gate.view()
    assert sess["cred"] in v.revoked_creds and w.gate.session(cookie) is None


def test_a_device_is_confirmed_for_its_asker_only_wherever_it_is_read(w):
    """A key confirmed for Eli, held for Dana too (a store from before this check, or two gates): Dana's device reads
    as not confirmed everywhere. It gets the nonce relayed for it, sees only the asks it sent, and the session says so."""
    d_auth, d_sess, _ = w.register()
    _confirm(w, "as_dana", d_sess["cred"])
    theirs = _answered(w, d_auth, d_sess)
    e_auth, e_sess, _ = w.register(token=w.invite(asker="as_eli", person="pe_eli"))
    _confirm(w, "as_eli", e_sess["cred"])
    # the same key as Dana's second device, written as a gate from before the check would have
    cid = P.b64u(os.urandom(32))
    w.gate.store.q("INSERT INTO creds(cred_id, cred, asker, pub, at, genesis) VALUES(?,?,?,?,?,?)",
                   (cid, e_sess["cred"], "as_dana", P.b64u(e_auth.sec1), w.clock(), w.gate.view().state.fingerprint))
    # the owner's app relays Dana a nonce for that device on the direct path (the chain naming it for Dana as well
    # would revoke it under both: test_frontdesk_gate_batch.py)
    w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": e_sess["cred"],
                                                "nonce": P.b64u(os.urandom(8)), "ts": 2}, chain="askers"))
    cookie = w.gate.new_session("as_dana", cid)
    sess = w.gate.session(cookie)
    assert sess["asker"] == "as_dana" and ("as_eli", e_sess["cred"]) in w.gate.view().confirmed
    assert w.gate.nonce_for(sess)["leaf"]["body"]["asker"] == "as_dana"
    assert theirs not in {a["id"] for a in w.gate.asks(sess)}
    srv = Server(w.gate)
    try:
        _, _, s = srv.call("GET", "/v1/session", cookie=cookie)
    finally:
        srv.close()
    assert s["device"] == "registered"


def test_a_passkey_from_a_store_that_kept_no_genesis_reads_as_from_before_a_reset(w):
    """A store from before desk-gate kept each passkey's genesis gains the column empty: which genesis the passkey
    registered under is unknown, so it is cut off as after a reset, and its asker registers a fresh one (PROTOCOL §12)."""
    auth, sess, cookie = w.register()
    assert w.gate.session(cookie) is not None
    w.gate.store.q("UPDATE creds SET genesis=NULL WHERE cred_id=?", (sess["cred_id"],))
    assert w.gate.session(cookie) is None
    _, _, fresh = w.register(token=w.invite("as_dana", "pe_dana"))
    assert w.gate.session(fresh)["asker"] == "as_dana"
