# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring from the host's terminal (docs/CIRCLES.md §11). The host is root on this stack (§3), so these commands
need no signature; what they may do is still narrow:

    status                                  keys (generations, no material) and grants
    grant <principal> <contour> [--unwrap]  a grant, only while the instance has no genesis (after it: signed changes)
    revoke <principal> <contour>            the same, the other way
    rotate <contour>                        a new key generation; run the re-wrap (contour-seal --rewrap), then retire
    retire <contour> <gen> [--shred]        erase an old generation once nothing sealed uses it; --shred: the current
                                            one too, so nothing of the contour ever opens again
    escrow                                  (re)write escrow.json: the master key sealed to the newest effective
                                            recovery public key of the approvers chain
    restore --seed-file F                   take the master key back from escrow.json into a restored keyring, with
                                            the recovery key's 32-byte seed (hex)
    accept-heads                            after a restore: let the chains' current heads count again, once the
                                            owner's app has checked them (§8.2)
    dev-recovery --out F                    a throwaway recovery seed, for tests and dev instances without a genesis
                                            only: a real instance escrows to the recovery key its genesis made

Run inside the keyring's container: `scripts/stack run --rm keyring python krcli.py status`.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys

import krchain
from krstore import Keyring, KeyringError


def circles_dir() -> str:
    return os.environ.get("CIRCLES_DIR", "/circles")


def keyring() -> Keyring:
    kr = Keyring(os.environ.get("KEYRING_DIR", "/keyring"),
                 defs_path=os.environ.get("CIRCLES_DEFS", os.path.join(circles_dir(), "defs", "defs.json")))
    kr.genesis = krchain.has_genesis(circles_dir())
    return kr


def escrow_path() -> str:
    return os.path.join(os.environ.get("KEYRING_DIR", "/keyring"), "escrow.json")


def recovery_public(kr: Keyring, state=None) -> str | None:
    """The key to escrow to: the newest effective recovery key of the verified approvers chain. Without a genesis,
    only on a dev or test instance, the X-Wing public key in KEYRING_DEV_RECOVERY_PUB (base64url)."""
    if kr.genesis:
        if state is None:
            try:
                state = krchain.verified_state(circles_dir(), kr.dir)
            except krchain.ChainUnavailable:
                return None
        return krchain.recovery_pub(state)
    path = os.environ.get("KEYRING_DEV_RECOVERY_PUB", "")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def write_escrow(kr: Keyring, pub: str) -> str:
    path = escrow_path()
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(kr.escrow(pub))
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    return path


def in_use() -> dict:
    """{contour: [gens]} the sealed store still uses, from contour-seal's status (contour_seal.py)."""
    path = os.environ.get("KEYRING_SEALED_STATUS", "/sealed/status.json")
    try:
        with open(path, encoding="utf-8") as f:
            return {c: set(g) for c, g in (json.load(f).get("generations") or {}).items()}
    except (OSError, ValueError):
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="krcli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    g = sub.add_parser("grant")
    g.add_argument("principal")
    g.add_argument("contour")
    g.add_argument("--unwrap", action="store_true")
    r = sub.add_parser("revoke")
    r.add_argument("principal")
    r.add_argument("contour")
    ro = sub.add_parser("rotate")
    ro.add_argument("contour")
    rt = sub.add_parser("retire")
    rt.add_argument("contour")
    rt.add_argument("gen", type=int)
    rt.add_argument("--shred", action="store_true")
    rt.add_argument("--force", action="store_true", help="retire even if the sealed store's status says it is in use")
    sub.add_parser("escrow")
    rs = sub.add_parser("restore")
    rs.add_argument("--seed-file", required=True)
    sub.add_parser("accept-heads")
    dv = sub.add_parser("dev-recovery")
    dv.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        kr = keyring()
        if a.cmd == "status":
            print(json.dumps({"master": kr.has_master(), "genesis": kr.genesis, "keys": kr.keys(), "grants": kr.grants(),
                              "escrow": os.path.exists(escrow_path())}, indent=1))
        elif a.cmd in ("grant", "revoke"):
            if kr.genesis:
                print("This instance has a genesis: grants change only by a signed change from an approving device.",
                      file=sys.stderr)
                return 2
            if a.cmd == "grant":
                kr.set_grant(a.principal, a.contour, a.unwrap)
            else:
                kr.revoke(a.principal, a.contour)
            print(json.dumps(kr.grants(a.principal)))
        elif a.cmd == "rotate":
            print(json.dumps({"contour": a.contour, "gen": kr.rotate(a.contour)}))
        elif a.cmd == "retire":
            used = in_use().get(a.contour, set())
            if a.gen in used and not a.force:
                print(f"The sealed store still uses generation {a.gen}: run the re-wrap first.", file=sys.stderr)
                return 2
            kr.retire(a.contour, a.gen, shred=a.shred)
            print(json.dumps({"retired": [a.contour, a.gen]}))
        elif a.cmd == "escrow":
            pub = recovery_public(kr)
            if pub is None:
                print("No recovery public key yet (it comes with the genesis).", file=sys.stderr)
                return 2
            print(write_escrow(kr, pub))
        elif a.cmd == "restore":
            with open(a.seed_file, encoding="utf-8") as f:
                seed = bytes.fromhex(f.read().strip())
            with open(escrow_path(), "rb") as f:
                kr.restore(f.read(), seed)
            print("restored")
        elif a.cmd == "accept-heads":
            try:
                os.unlink(os.path.join(kr.dir, "marked"))
            except FileNotFoundError:
                pass
            print("the current heads count from the next check")
        elif a.cmd == "dev-recovery":
            if kr.genesis:
                print("This instance has a genesis: its recovery key is the one to escrow to.", file=sys.stderr)
                return 2
            import proto as P
            seed = secrets.token_bytes(32)
            fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(seed.hex())
            print(P.xwing_pub(seed))
    except KeyringError as e:
        print(e.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
