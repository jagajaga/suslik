# SPDX-License-Identifier: AGPL-3.0-only
"""The approver devices' key-agreement keys and the wrapped audit keys (docs: the circles design, §7.6; PROTOCOL.md
§14). The approvers chain names each by its sha256 only; the bytes sit in devices/<sha256>.bin, which desk-core alone
mounts and serves only to the owner's devices:
  a key     the 1216 bytes of a device's X-Wing public key (agree_sha256)
  wraps     dCBOR {v, devices: {<key id>: wrap}, recovery: {<sha256 of a recovery_pub>: wrap}} (wraps_sha256)

desk-core cannot open a wrap, so it checks what it can before it appends a record: the hashes, that the wraps are for
exactly the devices and recovery keys they must be for, and that each has the size of the list it must hold. A device
whose key file is lost may be left out: a lost file never keeps a stolen device in."""
from __future__ import annotations

import os

import chains as CH
import proto as P

WRAP_OPS = frozenset({"approver.add", "approver.revoke", "recovery.rotate", "recovery.cancel"})
MAX_WRAPS = 1 << 18
_ENC = 1088 + 32            # X-Wing's encapsulated key; HPKE adds a 16-byte tag


class BadWraps(Exception):
    """What was sent beside an approvers change does not match it."""


def path(circles_dir: str, sha: str) -> str:
    if not P.sha_ok(sha):
        raise BadWraps("not a sha256")
    return os.path.join(circles_dir, "devices", f"{sha}.bin")


def read(circles_dir: str, sha: str) -> bytes | None:
    """The bytes a record names, or None when they are missing or are not those bytes."""
    try:
        with open(path(circles_dir, sha), "rb") as f:
            raw = f.read(MAX_WRAPS + 1)
    except OSError:
        return None
    return raw if P.hx(raw) == sha else None


def agree_row(circles_dir: str, pub, sha: str) -> tuple[str, bytes]:
    """(path, bytes) of a device's key-agreement key, checked against the hash its record names."""
    try:
        raw = P.unb64u(pub)
        P.check_xwing(pub)
    except P.ProtoError as e:
        raise BadWraps("agree_pub is not an X-Wing public key") from e
    if P.hx(raw) != sha:
        raise BadWraps("agree_pub is not the key the record names")
    return path(circles_dir, sha), raw


def seeds_in(wrap) -> int:
    """How many audit seeds a wrap holds, by its size alone; 0 when it is no size a list of seeds has."""
    try:
        n = len(P.unb64u(wrap)) - _ENC - 16
    except P.ProtoError:
        return 0
    k = max(0, n) // 66                          # a seed is a 64-digit text: 66 bytes
    return next((x for x in (k, k - 1) if x > 0 and len(P.dcbor({"audit_seeds": ["0" * 64] * x})) == n), 0)


def wraps_row(circles_dir: str, st: CH.State, signer: str, op: str, body: dict, wraps, now_ms: int) -> tuple[str, bytes]:
    """(path, bytes) of the wraps sent beside an approvers change, checked against it at the state it is appended to."""
    if not isinstance(wraps, dict) or set(wraps) != {"v", "devices", "recovery"} or wraps["v"] != P.VERSION \
            or not CH.is_int(wraps["v"]) or not isinstance(wraps["devices"], dict) \
            or not isinstance(wraps["recovery"], dict):
        raise BadWraps("wraps is {v, devices, recovery}")
    devices = st.wrap_devices(op, body, signer, now_ms)
    # a device whose key is lost here can be left out (its app may still hold a copy, and wrap for it); a new one can't
    need = {k for k in devices if op == "approver.add" or read(circles_dir, st.approvers[k].agree_sha256) is not None}
    if not need <= set(wraps["devices"]) <= devices:
        raise BadWraps("a wrap for every device that keeps the audit key, and for no other")
    pubs = st.wrap_recovery(op, body, now_ms)
    if not all(P.xwing_ok(p) for p in pubs):
        raise BadWraps("recovery_pub is not an X-Wing public key")
    if set(wraps["recovery"]) != {P.hx(P.unb64u(p)) for p in pubs}:
        raise BadWraps("a wrap for the recovery key that must open the new audit key, and for no other")
    # a device already in keeps its older seeds: only the new one goes to it; every other wrap is the whole list
    one = "audit_pub" in body
    if any(seeds_in(w) != 1 if one else not seeds_in(w) for w in wraps["devices"].values()) \
            or not all(seeds_in(w) for w in wraps["recovery"].values()):
        raise BadWraps("a wrap is not a sealed list of audit seeds")
    raw = P.dcbor(wraps)
    if len(raw) > MAX_WRAPS or P.hx(raw) != body.get("wraps_sha256"):
        raise BadWraps("the wraps are not those the record names")
    return path(circles_dir, P.hx(raw)), raw


def generations(circles_dir: str, st: CH.State) -> list:
    """Every record that carries wraps, oldest first, with its wraps (None when they are missing)."""
    out = []
    for rec in st.records["approvers"]:
        sha = rec.body.get("wraps_sha256")
        if rec.in_batch or rec.op not in WRAP_OPS or not P.sha_ok(sha):
            continue
        raw = read(circles_dir, sha)
        out.append({"seq": rec.seq, "op": rec.op, "audit_pub": rec.body.get("audit_pub"), "wraps_sha256": sha,
                    "wraps": P.dcbor_decode(raw) if raw else None})
    return out


def recovery_wraps(circles_dir: str, st: CH.State, now_ms: int) -> list:
    """The audit keys wrapped to the recovery key in force, oldest first: what the recovery code opens beside the
    seeds in its blob."""
    k = P.hx(P.unb64u(st.effective_recovery_pub(now_ms)))
    return [g["wraps"]["recovery"][k] for g in generations(circles_dir, st)
            if g["wraps"] and k in g["wraps"]["recovery"]]
