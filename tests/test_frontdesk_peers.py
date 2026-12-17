# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/peers.py, desk-core's federation module, against a fake desk-core (the PeerCtx contract phase 2 agreed)
and a fake federation. The same module under the real desk-core, its routes, chains and audit:
tests/test_frontdesk_core_peers.py. Invented names and hosts only."""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

import core_db
import peers
import proto as P

A = "a" * 64          # this test's peer
ROOT_PUB = "R" * 43   # its root key as federation saw its credential name it (base64url Ed25519)
B = "b" * 64          # another Suslik
ASK_ID = "0123456789abcdef0123456789abcdef"
SEND_AT = 1_800_000_600                                   # federation counts in seconds, desk-core and the apps in ms


class FakeFed:
    """federation's local interface: records calls, answers from a table, or fails like a down service."""

    def __init__(self):
        self.calls, self.down, self.inbox, self.acked = [], False, [], 0
        self.answered, self.frames = set(), []           # federation's open_asks.answered, and the frames it queued
        self.replies = {}                                # its handed_answers: frame id -> the frame and its first reply
        self.peers = [{"fp": A, "blocked": False}]

    def call(self, method, path, body=None, timeout=30):
        if self.down:
            raise peers.FedError(503, {"error": "unreachable"})
        self.calls.append((method, path, body))
        if path == "/v1/invite":
            return {"code": "c0de", "payload": {"v": 1}, "expires": 1}
        if path == "/v1/accept":
            return {"peer": A, "group": "g", "verified": False}
        if path == "/v1/peers":
            return {"self": {"fp": B}, "peers": [dict(p) for p in self.peers]}
        if path == "/v1/send":
            f = body["frame"]
            if f.get("type") != "answer":
                return {"id": ASK_ID, "send_at": SEND_AT}
            if f["id"] in self.replies:                  # a repeat gets its first reply (service.rs send)
                first, reply = self.replies[f["id"]]
                assert first == f
                return dict(reply)
            if f["re"] in self.answered:                 # federation answers an ask once
                raise peers.FedError(403, {"error": "refused", "detail": "that ask was answered or closed"})
            self.answered.add(f["re"])
            self.frames.append(f)
            self.replies[f["id"]] = (f, {"id": f["id"], "send_at": SEND_AT + len(self.frames)})
            return dict(self.replies[f["id"]][1])
        if path.startswith("/v1/receive"):
            after = int(path.split("after=")[1].split("&")[0])
            return {"items": [i for i in self.inbox if i["seq"] > after]}
        if path == "/v1/ack":
            self.acked = body["upto"]
            self.inbox = [i for i in self.inbox if i["seq"] > body["upto"]]
            return {}
        if path == "/v1/remove":
            return {"left": False}
        return {}

    def paths(self):
        return [p for _, p, _ in self.calls]


class Rec(SimpleNamespace):
    @property
    def op(self):
        return self.leaf["op"]

    @property
    def body(self):
        return self.leaf.get("body") or {}


class FakeCtx:
    """desk-core's PeerCtx: an envelope here is {"changes": [leaf, ...]}; verify_envelope refuses an op the route did
    not name, as desk-core does; append keeps the leaves in a chain; audit takes only the kinds desk-core's does."""

    def __init__(self, tmp_path, hook=True):
        self.records = {"askers": [], "changes": [], "release": [], "approvers": []}
        self.appended, self.audits, self.inbound, self.inbound_roots = [], [], [], []
        self.peers_db_path = str(tmp_path / "desk" / "peers.db")
        self.peers_open_dir = str(tmp_path / "desk-open" / "peers")
        if hook:
            self.inbound_peer = self._inbound
        self.inbound_error = None

    def verify_envelope(self, signed, ops=frozenset(), text_ops=frozenset()):
        for leaf in signed["changes"]:
            if leaf["op"] not in ops:
                raise peers.HttpError(400, "op_not_here", leaf["op"])
        return {"changes": [{"leaf": leaf, "index": i, "path": []} for i, leaf in enumerate(signed["changes"])]}

    @property
    def chains(self):
        return SimpleNamespace(records=self.records)

    def append(self, signed, checked):
        for i in checked["changes"]:
            self.records.setdefault(i["leaf"]["chain"], []).append(Rec(leaf=i["leaf"]))
            self.appended.append(i["leaf"]["op"])

    def audit(self, kind, person=None, ask=None, texts=None):
        if kind not in core_db.AUDIT_KINDS:
            raise ValueError(f"unknown audit kind {kind}")
        self.audits.append((kind, person, ask, texts))

    def _inbound(self, ask_id, peer_fp, group, frame, received_at, root_pub=None):
        if self.inbound_error:
            raise self.inbound_error
        self.inbound.append((ask_id, peer_fp, frame["body"]["text"]))
        self.inbound_roots.append(root_pub)


def leaf(op, body, chain="changes", obj="x"):
    return {"t": "change", "chain": chain, "op": op, "obj": obj, "base_version": 0, "body": body}


def bound(ctx, fp=A, asker="as_1", person="pr_1"):
    ctx.records["askers"].append(Rec(leaf=leaf("asker.peer", {"person": person, "root": fp}, "askers", asker)))


def route(method, path):
    return next(h for m, p, h in peers.ROUTES if (m, p) == (method, path))


@pytest.fixture
def fed(monkeypatch):
    f = FakeFed()
    monkeypatch.setattr(peers, "FED", f)
    monkeypatch.setattr(peers, "start", lambda ctx: None)
    return f


@pytest.fixture
def ctx(tmp_path):
    return FakeCtx(tmp_path)


def test_every_route_is_under_the_mount_prefixes():
    assert all(p.startswith(("/v1/peers", "/v1/asks/outgoing")) for _, p, _ in peers.ROUTES)


# Every write but a card's dismissal changes what this Suslik shares or with whom: it must carry the owner's envelope
# and desk-core must verify it before federation hears of it (CIRCLES.md §14.1: "writes that change what can leave are
# signed"). Dismissing one of federation's own cards changes nothing that leaves, like Deny (`asks/dismiss`).
SIGNED_WRITES = {
    ("POST", "/v1/peers/invites"): {"peer.invite"},
    ("POST", "/v1/peers/accept"): {"peer.accept", "asker.peer", "person.name"},
    ("POST", "/v1/peers/rejoin"): {"peer.rejoin"},
    ("POST", "/v1/peers/rejoin/accept"): {"peer.add"},
    ("POST", "/v1/peers/revocation"): {"peer.revocation"},
    ("POST", "/v1/peers/:fp/verify"): {"peer.verify"},
    ("POST", "/v1/peers/:fp/bind"): {"asker.peer", "person.name"},
    ("POST", "/v1/peers/:fp/asks"): {"peer.ask"},
    ("DELETE", "/v1/peers/:fp"): {"peer.remove", "asker.revoke"},
}
UNSIGNED_WRITES = {("POST", "/v1/peers/cards/:id/dismiss")}


class RefusingCtx(FakeCtx):
    """desk-core when the envelope's signature does not verify: it refuses, and records which ops the route named."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.named = []

    def verify_envelope(self, signed, ops=frozenset(), text_ops=frozenset()):
        self.named.append(set(ops))
        raise peers.HttpError(403, "bad_signature", "")


def _write_body(path):
    return {"_params": {"fp": A, "id": "c1"}, "code": "c0de", "text": "Free on Friday?", "owner_only": True}


def test_every_write_is_listed_as_signed_or_unsigned():
    writes = {(m, p) for m, p, _ in peers.ROUTES if m != "GET"}
    assert writes == set(SIGNED_WRITES) | UNSIGNED_WRITES


@pytest.mark.parametrize("method,path", sorted(SIGNED_WRITES))
def test_a_write_without_the_owners_envelope_reaches_nothing(fed, tmp_path, method, path):
    rc = RefusingCtx(tmp_path)
    bound(rc)
    with pytest.raises(peers.HttpError) as e:
        route(method, path)(rc, _write_body(path))
    # refused at the door: an absent envelope is never handed on as an empty one a lenient check could pass
    assert (e.value.status, e.value.code) == (400, "bad_request") and rc.named == []
    assert fed.calls == [] and rc.appended == []


@pytest.mark.parametrize("method,path", sorted(SIGNED_WRITES))
def test_a_write_whose_signature_fails_reaches_nothing(fed, tmp_path, method, path):
    rc = RefusingCtx(tmp_path)
    bound(rc)
    body = dict(_write_body(path), signed={"changes": [leaf(sorted(SIGNED_WRITES[(method, path)])[0], {})]})
    with pytest.raises(peers.HttpError) as e:
        route(method, path)(rc, body)
    assert e.value.status == 403 and fed.calls == [] and rc.appended == []
    assert rc.named == [SIGNED_WRITES[(method, path)]], "the route names exactly its own ops"


def test_invite_asks_federation_then_appends(fed, ctx):
    st, out = route("POST", "/v1/peers/invites")(ctx, {"signed": {"changes": [leaf("peer.invite", {})]}})
    assert st == 200 and out["code"] == "c0de" and fed.paths() == ["/v1/invite"] and ctx.appended == ["peer.invite"]


def test_a_failing_federation_appends_nothing(fed, ctx):
    fed.down = True
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/invites")(ctx, {"signed": {"changes": [leaf("peer.invite", {})]}})
    assert e.value.status == 503 and ctx.appended == []


def test_an_op_the_route_did_not_name_is_refused(fed, ctx):
    with pytest.raises(peers.HttpError):
        route("POST", "/v1/peers/invites")(ctx, {"signed": {"changes": [leaf("peer.remove", {"peer": A})]}})
    assert fed.calls == []


def test_accept_refuses_a_binding_for_another_root(fed, ctx):
    signed = {"changes": [leaf("peer.accept", {"group": "g", "fp": A, "person": "pr_1"}),
                          leaf("asker.peer", {"person": "pr_1", "root": B}, "askers", "as_1")]}
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/accept")(ctx, {"signed": signed, "code": "c0de"})
    assert e.value.status == 400 and fed.calls == [] and ctx.appended == []


def test_accept_binds_the_peer(fed, ctx):
    signed = {"changes": [leaf("peer.accept", {"group": "g", "fp": A, "person": "pr_1"}),
                          leaf("asker.peer", {"person": "pr_1", "root": A}, "askers", "as_1")]}
    st, out = route("POST", "/v1/peers/accept")(ctx, {"signed": signed, "code": "c0de"})
    assert st == 200 and out["peer"] == A and peers.binding(ctx, A) == ("as_1", "pr_1")


@pytest.mark.parametrize("fp", ["A" * 64, "a" * 63, "a" * 52, "z" * 64, A + "\n"])
def test_a_fingerprint_is_64_lowercase_hex(fed, ctx, fp):
    with pytest.raises(peers.HttpError) as e:
        route("GET", "/v1/peers/:fp/safety")(ctx, {"_params": {"fp": fp}})
    assert e.value.status == 400 and fed.calls == []


def test_bind_needs_a_paired_suslik(fed, ctx):
    signed = {"changes": [leaf("asker.peer", {"person": "pr_2", "root": B}, "askers", "as_2")]}
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/:fp/bind")(ctx, {"_params": {"fp": B}, "signed": signed})
    assert e.value.status == 404 and ctx.appended == []


def _ask_body(text="When are you free next week?", fp=A, **over):
    fb = {"text": text, "owner_only": False}
    body = {"_params": {"fp": fp}, "text": text,
            "signed": {"changes": [leaf("peer.ask", {"peer": fp, "type": "ask", "body_sha256": P.dhash(fb)})]}}
    body.update(over)
    return body


def test_ask_sends_exactly_the_approved_body(fed, ctx):
    bound(ctx)
    st, out = route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    assert st == 200 and out == {"id": ASK_ID, "send_at": SEND_AT * 1000, "state": "queued"}
    _, path, sent = fed.calls[-1]
    assert path == "/v1/send" and sent["frame"] == {"type": "ask", "body": {"text": "When are you free next week?",
                                                                           "owner_only": False}}
    st, listed = route("GET", "/v1/asks/outgoing")(ctx, {})
    assert listed["asks"][0]["text"] == "When are you free next week?" and listed["asks"][0]["state"] == "queued"
    assert listed["asks"][0]["send_at"] == SEND_AT * 1000


def test_ask_refuses_an_approval_for_other_words(fed, ctx):
    bound(ctx)
    body = _ask_body()
    body["text"] = "Something else"
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/:fp/asks")(ctx, body)
    assert e.value.status == 400 and fed.calls == []


def test_ask_refuses_an_unbound_or_revoked_peer(fed, ctx):
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    assert e.value.status == 403
    bound(ctx)
    ctx.records["askers"].append(Rec(leaf=leaf("asker.revoke", {"asker": "as_1"}, "askers", "as_1")))
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    assert e.value.status == 403 and fed.calls == []


def test_remove_narrows_first_even_with_federation_down(fed, ctx):
    bound(ctx)
    fed.down = True
    signed = {"changes": [leaf("peer.remove", {"peer": A, "block": False}),
                          leaf("asker.revoke", {"asker": "as_1"}, "askers", "as_1")]}
    st, out = route("DELETE", "/v1/peers/:fp")(ctx, {"_params": {"fp": A}, "signed": signed})
    assert st == 202 and out["removed"] and peers.binding(ctx, A) is None


def _item(seq, frame, fp=A):
    return {"seq": seq, "group": "g", "peer": fp, "frame": frame, "received_at": 1, "root": ROOT_PUB}


def test_inbound_asks_wait_for_the_hook(fed, tmp_path):
    ctx = FakeCtx(tmp_path, hook=False)
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free on Friday?"}})]
    assert peers.poll_once(ctx) == 0 and fed.acked == 0 and len(fed.inbox) == 1


def test_inbound_ask_becomes_a_card_and_is_acknowledged(fed, ctx):
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free on Friday?"}})]
    assert peers.poll_once(ctx) == 1 and fed.acked == 1 and ctx.inbound == [(ASK_ID, A, "Free on Friday?")]
    assert ctx.inbound_roots == [ROOT_PUB]           # for desk-core's co-signature check against the pinned root
    assert peers.store(ctx).cursor() == 1


def _later(monkeypatch, ms):
    now = peers._now_ms()
    monkeypatch.setattr(peers, "_now_ms", lambda: now + ms)


def test_one_item_that_fails_holds_back_nothing_after_it_and_is_tried_again(fed, ctx, monkeypatch):
    bound(ctx)
    route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    ctx.inbound_error = RuntimeError("desk-core's own trouble")
    fed.inbox = [_item(1, {"type": "ask", "id": "f" * 32, "body": {"text": "Free?"}}),
                 _item(2, {"type": "answer", "re": ASK_ID, "body": {"text": "Yes"}})]
    assert peers.poll_once(ctx) == 2 and fed.acked == 2 and fed.inbox == [] and ctx.inbound == []
    row = route("GET", "/v1/asks/outgoing")(ctx, {})[1]["asks"][0]
    assert (row["state"], row["answer"]) == ("answered", "Yes")
    # tried again when due, less and less often; once it works it is gone
    ctx.inbound_error = None
    assert peers.poll_once(ctx) == 0 and ctx.inbound == []
    ctx.inbound_error = peers.HttpError(503, "busy")
    _later(monkeypatch, peers.PARK_FIRST_MS)
    peers.poll_once(ctx)
    parked = peers.store(ctx).rows("SELECT tries, next_at FROM open.parked")
    assert parked == [{"tries": 2, "next_at": peers._now_ms() + 2 * peers.PARK_FIRST_MS}]
    ctx.inbound_error = None
    _later(monkeypatch, 2 * peers.PARK_FIRST_MS)
    peers.poll_once(ctx)
    assert ctx.inbound == [("f" * 32, A, "Free?")] and peers.store(ctx).rows("SELECT * FROM open.parked") == []


def test_an_item_set_aside_for_good_goes_after_fourteen_days(fed, ctx, monkeypatch):
    ctx.inbound_error = RuntimeError("never works")
    fed.inbox = [_item(1, {"type": "ask", "id": "f" * 32, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    _later(monkeypatch, peers.OPEN_KEEP_MS - 60_000)
    peers.poll_once(ctx)
    (row,) = peers.store(ctx).rows("SELECT next_at FROM open.parked")
    assert row["next_at"] - peers._now_ms() <= peers.PARK_MAX_MS
    _later(monkeypatch, 120_000)
    peers.poll_once(ctx)
    assert peers.store(ctx).rows("SELECT * FROM open.parked") == []


def test_a_refused_root_is_dropped_and_a_desk_error_is_retried(fed, ctx, monkeypatch):
    ctx.inbound_error = peers.HttpError(403, "unknown_root")
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    assert peers.poll_once(ctx) == 1 and fed.acked == 1
    ctx.inbound_error = peers.HttpError(500, "busy")
    fed.inbox = [_item(2, {"type": "ask", "id": "f" * 32, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    ctx.inbound_error = None
    _later(monkeypatch, peers.PARK_FIRST_MS)
    peers.poll_once(ctx)
    assert [i[0] for i in ctx.inbound] == ["f" * 32]


def test_answers_update_asked_by_me_and_only_for_our_asks(fed, ctx):
    bound(ctx)
    route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    fed.inbox = [_item(1, {"type": "ask.held", "re": ASK_ID, "body": {}}),
                 _item(2, {"type": "answer", "re": ASK_ID, "body": {"text": "Thursday after five"}}, fp=B),
                 _item(3, {"type": "answer", "re": ASK_ID, "body": {"text": "Thursday after five"}}),
                 _item(4, {"type": "ask.closed", "re": ASK_ID, "body": {}})]
    assert peers.poll_once(ctx) == 4
    row = route("GET", "/v1/asks/outgoing")(ctx, {})[1]["asks"][0]
    assert row["state"] == "answered" and row["answer"] == "Thursday after five"
    assert [a[0] for a in ctx.audits].count("peer.answer") == 1


C1, C2 = "c" * 64, "d" * 64     # two decisions' commitments (item.decision.C)


def _answer_item(kind="owner", ask=ASK_ID, do="send", c=C1):
    sender = {"t": "decision.sender", "kind": kind, "do": do, "body": {"text": "Thursday after five"}}
    return {"type": "answer", "ask": ask, "decision": {"C": c, "env": {}, "page": {}, "sender": {"leaf": sender},
                                                       "sig": ""}, "verdict": {"obj": {}}}


def test_send_answer_refuses_templates_and_unknown_asks(fed, ctx):
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item(kind="template"))
    assert e.value.status == 409
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item())
    assert e.value.status == 404 and fed.calls == []


def test_send_answer_goes_to_the_peer_that_asked(fed, ctx):
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    out = peers.send_answer(ctx, _answer_item())
    _, path, sent = fed.calls[-1]
    assert path == "/v1/send" and sent["peer"] == A and out["send_at"] == (SEND_AT + 1) * 1000
    assert sent["frame"] == {"type": "answer", "id": out["id"], "re": ASK_ID, "body": {"text": "Thursday after five"}}
    assert peers.ID_RE.fullmatch(out["id"])
    assert sent["decision"]["sender"]["leaf"]["kind"] == "owner" and sent["verdict"] == {"obj": {}}


def test_a_suspended_askers_answer_is_a_retryable_409_and_nothing_is_recorded(fed, ctx, monkeypatch):
    # fed-signer holds the co-signature (federation answers 409 asker_suspended): desk-core sees desk-core's own code,
    # a hold it can retry once the owner lifts the suspension, and no answer is audited as sent
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    real = fed.call

    def held(method, path, body=None, timeout=30):
        if path == "/v1/send":
            raise peers.FedError(409, {"error": "asker_suspended", "detail": "held: asker_suspended: suspended"})
        return real(method, path, body, timeout)

    monkeypatch.setattr(fed, "call", held)
    audited = len(ctx.audits)
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item())
    assert (e.value.status, e.value.code) == (409, "asker_suspended")
    assert len(ctx.audits) == audited
    monkeypatch.setattr(fed, "call", real)
    assert peers.send_answer(ctx, _answer_item())["send_at"] == (SEND_AT + 1) * 1000      # lifted: the same item goes


# desk-core hands an answer over outside its locks, and again after a crash or a raised error (core_routes.mount_peers):
# the module takes it once per decision commitment C, and answers a repeat as it answered the first.
def test_a_repeat_of_a_decision_is_taken_once_and_answered_as_the_first(fed, ctx):
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    first = peers.send_answer(ctx, _answer_item())
    assert peers.send_answer(ctx, _answer_item()) == first == {"id": first["id"], "send_at": (SEND_AT + 1) * 1000}
    assert fed.paths().count("/v1/send") == 1 and len(fed.frames) == 1
    assert [a[0] for a in ctx.audits].count("peer.answer.sent") == 1
    with pytest.raises(peers.HttpError) as e:       # another decision on the same ask: federation's own rule holds
        peers.send_answer(ctx, _answer_item(c=C2))
    assert e.value.status == 403 and len(fed.frames) == 1


@pytest.mark.parametrize("status, error", [(503, "unreachable"), (500, "internal")])
def test_a_hand_off_whose_reply_was_lost_gets_that_reply_with_its_repeat(fed, ctx, monkeypatch, status, error):
    # federation queued the answer, but its reply never came back (a timeout, a crash, its tip write failing after the
    # commit): the repeat goes as the same frame, and federation gives it the first reply again
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    real = fed.call

    def lost(method, path, body=None, timeout=30):
        real(method, path, body, timeout)
        raise peers.FedError(status, {"error": error, "detail": "after the commit"})

    monkeypatch.setattr(fed, "call", lost)
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item())
    assert e.value.status >= 500 and "peer.answer.sent" not in [a[0] for a in ctx.audits]
    monkeypatch.setattr(fed, "call", real)
    out = peers.send_answer(ctx, _answer_item())
    assert out == {"id": fed.frames[0]["id"], "send_at": (SEND_AT + 1) * 1000} and len(fed.frames) == 1
    sends = [b for _, p, b in fed.calls if p == "/v1/send"]
    assert len(sends) == 2 and sends[0]["frame"] == sends[1]["frame"]      # the repeat named the same frame
    assert peers.send_answer(ctx, _answer_item()) == out and fed.paths().count("/v1/send") == 2
    assert [a[0] for a in ctx.audits].count("peer.answer.sent") == 1


@pytest.mark.parametrize("status, error", [(503, "unreachable"), (503, "signer_unreachable"), (500, "internal")])
def test_a_refusal_after_an_attempt_that_never_arrived_stands(fed, ctx, monkeypatch, status, error):
    # the first attempt queued nothing (no connection, fed-signer down, a 500 before the commit), then federation refuses:
    # not bound, its heads not accepted, fed-signer's refusal, the ask closed. Never taken for "the first went"
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    real, sends = fed.call, []

    def failing(method, path, body=None, timeout=30):
        sends.append(body["frame"]["id"])
        if len(sends) == 1:
            raise peers.FedError(status, {"error": error})
        raise peers.FedError(403, {"error": "refused", "detail": "that Suslik is not bound to a person, or was revoked"})

    monkeypatch.setattr(fed, "call", failing)
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item())
    assert (e.value.status, e.value.code) == ((502, error) if status == 500 else (status, error))
    for _ in range(2):
        with pytest.raises(peers.HttpError) as e:
            peers.send_answer(ctx, _answer_item())
        assert (e.value.status, e.value.code) == (403, "refused")
    # one decision is one frame, whatever happens: fed-signer may have co-signed it
    assert len(set(sends)) == 1 and fed.frames == [] and "peer.answer.sent" not in [a[0] for a in ctx.audits]
    monkeypatch.setattr(fed, "call", real)
    assert peers.send_answer(ctx, _answer_item())["id"] == sends[0]        # bound again: it goes, once
    assert len(fed.frames) == 1


def test_an_audit_that_fails_is_written_with_the_repeat(fed, ctx, monkeypatch):
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    real = ctx.audit

    def broken(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(ctx, "audit", broken)
    with pytest.raises(OSError):
        peers.send_answer(ctx, _answer_item())
    monkeypatch.setattr(ctx, "audit", real)
    assert peers.send_answer(ctx, _answer_item())["send_at"] == (SEND_AT + 1) * 1000 and len(fed.frames) == 1
    assert [a[0] for a in ctx.audits].count("peer.answer.sent") == 1


def test_a_refused_hand_off_is_never_taken_for_a_sent_one(fed, ctx, monkeypatch):
    # federation's own answer (the ask closed, the peer revoked) is the outcome: a repeat asks again and is refused
    # again, never reported as sent
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    fed.answered.add(ASK_ID)
    for _ in range(2):
        with pytest.raises(peers.HttpError) as e:
            peers.send_answer(ctx, _answer_item())
        assert e.value.status == 403
    assert fed.paths().count("/v1/send") == 2 and fed.frames == []


@pytest.mark.parametrize("c", [None, "", "C" * 64, "c" * 63, 7])
def test_an_answer_names_its_decisions_commitment(fed, ctx, c):
    fed.inbox = [_item(1, {"type": "ask", "id": ASK_ID, "body": {"text": "Free?"}})]
    peers.poll_once(ctx)
    with pytest.raises(peers.HttpError) as e:
        peers.send_answer(ctx, _answer_item(c=c))
    assert (e.value.status, e.value.code) == (400, "bad_item") and fed.frames == []


def test_the_client_maps_federation_errors():
    def refusing(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, io.BytesIO(json.dumps({"error": "refused"}).encode()))

    def down(req, timeout):
        raise urllib.error.URLError("no route")

    with pytest.raises(peers.FedError) as e:
        peers.Federation("http://federation.invalid:8461", "t", refusing).call("GET", "/v1/peers")
    assert e.value.status == 403 and e.value.body == {"error": "refused"}
    with pytest.raises(peers.FedError) as e:
        peers.Federation("http://federation.invalid:8461", "t", down).call("GET", "/v1/peers")
    assert e.value.status == 503


def test_words_live_apart_from_the_backed_up_state(fed, ctx, tmp_path):
    bound(ctx)
    route("POST", "/v1/peers/:fp/asks")(ctx, _ask_body())
    assert b"When are you free" not in (tmp_path / "desk" / "peers.db").read_bytes()
    assert b"When are you free" in (tmp_path / "desk-open" / "peers" / "open.db").read_bytes()


def test_revocation_is_an_approval_only_for_the_devices_own_key(fed, ctx):
    agree = "B" + "A" * 86
    st, _ = route("POST", "/v1/peers/revocation")(ctx, {"signed": {"changes": [leaf("peer.revocation", {"agree_pub": agree})]}})
    assert st == 200 and fed.paths() == ["/v1/revocation"] and ctx.appended == []
    with pytest.raises(peers.HttpError) as e:
        route("POST", "/v1/peers/revocation")(ctx, {"signed": {"changes": [leaf("peer.revocation", {"agree_pub": "short"})]}})
    assert e.value.status == 400 and len(fed.calls) == 1
