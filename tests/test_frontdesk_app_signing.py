# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/vectors/app-signing.json, what the apps check before they sign or pin anything (PROTOCOL.md §15), and its
Python reference frontdesk/app_signing.py. An app must match each case's `ok`, so the tests the mutants run
(tests/test_frontdesk_release_mutants_app.py) compare that alone, and one test holds the `code`s. The file is replayed as
an app reads it; its builder's --check keeps it equal to the code. The day signer's and desk-export's own questions are
held to the same check in their tests. Invented names and values only."""
import copy
import json
import os
import subprocess
import sys

import pytest

import app_signing as A
import chains as CH
import core_ops as OPS
import desk_digest as DG
import proto as P
from release_world import HOUR, NOW, World, det, key

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V = json.load(open(os.path.join(ROOT, "frontdesk", "vectors", "app-signing.json"), encoding="utf-8"))


def names(section):
    return [c["name"] for c in V[section]["cases"]]


def test_the_file_is_what_the_code_makes():
    """Its builder is in tests/: the front desk's image has frontdesk/ alone (tests/test_stack.py)."""
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "app_signing_vectors.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_every_section_accepts_and_refuses():
    for s in ("recovery", "digest", "widens", "names", "bodies", "objects"):
        assert len(set(names(s))) == len(names(s))
        assert {c["ok"] for c in V[s]["cases"]} == {True, False}, s


def test_recovery_pins(tmp_path):
    states = {n: A.replay(c, str(tmp_path / str(i))) for i, (n, c) in enumerate(V["recovery"]["chains"].items())}
    for c in V["recovery"]["cases"]:
        code = A.recovery_code(c["pins"], c["derived_recovery_pub"], states[c["chain"]], c["now"])
        assert (code == "ok") is c["ok"], c["name"]


def test_the_genesis_pin_covers_every_field_but_the_blobs_hash_and_the_hmac():
    """The app fixes every other field before it seals the blob, so the pin is not circular; a genesis that differs in
    any of them is another one."""
    g = P.dcbor_decode(bytes.fromhex(V["recovery"]["chains"]["as enrolled"]["genesis_hex"]))
    pin = A.blob_pins(g, g["recovery_pub"])["genesis"]
    assert set(g) == P.GENESIS_KEYS
    for k in P.GENESIS_KEYS:
        assert (A.blob_pins({**g, k: "another"}, "")["genesis"] == pin) is (k in ("blob_sha256", "hmac")), k


def test_every_rotations_blob_pins_the_same_genesis_and_components(tmp_path):
    w = World(str(tmp_path / "circles"))
    before = A.blob_pins(w.state().genesis, "a")
    new, code = P.pub_of(key("another")), P.xwing_pub(det("another code"))
    w.commit("approvers", "recovery.rotate", "recovery", {
        "new": {"key": P.key_id(new), "pub": new}, "recovery_pub": code, "audit_pub": P.xwing_pub(det("another audit")),
        "blob_sha256": "e6" * 32}, signer=w.recovery)
    st = w.state()
    CH.settle_rotations(st, NOW + 48 * HOUR)
    assert st.recovery_pub == code and A.blob_pins(st.genesis, "a") == before


@pytest.mark.parametrize("c", V["digest"]["cases"], ids=names("digest"))
def test_digest_questions(c):
    assert (A.digest_code(c["from"], c["question"]) == "ok") is c["ok"]


def test_one_wrong_answer_drops_the_whole_question():
    good = next(c for c in V["digest"]["cases"] if c["name"] == "Is this your calendar?")
    bad = next(c for c in V["digest"]["cases"] if c["name"] == "behind Mine: a widening")["question"]["answers"][0]
    for n in range(3):
        q = copy.deepcopy(good["question"])
        q["answers"][n] = bad
        assert A.digest_code(good["from"], q) != "ok", n


@pytest.mark.parametrize("c", V["objects"]["cases"], ids=names("objects"))
def test_server_made_objects_open(c):
    o = V["objects"]
    code, opened = A.open_item(c["item"], c["sealed"], c["kind"], o["components"], bytes.fromhex(o["audit_seed_hex"]))
    assert (code == "ok", opened) == (c["ok"], c["opened"])
    if code == "ok" and c["kind"] == "digest" and c["served"]:       # a question: the app shows it
        assert A.digest_code(c["item"]["by"], opened) == "ok"


def test_a_code_says_why(tmp_path):
    """`code` is this reference's own word for the first thing wrong, which no app has to match."""
    o, got = V["objects"], []
    for i, c in enumerate(V["recovery"]["cases"]):
        st = A.replay(V["recovery"]["chains"][c["chain"]], str(tmp_path / str(i)))
        got.append((c, A.recovery_code(c["pins"], c["derived_recovery_pub"], st, c["now"])))
    got += [(c, A.digest_code(c["from"], c["question"])) for c in V["digest"]["cases"]]
    got += [(c, A.open_item(c["item"], c["sealed"], c["kind"], o["components"], bytes.fromhex(o["audit_seed_hex"]))[0])
            for c in o["cases"]]
    assert [(c["name"], code) for c, code in got] == [(c["name"], c["code"]) for c, _ in got]


def test_the_refused_objects_differ_from_a_good_one_in_one_thing():
    """The wrong hash is right over the decoded bytes, and the good item opens with the very same sealed text."""
    by = {c["name"]: c for c in V["objects"]["cases"]}
    bad = by["sealed_sha256 over the decoded bytes"]
    good = next(c for c in V["objects"]["cases"] if c["ok"] and c["sealed"] == bad["sealed"])
    assert bad["item"]["obj"] == {**good["item"]["obj"], "sealed_sha256": P.hx(P.unb64u(bad["sealed"]))}
    assert good["item"]["obj"]["sealed_sha256"] == P.hx(good["sealed"].encode("ascii"))


def test_sealed_parts_without_a_signature_open_too():
    o = V["objects"]
    seed = bytes.fromhex(o["audit_seed_hex"])
    auto = o["auto_summary"]
    assert [P.dcbor_decode(P.open_sealed(seed, "digest", x)) for x in auto["summary"]["sealed"]] == auto["opened"]
    for x in o["history"]["items"]:
        assert P.dcbor_decode(P.open_sealed(seed, "audit", x["sealed"])) == x["opened"]
    assert [c["name"] for c in o["cases"] if not c["served"]] == [
        "the sender's signed summary of automatic answers, which nothing writes or serves yet"]


def test_every_kind_of_question_a_signer_builds_has_an_object():
    built = {(c["item"]["by"], c["item"]["obj"]["kind"]) for c in V["objects"]["cases"]
             if c["ok"] and c["kind"] == "digest" and c["served"]}
    assert built == set(A.ANSWERS)


@pytest.mark.parametrize("c", V["lines"]["cases"], ids=names("lines"))
def test_an_outside_title_is_one_line_without_hidden_characters(c):
    assert A.one_line(c["in"]) == c["out"]
    assert len(c["out"].splitlines()) <= 1 and A.one_line(c["out"]) == c["out"]
    assert DG.plain(c["in"]) == c["out"]               # the day signer cleans it the same way before it seals it


@pytest.mark.parametrize("c", V["names"]["cases"], ids=names("names"))
def test_a_grant_is_signed_only_under_a_signed_name(c):
    assert A.granted_name(c["name_sha"], c["content"]) == c["line"]
    assert c["ok"] is (c["line"] is not None)


@pytest.mark.parametrize("c", V["widens"]["cases"], ids=names("widens"))
def test_a_widen_names_one_thing(c):
    leaf = {"chain": "release", "op": "policy.widen", "obj": c["obj"], "body": c["body"]}
    assert OPS.obj_ok(leaf) is c["ok"]
    assert (P.widen_target(c["body"]) is not None) is c["ok"]
    if not c["ok"]:                                   # whatever obj it claims
        for which in ("availability", "ct_open", "", "None"):
            assert not OPS.obj_ok({**leaf, "obj": f"widen:{c['body']['person']}:{which}"})


@pytest.mark.parametrize("c", V["bodies"]["cases"], ids=names("bodies"))
def test_a_signature_covers_exactly_the_text_shown(c):
    """`ok` in the file is the senders' answer to the whole signed decision; the app's own rule says the same."""
    assert A.body_ok(c["shown"], c["sentence"], c["leaf"]) is c["ok"]
    assert (c["code"] == "ok") is c["ok"]
