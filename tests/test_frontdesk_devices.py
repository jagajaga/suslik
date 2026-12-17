# SPDX-License-Identifier: AGPL-3.0-only
"""The devices' key-agreement keys and the audit key that changes with every revocation and rotation (PROTOCOL.md §14;
frontdesk/devices.py, chains.py, core_routes.py). Invented keys only."""
from __future__ import annotations

import json
import os

import pytest

import chains as CH
import devices as DV
import proto as P
from frontdesk_core_kit import Kit

DAY = 86400_000


def kid(k):
    return P.key_id(P.pub_of(k))


@pytest.fixture()
def kit(tmp_path):
    return Kit(tmp_path)


def add(kit, key=None, **over):
    new = P.new_key()
    signed = kit.signed([("approvers", "approver.add", f"approver:{kid(new)}", {
        "key": kid(new), "pub": P.pub_of(new), "kind": "hardware"})], key=key)
    s, out = kit.call("POST", "/v1/approvers", {**signed, **over})
    assert s == 200, out
    return new


def revoking(kit, target, key=None):
    return kit.signed([("approvers", "approver.revoke", f"approver:{kid(target)}", {"key": kid(target)})], key=key)


def revoke(kit, target, key=None):
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(target)}", revoking(kit, target, key))
    assert s == 200, out
    return kit.owner.state().records["approvers"][-1].seq


def held(kit, key) -> list:
    """The audit seeds a device ends up with from what desk-core serves it: its own entry in every generation, each
    checked against the hash in the signed chain, as its app does."""
    _, out = kit.call("GET", "/v1/approvers/audit-keys")
    recs = {r.seq: r for r in kit.owner.state().records["approvers"]}
    seeds = []
    for g in out["generations"]:
        assert P.dhash(g["wraps"]) == recs[g["seq"]].body["wraps_sha256"] == g["wraps_sha256"]
        w = g["wraps"]["devices"].get(kid(key))
        for x in P.open_seeds(kit.owner.agree_seeds[kid(key)], "device", w) if w else []:
            if x not in seeds:
                seeds.append(x)
    return seeds


def opens(seed, purpose, sealed) -> bool:
    try:
        P.open_sealed(seed, purpose, sealed)
        return True
    except Exception:                               # noqa: BLE001 - another key's
        return False


def last_audit(kit):
    return kit.desk.db.q("SELECT sealed FROM audit ORDER BY seq DESC LIMIT 1")[0]["sealed"]


def test_what_is_sealed_after_a_revocation_opens_on_every_other_device_and_not_on_the_revoked_one(kit):
    mac, tablet = add(kit), add(kit)
    assert held(kit, mac) == held(kit, tablet) == [kit.owner.audit_seed]
    revoke(kit, tablet)
    new = kit.owner.audit_seeds[-1]
    _, out = kit.call("GET", "/v1/approvers/audit-keys")
    assert out["audit_pub"] == P.xwing_pub(new) != kit.owner.genesis["audit_pub"]
    assert held(kit, mac) == [kit.owner.audit_seed, new] and held(kit, tablet) == [kit.owner.audit_seed]
    assert opens(new, "audit", last_audit(kit))                                    # the revocation's own audit row
    assert not opens(kit.owner.audit_seed, "audit", last_audit(kit))
    # a digest question is sealed to it too, and a device added now opens the whole history
    import desk_digest as DG
    assert DG.audit_pub(kit.desk.state(), kit.clock()) == P.xwing_pub(new)
    assert held(kit, add(kit)) == [kit.owner.audit_seed, new]


def test_the_recovery_code_opens_every_audit_key(kit):
    mac, tablet = add(kit), add(kit)
    for k in (mac, tablet):
        revoke(kit, k)
    kit.desk.db.set_meta("recovery_blob_test", 1)
    CH.write_atomic(os.path.join(kit.dir, "anchor", "recovery-blob.cbor"), b"blob")
    import core_routes  # noqa: F401
    wraps = DV.recovery_wraps(kit.dir, kit.desk.state(), kit.clock())
    assert len(wraps) == 2
    assert P.open_seeds(kit.owner.recovery_seed, "audit", wraps[-1]) == kit.owner.audit_seeds
    assert len(kit.owner.audit_seeds) == 3


def test_a_suspended_device_gets_no_new_key_until_its_revocation_is_cancelled(kit):
    """The recovery key's revocation of a device enrolled more than 72 hours ago waits; its audit key is in force at
    once, and the device, suspended, can't open what is sealed meanwhile. The cancel brings it every key it missed."""
    mac = add(kit)
    kit.clock.t += 4 * DAY
    seq = revoke(kit, mac, key=kit.owner.recovery)
    assert kit.desk.state().suspended(kid(mac))
    assert held(kit, mac) == [kit.owner.audit_seed] and opens(kit.owner.audit_seeds[-1], "audit", last_audit(kit))
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})]))
    assert s == 200, out
    assert held(kit, mac) == kit.owner.audit_seeds and len(kit.owner.audit_seeds) == 2
    assert kit.desk.audit_pub() == P.xwing_pub(kit.owner.audit_seeds[-1])


def test_desk_gate_gets_the_revocation_without_the_wraps(kit):
    mac = add(kit)
    revoke(kit, mac)
    sent = [json.loads(r["item"]) for r in kit.desk.db.q("SELECT item FROM outbound")]
    (it,) = [x for x in sent if x["type"] == "narrow"]
    assert set(it["signed"]) == {"env", "leaves", "sig"}


def _cases(kit, mac, tablet):
    """What goes wrong beside a revocation of the tablet, each applied to a well-made one: (its name, the change)."""
    o = kit.owner
    other = P.seal_seeds(P.xwing_pub(os.urandom(32)), "device", [os.urandom(32)])
    two = P.seal_seeds(P.xwing_pub(o.agree_seeds[kid(mac)]), "device", o.audit_seeds[:1] * 2)
    rk = P.hx(P.unb64u(o.genesis["recovery_pub"]))

    def dev(**kw):
        return lambda w: {**w, "devices": {k: v for k, v in {**w["devices"], **kw}.items() if v is not None}}
    return {"no wrap for the mac": dev(**{kid(mac): None}), "a wrap for the revoked tablet": dev(**{kid(tablet): other}),
            "a wrap for a stranger": dev(**{"ab" * 16: other}), "an older key wrapped beside the new": dev(**{kid(mac): two}),
            "not a wrap": dev(**{kid(mac): "AAAA"}), "a wrap that is a number": dev(**{kid(mac): 7}),
            "none for the recovery key": lambda w: {**w, "recovery": {}},
            "one for another recovery key": lambda w: {**w, "recovery": {**w["recovery"], "cd" * 32: w["recovery"][rk]}},
            "another field": lambda w: {**w, "note": "x"}, "another version": lambda w: {**w, "v": 2},
            "a version that is true": lambda w: {**w, "v": True}}


def test_wraps_for_anyone_but_the_devices_that_stay_are_refused(kit):
    """Each wrong set is signed for by its own hash, so only what it holds is wrong: 422 `bad_wraps`, nothing appended,
    and the well-made one is taken after them all."""
    mac, tablet = add(kit), add(kit)
    n = kit.owner.state().seq("approvers")
    good = revoking(kit, tablet)
    body = good["leaves"][0]["leaf"]["body"]
    for what, change in _cases(kit, mac, tablet).items():
        wraps = change(json.loads(json.dumps(good["wraps"])))
        signed = kit.signed([("approvers", "approver.revoke", f"approver:{kid(tablet)}",
                              {**body, "wraps_sha256": P.dhash(wraps)})])
        s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", {**signed, "wraps": wraps})
        assert (s, out.get("code")) == (422, "bad_wraps"), (what, out)
    for what, sent in (("nothing beside it", {k: v for k, v in good.items() if k != "wraps"}),
                       ("wraps the record does not name", {**good, "wraps": {**good["wraps"], "devices": {
                           **good["wraps"]["devices"], kid(mac): P.seal_seeds(
                               P.xwing_pub(os.urandom(32)), "device", [os.urandom(32)])}}})):
        s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", json.loads(json.dumps(sent)))
        assert (s, out.get("code")) == (422, "bad_wraps"), (what, out)
    assert kit.owner.state().seq("approvers") == n
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", good)
    assert s == 200, out


def test_a_revocation_signed_before_another_device_was_added_is_signed_again(kit):
    """The wraps are for the devices at the state the record is appended to: a device added meanwhile would otherwise
    miss the new audit key."""
    tablet = add(kit)
    early = revoking(kit, tablet)
    add(kit)
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", early)
    assert (s, out["code"]) == (422, "bad_wraps"), out
    revoke(kit, tablet)


def test_a_new_devices_key_is_the_one_its_record_names(kit):
    new = P.new_key()
    n = kit.owner.state().seq("approvers")

    def post(agree_pub, sha=None):
        body = {"key": kid(new), "pub": P.pub_of(new), "kind": "hardware"}
        if sha:
            body["agree_sha256"] = sha
        signed = kit.signed([("approvers", "approver.add", f"approver:{kid(new)}", body)])
        return kit.call("POST", "/v1/approvers", {**signed, "agree_pub": agree_pub})
    other, bad = P.xwing_pub(os.urandom(32)), P.b64u(b"\xff" * 1216)
    for agree_pub, sha in ((other, None), (bad, P.agree_sha256(bad)), (P.pub_of(new), None), (None, None), (7, None)):
        s, out = post(agree_pub, sha)
        assert (s, out["code"]) == (422, "bad_wraps"), out
    assert kit.owner.state().seq("approvers") == n
    _, out = kit.call("GET", "/v1/approvers/audit-keys")
    assert set(out["agree_pubs"]) == {kid(kit.owner.phone)}


def test_an_audit_key_nothing_can_be_sealed_to_is_refused(kit):
    """1216 bytes that are no X-Wing key pass the chain's shape check; everything after the record would be sealed to
    it, so desk-core tries it first."""
    mac = add(kit)
    signed = kit.signed([("approvers", "approver.revoke", f"approver:{kid(mac)}",
                          {"key": kid(mac), "audit_pub": P.b64u(b"\xff" * 1216)})])
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", signed)
    assert (s, out["code"]) == (422, "bad_wraps"), out
    revoke(kit, mac)


def test_a_rotation_wraps_its_key_for_the_new_code_and_takes_effect_with_it(kit):
    mac = add(kit)
    found = add(kit, key=kit.owner.recovery)                        # added with the old code: no wrap from the rotation
    new, seed = P.new_key(), os.urandom(32)
    blob = P.dcbor({"v": 1, "salt": P.salt(), "nonce": P.salt(), "ct": P.b64u(os.urandom(48))})
    signed = kit.signed([("approvers", "recovery.rotate", "recovery", {
        "new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(seed),
        "blob_sha256": P.hx(blob)})], key=kit.owner.recovery)
    assert set(signed["wraps"]["devices"]) == {kid(kit.owner.phone), kid(mac)}
    s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**signed, "blob": P.b64u(blob)})
    assert s == 200, out
    rotated = P.xwing_pub(kit.owner.audit_seeds[-1])
    assert kit.desk.audit_pub() == kit.owner.genesis["audit_pub"]
    assert DV.recovery_wraps(kit.dir, kit.desk.state(), kit.clock()) == []           # the old code: nothing new
    kit.clock.t += DAY
    assert kit.desk.audit_pub() == rotated
    (w,) = DV.recovery_wraps(kit.dir, kit.desk.state(), kit.clock())
    assert P.open_seeds(seed, "audit", w) == kit.owner.audit_seeds
    assert held(kit, mac) == kit.owner.audit_seeds and held(kit, found) == kit.owner.audit_seeds[:1]


def test_a_lost_file_is_told_never_made_up(kit):
    """After a restore without devices/: the routes answer, with null for what is gone, and a changed file counts as
    gone."""
    mac = add(kit)
    rec = kit.owner.state().records["approvers"][-1]
    os.unlink(DV.path(kit.dir, rec.body["agree_sha256"]))
    CH.write_atomic(DV.path(kit.dir, rec.body["wraps_sha256"]), b"other bytes")
    s, out = kit.call("GET", "/v1/approvers/audit-keys")
    assert s == 200 and kid(mac) not in out["agree_pubs"] and out["generations"][-1]["wraps"] is None


def test_the_pending_relay_takes_an_x_wing_key(kit):
    new = P.new_key()
    entry = {"pub": P.pub_of(new), "agree_pub": P.xwing_pub(os.urandom(32)), "mac": "bWFj"}
    s, out = kit.call("POST", "/v1/approvers/pending", entry)
    assert s == 200, out
    assert kit.call("GET", "/v1/approvers/pending")[1]["pending"] == entry
    for agree in (P.pub_of(new), P.b64u(b"\xff" * 1216), "A" * 5000):
        s, out = kit.call("POST", "/v1/approvers/pending", {**entry, "agree_pub": agree})
        assert (s, out["code"]) == (400, "bad_pending"), out


def test_the_devices_vector(tmp_path):
    """frontdesk/vectors/devices.json, what the apps build and open wraps against: every wrap opens to the seeds it
    names, every hash is the record's, each step passes desk-core's check, and who holds what follows from the files."""
    with open(os.path.join(os.path.dirname(__file__), "..", "frontdesk", "vectors", "devices.json"),
              encoding="utf-8") as f:
        vec = json.load(f)
    d = str(tmp_path)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(vec["genesis_hex"]))
    names = {v: k for k, v in vec["names"].items()}
    seeds = {k: bytes.fromhex(v) for k, v in vec["audit_seeds"].items()}
    ids = {v: k for k, v in seeds.items()}
    assert {k: P.hx(P.unb64u(P.xwing_pub(v))) for k, v in seeds.items()} == vec["audit_pubs"]
    genesis = P.dcbor_decode(bytes.fromhex(vec["genesis_hex"]))
    assert {a["key"]: a["agree_sha256"] for a in genesis["approvers"] if a["kind"] == "hardware"} == \
        {k: P.agree_sha256(p) for k, p in vec["genesis_agree_pubs"].items()}
    held = {n: {"A0"} for n in ("phone",)}
    for step in vec["steps"]:
        rec = P.dcbor_decode(bytes.fromhex(step["record_hex"]))
        body, st = rec["leaf"]["body"], CH.verify(d)
        CH.settle_rotations(st, step["ts"])
        DV.wraps_row(d, st, rec["env"]["key"], step["op"], body, step["wraps"], step["ts"])
        if step["agree_pub"]:
            DV.agree_row(d, step["agree_pub"], body["agree_sha256"])
        for k, w in step["wraps"]["devices"].items():
            got = P.open_seeds(bytes.fromhex(vec["agree_seeds"][names[k]]), "device", w)
            held.setdefault(names[k], set()).update(ids[x] for x in got)
        for h, w in step["wraps"]["recovery"].items():
            (seed,) = [bytes.fromhex(s) for s in vec["recovery_seeds"].values()
                       if P.hx(P.unb64u(P.xwing_pub(bytes.fromhex(s)))) == h]
            assert "audit_pub" in body and P.xwing_pub(P.open_seeds(seed, "audit", w)[-1]) == body["audit_pub"]
        assert {n: sorted(v) for n, v in held.items()} == step["held"], step["what"]
        CH.write_atomic(CH.record_path(d, "approvers", rec["seq"]), bytes.fromhex(step["record_hex"]))
        after = CH.verify(d)
        assert P.hx(P.unb64u(after.effective_audit_pub(step["ts"]))) == step["audit_pub_now"]
        assert P.hx(P.unb64u(after.effective_audit_pub(step["ts"] + DAY))) == step["audit_pub_a_day_later"]
