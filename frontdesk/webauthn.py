# SPDX-License-Identifier: AGPL-3.0-only
"""Passkeys for desk-gate (docs/CIRCLES.md §9.1 point 4; frontdesk/PROTOCOL.md §7).

ES256 only, user verification required, the RP ID exactly the asker host and the origin exactly the asker page's.
Attestation is not used for trust (the owner's confirmation code binds a credential to a person), so only the
authenticator data of a registration is read; its attestation statement is ignored.

WebAuthn's own objects are CBOR with byte strings and integer map keys, which the protocol's dCBOR does not allow, so
this module has a small reader of its own for them (definite lengths only, as every authenticator writes them).
Pure functions, no I/O.

Why not py_webauthn: the front desk image keeps to the stdlib, cryptography and one small transliteration package
(requirements.in); it would add webauthn, cbor2, pyOpenSSL, pyasn1 and pyasn1-modules, and seven attestation formats
nothing here reads. It is also looser where
this is strict (it never refuses crossOrigin, reads it with bool(), and ignores topOrigin). Its sign count rule
(verify_authentication_response.py, the "either is non-zero" test) is the one desk-gate keeps (gate.check_count).
"""
from __future__ import annotations

import hashlib
import json
import struct

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import proto as P

FLAG_UP = 0x01          # the user was present
FLAG_UV = 0x04          # the user was verified (biometric or PIN)
FLAG_AT = 0x40          # attested credential data follows
FLAG_ED = 0x80          # extensions follow
COSE_EC2, COSE_ES256, COSE_P256 = 2, -7, 1
MAX_CRED_ID = 1023
MAX_CLIENT_DATA = 4096


class WebAuthnError(ValueError):
    """A ceremony that does not verify. The caller answers the same way whatever the reason."""


# ---------------------------------------------------------------------------------------------------- CBOR (WebAuthn's)

def cbor_read(b: bytes, i: int = 0, depth: int = 0):
    """One CBOR item from b at i: (value, next index). Byte strings stay bytes; map keys may be integers."""
    if depth > 16:
        raise WebAuthnError("CBOR nested too deep")
    if i >= len(b):
        raise WebAuthnError("CBOR truncated")
    ib = b[i]
    major, info = ib >> 5, ib & 31
    i += 1
    if major == 7:
        if info in (20, 21, 22):
            return {20: False, 21: True, 22: None}[info], i
        raise WebAuthnError("CBOR simple value not used here")
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if i + size > len(b):
            raise WebAuthnError("CBOR truncated")
        n = int.from_bytes(b[i:i + size], "big")
        i += size
    else:
        raise WebAuthnError("CBOR indefinite length")
    if major == 0:
        return n, i
    if major == 1:
        return -1 - n, i
    if major in (2, 3):
        if i + n > len(b):
            raise WebAuthnError("CBOR truncated")
        raw = b[i:i + n]
        if major == 2:
            return raw, i + n
        try:
            return raw.decode("utf-8"), i + n
        except UnicodeDecodeError as e:
            raise WebAuthnError("CBOR bad text") from e
    if major == 4:
        if n > len(b):
            raise WebAuthnError("CBOR truncated")
        out = []
        for _ in range(n):
            x, i = cbor_read(b, i, depth + 1)
            out.append(x)
        return out, i
    if major == 5:
        if n > len(b):
            raise WebAuthnError("CBOR truncated")
        m = {}
        for _ in range(n):
            k, i = cbor_read(b, i, depth + 1)
            if not isinstance(k, (int, str)) or k in m:
                raise WebAuthnError("CBOR bad map key")
            m[k], i = cbor_read(b, i, depth + 1)
        return m, i
    raise WebAuthnError("CBOR tags are not used here")


def cbor_one(b: bytes):
    v, end = cbor_read(b, 0)
    if end != len(b):
        raise WebAuthnError("CBOR trailing bytes")
    return v


# ---------------------------------------------------------------------------------------------------- pieces

def cose_es256_sec1(cose: dict) -> bytes:
    """The SEC1 point of a COSE EC2 P-256 ES256 key; anything else is refused (ES256 only)."""
    if not isinstance(cose, dict) or cose.get(1) != COSE_EC2 or cose.get(3) != COSE_ES256 or cose.get(-1) != COSE_P256:
        raise WebAuthnError("the passkey is not ES256 on P-256")
    x, y = cose.get(-2), cose.get(-3)
    if not isinstance(x, bytes) or not isinstance(y, bytes) or len(x) != 32 or len(y) != 32:
        raise WebAuthnError("the passkey's point is malformed")
    raw = b"\x04" + x + y
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as e:
        raise WebAuthnError("the passkey's point is not on P-256") from e
    return raw


def parse_auth_data(ad: bytes) -> dict:
    """rpIdHash, flags, signCount, and (when AT is set) the credential id and its COSE key."""
    if len(ad) < 37:
        raise WebAuthnError("authenticator data too short")
    out = {"rp_id_hash": ad[:32], "flags": ad[32], "sign_count": struct.unpack(">I", ad[33:37])[0]}
    i = 37
    if ad[32] & FLAG_AT:
        if len(ad) < i + 18:
            raise WebAuthnError("attested credential data truncated")
        n = struct.unpack(">H", ad[i + 16:i + 18])[0]
        if not 16 <= n <= MAX_CRED_ID or len(ad) < i + 18 + n:
            raise WebAuthnError("credential id malformed")
        out["cred_id"] = ad[i + 18:i + 18 + n]
        cose, i = cbor_read(ad, i + 18 + n)
        out["cose"] = cose
    if ad[32] & FLAG_ED:
        _, i = cbor_read(ad, i)
    if i != len(ad):
        raise WebAuthnError("authenticator data has trailing bytes")
    return out


def _client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> dict:
    if len(raw) > MAX_CLIENT_DATA:
        raise WebAuthnError("client data too large")
    try:
        cd = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise WebAuthnError("client data is not JSON") from e
    if not isinstance(cd, dict) or cd.get("type") != kind:
        raise WebAuthnError("client data of the wrong ceremony")
    if cd.get("challenge") != P.b64u(challenge):
        raise WebAuthnError("client data for another challenge")
    if cd.get("origin") != origin:
        raise WebAuthnError("client data from another origin")
    if cd.get("crossOrigin") not in (None, False) or "topOrigin" in cd:
        raise WebAuthnError("a cross-origin ceremony")
    return cd


def _check_flags_and_rp(ad: dict, rp_id: str) -> None:
    if ad["rp_id_hash"] != hashlib.sha256(rp_id.encode("ascii")).digest():
        raise WebAuthnError("authenticator data for another RP ID")
    if not ad["flags"] & FLAG_UP:
        raise WebAuthnError("the user was not present")
    if not ad["flags"] & FLAG_UV:
        raise WebAuthnError("the user was not verified")


def cred_sha256(sec1: bytes) -> str:
    """A credential's key hash (PROTOCOL.md §7): hex(sha256(SEC1))."""
    return hashlib.sha256(sec1).hexdigest()


# ---------------------------------------------------------------------------------------------------- ceremonies

def verify_registration(attestation_object: bytes, client_data_json: bytes, challenge: bytes, origin: str,
                        rp_id: str) -> tuple[bytes, bytes]:
    """A new passkey: (credential id, SEC1 public key). Raises WebAuthnError."""
    _client_data(client_data_json, "webauthn.create", challenge, origin)
    att = cbor_one(attestation_object)
    if not isinstance(att, dict) or not isinstance(att.get("authData"), bytes) or not isinstance(att.get("fmt"), str):
        raise WebAuthnError("attestation object malformed")
    ad = parse_auth_data(att["authData"])
    _check_flags_and_rp(ad, rp_id)
    if "cred_id" not in ad:
        raise WebAuthnError("no credential in the registration")
    return ad["cred_id"], cose_es256_sec1(ad["cose"])


def verify_assertion(sec1: bytes, authenticator_data: bytes, client_data_json: bytes, signature_der: bytes,
                     challenge: bytes, origin: str, rp_id: str) -> int:
    """A passkey's signature over `challenge`, user-verified, from this origin and RP ID. Returns the sign count."""
    _client_data(client_data_json, "webauthn.get", challenge, origin)
    ad = parse_auth_data(authenticator_data)
    _check_flags_and_rp(ad, rp_id)
    if "cred_id" in ad:
        raise WebAuthnError("an assertion carries no attested credential")
    msg = authenticator_data + hashlib.sha256(client_data_json).digest()
    try:
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sec1)
        pub.verify(signature_der, msg, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError) as e:
        raise WebAuthnError("the passkey's signature does not verify") from e
    return ad["sign_count"]


# ---------------------------------------------------------------------------------------------------- a test authenticator

class SoftAuthenticator:
    """An invented passkey for tests and stand-ins: makes registrations and assertions the way a platform authenticator
    does (fmt none, UP and UV set). Never used by the service."""

    def __init__(self, rp_id: str, origin: str, uv: bool = True, alg: int = COSE_ES256):
        import os
        self.rp_id, self.origin, self.uv, self.alg = rp_id, origin, uv, alg
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.count = 0

    @property
    def sec1(self) -> bytes:
        return P.pub_sec1(self.key.public_key())

    def _flags(self, extra: int = 0) -> int:
        return FLAG_UP | (FLAG_UV if self.uv else 0) | extra

    def _cd(self, kind: str, challenge: bytes, origin: str | None = None) -> bytes:
        return json.dumps({"type": kind, "challenge": P.b64u(challenge), "origin": origin or self.origin,
                           "crossOrigin": False}, separators=(",", ":")).encode()

    def register(self, challenge: bytes, rp_id: str | None = None) -> dict:
        nums = self.key.public_key().public_numbers()
        cose = _cbor_map({1: COSE_EC2, 3: self.alg, -1: COSE_P256, -2: nums.x.to_bytes(32, "big"),
                          -3: nums.y.to_bytes(32, "big")})
        ad = (hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self._flags(FLAG_AT)])
              + struct.pack(">I", 0) + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose)
        att = _cbor_map({"fmt": "none", "attStmt": {}, "authData": ad})
        return {"id": P.b64u(self.cred_id), "attestationObject": P.b64u(att),
                "clientDataJSON": P.b64u(self._cd("webauthn.create", challenge))}

    def assert_(self, challenge: bytes, rp_id: str | None = None, origin: str | None = None) -> dict:
        self.count += 1
        ad = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self._flags()]) \
            + struct.pack(">I", self.count)
        cd = self._cd("webauthn.get", challenge, origin)
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"cred": P.b64u(self.cred_id), "authenticatorData": P.b64u(ad), "clientDataJSON": P.b64u(cd),
                "signature": P.b64u(sig)}


def _cbor_map(m: dict) -> bytes:
    """A small CBOR writer for SoftAuthenticator (byte strings, int keys)."""
    def enc(v) -> bytes:
        if isinstance(v, bool) or v is None:
            return {False: b"\xf4", True: b"\xf5", None: b"\xf6"}[v]
        if isinstance(v, int):
            return P._head(0, v) if v >= 0 else P._head(1, -1 - v)
        if isinstance(v, bytes):
            return P._head(2, len(v)) + v
        if isinstance(v, str):
            b = v.encode()
            return P._head(3, len(b)) + b
        if isinstance(v, dict):
            return P._head(5, len(v)) + b"".join(enc(k) + enc(x) for k, x in v.items())
        raise TypeError(type(v))
    return enc(m)
