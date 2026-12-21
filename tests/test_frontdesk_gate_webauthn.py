# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate's WebAuthn checks (frontdesk/webauthn.py; PROTOCOL.md §7), each on its own: every ceremony here is signed
correctly by the authenticator's own key over exactly the bytes it carries, and is well formed except for the one
thing under test, so only that check can refuse it. A clean copy of each is accepted first. Invented keys only."""
import hashlib
import json
import os
import struct
import sys

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "frontdesk")]
import proto as P  # noqa: E402
import webauthn as W  # noqa: E402

RP, ORIGIN = "ask.example.test", "https://ask.example.test"
CHAL = bytes(range(32))


def client_data(kind, **over):
    cd = {"type": kind, "challenge": P.b64u(CHAL), "origin": ORIGIN, "crossOrigin": False, **over}
    return json.dumps({k: v for k, v in cd.items() if v is not None}, separators=(",", ":")).encode()


def cose(key, crv=W.COSE_P256, x=None, y=None):
    n = key.public_key().public_numbers()
    return W._cbor_map({1: W.COSE_EC2, 3: W.COSE_ES256, -1: crv, -2: x or n.x.to_bytes(32, "big"),
                        -3: y or n.y.to_bytes(32, "big")})


def attested(cred_id, key_cose):
    return bytes(16) + struct.pack(">H", len(cred_id)) + cred_id + key_cose


def auth_data(flags, tail=b"", count=1):
    return hashlib.sha256(RP.encode()).digest() + bytes([flags]) + struct.pack(">I", count) + tail


UPUV = W.FLAG_UP | W.FLAG_UV


def registration(cd=None, flags=UPUV | W.FLAG_AT, key_cose=None, tail=b""):
    key = ec.generate_private_key(ec.SECP256R1())
    ad = auth_data(flags, attested(os.urandom(32), key_cose or cose(key)) + tail, count=0)
    att = W._cbor_map({"fmt": "none", "attStmt": {}, "authData": ad})
    return att, cd or client_data("webauthn.create")


def register(att, cd):
    return W.verify_registration(att, cd, CHAL, ORIGIN, RP)


def assertion(cd=None, flags=UPUV, tail=b""):
    key = ec.generate_private_key(ec.SECP256R1())
    ad = auth_data(flags, tail)
    cd = cd or client_data("webauthn.get")
    sig = key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
    return P.pub_sec1(key.public_key()), ad, cd, sig


def check(sec1, ad, cd, sig):
    return W.verify_assertion(sec1, ad, cd, sig, CHAL, ORIGIN, RP)


def test_the_clean_ceremonies_pass():
    cid, sec1 = register(*registration())
    assert len(cid) == 32 and len(sec1) == 65
    assert check(*assertion()) == 1


@pytest.mark.parametrize("over", [{"crossOrigin": True}, {"topOrigin": ORIGIN}, {"crossOrigin": "true"}],
                         ids=["crossOrigin", "topOrigin", "crossOrigin a string"])
def test_a_cross_origin_ceremony_is_refused(over):
    with pytest.raises(W.WebAuthnError, match="cross-origin"):
        register(*registration(cd=client_data("webauthn.create", **over)))
    with pytest.raises(W.WebAuthnError, match="cross-origin"):
        check(*assertion(cd=client_data("webauthn.get", **over)))


def test_each_ceremony_takes_only_its_own_client_data():
    with pytest.raises(W.WebAuthnError, match="wrong ceremony"):
        register(*registration(cd=client_data("webauthn.get")))
    with pytest.raises(W.WebAuthnError, match="wrong ceremony"):
        check(*assertion(cd=client_data("webauthn.create")))


def test_user_presence_is_required_as_well_as_verification():
    with pytest.raises(W.WebAuthnError, match="not present"):
        register(*registration(flags=W.FLAG_UV | W.FLAG_AT))
    with pytest.raises(W.WebAuthnError, match="not present"):
        check(*assertion(flags=W.FLAG_UV))


def test_an_assertion_with_an_attested_credential_is_refused():
    key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(W.WebAuthnError, match="no attested credential"):
        check(*assertion(flags=UPUV | W.FLAG_AT, tail=attested(os.urandom(32), cose(key))))


def test_authenticator_data_with_trailing_bytes_is_refused():
    with pytest.raises(W.WebAuthnError, match="trailing"):
        check(*assertion(tail=b"\x00"))
    with pytest.raises(W.WebAuthnError, match="trailing"):
        register(*registration(tail=b"\xa0"))


def test_a_passkey_under_another_curve_label_is_refused():
    key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(W.WebAuthnError, match="not ES256 on P-256"):
        register(*registration(key_cose=cose(key, crv=2)))                 # P-384's label on a P-256 point


def test_a_passkey_off_the_curve_is_refused():
    key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(W.WebAuthnError, match="not on P-256"):
        register(*registration(key_cose=cose(key, x=bytes(31) + b"\x01", y=bytes(31) + b"\x01")))


# ── desk-gate's own binding of a ceremony to the session that asked for it ──

def _signed_ask(w, auth, c, text="Are you free on Friday?"):
    ask = {"text": text, "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.ask_sha256(ask)))
    return {"ask": ask, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}


def test_an_ask_challenge_issued_to_one_session_is_refused_from_another(tmp_path):
    """Session A's gate_nonce, signed by session B's own passkey over the right bytes, is refused: a nonce is one
    session's, never a bearer token. Then B's own goes through, and A's nonce is spent."""
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    import gate as G
    from gate_kit import World
    w = World(tmp_path)
    auth_a, sess_a, _ = w.register()
    auth_b, sess_b, _ = w.register(token=w.invite())
    assert sess_a["id"] != sess_b["id"]
    stolen = w.gate.challenge("ask", session=sess_a["id"])
    with pytest.raises(G.Refuse, match="assertion"):
        w.gate.ask(sess_b, _signed_ask(w, auth_b, stolen))
    own = w.gate.challenge("ask", session=sess_b["id"])
    assert w.gate.ask(sess_b, _signed_ask(w, auth_b, own))["ask"]
    with pytest.raises(G.Refuse, match="assertion"):
        w.gate.ask(sess_a, _signed_ask(w, auth_a, stolen))       # taken by the refused try: one use only
