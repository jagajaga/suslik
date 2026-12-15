# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's hooks for Suslik-to-Suslik (frontdesk/peers.py, phase 4): a bound peer's co-signed ask becomes a card
on channel "group", desk-llm-proxy checks the co-signature against the root pinned in `askers`, an unverified peer gets
no draft, a decision goes to the peers module and never to desk-gate, and the peer ops' objs. Invented keys only."""
from __future__ import annotations

import json
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import chains as CH
import compkey
import core_ops as OPS
import llmproxy as LP
import proto as P
from core_routes import PeerCtx, mount_peers
from frontdesk_core_kit import NOW, Kit

PEER_ASKER = "as_BBBBBBBB"
GROUP = P.b64u(b"a group id, invented")


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


class Peer:
    """Another Suslik: its root key (Ed25519), whose fingerprint our askers chain pins with asker.peer."""

    def __init__(self):
        self.root = Ed25519PrivateKey.generate()
        raw = self.root.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.pub, self.fp = P.b64u(raw), P.hx(raw)

    def frame(self, ours, text="Is Alex free on the 21st?", ask_id=None, at=29_900_000, **body):
        f = {"v": 1, "type": "ask", "id": ask_id or os.urandom(16).hex(), "at": at,
             "body": {"text": text, "owner_only": False, "lang": "en", **body}}
        f["cosig"] = P.b64u(self.root.sign(LP.cosig_input(f, GROUP, [ours])))
        return f


def bind(kit, peer, ours="ab" * 32):
    """The owner's peer binding and our own root pin, as the peers module appends them."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    kit.owner.commit("askers", "root.pin", ours, {})
    kit.owner.commit("askers", "asker.peer", PEER_ASKER, {"person": kit.person, "root": peer.fp})
    return ours


def verify(kit, peer):
    kit.owner.commit("changes", "peer.verify", f"verify:{peer.fp}",
                     {"peer": peer.fp, "fp_self": "1" * 60, "fp_peer": "2" * 60, "version": 1})


def test_an_unknown_or_revoked_root_is_refused(kit):
    peer = Peer()
    ours = bind(kit, peer)
    ctx = PeerCtx(kit.desk)
    stranger = Peer()
    f = stranger.frame(ours)
    with pytest.raises(Exception) as e:
        ctx.inbound_peer(f["id"], stranger.fp, GROUP, f, NOW, stranger.pub)
    assert e.value.status == 403 and e.value.code == "unknown_peer"
    kit.owner.commit("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER})
    f = peer.frame(ours)
    with pytest.raises(Exception) as e:
        ctx.inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)
    assert e.value.status == 403 and e.value.code == "unknown_peer"     # the binding, before the co-signature


def test_a_device_revoke_on_a_peer_asker_unbinds_the_peer(kit):
    """Deliberate and fail-closed: a peer has no devices of its own, so a revoke naming one revokes the whole peer
    asker, for desk-core's fold (as askers-fold.json and federation read it), its binding and the proxy's proof check
    alike. desk-core's own route refuses to sign one; one already on the chain still counts. A change here is a
    conscious one."""
    peer = Peer()
    ours = bind(kit, peer)
    assert kit.desk.peer_binding(peer.fp) is not None
    s, out = kit.call("DELETE", f"/v1/askers/{PEER_ASKER}", kit.signed([
        ("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER, "cred_sha256": "cd" * 32})]))
    assert (s, out["code"]) == (400, "peer_device"), out
    assert kit.desk.peer_binding(peer.fp) is not None and not kit.desk.view().askers[PEER_ASKER].revoked
    kit.owner.commit("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER, "cred_sha256": "cd" * 32})
    assert kit.desk.view().askers[PEER_ASKER].revoked
    assert kit.desk.peer_binding(peer.fp) is None
    f = peer.frame(ours)
    with pytest.raises(Exception) as e:
        PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)
    assert e.value.status == 403 and e.value.code == "unknown_peer"
    ask = {"text": f["body"]["text"], "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    with pytest.raises(LP.Refused, match="asker"):
        LP.check_peer_proof(kit.owner.state(), _proof(peer, f), ask)


def test_a_peer_ask_becomes_a_group_card_with_no_draft_until_verified(kit):
    peer = Peer()
    ours = bind(kit, peer)
    ctx = PeerCtx(kit.desk)
    f = peer.frame(ours)
    assert ctx.inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub) == {"ok": True}
    assert ctx.inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)["dup"] is True
    kit.desk.process_pending()
    ask, sig = kit.llm_calls[-1]
    assert sig == {"kind": "peer", "asker": PEER_ASKER, "frame": f, "group": GROUP, "root_pub": peer.pub}
    row = kit.desk.db.one("SELECT * FROM asks WHERE id=?", f["id"])
    assert row["channel"] == "group" and row["ask_sha256"] == P.dhash(f) and row["asker"] == PEER_ASKER
    card, _ = kit.card(f["id"])
    assert card["channel"] == "group" and card["bodies"] == ["owner"]
    assert card["question"] == {"frame": f, "group": GROUP, "root_pub": peer.pub} and "assertion" not in card["question"]
    assert card["parts"] and all(p["status"] == "no_draft" and p["reason"] == "unverified" for p in card["parts"])
    # the owner compared safety numbers: the parts draft as for a confirmed asker
    verify(kit, peer)
    kit.desk.redraft(person=kit.person) if hasattr(kit.desk, "redraft") else None
    kit.desk.draft_and_sign(f["id"])
    card, _ = kit.card(f["id"])
    assert all(p["reason"] != "unverified" for p in card["parts"]) and card["parts"][0]["status"] == "draft"
    # a removal undoes it
    kit.owner.commit("changes", "peer.remove", f"peer:{peer.fp}", {"peer": peer.fp, "block": False})
    kit.desk.draft_and_sign(f["id"])
    card, _ = kit.card(f["id"])
    assert all(p["reason"] == "unverified" for p in card["parts"])


def _owner_decision(kit, ask_id, card, sha, text="Sorry, I'm away then.", members=None):
    bsha = P.dhash({"text": text})
    verdict = {"v": 1, "k": "verdict", "body_sha256": bsha, "class": "proceed", "detail": "", "at": NOW}
    s, out = kit.call("POST", f"/v1/asks/{ask_id}/check", {**kit.text_signed("draft.check", bsha), "text": text})
    assert s == 200, out
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{ask_id}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    assert kit.call("GET", f"/v1/asks/{ask_id}/check")[1]["state"] == "done"
    to = {"channel": "group", "asker": card["asker"], "person": card["person"],
          **({"members": members} if members is not None else {})}
    ah = P.dhash(card["question"]["frame"])
    page = {"t": "decision.page", "salt": P.salt(), "ask": ask_id, "ask_sha256": ah, "body_sha256": bsha, "to": to,
            "heads_approvers": kit.owner.state().heads["approvers"]}
    sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_id, "ask_sha256": ah, "do": "send", "kind": "owner",
              "card_sha256": sha, "to": to, "body_sha256": bsha, "preview_sha256": bsha,
              "page_leaf": P.leaf_hash(page).hex(), "body": {"text": text}, "check": P.dhash(verdict)}
    return [page, sender]


class FakePeers:
    ROUTES = []

    def __init__(self):
        self.sent, self.started = [], []

    def send_answer(self, ctx, item):
        self.sent.append(item)
        return {"id": "m1", "send_at": NOW + 60_000}

    def start(self, ctx):
        self.started.append(ctx)


def test_a_group_decision_goes_to_the_peers_module_not_desk_gate(kit):
    peer = Peer()
    ours = bind(kit, peer)
    verify(kit, peer)
    f = peer.frame(ours)
    PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)
    kit.desk.process_pending()
    card, sha = kit.card(f["id"])
    before = kit.desk.db.one("SELECT count(*) n FROM outbound")["n"]
    leaves = _owner_decision(kit, f["id"], card, sha)
    (s, out), _ = kit.decide(leaves)
    assert s == 409 and out["code"] == "no_peers"                 # no peers module mounted
    mod = FakePeers()
    from fdhttp import Router
    mount_peers(Router(), kit.desk, mod)
    assert len(mod.started) == 1                                  # its receive loop starts with the mount
    # fed-signer's form of `to` may name the recipients' roots: only this peer's
    (s, out), _ = kit.decide(_owner_decision(kit, f["id"], card, sha, members=[peer.fp, "e" * 64]))
    assert out["results"][0]["code"] == "recipient", out
    (s, out), _ = kit.decide(_owner_decision(kit, f["id"], card, sha, members=[peer.fp]))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    (item,) = mod.sent
    assert item["type"] == "answer" and item["ask"] == f["id"]
    assert item["decision"]["sender"]["leaf"]["to"]["channel"] == "group"
    assert "_rows_obj" not in item
    assert kit.desk.db.one("SELECT count(*) n FROM outbound")["n"] == before      # nothing for desk-gate


def _group_card(kit):
    """A verified peer's ask, processed into a card the owner can answer in his own words."""
    peer = Peer()
    ours = bind(kit, peer)
    verify(kit, peer)
    f = peer.frame(ours)
    PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)
    kit.desk.process_pending()
    card, sha = kit.card(f["id"])
    return peer, f["id"], card, sha


class OncePeers(FakePeers):
    """A peers module as the hand-off asks: it takes an answer once per decision commitment C and answers a repeat
    as it answered the first. `crash_after_take` raises once after taking one, as a crash before desk-core marks it."""

    def __init__(self, crash_after_take=False):
        super().__init__()
        self.calls, self.taken, self.crash = [], {}, crash_after_take

    def send_answer(self, ctx, item):
        c = item["decision"]["C"]
        self.calls.append(c)
        if c not in self.taken:
            self.sent.append(item)
            self.taken[c] = {"id": f"m{len(self.taken) + 1}", "send_at": NOW + 60_000}
        if self.crash:
            self.crash = False
            raise RuntimeError("desk-core stopped before it marked the hand-off")
        return self.taken[c]


def test_a_peer_answer_is_handed_over_with_every_desk_lock_let_go(kit):
    """The peers module may be slow or call back into desk-core: by the time it is called, the decision is written and
    queued and no lock of desk-core's is held, so another thread takes the person's lock and the write lock and a
    change from the owner goes through while the hand-off is still under way."""
    import threading
    peer, ask, card, sha = _group_card(kit)
    seen = {}

    class SlowPeers(OncePeers):
        def send_answer(self, ctx, item):
            seen["state"] = kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"]

            def other():
                pl, wl = kit.desk.person_lock(kit.person), kit.desk._lock
                seen["person_lock"] = pl.acquire(timeout=2)
                seen["write_lock"] = wl.acquire(timeout=2)
                for lk, got in ((wl, seen["write_lock"]), (pl, seen["person_lock"])):
                    if got:
                        lk.release()
                seen["write"] = kit.call("POST", "/v1/circles/changes", kit.signed([
                    ("changes", "settings.set", "settings:tone", {"key": "tone", "value": "warm"})]))[0]
            t = threading.Thread(target=other)
            t.start()
            t.join(10)
            return super().send_answer(ctx, item)
    mod = SlowPeers()
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    assert seen == {"state": "queued", "person_lock": True, "write_lock": True, "write": 200}, seen
    assert len(mod.sent) == 1 and out["results"][0]["slot_at"] == NOW + 60_000
    assert kit.desk.db.one("SELECT done FROM peer_out")["done"] == 1


@pytest.mark.parametrize("crash", ["before_the_hand_off", "after_the_module_took_it"])
def test_a_crash_between_the_decision_and_the_hand_off_sends_the_answer_once(kit, monkeypatch, crash):
    """The decision and its peer_out row are one write; the hand-off follows. A crash before it, or after the module
    took the answer but before desk-core marked it, leaves the row queued: the next tick hands it over again with the
    same decision commitment, and the module, keyed by it, takes the answer once."""
    import core_decide as D
    import core_sched
    peer, ask, card, sha = _group_card(kit)
    mod = OncePeers(crash_after_take=crash == "after_the_module_took_it")
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    if crash == "before_the_hand_off":
        monkeypatch.setattr(D, "send_peer_answers", lambda desk: 0)
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    assert kit.desk.db.one("SELECT done FROM peer_out")["done"] == 0
    monkeypatch.undo()
    core_sched.tick(kit.desk)
    core_sched.tick(kit.desk)
    assert len(mod.sent) == 1 and len(set(mod.calls)) == 1, mod.calls
    assert len(mod.calls) == (1 if crash == "before_the_hand_off" else 2)
    assert kit.desk.db.one("SELECT done FROM peer_out")["done"] == 1
    assert kit.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", ask)["slot_at"] == NOW + 60_000


def test_a_group_card_takes_the_owners_words_only(kit):
    peer = Peer()
    ours = bind(kit, peer)
    verify(kit, peer)
    f = peer.frame(ours)
    PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)
    kit.desk.process_pending()
    mount_peers(__import__("fdhttp").Router(), kit.desk, FakePeers())
    card, sha = kit.card(f["id"])
    leaves = _owner_decision(kit, f["id"], card, sha)
    tpl = P.dhash({"text": card["body"]["text"]})
    leaves[0]["body_sha256"] = tpl
    leaves[1].update(kind="template", body_sha256=tpl, preview_sha256=P.dhash({"text": card["body"]["preview"]}))
    del leaves[1]["body"], leaves[1]["check"]
    leaves[1]["page_leaf"] = P.leaf_hash(leaves[0]).hex()
    (s, out), _ = kit.decide(leaves)
    assert out["results"][0]["code"] == "owner_only"
    # and the link recipient on a group ask is refused
    leaves = _owner_decision(kit, f["id"], card, sha)
    for lf in leaves:
        lf["to"] = {**lf["to"], "channel": "link"}
    leaves[1]["page_leaf"] = P.leaf_hash(leaves[0]).hex()
    (s, out), _ = kit.decide(leaves)
    assert out["results"][0]["code"] == "recipient"


# ------------------------------------------------------------------------------------------- desk-llm-proxy's check

def _proof(peer, f):
    return {"kind": "peer", "asker": PEER_ASKER, "frame": f, "group": GROUP, "root_pub": peer.pub}


def test_the_proxy_checks_the_cosignature_against_the_pinned_root(kit):
    peer = Peer()
    ours = bind(kit, peer)
    st = kit.owner.state()
    f = peer.frame(ours)
    ask = {"text": f["body"]["text"], "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    assert LP.check_peer_proof(st, _proof(peer, f), ask) == P.dhash(f)
    bad = [
        ("another text", lambda pr, a: a.update(text="Is Alex free on the 22nd?")),
        ("another frame text", lambda pr, a: pr["frame"]["body"].update(text="x")),
        ("another group", lambda pr, a: pr.update(group=P.b64u(b"another group"))),
        ("another root", lambda pr, a: pr.update(root_pub=Peer().pub)),
        ("another asker", lambda pr, a: pr.update(asker="as_CCCCCCCC")),
        ("a later at", lambda pr, a: pr["frame"].update(at=pr["frame"]["at"] + 1)),
        ("no cosig", lambda pr, a: pr["frame"].pop("cosig")),
        ("an extra field", lambda pr, a: pr["frame"].update(extra=1)),
        ("owner only", lambda pr, a: a.update(owner_only=True)),
    ]
    for name, mutate in bad:
        pr, a = json.loads(json.dumps(_proof(peer, f))), dict(ask)
        mutate(pr, a)
        with pytest.raises(LP.Refused):
            LP.check_peer_proof(st, pr, a)
            pytest.fail(name)
    # another Suslik's root signs, and names its own key: not the root this asker is bound to
    stranger = Peer()
    h = stranger.frame(ours)
    with pytest.raises(LP.Refused):
        LP.check_peer_proof(st, {**_proof(peer, h), "root_pub": stranger.pub}, ask)
    # co-signed for another recipient than our pinned root
    g = peer.frame("cd" * 32)
    with pytest.raises(LP.Refused):
        LP.check_peer_proof(st, _proof(peer, g), ask)
    # revoked: refused
    kit.owner.commit("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER})
    with pytest.raises(LP.Refused):
        LP.check_peer_proof(kit.owner.state(), _proof(peer, f), ask)


def test_peer_ops_fix_their_objs():
    fp, inv = "ab" * 32, "cd" * 16
    cases = [("peer.invite", {"invite": inv}, f"invite:{inv}"), ("peer.accept", {"group": "g", "fp": fp, "person": "pe_A"},
             f"peer:{fp}"), ("peer.remove", {"peer": fp, "block": True}, f"peer:{fp}"),
             ("peer.verify", {"peer": fp, "fp_self": "1", "fp_peer": "2", "version": 1}, f"verify:{fp}"),
             ("peer.rejoin", {"group": "g1"}, "rejoin:g1"), ("peer.add", {"group": "g1", "peer": fp}, f"add:g1:{fp}"),
             ("peer.ask", {"peer": fp, "type": "ask", "body_sha256": fp}, f"ask:{fp}")]
    for op, body, obj in cases:
        leaf = {"op": op, "chain": "changes", "obj": obj, "body": body}
        assert OPS.obj_ok(leaf), op
        assert not OPS.obj_ok({**leaf, "obj": obj + "x"}), op
    assert not OPS.obj_ok({"op": "peer.accept", "chain": "changes", "obj": "peer:" + "AB" * 32,
                           "body": {"fp": "AB" * 32}})
    assert "peer.ask" in OPS.NEVER_APPENDED


def test_the_peers_paths_and_the_backup_plan(kit, tmp_path):
    ctx = PeerCtx(kit.desk)
    assert ctx.peers_db_path == os.path.join(kit.dir, "desk", "peers.db")
    assert ctx.peers_open_dir == os.path.join(kit.dir, "desk-open", "peers") and os.path.isdir(ctx.peers_open_dir)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    part = json.load(open(os.path.join(root, "connectors", "platform", "circles", "connector.json")))
    assert part["stores"][0]["at"] == "data:circles" and part["backup"]["stores"] == ["circles"]
    excluded = {e["glob"] for e in part["backup"]["exclude"]}
    assert {"desk-open", "enrol", "enrol-in", "enrol-app"} == excluded       # peers.db (under desk/) is kept


def test_peer_revocation_names_the_devices_agreement_key_and_is_never_appended(kit):
    agree = P.pub_of(P.new_key())
    assert len(agree) == 87
    obj = "revocation:" + P.hx(P.unb64u(agree))[:32]
    leaf = {"op": "peer.revocation", "chain": "changes", "obj": obj, "body": {"agree_pub": agree}}
    assert OPS.obj_ok(leaf)
    other = P.pub_of(P.new_key())
    assert not OPS.obj_ok({**leaf, "obj": "revocation:" + P.hx(P.unb64u(other))[:32]})      # another key's obj
    assert not OPS.obj_ok({**leaf, "body": {"agree_pub": agree, "extra": 1}})
    assert not OPS.obj_ok({**leaf, "body": {"agree_pub": agree[:-1] + ("A" if agree[-1] != "A" else "B")}})
    assert not OPS.obj_ok({**leaf, "body": {"agree_pub": "A" * 87}})                         # not a P-256 point
    # verified as an approval, never appended
    kit.setup_person()
    signed = kit.signed([("changes", "peer.revocation", obj, {"agree_pub": agree})])
    checked = kit.desk.verify_envelope(signed, frozenset({"peer.revocation"}))
    with pytest.raises(Exception) as e:
        PeerCtx(kit.desk).append(signed, checked)
    assert e.value.status == 422
    assert not any(r.op == "peer.revocation" for r in kit.owner.state().records["changes"])


def test_a_device_revoke_checked_before_the_peer_is_bound_is_refused_where_it_appends(kit):
    """A revoke naming a device, checked while its asker id is not yet anything, and the owner's binding of that id
    as a peer appended in between: the leaf's base version is checked again under the write lock (409 stale), so
    the peer is neither revoked nor unbound. Twice there, by apply's verify_envelope and by chains.append: a mutant
    of either one alone leaves the other, so this test has none of its own."""
    import threading
    peer = Peer()
    kit.setup_person()
    kit.owner.commit("askers", "root.pin", "ab" * 32, {})
    real, inside, go = kit.desk.apply, threading.Event(), threading.Event()

    def paused(signed, checked, recheck=None):
        if threading.current_thread().name == "revoke" and not inside.is_set():
            inside.set()
            go.wait(10)
        return real(signed, checked, recheck=recheck)
    kit.desk.apply = paused
    revoke = kit.signed([("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER, "cred_sha256": "cd" * 32})])
    got = {}
    t = threading.Thread(target=lambda: got.setdefault("revoke", kit.call("DELETE", f"/v1/askers/{PEER_ASKER}",
                                                                           revoke)), name="revoke")
    t.start()
    assert inside.wait(10)                                   # past the route's own check, before the append
    kit.owner.commit("askers", "asker.peer", PEER_ASKER, {"person": kit.person, "root": peer.fp})
    go.set()
    t.join(10)
    s, out = got["revoke"]
    assert (s, out["code"]) == (409, "stale"), out
    assert not kit.desk.view().askers[PEER_ASKER].revoked and kit.desk.peer_binding(peer.fp) is not None
