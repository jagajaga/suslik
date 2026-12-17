# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/vectors/askers-fold.json, the askers fold every reader shares (PROTOCOL.md §4), through desk-gate's own
fold. desk-gate keeps no per-device state field; its View maps onto the vector's four states like this, newest
first: a credential in `revoked_creds` is revoked, in `confirmed` confirmed, with an `asker.nonce` of its own asker
nonce_sent, and named by `asker.pending` (`known_creds`) pending. An asker is revoked in `revoked_askers` and
suspended in `suspended_askers`, and her `token_sha256` is the one link of hers in `invites` (none: null)."""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "frontdesk")]
import chains as CH  # noqa: E402
import gate as G  # noqa: E402
import proto as P  # noqa: E402
from frontdesk_kit import log_dirs  # noqa: E402

VECTOR = os.path.join(ROOT, "frontdesk", "vectors", "askers-fold.json")
# the vector as fd-release made it (wip/askers-fold-on-core at 7748ce82), byte for byte: a re-vendor changes this pin
VECTOR_SHA256 = "4516cafd32a14314396a7cb35a7523eaa9c64014e683792569d2e74743c54176"
with open(VECTOR, encoding="utf-8") as f:
    VEC = json.load(f)


def test_the_vector_is_the_one_every_reader_shares():
    import hashlib
    with open(VECTOR, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == VECTOR_SHA256


def device(v: G.View, asker: str, cred: str) -> str:
    if cred in v.revoked_creds:
        return "revoked"
    if (asker, cred) in v.confirmed:
        return "confirmed"
    if v.nonces.get(cred, (None,))[0] == asker:
        return "nonce_sent"
    return "pending"


def askers(v: G.View) -> dict:
    tokens: dict = {}
    for tok, inv in v.invites.items():                  # the newest link alone: one token per asker, in every reader
        assert inv["asker"] not in tokens, f"two links open {inv['asker']}"
        tokens[inv["asker"]] = tok
    out = {a: {"person": p, "revoked": a in v.revoked_askers, "suspended": a in v.suspended_askers, "creds": {},
               "token_sha256": tokens.get(a)} for a, p in v.persons.items()}
    for cred, asker in v.known_creds.items():
        out[asker]["creds"][cred] = device(v, asker, cred)
    for cred, shared in v.shared.items():               # one key named for several askers: revoked under each
        for asker in shared:
            out[asker]["creds"][cred] = device(v, asker, cred)
    for cred in v.revoked_creds - v.known_creds.keys() - v.shared.keys():
        raise AssertionError(f"a revoked credential the chain never registered: {cred}")
    return out


def steps():
    return [pytest.param(i, id=f"{i:02d} {s['what']}") for i, s in enumerate(VEC["steps"])]


@pytest.fixture(scope="module")
def views(tmp_path_factory):
    """Each step's view: the genesis and the records up to it, verified (chains.verify) and folded (gate.fold)."""
    d = str(tmp_path_factory.mktemp("fold"))
    log_dirs(d)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(VEC["genesis_hex"]))
    out = []
    for step in VEC["steps"]:
        raw = bytes.fromhex(step["record_hex"])
        rec = P.dcbor_decode(raw)
        CH.write_atomic(CH.record_path(d, rec["chain"], rec["seq"]), raw)
        out.append(G.fold(CH.verify(d)))
    return out


@pytest.mark.parametrize("i", steps())
def test_desk_gate_folds_the_askers_chain_as_every_reader_does(views, i):
    step = VEC["steps"][i]
    assert askers(views[i]) == step["askers"], step["what"]


def test_a_repeated_asker_peer_keeps_the_suspension(tmp_path):
    """A peer asker's `asker.peer` (obj = the asker id, body {person, root}) said again, as a federation re-pin does,
    neither lifts nor resets her suspension: only an `asker.suspend` with `on: false` does (fail closed)."""
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from frontdesk_kit import Owner
    o = Owner(str(tmp_path))
    peer = {"person": "pe_kim", "root": "ab" * 32}
    o.commit("askers", "asker.peer", "as_kim", peer)
    o.commit("askers", "asker.suspend", "as_kim", {"asker": "as_kim", "on": True})
    for _ in range(2):
        o.commit("askers", "asker.peer", "as_kim", peer)
        assert "as_kim" in G.fold(CH.verify(str(tmp_path))).suspended_askers
    o.commit("askers", "asker.suspend", "as_kim", {"asker": "as_kim", "on": False})
    assert "as_kim" not in G.fold(CH.verify(str(tmp_path))).suspended_askers


def test_an_invite_whose_obj_is_not_its_asker_changes_nothing(tmp_path):
    """An `asker.invite` whose leaf obj is not the asker its body names is malformed, and every reader refuses it the
    same way, with no change: the senders key an invite by its obj and desk-gate by its body, so taking it would let
    the two disagree on who was invited (PROTOCOL.md §4)."""
    import hashlib
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from frontdesk_kit import Owner
    o = Owner(str(tmp_path))
    tok = hashlib.sha256(b"an invented token").hexdigest()
    body = {"asker": "as_kim", "person": "pe_kim", "token_sha256": tok, "fingerprint": ""}
    o.commit("askers", "asker.invite", "as_lee", body)
    v = G.fold(CH.verify(str(tmp_path)))
    assert (v.persons, v.invites, v.invited_at) == ({}, {}, {})
    o.commit("askers", "asker.invite", "as_kim", body)
    v = G.fold(CH.verify(str(tmp_path)))
    assert v.persons == {"as_kim": "pe_kim"} and v.invites[tok]["asker"] == "as_kim"
