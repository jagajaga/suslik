# SPDX-License-Identifier: AGPL-3.0-only
"""An asker's per-ask WebAuthn assertion (docs/CIRCLES.md §7.1 step 1; PROTOCOL.md §7, §10), checked the same way by
desk-core and desk-llm-proxy, each for itself: the passkey is ES256, the challenge binds the canonical ask, the origin
and RP ID are exactly the asker host, and the user was verified. The signature is WebAuthn's own DER."""
from __future__ import annotations

import hashlib
import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import proto as P

ASSERTION_KEYS = {"cred", "authenticatorData", "clientDataJSON", "signature", "gate_nonce", "ts"}
FLAG_UP, FLAG_UV = 0x01, 0x04
MAX_SKEW_MS = 5 * 60 * 1000


class AssertionError_(ValueError):
    """The assertion does not hold. The reason is a code, never the question."""


def check(assertion: dict, ask: dict, cred_pub: str, host: str, now_ms: int, ttl_ms: int) -> str:
    """Verify; return the assertion's replay key. Raises AssertionError_.

    The key is the hash of what was signed (authenticatorData and the clientDataJSON hash), never of the signature
    bytes: an ECDSA signature has a twin (s, n - s) for the same message, so a key over the signature would let the
    same assertion ask twice. Its s is not otherwise restricted: authenticators sign with either half (ES256 has no
    low-s rule), and refusing high s would refuse genuine asks."""
    if not isinstance(assertion, dict) or set(assertion) != ASSERTION_KEYS:
        raise AssertionError_("fields")
    try:
        ask_hex = P.ask_sha256(ask)
        ts = assertion["ts"]
        if not isinstance(ts, int) or isinstance(ts, bool):
            raise AssertionError_("ts")
        if ts < now_ms - ttl_ms:
            raise AssertionError_("old")
        if ts > now_ms + MAX_SKEW_MS:
            raise AssertionError_("future")
        challenge = P.webauthn_challenge(assertion["gate_nonce"], ts, ask_hex)
        cdj = P.unb64u(assertion["clientDataJSON"])
        cd = json.loads(cdj)
        if not isinstance(cd, dict) or cd.get("type") != "webauthn.get":
            raise AssertionError_("type")
        if cd.get("challenge") != P.b64u(challenge):
            raise AssertionError_("challenge")
        if cd.get("origin") != f"https://{host}" or cd.get("crossOrigin") is True:
            raise AssertionError_("origin")
        ad = P.unb64u(assertion["authenticatorData"])
        if len(ad) < 37 or ad[:32] != hashlib.sha256(host.encode("ascii")).digest():
            raise AssertionError_("rp_id")
        if ad[32] & (FLAG_UP | FLAG_UV) != (FLAG_UP | FLAG_UV):
            raise AssertionError_("user_verified")
        sig = P.unb64u(assertion["signature"])
        P.load_pub(cred_pub).verify(sig, ad + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
    except AssertionError_:
        raise
    except (InvalidSignature, P.ProtoError, ValueError, TypeError, KeyError) as e:
        raise AssertionError_("signature" if isinstance(e, InvalidSignature) else "malformed") from e
    return hashlib.sha256(ad + hashlib.sha256(cdj).digest()).hexdigest()


def make(priv, ask: dict, host: str, gate_nonce: str, ts: int, cred: str = "Y3JlZA", uv: bool = True) -> dict:
    """What an asker's browser makes (tests and the stand-in page only)."""
    challenge = P.webauthn_challenge(gate_nonce, ts, P.ask_sha256(ask))
    cdj = json.dumps({"type": "webauthn.get", "challenge": P.b64u(challenge), "origin": f"https://{host}",
                      "crossOrigin": False}).encode()
    ad = hashlib.sha256(host.encode()).digest() + bytes([FLAG_UP | (FLAG_UV if uv else 0)]) + (7).to_bytes(4, "big")
    sig = priv.sign(ad + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
    return {"cred": cred, "authenticatorData": P.b64u(ad), "clientDataJSON": P.b64u(cdj), "signature": P.b64u(sig),
            "gate_nonce": gate_nonce, "ts": ts}


def cred_sha256(cred_pub: str) -> str:
    """The credential's key hash the askers chain binds (PROTOCOL.md §7)."""
    return P.hx(P.unb64u(cred_pub))
