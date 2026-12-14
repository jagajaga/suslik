# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/proto.py against the shared vectors (frontdesk/vectors/, frontdesk/PROTOCOL.md): the bytes the apps, the
asker page, the gateway and federation agree on. Invented values only."""
import copy
import json
import os
import subprocess
import sys

import pytest

import proto as P

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VEC = os.path.join(ROOT, "frontdesk", "vectors")


def vec(name):
    with open(os.path.join(VEC, name), encoding="utf-8") as f:
        return json.load(f)


def test_the_vectors_are_what_the_generator_writes():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "frontdesk", "make_vectors.py"), "--check"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_dcbor_matches_the_vectors_both_ways():
    v = vec("dcbor.json")
    for case in v["ok"]:
        assert P.dcbor(case["json"]).hex() == case["cbor_hex"]
        assert P.dcbor_decode(bytes.fromhex(case["cbor_hex"])) == case["json"]
    for case in v["bad_json"]:
        if case["why"] == "a duplicate key":
            continue                                       # JSON parsers keep the last; the decoder side is below
        with pytest.raises(P.ProtoError):
            P.dcbor(json.loads(case["json"]))
    for case in v["bad_cbor"]:
        with pytest.raises(P.ProtoError):
            P.dcbor_decode(bytes.fromhex(case["cbor_hex"]))
    with pytest.raises(P.ProtoError):
        P.dcbor_decode(bytes.fromhex("a2616101616102"))    # a duplicate key


def test_key_ids():
    for k in vec("keys.json")["keys"]:
        assert P.key_id(k["pub"]) == k["key_id"]
        from cryptography.hazmat.primitives.asymmetric import ec
        priv = ec.derive_private_key(int(k["priv_scalar_hex"], 16), ec.SECP256R1())
        assert P.pub_of(priv) == k["pub"]


@pytest.mark.parametrize("case", vec("envelope.json")["cases"], ids=lambda c: c["name"])
def test_envelopes_verify_and_every_tampered_copy_fails(case):
    env = case["env"]
    assert P.commitment(env).hex() == case["C_hex"]
    assert P.label_for(env["op"]).decode() == case["label"]
    for item in case["leaves"]:
        assert P.leaf_hash(item["leaf"]).hex() == item["leaf_hash"]
        assert P.merkle_root_from(P.leaf_hash(item["leaf"]), item["index"], item["path"]).hex() == case["root_hex"]
        assert P.verify_leaf(env, item["leaf"], item["index"], item["path"], case["sig"], case["pub"])
        # the asker page's check, from C alone
        assert P.verify_page_leaf(case["C_hex"], env["heads"]["approvers"], env["op"], item["leaf"], item["index"],
                                  item["path"], case["sig"], case["pub"])
    assert P.envelope_message(env, bytes.fromhex(case["root_hex"])).hex() == case["msg_hex"]
    first = case["leaves"][0]
    for t in case["tampered"]:
        e, leaf, index = copy.deepcopy(env), copy.deepcopy(first["leaf"]), first["index"]
        e.update(t.get("env_patch", {}))
        leaf.update(t.get("leaf0_patch", {}))
        index = t.get("index0", index)
        assert not P.verify_leaf(e, leaf, index, first["path"], case["sig"], case["pub"]), t["why"]


def test_a_change_leaf_cannot_pass_as_a_decision_and_types_are_closed():
    case = vec("envelope.json")["cases"][1]
    page = copy.deepcopy(case["leaves"][0])
    page["leaf"]["t"] = "change"
    assert not P.verify_leaf(case["env"], page["leaf"], page["index"], page["path"], case["sig"], case["pub"])
    with pytest.raises(P.ProtoError):
        P.leaf_hash({"t": "note", "salt": P.salt()})
    with pytest.raises(P.ProtoError):
        P.leaf_hash({"t": "change", "salt": "AAAA"})        # not 128 bits


def test_a_decide_signature_is_not_a_change_signature():
    case = vec("envelope.json")["cases"][1]
    env = dict(case["env"], op="policy.set")
    item = case["leaves"][0]
    assert not P.verify_leaf(env, item["leaf"], item["index"], item["path"], case["sig"], case["pub"])


def test_a_signature_by_another_key_fails():
    case = vec("envelope.json")["cases"][0]
    other = vec("keys.json")["keys"][1]["pub"]
    item = case["leaves"][0]
    assert not P.verify_leaf(case["env"], item["leaf"], item["index"], item["path"], case["sig"], other)


def test_the_merkle_path_hides_the_batch_size():
    hs = [P.H(bytes([i])) for i in range(3)]
    root, paths = P.merkle(hs)
    assert all(len(p) == P.MERKLE_DEPTH for p in paths)
    root2, paths2 = P.merkle(hs)
    assert root != root2 and paths[0][1] != paths2[0][1]   # padding is fresh randomness, never a known constant


def test_component_signatures():
    v = vec("component.json")
    assert P.component_message(v["component"], v["kind"], v["obj"]).hex() == v["msg_hex"]
    assert P.component_verify(v["pub"], v["component"], v["kind"], v["obj"], v["sig"])
    assert not P.component_verify(v["pub"], "desk-gate", v["kind"], v["obj"], v["sig"])
    assert not P.component_verify(v["pub"], v["component"], "slice", v["obj"], v["sig"])
    assert not P.component_verify(v["pub"], v["component"], v["kind"], {**v["obj"], "state": "closed"}, v["sig"])


def test_sealing_opens_only_with_its_key_and_purpose():
    v = vec("seal.json")
    seed = bytes.fromhex(v["seed_hex"])
    assert P.xwing_pub(seed) == v["pub"]
    assert P.open_sealed(seed, v["purpose"], v["sealed"]).decode() == v["plaintext"]
    with pytest.raises(Exception):
        P.open_sealed(seed, "digest", v["sealed"])
    with pytest.raises(Exception):
        P.open_sealed(bytes(32), v["purpose"], v["sealed"])
    fresh = P.seal(v["pub"], "audit", b"x")
    assert P.open_sealed(seed, "audit", fresh) == b"x"


def test_asker_bytes():
    v = vec("asker.json")
    assert P.ask_sha256(v["ask"]) == v["ask_sha256"]
    w = v["webauthn"]
    assert P.b64u(P.webauthn_challenge(w["gate_nonce"], w["ts"], v["ask_sha256"])) == w["challenge_b64u"]
    c = v["confirm"]
    assert P.confirmation_code(c["cred_pub"], c["asker"], c["nonce"]) == c["code"]
    t = v["typed_code"]
    assert P.typed_code(bytes.fromhex(t["secret_hex"])) == t["code"]
    assert P.untyped_code(t["code"].lower()).hex() == t["secret_hex"]
    # stripping owner_only, or rewording, changes what the passkey signed
    assert P.ask_sha256({**v["ask"], "owner_only": True}) != v["ask_sha256"]
    assert P.ask_sha256({**v["ask"], "text": v["ask"]["text"] + " "}) != v["ask_sha256"]
    with pytest.raises(P.ProtoError):
        P.ask_sha256({**v["ask"], "extra": 1})


def test_base64url_has_one_spelling():
    with pytest.raises(P.ProtoError):
        P.unb64u("AB")          # 'B' leaves stray bits in a 1-byte value
    with pytest.raises(P.ProtoError):
        P.unb64u("AA==")
    assert P.unb64u("AA") == b"\x00"
