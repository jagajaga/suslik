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
from frontdesk_kit import log_dirs

DAY = 86400_000
BLOB = P.dcbor({"v": 1, "salt": P.salt(), "nonce": P.salt(), "ct": P.b64u(os.urandom(48))})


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
    """It is signed at the newest approvers record, and nothing of it is kept otherwise: its wraps are for the devices
    of that moment, and a device added meanwhile would miss the new audit key."""
    tablet = add(kit)
    early = revoking(kit, tablet)
    add(kit)
    heads, kept = kit.owner.state().heads["approvers"], sorted(os.listdir(os.path.join(kit.desk.dir, "devices")))
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", early)
    assert (s, out["code"]) == (409, "heads"), out
    st = kit.owner.state()                                           # the apps sign again only at heads they verified
    assert out["heads"] == st.heads and out["seqs"] == {c: st.seq(c) for c in P.CHAINS}
    assert kit.owner.state().heads["approvers"] == heads
    assert sorted(os.listdir(os.path.join(kit.desk.dir, "devices"))) == kept
    revoke(kit, tablet)


def test_a_revocation_signed_at_an_older_head_is_signed_again_though_its_wraps_still_fit(kit):
    """An add and its revocation leave the same devices, so only the head says that the chain has moved on."""
    tablet = add(kit)
    early = revoking(kit, tablet)
    revoke(kit, add(kit))
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(tablet)}", early)
    assert (s, out["code"]) == (409, "heads"), out
    st = kit.owner.state()                                           # the apps sign again only at heads they verified
    assert out["heads"] == st.heads and out["seqs"] == {c: st.seq(c) for c in P.CHAINS}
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


def rotate(kit, key=None):
    """(its seq, the new recovery key, its seed)."""
    new, seed = P.new_key(), os.urandom(32)
    blob = P.dcbor({"v": 1, "salt": P.salt(), "nonce": P.salt(), "ct": P.b64u(os.urandom(48))})
    s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**kit.signed([("approvers", "recovery.rotate", "recovery", {
        "new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(seed),
        "blob_sha256": P.hx(blob)})], key=key or kit.owner.recovery), "blob": P.b64u(blob)})
    assert s == 200, out
    return kit.owner.state().records["approvers"][-1].seq, new, seed


def cancelling(kit, seq):
    return kit.signed([("approvers", "recovery.cancel", "recovery", {"seq": seq})])


def code_opens(kit, seed) -> list:
    """Every audit seed the recovery code with this key opens from the server's files."""
    k = P.hx(P.unb64u(P.xwing_pub(seed)))
    out = []
    for g in DV.generations(kit.dir, kit.desk.state()):
        w = g["wraps"]["recovery"].get(k)
        out += [x for x in P.open_seeds(seed, "audit", w) if x not in out] if w else []
    return out


def test_once_a_rotation_is_pending_the_old_code_opens_nothing_new(kit):
    """A leaked code is rotated and a stolen phone revoked on the same day: the code in the thief's hands opens nothing
    sealed after the revocation, and the new code opens everything."""
    mac, tablet = add(kit), add(kit)
    _, _, seed = rotate(kit)
    revoke(kit, tablet)
    assert code_opens(kit, kit.owner.recovery_seed) == []
    assert code_opens(kit, seed) == kit.owner.audit_seeds and len(kit.owner.audit_seeds) == 3
    assert held(kit, mac) == kit.owner.audit_seeds


def test_a_cancelled_rotation_makes_the_old_code_whole_and_the_new_one_useless(kit):
    """The cancel sets a new audit key, for every device and the recovery key in force: a hostile rotation's key opens
    nothing sealed after it."""
    mac, tablet = add(kit), add(kit)
    seq, _, seed = rotate(kit)
    revoke(kit, tablet)
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", cancelling(kit, seq))
    assert s == 200, out
    last = kit.owner.audit_seeds[-1]
    assert kit.desk.audit_pub() == P.xwing_pub(last) and len(kit.owner.audit_seeds) == 4
    assert opens(last, "audit", last_audit(kit))
    assert code_opens(kit, kit.owner.recovery_seed) == kit.owner.audit_seeds
    assert last not in code_opens(kit, seed) and last not in held(kit, tablet)
    assert held(kit, mac) == kit.owner.audit_seeds
    assert held(kit, kit.owner.phone) == kit.owner.audit_seeds[1:]                # the genesis's it made itself
    kit.clock.t += 2 * DAY
    assert kit.desk.audit_pub() == P.xwing_pub(last)


def test_a_rotations_cancel_wraps_for_the_code_in_force_and_no_other(kit):
    add(kit)
    seq, _, seed = rotate(kit)
    n = kit.owner.state().seq("approvers")
    good = cancelling(kit, seq)
    body, (one,) = good["leaves"][0]["leaf"]["body"], good["wraps"]["recovery"].values()
    for what, recovery in (("none", {}), ("the cancelled key", {P.hx(P.unb64u(P.xwing_pub(seed))): one}),
                           ("both", {**good["wraps"]["recovery"], P.hx(P.unb64u(P.xwing_pub(seed))): one})):
        wraps = {**good["wraps"], "recovery": recovery}
        signed = kit.signed([("approvers", "recovery.cancel", "recovery", {**body, "wraps_sha256": P.dhash(wraps)})])
        s, out = kit.call("POST", "/v1/approvers/recovery/cancel", {**signed, "wraps": wraps})
        assert (s, out["code"]) == (422, "bad_wraps"), (what, out)
    assert kit.owner.state().seq("approvers") == n
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", good)
    assert s == 200, out


@pytest.mark.parametrize("broken", ["gone", "changed", "unreadable"])
@pytest.mark.parametrize("what", ["a revocation", "a rotation", "a rotation's cancel", "a revocation's cancel"])
def test_a_lost_key_file_stops_no_change(kit, broken, what):
    """The server lost a device's key-agreement key: no revocation, rotation or cancel waits for it. The device may be
    left out, or get its wrap from the signer's own copy of its key; every other device must still be there."""
    mac, tablet, other = add(kit), add(kit), add(kit)
    kit.clock.t += 4 * DAY
    if what == "a revocation's cancel":
        seq = revoke(kit, mac, key=kit.owner.recovery)
    elif what == "a rotation's cancel":
        seq, _, _ = rotate(kit)
    path = DV.path(kit.dir, kit.owner.state().approvers[kid(mac)].agree_sha256)
    os.unlink(path)
    if broken == "changed":
        CH.write_atomic(path, b"other bytes")
    elif broken == "unreadable":
        os.mkdir(path)
    _, out = kit.call("GET", "/v1/approvers/audit-keys")
    assert kid(mac) not in out["agree_pubs"]

    def signed(without):
        seed = {"a rotation": os.urandom(32)}.get(what)
        new = P.new_key()
        leaf = {"a revocation": ("approver.revoke", f"approver:{kid(tablet)}", {"key": kid(tablet)}),
                "a rotation": ("recovery.rotate", "recovery", {
                    "new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": seed and P.xwing_pub(seed),
                    "blob_sha256": P.hx(BLOB)})}.get(what)
        key = kit.owner.recovery if what == "a rotation" else None
        leaf = leaf or ("recovery.cancel", "recovery", {"seq": seq})
        full = kit.signed([("approvers", *leaf)], key=key)
        wraps = {**full["wraps"], "devices": {k: w for k, w in full["wraps"]["devices"].items() if k not in without}}
        body = {**full["leaves"][0]["leaf"]["body"], "wraps_sha256": P.dhash(wraps)}
        return {**kit.signed([("approvers", leaf[0], leaf[1], body)], key=key), "wraps": wraps,
                **({"blob": P.b64u(BLOB)} if what == "a rotation" else {})}

    def post(x):
        return kit.call(*{"a revocation": ("DELETE", f"/v1/approvers/{kid(tablet)}"),
                          "a rotation": ("POST", "/v1/approvers/recovery/rotate")}.get(
                              what, ("POST", "/v1/approvers/recovery/cancel")), x)
    if what != "a revocation's cancel":                       # its only wrap is the one that may be left out
        s, out = post(signed({kid(mac), kid(other)}))
        assert (s, out["code"]) == (422, "bad_wraps"), out
    s, out = post(signed({kid(mac)} if broken != "changed" else set()))
    assert s == 200, out
    rec = kit.owner.state().records["approvers"][-1]
    got = P.dcbor_decode(DV.read(kit.dir, rec.body["wraps_sha256"]))["devices"]
    assert (kid(mac) in got) == (broken == "changed")


def test_a_new_devices_wrap_is_never_left_out(kit):
    """An approver.add without the new device's wrap would leave it unable to read anything."""
    new = P.new_key()
    leaf = ("approvers", "approver.add", f"approver:{kid(new)}")
    body = {"key": kid(new), "pub": P.pub_of(new), "kind": "hardware"}
    full = kit.signed([(*leaf, body)])
    wraps = {"v": 1, "devices": {}, "recovery": {}}
    signed = kit.signed([(*leaf, {**full["leaves"][0]["leaf"]["body"], "wraps_sha256": P.dhash(wraps)})])
    s, out = kit.call("POST", "/v1/approvers", {**signed, "agree_pub": full["agree_pub"], "wraps": wraps})
    assert (s, out["code"]) == (422, "bad_wraps"), out


def test_a_lost_file_is_told_never_made_up(kit):
    """After a restore without devices/: the routes answer, with null for what is gone, and a changed file counts as
    gone."""
    mac = add(kit)
    rec = kit.owner.state().records["approvers"][-1]
    os.unlink(DV.path(kit.dir, rec.body["agree_sha256"]))
    CH.write_atomic(DV.path(kit.dir, rec.body["wraps_sha256"]), b"other bytes")
    s, out = kit.call("GET", "/v1/approvers/audit-keys")
    assert s == 200 and kid(mac) not in out["agree_pubs"] and out["generations"][-1]["wraps"] is None


def test_a_damaged_file_is_written_again(kit):
    """What a half-restored disk left under a file's name never stays in the place of the bytes posted."""
    mac = add(kit)
    signed = revoking(kit, mac)
    path, raw = DV.path(kit.dir, signed["leaves"][0]["leaf"]["body"]["wraps_sha256"]), P.dcbor(signed["wraps"])
    CH.write_atomic(path, b"half of a file")
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", signed)
    assert s == 200, out
    with open(path, "rb") as f:
        assert f.read() == raw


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
    log_dirs(d)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(vec["genesis_hex"]))
    names = {v: k for k, v in vec["names"].items()}
    seeds = {k: bytes.fromhex(v) for k, v in vec["audit_seeds"].items()}
    ids = {v: k for k, v in seeds.items()}
    assert {k: P.hx(P.unb64u(P.xwing_pub(v))) for k, v in seeds.items()} == vec["audit_pubs"]
    genesis = P.dcbor_decode(bytes.fromhex(vec["genesis_hex"]))
    assert {a["key"]: a["agree_sha256"] for a in genesis["approvers"] if a["kind"] == "hardware"} == \
        {k: P.agree_sha256(p) for k, p in vec["genesis_agree_pubs"].items()}
    held = {n: {"A0"} for n in ("phone", "recovery")}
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
            ((name, seed),) = [(n, bytes.fromhex(s)) for n, s in vec["recovery_seeds"].items()
                               if P.hx(P.unb64u(P.xwing_pub(bytes.fromhex(s)))) == h]
            got = P.open_seeds(seed, "audit", w)
            assert "audit_pub" in body and P.xwing_pub(got[-1]) == body["audit_pub"]
            assert got == list(seeds.values())[:len(got)]                       # all of them, oldest first
            held.setdefault(name, set()).update(ids[x] for x in got)
        assert {n: sorted(v) for n, v in held.items()} == step["held"], step["what"]
        CH.write_atomic(CH.record_path(d, "approvers", rec["seq"]), bytes.fromhex(step["record_hex"]))
        after = CH.verify(d)
        assert P.hx(P.unb64u(after.effective_audit_pub(step["ts"]))) == step["audit_pub_now"]
        assert P.hx(P.unb64u(after.effective_audit_pub(step["ts"] + DAY))) == step["audit_pub_a_day_later"]
