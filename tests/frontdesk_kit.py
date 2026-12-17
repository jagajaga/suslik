# SPDX-License-Identifier: AGPL-3.0-only
"""A test owner for the front desk: a genesis in a temporary circles directory, his approver devices, and a sign() that
does what his app does (frontdesk/PROTOCOL.md). Invented keys only; shared by the tests/test_frontdesk_*.py files."""
from __future__ import annotations

import os
import time

import chains as CH
import proto as P


def log_dirs(circles_dir: str) -> None:
    """The four chains' folders as scripts/stack-init.py makes them: a reader refuses a chain whose folder is missing."""
    for c in P.CHAINS:
        os.makedirs(os.path.join(circles_dir, "log", c), exist_ok=True)


class Owner:
    def __init__(self, circles_dir: str, components=("desk-core",), now_ms: int | None = None, pubs: dict | None = None):
        """`pubs`: the keys the running services published, which a real genesis enrols; else keys made here."""
        self.dir = circles_dir
        self.phone = P.new_key()
        self.recovery = P.new_key()
        self.audit_seed = os.urandom(32)
        self.recovery_seed = os.urandom(32)
        self.comp_keys = {c: P.new_key() for c in components} if pubs is None else {}
        self.ctr = {}
        self.now_ms = now_ms or int(time.time() * 1000)
        self.clock = None                 # a test's clock, when it has one: envelopes are signed at its time
        self.secret = os.urandom(16)
        g = {"v": 1,
             "approvers": [{"key": P.key_id(P.pub_of(self.phone)), "pub": P.pub_of(self.phone), "kind": "hardware"},
                           {"key": P.key_id(P.pub_of(self.recovery)), "pub": P.pub_of(self.recovery),
                            "kind": "recovery"}],
             "audit_pub": P.xwing_pub(self.audit_seed), "recovery_pub": P.xwing_pub(self.recovery_seed),
             "components": pubs or {c: P.pub_of(k) for c, k in self.comp_keys.items()},
             "blob_sha256": "00" * 32, "ts": self.now_ms, "salt": P.salt(), "hmac": ""}
        g["hmac"] = P.genesis_mac(self.secret, g)
        self.genesis = g
        log_dirs(circles_dir)
        CH.write_atomic(os.path.join(circles_dir, "anchor", "genesis.cbor"), P.dcbor(g))
        for c, k in self.comp_keys.items():
            self.publish(c, k)

    def publish(self, component, key):
        CH.write_atomic(os.path.join(self.dir, "pub", component, "key.pub"), P.pub_of(key).encode())

    def state(self):
        return CH.verify(self.dir)

    def envelope(self, op, key=None, heads=None, ts=None, ctr=None):
        key = key or self.phone
        kid = P.key_id(P.pub_of(key))
        self.ctr[kid] = self.ctr.get(kid, 0) + 1
        return {"salt": P.salt(), "id": os.urandom(10).hex(), "op": op, "ts": ts or (self.clock() if self.clock else self.now_ms),
                "nonce": P.salt(), "key": kid, "ctr": self.ctr[kid] if ctr is None else ctr,
                "heads": heads or dict(self.state().heads)}

    def change(self, chain, op, obj, body, base_version=None, st=None):
        st = st or self.state()
        bv = st.versions.get((chain, obj), 0) if base_version is None else base_version
        return {"t": "change", "salt": P.salt(), "chain": chain, "op": op, "obj": obj, "base_version": bv,
                "body": body}

    def sign(self, op, leaves, key=None, **kw):
        return P.sign_envelope(key or self.phone, self.envelope(op, key=key, **kw), leaves)

    def commit(self, chain, op, obj, body, key=None, **kw):
        """Sign one change and append it, as desk-core does after it checks the envelope."""
        signed = self.sign(op, [self.change(chain, op, obj, body)], key=key, **kw)
        return CH.append(self.dir, signed)[0]
