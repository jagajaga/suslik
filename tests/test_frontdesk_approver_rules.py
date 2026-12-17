# SPDX-License-Identifier: AGPL-3.0-only
"""The approvers chain's 72-hour rules (docs/CIRCLES.md §8.2, "Revoking an approver" and "What the recovery key may
revoke"; PROTOCOL.md §4; chains.approver_rule). Every reader applies them on replay; desk-core calls the same function
with its clock. Invented keys and times only."""
import os

import pytest

import chains as CH
import proto as P
from frontdesk_kit import Owner

H = 3600 * 1000
WAIT = CH.APPROVER_WAIT_MS


@pytest.fixture
def owner(tmp_path):
    return Owner(str(tmp_path / "circles"))


def kid(k):
    return P.key_id(P.pub_of(k))


def add(owner, new, by=None, ts=None):
    owner.commit("approvers", "approver.add", kid(new), {"key": kid(new), "pub": P.pub_of(new), "kind": "hardware"},
                 key=by, ts=ts)


def revoke(owner, target, by=None, ts=None):
    return owner.commit("approvers", "approver.revoke", kid(target), {"key": kid(target)}, key=by, ts=ts)


def cancel(owner, seq, by=None, ts=None):
    return owner.commit("approvers", "recovery.cancel", "recovery", {"seq": seq}, key=by, ts=ts)


def rotate(owner, ts=None):
    new = P.new_key()
    return owner.commit("approvers", "recovery.rotate", "recovery",
                        {"new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(os.urandom(32)),
                         "audit_pub": P.xwing_pub(os.urandom(32))}, key=owner.recovery, ts=ts)


def test_a_device_the_recovery_key_adds_is_provisional_for_72_hours(owner):
    t0 = owner.now_ms
    mac = P.new_key()
    add(owner, mac, ts=t0 + H)                                     # the phone's own device: older than the new one
    found = P.new_key()
    add(owner, found, by=owner.recovery, ts=t0 + 2 * H)
    st = owner.state()
    assert st.approvers[kid(found)].provisional_until == t0 + 2 * H + WAIT
    assert st.provisional(kid(found), t0 + 3 * H) and not st.provisional(kid(found), t0 + 2 * H + WAIT)
    # within the 72 hours it revokes no older approver
    with pytest.raises(CH.ChainError, match="older approver"):
        revoke(owner, owner.phone, by=found, ts=t0 + 3 * H)
    with pytest.raises(CH.ChainError, match="older approver"):
        revoke(owner, mac, by=found, ts=t0 + 3 * H)
    assert owner.state().key_valid(kid(owner.phone))
    # a device it adds is provisional until the same moment, so the wait cannot be laundered
    second = P.new_key()
    add(owner, second, by=found, ts=t0 + 3 * H)
    assert owner.state().approvers[kid(second)].provisional_until == t0 + 2 * H + WAIT
    with pytest.raises(CH.ChainError, match="older approver"):
        revoke(owner, mac, by=second, ts=t0 + 4 * H)
    # it may still revoke the one it added after itself
    revoke(owner, second, by=found, ts=t0 + 4 * H)
    # after 72 hours it is an ordinary device
    revoke(owner, mac, by=found, ts=t0 + 2 * H + WAIT + 1)
    assert not owner.state().key_valid(kid(mac))


def test_a_provisional_device_cancels_no_rotation(owner):
    t0 = owner.now_ms
    found = P.new_key()
    add(owner, found, by=owner.recovery, ts=t0 + H)
    rot = rotate(owner, ts=t0 + 2 * H)
    with pytest.raises(CH.ChainError, match="cancels nothing"):
        cancel(owner, rot.seq, by=found, ts=t0 + 3 * H)
    assert owner.state().pending_rotations[0]["cancelled"] is None
    cancel(owner, rot.seq, ts=t0 + 3 * H)                          # the phone may
    assert owner.state().pending_rotations[0]["cancelled"] is not None


def seasoned(owner):
    """A second device enrolled at the start, and a clock four days on: both devices are past their 72 hours."""
    t0 = owner.now_ms
    mac = P.new_key()
    add(owner, mac, ts=t0 + H)
    return mac, t0 + 4 * 24 * H


def test_a_recovery_key_revocation_of_a_seasoned_device_waits_72_hours_and_suspends_at_once(owner):
    mac, t = seasoned(owner)
    rec = revoke(owner, mac, by=owner.recovery, ts=t)
    st = owner.state()
    k = kid(mac)
    assert st.approvers[k].revoked_at is None and st.suspended(k)
    assert st.pending_revocations[0]["effective_ms"] == t + WAIT and st.pending_revocations[0]["seq"] == rec.seq
    # suspended at once: no widening, invite or mark, and no send ...
    assert not st.key_valid(k) and st.key_valid(k, narrowing=True)
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_a", {"intents": {"availability": "segments"}}, key=mac, ts=t + H)
    with pytest.raises(CH.ChainError):
        owner.commit("askers", "asker.invite", "ak_1", {"asker": "ak_1"}, key=mac, ts=t + H)
    # ... nor any approvers change, a cancel of its own revocation least of all
    with pytest.raises(CH.ChainError):
        cancel(owner, rec.seq, by=mac, ts=t + H)
    with pytest.raises(CH.ChainError):
        revoke(owner, owner.phone, by=mac, ts=t + H)
    # what desk-core asks (approver_rule) before it takes an approvers change
    with pytest.raises(CH.ApproverRefused) as e:
        CH.approver_rule(owner.state(), k, "recovery.cancel", {"seq": rec.seq}, t + H, t + H)
    assert e.value.code == "suspended"
    # it may still narrow
    owner.commit("release", "stop.all", "stop", {}, key=mac, ts=t + H)
    owner.commit("askers", "asker.revoke", "ak_2", {"asker": "ak_2"}, key=mac, ts=t + H)
    # the removal itself waits: settled only once 72 hours have passed
    st = owner.state()
    CH.settle_rotations(st, t + WAIT - 1)
    assert st.approvers[k].revoked_at is None
    CH.settle_rotations(st, t + WAIT)
    assert st.approvers[k].revoked_at == rec.seq and not st.key_valid(k, narrowing=True)


def test_after_72_hours_a_replay_revokes_the_target_at_the_next_record(owner):
    mac, t = seasoned(owner)
    revoke(owner, mac, by=owner.recovery, ts=t)
    other = P.new_key()
    add(owner, other, ts=t + WAIT + H)                             # the first approvers record after the wait
    st = owner.state()
    assert st.approvers[kid(mac)].revoked_at == st.seq("approvers")
    # what it narrowed while suspended still verifies; nothing it signs now does
    with pytest.raises(CH.ChainError):
        owner.commit("release", "stop.all", "stop", {}, key=mac, ts=t + WAIT + 2 * H)


def test_another_seasoned_device_cancels_the_revocation_and_lifts_the_suspension(owner):
    mac, t = seasoned(owner)
    rec = revoke(owner, mac, by=owner.recovery, ts=t)
    # a device enrolled less than 72 hours ago may not cancel it
    young = P.new_key()
    add(owner, young, ts=t + H)
    with pytest.raises(CH.ChainError, match="72 hours ago"):
        cancel(owner, rec.seq, by=young, ts=t + 2 * H)
    cancel(owner, rec.seq, ts=t + 2 * H)                           # the phone, enrolled at the genesis
    st = owner.state()
    assert not st.suspended(kid(mac)) and st.key_valid(kid(mac))
    owner.commit("release", "policy.set", "tc_a", {"intents": {"availability": "segments"}}, key=mac, ts=t + 3 * H)
    CH.settle_rotations(st, t + WAIT + 1)
    assert st.approvers[kid(mac)].revoked_at is None
    # a cancel once the wait is over is too late
    rec2 = revoke(owner, mac, by=owner.recovery, ts=t + 4 * H)
    with pytest.raises(CH.ChainError, match="nothing pending"):
        cancel(owner, rec2.seq, ts=t + 4 * H + WAIT)


def test_the_recovery_key_revokes_at_once_a_young_device_or_one_that_just_revoked_another(owner):
    t0 = owner.now_ms
    mac = P.new_key()
    add(owner, mac, ts=t0 + H)
    young = P.new_key()
    add(owner, young, ts=t0 + 4 * 24 * H)
    revoke(owner, young, by=owner.recovery, ts=t0 + 4 * 24 * H + H)
    assert owner.state().approvers[kid(young)].revoked_at is not None
    # the phone (enrolled at the genesis) revokes a device: a thief's first move; the recovery key then acts at once
    t = t0 + 5 * 24 * H
    revoke(owner, mac, ts=t)
    revoke(owner, owner.phone, by=owner.recovery, ts=t + WAIT - 1)
    st = owner.state()
    assert st.approvers[kid(owner.phone)].revoked_at is not None and not st.pending_revocations


def test_a_hardware_device_revokes_a_suspended_device_at_once(owner):
    mac, t = seasoned(owner)
    revoke(owner, mac, by=owner.recovery, ts=t)
    with pytest.raises(CH.ChainError, match="already pending"):
        revoke(owner, mac, by=owner.recovery, ts=t + H)
    revoke(owner, mac, ts=t + H)
    st = owner.state()
    assert st.approvers[kid(mac)].revoked_at is not None and st.pending_revocations[0]["settled"]


def test_when_two_rotations_compete_the_first_in_the_chain_wins(owner):
    t0 = owner.now_ms
    first = rotate(owner, ts=t0 + H)
    with pytest.raises(CH.ChainError, match="first in the chain wins"):
        rotate(owner, ts=t0 + 2 * H)
    st = owner.state()
    assert [r["seq"] for r in st.pending_rotations] == [first.seq]
    # once the first is cancelled, another may begin
    cancel(owner, first.seq, ts=t0 + 3 * H)
    rotate(owner, ts=t0 + 4 * H)
    assert len(owner.state().pending_rotations) == 2


def test_a_replay_takes_a_rotation_in_effect_at_the_next_record(owner):
    """After the day, the new recovery key is an approver on replay too, and the old one is gone."""
    t0 = owner.now_ms
    new = P.new_key()
    owner.commit("approvers", "recovery.rotate", "recovery",
                 {"new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(os.urandom(32)),
                  "audit_pub": P.xwing_pub(os.urandom(32))}, key=owner.recovery, ts=t0 + H)
    found = P.new_key()
    with pytest.raises(CH.ChainError):
        add(owner, found, by=owner.recovery, ts=t0 + H + CH.RECOVERY_DELAY_MS + 1)
    add(owner, found, by=new, ts=t0 + H + CH.RECOVERY_DELAY_MS + 1)
    st = owner.state()
    assert st.approvers[kid(found)].provisional_until == t0 + H + CH.RECOVERY_DELAY_MS + 1 + WAIT
    assert not st.key_valid(kid(owner.recovery)) and st.key_valid(kid(new))


def test_a_writer_refuses_an_approvers_change_signed_far_from_its_clock(owner):
    """The approvers chain takes no future ts: a writer refuses a change signed more than 2 seconds after its clock,
    and one signed more than 30 seconds before it (`clock`)."""
    st = owner.state()
    mac = P.new_key()
    body = {"key": kid(mac), "pub": P.pub_of(mac), "kind": "hardware"}
    now = owner.now_ms + 10 * 24 * H
    for ts in (now - CH.APPROVER_SKEW_MS - 1, now + CH.APPROVER_AHEAD_MS + 1):
        with pytest.raises(CH.ApproverRefused) as e:
            CH.approver_rule(st, kid(owner.phone), "approver.add", body, ts, now)
        assert e.value.code == "clock"
    for ts in (now - CH.APPROVER_SKEW_MS, now + CH.APPROVER_AHEAD_MS):
        assert CH.approver_rule(st, kid(owner.phone), "approver.add", body, ts, now)["at_once"]
    # replay has no clock: only the record's own time
    assert CH.approver_rule(st, kid(owner.phone), "approver.add", body, owner.now_ms)["provisional_until"] == 0


def test_desk_core_judges_a_late_cancel_at_its_clock_too(tmp_path):
    """desk-core judges every time rule at the signed time and at its clock: a cancel signed 1 ms before a waited
    revocation falls due and sent minutes after it is refused (422 `clock`, with desk-core's time and words), and the
    revocation stays settled; a replay of the same record would take it (PROTOCOL.md §4, replay limit c)."""
    import core_routes as RT
    from frontdesk_core_kit import Kit
    kit = Kit(tmp_path)
    mac = P.new_key()
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid(mac)}", {"key": kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    kit.clock.t += 4 * 24 * H
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid(mac)}", {"key": kid(mac)})], key=kit.owner.recovery))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/approvers")
    seq, due = out["revocations"][0]["seq"], out["revocations"][0]["effective_at"]
    kit.clock.t = due + 9 * 60_000
    s, out = kit.call("GET", "/v1/approvers")
    assert {r["key"]: r["state"] for r in out["approvers"]}[kid(mac)] == "revoked"
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})], ts=due - 1))
    assert (s, out) == (422, {"code": "clock", "server_time": kit.clock(),
                              "error": RT.words("en")["approvers.refused.clock"]}), out
    s, out = kit.call("GET", "/v1/approvers")
    assert {r["key"]: r["state"] for r in out["approvers"]}[kid(mac)] == "revoked"


def test_desk_core_shows_and_enforces_the_rules_on_its_routes(tmp_path):
    """desk-core: the suspended device is refused (403 `suspended`) everywhere but a narrowing, a change signed far
    from its clock is refused (422 `clock`), and GET /v1/approvers shows who is suspended or provisional and what
    revocation is pending."""
    from frontdesk_core_kit import Kit
    kit = Kit(tmp_path)
    mac, found = P.new_key(), P.new_key()
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid(mac)}", {"key": kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    kit.clock.t += 4 * 24 * H
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid(found)}", {"key": kid(found), "pub": P.pub_of(found), "kind": "hardware"})],
        key=kit.owner.recovery))
    assert s == 200, out
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid(mac)}", {"key": kid(mac)})], key=kit.owner.recovery))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/approvers")
    rows = {r["key"]: r for r in out["approvers"]}
    assert rows[kid(mac)]["state"] == "suspended" and rows[kid(kit.owner.phone)]["state"] == "active"
    assert rows[kid(found)]["state"] == "provisional" and rows[kid(found)]["provisional_until"] == kit.clock() + WAIT
    seq = out["revocations"][0]["seq"]
    assert out["revocations"] == [{"seq": seq, "key": kid(mac), "effective_at": kit.clock() + WAIT}]
    # the suspended device signs no widening, and no cancel of its own revocation
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})], key=mac))
    assert (s, out["code"]) == (403, "suspended"), out
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})], key=mac))
    assert (s, out["code"]) == (403, "suspended"), out
    # it may stop all release
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "stop.all", "stop", {})], key=mac))
    assert s == 200, out
    # the provisional device cancels nothing; the phone may
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})], key=found))
    assert (s, out["code"]) == (422, "provisional"), out
    # signed more than 30 seconds before desk-core's clock, or more than 2 seconds after it: `clock`, with
    # desk-core's time and the owner's words
    import core_routes as RT
    for ts in (kit.clock() - CH.APPROVER_SKEW_MS - 1, kit.clock() + CH.APPROVER_AHEAD_MS + 1):
        s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
            ("approvers", "recovery.cancel", "recovery", {"seq": seq})], ts=ts))
        assert (s, out) == (422, {"code": "clock", "server_time": kit.clock(),
                                  "error": RT.words("en")["approvers.refused.clock"]}), out
    # signed more than 5 seconds before the newest approvers record: `ts_order`, with desk-core's time and that
    # record's (`last_ts`), so the app can say the device's clock is behind
    last = CH.verify(kit.dir).approvers_ts
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})], ts=last - CH.APPROVER_BACK_MS - 1))
    assert (s, out) == (422, {"code": "ts_order", "server_time": kit.clock(), "last_ts": last,
                              "error": RT.words("en")["approvers.refused.ts_order"]}), out
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})]))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/approvers")
    assert {r["key"]: r["state"] for r in out["approvers"]}[kid(mac)] == "active" and out["revocations"] == []


def test_desk_core_settles_by_its_clock_and_lets_a_suspended_device_only_narrow(tmp_path):
    """desk-core settles a waited revocation by its clock on every request, with no chain write in between; the state
    route names a suspended or provisional device as GET /v1/approvers does; a suspended device may suspend an asker
    (`on: true`) but never lift a suspension (`on: false`, a widening)."""
    from frontdesk_core_kit import Kit
    kit = Kit(tmp_path)
    mac, found = P.new_key(), P.new_key()
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid(mac)}", {"key": kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    kit.clock.t += 4 * 24 * H

    def state_of(key):
        s, out = kit.call("GET", "/v1/circles/state", headers={"x-approver-key": kid(key)})
        assert s == 200, out
        return out["approver"]
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid(found)}", {"key": kid(found), "pub": P.pub_of(found), "kind": "hardware"})],
        key=kit.owner.recovery))
    assert s == 200, out
    assert state_of(found) == "provisional" and state_of(kit.owner.phone) == "approver"
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid(mac)}", {"key": kid(mac)})], key=kit.owner.recovery))
    assert s == 200, out
    assert state_of(mac) == "suspended"
    # the provisional device revokes no older device at once, whatever is pending (the blocker of the review)
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid(mac)}", {"key": kid(mac)})], key=found))
    assert (s, out["code"]) == (422, "provisional"), out

    def suspend(on):
        return kit.call("POST", "/v1/circles/changes", kit.signed([
            ("askers", "asker.suspend", "as_QQQQQQQQ", {"asker": "as_QQQQQQQQ", "on": on})], key=mac))
    s, out = suspend(True)
    assert s == 200, out
    for on in (False, 1, "true"):
        s, out = suspend(on)
        assert (s, out["code"]) == (403, "suspended"), (on, out)
    # 72 hours on, no record written since: desk-core's clock alone makes the revocation take effect
    kit.clock.t += WAIT
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "stop.all", "stop", {})], key=mac))
    assert (s, out["code"]) == (403, "not_approver"), out
    assert state_of(mac) == "revoked"
    s, out = kit.call("GET", "/v1/approvers")
    assert {r["key"]: r["state"] for r in out["approvers"]}[kid(mac)] == "revoked" and out["revocations"] == []


def test_a_suspended_device_s_stashed_widening_is_refused_once_the_chain_has_seen_the_suspension(owner):
    """Signed against an approvers head from before the revocation and held back: refused as soon as that chain has
    acknowledged the head that suspends it, as a revoked key's stash is."""
    mac, t = seasoned(owner)
    stale = dict(owner.state().heads)
    revoke(owner, mac, by=owner.recovery, ts=t)
    owner.commit("release", "policy.set", "tc_b", {"by": "phone"}, ts=t + H)       # acknowledges the new head
    heads = {**stale, "release": owner.state().heads["release"]}
    with pytest.raises(CH.ChainError, match="suspended before it"):
        owner.commit("release", "policy.set", "tc_c", {"by": "stash"}, key=mac, heads=heads, ts=t + H)
    owner.commit("release", "stop.all", "stop", {}, key=mac, heads=heads, ts=t + H)  # a narrowing still goes


APPROVERS_FOLD_SHA256 = "d9ff563f0945252757e24d0c6cc5fcf154a3be825ab8825167d37ceca6ebd9e7"


def test_the_approvers_fold_is_the_shared_vector(tmp_path):
    """frontdesk/vectors/approvers-fold.json, the vector every chain reader ports the 72-hour rules against (fed-signer,
    federation, desk-gate, the apps), replayed through chains.py as a reader would: each step's writer verdict at its
    clock, whether the clock-less replay takes the record, and the whole settled state after it.

    This replay shares chains.verify and approver_rule with the generator (release_vectors.approvers_fold_vectors),
    so it is a regression check and the port target, not an independent reader: each verdict is checked by hand
    through the generator's `expect=`, and `state` and `on_replay` are what chains.py gave. The independent reader is
    phase 4's Rust replay, whose CI replays this same file."""
    import hashlib
    import json

    with open(os.path.join(os.path.dirname(__file__), "..", "frontdesk", "vectors", "approvers-fold.json"), "rb") as f:
        data = f.read()
    assert hashlib.sha256(data).hexdigest() == APPROVERS_FOLD_SHA256        # vendored byte for byte, never edited here
    vec = json.loads(data)
    names = {v: k for k, v in vec["names"].items()}
    d = str(tmp_path)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(vec["genesis_hex"]))
    for c in P.CHAINS:                                             # as scripts/stack-init.py makes them
        os.makedirs(os.path.join(d, "log", c))
    for name, pub in vec["published"].items():                     # what a component.add must equal
        CH.write_atomic(os.path.join(d, "pub", name, "key.pub"), pub.encode())

    def settled(now):
        st = CH.verify(d)
        CH.settle_rotations(st, now)
        return st

    def verdict(st, rec, now):
        env, leaf, k = rec["env"], rec["leaf"], rec["env"]["key"]
        ap = st.approvers_seq_of(env["heads"]["approvers"])
        narrow = leaf["chain"] != "approvers" and leaf["op"] in CH.SUSPENDED_MAY and \
            (leaf["op"] != "asker.suspend" or leaf["body"].get("on") is True)      # lifting one widens
        if k not in st.approvers or not st.key_valid(k, narrowing=True) or not st.key_valid(k, ap, narrowing=True):
            return "not_approver"
        if not narrow and (st.suspended(k) or st.suspended(k, ap)):
            return "suspended"
        if leaf["chain"] == "approvers":
            try:
                CH.approver_rule(st, k, leaf["op"], leaf["body"], env["ts"], now)
            except CH.ApproverRefused as e:
                return e.code
        return "accepted"

    def view(st, now):
        def state(k, a):
            return "revoked" if a.revoked_at is not None else "suspended" if st.suspended(k) else \
                "provisional" if st.provisional(k, now) else "valid"
        recovery = next(k for k, a in st.approvers.items() if a.kind == "recovery" and a.revoked_at is None)
        return {"approvers": {names[k]: {"kind": a.kind, "state": state(k, a), "added": a.added[0],
                                         "added_ms": a.added_ms, "revoked_at": a.revoked_at,
                                         "provisional_until": a.provisional_until, "last_revoke_ms": a.last_revoke_ms,
                                         "key_valid": {"decision": st.key_valid(k),
                                                       "narrowing": st.key_valid(k, narrowing=True)}}
                              for k, a in st.approvers.items()},
                "pending_revocations": [{"seq": r["seq"], "target": names[r["target"]], "by": names[r["by"]],
                                         "effective_ms": r["effective_ms"], "cancelled": r["cancelled"],
                                         "settled": bool(r.get("settled"))} for r in st.pending_revocations],
                "pending_rotations": [{"seq": r["seq"], "old": names[r["old"]], "new": names[r["new"]["key"]],
                                       "effective_ms": r["effective_ms"], "cancelled": r["cancelled"],
                                       "settled": bool(r.get("settled"))} for r in st.pending_rotations],
                "recovery_pub": st.effective_recovery_pub(now),
                "audit_sha256": hashlib.sha256(P.unb64u(st.effective_audit_pub(now))).hexdigest(),
                "wraps": {op: sorted(names[k] for k in st.wrap_devices(op, {"key": None}, recovery, now))
                          for op in ("approver.revoke", "recovery.rotate")},
                "revocation_recovery_pub": st.wrap_recovery("approver.revoke", {}, now)[0]}

    seen = set()
    records = []                                   # the approvers records the chain holds, as a reader decoded them
    for step in vec["steps"]:
        try:
            rec = P.dcbor_decode(bytes.fromhex(step["record_hex"]))
        except P.ProtoError:                       # not dCBOR (a float): no writer signs it, no replay takes it
            assert (step["verdict"], step["on_replay"], step["refusal_times"]) == ("malformed", False, None), \
                step["what"]
            path = CH.record_path(d, step["chain"], CH.verify(d).seq(step["chain"]) + 1)
            CH.write_atomic(path, bytes.fromhex(step["record_hex"]))
            with pytest.raises(CH.ChainError):
                CH.verify(d)
            os.unlink(path)
            assert view(settled(step["now_ms"]), step["now_ms"]) == step["state"], step["what"]
            seen.add("malformed")
            continue
        assert (rec["env"]["ts"], rec["chain"], rec["leaf"]["op"], names[rec["env"]["key"]]) == \
            (step["ts"], step["chain"], step["op"], step["by"]), step["what"]
        got = verdict(settled(step["now_ms"]), rec, step["now_ms"])
        path = CH.record_path(d, rec["chain"], rec["seq"])
        CH.write_atomic(path, bytes.fromhex(step["record_hex"]))
        try:
            CH.verify(d)
            on_replay = True
        except CH.ChainError:
            on_replay = False
        if got == "accepted" and not on_replay:
            got = "refused"                        # the writer's append replays the chain with it on, and refuses it
        assert got == step["verdict"], step["what"]
        # the times desk-core's 422 carries beside the code: its clock, and for ts_order the newest approvers ts
        times = {"clock": {"server_time": step["now_ms"]},
                 "ts_order": {"server_time": step["now_ms"], "last_ts": max(
                     (r["env"]["ts"] for r in records), default=None)}}.get(got)
        assert step["refusal_times"] == times, step["what"]
        assert on_replay == step["on_replay"], step["what"]
        if step["verdict"] != "accepted":
            os.unlink(path)
        elif rec["chain"] == "approvers":
            records.append(rec)
        assert view(settled(step["now_ms"]), step["now_ms"]) == step["state"], step["what"]
        seen.add(step["verdict"])
    # every refusal approver_rule and the writer can give a signed change, and the taken ones
    assert seen >= {"accepted", "clock", "not_approver", "suspended", "unknown_key", "recovery_approver", "pending",
                    "provisional", "rotation_pending", "bad_cancel", "not_seasoned", "not_recovery", "malformed",
                    "ts_order", "refused"}, seen


@pytest.mark.parametrize("field, bad", [("seq", True), ("v", True), ("index", False)])
def test_a_record_whose_position_is_a_bool_is_refused(owner, field, bad):
    """A record's seq, leaf index and version are real integers: `true` is not 1 nor `false` 0 (in Python True == 1),
    and a replay refuses the record, as every typed reader does (chains.is_int)."""
    import chains
    mac = P.new_key()
    add(owner, mac)
    add_record = CH.record_path(owner.dir, "approvers", 1)
    with open(add_record, "rb") as f:
        rec = P.dcbor_decode(f.read())
    assert rec[field] == bad and chains.is_int(rec[field])
    CH.write_atomic(add_record, P.dcbor({**rec, field: bad}))
    with pytest.raises(CH.ChainError, match="wrong fields or position"):
        CH.verify(owner.dir)


def test_a_mark_whose_seq_is_not_an_integer_is_unreadable(owner):
    """A reader's high-water mark {seq, head} names its seq by a real integer, never true, 1.0 or "1"."""
    import json
    st = owner.state()
    for c in P.CHAINS:
        CH.write_atomic(os.path.join(owner.dir, "marks", "desk-gate", f"{c}.json"),
                        json.dumps({"seq": st.seq(c), "head": st.heads[c]}).encode())
    assert set(CH.check_marks(owner.dir, "desk-gate", st).values()) == {"ok"}
    path = os.path.join(owner.dir, "marks", "desk-gate", "approvers.json")
    with open(path, encoding="utf-8") as f:
        mark = json.load(f)
    for bad in (True, 1.0, "0", None):
        with open(path, "w", encoding="utf-8") as f:
            json.dump({**mark, "seq": bad}, f)
        with pytest.raises(CH.ChainError, match="unreadable"):
            CH.check_marks(owner.dir, "desk-gate", st)


def test_the_approvers_chain_never_goes_back_in_time(owner):
    """Each approvers record is signed no more than 5 seconds before the newest one on the chain (PROTOCOL.md §4).
    A component.add, which approver_rule does not judge, is held to it too. One signed a little earlier takes effect
    at the newest time the chain has seen (State.approvers_at)."""
    t0, back = owner.now_ms, CH.APPROVER_BACK_MS
    add(owner, P.new_key(), ts=t0 + H)
    with pytest.raises(CH.ChainError, match="goes back"):
        add(owner, P.new_key(), ts=t0 + H - back - 1)
    gate = P.new_key()
    owner.publish("desk-gate", gate)
    with pytest.raises(CH.ChainError, match="goes back"):
        owner.commit("approvers", "component.add", "desk-gate", {"name": "desk-gate", "pub": P.pub_of(gate)},
                     ts=t0 + H - back - 1)
    owner.commit("approvers", "component.add", "desk-gate", {"name": "desk-gate", "pub": P.pub_of(gate)},
                 ts=t0 + H - back)
    mac = P.new_key()
    add(owner, mac, ts=t0 + H - 1)
    st = owner.state()
    assert st.approvers_ts == t0 + H and st.approvers[kid(mac)].added_ms == t0 + H     # the newest time, not its own
    with pytest.raises(CH.ApproverRefused) as e:                   # what desk-core answers before it takes one
        CH.approver_rule(st, kid(owner.phone), "approver.add", {}, t0 + H - back - 1, t0 + H)
    assert e.value.code == "ts_order"
    assert CH.approver_rule(st, kid(owner.phone), "approver.add", {}, t0 + H - back, t0 + H)["at_once"]


def test_the_recovery_route_serves_the_blob_in_force(tmp_path):
    """GET /v1/approvers/recovery: the app compares the blob's recovery key with the one in force (PROTOCOL.md §6), so
    a rotation's blob is served only once the rotation took effect, and never after a cancel, while GET /v1/approvers
    still shows the pending one."""
    from frontdesk_core_kit import Kit
    kit = Kit(tmp_path)
    first = b"the first blob"
    g = P.dcbor_decode(open(os.path.join(kit.dir, "anchor", "genesis.cbor"), "rb").read())
    assert g["blob_sha256"] == "00" * 32
    # the kit's genesis names no real blob: desk-core is given one whose hash it names
    real = kit.desk.state

    def state():
        st = real()
        st.genesis = {**st.genesis, "blob_sha256": P.hx(first)}
        return st
    kit.desk.state = state
    CH.write_atomic(os.path.join(kit.dir, "anchor", "recovery-blob.cbor"), first)

    def served():
        s, out = kit.call("GET", "/v1/approvers/recovery")
        assert s == 200, out
        assert P.hx(P.unb64u(out["blob"])) == out["blob_sha256"]
        return P.unb64u(out["blob"]), out["seq"]

    def rotation(blob, by):
        new = P.new_key()
        signed = kit.signed([("approvers", "recovery.rotate", "recovery", {
            "new": {"key": kid(new), "pub": P.pub_of(new)}, "recovery_pub": P.xwing_pub(os.urandom(32)),
            "audit_pub": P.xwing_pub(os.urandom(32)), "blob_sha256": P.hx(blob)})], key=by)
        s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**signed, "blob": P.b64u(blob)})
        assert s == 200, out
        s, out = kit.call("GET", "/v1/approvers")
        assert out["rotation"]["effective_at"] == kit.clock() + CH.RECOVERY_DELAY_MS
        return new, out["rotation"]["seq"]

    def kept():
        return sorted(os.listdir(os.path.join(kit.dir, "desk", "recovery")))

    assert served() == (first, 0)
    _, seq = rotation(b"a cancelled blob", kit.owner.recovery)
    assert served() == (first, 0)                                  # waiting its 24 hours: the old code still holds
    kit.clock.t += H
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})]))
    assert s == 200, out
    assert kept() == []                                            # a cancelled rotation's blob is thrown away
    kit.clock.t += 2 * CH.RECOVERY_DELAY_MS
    assert served() == (first, 0)                                  # cancelled: for good
    new, seq = rotation(b"the second blob", kit.owner.recovery)
    kit.clock.t += CH.RECOVERY_DELAY_MS - 1
    assert served() == (first, 0)
    kit.clock.t += 1
    assert served() == (b"the second blob", seq)                   # in force at the moment its key is
    third_key, third = rotation(b"the third blob", new)
    assert served() == (b"the second blob", seq)
    kit.clock.t += CH.RECOVERY_DELAY_MS
    assert served() == (b"the third blob", third)
    _, fourth = rotation(b"a blob cancelled later", third_key)
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": fourth})]))
    assert s == 200, out
    assert kept() == sorted(f"{P.hx(b)}.cbor" for b in (b"the second blob", b"the third blob"))
    assert served() == (b"the third blob", third)


def test_the_code_in_force_opens_the_blob_served(tmp_path):
    """The whole way back in, with real codes and blobs: whatever happened to a rotation, the code whose key is in
    force opens the blob the route serves, and with its wraps the audit key in force. After a cancelled rotation neither
    code did."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    from frontdesk_core_kit import Kit

    import app_signing as A
    kit = Kit(tmp_path)
    aad = b"suslik-recovery-blob-v1"

    def derived(code, salt):
        out = Argon2id(salt=salt, length=64, iterations=3, lanes=1, memory_cost=262144).derive(P.untyped_code(code))
        return out[:32], AESGCM(out[32:])

    def sealed(approver, genesis_pub=None):
        """(code, its recovery key, the blob), as the app makes them; `genesis_pub`: the genesis's recovery key."""
        code, salt, nonce = P.typed_code(os.urandom(16)), os.urandom(16), os.urandom(12)
        seed, box = derived(code, salt)
        pub = P.xwing_pub(seed)
        plain = {"recovery_approver": f"{approver.private_numbers().private_value:064x}", "pins": A.blob_pins({**kit.owner.genesis, "recovery_pub": genesis_pub or pub}, pub),
                 "audit_seeds": [x.hex() for x in kit.owner.audit_seeds]}
        ct = box.encrypt(nonce, P.dcbor(plain), aad)
        return code, pub, P.dcbor({"v": 1, "salt": P.b64u(salt), "nonce": P.b64u(nonce), "ct": P.b64u(ct)})

    old, first, blob = sealed(kit.owner.recovery)                    # the kit's genesis, with a real code's key and blob
    g = {**kit.owner.genesis, "recovery_pub": first, "blob_sha256": P.hx(blob)}
    g["hmac"] = P.genesis_mac(kit.owner.secret, g)
    CH.write_atomic(os.path.join(kit.dir, "anchor", "genesis.cbor"), P.dcbor(g))
    CH.write_atomic(os.path.join(kit.dir, "anchor", "recovery-blob.cbor"), blob)

    def recover(code):
        """What a new device with only this code gets from the server: the app's answer, and the approver it signs as."""
        s, out = kit.call("GET", "/v1/approvers/recovery")
        assert s == 200, out
        b = P.dcbor_decode(P.unb64u(out["blob"]))
        seed, box = derived(code, P.unb64u(b["salt"]))
        try:
            plain = P.dcbor_decode(box.decrypt(P.unb64u(b["nonce"]), P.unb64u(b["ct"]), aad))
        except InvalidTag:
            return "does not open", None
        seeds = {bytes.fromhex(x) for x in plain["audit_seeds"]} | {x for w in out["audit_wraps"] for x in P.open_seeds(seed, "audit", w)}
        # it reads what is sealed now and what was sealed before; a waiting rotation's new key it doesn't hold
        assert kit.owner.state().effective_audit_pub(kit.clock()) in {P.xwing_pub(x) for x in seeds}
        assert seeds >= set(kit.owner.audit_seeds[:-1]) and kit.owner.audit_seeds[0] in seeds
        return A.recovery_code(plain["pins"], P.xwing_pub(seed), kit.owner.state(), kit.clock()), plain["recovery_approver"]

    def rotate():
        key = P.new_key()
        code, pub, blob = sealed(key, first)
        s, out = kit.call("POST", "/v1/approvers/recovery/rotate", {**kit.signed([
            ("approvers", "recovery.rotate", "recovery", {
                "new": {"key": kid(key), "pub": P.pub_of(key)}, "recovery_pub": pub, "blob_sha256": P.hx(blob)})],
            key=kit.owner.recovery), "blob": P.b64u(blob)})
        assert s == 200, out
        return code, f"{key.private_numbers().private_value:064x}", kit.call("GET", "/v1/approvers")[1]["rotation"]["seq"]

    was = f"{kit.owner.recovery.private_numbers().private_value:064x}"
    assert recover(old) == ("ok", was)
    new, _, seq = rotate()
    kit.clock.t += CH.RECOVERY_DELAY_MS - H                        # the rotation still waits
    assert recover(old) == ("ok", was) and recover(new) == ("does not open", None)
    s, out = kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
        ("approvers", "recovery.cancel", "recovery", {"seq": seq})]))
    assert s == 200, out
    kit.clock.t += 30 * H                                          # cancelled, and long past when it was due
    assert recover(old) == ("ok", was) and recover(new) == ("does not open", None)
    newer, key, _ = rotate()
    kit.clock.t += CH.RECOVERY_DELAY_MS
    assert recover(newer) == ("ok", key) and recover(old) == ("does not open", None)
