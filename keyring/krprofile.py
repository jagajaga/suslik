# SPDX-License-Identifier: AGPL-3.0-only
"""Task-profile tokens (docs/CIRCLES.md §12b), as the keyring checks them.

The gateway signs one per claimed tool call of the owner's agent (suslik/src/task-profiles.js), with an Ed25519 key it
alone holds (`circles/core/profile.key`); the public half is `circles/defs/profile.pub` (raw 32 bytes, base64).

    token   = b64url(payload) "." b64url(signature)
    signed  = utf8("suslik-profile-v1\\n") ‖ utf8(b64url(payload))
    payload = {"v": 1, "profile": "<id>", "allowed": ["ct_…"], "full": bool, "sid": "<hex>", "tool": "<name>",
               "exp": <ms since the epoch>}

graph-tools/profiles.py checks the same tokens; tests/test_keyring.py holds both to one vector.
"""
from __future__ import annotations

import base64
import json

LABEL = b"suslik-profile-v1\n"
MAX_TOKEN = 8192


def _b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_public(path_or_b64: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    raw = path_or_b64
    try:
        with open(path_or_b64, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        pass
    key = base64.b64decode(raw.strip(), validate=True)
    return Ed25519PublicKey.from_public_bytes(key)


def verify(token: str, public: str, now_ms: int):
    """The payload of a valid, unexpired token, else None."""
    from cryptography.exceptions import InvalidSignature
    if not token or len(token) > MAX_TOKEN or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    try:
        key = load_public(public)
        key.verify(_b64url(sig), LABEL + body.encode("ascii"))
        p = json.loads(_b64url(body))
    except (InvalidSignature, ValueError, UnicodeError, OSError):
        return None
    if not isinstance(p, dict) or p.get("v") != 1 or not isinstance(p.get("profile"), str):
        return None
    if not isinstance(p.get("exp"), int) or p["exp"] < now_ms:
        return None
    if not all(ch.isalnum() or ch in "-_" for ch in p["profile"]) or not p["profile"]:
        return None
    return p
