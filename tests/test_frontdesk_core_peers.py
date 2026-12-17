# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's hooks for Suslik-to-Suslik (frontdesk/peers.py, phase 4): a bound peer's co-signed ask becomes a card
on channel "group", desk-llm-proxy checks the co-signature against the root pinned in `askers`, an unverified peer gets
no draft, a decision goes to the peers module and never to desk-gate, and the peer ops' objs. Invented keys only."""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path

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
    verdict = {"v": 1, "k": "verdict", "body_sha256": bsha, "class": "proceed", "detail": "", "at": kit.clock()}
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


# ------------------------------------------ the real peers module under the real desk-core, over a stand-in federation

@pytest.fixture
def mounted(kit, monkeypatch):
    """frontdesk/peers.py mounted as core.py mounts it: the real PeerCtx, routes, chains and audit. Only federation is a
    stand-in (it counts in seconds, as the real one)."""
    import peers
    from test_frontdesk_peers import FakeFed
    fed = FakeFed()
    monkeypatch.setattr(peers, "FED", fed)
    monkeypatch.setattr(peers, "start", lambda ctx: None)
    mount_peers(kit.router, kit.desk, peers)
    return peers, fed, PeerCtx(kit.desk)


def audited(kit, kind):
    assert kit.desk.audit.verify()
    return kit.desk.db.q("SELECT person_id, ask_id, sealed FROM audit WHERE kind=?", kind)


def test_the_owner_makes_an_invite(kit, mounted):
    _, fed, _ = mounted
    kit.setup_person()
    inv = "cd" * 16
    s, out = kit.call("POST", "/v1/peers/invites", {"signed": kit.signed([
        ("changes", "peer.invite", f"invite:{inv}", {"invite": inv})])})
    assert s == 200 and out["code"] == "c0de", out
    assert len(audited(kit, "peer.invite")) == 1
    assert any(r.op == "peer.invite" for r in kit.owner.state().records["changes"])


def test_the_owners_ask_and_its_answer(kit, mounted):
    peers, fed, ctx = mounted
    peer = Peer()
    bind(kit, peer)
    text = "When are you free next week?"
    body = {"peer": peer.fp, "type": "ask", "body_sha256": P.dhash({"text": text, "owner_only": False})}
    s, out = kit.call("POST", f"/v1/peers/{peer.fp}/asks", {"text": text, "signed": kit.signed([
        ("changes", "peer.ask", f"ask:{body['body_sha256']}", body)])})
    from test_frontdesk_peers import SEND_AT
    assert s == 200 and out["send_at"] == SEND_AT * 1000, out
    (row,) = audited(kit, "peer.ask.sent")
    assert row["person_id"] == kit.person and row["ask_id"] == out["id"]
    fed.inbox = [{"seq": 1, "group": GROUP, "peer": peer.fp, "root": peer.pub, "received_at": NOW,
                  "frame": {"type": "answer", "re": out["id"], "body": {"text": "Thursday after five"}}}]
    assert peers.poll_once(ctx) == 1 and fed.inbox == []
    assert peers.store(ctx).rows("SELECT * FROM open.parked") == []
    s, listed = kit.call("GET", "/v1/asks/outgoing")
    (mine,) = listed["asks"]
    assert (mine["state"], mine["answer"], mine["send_at"]) == ("answered", "Thursday after five", SEND_AT * 1000)
    (row,) = audited(kit, "peer.answer")
    assert row["ask_id"] == out["id"] and row["sealed"] and "Thursday" not in row["sealed"]


def test_the_owners_answer_to_a_peer_is_queued_at_federations_time(kit, mounted):
    peers, fed, ctx = mounted
    peer = Peer()
    ours = bind(kit, peer)
    f = peer.frame(ours)
    fed.inbox = [{"seq": 1, "group": GROUP, "peer": peer.fp, "root": peer.pub, "received_at": NOW, "frame": f}]
    assert peers.poll_once(ctx) == 1 and fed.inbox == []
    kit.desk.process_pending()
    card, sha = kit.card(f["id"])
    (s, out), _ = kit.decide(_owner_decision(kit, f["id"], card, sha))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    assert [x["re"] for x in fed.frames] == [f["id"]] and fed.frames[0]["body"] == {"text": "Sorry, I'm away then."}
    from test_frontdesk_peers import SEND_AT
    at = (SEND_AT + 1) * 1000                            # ms: 10 minutes after the kit's now, not in 1970
    assert out["results"][0]["slot_at"] == at and NOW < at < NOW + 3600_000
    assert kit.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", f["id"])["slot_at"] == at
    assert all(r["sent_at"] == at for r in kit.desk.db.q("SELECT sent_at FROM released WHERE ask_id=?", f["id"]))
    (row,) = audited(kit, "peer.answer.sent")
    assert (row["person_id"], row["ask_id"]) == (kit.person, f["id"])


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
    took the answer but before desk-core marked it, leaves the row queued: a later tick hands it over again with the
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
    kit.clock.t += 30_000                                # a crash looks like a failure for now: after its wait
    core_sched.tick(kit.desk)
    kit.clock.t += 60_000
    core_sched.tick(kit.desk)
    assert len(mod.sent) == 1 and len(set(mod.calls)) == 1, mod.calls
    assert len(mod.calls) == (1 if crash == "before_the_hand_off" else 2)
    assert kit.desk.db.one("SELECT done FROM peer_out")["done"] == 1
    assert kit.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", ask)["slot_at"] == NOW + 60_000


class RefusingPeers(OncePeers):
    """The peers module answering with `errors` in turn (an HttpError, or None for taking the answer)."""

    def __init__(self, errors):
        super().__init__()
        self.errors = list(errors)

    def send_answer(self, ctx, item):
        self.calls.append(item["decision"]["C"])
        e = self.errors.pop(0) if self.errors else None
        if e is not None:
            raise e
        self.calls.pop()
        return super().send_answer(ctx, item)


@pytest.mark.parametrize("status, code, line", [
    (403, "refused", "Not sent: the Suslik refused it"),
    (409, "template_to_peer", "Not sent: a Suslik gets only your own words")])
def test_a_final_refusal_of_a_peer_answer_is_tried_once_and_shown(kit, status, code, line):
    """The peers module refuses for good (403: the ask was answered or closed; 409 template_to_peer): the hand-off is
    not tried again, the decision is `refused` and the closed ask's line words the reason by its code (never the
    module's own English text); nothing counts as released."""
    import core_sched
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    mod = RefusingPeers([HttpError(status, code, "that ask was answered or closed")])
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200, out
    for _ in range(3):
        kit.clock.t += 2 * 60 * 60_000
        core_sched.tick(kit.desk)
    assert len(mod.calls) == 1 and mod.sent == [], mod.calls
    row = kit.desk.db.one("SELECT done, outcome, reason FROM peer_out")
    assert (row["done"], row["outcome"], row["reason"]) == (1, "refused", code)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"
    assert kit.desk.db.q("SELECT 1 FROM released WHERE ask_id=?", ask) == []
    s, page = kit.call("GET", "/v1/asks", query={"state": "closed"})
    (item,) = [c for c in page["cards"] if c["ask"] == ask]
    assert (item["decided"]["state"], item["decided"]["line"]) == ("refused", line), item


@pytest.mark.parametrize("lang", ["en", "ru"])
def test_every_refusal_reason_has_a_word_in_the_owners_language(lang):
    """"Not sent: {reason}" words the reason by its code in the owner's language; a code with no word of its own gets
    the generic one, never the code or the module's English text."""
    import core_decide as D
    import core_routes
    with open(os.path.join(os.path.dirname(D.__file__), "core_words.json"), encoding="utf-8") as f:
        w = json.load(f)[lang]

    def line(code):
        return core_routes._decided(w, {"state": "refused", "slot_at": None, "payload": json.dumps({"refused": code})},
                                    [])["line"]
    prefix = w["decided.refused"].replace("{reason}", "")
    ours = ["lost", "expired", "unreachable", "stopped", "recipient", "refused", "template_to_peer", "no_peer_ask",
            "signer_refused", "bad_item", "bad_request"]
    for code in ours:
        assert line(code) == prefix + w[f"peer.refused.{code}"] != prefix, code
    assert line("a_new_code") == prefix + w["peer.refused.other"] != prefix
    if lang == "ru":
        assert not any(c.isascii() and c.isalpha() for code in [*ours, "a_new_code"] for c in line(code))


class HoldingPeers(OncePeers):
    """fed-signer's hold: while the askers chain has the asker suspended, every co-signature is 409 asker_suspended.
    `during` runs inside the first call, after the hand-off has started."""

    def __init__(self, kit, during):
        super().__init__()
        self.kit, self.during = kit, during

    def send_answer(self, ctx, item):
        from fdhttp import HttpError
        during, self.during = self.during, None
        held = during(self.kit) if during else self.kit.desk.view().askers[PEER_ASKER].suspended
        if held:
            self.calls.append(item["decision"]["C"])
            raise HttpError(409, "asker_suspended", "held")
        return super().send_answer(ctx, item)


def _suspend(kit, on):
    kit.owner.commit("askers", "asker.suspend", PEER_ASKER, {"asker": PEER_ASKER, "on": on})
    return True


def _held_answer(kit, during):
    peer, ask, card, sha = _group_card(kit)
    mod = HoldingPeers(kit, during)
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200, out
    return mod, ask


def test_a_peer_answer_fed_signer_holds_goes_once_the_suspension_is_lifted(kit):
    """fed-signer holds the co-signature while the asker is suspended (409 asker_suspended, told by its code from the
    final 409s): the decision is `suspended`, the hand-off is not tried again however long it waits, and once the
    owner lifts the suspension it is handed over, once."""
    import core_sched
    mod, ask = _held_answer(kit, lambda k: _suspend(k, True))      # suspended just as the hand-off runs
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "suspended"
    for _ in range(4):
        kit.clock.t += 60 * 60_000
        core_sched.tick(kit.desk)
    assert len(mod.calls) == 1 and mod.sent == [], mod.calls
    _suspend(kit, False)
    core_sched.tick(kit.desk)
    core_sched.tick(kit.desk)
    assert len(mod.sent) == 1 and len(mod.calls) == 2 and len(set(mod.calls)) == 1, mod.calls
    assert tuple(kit.desk.db.one("SELECT done, outcome FROM peer_out")) == (1, "sent")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "queued"


def test_a_suspension_lifted_while_the_hand_off_ran_does_not_strand_the_answer(kit):
    """Suspended and lifted again before fed-signer's hold comes back: nothing will lift it a second time, so it is a
    failure for now, tried again after its wait and sent, never a hold."""
    import core_sched
    mod, ask = _held_answer(kit, lambda k: _suspend(k, True) and _suspend(k, False))
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "queued"
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 1, "tried again without its wait"
    kit.clock.t += 30_000
    core_sched.tick(kit.desk)
    assert len(mod.sent) == 1 and len(mod.calls) == 2, mod.calls


def test_a_held_peer_answer_ends_with_its_24_hours(kit):
    """A suspension that outlasts the answer's 24 hours: the answer is `refused` as expired and its clear text gone,
    and a later lift sends nothing."""
    import core_sched
    mod, ask = _held_answer(kit, lambda k: _suspend(k, True))
    d = os.path.join(kit.desk.open_dir, "peer-out")
    assert len(os.listdir(d)) == 1
    kit.clock.t += 24 * 60 * 60_000 + 60_000
    core_sched.tick(kit.desk)
    assert tuple(kit.desk.db.one("SELECT done, outcome, reason FROM peer_out")) == (1, "refused", "expired")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"
    assert os.listdir(d) == []
    _suspend(kit, False)
    core_sched.tick(kit.desk)
    assert mod.sent == [] and len(mod.calls) == 1


def test_a_peer_answer_that_fails_for_now_is_tried_again_later_and_goes(kit):
    """Unreachable, then a 502: tried again after 30 s, then after a minute (never sooner, never on every tick),
    and taken on the third try; the decision stays queued throughout and gets the module's send_at."""
    import core_sched
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    mod = RefusingPeers([HttpError(503, "unreachable", "OSError"), HttpError(502, "federation", "")])
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200 and len(mod.calls) == 1, (out, mod.calls)
    core_sched.tick(kit.desk)
    kit.clock.t += 29_000
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 1                              # within its first wait: not again
    kit.clock.t += 1_000
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 2
    kit.clock.t += 59_000
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 2                              # the wait doubled
    kit.clock.t += 1_000
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 3 and len(mod.sent) == 1, mod.calls
    assert kit.desk.db.one("SELECT done, outcome FROM peer_out")[:] == (1, "sent")
    d = kit.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", ask)
    assert (d["state"], d["slot_at"]) == ("queued", NOW + 60_000)


def test_an_answer_to_a_peer_is_never_listed_as_one_he_can_still_take_back(kit):
    """It goes to federation at once: one that federation could not take yet waits there, and not in the open list."""
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    listed = []

    class Looking(RefusingPeers):
        def send_answer(self, ctx, item):
            listed.append(kit.call("GET", "/v1/asks", query={"state": "open"})[1]["cards"])
            return super().send_answer(ctx, item)
    mount_peers(__import__("fdhttp").Router(), kit.desk, Looking([HttpError(503, "unreachable", "OSError")] * 9))
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert listed == [[]], "while it is handed over"
    assert s == 200 and kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "queued", out
    assert kit.call("GET", "/v1/asks", query={"state": "open"})[1]["cards"] == []
    assert len(kit.call("GET", "/v1/asks", query={"state": "closed"})[1]["cards"]) == 1


def test_a_peer_unreachable_for_the_answers_whole_life_is_given_up(kit):
    """A peer down for good: the waits grow to an hour and stop there, and once the answer's 24 hours are over the
    hand-off is given up as `unreachable`, shown like any refusal."""
    import core_sched
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    mod = RefusingPeers([HttpError(503, "unreachable", "OSError")] * 1000)
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    for _ in range(26 * 60):                               # a tick a minute for 26 hours
        kit.clock.t += 60_000
        core_sched.tick(kit.desk)
    assert 20 < len(mod.calls) < 40, len(mod.calls)       # 30 s doubling to an hour: about 30 tries in 24 hours
    row = kit.desk.db.one("SELECT outcome, reason FROM peer_out")
    assert (row["outcome"], row["reason"]) == ("refused", "unreachable")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"


@pytest.mark.parametrize("change", ["stop_all", "peer_revoked", "day_over"])
def test_a_later_hand_off_checks_stop_revocation_and_age_first(kit, change):
    """A hand-off left for a later tick is checked again first, as the senders check a queued link answer: with Stop
    all release on, the peer revoked, or the answer's 24 hours over, it is refused for good with that reason and the
    module is not called again."""
    import core_sched
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    mod = RefusingPeers([HttpError(503, "unreachable", "OSError")])
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert len(mod.calls) == 1
    if change == "stop_all":
        kit.owner.commit("release", "stop.all", "stop", {"on": True})
    elif change == "peer_revoked":
        kit.owner.commit("askers", "asker.revoke", PEER_ASKER, {"asker": PEER_ASKER})
    kit.clock.t += 25 * 60 * 60_000 if change == "day_over" else 30_000
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 1 and mod.sent == [], mod.calls
    want = {"stop_all": "stopped", "peer_revoked": "recipient", "day_over": "unreachable"}[change]
    row = kit.desk.db.one("SELECT outcome, reason FROM peer_out")
    assert (row["outcome"], row["reason"]) == ("refused", want)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"


def test_a_peer_answer_whose_file_is_gone_is_refused_as_lost(kit, monkeypatch):
    """desk-open is not backed up: after a restore a queued peer answer's item may be gone. It is refused as `lost`,
    shown like any refusal, never marked done as if handed over."""
    import core_decide as D
    import core_sched
    peer, ask, card, sha = _group_card(kit)
    mod = OncePeers()
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    monkeypatch.setattr(D, "send_peer_answers", lambda desk: 0)
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    monkeypatch.undo()
    (path,) = [p for p in Path(kit.desk.open_dir, "peer-out").rglob("*") if p.is_file()]
    path.unlink()
    core_sched.tick(kit.desk)
    assert mod.calls == []
    row = kit.desk.db.one("SELECT done, outcome, reason FROM peer_out")
    assert (row["done"], row["outcome"], row["reason"]) == (1, "refused", "lost")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"


class SlowOncePeers(OncePeers):
    """The peers module as it is: sends one at a time, and answers a repeat of an answer already sent as it answered
    the first. Each call waits on `gate` first; `fail_first` makes the first call's reply a 503."""

    def __init__(self, fail_first=False):
        super().__init__()
        import threading
        self.gate, self.lock, self.fail_first, self.live, self.most = threading.Event(), threading.Lock(), fail_first, 0, 0

    def send_answer(self, ctx, item):
        from fdhttp import HttpError
        self.live += 1
        self.most = max(self.most, self.live)
        try:
            self.gate.wait(10)
            with self.lock:
                c = item["decision"]["C"]
                self.calls.append(c)
                if c in self.taken:
                    return self.taken[c]
                self.sent.append(item)
                self.taken[c] = {"id": "m1", "send_at": NOW + 60_000}
                if self.fail_first:
                    self.fail_first = False
                    raise HttpError(503, "unreachable", "the reply was lost")
                return self.taken[c]
        finally:
            self.live -= 1


def _wait_hand_offs(kit):
    for t, _ in list(kit.desk._peer_live.values()):
        t.join(10)


def test_a_hand_off_slower_than_its_time_is_sent_once_and_ends_done(kit, monkeypatch):
    """A module that takes longer than PEER_HANDOFF_S: the decision and the tick go on, no second hand-off of the row
    starts beside the one still running (whatever the waits), and its late answer is taken: done, sent once."""
    import time
    import core_decide as D
    import core_sched
    peer, ask, card, sha = _group_card(kit)
    mod = SlowOncePeers()
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    monkeypatch.setattr(D, "PEER_HANDOFF_S", 0.2)
    t0 = time.monotonic()
    (s, out), _ = kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    assert s == 200 and out["results"][0]["state"] == "queued" and time.monotonic() - t0 < 5, out
    for _ in range(5):
        kit.clock.t += 60 * 60_000
        core_sched.tick(kit.desk)
    assert mod.most == 1 and kit.desk.db.one("SELECT done, tries FROM peer_out")[:] == (0, 0)
    mod.gate.set()
    _wait_hand_offs(kit)
    core_sched.tick(kit.desk)
    assert len(mod.calls) == 1 and len(mod.sent) == 1, mod.calls
    assert kit.desk.db.one("SELECT done, outcome FROM peer_out")[:] == (1, "sent")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "queued"


def test_a_late_hand_off_whose_reply_is_lost_ends_sent_once_with_its_slot(kit, monkeypatch):
    """Our hand-off ran past its time and its reply was lost (a 503 after the module had sent it): the module answers
    the repeat as it answered the first, so the answer ends sent, once, at the module's time."""
    import core_decide as D
    import core_sched
    peer, ask, card, sha = _group_card(kit)
    mod = SlowOncePeers(fail_first=True)
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    monkeypatch.setattr(D, "PEER_HANDOFF_S", 0.2)
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    mod.gate.set()
    _wait_hand_offs(kit)
    core_sched.tick(kit.desk)                              # the late 503: failed for now, tried again after its wait
    kit.clock.t += 30_000
    core_sched.tick(kit.desk)
    assert len(mod.sent) == 1 and len(mod.calls) == 2, mod.calls
    assert kit.desk.db.one("SELECT done, outcome FROM peer_out")[:] == (1, "sent")
    assert kit.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", ask)[:] == ("queued", NOW + 60_000)


def test_with_federation_off_a_waiting_answer_still_ends_with_its_24_hours(kit):
    """Federation switched off while an answer waits: nothing is handed over, and once its 24 hours are over the
    answer is "Not sent" and its clear text gone."""
    import core_sched
    from fdhttp import HttpError
    peer, ask, card, sha = _group_card(kit)
    mount_peers(__import__("fdhttp").Router(), kit.desk, RefusingPeers([HttpError(502, "unreachable", "federation is down")]))
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    d = os.path.join(kit.desk.open_dir, "peer-out")
    (path,) = [os.path.join(d, n) for n in os.listdir(d)]
    kit.desk.peers = None
    kit.clock.t += 3600_000
    core_sched.tick(kit.desk)
    assert os.path.exists(path) and kit.desk.db.one("SELECT done FROM peer_out")["done"] == 0
    kit.clock.t += 24 * 3600_000
    core_sched.tick(kit.desk)
    assert not os.path.exists(path)
    assert kit.desk.db.one("SELECT done, outcome FROM peer_out")[:] == (1, "refused")
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask)["state"] == "refused"


def test_hand_offs_running_at_once_stay_bounded_under_a_stuck_module(kit, monkeypatch):
    """A stuck module: each row has at most one hand-off running, and no more than PEER_HANDOFF_LIVE run at once
    however many rows wait and however many ticks pass."""
    import core_decide as D
    import core_sched
    peer, ask, card, sha = _group_card(kit)
    ours = "ab" * 32
    other = peer.frame(ours, text="And on the 22nd?")
    PeerCtx(kit.desk).inbound_peer(other["id"], peer.fp, GROUP, other, NOW, peer.pub)
    kit.desk.process_pending()
    card2, sha2 = kit.card(other["id"])
    mod = SlowOncePeers()
    mount_peers(__import__("fdhttp").Router(), kit.desk, mod)
    monkeypatch.setattr(D, "PEER_HANDOFF_S", 0.1)
    monkeypatch.setattr(D, "PEER_HANDOFF_LIVE", 1)
    kit.decide(_owner_decision(kit, ask, card, sha, members=[peer.fp]))
    kit.decide(_owner_decision(kit, other["id"], card2, sha2, members=[peer.fp]))
    for _ in range(6):
        kit.clock.t += 60 * 60_000
        core_sched.tick(kit.desk)
    assert mod.most == 1 and len(kit.desk._peer_live) == 1, (mod.most, kit.desk._peer_live)
    mod.gate.set()
    for _ in range(3):
        _wait_hand_offs(kit)
        core_sched.tick(kit.desk)
    assert len(mod.sent) == 2 and kit.desk.db.q("SELECT 1 FROM peer_out WHERE done=0") == []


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
    h, name = LP.check_peer_proof(st, _proof(peer, f), ask)
    assert h == P.dhash(f)
    # the served record names what the peer signed: the same message with an unsigned field changed is the same ask,
    # and the same question in another message is another one
    same = json.loads(json.dumps({**f, "v": 2}))
    assert LP.check_peer_proof(st, _proof(peer, same), ask)[1] == name
    assert LP.check_peer_proof(st, _proof(peer, peer.frame(ours)), ask)[1] != name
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
    # the whole list: tests/test_backup_plan.py, by the directory table; here, peers.db (under desk/) is kept
    assert {"desk-open", "enrol", "enrol-in", "enrol-app"} <= excluded
    assert not any(fnmatch.fnmatch(p, g) for p in ("desk", "desk/peers.db") for g in excluded)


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
