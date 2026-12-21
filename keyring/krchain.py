# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring as a reader of the owner-signed chains (docs/CIRCLES.md §8.2, §11; frontdesk/PROTOCOL.md).

Once the instance has a genesis (`DATA_DIR/circles/anchor/genesis.cbor`), grants change only by owner-signed change
leaves in the `release` chain, which the keyring verifies itself from the genesis with the front desk's own verifier
(frontdesk/chains.py, copied into the keyring's image), so there is one implementation of the format:

    keyring.grant   body {principal: "component:<name>" | "profile:<id>", contour: "ct_…", unwrap: bool}
    keyring.revoke  body {principal, contour}

The keyring keeps its own high-water marks (`marks/keyring/`), so a chain rolled back below them is refused, and after
a restore (marks missing) nothing counts until the owner's app signs a `heads.accept`. It escrows its master key to the newest *effective* recovery public key the approvers chain names.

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


def verified_state(circles_dir: str, now_ms: int | None = None):
    """The chains, verified from the genesis and checked against the keyring's own marks, which then move up. Marks
    are never backed up: with any missing (a restore) nothing counts until the owner's app signs a `heads.accept`
    after that moment. A keyring that never wrote a mark and first looks within an hour of the genesis takes the
    chains as they are, a fresh set-up (frontdesk/chains.py check_marks, _fresh_set_up; PROTOCOL.md §4)."""
    try:
        import chains
        st = chains.verify(circles_dir)
        marks = chains.check_marks(circles_dir, READER, st, write=True, now_ms=now_ms)
    except ImportError as e:
        raise ChainUnavailable("no chain verifier") from e
    except Exception as e:  # noqa: BLE001 - chains.ChainError and anything else: nothing counts
        raise ChainUnavailable(f"the chains do not verify ({type(e).__name__}: {e})") from e
    if any(v != "ok" for v in marks.values()):
        raise ChainUnavailable("waiting for the owner's app to accept the current heads (heads.accept)")
    return st


def chain_grants(st) -> list:
    return replay((r.op, r.body) for r in st.records["release"] if r.op in (GRANT, REVOKE))


def sync(kr, circles_dir: str, log=print, state=None) -> object | None:
    """Brings the keyring's chain grants in line with the chain; returns the verified state (None without one).
    Without a genesis it leaves the host grants alone."""
    kr.genesis = has_genesis(circles_dir)
    if not kr.genesis:
        return None
    try:
        st = state if state is not None else verified_state(circles_dir)
        grants = chain_grants(st)
    except ChainUnavailable as e:
        log(f"keyring: no grants count: {e}")
        kr.replace_chain_grants([])
        return None
    kr.replace_chain_grants(grants)
    return st


def recovery_pub(st, now_ms: int | None = None) -> str | None:
    """The newest effective recovery public key (base64url X-Wing), never one whose rotation is still pending."""
    if st is None:
        return None
    return st.effective_recovery_pub(int(time.time() * 1000) if now_ms is None else now_ms) or None
