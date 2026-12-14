# SPDX-License-Identifier: AGPL-3.0-only
"""A component's own P-256 key (PROTOCOL.md §2, §5): keys/<component>/key (the private scalar, hex, mode 600) and
pub/<component>/key.pub (base64url SEC1), made once at first start and never replaced by the component itself."""
from __future__ import annotations

import os

from cryptography.hazmat.primitives.asymmetric import ec

import chains as CH
import proto as P


def key_paths(circles_dir: str, component: str) -> tuple[str, str]:
    return (os.path.join(circles_dir, "keys", component, "key"),
            os.path.join(circles_dir, "pub", component, "key.pub"))


def load_or_make(circles_dir: str, component: str) -> ec.EllipticCurvePrivateKey:
    if component not in P.COMPONENTS:
        raise ValueError(f"unknown component {component}")
    kpath, ppath = key_paths(circles_dir, component)
    try:
        with open(kpath, encoding="ascii") as f:
            priv = ec.derive_private_key(int(f.read().strip(), 16), ec.SECP256R1())
    except FileNotFoundError:
        priv = P.new_key()
        scalar = priv.private_numbers().private_value.to_bytes(32, "big").hex()
        CH.write_atomic(kpath, scalar.encode(), mode=0o600)
    pub = P.pub_of(priv)
    if CH.published_pub(circles_dir, component) != pub:
        CH.write_atomic(ppath, pub.encode())
    return priv


def sign_obj(priv, component: str, kind: str, obj) -> dict:
    """The JSON wire form of a component-signed object (PROTOCOL.md §9): {obj, sig, by}."""
    return {"obj": obj, "sig": P.component_sign(priv, component, kind, obj), "by": component}


def verify_obj(signed, component: str, kind: str, pub: str) -> bool:
    return isinstance(signed, dict) and signed.get("by") == component and \
        P.component_verify(pub, component, kind, signed.get("obj"), signed.get("sig", ""))
