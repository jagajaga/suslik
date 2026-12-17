# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/chains.py: every reader replays the signed chains from the genesis and refuses what desk-core could forge
(docs/CIRCLES.md §8.2, §16.1 "Replay and rollback", §16.3 "Keys and logs"). Invented keys only."""
import json
import os
import shutil

import pytest

import chains as CH
import proto as P
from frontdesk_kit import Owner, log_dirs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


HOUR = 60 * 60 * 1000


@pytest.fixture
def owner(tmp_path):
    return Owner(str(tmp_path / "circles"))


def test_a_chain_whose_folder_cannot_be_seen_is_refused_not_read_as_empty(tmp_path):
    """stack-init makes the four folders, so a missing one is a container that was not given it (or a lost disk): read
    as an empty chain, a reader would miss every circle, contour or Stop in it and say nothing."""
    for c in P.CHAINS:
        o = Owner(str(tmp_path / c))
        assert CH.verify(o.dir).seq(c) == 0                                   # the folder there and empty: no records
        os.rmdir(os.path.join(o.dir, "log", c))
        with pytest.raises(CH.ChainError, match=f"log/{c} cannot be read"):
            CH.verify(o.dir)
        if c != "approvers":                                                  # a reader that does not ask for it goes on
            CH.verify(o.dir, chains=tuple(x for x in P.CHAINS if x != c))


def test_the_vector_directory_replays_to_its_heads(tmp_path):
    v = json.load(open(os.path.join(ROOT, "frontdesk", "vectors", "chain.json"), encoding="utf-8"))
    d = str(tmp_path)
    log_dirs(d)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(v["genesis_hex"]))
    seqs = {}
    for r in v["records"]:
        rec = P.dcbor_decode(bytes.fromhex(r["cbor_hex"]))
        seqs[rec["chain"]] = rec["seq"]
        CH.write_atomic(CH.record_path(d, rec["chain"], rec["seq"]), bytes.fromhex(r["cbor_hex"]))
    st = CH.verify(d)
    assert st.heads == v["heads"] and st.fingerprint == v["fingerprint"]
    assert sorted(st.valid_keys()) == v["valid_keys"]
    g = P.dcbor_decode(bytes.fromhex(v["genesis_hex"]))
    assert P.genesis_mac(bytes.fromhex(v["enrol_secret_hex"]), g) == g["hmac"]
    assert P.short_fingerprint(v["fingerprint"]) == v["short_fingerprint"]


def test_records_append_and_replay(owner):
    r1 = owner.commit("release", "policy.set", "tc_a", {"intents": {"availability": "free_busy_day"}})
    r2 = owner.commit("release", "policy.set", "tc_a", {"intents": {"availability": "segments"}})
    st = owner.state()
    assert [r.hash for r in st.records["release"]] == [r1.hash, r2.hash]
    assert st.heads["release"] == r2.hash and st.heads["askers"] == st.fingerprint


def test_desk_core_cannot_add_a_key_or_a_record(owner):
    """A record signed by a key that is not an approver (desk-core's own, say) is refused, approver.add included."""
    core = owner.comp_keys["desk-core"]
    st = owner.state()
    rogue = P.new_key()
    leaf = owner.change("approvers", "approver.add", P.key_id(P.pub_of(rogue)),
                        {"key": P.key_id(P.pub_of(rogue)), "pub": P.pub_of(rogue), "kind": "hardware"}, st=st)
    signed = P.sign_envelope(core, {**owner.envelope("approver.add"), "key": P.key_id(P.pub_of(core))}, [leaf])
    with pytest.raises(CH.ChainError):
        CH.append(owner.dir, signed)
    assert not os.path.exists(CH.record_path(owner.dir, "approvers", 1))   # rolled back
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_a", {}, key=rogue)


def test_a_forged_or_moved_record_is_refused(owner):
    owner.commit("release", "policy.set", "tc_a", {"x": 1})
    owner.commit("release", "policy.set", "tc_b", {"x": 2})
    p1, p2 = CH.record_path(owner.dir, "release", 1), CH.record_path(owner.dir, "release", 2)
    # a changed body
    rec = P.dcbor_decode(open(p1, "rb").read())
    rec["leaf"]["body"] = {"x": 9}
    good = open(p1, "rb").read()
    open(p1, "wb").write(P.dcbor(rec))
    with pytest.raises(CH.ChainError):
        CH.verify(owner.dir)
    open(p1, "wb").write(good)
    # a record moved into another chain
    os.makedirs(os.path.dirname(CH.record_path(owner.dir, "changes", 1)), exist_ok=True)
    shutil.copy(p1, CH.record_path(owner.dir, "changes", 1))
    with pytest.raises(CH.ChainError):
        CH.verify(owner.dir)
    os.unlink(CH.record_path(owner.dir, "changes", 1))
    # a gap
    os.rename(p2, CH.record_path(owner.dir, "release", 3))
    with pytest.raises(CH.ChainError):
        CH.verify(owner.dir)


def test_a_revoked_key_signs_nothing_after_its_revocation(owner):
    mac = P.new_key()
    owner.commit("approvers", "approver.add", P.key_id(P.pub_of(mac)),
                 {"key": P.key_id(P.pub_of(mac)), "pub": P.pub_of(mac), "kind": "hardware"})
    owner.commit("release", "policy.set", "tc_a", {"by": "mac"}, key=mac)
    stale_heads = dict(owner.state().heads)
    owner.commit("approvers", "approver.revoke", P.key_id(P.pub_of(mac)), {"key": P.key_id(P.pub_of(mac))})
    # signed against the new approvers head: the key is revoked there
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_b", {"by": "thief"}, key=mac)
    # the phone acknowledges the revocation in this chain; a stashed old-head signature from the mac is then refused
    owner.commit("release", "policy.set", "tc_c", {"by": "phone"})
    heads = {**stale_heads, "release": owner.state().heads["release"]}
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_d", {"by": "stash"}, key=mac, heads=heads)
    # what the mac signed before it was revoked still verifies
    assert len(owner.state().records["release"]) == 2


def test_the_recovery_approver_is_not_revoked_by_a_device(owner):
    rk = P.key_id(P.pub_of(owner.recovery))
    with pytest.raises(CH.ChainError):
        owner.commit("approvers", "approver.revoke", rk, {"key": rk})


def test_a_counter_is_used_once(owner):
    owner.commit("release", "policy.set", "tc_a", {}, ctr=5)
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_b", {}, ctr=5)


def test_a_stale_base_version_is_refused(owner):
    owner.commit("release", "policy.set", "tc_a", {"v": 1})
    st = owner.state()
    signed = owner.sign("policy.set", [owner.change("release", "policy.set", "tc_a", {"v": 2}, base_version=0, st=st)])
    with pytest.raises(CH.ChainError):
        CH.append(owner.dir, signed)


def test_a_head_the_chain_never_had_is_refused(owner):
    heads = {**owner.state().heads, "release": "ee" * 32}
    with pytest.raises(CH.ChainError):
        owner.commit("release", "policy.set", "tc_a", {}, heads=heads)


def test_component_add_must_match_what_the_component_published(owner):
    gate = P.new_key()
    owner.publish("desk-gate", gate)
    other = P.new_key()
    with pytest.raises(CH.ChainError):
        owner.commit("approvers", "component.add", "desk-gate", {"name": "desk-gate", "pub": P.pub_of(other)})
    owner.commit("approvers", "component.add", "desk-gate", {"name": "desk-gate", "pub": P.pub_of(gate)})
    assert owner.state().components["desk-gate"] == P.pub_of(gate)


def accept_heads(owner, ts):
    st = owner.state()
    owner.commit("release", "heads.accept", "heads", {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}},
                 ts=ts)


def test_no_mark_releases_nothing_until_the_owner_accepts_the_heads(owner):
    owner.commit("release", "policy.set", "tc_a", {})
    t0 = owner.now_ms + 2 * HOUR                 # no fresh set-up: a reader added later, or a restore
    assert set(CH.check_marks(owner.dir, "desk-gate", owner.state(), now_ms=t0).values()) == {"missing"}
    # an acceptance signed before the reader found its marks missing (an old one, restored with the logs) is not enough
    accept_heads(owner, t0 - 1)
    assert set(CH.check_marks(owner.dir, "desk-gate", owner.state(), now_ms=t0 + 5).values()) == {"missing"}
    accept_heads(owner, t0 + 10)
    assert set(CH.check_marks(owner.dir, "desk-gate", owner.state()).values()) == {"ok"}
    assert not os.path.exists(os.path.join(owner.dir, "marks", "desk-gate", "restored.json"))


def accept_named(owner, ts, **named):
    """A heads.accept naming the current heads and seqs, but for the chains in `named` (chain: a past state)."""
    st = owner.state()
    heads, seqs = dict(st.heads), {c: st.seq(c) for c in P.CHAINS}
    for c, past in named.items():
        heads[c], seqs[c] = past.heads[c], past.seq(c)
    owner.commit("release", "heads.accept", "heads", {"heads": heads, "seqs": seqs}, ts=ts)


def accepted(owner, t0):
    return set(CH.check_marks(owner.dir, "desk-gate", owner.state(), write=False, now_ms=t0).values()) == {"ok"}


def test_a_heads_accept_vouches_only_for_the_heads_at_its_own_position(owner):
    """A heads.accept vouches for the heads the chains had when it was written, never for older ones in them: on
    release its own predecessor; on every other chain a head after which every record was signed against a release
    head at or after the heads.accept; and `seqs` naming the same positions (PROTOCOL.md §4)."""
    owner.commit("release", "policy.set", "tc_a", {})
    owner.commit("changes", "settings.set", "settings:a", {})
    t0 = owner.now_ms + 2 * HOUR                 # no fresh set-up: a reader added later, or a restore
    past = owner.state()
    owner.commit("release", "policy.set", "tc_b", {})
    accept_named(owner, t0 + 1, release=past)                  # release's head before a record it never saw
    assert not accepted(owner, t0)
    accept_named(owner, t0 + 2)                                # a fresh one at the current heads
    assert accepted(owner, t0)
    past = owner.state()
    owner.commit("changes", "settings.set", "settings:b", {})
    accept_named(owner, t0 + 3, changes=past)                  # another chain's head before a record it never saw
    assert not accepted(owner, t0)
    st = owner.state()
    owner.commit("release", "heads.accept", "heads", {"heads": dict(st.heads), "seqs": {
        c: st.seq(c) - (c == "changes") for c in P.CHAINS}}, ts=t0 + 4)    # the right heads, a seq off by one
    assert not accepted(owner, t0)
    accept_named(owner, t0 + 5)
    assert accepted(owner, t0)
    # a record signed after it (against the release head that holds it) leaves it standing
    before = owner.state().records["release"][-2].hash
    owner.commit("changes", "settings.set", "settings:c", {})
    assert accepted(owner, t0)
    # one appended after it but signed before it (against the release head before it) was never seen: refused
    owner.commit("changes", "settings.set", "settings:d", {}, heads={**owner.state().heads, "release": before})
    assert not accepted(owner, t0)
    accept_named(owner, t0 + 6)
    assert accepted(owner, t0)
    # one signed against a release head the chain never had: refused
    owner.commit("changes", "settings.set", "settings:e", {}, heads={**owner.state().heads, "release": "ee" * 32})
    assert not accepted(owner, t0)


def test_a_rolled_back_chain_needs_a_fresh_heads_accept(owner):
    """Marks missing, a heads.accept at the current heads: once a chain is rolled back below them, it vouches for
    nothing, and only a fresh one at the rolled-back heads does."""
    owner.commit("changes", "settings.set", "settings:a", {})
    owner.commit("changes", "settings.set", "settings:b", {})
    t0 = owner.now_ms + 2 * HOUR                 # no fresh set-up: a reader added later, or a restore
    accept_named(owner, t0 + 1)
    assert accepted(owner, t0)
    os.unlink(CH.record_path(owner.dir, "changes", owner.state().seq("changes")))
    assert not accepted(owner, t0)
    accept_named(owner, t0 + 2)
    assert accepted(owner, t0)


def look(owner, at, **kw):
    """One look of desk-gate's at `at`: "ok", "missing" (some or all) or "refused"."""
    try:
        got = set(CH.check_marks(owner.dir, "desk-gate", owner.state(), now_ms=at, **kw).values())
    except CH.ChainError:
        return "refused"
    return "missing" if "missing" in got else "ok"


def marks_of(owner):
    d = os.path.join(owner.dir, "marks", "desk-gate")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


ALL_MARKS = sorted(f"{c}.json" for c in P.CHAINS)


@pytest.mark.parametrize("after, state", [(0, "ok"), (HOUR, "ok"), (HOUR + 1, "missing")])
def test_a_fresh_set_up_needs_no_second_signature(owner, after, state):
    """A reader whose first look comes within an hour of the genesis' own time takes the chains by itself: no app
    signs a heads.accept at a set-up. A later one waits for it, and waiting does not make it fresh."""
    owner.commit("release", "policy.set", "tc_a", {})
    first = owner.now_ms + after
    assert look(owner, first) == state
    assert marks_of(owner) == (ALL_MARKS if state == "ok" else ["restored.json"])
    assert look(owner, first + 1) == state
    if state == "missing":
        accept_heads(owner, first)                                # not after the look
        assert look(owner, first + 2) == "missing"
        accept_heads(owner, first + 1)
        assert look(owner, first + 3) == "ok" and marks_of(owner) == ALL_MARKS


def test_a_reader_whose_clock_is_behind_the_genesis_has_not_looked_yet(owner):
    """A phone up to 2 minutes fast is taken at the set-up (genesis.POST_AHEAD_MS). Until the reader's own clock gets
    there it notes nothing, so its first look is still to come."""
    assert look(owner, owner.now_ms - 1) == "missing" and marks_of(owner) == []
    assert look(owner, owner.now_ms) == "ok" and marks_of(owner) == ALL_MARKS


@pytest.mark.parametrize("left", [*ALL_MARKS, "mark.cbor"])
def test_marks_lost_within_the_hour_need_the_owner(owner, left):
    """Any mark still there shows this reader once had them: no first look, at any age of the genesis. One that lost
    every file cannot know (the rule's limit, PROTOCOL.md §4)."""
    owner.commit("release", "policy.set", "tc_a", {})
    assert look(owner, owner.now_ms) == "ok"
    d = os.path.join(owner.dir, "marks", "desk-gate")
    CH.write_atomic(os.path.join(d, "mark.cbor"), b"\xa0")
    for n in os.listdir(d):
        if n != left:
            os.unlink(os.path.join(d, n))
    at = owner.now_ms + 60_000
    assert look(owner, at) == "missing"
    accept_heads(owner, at + 1)
    assert look(owner, at + 2) == "ok"
    for n in os.listdir(d):
        os.unlink(os.path.join(d, n))
    assert look(owner, at + 3) == "ok"                            # the limit: an empty folder looks like a first start


def test_first_marks_half_written_are_finished(owner, monkeypatch):
    """A reader that dies while it writes its first marks has some of them, and its note of the first look."""
    real, n = CH.write_atomic, []

    def dies(path, raw, **kw):
        if path.endswith("release.json"):
            raise OSError("no space left")
        n.append(os.path.basename(path))
        real(path, raw, **kw)
    monkeypatch.setattr(CH, "write_atomic", dies)
    with pytest.raises(OSError):
        look(owner, owner.now_ms)
    assert n[0] == "restored.json" and len(n) > 1
    monkeypatch.setattr(CH, "write_atomic", real)
    assert look(owner, owner.now_ms + 2 * HOUR) == "ok" and marks_of(owner) == ALL_MARKS


def test_a_first_look_never_passes_a_chain_behind_a_mark(owner):
    owner.commit("release", "policy.set", "tc_a", {})
    assert look(owner, owner.now_ms) == "ok"
    os.unlink(CH.record_path(owner.dir, "release", 1))
    d = os.path.join(owner.dir, "marks", "desk-gate")
    os.unlink(os.path.join(d, "askers.json"))
    CH.write_atomic(os.path.join(d, "restored.json"), json.dumps(
        {"at": owner.now_ms, "genesis": owner.state().fingerprint, "first": True}).encode())
    assert look(owner, owner.now_ms + 1) == "refused"


def test_a_look_at_another_genesis_is_none(tmp_path):
    """restored.json about an older genesis (a reset), or one written before it named its genesis."""
    for old in ({"at": 1, "genesis": "ab" * 32, "first": False}, {"at": 1}):
        owner = Owner(str(tmp_path / str(len(old))))
        CH.write_atomic(os.path.join(owner.dir, "marks", "desk-gate", "restored.json"), json.dumps(old).encode())
        assert look(owner, owner.now_ms) == "ok"
    CH.write_atomic(os.path.join(owner.dir, "marks", "desk-export", "restored.json"), b"[]")
    with pytest.raises(CH.ChainError, match="unreadable"):
        CH.check_marks(owner.dir, "desk-export", owner.state(), now_ms=owner.now_ms)


def marked(owner, reader):
    CH.check_marks(owner.dir, reader, owner.state(), now_ms=owner.now_ms)
    accept_heads(owner, owner.now_ms + 10)
    assert set(CH.check_marks(owner.dir, reader, owner.state()).values()) == {"ok"}


def test_marks_refuse_a_rollback(owner):
    owner.commit("release", "policy.set", "tc_a", {})
    owner.commit("release", "policy.set", "tc_b", {})
    marked(owner, "desk-gate")
    n = owner.state().seq("release")
    os.unlink(CH.record_path(owner.dir, "release", n))
    with pytest.raises(CH.ChainError):
        CH.check_marks(owner.dir, "desk-gate", owner.state())


def test_marks_refuse_a_rewrite_at_the_same_length(owner):
    owner.commit("release", "policy.set", "tc_a", {"x": 1})
    marked(owner, "desk-export")
    n = owner.state().seq("release")
    os.unlink(CH.record_path(owner.dir, "release", n))
    owner.commit("release", "policy.set", "tc_z", {"x": 2})
    with pytest.raises(CH.ChainError):
        CH.check_marks(owner.dir, "desk-export", owner.state())


def test_a_recovery_rotation_waits_a_day(owner):
    new = P.new_key()
    seed2 = os.urandom(32)
    owner.commit("approvers", "recovery.rotate", "recovery",
                 {"new": {"key": P.key_id(P.pub_of(new)), "pub": P.pub_of(new)},
                  "recovery_pub": P.xwing_pub(seed2), "audit_pub": P.xwing_pub(os.urandom(32))}, key=owner.recovery)
    st = owner.state()
    assert st.effective_recovery_pub(owner.now_ms) == owner.genesis["recovery_pub"]
    assert st.effective_recovery_pub(owner.now_ms + CH.RECOVERY_DELAY_MS) == P.xwing_pub(seed2)
    with pytest.raises(CH.ChainError):        # only the recovery key rotates
        owner.commit("approvers", "recovery.rotate", "recovery",
                     {"new": {"key": P.key_id(P.pub_of(new)), "pub": P.pub_of(new)},
                      "recovery_pub": P.xwing_pub(seed2), "audit_pub": P.xwing_pub(seed2)})


def test_a_second_genesis_changes_the_fingerprint_every_pin_holds(owner, tmp_path):
    fp = owner.state().fingerprint
    Owner(owner.dir)          # someone with the disk writes a new genesis
    assert owner.state().fingerprint != fp


def test_genesis_shape(tmp_path):
    o = Owner(str(tmp_path / "c"))
    g = dict(o.genesis)
    g["approvers"] = [a for a in g["approvers"] if a["kind"] != "recovery"]
    CH.write_atomic(os.path.join(o.dir, "anchor", "genesis.cbor"), P.dcbor(g))
    with pytest.raises(CH.ChainError):
        CH.verify(o.dir)


def test_a_changed_newest_record_is_refused(owner):
    owner.commit("release", "policy.set", "tc_a", {"x": 1})
    p = CH.record_path(owner.dir, "release", 1)
    rec = P.dcbor_decode(open(p, "rb").read())
    rec["leaf"]["body"] = {"x": 9}
    open(p, "wb").write(P.dcbor(rec))
    with pytest.raises(CH.ChainError):
        CH.verify(owner.dir)


def test_a_fork_is_refused(owner):
    """desk-core writes a validly signed record that does not follow the newest one (prev is not under the owner's
    signature; the chain itself must refuse it)."""
    st = owner.state()
    owner.commit("release", "policy.set", "tc_a", {"x": 1})
    signed = P.sign_envelope(owner.phone, owner.envelope("policy.set", heads=dict(st.heads)),
                             [owner.change("release", "policy.set", "tc_b", {"x": 2}, st=st)])
    item = signed["leaves"][0]
    rec = {"v": 1, "chain": "release", "seq": 2, "prev": st.heads["release"], "env": signed["env"],
           "leaf": item["leaf"], "index": item["index"], "path": item["path"], "sig": signed["sig"]}
    CH.write_atomic(CH.record_path(owner.dir, "release", 2), P.dcbor(rec))
    with pytest.raises(CH.ChainError):
        CH.verify(owner.dir)
