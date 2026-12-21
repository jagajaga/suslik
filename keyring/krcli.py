# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring from the host's terminal (docs/CIRCLES.md §11). The host is root on this stack (§3), so these commands
need no signature; what they may do is still narrow:

    status                                  keys (generations, no material) and grants
    grant <principal> <contour> [--unwrap]  a grant, only while the instance has no genesis (after it: signed changes)
    revoke <principal> <contour>            the same, the other way
    rotate <contour>                        a new key generation; run the re-wrap (contour-seal --rewrap), then retire
    retire <contour> <gen> [--shred]        erase an old generation once nothing sealed uses it; --shred: the current
                                            one too, so nothing of the contour ever opens again (also the way out
                                            for a key that is damaged and in no backup)
    escrow                                  (re)write escrow.json: the master key sealed to the newest effective
                                            recovery public key of the approvers chain; after the recovery code
                                            changed, first re-lock every stored key (keep_escrow)
    restore                                 take the master key back from escrow.json into a restored keyring: the
                                            owner types his recovery code (stdin; never an argument, so never in a
                                            shell history), the first one or the one that replaced it, which with
                                            its recovery blob's salt gives the recovery seed (frontdesk/PROTOCOL.md §6)
                                            Stop the keyring first, and start it after. What this host sealed
                                            before the backup's keyring.db was put here cannot be opened any more
    restore --seed-file F                   the same with the recovery seed itself (hex), for tests and dev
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
from krstore import Keyring, KeyringError, drop_escrows, fingerprint, recovery_rp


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
                state = krchain.verified_state(circles_dir())
            except krchain.ChainUnavailable:
                return None
        return krchain.recovery_pub(state, now_ms=int(kr.clock() * 1000))
    path = os.environ.get("KEYRING_DEV_RECOVERY_PUB", "")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def kept_escrows() -> list[str]:
    """The escrows that write_escrow kept, the newest first."""
    import glob
    return sorted(glob.glob(os.path.join(glob.escape(os.path.dirname(escrow_path())), "escrow.*.json")),
                  key=os.path.getmtime, reverse=True)


def read_escrow() -> tuple[bytes, dict]:
    """(escrow.json as it is, what it says: {} when there is none or it is damaged)."""
    try:
        with open(escrow_path(), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return b"", {}
    try:
        d = json.loads(raw)
    except ValueError:
        d = None
    return raw, d if isinstance(d, dict) else {}


def _write_file(path: str, data: bytes) -> None:
    with open(path + ".tmp", "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path + ".tmp", 0o640)
    os.replace(path + ".tmp", path)


def keep_copy(data: bytes) -> str:
    """An escrow kept beside escrow.json, as escrow.<its hash>.json: `restore` tries those too."""
    import hashlib
    path = os.path.join(os.path.dirname(escrow_path()), f"escrow.{hashlib.sha256(data).hexdigest()[:16]}.json")
    _write_file(path, data)
    return path


def write_escrow(kr: Keyring, pub: str, *, drop_fp: str | None = None) -> str:
    """Escrows the master key to `pub`, only when it is the one keyring.db needs (Keyring.check_master). An escrow
    of another master key, or a damaged one, is kept beside the new one, as escrow.<its hash>.json: `restore` tries
    those too. `drop_fp`: the master key a relock replaced, whose escrows go (it opens nothing current any more)."""
    kr.check_master()
    path = escrow_path()
    old, cur = read_escrow()
    if old and cur.get("fp") != fingerprint(kr.master()):
        keep_copy(old)
    _write_file(path, kr.escrow(pub))
    drop_escrows(os.path.dirname(path), fingerprint(kr.master()))          # what escrow.json now holds, once is enough
    if drop_fp:
        drop_escrows(os.path.dirname(path), drop_fp)
    return path


def changed_code_before(kr: Keyring, state=None) -> bool:
    """Whether the recovery code was changed, and that change took effect (a `recovery.rotate` not cancelled whose day
    has passed), by the verified approvers chain. False without a genesis or a chain that verifies."""
    if not kr.genesis:
        return False
    if state is None:
        try:
            state = krchain.verified_state(circles_dir())
        except krchain.ChainUnavailable:
            return False
    if state is None:
        return False
    now = int(kr.clock() * 1000)
    return any(not r["cancelled"] and r["effective_ms"] <= now for r in state.pending_rotations)


def keep_escrow(kr: Keyring, pub: str, state=None) -> str:
    """The escrow as the recovery key `pub` needs it; says what it did ("", "escrowed", "relocked").

    After the recovery code changed (`pub` is not the key the stored keys were last locked for: meta.relocked_for, or
    before any relock the escrow's own `rp`), every stored key is re-locked first (Keyring.relock): the new master
    key's escrow is written as a kept copy before keyring.db commits to it, so a backup taken at any moment holds an
    escrow that opens its keyring.db; then escrow.json, and the old master key's escrows are removed. A relock that
    committed but did not finish its escrow (a crash) is finished here first. A keyring that never re-locked
    (no meta.relocked_for: it predates re-locking) re-locks once if the code was already changed by then."""
    rp = recovery_rp(pub)
    done = ""
    pending = kr.pending_rotation_from()
    if pending:
        write_escrow(kr, pub, drop_fp=pending)
        kr.clear_pending_rotation()
        done = "escrowed"
    _, cur = read_escrow()
    base = kr.relocked_for() or cur.get("rp")
    if kr.relocked_for() is None and changed_code_before(kr, state):
        base = "before re-locking"                    # a change from before this keyring re-locked on one
    if base and base != rp:
        old_fp = kr.relock(rp, before_commit=lambda key: keep_copy(kr.escrow(pub, key=key)))
        write_escrow(kr, pub, drop_fp=old_fp)
        kr.clear_pending_rotation()
        return "relocked"
    if (cur.get("rp"), cur.get("fp")) != (rp, fingerprint(kr.master())):
        write_escrow(kr, pub)
        done = "escrowed"
    if kr.relocked_for() is None:
        kr.set_relocked_for(rp)
    return done


def recovery_blobs() -> tuple[list[dict], list[str]]:
    """Every recovery blob of this instance (frontdesk/PROTOCOL.md §6), the first code's, written with the genesis, and
    one for each code that replaced it, which desk-core keeps under desk/recovery/; and what could not be read."""
    import proto as P
    first, later = os.path.join("anchor", "recovery-blob.cbor"), os.path.join("desk", "recovery")
    names, out, bad = [first], [], []
    try:
        names += [os.path.join(later, n) for n in sorted(os.listdir(os.path.join(circles_dir(), later))) if n.endswith(".cbor")]
    except FileNotFoundError:
        pass
    except OSError:
        bad.append(later)
    for name in names:
        try:
            with open(os.path.join(circles_dir(), name), "rb") as f:
                blob = P.dcbor_decode(f.read(1 << 16))
            salt, nonce, ct = (P.unb64u(blob[k]) for k in ("salt", "nonce", "ct"))
            if len(salt) != 16:
                raise ValueError("salt")
        except (OSError, ValueError, KeyError, TypeError):
            bad.append(name)
            continue
        out.append({"salt": salt, "nonce": nonce, "ct": ct})
    return out, bad


def recovery_seed(code: str, escrow: bytes) -> bytes:
    """The recovery X-Wing seed from the owner's recovery code (frontdesk/PROTOCOL.md §6): Argon2id over the code's 16
    bytes with its blob's salt, t = 3, m = 256 MiB, p = 1, 64 bytes; the first 32 are the seed, the rest the blob's key.
    Each code has its own salt, and nothing says which blob a typed code belongs to: each is tried, and the right one
    gives the public key the escrow was sealed to (`rp`)."""
    import hashlib

    import proto as P
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    secret = P.untyped_code(code.strip())
    try:
        rp = json.loads(escrow)["rp"]
    except (ValueError, KeyError, TypeError) as e:
        raise KeyringError(422, "escrow.json is damaged: take it from the backup again") from e
    blobs, bad = recovery_blobs()
    unread = f" (not readable here: {', '.join(bad)})" if bad else ""
    if not blobs:
        raise KeyringError(422, f"no recovery blob{unread}: restore circles/anchor and circles/desk from the backup first")
    another = False
    for blob in blobs:
        out = Argon2id(salt=blob["salt"], length=64, iterations=3, lanes=1, memory_cost=262144).derive(secret)
        if hashlib.sha256(P.xwing_pub(out[:32]).encode()).hexdigest()[:32] == rp:
            return out[:32]
        try:
            AESGCM(out[32:]).decrypt(blob["nonce"], blob["ct"], b"suslik-recovery-blob-v1")
            another = True
        except (InvalidTag, ValueError):
            pass
    if another:
        raise KeyringError(422, "this is a recovery code of this instance, but the escrow was made for another one: "
                                "a new code counts a day after the change, so try the code from before or after it")
    raise KeyringError(422, "the escrow does not open with this recovery code. If the code is right, its recovery blob is "
                            "missing here: restore circles/anchor and circles/desk/recovery from the backup" + unread)


def sealed_status() -> tuple[dict, int | None]:
    """({contour: gens} the sealed store still uses, when contour-seal wrote that (seconds)), from its status.json
    (contour_seal.py); ({}, None) without one."""
    path = os.environ.get("KEYRING_SEALED_STATUS", "/sealed/status.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {c: set(g) for c, g in (d.get("generations") or {}).items()}, d.get("updated")
    except (OSError, ValueError, AttributeError):
        return {}, None


def in_use() -> dict:
    """{contour: [gens]} the sealed store still uses, from contour-seal's status (contour_seal.py)."""
    return sealed_status()[0]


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
    rs.add_argument("--seed-file", default=None)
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
            if keep_escrow(kr, pub) == "relocked":
                print("Re-locked every stored key for the new recovery code: run contour-seal (it re-wraps the sealed "
                      "store); the old key generations are retired once it has.", file=sys.stderr)
            print(escrow_path())
        elif a.cmd == "restore":
            if kr.has_master():
                raise KeyringError(409, "this keyring already has a master key")
            if a.seed_file:
                with open(a.seed_file, encoding="utf-8") as f:
                    seed = bytes.fromhex(f.read().strip())
            else:
                code = sys.stdin.readline()
            why = None
            for path in [escrow_path(), *kept_escrows()]:
                try:
                    with open(path, "rb") as f:
                        escrow = f.read()
                    kr.restore(escrow, seed if a.seed_file else recovery_seed(code, escrow))
                except (KeyringError, FileNotFoundError) as e:
                    why = why or e                  # what is wrong with escrow.json itself is what he is told
                    continue
                print(f"restored from {os.path.basename(path)}")
                return 0
            raise why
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
    except (ValueError, OSError) as e:          # a mistyped code, a missing blob or escrow: one line, no traceback
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
