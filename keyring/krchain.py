# SPDX-License-Identifier: AGPL-3.0-only
"""Grants from the owner-signed `release` chain (docs/CIRCLES.md §8.2, §11).

Once the instance has a genesis (`DATA_DIR/circles/anchor/genesis.cbor`), grants change only by owner-signed change
leaves with op `keyring.grant` / `keyring.revoke` in the `release` chain, and every reader verifies the chain itself
from the genesis. The verifier is the front desk's own (frontdesk/, phase 2): this module is the thin adapter to it,
so the keyring never carries a second implementation of the chain format.

    keyring.grant   obj {principal: "component:<name>" | "profile:<id>", contour: "ct_…", unwrap: bool}
    keyring.revoke  obj {principal, contour}

Fail closed: with a genesis but no verifier (or a chain that does not verify), there are **no** grants at all, and a
host grant never counts once a genesis exists.
"""
from __future__ import annotations

import importlib
import os
import sys

GRANT, REVOKE = "keyring.grant", "keyring.revoke"


class ChainUnavailable(Exception):
    pass


def has_genesis(anchor_dir: str) -> bool:
    return bool(anchor_dir) and os.path.exists(os.path.join(anchor_dir, "genesis.cbor"))


def _verifier():
    """The front desk's chain verifier: a module named by KEYRING_CHAIN_MODULE (default `frontdesk.chain`), found on
    KEYRING_CHAIN_PATH. It must offer verified_changes(anchor_dir, log_dir, chain) -> [(op, obj)] in chain order,
    raising on anything that does not verify."""
    path = os.environ.get("KEYRING_CHAIN_PATH", "")
    if path and path not in sys.path:
        sys.path.insert(0, path)
    name = os.environ.get("KEYRING_CHAIN_MODULE", "frontdesk.chain")
    try:
        mod = importlib.import_module(name)
    except ImportError as e:
        raise ChainUnavailable(f"no chain verifier ({name})") from e
    fn = getattr(mod, "verified_changes", None)
    if fn is None:
        raise ChainUnavailable(f"{name} has no verified_changes")
    return fn


def replay(changes) -> list:
    """The grants a sequence of verified (op, obj) changes leaves, in order: a later grant replaces an earlier one, a
    revoke removes it. Anything malformed is skipped (never widens)."""
    held: dict = {}
    for op, obj in changes:
        if not isinstance(obj, dict):
            continue
        p, c = obj.get("principal"), obj.get("contour")
        if not isinstance(p, str) or not isinstance(c, str):
            continue
        if op == GRANT:
            held[(p, c)] = obj.get("unwrap") is True
        elif op == REVOKE:
            held.pop((p, c), None)
    return [{"principal": p, "contour": c, "unwrap": u} for (p, c), u in sorted(held.items())]


def chain_grants(anchor_dir: str, log_dir: str, verifier=None) -> list:
    """The grants the verified release chain says. Raises ChainUnavailable when it cannot be verified."""
    fn = verifier or _verifier()
    try:
        changes = fn(anchor_dir, log_dir, "release")
    except ChainUnavailable:
        raise
    except Exception as e:  # noqa: BLE001 - any verification failure means no grants
        raise ChainUnavailable(f"the release chain does not verify ({type(e).__name__})") from e
    return replay((op, obj) for op, obj in changes if op in (GRANT, REVOKE))


def sync(kr, anchor_dir: str, log_dir: str, log=print, verifier=None) -> None:
    """Brings the keyring's chain grants in line with the chain. Without a genesis it leaves the host grants alone."""
    kr.genesis = has_genesis(anchor_dir)
    if not kr.genesis:
        return
    try:
        grants = chain_grants(anchor_dir, log_dir, verifier)
    except ChainUnavailable as e:
        log(f"keyring: no grants count: {e}")
        grants = []
    kr.replace_chain_grants(grants)
