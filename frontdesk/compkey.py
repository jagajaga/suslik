# SPDX-License-Identifier: AGPL-3.0-only
"""A component's own P-256 key (PROTOCOL.md §2, §5): keys/<component>/key (the private scalar, hex, mode 600) and
pub/<component>/key.pub (base64url SEC1), made once, by whichever comes first: the component's start or the set-up,
which pins it in the genesis. Nothing replaces a key that is there, so the two always have the same one."""
from __future__ import annotations

import contextlib
import os
import secrets

from cryptography.hazmat.primitives.asymmetric import ec

import chains as CH
import proto as P


def key_paths(circles_dir: str, component: str) -> tuple[str, str]:
    return (os.path.join(circles_dir, "keys", component, "key"),
            os.path.join(circles_dir, "pub", component, "key.pub"))


def _load(path: str) -> ec.EllipticCurvePrivateKey:
    with open(path, encoding="ascii") as f:
        return ec.derive_private_key(int(f.read().strip(), 16), ec.SECP256R1())


def _make(path: str) -> None:
    """A new key at `path`, unless one is there by then: written beside and linked into place, which never replaces,
    so a start and a set-up in the same second both load the one that came first."""
    scalar = P.new_key().private_numbers().private_value.to_bytes(32, "big").hex()
    tmp = f"{path}.{secrets.token_hex(8)}"
    CH.write_atomic(tmp, scalar.encode(), mode=0o600)
    try:
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        os.unlink(tmp)


def load(circles_dir: str, component: str) -> ec.EllipticCurvePrivateKey:
    """The key that is there, never a new one (OSError when there is none)."""
    return _load(key_paths(circles_dir, component)[0])


def load_or_make(circles_dir: str, component: str) -> ec.EllipticCurvePrivateKey:
    if component not in P.COMPONENTS:
        raise ValueError(f"unknown component {component}")
    kpath, ppath = key_paths(circles_dir, component)
    try:
        priv = _load(kpath)
    except FileNotFoundError:
        _make(kpath)
        priv = _load(kpath)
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
