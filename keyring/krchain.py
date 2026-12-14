# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring as a reader of the owner-signed chains (docs/CIRCLES.md §8.2, §11; frontdesk/PROTOCOL.md).

Once the instance has a genesis (`DATA_DIR/circles/anchor/genesis.cbor`), grants change only by owner-signed change
leaves in the `release` chain, which the keyring verifies itself from the genesis with the front desk's own verifier
(frontdesk/chains.py, copied into the keyring's image), so there is one implementation of the format:

    keyring.grant   body {principal: "component:<name>" | "profile:<id>", contour: "ct_…", unwrap: bool}
    keyring.revoke  body {principal, contour}

The keyring keeps its own high-water mark (`marks/keyring/`), so a chain rolled back below it is refused, and it
escrows its master key to the newest *effective* recovery public key the approvers chain names.

Fail closed: with a genesis but a chain that does not verify, or behind the mark, **no** grant counts, and a host
grant never counts once a genesis exists.
"""
from __future__ import annotations

import os
import time

GRANT, REVOKE = "keyring.grant", "keyring.revoke"
READER = "keyring"


class ChainUnavailable(Exception):
    pass


def has_genesis(circles_dir: str) -> bool:
    return bool(circles_dir) and os.path.exists(os.path.join(circles_dir, "anchor", "genesis.cbor"))


def replay(changes) -> list:
    """The grants a sequence of verified (op, body) changes leaves, in order: a later grant replaces an earlier one, a
    revoke removes it. Anything malformed is skipped (never widens)."""
    held: dict = {}
    for op, body in changes:
        if not isinstance(body, dict):
            continue
        p, c = body.get("principal"), body.get("contour")
        if not isinstance(p, str) or not isinstance(c, str):
            continue
        if op == GRANT:
            held[(p, c)] = body.get("unwrap") is True
        elif op == REVOKE:
            held.pop((p, c), None)
    return [{"principal": p, "contour": c, "unwrap": u} for (p, c), u in sorted(held.items())]


def verified_state(circles_dir: str, keyring_dir: str = ""):
    """The chains, verified from the genesis and checked against the keyring's mark (which then moves up). Marks are
    never backed up; the keyring's own directory is, and remembers that it had marks: so after a restore (marks gone,
    `marked` still there) nothing counts until the host accepts the current heads (krcli.py accept-heads), once the
    owner's app has checked them (§8.2)."""
    try:
        import chains
        st = chains.verify(circles_dir)
        marks = chains.check_marks(circles_dir, READER, st, write=False)
    except ImportError as e:
        raise ChainUnavailable("no chain verifier") from e
    except Exception as e:  # noqa: BLE001 - chains.ChainError and anything else: nothing counts
        raise ChainUnavailable(f"the chains do not verify ({type(e).__name__}: {e})") from e
    if any(v == "missing" for v in marks.values()) and _was_marked(keyring_dir):
        raise ChainUnavailable("a mark is missing: an approver must sign the current heads after a restore")
    try:
        chains.check_marks(circles_dir, READER, st, write=True)
    except Exception as e:  # noqa: BLE001
        raise ChainUnavailable(f"the mark cannot be moved ({type(e).__name__})") from e
    return st


def _was_marked(keyring_dir: str) -> bool:
    return bool(keyring_dir) and os.path.exists(os.path.join(keyring_dir, "marked"))


def chain_grants(st) -> list:
    return replay((r.op, r.body) for r in st.records["release"] if r.op in (GRANT, REVOKE))


def sync(kr, circles_dir: str, log=print, state=None) -> object | None:
    """Brings the keyring's chain grants in line with the chain; returns the verified state (None without one).
    Without a genesis it leaves the host grants alone."""
    kr.genesis = has_genesis(circles_dir)
    if not kr.genesis:
        return None
    try:
        st = state if state is not None else verified_state(circles_dir, kr.dir)
        grants = chain_grants(st)
    except ChainUnavailable as e:
        log(f"keyring: no grants count: {e}")
        kr.replace_chain_grants([])
        return None
    kr.replace_chain_grants(grants)
    try:
        open(os.path.join(kr.dir, "marked"), "a").close()
    except OSError:
        pass
    return st


def recovery_pub(st, now_ms: int | None = None) -> str | None:
    """The newest effective recovery public key (base64url X-Wing), never one whose rotation is still pending."""
    if st is None:
        return None
    return st.effective_recovery_pub(int(time.time() * 1000) if now_ms is None else now_ms) or None
