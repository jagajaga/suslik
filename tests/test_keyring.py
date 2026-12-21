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


def _code_and_blob():
    """A recovery code as the app makes it (PROTOCOL.md §6): the typed code, its X-Wing seed, and its blob."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    secret, salt, nonce = os.urandom(16), os.urandom(16), os.urandom(12)
    out = Argon2id(salt=salt, length=64, iterations=3, lanes=1, memory_cost=262144).derive(secret)
    ct = AESGCM(out[32:]).encrypt(nonce, P.dcbor({"audit_seeds": []}), b"suslik-recovery-blob-v1")
    return P.typed_code(secret), out[:32], P.dcbor({"v": 1, "salt": P.b64u(salt), "nonce": P.b64u(nonce), "ct": P.b64u(ct)})


def test_the_host_restores_with_the_code_that_replaced_the_first(kr, tmp_path, monkeypatch, capsys):
    """The owner changes the recovery code (recovery.rotate, through desk-core's own route); the keyring escrows to the
    new key once it counts, a day later. The host restores from that escrow with the new code, and from one made
    before that day with the first code; the other code of the two is refused in words that say why."""
    import io

    import chains as CH
    from frontdesk_core_kit import Kit
    kit = Kit(tmp_path / "desk")
    cdir, owner = kit.desk.dir, kit.owner
    code0, seed0, blob0 = _code_and_blob()
    CH.write_atomic(os.path.join(cdir, "anchor", "recovery-blob.cbor"), blob0)
    code1, seed1, blob1 = _code_and_blob()
    new = P.new_key()
    signed = kit.signed([("approvers", "recovery.rotate", "recovery", {          # with its audit key and wraps
        "new": {"key": P.key_id(P.pub_of(new)), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(seed1),
        "blob_sha256": P.hx(blob1)})], key=owner.recovery)
    s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**signed, "blob": P.b64u(blob1)})
    assert s == 200, out
    later = pathlib.Path(cdir) / "desk" / "recovery"
    (later / "0.cbor").write_bytes(b"not a blob")                                        # a damaged one stops nothing
    (later / "1.cbor").write_bytes(P.dcbor({"v": 1, "salt": 10 ** 12, "nonce": "", "ct": ""}))
    now = kit.desk.clock()
    assert krchain.recovery_pub(owner.state(), now) != P.xwing_pub(seed1)                # pending: not escrowed to yet
    assert krchain.recovery_pub(owner.state(), now + CH.RECOVERY_DELAY_MS + 1) == P.xwing_pub(seed1)
    monkeypatch.setenv("CIRCLES_DIR", cdir)

    def restore(name, seed, code):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        (d / "escrow.json").write_bytes(kr.escrow(P.xwing_pub(seed)))
        monkeypatch.setenv("KEYRING_DIR", str(d))
        monkeypatch.setattr("sys.stdin", io.StringIO(code + "\n"))
        rc = krcli.main(["restore"])
        return rc, capsys.readouterr().err, Keyring(str(d), defs_path=kr.defs_path)

    for name, seed, code, other in (("after", seed1, code1, code0), ("before", seed0, code0, code1)):
        rc, err, k = restore(name, seed, other)
        assert rc == 1 and "another one" in err and not k.has_master()
        rc, err, k = restore(name, seed, code)
        assert rc == 0, err
        assert k.master() == kr.master()
    rc, err, k = restore("wrong", seed1, P.typed_code(os.urandom(16)))
    assert rc == 1 and "does not open" in err and not k.has_master()
    # the right code without its blob: the owner must not think that the code is lost
    (later / f"{P.hx(blob1)}.cbor").write_bytes(blob1[:-3])
    rc, err, k = restore("damaged", seed1, code1)
    assert rc == 1 and "If the code is right" in err and P.hx(blob1) in err and not k.has_master()


@pytest.mark.parametrize("escrow", [b"[]", b"null", b"{", b'{"fp": "x"}'])
def test_a_damaged_escrow_is_said_to_be_damaged(tmp_path, monkeypatch, capsys, escrow):
    import io
    (tmp_path / "escrow.json").write_bytes(escrow)
    monkeypatch.setenv("KEYRING_DIR", str(tmp_path))
    monkeypatch.setenv("CIRCLES_DIR", str(tmp_path / "circles"))
    monkeypatch.setattr("sys.stdin", io.StringIO(P.typed_code(os.urandom(16)) + "\n"))
    assert krcli.main(["restore"]) == 1
    assert "escrow.json is damaged" in capsys.readouterr().err


@pytest.fixture
def escrowed(tmp_path, monkeypatch):
    """A keyring directory's life around its escrow: the owner's recovery seed, and the backup of a keyring that has
    sealed something (keyring.db and escrow.json, never master.key)."""
    class Life:
        seed, dir, old = os.urandom(32), tmp_path / "here", tmp_path / "old"

        def keyring(self, d=None):
            monkeypatch.setenv("KEYRING_DIR", str(d or self.dir))
            return Keyring(str(d or self.dir), defs_path=defs(tmp_path))

        def backup_restored(self):
            for n in ("keyring.db", "escrow.json"):
                shutil.copy(self.old / n, self.dir / n)

        def escrow(self):
            return (self.dir / "escrow.json").read_bytes()

        def kept(self):
            return sorted(p.read_bytes() for p in self.dir.glob("escrow.*.json"))

        def recovers(self, seed=None):
            """The master key that the escrow gives back beside the keyring.db that is there."""
            d = tmp_path / f"again{os.urandom(4).hex()}"
            d.mkdir()
            shutil.copy(self.dir / "keyring.db", d / "keyring.db")
            k = Keyring(str(d), defs_path=defs(tmp_path))
            k.restore(self.escrow(), seed or self.seed)
            return k.master()
    life = Life()
    life.pub = P.xwing_pub(life.seed)
    monkeypatch.setattr(krcli, "recovery_public", lambda kr, state=None: life.pub)
    a = life.keyring(life.old)
    a.init_master()
    a.set_grant("component:contour-seal", H, False)
    a.seal("component:contour-seal", "edge:1", [H], CANARY)
    krserver.ensure_escrow(a)
    life.a = a.master()
    return life


def test_the_escrow_follows_the_master_key_this_keyring_has(escrowed):
    """A backup from before anything was sealed, restored without `krcli restore`: the keyring makes a new master key,
    and the escrow that came with the backup holds the old one. What is sealed from now on must be recoverable."""
    first = escrowed.keyring()
    first.init_master()
    krserver.ensure_escrow(first)
    was = escrowed.escrow()
    krserver.ensure_escrow(first)
    assert escrowed.escrow() == was and escrowed.kept() == []              # the same key: not written again
    os.unlink(first.master_path)
    new = escrowed.keyring()
    assert new.init_master()
    krserver.ensure_escrow(new)
    assert escrowed.recovers() == new.master()
    assert escrowed.kept() == [was]                                        # and the one it replaced is kept
    escrowed.pub = P.xwing_pub(os.urandom(32))
    krserver.ensure_escrow(new)
    assert json.loads(escrowed.escrow())["rp"] != json.loads(was)["rp"]
    assert escrowed.kept() == [was]                                        # a rotation replaces the same key's escrow


@pytest.mark.parametrize("rotated", [False, True])
def test_a_backup_restored_over_a_keyring_with_its_own_master_key_keeps_its_escrow(escrowed, capsys, rotated):
    """keyring.db is the backup's, master.key this host's own: the escrow is the only copy of the key that opens it.
    Running since before (its files replaced under it) or started after, also after a change of the recovery code."""
    running = escrowed.keyring()
    running.init_master()
    running.set_grant("component:contour-seal", M, False)
    running.seal("component:contour-seal", "edge:2", [M], CANARY)
    krserver.ensure_escrow(running)
    running.db.execute("SELECT 1").fetchall()
    for n in ("keyring.db", "escrow.json"):
        os.unlink(escrowed.dir / n)                                        # as a restore puts a file in another's place
    escrowed.backup_restored()
    was = escrowed.escrow()
    if rotated:
        escrowed.pub = P.xwing_pub(os.urandom(32))
    started = escrowed.keyring()
    assert started.init_master() is False
    pub, escrowed.pub = escrowed.pub, None                                 # said before the recovery key is known, too
    krserver.ensure_escrow(escrowed.keyring())
    said = capsys.readouterr()
    assert "opens none of the sealed keys" in said.out + said.err
    escrowed.pub = pub
    for k, why in ((running, "keyring.db was replaced"), (started, "opens none of the sealed keys")):
        capsys.readouterr()
        krserver.ensure_escrow(k)
        krserver.ensure_escrow(k)
        assert escrowed.escrow() == was and escrowed.kept() == []
        said = capsys.readouterr()
        assert (said.out + said.err).count(why) == 1           # said once, not every minute
    assert krcli.main(["escrow"]) == 1 and escrowed.escrow() == was                    # nor by hand
    assert "krcli restore" in capsys.readouterr().err
    # nor is a key made that only the wrong master key opens: after it no master key would open all of keyring.db
    started.set_grant("component:contour-seal", M, False)
    for make in (lambda: started.seal("component:contour-seal", "edge:3", [M], CANARY), lambda: started.rotate(H),
                 lambda: running.rotate(M)):
        with pytest.raises(KeyringError) as e:
            make()
        assert e.value.status == 409
    assert escrowed.recovers() == escrowed.a
    # and the advice works
    os.rename(escrowed.dir / "master.key", escrowed.dir / "master.key.old")
    seed = escrowed.dir / "seed"
    seed.write_text(escrowed.seed.hex())
    assert krcli.main(["restore", "--seed-file", str(seed)]) == 0
    assert escrowed.keyring().master() == escrowed.a


def test_a_restore_beside_a_running_keyring_keeps_the_escrow(escrowed, tmp_path, capsys):
    running = escrowed.keyring()
    running.init_master()
    escrowed.backup_restored()
    was = escrowed.escrow()
    os.unlink(running.master_path)
    seed = tmp_path / "seed"
    seed.write_text(escrowed.seed.hex())
    assert krcli.main(["restore", "--seed-file", str(seed)]) == 0
    assert running.master() != escrowed.a                                  # it still works with the key it started with
    krserver.ensure_escrow(running)
    said = capsys.readouterr()
    assert escrowed.escrow() == was and "restart the keyring" in said.out + said.err
    running.set_grant("component:contour-seal", M, False)
    with pytest.raises(KeyringError) as e:                                 # a key under a master key that is nowhere else
        running.seal("component:contour-seal", "edge:3", [M], CANARY)
    assert e.value.status == 409
    again = escrowed.keyring()
    krserver.ensure_escrow(again)
    assert again.master() == escrowed.a and escrowed.escrow() == was


def test_a_kept_escrow_is_found_by_the_restore(escrowed, tmp_path, capsys):
    """The backup's escrow.json came first, its keyring.db a pass later: the keyring had already replaced the escrow."""
    k = escrowed.keyring()
    k.init_master()
    shutil.copy(escrowed.old / "escrow.json", escrowed.dir / "escrow.json")
    was = escrowed.escrow()
    krserver.ensure_escrow(k)
    assert escrowed.kept() == [was]
    escrowed.backup_restored()
    (escrowed.dir / "escrow.json").write_bytes(k.escrow(escrowed.pub))
    capsys.readouterr()
    krserver.ensure_escrow(escrowed.keyring())                             # its own key's escrow, and still said
    said = capsys.readouterr()
    assert "opens none of the sealed keys" in said.out + said.err
    os.rename(escrowed.dir / "master.key", escrowed.dir / "master.key.old")
    seed = tmp_path / "seed"
    seed.write_text(os.urandom(32).hex())
    assert krcli.main(["restore", "--seed-file", str(seed)]) == 1
    seed.write_text(escrowed.seed.hex())
    assert krcli.main(["restore", "--seed-file", str(seed)]) == 0
    again = escrowed.keyring()
    krserver.ensure_escrow(again)
    assert again.master() == escrowed.a == escrowed.recovers()             # and the next pass puts the escrow right


def test_one_damaged_key_is_not_taken_for_another_master_key(escrowed, capsys):
    k = escrowed.keyring()
    k.init_master()
    k.set_grant("component:contour-seal", H, False)
    k.set_grant("component:contour-seal", M, False)
    for c in (H, M):
        k.seal("component:contour-seal", f"edge:{c}", [c], CANARY)
    k.db.execute("UPDATE kek SET sealed = x'00' WHERE contour = ?", (H,))
    krserver.ensure_escrow(k)
    said = capsys.readouterr()
    assert "1 of the 2 sealed keys" in said.out + said.err and "leave master.key where it is" in said.out + said.err
    assert f"{H} 1" in said.out + said.err and f"{M} 1" not in said.out + said.err
    assert k.rotate(M) == 2                                                # the rest of the keyring goes on


def test_a_damaged_master_key_or_escrow_does_not_stop_the_keyring(escrowed, capsys):
    k = escrowed.keyring()
    k.init_master()
    for damaged in (b"[]", b"null", b"{"):
        (escrowed.dir / "escrow.json").write_bytes(damaged)
        krserver.ensure_escrow(k)
        assert escrowed.recovers() == k.master() and damaged in escrowed.kept()
    was = escrowed.escrow()
    (escrowed.dir / "master.key").write_bytes(b"short")
    capsys.readouterr()
    krserver.ensure_escrow(escrowed.keyring())
    said = capsys.readouterr()
    assert escrowed.escrow() == was and "master key is damaged" in said.out + said.err


def _sealed_status(path, store: dict, updated: float) -> None:
    """contour-seal's status.json as it writes it: the generations its envelopes use, and when."""
    gens: dict = {}
    for env in store.values():
        for c, g in json.loads(env)["layers"]:
            gens.setdefault(c, set()).add(g)
    path.write_text(json.dumps({"updated": int(updated), "generations": {c: sorted(g) for c, g in gens.items()}}))


def _rotate_code(kit, owner, seed, blob):
    new_key = P.new_key()
    signed = kit.signed([("approvers", "recovery.rotate", "recovery", {
        "new": {"key": P.key_id(P.pub_of(new_key)), "pub": P.pub_of(new_key)},
        "recovery_pub": P.xwing_pub(seed), "blob_sha256": P.hx(blob)})], key=owner.recovery)
    s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**signed, "blob": P.b64u(blob)})
    assert s == 200, out


def test_a_new_recovery_code_relocks_every_key_so_an_old_backup_and_code_open_nothing_current(tmp_path, monkeypatch, capsys):
    """The owner changes the recovery code. Once that counts, the keyring re-locks every stored key: a new master key,
    a new generation of every contour's key, the sealed store re-wrapped (contour-seal's pass, new data keys too), and
    the old generations retired once the store no longer uses them. An old backup with the old code then opens nothing
    the store holds now, a backup of now opens everything with the new code, and nothing changed hands meanwhile."""
    import io

    import chains as CH
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from frontdesk_core_kit import Kit
    from krstore import SEAL_LABEL, fingerprint, recovery_rp

    kit = Kit(tmp_path / "desk")
    cdir, owner = kit.desk.dir, kit.owner
    code0, seed0, blob0 = _code_and_blob()
    owner.genesis["recovery_pub"] = P.xwing_pub(seed0)
    owner.genesis["hmac"] = ""
    owner.genesis["hmac"] = P.genesis_mac(owner.secret, owner.genesis)
    CH.write_atomic(os.path.join(cdir, "anchor", "genesis.cbor"), P.dcbor(owner.genesis))
    CH.write_atomic(os.path.join(cdir, "anchor", "recovery-blob.cbor"), blob0)
    kdir, status = tmp_path / "kr", tmp_path / "status.json"
    monkeypatch.setenv("KEYRING_DIR", str(kdir))
    monkeypatch.setenv("CIRCLES_DIR", cdir)
    monkeypatch.setenv("KEYRING_SEALED_STATUS", str(status))
    now = lambda: kit.clock() / 1000  # noqa: E731
    kr = Keyring(str(kdir), defs_path=defs(tmp_path), clock=now)
    kr.init_master()
    kr.genesis = True
    for c in (H, M):
        _grant(owner, "component:contour-seal", c, unwrap=False)
        _grant(owner, "component:desk-export", c, unwrap=True)
    kr.replace_chain_grants(krchain.chain_grants(owner.state()))

    # the sealed store: two contours, H in its second generation (the first retired), an item under both
    store = {"edge:h1": kr.seal("component:contour-seal", "edge:h1", [H], b"h1")}
    assert kr.rotate(H) == 2
    store["edge:h1"] = kr.rewrap("component:contour-seal", "edge:h1", store["edge:h1"])
    kr.retire(H, 1)
    store["edge:h2"] = kr.seal("component:contour-seal", "edge:h2", [H], CANARY)
    store["edge:m1"] = kr.seal("component:contour-seal", "edge:m1", [M], b"m1")
    store["edge:hm"] = kr.seal("component:contour-seal", "edge:hm", [H, M], b"hm")
    plain = {"edge:h1": b"h1", "edge:h2": CANARY, "edge:m1": b"m1", "edge:hm": b"hm"}
    krserver.ensure_escrow(kr, owner.state())
    m0, esc0 = kr.master(), (kdir / "escrow.json").read_bytes()
    assert kr.relocked_for() == recovery_rp(P.xwing_pub(seed0))
    other = Keyring(str(tmp_path / "other"))
    other.init_master()
    other_esc = other.escrow(P.xwing_pub(seed0))
    (kdir / "escrow.other.json").write_bytes(other_esc)                  # another keyring's, kept: not this one's to drop
    old_store = dict(store)
    old_backup = tmp_path / "old-backup"
    old_backup.mkdir()
    for n in ("keyring.db", "escrow.json"):
        shutil.copy(kdir / n, old_backup / n)

    code1, seed1, blob1 = _code_and_blob()
    _rotate_code(kit, owner, seed1, blob1)
    krserver.ensure_escrow(kr, owner.state())                             # pending a day: nothing changes
    assert kr.master() == m0 and (kdir / "escrow.json").read_bytes() == esc0
    kit.clock.t += CH.RECOVERY_DELAY_MS + 1
    krserver.ensure_escrow(kr, owner.state())
    assert "re-locked every stored key" in capsys.readouterr().err
    m1 = kr.master()
    assert m1 != m0 and (kdir / "master.key").read_bytes() == m1 and not (kdir / "master.key.next").exists()
    assert oct(os.stat(kdir / "master.key").st_mode & 0o777) == "0o600"
    assert {k["contour"]: k["gen"] for k in kr.keys() if k["current"]} == {H: 3, M: 2}
    esc1 = json.loads((kdir / "escrow.json").read_bytes())
    assert (esc1["fp"], esc1["rp"]) == (fingerprint(m1), recovery_rp(P.xwing_pub(seed1)))
    assert sorted(p.read_bytes() for p in kdir.glob("escrow.*.json")) == [other_esc]
    assert kr.pending_rotation_from() is None and kr.relocked_for() == esc1["rp"]
    kr.check_master(every=True)
    for ref, env in store.items():                                       # the store still opens before its re-wrap
        assert kr.open("component:desk-export", ref, env) == plain[ref]

    # contour-seal has not passed since: its status is older than the re-lock, so nothing is retired
    _sealed_status(status, {}, now() - 1)                                 # whatever it lists
    krserver.ensure_escrow(kr, owner.state())
    assert not [k for k in kr.keys() if k["retired"] and (k["contour"], k["gen"]) != (H, 1)]
    # its pass re-wraps the whole store to the new generations, and its status lets the keyring retire the old ones
    store = {ref: kr.rewrap("component:contour-seal", ref, env) for ref, env in store.items()}
    kit.clock.t += 1000
    _sealed_status(status, store, now())
    krserver.ensure_escrow(kr, owner.state())
    assert "retired 2 key generations" in capsys.readouterr().err
    assert sorted((k["contour"], k["gen"]) for k in kr.keys() if not k["retired"]) == [(H, 3), (M, 2)]
    store["edge:after"] = kr.seal("component:contour-seal", "edge:after", [H, M], b"after")
    plain["edge:after"] = b"after"
    for ref, env in store.items():
        assert kr.open("component:desk-export", ref, env) == plain[ref]
    now_backup = tmp_path / "now-backup"
    now_backup.mkdir()
    for n in ("keyring.db", "escrow.json"):
        shutil.copy(kdir / n, now_backup / n)

    # the old backup, restored with the old code, opens nothing the store holds now
    k_old = Keyring(str(tmp_path / "old-restored"), defs_path=kr.defs_path)
    shutil.copy(old_backup / "keyring.db", tmp_path / "old-restored" / "keyring.db")
    k_old.restore(esc0, seed0)
    for c in (H, M):
        k_old.set_grant("component:desk-export", c, True)
    for ref, env in store.items():
        with pytest.raises(KeyringError):
            k_old.open("component:desk-export", ref, env)
        if ref in old_store:                                              # ...not even through its old envelope's data key
            assert k_old.open("component:desk-export", ref, old_store[ref]) == plain[ref]
            new = Envelope.load(env)
            with pytest.raises(InvalidTag):
                AESGCM(k_old._dek(Envelope.load(old_store[ref]))).decrypt(new.nonce, new.ct, SEAL_LABEL + new.header())
    # the old code opens neither escrow of now, beside keyring.db of now
    for esc in (esc0, (now_backup / "escrow.json").read_bytes()):
        d = tmp_path / f"try{os.urandom(3).hex()}"
        d.mkdir()
        shutil.copy(now_backup / "keyring.db", d / "keyring.db")
        with pytest.raises(KeyringError) as e:
            Keyring(str(d), defs_path=kr.defs_path).restore(esc, seed0)
        assert e.value.status == 422

    # the backup of now, with the new code (typed, as the owner would), opens everything; the old code is refused
    restored = tmp_path / "now-restored"
    restored.mkdir()
    for n in ("keyring.db", "escrow.json"):
        shutil.copy(now_backup / n, restored / n)
    monkeypatch.setenv("KEYRING_DIR", str(restored))
    monkeypatch.setattr("sys.stdin", io.StringIO(code0 + "\n"))
    assert krcli.main(["restore"]) == 1
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(code1 + "\n"))
    assert krcli.main(["restore"]) == 0, capsys.readouterr().err
    k_new = Keyring(str(restored), defs_path=kr.defs_path)
    for c in (H, M):
        k_new.set_grant("component:desk-export", c, True)
    assert k_new.master() == m1
    for ref, env in store.items():
        assert k_new.open("component:desk-export", ref, env) == plain[ref]


def test_a_cancelled_change_of_the_recovery_code_relocks_nothing(tmp_path, monkeypatch):
    """A recovery.rotate cancelled before it counts changes neither the master key nor any key."""
    import chains as CH
    from frontdesk_core_kit import Kit

    kit = Kit(tmp_path / "desk")
    cdir, owner = kit.desk.dir, kit.owner
    kdir = tmp_path / "kr"
    monkeypatch.setenv("KEYRING_DIR", str(kdir))
    monkeypatch.setenv("CIRCLES_DIR", cdir)
    kr = Keyring(str(kdir), defs_path=defs(tmp_path), clock=lambda: kit.clock() / 1000)
    kr.init_master()
    kr.genesis = True
    _grant(owner, "component:contour-seal", H, unwrap=False)
    _grant(owner, "component:desk-export", H, unwrap=True)
    kr.replace_chain_grants(krchain.chain_grants(owner.state()))
    env = kr.seal("component:contour-seal", "edge:c1", [H], CANARY)
    krserver.ensure_escrow(kr, owner.state())
    m0, esc0 = kr.master(), (kdir / "escrow.json").read_bytes()
    keks0 = kr.db.execute("SELECT contour, gen, sealed FROM kek ORDER BY contour, gen").fetchall()
    _, seed1, blob1 = _code_and_blob()
    _rotate_code(kit, owner, seed1, blob1)
    seq = owner.state().pending_rotations[-1]["seq"]
    cancel = kit.signed([("approvers", "recovery.cancel", "recovery", {"seq": seq})], key=owner.phone)
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", cancel)
    assert s == 200, out
    kit.clock.t += CH.RECOVERY_DELAY_MS + 1
    krserver.ensure_escrow(kr, owner.state())
    assert kr.master() == m0 and (kdir / "escrow.json").read_bytes() == esc0
    assert kr.db.execute("SELECT contour, gen, sealed FROM kek ORDER BY contour, gen").fetchall() == keks0
    assert kr.open("component:desk-export", "edge:c1", env) == CANARY


def test_krcli_escrow_relocks_after_the_recovery_code_changed(escrowed, capsys):
    """`krcli escrow` by hand after the recovery code changed re-locks too, and says what is left to do."""
    k = escrowed.keyring()
    k.init_master()
    k.set_grant("component:contour-seal", H, False)
    k.set_grant("component:desk-export", H, True)
    env = k.seal("component:contour-seal", "edge:cli", [H], CANARY)
    krserver.ensure_escrow(k)
    m0 = k.master()
    seed1 = os.urandom(32)
    escrowed.pub = P.xwing_pub(seed1)
    assert krcli.main(["escrow"]) == 0
    assert "run contour-seal" in capsys.readouterr().err
    again = escrowed.keyring()
    assert again.master() != m0 and escrowed.recovers(seed1) == again.master()
    assert [k["gen"] for k in again.keys() if k["current"]] == [2] and escrowed.kept() == []
    assert again.open("component:desk-export", "edge:cli", env) == CANARY


_RELOCK_STEP = """
import os, sys
sys.path.insert(0, {src!r})
import krcli
from krstore import Keyring
pub, step = open({pub!r}).read(), {step!r}
kr = Keyring({kdir!r}, defs_path={defs!r})


def after(name, fn, also=None):
    def run(*a, **kw):
        if also:
            also(*a, **kw)
        out = fn(*a, **kw)
        if step == name:
            os._exit(137)
        return out
    return run


def torn(*a):
    kr.db.execute("BEGIN IMMEDIATE")
    kr.db.execute("UPDATE kek SET sealed = randomblob(60) WHERE rowid = (SELECT min(rowid) FROM kek)")
    os._exit(137)


kr._stage_next_master = after("next staged", kr._stage_next_master)
krcli.keep_copy = after("escrow kept", krcli.keep_copy)
kr._relock_db = torn if step == "inside the transaction" else after("committed", kr._relock_db)
krcli.write_escrow = after("escrowed", krcli.write_escrow,
                           also=lambda *a, **kw: step == "master in place" and os._exit(137))
krcli.keep_escrow(kr, pub)
"""


@pytest.mark.parametrize("step", ["next staged", "escrow kept", "inside the transaction", "committed",
                                  "master in place", "escrowed"])
def test_a_relock_killed_at_any_step_leaves_the_old_keys_or_the_new_whole(tmp_path, monkeypatch, step):
    """The process dies (os._exit) at each step of a re-lock. After a start, every backup that could have been taken
    meanwhile opens with an escrow it holds, the keyring holds either the old keys or the new ones (never a mix), the
    next tick finishes the job, and no escrow of the old master key is left."""
    import subprocess
    import sys

    from krstore import fingerprint, recovery_rp
    kdir, dpath = tmp_path / "kr", defs(tmp_path)
    seed0, seed1 = os.urandom(32), os.urandom(32)
    pub = [P.xwing_pub(seed0)]
    monkeypatch.setenv("KEYRING_DIR", str(kdir))
    monkeypatch.setattr(krcli, "recovery_public", lambda kr, state=None: pub[0])
    kr = Keyring(str(kdir), defs_path=dpath)
    kr.init_master()
    for c in (H, M):
        kr.set_grant("component:contour-seal", c, False)
        kr.set_grant("component:desk-export", c, True)
    envs = {"edge:h": kr.seal("component:contour-seal", "edge:h", [H], CANARY),
            "edge:m": kr.seal("component:contour-seal", "edge:m", [M], b"m")}
    plain = {"edge:h": CANARY, "edge:m": b"m"}
    krserver.ensure_escrow(kr)
    m0 = kr.master()
    pub[0] = P.xwing_pub(seed1)
    (tmp_path / "pub").write_text(pub[0])
    code = _RELOCK_STEP.format(src=str(pathlib.Path(krcli.__file__).resolve().parent), pub=str(tmp_path / "pub"),
                               kdir=str(kdir), defs=dpath, step=step)
    r = subprocess.run([sys.executable, "-c", code], check=False,
                       env={**os.environ, "KEYRING_DIR": str(kdir), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    assert r.returncode == 137

    def opens_from_backup():
        """A backup taken now (keyring.db and every escrow, never master.key) restores with one of the two codes."""
        for seed in (seed0, seed1):
            for esc in [kdir / "escrow.json", *kdir.glob("escrow.*.json")]:
                d = tmp_path / f"b{os.urandom(3).hex()}"
                d.mkdir()
                shutil.copy(kdir / "keyring.db", d / "keyring.db")
                try:
                    k = Keyring(str(d), defs_path=dpath)
                    k.restore(esc.read_bytes(), seed)
                except KeyringError:
                    continue
                return k.master()
        return None
    before_start = opens_from_backup()
    restarted = Keyring(str(kdir), defs_path=dpath)                      # the next start finishes or drops it
    assert not (kdir / "master.key.next").exists()
    restarted.check_master(every=True)
    assert before_start == restarted.master()                            # the backup of that moment opened its keys
    if step in ("next staged", "escrow kept", "inside the transaction"):
        assert restarted.master() == m0
        assert restarted.relocked_for() == recovery_rp(P.xwing_pub(seed0))
        assert list(kdir.glob("escrow.*.json")) == []                    # the escrow made for the dropped key went too
    else:
        assert restarted.master() != m0
    for ref, env in envs.items():
        assert restarted.open("component:desk-export", ref, env) == plain[ref]
    krserver.ensure_escrow(restarted)
    final = restarted.master()
    assert final != m0 and restarted.pending_rotation_from() is None
    assert restarted.relocked_for() == recovery_rp(pub[0])
    assert [k["gen"] for k in restarted.keys() if k["current"]] == [2, 2]
    assert list(kdir.glob("escrow.*.json")) == []
    d = json.loads((kdir / "escrow.json").read_bytes())
    assert (d["fp"], d["rp"]) == (fingerprint(final), recovery_rp(pub[0]))
    assert opens_from_backup() == final
    for ref, env in envs.items():
        assert restarted.open("component:desk-export", ref, env) == plain[ref]


@pytest.mark.parametrize("first", ["a new key", "an open"])
def test_a_running_keyring_follows_a_relock_made_by_hand(escrowed, first):
    """`krcli escrow` by hand re-locks while the keyring runs: the running keyring takes the new master key before it
    opens or makes anything, so it neither fails until a restart nor seals a new key under the old master key."""
    running = escrowed.keyring()
    running.init_master()
    for c in (H, M):
        running.set_grant("component:contour-seal", c, False)
        running.set_grant("component:desk-export", c, True)
    env = running.seal("component:contour-seal", "edge:run", [H], CANARY)
    krserver.ensure_escrow(running)
    m0 = running.master()
    seed1 = os.urandom(32)
    escrowed.pub = P.xwing_pub(seed1)
    assert krcli.main(["escrow"]) == 0                                     # another process: the host's terminal
    if first == "an open":                                                # old data, before any new key
        assert running.open("component:desk-export", "edge:run", env) == CANARY
    # a contour's first key: under the new master key
    later = running.seal("component:contour-seal", "edge:new", [M], b"a contour's first key, after the relock")
    assert running.open("component:desk-export", "edge:run", env) == CANARY
    assert running.master() != m0
    restarted = escrowed.keyring()
    restarted.check_master(every=True)
    assert restarted.open("component:desk-export", "edge:new", later) == b"a contour's first key, after the relock"
    assert escrowed.recovers(seed1) == restarted.master()


def test_a_code_changed_before_re_locking_existed_re_locks_once(tmp_path, monkeypatch):
    """The recovery code was changed while the keyring did not re-lock yet (it predates it): the escrow already went to
    the new code, under the old keys. The first tick of a keyring that re-locks does it once, and then never again."""
    import chains as CH
    from frontdesk_core_kit import Kit
    from krstore import recovery_rp

    kit = Kit(tmp_path / "desk")
    cdir, owner = kit.desk.dir, kit.owner
    kdir = tmp_path / "kr"
    monkeypatch.setenv("KEYRING_DIR", str(kdir))
    monkeypatch.setenv("CIRCLES_DIR", cdir)
    kr = Keyring(str(kdir), defs_path=defs(tmp_path), clock=lambda: kit.clock() / 1000)
    kr.init_master()
    kr.genesis = True
    _grant(owner, "component:contour-seal", H, unwrap=False)
    _grant(owner, "component:desk-export", H, unwrap=True)
    kr.replace_chain_grants(krchain.chain_grants(owner.state()))
    env = kr.seal("component:contour-seal", "edge:before", [H], CANARY)
    _, seed1, blob1 = _code_and_blob()
    _rotate_code(kit, owner, seed1, blob1)
    kit.clock.t += CH.RECOVERY_DELAY_MS + 1
    krcli.write_escrow(kr, P.xwing_pub(seed1))                            # what the keyring before re-locking did
    m0 = kr.master()
    assert kr.relocked_for() is None
    krserver.ensure_escrow(kr, owner.state())
    m1 = kr.master()
    assert m1 != m0 and kr.relocked_for() == recovery_rp(P.xwing_pub(seed1))
    assert [k["gen"] for k in kr.keys() if k["current"]] == [2]
    assert kr.open("component:desk-export", "edge:before", env) == CANARY
    krserver.ensure_escrow(kr, owner.state())
    assert kr.master() == m1 and [k["gen"] for k in kr.keys() if k["current"]] == [2]
