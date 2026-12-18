# SPDX-License-Identifier: AGPL-3.0-only
"""keyring/ (docs/CIRCLES.md §11): per-contour keys, grants, envelopes, rotation, backup and restore. Invented data."""
import base64
import json
import os
import pathlib
import shutil
import time

import pytest

import krchain
import krcli
import krprofile
import krserver
import proto as P
from frontdesk_kit import Owner
from krstore import Envelope, Keyring, KeyringError

H, M, W = "ct_health0", "ct_money00", "ct_work0000"     # invented contour ids
CANARY = b"CANARY-health-7f3a: the owner's invented test result"


def defs(tmp_path, separate=(H, M)):
    p = tmp_path / "defs.json"
    p.write_text(json.dumps({"contours": [{"id": c, "separate_storage": c in separate} for c in (H, M, W)]}))
    return str(p)


@pytest.fixture
def kr(tmp_path):
    k = Keyring(str(tmp_path / "kr"), defs_path=defs(tmp_path))
    k.init_master()
    return k


def test_a_caller_without_a_grant_gets_ciphertext_only(kr):
    kr.set_grant("component:contour-seal", H, unwrap=False)
    kr.set_grant("component:desk-export", H, unwrap=True)
    env = kr.seal("component:contour-seal", "edge:e1", [H], CANARY)
    assert CANARY not in env and b"CANARY" not in env
    # the sealer itself never reads it back; a component with no grant at all neither
    for who in ("component:contour-seal", "component:graph-tools", "profile:inbound"):
        with pytest.raises(KeyringError) as e:
            kr.open(who, "edge:e1", env)
        assert e.value.status == 403
    assert kr.open("component:desk-export", "edge:e1", env) == CANARY
    # the wrap-only sealer can check what it sealed without reading it
    import hashlib
    assert kr.check("component:contour-seal", "edge:e1", env, hashlib.sha256(CANARY).hexdigest())
    assert not kr.check("component:contour-seal", "edge:e1", env, hashlib.sha256(b"other").hexdigest())


def test_every_contour_of_an_item_needs_its_own_grant(kr):
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:contour-seal", M, False)
    env = kr.seal("component:contour-seal", "edge:e2", [M, H], CANARY)
    assert [c for c, _ in Envelope.load(env).layers] == [H, M]
    kr.set_grant("profile:direct", H, True)
    with pytest.raises(KeyringError):
        kr.open("profile:direct", "edge:e2", env)          # health alone is not enough
    kr.set_grant("profile:direct", M, True)
    assert kr.open("profile:direct", "edge:e2", env) == CANARY
    kr.revoke("profile:direct", M)
    with pytest.raises(KeyringError):
        kr.open("profile:direct", "edge:e2", env)          # revoked at once


def test_only_separate_contours_get_keys(kr):
    kr.set_grant("component:contour-seal", W, False)
    with pytest.raises(KeyringError) as e:
        kr.seal("component:contour-seal", "edge:e3", [W], b"x")
    assert e.value.status == 409
    k2 = Keyring(kr.dir + "-nodefs")                       # no definitions at all: nothing is sealed
    k2.init_master()
    k2.set_grant("component:contour-seal", H, False)
    with pytest.raises(KeyringError):
        k2.seal("component:contour-seal", "edge:e3", [H], b"x")


def test_an_envelope_is_bound_to_its_item_and_cannot_be_altered(kr):
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:desk-export", H, True)
    env = kr.seal("component:contour-seal", "edge:a", [H], CANARY)
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:b", env)    # moved to another item
    d = json.loads(env)
    d["ref"] = "edge:b"
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:b", json.dumps(d).encode())   # relabelled: the wrap is bound to it
    d = json.loads(env)
    ct = bytearray(base64.b64decode(d["ct"]))
    ct[0] ^= 1
    d["ct"] = base64.b64encode(bytes(ct)).decode()
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:a", json.dumps(d).encode())
    d = json.loads(env)
    d["layers"] = [[M, 1]]                                 # claims another contour: no key opens it
    kr.set_grant("component:desk-export", M, True)
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:a", json.dumps(d).encode())


def test_rotation_rewrap_and_retire(kr):
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:desk-export", H, True)
    old = kr.seal("component:contour-seal", "edge:r", [H], CANARY)
    assert Envelope.load(old).layers == ((H, 1),)
    assert kr.rotate(H) == 2
    new_seal = kr.seal("component:contour-seal", "edge:n", [H], b"later")
    assert Envelope.load(new_seal).layers == ((H, 2),)
    assert kr.open("component:desk-export", "edge:r", old) == CANARY      # the old generation still opens
    rewrapped = kr.rewrap("component:contour-seal", "edge:r", old)
    assert Envelope.load(rewrapped).layers == ((H, 2),)
    with pytest.raises(KeyringError):
        kr.retire(H, 2)                                    # the current key: only with shred
    kr.retire(H, 1)
    assert kr.open("component:desk-export", "edge:r", rewrapped) == CANARY
    with pytest.raises(KeyringError) as e:
        kr.open("component:desk-export", "edge:r", old)   # e.g. a copy in an old backup: gone for good
    assert e.value.status == 410
    raw = open(os.path.join(kr.dir, "keyring.db"), "rb").read()
    assert [k for k in kr.keys() if k["gen"] == 1][0]["retired"]
    # erased, not only marked: the sealed key itself is gone from the database
    assert kr.db.execute("SELECT sealed FROM kek WHERE contour = ? AND gen = 1", (H,)).fetchone()[0] is None
    kr.retire(H, 2, shred=True)                            # a crypto-shred of the whole contour
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:r", rewrapped)
    assert raw                                              # (the db file was readable throughout)


def test_backup_without_the_master_key_and_restore_with_the_recovery_key(kr, tmp_path):
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:desk-export", H, True)
    env = kr.seal("component:contour-seal", "edge:b1", [H], CANARY)
    seed = os.urandom(32)
    escrow = kr.escrow(P.xwing_pub(seed))
    assert kr.master() not in escrow and base64.b64encode(kr.master()) not in escrow
    # the backup: keyring.db and the escrow, never master.key
    restored = tmp_path / "restored"
    restored.mkdir()
    shutil.copy(os.path.join(kr.dir, "keyring.db"), restored / "keyring.db")
    k2 = Keyring(str(restored), defs_path=kr.defs_path)
    with pytest.raises(KeyringError):
        k2.init_master()                                   # sealed keys and no master: never a fresh one over them
    with pytest.raises(KeyringError):
        k2.open("component:desk-export", "edge:b1", env)
    with pytest.raises(KeyringError):
        k2.restore(escrow, os.urandom(32))                 # a wrong recovery key
    k2.restore(escrow, seed)
    assert k2.open("component:desk-export", "edge:b1", env) == CANARY
    assert oct(os.stat(restored / "master.key").st_mode & 0o777) == "0o600"
    with pytest.raises(KeyringError):
        k2.restore(escrow, seed)                           # never over a master key


def test_an_escrow_from_another_keyring_is_refused(kr, tmp_path):
    kr.set_grant("component:contour-seal", H, False)
    kr.seal("component:contour-seal", "edge:x", [H], b"x")
    other = Keyring(str(tmp_path / "other"))
    other.init_master()
    seed = os.urandom(32)
    k2dir = tmp_path / "k2"
    k2dir.mkdir()
    shutil.copy(os.path.join(kr.dir, "keyring.db"), k2dir / "keyring.db")
    k2 = Keyring(str(k2dir))
    with pytest.raises(KeyringError):
        k2.restore(other.escrow(P.xwing_pub(seed)), seed)


def _accept(owner):
    """The owner's app signs the current heads (heads.accept), as after a restore: after the reader found its marks
    missing."""
    time.sleep(0.005)
    owner.now_ms = int(time.time() * 1000) + 5
    st = owner.state()
    owner.commit("release", "heads.accept", "heads", {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in st.heads}})


def _first_run(kr, owner, cdir):
    krchain.sync(kr, cdir, lambda m: None)                 # finds its marks missing: nothing counts yet
    _accept(owner)
    return krchain.sync(kr, cdir, print)


def _grant(owner, principal, contour, unwrap=True, op="keyring.grant"):
    body = {"principal": principal, "contour": contour} | ({"unwrap": unwrap} if op == "keyring.grant" else {})
    return owner.commit("release", op, f"keyring:{principal}:{contour}", body)


def test_grants_come_from_the_signed_release_chain_once_there_is_a_genesis(kr, tmp_path):
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:desk-export", H, True)
    env = kr.seal("component:contour-seal", "edge:g", [H], CANARY)
    cdir = str(tmp_path / "circles")
    owner = Owner(cdir)
    logs = []
    st = _first_run(kr, owner, cdir)
    assert kr.genesis and st is not None
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:g", env)   # the host's grants no longer count
    _grant(owner, "component:desk-export", H)
    _grant(owner, "profile:inbound", H)
    _grant(owner, "profile:inbound", H, op="keyring.revoke")
    _grant(owner, "component:desk-export", M, unwrap="yes")               # not a boolean: never an unwrap
    krchain.sync(kr, cdir, logs.append)
    assert kr.open("component:desk-export", "edge:g", env) == CANARY
    assert kr.grants() == {"component:desk-export": {H: True, M: False}}
    # the newest effective recovery key is the genesis's own
    assert krchain.recovery_pub(st) == owner.genesis["recovery_pub"]


def test_a_chain_that_does_not_verify_leaves_no_grant(kr, tmp_path):
    kr.set_grant("component:contour-seal", H, False)
    env = kr.seal("component:contour-seal", "edge:f", [H], CANARY)
    cdir = str(tmp_path / "circles")
    owner = Owner(cdir)
    _grant(owner, "component:desk-export", H)
    rogue = P.new_key()                                     # desk-core signing a grant of its own
    with pytest.raises(Exception):  # noqa: B017 - chains.ChainError from append
        owner.commit("release", "keyring.grant", "keyring:x", {"principal": "profile:x", "contour": H, "unwrap": True}, key=rogue)
    _first_run(kr, owner, cdir)
    assert kr.open("component:desk-export", "edge:f", env) == CANARY
    # a record file changed under the keyring: nothing counts any more
    path = os.path.join(cdir, "log", "release", "0000000001.cbor")
    raw = bytearray(open(path, "rb").read())
    raw[-3] ^= 1
    open(path, "wb").write(bytes(raw))
    logs = []
    krchain.sync(kr, cdir, logs.append)
    assert logs and kr.grants() == {}
    with pytest.raises(KeyringError):
        kr.open("component:desk-export", "edge:f", env)


def test_a_fresh_set_up_counts_with_no_second_signature(kr, tmp_path):
    """The keyring running at the set-up takes the chains itself; one added hours later waits for a heads.accept."""
    for hours, held in ((0, {"component:desk-export": {H: True}}), (2, {})):
        cdir = str(tmp_path / f"circles-{hours}")
        owner = Owner(cdir, now_ms=int(time.time() * 1000) - hours * 3_600_000)
        _grant(owner, "component:desk-export", H)
        krchain.sync(kr, cdir, lambda m: None)
        assert kr.grants() == held


def test_after_a_restore_nothing_counts_until_the_app_accepts_the_heads(kr, tmp_path):
    kr.set_grant("component:contour-seal", H, False)
    env = kr.seal("component:contour-seal", "edge:m", [H], CANARY)
    cdir = str(tmp_path / "circles")
    owner = Owner(cdir, now_ms=int(time.time() * 1000) - 2 * 3_600_000)
    _grant(owner, "component:desk-export", H)
    _first_run(kr, owner, cdir)
    assert kr.open("component:desk-export", "edge:m", env) == CANARY
    # the restore comes after the last heads.accept: _accept signs it a few ms ahead of the clock, and one that is still
    # ahead when the keyring looks again would count as signed after that look
    while time.time() * 1000 <= owner.now_ms:
        time.sleep(0.002)
    shutil.rmtree(os.path.join(cdir, "marks"))             # marks are never backed up
    logs = []
    krchain.sync(kr, cdir, logs.append)
    krchain.sync(kr, cdir, logs.append)                    # and it stays so: an old heads.accept does not count
    assert kr.grants() == {} and len(logs) == 2
    _accept(owner)
    krchain.sync(kr, cdir, print)
    assert kr.open("component:desk-export", "edge:m", env) == CANARY


def test_the_cli_refuses_host_grants_after_a_genesis(tmp_path, monkeypatch):
    cdir = tmp_path / "circles"
    monkeypatch.setenv("KEYRING_DIR", str(tmp_path / "kr"))
    monkeypatch.setenv("CIRCLES_DIR", str(cdir))
    assert krcli.main(["grant", "profile:inbound", H, "--unwrap"]) == 0
    Owner(str(cdir))
    assert krcli.main(["grant", "profile:inbound", H, "--unwrap"]) == 2
    assert krcli.main(["dev-recovery", "--out", str(tmp_path / "seed")]) == 2


# ── the service: one socket per caller, profile tokens only through a relay ──────────────────────────────────────
def _sign(priv, payload):
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = priv.sign(krprofile.LABEL + body.encode())
    return body + "." + base64.urlsafe_b64encode(sig).decode().rstrip("=")


@pytest.fixture
def served(kr, tmp_path, socket_dir):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    priv = Ed25519PrivateKey.generate()
    pub = tmp_path / "profile.pub"
    pub.write_text(base64.b64encode(priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode())
    svc = krserver.Service(kr, relays=["graph-tools"], profile_pub=str(pub))
    sockets = pathlib.Path(socket_dir)
    servers = [krserver.serve_caller(svc, str(sockets), c) for c in ("graph-tools", "contour-seal", "desk-export")]
    yield kr, priv, sockets
    for s in servers:
        s.shutdown()
        s.server_close()


def test_the_service_answers_each_caller_as_itself(served):
    import keyring_client as KC
    kr, priv, sockets = served
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("profile:direct", H, True)
    seal = KC.Client(str(sockets / "contour-seal"))
    env = seal.seal("edge:s1", [H], CANARY)
    gt = KC.Client(str(sockets / "graph-tools"))
    assert gt.open([("edge:s1", env)]) == {}                        # graph-tools itself holds no grant
    assert seal.open([("edge:s1", env)]) == {}                      # nor the sealer
    now = int(time.time() * 1000)
    direct = _sign(priv, {"v": 1, "profile": "direct", "allowed": [], "full": True, "sid": "x", "tool": "recall", "exp": now + 60_000})
    inbound = _sign(priv, {"v": 1, "profile": "inbound", "allowed": [W], "full": False, "sid": "y", "tool": "recall", "exp": now + 60_000})
    assert gt.open([("edge:s1", env)], profile=direct) == {"edge:s1": CANARY}
    assert gt.open([("edge:s1", env)], profile=inbound) == {}
    expired = _sign(priv, {"v": 1, "profile": "direct", "allowed": [], "full": True, "sid": "x", "tool": "recall", "exp": now - 1})
    with pytest.raises(KC.Unavailable):
        gt.open([("edge:s1", env)], profile=expired)
    with pytest.raises(KC.Unavailable):
        seal.open([("edge:s1", env)], profile=direct)               # only the relay may act for a profile
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    forged = _sign(Ed25519PrivateKey.generate(), {"v": 1, "profile": "direct", "allowed": [], "full": True, "sid": "x", "tool": "recall", "exp": now + 60_000})
    with pytest.raises(KC.Unavailable):
        gt.open([("edge:s1", env)], profile=forged)


def test_the_service_refuses_a_wrong_token(served):
    import keyring_client as KC
    _, _, sockets = served
    (sockets / "desk-export" / "token").write_text("not-it")
    with pytest.raises(KC.Unavailable):
        KC.Client(str(sockets / "desk-export")).status()


def test_the_host_restores_from_the_owners_recovery_code(kr, tmp_path, monkeypatch):
    """PROTOCOL.md §6: the code with the recovery blob's salt gives the recovery seed; the escrow opens with it."""
    import io

    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    kr.set_grant("component:contour-seal", H, False)
    kr.set_grant("component:desk-export", H, True)
    env = kr.seal("component:contour-seal", "edge:rc", [H], CANARY)
    secret, salt = os.urandom(16), os.urandom(16)
    code = P.typed_code(secret)
    seed = Argon2id(salt=salt, length=64, iterations=3, lanes=1, memory_cost=262144).derive(secret)[:32]
    cdir = tmp_path / "circles"
    (cdir / "anchor").mkdir(parents=True)
    (cdir / "anchor" / "recovery-blob.cbor").write_bytes(P.dcbor({"v": 1, "salt": P.b64u(salt), "nonce": "", "ct": ""}))
    escrow = kr.escrow(P.xwing_pub(seed))
    restored = tmp_path / "restored"
    restored.mkdir()
    shutil.copy(os.path.join(kr.dir, "keyring.db"), restored / "keyring.db")
    (restored / "escrow.json").write_bytes(escrow)
    monkeypatch.setenv("KEYRING_DIR", str(restored))
    monkeypatch.setenv("CIRCLES_DIR", str(cdir))
    monkeypatch.setattr("sys.stdin", io.StringIO(P.typed_code(os.urandom(16)) + "\n"))
    assert krcli.main(["restore"]) == 1                     # another code
    monkeypatch.setattr("sys.stdin", io.StringIO(code + "\n"))
    assert krcli.main(["restore"]) == 0
    k2 = Keyring(str(restored), defs_path=kr.defs_path)
    k2.set_grant("component:desk-export", H, True)
    assert k2.open("component:desk-export", "edge:rc", env) == CANARY
