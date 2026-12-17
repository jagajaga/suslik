# SPDX-License-Identifier: AGPL-3.0-only
"""Makes federation/vectors/cosig.json and revocation-wrap.json in Python, independently of federation's Rust (which
reads them in proto/src/frame.rs and seal.rs; the apps open the wrap too). Invented keys and text only.

    uv run --no-project --with cryptography python federation/vectors/make_vectors.py

cosig.json is deterministic; revocation-wrap.json takes a fresh ephemeral key each run, so remaking it changes its
`sealed` (any run's value opens the same way)."""
import base64
import json
import os
import sys

from cryptography.hazmat.primitives import hpke
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "frontdesk"))
import proto as P  # noqa: E402

COSIG_LABEL = b"suslik-cosig-v1\x00"
REVOCATION_WRAP_INFO = b"suslik-revocation-wrap-v1"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def cosig() -> dict:
    """What fed-signer co-signs for a peer's message (PROTOCOL.md §10): the label, then dCBOR of the group, id, re, at,
    type, lang, the body hash and the recipients' root fingerprints, sorted."""
    seed = bytes(range(1, 33))
    key = Ed25519PrivateKey.from_private_bytes(seed)
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    group = b"an invented group id, 32 bytes."
    cases = []
    for frame, to in (
        ({"v": 1, "type": "ask", "id": "0f" * 16, "at": 29_900_000,
          "body": {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en"}}, ["cd" * 32, "ab" * 32]),
        ({"v": 1, "type": "answer", "id": "1e" * 16, "re": "0f" * 16, "at": 29_900_007,
          "body": {"text": "Oui, à partir du 21."}}, ["ab" * 32]),
    ):
        body = frame["body"]
        m = {"group": P.b64u(group), "id": frame["id"], "re": frame.get("re"), "at": frame["at"], "type": frame["type"],
             "lang": body.get("lang"), "body_sha256": P.dhash(body), "to": sorted(set(to))}
        inp = COSIG_LABEL + P.dcbor(m)
        cases.append({"frame": frame, "group": P.b64u(group), "to": to, "input_hex": inp.hex(),
                      "cosig": P.b64u(key.sign(inp))})
    return {"about": "what fed-signer co-signs for a peer's ask (PROTOCOL.md §10), computed in Python from "
                     "frontdesk/proto.py, independently of federation's Rust. Invented keys and text only.",
            "seed_hex": seed.hex(), "root_pub": P.b64u(pub), "cases": cases}


def revocation_wrap() -> dict:
    """The pre-signed revocation wrapped to an approver device's P-256 key-agreement key (as audit_wrap, PROTOCOL §14)."""
    d = int.from_bytes(bytes(range(1, 33)), "big")
    sk = ec.derive_private_key(d, ec.SECP256R1())
    pub = sk.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    suite = hpke.Suite(hpke.KEM.P256, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)
    pt = json.dumps({"example": "a pre-signed revocation statement goes here"}).encode()
    sealed = suite.encrypt(pt, sk.public_key(), REVOCATION_WRAP_INFO)
    assert suite.decrypt(sealed, sk, REVOCATION_WRAP_INFO) == pt
    return {"about": "The pre-signed revocation, wrapped to an approver device's P-256 key-agreement key: HPKE base "
                     "mode, DHKEM(P-256, HKDF-SHA256), HKDF-SHA256, AES-256-GCM, info 'suslik-revocation-wrap-v1', "
                     "empty aad; sealed = base64url(enc (65 bytes, SEC1) || ct). Made by Python's cryptography; Rust, "
                     "Kotlin and Swift open it.",
            "scalar_hex": d.to_bytes(32, "big").hex(), "agree_pub": b64u(pub), "info": REVOCATION_WRAP_INFO.decode(),
            "plaintext": pt.decode(), "sealed": b64u(sealed)}


if __name__ == "__main__":
    targets = sys.argv[1:] or ["cosig"]          # the wrap only on request: remaking it changes the apps' copies
    for name, make in (("cosig", cosig), ("revocation-wrap", revocation_wrap)):
        if name in targets:
            with open(os.path.join(HERE, f"{name}.json"), "w", encoding="utf-8") as f:
                json.dump(make(), f, ensure_ascii=False, indent=1)
                f.write("\n")
