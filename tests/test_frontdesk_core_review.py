# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core against the independent review of feat/circles-core: each finding as the rule it breaks, held by a test
(and, in tests/test_frontdesk_core_mutants.py, a mutant that breaks the rule). Invented names and data only."""
import json
import os
import re
from pathlib import Path

import pytest

import core_decide as D
import core_desk
import core_sched as S
import proto as P
from frontdesk_core_kit import NOW, Kit
from frontdesk_kit import log_dirs
from test_frontdesk_core import another_day, answers, asked, fk, opened_summary, ready_ask, sends  # noqa: F401


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def auto_on(kit, intent="availability", ready=True):
    """The circle answers `intent` by itself; with `ready`, Suslik's draft of every open ask is written now
    (kit.auto_ready): what goes at the release moment is that draft."""
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", kit.signed([
        ("release", "auto_switch.set", f"auto:{kit.circle}:{intent}",
         {"circle": kit.circle, "intent": intent, "on": True})]))
    assert s == 200, out
    for x in kit.desk.db.q("SELECT id FROM asks WHERE state='open'") if ready else []:
        kit.auto_ready(x["id"])


def first_then_another(kit, day_range=None):
    """A first answer (for the 20th to the 22nd), then a ready card about another range (the 22nd alone, or
    day_range: the same range again after the repeat window)."""
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    assert out["results"][0]["state"] == "queued", out
    if day_range is None:
        return first, another_day(kit)
    kit.budget(kit.person, repeat_days=0)
    kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": day_range[0], "to": day_range[1]})])
    a, s, out = kit.ask(text="And those days again?")
    kit.desk.process_pending()
    return first, a


# ------------------------------------------------------------------------------------------------ budgets (§7.6)

# ------------------------------------------------------------------------------------------------ holds (§7.1 step 5)

# ------------------------------------------------------------------------------------------------ the ledger (§7.4)

# ------------------------------------------------------------------------------------------------ the peer hooks

def test_an_approval_only_peer_op_is_recent_and_spent_once(kit):
    """peer.ask is never appended, so no base_version stops a second use: it is a 24-hour, one-use approval."""
    from core_routes import PeerCtx
    from fdhttp import HttpError
    import proto as P
    kit.setup_person()
    ctx = PeerCtx(kit.desk)
    body_sha = P.dhash({"text": "Are you free on Friday?"})

    def approval(ts):
        leaf = kit.owner.change("changes", "peer.ask", f"ask:{body_sha}", {"body_sha256": body_sha, "peer": "f" * 64})
        return kit.owner.sign("peer.ask", [leaf], ts=ts)
    with pytest.raises(HttpError) as e:
        ctx.verify_envelope(approval(NOW - 30 * 86400_000), {"peer.ask"})
    assert e.value.code == "too_old"
    signed = approval(NOW)
    assert ctx.verify_envelope(signed, {"peer.ask"})["changes"]
    with pytest.raises(HttpError) as e:
        ctx.verify_envelope(json.loads(json.dumps(signed)), {"peer.ask"})
    assert e.value.code == "replay"
    # signed before a heads.accept, by its ts and its release head: never appended, so it never stops one vouching
    early = approval(NOW - 1)
    st = kit.owner.state()
    kit.owner.commit("release", "heads.accept", "heads.accept",
                     {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}}, ts=NOW)
    assert ctx.verify_envelope(early, {"peer.ask"})["changes"]


def test_desk_core_verifies_a_peers_cosignature_itself(kit):
    """Our own federation cannot forge a peer's ask: the co-signature must verify under the root pinned in askers."""
    from core_routes import PeerCtx
    from fdhttp import HttpError
    from test_frontdesk_core_peers import GROUP, Peer, bind
    import proto as P
    peer = Peer()
    ours = bind(kit, peer)
    ctx = PeerCtx(kit.desk)
    f = peer.frame(ours)
    junk = dict(f, cosig=P.b64u(b"\0" * 64))
    with pytest.raises(HttpError) as e:
        ctx.inbound_peer(junk["id"], peer.fp, GROUP, junk, NOW, peer.pub)
    assert e.value.code == "bad_cosig"
    other = Peer()
    forged = other.frame(ours)
    with pytest.raises(HttpError) as e:                     # federation names another key as the peer's root
        ctx.inbound_peer(forged["id"], peer.fp, GROUP, forged, NOW, other.pub)
    assert e.value.code == "bad_cosig"
    assert ctx.inbound_peer(f["id"], peer.fp, GROUP, f, NOW, peer.pub)["ok"]


# ------------------------------------------------------------------------------------------------ nothing in clear

def _raw_db(kit):
    import os
    with open(os.path.join(kit.dir, "desk", "circles.db"), "rb") as f:
        return f.read()


def test_the_backup_exclude_is_desk_cores_own_open_directory(kit):
    """connector.json's exclude names the directory desk-core writes clear text to, so the two can never drift."""
    import os
    from proto import OPEN_DIR
    root = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(root, "connectors", "platform", "circles", "connector.json"), encoding="utf-8") as f:
        excl = [x["glob"] for x in json.load(f)["backup"]["exclude"] if x["store"] == "circles"]
    assert OPEN_DIR in excl and OPEN_DIR == "desk-open"
    assert os.path.dirname(kit.desk.open_dir) == kit.dir and os.path.basename(kit.desk.open_dir) == OPEN_DIR


# ------------------------------------------------------------------------------------------------ §12: the bind

def _auto_waiting(kit):
    """An automatic answer handed to the day signer: (ask, the check-in/auto file desk-core wrote)."""
    import os
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        return a, json.load(f)


@pytest.mark.parametrize("lang, says", [("en", "aren't available yet"), ("ru", "пока недоступны")])
def test_while_unavailable_automatic_answers_cannot_be_switched_on(kit, lang, says):
    """Without AUTO_ANSWERS: no row may be switched on or is recommended, `on: true` is refused with its own code and
    the owner's line, `on: false` is still taken, and both screens say why in place of the explainer."""
    ready_ask(kit)
    kit.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": lang})
    path = f"/v1/trust-circles/{kit.circle}/auto"

    def put(on, intent="availability"):
        return kit.call("PUT", path, kit.signed([("release", "auto_switch.set", f"auto:{kit.circle}:{intent}",
                                                  {"circle": kit.circle, "intent": intent, "on": on})]))
    auto_on(kit)                                              # signed while it was available
    for n in range(S.RECOMMENDED_UNEDITED):
        kit.desk.db.x("INSERT INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, unedited) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)", f"ak_{n}", "e", "{}", "sent", NOW, NOW + n, "send", kit.person,
                      '["availability"]', 1)
    _s, before = kit.call("GET", path)
    row = {x["intent"]: x for x in before["rows"]}["availability"]
    assert row["allowed"] is row["recommended"] is True and says not in before["explainer"]
    kit.desk.auto_answers = False
    s, got = kit.call("GET", path)
    assert s == 200 and got["rows"] and not any(x["allowed"] or x["recommended"] for x in got["rows"]), got["rows"]
    _s, st = kit.call("GET", "/v1/circles-settings")
    assert says in got["explainer"] and st["auto_explainer"]["text"] == got["explainer"]
    seq = len(kit.owner.state().records["release"])
    s, out = put(True, "plans")
    assert (s, out["code"], out["error"]) == (409, "auto_unavailable", got["explainer"]), out
    assert len(kit.owner.state().records["release"]) == seq
    s, out = put(False)
    assert s == 200, out
    assert not kit.desk.view().auto.get((kit.circle, "availability"))


def _poll(kit, after):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": str(after), "wait": "0"}, router=kit.gate)
    assert s == 200, ob
    return ob


# ------------------------------------------------------------------------------------------------ the asker's assertion

N_P256 = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _inbound(kit, ask, a, ask_id):
    return kit.call("POST", "/v1/inbound", {"type": "ask", "ask_id": ask_id, "asker": kit.asker, "ask": ask,
                                            "assertion": a, "received_at": NOW}, router=kit.gate)


def test_the_same_assertion_asks_once_whatever_its_signature_encoding(kit):
    """(r, s) and (r, n - s) sign the same message: the replay set keys on what was signed, so a gate cannot ask
    twice with the twin signature."""
    import os
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
    import assertion as AS
    import proto as P
    from frontdesk_core_kit import HOST
    kit.setup_person()
    ask = {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    a = AS.make(kit.cred, ask, HOST, P.b64u(os.urandom(16)), kit.clock())
    r, s_ = decode_dss_signature(P.unb64u(a["signature"]))
    twin = dict(a, signature=P.b64u(encode_dss_signature(r, N_P256 - s_)))
    assert _inbound(kit, ask, a, "ak_" + "B" * 16)[0] == 200
    s, out = _inbound(kit, ask, twin, "ak_" + "C" * 16)
    assert s == 409 and out["code"] == "replay", out
    assert _inbound(kit, ask, a, "ak_" + "D" * 16)[0] == 409


@pytest.mark.parametrize("bad", ["future", "cross_origin", "create"])
def test_an_assertion_from_the_future_another_origin_or_a_registration_is_refused(kit, bad):
    import base64
    import hashlib
    import os
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    import assertion as AS
    import proto as P
    from frontdesk_core_kit import HOST
    kit.setup_person()
    ask = {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    ts = kit.clock() + (AS.MAX_SKEW_MS + 60_000 if bad == "future" else 0)
    a = AS.make(kit.cred, ask, HOST, P.b64u(os.urandom(16)), ts)
    if bad != "future":
        cd = json.loads(base64.urlsafe_b64decode(a["clientDataJSON"] + "=="))
        cd.update({"crossOrigin": True} if bad == "cross_origin" else {"type": "webauthn.create"})
        cdj = json.dumps(cd).encode()
        ad = P.unb64u(a["authenticatorData"])
        sig = kit.cred.sign(ad + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        a = dict(a, clientDataJSON=P.b64u(cdj), signature=P.b64u(sig))
    s, out = _inbound(kit, ask, a, "ak_" + "E" * 16)
    assert s in (400, 401, 403) and kit.desk.db.one("SELECT 1 FROM asks WHERE id=?", "ak_" + "E" * 16) is None, out


# ------------------------------------------------------------------------------------------------ what must pass

def _decide_with(kit, a, leaf, name=True):
    """The owner's app renders the body with his own change leaf applied, signs both under one envelope; the
    sender leaf names a Remember's widen leaf (unless `name` is False)."""
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    eff = kit.desk.draft(r, kit.desk.read_open(a), pending=[leaf])
    assert eff["body"] is not None, [(p["status"], p["reason"]) for p in eff["parts"]]
    import proto as P
    extra = {"widen": P.leaf_hash(leaf).hex()} if leaf["op"] == "policy.widen" and name else None
    leaves = kit.decision_leaves(a, body_text=eff["body"]["text"], preview_text=eff["body"]["preview"],
                                 extra=extra) + [leaf]
    return kit.decide(leaves)


def _sender_ok(kit, a):
    import sender as SND
    from test_frontdesk_core import sender_state
    (it,) = answers(kit, a)
    res = SND.check_outbound(it, sender_state(kit, a), SND.Ledger(), NOW)
    assert res.ok, res.code


def _undo(kit, a, **kw):
    return kit.call("POST", f"/v1/asks/{a}/undo", kit.signed([("release", "asks.undo", f"undo:{a}", {"ask": a})], **kw))


def _gate_says(kit, a, **b):
    s, out = kit.notice(b.pop("type"), a, **b)
    assert s == 200, out
    return out["state"]


def _told(kit, a):
    """What his app reads of the decision."""
    s, page = kit.call("GET", "/v1/asks", query={"state": "closed"})
    return next(c["decided"] for c in page["cards"] if (c.get("ask") or c["card"]["obj"]["ask"]) == a)


def _older_than_his_change(kit):
    """An answer desk-gate holds a time for, then a change of his: at its time it is refused as too old."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    kit.slot_drawn(a)
    kit.budget("default", days_ask=20)
    assert _gate_says(kit, a, type="refused", code="gate_heads_min") == "waiting"
    return a


def test_an_answer_from_no_slice_goes_again_once_per_state_of_the_chains(kit):
    a = ready_ask(kit)
    rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a))
    kit.decide(kit.decision_leaves(a, kind="refusal", body_text=rb["text"], preview_text=rb["preview"]))
    ahead = {"type": "refused", "code": "gate_heads_min_ahead_of_the_chain"}
    assert [_gate_says(kit, a, **ahead) for _ in range(3)] == ["reissued", "waiting", "waiting"]
    assert _told(kit, a)["waits_for"] == ["desk-core"] and _told(kit, a)["line"] == "Waiting for the server"
    n = len(answers(kit, a))
    S.tick(kit.desk)
    assert len(answers(kit, a)) == n
    kit.budget("default", days_ask=20)                                 # the chain moved: the missing record may be in
    S.tick(kit.desk)
    assert len(answers(kit, a)) == n + 1
    assert _gate_says(kit, a, **ahead) == "waiting"


def test_which_reader_an_answer_waits_for(kit):
    now = dict(kit.desk.state().heads)
    old = {**now, "release": "ab" * 32}

    def part(by, heads):
        return {"obj": {"heads": heads}, "by": by}
    day, quote = part("day-signer", old), part("desk-export", old)
    for rows, manifest, code, want in [
            ([day, quote], day, "gate_heads_min", ["day-signer", "desk-export"]),
            ([quote], part("day-signer", now), "gate_heads_min", ["desk-export"]),
            ([day], day, "gate_heads_min_ahead_of_the_chain", ["desk-core"]),
            ([], None, "gate_heads_min", ["desk-core"])]:
        assert D._behind(kit.desk, {"rows": rows, "manifest": manifest}, code) == want


def _waiting(kit, n: int) -> list:
    """Open asks with no row for their days: no draft."""
    asks = [kit.ask()[0] for _ in range(n)]
    kit.desk.process_pending()
    S.tick(kit.desk)
    for a in asks:
        card, _ = kit.card(a)
        assert card["body"] is None and card["parts"][0]["reason"] in ("stale", "beyond_calendar"), card["parts"]
    return asks


def _change_circle(kit, intents: dict) -> None:
    """He changes what the circle may be told, from his app: his open cards are drafted again at once."""
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/policy", kit.signed([
        ("release", "policy.set", f"policy:{kit.circle}", {"circle": kit.circle, "contours": [], "intents": intents,
                                                           "trip_lead_days": 3, "quotes_auto": False})]))
    assert s == 200, out


def _ready(kit, precision="free_busy_day") -> str:
    kit.setup_person(intents={"availability": precision})
    kit.days(kit.person, "2027-01-20", 3)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    kit.release_run()
    S.tick(kit.desk)
    assert kit.card(ask_id)[0]["body"] and kit.card(ask_id)[0]["flag"]
    return ask_id


def _later(kit, minutes: int, signer=True) -> None:
    kit.clock.t += minutes * 60_000
    if signer:
        kit.release_run()
    S.tick(kit.desk)


def _peer_ask(kit) -> str:
    """One verified peer's open ask: drafted with a flag statement and no his-days statement."""
    from core_routes import PeerCtx
    from test_frontdesk_core_peers import GROUP, PEER_ASKER, Peer, verify
    peer, ours = Peer(), "ab" * 32
    kit.owner.commit("askers", "root.pin", ours, {})
    kit.owner.commit("askers", "asker.peer", PEER_ASKER, {"person": kit.person, "root": peer.fp})
    verify(kit, peer)
    f = peer.frame(ours, at=kit.clock() // 60_000)
    assert PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, kit.clock(), peer.pub)["ok"]
    kit.desk.process_pending()
    card, _ = kit.card(f["id"])
    assert card["body"] and card["flag"] and card["hisdays"] is None
    return f["id"]


def _decided_audit(kit, ask_id):
    import proto as P
    (row,) = kit.desk.db.q("SELECT sealed FROM audit WHERE ask_id=? AND kind='owner.decided'", ask_id)
    return P.dcbor_decode(P.open_sealed(kit.owner.audit_seed, "audit", row["sealed"]))


def test_a_polite_no_tells_nothing(kit):
    a = ready_ask(kit)
    rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a))
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="refusal", body_text=rb["text"], preview_text=rb["preview"]))
    assert out["results"][0]["state"] == "queued", out
    assert kit.desk.db.q("SELECT 1 FROM released WHERE ask_id=?", a) == []
    assert _decided_audit(kit, a) == {"do": "refusal", "body": rb["text"]}


# ------------------------------------------------------------------------------------------------ asks.decide1

# -- the decision's own guards, each on its own (the review's survivors)

def _leaves(kit, a, page=None, **kw):
    """decision_leaves with the page leaf changed by `page` and the sender re-pointed at it."""
    import proto as P
    pl, sl = kit.decision_leaves(a, **kw)
    if page:
        page(pl)
        sl["page_leaf"] = P.leaf_hash(pl).hex()
    return [pl, sl]


def _result(kit, leaves):
    (s, out), _ = kit.decide(leaves)
    assert s == 200, out
    return out["results"][0]


def test_desk_core_takes_a_heads_accept_only_fresh_alone_and_at_the_current_heads(kit):
    """A heads.accept vouches, after a restore, for the heads at its position: desk-core takes one signed within 30
    seconds before its clock and 2 seconds after it (else 422 `clock`, with its time and the owner's words), signed
    alone, naming the chains' current heads and seqs (else 409 `heads`, with them)."""
    import chains as CH
    import core_routes as RT
    import proto as P

    def current():
        st = kit.owner.state()
        return {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}}

    def post(body, ts=None, more=()):
        return kit.call("POST", "/v1/circles/changes", kit.signed(
            [("release", "heads.accept", "heads.accept", body), *more], ts=ts))
    now = kit.clock()
    for ts in (now - 10 * 60 * 1000, now - CH.APPROVER_SKEW_MS - 1, now + CH.APPROVER_AHEAD_MS + 1):
        s, out = post(current(), ts)
        assert (s, out) == (422, {"code": "clock", "server_time": now,
                                  "error": RT.words("en")["approvers.refused.clock"]}), (ts - now, out)
    s, out = post(current(), now - CH.APPROVER_SKEW_MS)
    assert s == 200, out
    stale = current()
    assert post(stale)[0] == 200
    s, out = post(stale)                                       # the heads before the last record
    assert (s, out["code"], out["heads"], out["seqs"]) == (409, "heads", *current().values()), out
    s, out = post({**current(), "seqs": {**current()["seqs"], "release": 0}})
    assert (s, out["code"]) == (409, "heads"), out
    s, out = post(current(), more=[("release", "stop.all", "stop", {})])
    assert (s, out["code"]) == (400, "bad_envelope"), out
    s, out = post(current(), now + CH.APPROVER_AHEAD_MS)
    assert s == 200, out
    assert kit.owner.state().versions[("release", "heads.accept")] == 3


def _accept_now(kit):
    """The owner's app signs the current heads through desk-core, at its clock: (the heads.accept's record)."""
    import proto as P
    st = kit.owner.state()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "heads.accept", "heads.accept", {
        "heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}})]))
    assert s == 200, out
    return kit.owner.state().records["release"][-1]


def _setting(kit, value, **kw):
    return kit.call("POST", "/v1/circles/changes", kit.signed([
        ("changes", "settings.set", "settings:tone", {"key": "tone", "value": value})], **kw))


def test_desk_core_refuses_a_change_signed_before_the_newest_heads_accept(kit):
    """A change signed before the newest heads.accept, by its release head or by its ts, would stop that heads.accept
    vouching for the chains, and every reader whose mark is missing would stay stopped: 409 `heads` with the current
    heads and seqs, so the app signs it again. Signed at the heads.accept's own head and time, it is taken."""
    import proto as P
    before = kit.owner.state().heads["release"]
    kit.clock.t += 60_000
    acc = _accept_now(kit)
    t = acc.env["ts"]
    # its release head: the one before the heads.accept is refused, the heads.accept's own is taken
    s, out = _setting(kit, "a", heads={**kit.owner.state().heads, "release": before}, ts=t)
    st = kit.owner.state()
    assert (s, out["code"], out["heads"], out["seqs"]) == (
        409, "heads", dict(st.heads), {c: st.seq(c) for c in P.CHAINS}), out
    s, out = _setting(kit, "b", heads={**kit.owner.state().heads, "release": acc.hash}, ts=t)
    assert s == 200, out
    # its ts, at the heads.accept's head: 1 ms before it is a device clock behind (422 `clock`, with desk-core's
    # time to sign again at), at it is taken
    s, out = _setting(kit, "c", ts=t - 1)
    assert (s, out["code"], out["server_time"]) == (422, "clock", kit.clock()), out
    s, out = _setting(kit, "d", ts=t)
    assert s == 200, out
    # a newer heads.accept moves the bound with it
    kit.clock.t += 1000
    acc2 = _accept_now(kit)
    s, out = _setting(kit, "e", heads={**kit.owner.state().heads, "release": acc.hash}, ts=acc2.env["ts"])
    assert (s, out["code"]) == (409, "heads"), out


def test_desk_core_checks_the_heads_again_where_it_appends(kit):
    """verify_envelope and apply run outside one lock: a request appended between them is seen again under it. A change
    verified before a heads.accept and appended after it is refused (409 `heads`), and so is a heads.accept verified
    before a change and appended after it (its heads are no longer current): never a 200 that stops readers."""
    import core_ops as OPS
    from fdhttp import HttpError
    import proto as P
    kit.clock.t += 60_000
    stale = kit.signed([("changes", "settings.set", "settings:tone", {"key": "tone", "value": "warm"})])
    checked = kit.desk.verify_envelope(stale, OPS.CHANGES_ROUTE)
    _accept_now(kit)
    with pytest.raises(HttpError) as e:
        kit.desk.apply(stale, checked)
    assert (e.value.status, e.value.code) == (409, "heads")
    kit.clock.t += 60_000
    st = kit.owner.state()
    accept = kit.signed([("release", "heads.accept", "heads.accept",
                          {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}})])
    checked = kit.desk.verify_envelope(accept, OPS.CHANGES_ROUTE)
    s, out = _setting(kit, "cool")
    assert s == 200, out
    with pytest.raises(HttpError) as e:
        kit.desk.apply(accept, checked)
    assert (e.value.status, e.value.code, e.value.extra["heads"]) == (409, "heads", kit.owner.state().heads)
    assert sum(r.op == "heads.accept" for r in kit.owner.state().records["release"]) == 1


def test_a_device_a_minute_slow_gets_its_change_in_on_its_one_retry(kit):
    """After a heads.accept, a phone whose clock is 60 seconds behind signs a change dated before it: 422 `clock` with
    `server_time`, and its one retry, signed at that time against the same heads, is taken."""
    kit.clock.t += 60_000
    _accept_now(kit)
    s, out = _setting(kit, "warm", ts=kit.clock() - 60_000)
    assert (s, out["code"], out["server_time"]) == (422, "clock", kit.clock()), out
    s, out = _setting(kit, "warm", ts=out["server_time"])
    assert s == 200, out


def test_a_slow_device_s_one_retry_is_taken_after_a_heads_accept_from_a_fast_one(kit):
    """A heads.accept from a phone 2 seconds fast (the most desk-core takes), then a change from one 60 seconds slow:
    422 `clock` with `server_time` no earlier than the heads.accept, so the retry signed at it is taken at once."""
    import proto as P
    kit.clock.t += 60_000
    st = kit.owner.state()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "heads.accept", "heads.accept", {
        "heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}})], ts=kit.clock() + 2_000))
    assert s == 200, out
    s, out = _setting(kit, "warm", ts=kit.clock() - 60_000)
    assert (s, out["code"], out["server_time"]) == (422, "clock", kit.clock() + 2_000), out
    kit.clock.t += 300
    s, out = _setting(kit, "warm", ts=out["server_time"])
    assert s == 200, out


def test_desk_core_judges_an_approvers_change_again_at_its_clock_where_it_appends(kit):
    """A cancel verified just before a waited revocation falls due and appended after it: apply judges the rules again
    at desk-core's clock, and the outcome differs (422 `clock`), as if it had arrived then."""
    import core_ops as OPS  # noqa: F401
    from fdhttp import HttpError
    import proto as P
    mac = P.new_key()
    kid = P.key_id(P.pub_of(mac))
    s, out = kit.call("POST", "/v1/approvers", kit.signed([("approvers", "approver.add", f"approver:{kid}", {
        "key": kid, "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    kit.clock.t += 4 * 86400_000
    s, out = kit.call("DELETE", f"/v1/approvers/{kid}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid}", {"key": kid})], key=kit.owner.recovery))
    assert s == 200, out
    (rev,) = kit.call("GET", "/v1/approvers")[1]["revocations"]
    kit.clock.t = rev["effective_at"] - 5000
    signed = kit.signed([("approvers", "recovery.cancel", "recovery", {"seq": rev["seq"]})])
    signed.pop("wraps")                         # it goes beside the envelope; the route takes it out
    checked = kit.desk.verify_envelope(signed, frozenset({"recovery.cancel"}))
    kit.clock.t = rev["effective_at"]
    with pytest.raises(HttpError) as e:
        kit.desk.apply(signed, checked)
    assert (e.value.status, e.value.code, e.value.extra["server_time"]) == (422, "clock", kit.clock())


def test_two_invites_for_one_person_at_once_leave_one_link_asker(kit):
    """Two invites with new asker ids for one person, each checked before the other is appended: the one appended
    second is checked again under the write lock and refused (422 person_has_asker)."""
    import threading
    kit.setup_person()
    person = "pe_" + "Q" * 8
    real, inside, go = kit.desk.apply, threading.Event(), threading.Event()

    def paused(signed, checked, recheck=None):
        if not inside.is_set():
            inside.set()
            go.wait(10)
        return real(signed, checked, recheck=recheck)
    kit.desk.apply = paused
    got = {}
    first = threading.Thread(target=lambda: got.setdefault("first", _invite(kit, "as_" + "F" * 8, person=person)))
    first.start()
    assert inside.wait(10)
    got["second"] = _invite(kit, "as_" + "G" * 8, person=person)
    go.set()
    first.join(10)
    assert got["second"][0] == 200, got
    assert (got["first"][0], got["first"][1]["code"]) == (422, "person_has_asker"), got
    live = [a for a in kit.desk.view().askers.values() if a.person == person and not a.revoked]
    assert [a.id for a in live] == ["as_" + "G" * 8]


def _lift(kit, a):
    return kit.call("POST", f"/v1/asks/{a}/release-hold", kit.signed([
        ("changes", "hold.lift", f"hold:{kit.person}", {"person": kit.person})]))


def test_a_hold_lifted_while_a_new_ask_is_held_releases_that_ask_too(kit):
    """An ask arriving under a hold is found held, and the owner lifts the hold before it is opened: the lift waits on
    the person's lock until the ask is opened and drafted as held, then releases it with the others. Never a hold
    raised again after the lift, nor an ask left collapsed with a held card."""
    import threading
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    kit.desk._alert(kit.person, "sweep")
    first = kit.ask()[0]
    kit.desk.process_pending()
    second = kit.ask(text="And the 22nd?")[0]
    real, inside, go = kit.desk._budget_or_probe, threading.Event(), threading.Event()

    def paused(r, v):
        out = real(r, v)
        if threading.current_thread().name == "process" and not inside.is_set():
            inside.set()
            go.wait(10)
        return out
    kit.desk._budget_or_probe = paused
    proc = threading.Thread(target=kit.desk.process_pending, name="process")
    proc.start()
    assert inside.wait(10)                               # the new ask found held, not yet opened
    got = {}
    lift = threading.Thread(target=lambda: got.setdefault("lift", _lift(kit, first)))
    lift.start()
    lift.join(0.5)
    assert lift.is_alive()                               # waiting on the person's lock
    go.set()
    proc.join(10)
    lift.join(10)
    s, out = got["lift"]
    assert s == 200 and sorted(out["released"]) == sorted([first, second]), out
    assert kit.desk.db.q("SELECT 1 FROM holds WHERE person=?", kit.person) == []
    for a in (first, second):
        assert kit.desk.db.one("SELECT collapsed FROM asks WHERE id=?", a)["collapsed"] == 0
        assert kit.card(a)[0]["ready_reason"] != "hold", kit.card(a)[0]


def test_after_a_restore_a_late_change_is_signed_again_and_every_reader_resumes(kit):
    """A restore: every reader finds its marks missing and releases nothing until the owner's app signs the heads. A
    change signed before that heads.accept (queued offline) and sent after it is refused (409 `heads`), so it never
    stops the heads.accept vouching; signed again at the returned heads it is taken, and every reader resumes with no
    new heads.accept."""
    import shutil
    import reader as RD
    readers = ("day-signer", "desk-export")

    def ready():
        out = {}
        for name in readers:
            try:
                RD.open_logs(kit.dir, name, kit.clock())
                out[name] = True
            except RD.NotReady:
                out[name] = False
        return out
    kit.setup_person()
    shutil.rmtree(os.path.join(kit.dir, "marks"), ignore_errors=True)          # the restore: no marks
    assert ready() == {n: False for n in readers}
    kit.clock.t += 60_000
    queued = kit.signed([("changes", "settings.set", "settings:tone", {"key": "tone", "value": "warm"})])
    kit.clock.t += 60_000
    _accept_now(kit)
    s, out = kit.call("POST", "/v1/circles/changes", queued)
    assert (s, out["code"]) == (409, "heads"), out
    assert out["heads"] == kit.owner.state().heads
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("changes", "settings.set", "settings:tone", {"key": "tone", "value": "warm"})], heads=out["heads"]))
    assert s == 200, out
    assert ready() == {n: True for n in readers}
    assert sum(r.op == "heads.accept" for r in kit.owner.state().records["release"]) == 1


def test_a_retry_after_a_clock_straddle_gets_the_rules_outcome(kit):
    """A cancel signed just before a waited revocation falls due and sent after it is refused `clock`, on a correct
    clock too; the one retry the app makes, signed at `server_time`, gets the rule's outcome there (`bad_cancel`: the
    revocation has taken effect), never `clock` again."""
    import proto as P
    mac, found = P.new_key(), P.new_key()
    kid = lambda k: P.key_id(P.pub_of(k))                                     # noqa: E731
    s, out = kit.call("POST", "/v1/approvers", kit.signed([("approvers", "approver.add", f"approver:{kid(mac)}", {
        "key": kid(mac), "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    kit.clock.t += 4 * 86400_000
    s, out = kit.call("DELETE", f"/v1/approvers/{kid(mac)}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid(mac)}", {"key": kid(mac)})], key=kit.owner.recovery))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/approvers")
    (rev,) = out["revocations"]
    kit.clock.t = rev["effective_at"]

    def cancel(ts):
        return kit.call("POST", "/v1/approvers/recovery/cancel", kit.signed([
            ("approvers", "recovery.cancel", "recovery", {"seq": rev["seq"]})], ts=ts))
    s, out = cancel(rev["effective_at"] - 1)
    assert (s, out["code"], out["server_time"]) == (422, "clock", kit.clock()), out
    s, out = cancel(out["server_time"])
    assert (s, out["code"]) == (422, "bad_cancel"), out


def _blocking(kit, monkeypatch, a):
    """The card as signed, with a blocking risk (a busy run that never leaves), so only the guards differ."""
    real = kit.desk.load_card

    def load(ask_id):
        got = real(ask_id)
        if ask_id != a or got is None:
            return got
        card = dict(got[0], risk=got[0]["risk"] + [{"code": "blocking_run", "dates": [], "blocking": True}])
        return (card, *got[1:])
    monkeypatch.setattr(kit.desk, "load_card", load)


def test_an_owner_only_ask_is_never_parsed(kit):
    kit.setup_person()
    a, s, out = kit.ask(text="Just for you: are you around?", owner_only=True)
    assert s == 200, out
    kit.desk.process_pending()
    assert kit.llm_calls == [] and kit.desk.read_open(a).get("parse") is None
    assert kit.desk.ensure_parsed(a).get("parse") is None and kit.llm_calls == []


def test_a_reinvite_after_a_revoke_brings_back_no_old_device(kit):
    """Revoking the asker cuts every device it had, and any it registers while revoked; a later re-invite lets in
    only devices registered after it (the gate's own rule, #131), and a device revoke always holds."""
    import os

    import assertion as AS
    import proto as P
    kit.setup_person()
    old_key, old_sha = kit.cred, AS.cred_sha256(kit.cred_pub)
    s, r = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})]))
    assert s == 200, r
    stray = AS.cred_sha256(P.pub_of(P.new_key()))                    # put on the chain while the asker was revoked
    kit.owner.commit("askers", "asker.pending", kit.asker, {"asker": kit.asker, "cred_sha256": stray})
    token = os.urandom(16)
    s, out = kit.call("POST", "/v1/askers/invites", kit.signed([
        ("askers", "asker.invite", kit.asker, {"asker": kit.asker, "person": kit.person,
                                                "token_sha256": P.hx(token), "expires_at": NOW + 7 * 86400_000,
                                                "fingerprint": kit.owner.state().fingerprint})]))
    assert s == 200, out
    new = P.new_key()
    new_sha = AS.cred_sha256(P.pub_of(new))
    s, out = kit.call("POST", "/v1/inbound", {"type": "register", "asker": kit.asker, "cred": "bmV3",
                                              "cred_pub": P.pub_of(new)}, router=kit.gate)
    assert s == 200, out
    for op, extra in (("asker.pending", {}), ("asker.nonce", {"nonce": P.b64u(os.urandom(8)), "ts": kit.clock()})):
        s, out = kit.call("POST", f"/v1/askers/{kit.asker}/nonce", kit.signed([
            (("askers", op, kit.asker, {"asker": kit.asker, "cred_sha256": new_sha, **extra}))]))
        assert s == 200, out
    for sha in (old_sha, stray):                                     # the old devices cannot be brought back
        s, out = kit.call("POST", f"/v1/askers/{kit.asker}/nonce", kit.signed([
            ("askers", "asker.pending", kit.asker, {"asker": kit.asker, "cred_sha256": sha})]))
    v = kit.desk.view()
    assert v.device_state(kit.asker, old_sha) == v.device_state(kit.asker, stray) == "revoked"
    assert v.device_state(kit.asker, new_sha) == "nonce_sent"
    _, s, out = kit.ask()
    assert s == 403, out                                             # an ask from the old device
    kit.cred, kit.cred_pub, kit.cred_id = new, P.pub_of(new), "bmV3"
    _, s, out = kit.ask()
    assert s == 200, out
    kit.cred, kit.cred_id = old_key, "Y3JlZA"
    _, s, out = kit.ask()
    assert s == 403, out                                             # and still not from the old one


# -- what a reader without the opening sees of a chain: the committed form (PROTOCOL.md §4)

def _times(x, path="") -> list:
    """Every field of x that is, or is named as, a time: a key like ts/at/..._at, or an integer in epoch ms."""
    out = []
    if isinstance(x, dict):
        for k, v in x.items():
            if k in ("ts", "at", "ctr", "nonce", "id") or str(k).endswith("_at") or str(k).endswith("_ms"):
                out.append(f"{path}.{k}")
            out += _times(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            out += _times(v, f"{path}[{i}]")
    elif isinstance(x, int) and not isinstance(x, bool) and 10 ** 11 <= abs(x) < 10 ** 14:
        out.append(path)
    return out


def _approver_records(kit):
    """An approvers chain with an added and a revoked device, as the owner's apps write it."""
    import proto as P
    mac = P.new_key()
    kit.owner.commit("approvers", "approver.add", P.key_id(P.pub_of(mac)),
                     {"key": P.key_id(P.pub_of(mac)), "pub": P.pub_of(mac), "kind": "hardware"})
    kit.owner.commit("approvers", "approver.revoke", P.key_id(P.pub_of(mac)), {"key": P.key_id(P.pub_of(mac))})


def test_a_chains_head_hashes_the_record_without_when_or_how_often(kit):
    """Every chain's head is sha256 of the committed record: C stands for the envelope, so the time, the counter,
    the nonce and the id never reach a reader that holds no opening (the asker page), and C opens to the envelope."""
    import os

    import chains as CH
    import proto as P
    kit.setup_person()
    _approver_records(kit)
    st = CH.verify(kit.dir)
    seen = 0
    for chain in P.CHAINS:
        prev = st.fingerprint
        for rec in st.records[chain]:
            with open(CH.record_path(kit.dir, chain, rec.seq), "rb") as f:
                r = P.dcbor_decode(f.read())
            c = CH.committed(r)
            assert set(c) == {"v", "chain", "seq", "prev", "C", "key", "op", "heads_approvers", "leaf", "index",
                              "path", "sig"}
            assert c["C"] == P.commitment(r["env"]).hex() and c["prev"] == prev
            assert rec.hash == P.hx(P.dcbor(c)) != P.hx(P.dcbor(r))
            prev = rec.hash
            seen += 1
            if chain == "approvers":                                  # what the page is served
                assert _times(c) == [], _times(c)
        assert st.heads[chain] == prev
    assert seen >= 8 and len(st.records["approvers"]) == 2
    assert os.path.exists(CH.record_path(kit.dir, "approvers", 2))


def test_two_records_differing_only_in_when_they_were_signed_differ_in_c_alone(kit):
    """The commitment, not the record, carries the time: a later signature of the same change changes C (salted)
    and nothing else a reader without the opening sees."""
    import chains as CH
    import proto as P
    kit.setup_person()
    _approver_records(kit)
    st = CH.verify(kit.dir)
    rec = st.records["approvers"][0]
    r = {"v": 1, "chain": "approvers", "seq": rec.seq, "prev": rec.prev, "env": rec.env, "leaf": rec.leaf,
         "index": rec.index, "path": rec.path, "sig": rec.sig}
    later = dict(r, env=dict(rec.env, ts=rec.env["ts"] + 3600_000, ctr=rec.env["ctr"] + 7))
    a, b = CH.committed(r), CH.committed(later)
    assert {k for k in a if a[k] != b[k]} == {"C"}
    assert CH.record_hash(r) != CH.record_hash(later)
    # two changes of one chain under one signature: the second follows the first's committed head
    k1, k2 = P.new_key(), P.new_key()
    leaves = [kit.owner.change("approvers", "approver.add", P.key_id(P.pub_of(k)),
                               {"key": P.key_id(P.pub_of(k)), "pub": P.pub_of(k), "kind": "hardware"}) for k in (k1, k2)]
    one, two = CH.append(kit.dir, kit.owner.sign("approver.add", leaves))
    assert two.prev == one.hash == CH.verify(kit.dir).records["approvers"][-2].hash


def test_the_fingerprint_is_over_the_committed_genesis(kit):
    """The genesis commits its time like every record: the fingerprint (every chain's first head, what the apps
    show and an invite link and the page pin) is sha256 of the genesis with ts and salt replaced by C."""
    import os

    import chains as CH
    import genesis as GN
    import proto as P
    with open(os.path.join(kit.dir, "anchor", "genesis.cbor"), "rb") as f:
        raw = f.read()
    g = P.dcbor_decode(raw)
    c = P.genesis_committed(g)
    assert set(c) == set(g) - {"ts", "salt"} | {"C"} and _times(c) == [], _times(c)
    assert c["C"] == P.hx(P.dcbor({"salt": g["salt"], "ts": g["ts"]}))
    fp = P.hx(P.dcbor(c))
    assert P.fingerprint(raw) == fp != P.hx(raw)
    st = CH.verify(kit.dir)
    assert st.fingerprint == fp and all(st.heads[ch] == fp for ch in P.CHAINS if not st.records[ch])
    assert GN._done(kit.dir)["fingerprint"] == fp
    later = P.genesis_committed(dict(g, ts=g["ts"] + 1))                 # the time moves C and nothing else
    assert {k for k in c if c[k] != later[k]} == {"C"}


def test_one_shared_vector_gives_the_fingerprint_every_reader_shows_or_pins():
    """frontdesk/vectors/chain.json: the apps' displayed fingerprint, an invite link's f= and the asker page's pin all
    come from its genesis, and this code gives the same committed bytes, fingerprint and short form."""
    import os

    import proto as P
    with open(os.path.join(os.path.dirname(P.__file__), "vectors", "chain.json"), encoding="utf-8") as f:
        v = json.load(f)
    raw = bytes.fromhex(v["genesis_hex"])
    assert P.dcbor(P.genesis_committed(P.dcbor_decode(raw))).hex() == v["genesis_committed_hex"]
    assert P.fingerprint(raw) == P.hx(bytes.fromhex(v["genesis_committed_hex"])) == v["fingerprint"]
    assert P.short_fingerprint(v["fingerprint"]) == v["short_fingerprint"]
    assert v["fingerprint"] != P.hx(raw)
    assert v["records"][0]["committed_hex"] and P.dcbor_decode(bytes.fromhex(v["records"][0]["committed_hex"]))[
        "prev"] == v["fingerprint"]


def _reinvite(kit):
    import os

    import proto as P
    s, out = kit.call("POST", "/v1/askers/invites", kit.signed([
        ("askers", "asker.invite", kit.asker, {"asker": kit.asker, "person": kit.person,
                                                "token_sha256": P.hx(os.urandom(16)), "expires_at": NOW + 7 * 86400_000,
                                                "fingerprint": kit.owner.state().fingerprint})]))
    assert s == 200, out


def _invite(kit, asker, person=None, envelope_of=None):
    import os

    import proto as P
    leaf = ("askers", "asker.invite", asker, {"asker": asker, "person": person or kit.person,
                                               "token_sha256": P.hx(os.urandom(16)), "expires_at": NOW + 7 * 86400_000,
                                               "fingerprint": kit.owner.state().fingerprint})
    return kit.call("POST", "/v1/askers/invites", kit.signed([leaf, *(envelope_of or [])]))


def test_a_person_has_one_live_link_asker(kit):
    """circles design §9.1: a new asker id for a person whose link asker is live is refused (422 person_has_asker,
    with the server's words) and nothing is applied; the same id re-invites; once the first is revoked as a whole a
    new id goes; a peer asker for the same person is another channel and is not counted."""
    import core_routes as RT
    kit.setup_person()
    second = "as_" + "B" * 8
    s, out = _invite(kit, second)
    assert (s, out["code"], out["error"]) == (422, "person_has_asker",
                                              RT.words("en")["invite.refused.person_has_asker"]), out
    assert second not in kit.desk.view().askers
    # two new ids for one person in one envelope: refused too
    third = "as_" + "C" * 8
    s, out = _invite(kit, second, person="pe_" + "Z" * 8, envelope_of=[
        ("askers", "asker.invite", third, {"asker": third, "person": "pe_" + "Z" * 8, "token_sha256": "ab" * 32,
                                           "expires_at": NOW + 86400_000, "fingerprint": kit.owner.state().fingerprint})])
    assert (s, out["code"]) == (422, "person_has_asker"), out
    _reinvite(kit)                                                     # the same id: a re-invite
    s, out = _invite(kit, kit.asker)
    assert s == 200, out
    # a peer asker for the same person is not counted, either way round
    kit.owner.commit("askers", "asker.peer", "as_" + "P" * 8, {"person": kit.person, "root": "ab" * 32})
    s, out = _invite(kit, kit.asker)
    assert s == 200, out
    # revoked as a whole: a new id may be invited
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})]))
    assert s == 200, out
    s, out = _invite(kit, second)
    assert s == 200, out
    assert kit.desk.view().askers[second].person == kit.person


def test_a_suspension_lasts_until_lifted_and_a_reinvite_does_not_lift_it(kit):
    """The askers fold every reader shares (fd-release's askers-fold vectors): asker.suspend without `on` is
    malformed and changes nothing; a re-invite keeps a suspension; only `on: false` lifts it."""
    kit.setup_person()

    def suspended():
        return kit.desk.view().askers[kit.asker].suspended
    kit.owner.commit("askers", "asker.suspend", kit.asker, {"asker": kit.asker})
    assert suspended() is False                                       # malformed: no `on`
    kit.owner.commit("askers", "asker.suspend", kit.asker, {"asker": kit.asker, "on": True})
    assert suspended() is True
    kit.owner.commit("askers", "asker.suspend", kit.asker, {"asker": kit.asker})
    assert suspended() is True                                        # still malformed, still no change
    _reinvite(kit)
    assert suspended() is True
    kit.owner.commit("askers", "asker.suspend", kit.asker, {"asker": kit.asker, "on": False})
    assert suspended() is False


ASKERS_FOLD_SHA256 = "0c2a2339363235bb326cd30d54b23685b06d85297fa2e4c24467d8aaffb5ce85"


def test_the_askers_fold_is_the_shared_vector(tmp_path):
    """frontdesk/vectors/askers-fold.json, the same file the senders and desk-gate replay: desk-core's own fold
    (core_fold) gives each asker's person, revoked, suspended and device states, and the one invite token that opens
    its link, the vector names after every step."""
    import hashlib
    import os
    import chains as CH
    import core_fold as F
    import proto as P
    with open(os.path.join(os.path.dirname(__file__), "..", "frontdesk", "vectors", "askers-fold.json"), "rb") as f:
        raw = f.read()
    assert hashlib.sha256(raw).hexdigest() == ASKERS_FOLD_SHA256          # vendored byte for byte, never edited here
    vec = json.loads(raw)
    d = str(tmp_path)
    log_dirs(d)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(vec["genesis_hex"]))
    assert len(vec["steps"]) >= 30
    for step in vec["steps"]:
        rec = P.dcbor_decode(bytes.fromhex(step["record_hex"]))
        assert rec["chain"] == "askers"
        CH.write_atomic(CH.record_path(d, rec["chain"], rec["seq"]), bytes.fromhex(step["record_hex"]))
        got = F.fold(CH.verify(d)).askers
        assert {a: {"person": v.person, "revoked": v.revoked, "suspended": v.suspended, "creds": v.creds,
                    "token_sha256": v.token_sha256 if v.channel != "peer" and v.token_sha256 else None}
                for a, v in got.items()} == step["askers"], step["what"]


BAD_CREDS = ("", "x", "D1" * 32, "d1" * 31 + "d", "d1" * 32 + "\n", " " + "d1" * 32, "g" * 64, 7, None,
             ["d1" * 32], b"d1" * 32)


def test_a_cred_that_is_not_64_lowercase_hex_names_no_device():
    """PROTOCOL.md §4, proto.cred_ok: a `cred_sha256` that is not exactly 64 lowercase hex names no device. In
    desk-core's fold (core_fold) and the senders' (sender._fold_asker) alike, an asker.pending, asker.nonce or
    asker.confirm carrying one changes nothing, and an asker.revoke carrying one revokes the whole asker."""
    from types import SimpleNamespace

    import core_fold as F
    import proto as P
    import sender as SD
    assert P.cred_ok("d1" * 32) and P.cred_ok("0123456789abcdef" * 4)
    assert not any(P.cred_ok(c) for c in BAD_CREDS)
    aid, good = "as_" + "M" * 8, "d1" * 32

    def rec(op, body):
        return SimpleNamespace(op=op, body={"asker": aid, **body}, leaf={"op": op, "obj": aid}, in_batch=False, seq=1)
    invite = rec("asker.invite", {"person": "pe_" + "M" * 8, "token_sha256": "ab" * 16})
    pending = rec("asker.pending", {"cred_sha256": good})

    def core(recs):
        v = F.View()
        for r in recs:
            F._askers(v, r)
        a = v.askers[aid]
        return {"revoked": a.revoked, "creds": dict(a.creds)}

    def senders(recs):
        askers, named = {}, {}
        for r in recs:
            SD._fold_asker(askers, named, r)
        return {"revoked": askers[aid]["revoked"], "creds": dict(askers[aid]["creds"])}
    for fold in (core, senders):
        base = [invite, pending]
        before = fold(base)
        assert before == {"revoked": False, "creds": {good: "pending"}}
        for bad in BAD_CREDS:
            for op in ("asker.pending", "asker.nonce", "asker.confirm"):
                assert fold([*base, rec(op, {"cred_sha256": bad})]) == before, (fold.__name__, op, bad)
            body = {} if bad is None else {"cred_sha256": bad}
            assert fold([*base, rec("asker.revoke", body)]) == {"revoked": True, "creds": {good: "revoked"}}, \
                (fold.__name__, bad)
        # the well-formed cred still names its device: one device revoked, the asker kept
        assert fold([*base, rec("asker.revoke", {"cred_sha256": good})]) == {"revoked": False,
                                                                            "creds": {good: "revoked"}}
    # the same malformed cred named under two askers names no device under either: nothing is cut off (a
    # well-formed one would be revoked under both)
    other = "as_" + "N" * 8

    def rec2(op, asker, body):
        return SimpleNamespace(op=op, body={"asker": asker, **body}, leaf={"op": op, "obj": asker}, in_batch=False,
                               seq=1)
    for bad in BAD_CREDS:
        recs = [invite, rec2("asker.invite", other, {"person": "pe_" + "N" * 8, "token_sha256": "ac" * 16}),
                *(rec2(op, a, {"cred_sha256": bad}) for a in (aid, other)
                  for op in ("asker.pending", "asker.nonce", "asker.confirm"))]
        v = F.View()
        for r in recs:
            F._askers(v, r)
        askers, named = {}, {}
        for r in recs:
            SD._fold_asker(askers, named, r)
        assert {a: x.creds for a, x in v.askers.items()} == {aid: {}, other: {}}, bad
        assert {a: x["creds"] for a, x in askers.items()} == {aid: {}, other: {}}, bad


def test_a_device_named_under_a_second_asker_is_cut_off_for_both(kit):
    """H1: a confirmed device's key registered again through another asker's link is revoked under both askers, so
    desk-core takes no ask signed with it, through either asker; the askers' other state is untouched."""
    import assertion as AS
    kit.setup_person()
    a, s, out = kit.ask()
    assert s == 200, out
    other = "as_" + "Q" * 8
    kit.owner.commit("askers", "asker.invite", other, {"asker": other, "person": kit.person,
                                                     "token_sha256": "ab" * 16, "expires_at": NOW + 86400_000,
                                                     "fingerprint": kit.owner.state().fingerprint})
    sha = AS.cred_sha256(kit.cred_pub)
    kit.owner.commit("askers", "asker.pending", other, {"asker": other, "cred_sha256": sha})
    v = kit.desk.view()
    assert v.askers[kit.asker].creds[sha] == v.askers[other].creds[sha] == "revoked"
    assert not v.askers[kit.asker].revoked and not v.askers[other].revoked
    a, s, out = kit.ask(text="Free on the 22nd?")
    assert (s, out.get("code")) == (403, "unknown_cred"), out


def test_every_askers_record_in_the_vectors_has_the_obj_desk_core_writes():
    """One obj form: core_ops.OPS derives an askers record's obj (the bare asker id; a peer asker's is its id), and
    every askers record the vectors are made of (release_vectors, which make_release_vectors --check keeps equal to
    the files) passes core_ops.obj_ok, the rule desk-core writes and refuses by. The only exceptions are
    askers-fold.json's invites that are malformed on purpose, which change nothing."""
    import core_ops as OPS
    import proto as P
    import release_vectors as RV
    before, odd = {}, []
    for step in RV.askers_fold_vectors()["steps"]:
        rec = P.dcbor_decode(bytes.fromhex(step["record_hex"]))
        if not OPS.obj_ok(rec["leaf"]):
            assert rec["leaf"]["op"] == "asker.invite" and step["askers"] == before, step["what"]
            odd.append(step["what"])
        before = step["askers"]
    assert len(odd) == 2                                        # the two malformed invites, and nothing else
    recs = [P.dcbor_decode(bytes.fromhex(h)) for h in RV.sender_vectors()["records_hex"]]
    recs = [r for r in recs if isinstance(r, dict) and r.get("chain") == "askers"]
    assert recs and all(OPS.obj_ok(r["leaf"]) for r in recs), [r["leaf"]["obj"] for r in recs]


def test_after_a_reset_no_device_of_the_old_genesis_counts(kit):
    """§9.1: after --reset-approvers the chains start again from a new genesis; a device confirmed under the old
    one is not named by the new chain, so its asks are refused until it is invited and registered again, and then
    it is only pending (unconfirmed) until the owner confirms it anew."""
    import os

    import assertion as AS
    import core_routes as RT
    import frontdesk_core_kit as K
    from core_desk import Desk
    from frontdesk_kit import Owner
    kit.setup_person()
    old_sha = AS.cred_sha256(kit.cred_pub)
    assert kit.desk.view().device_state(kit.asker, old_sha) == "confirmed"
    for sub in ("anchor", "log"):                                       # what genesis.login(reset=True) does
        os.rename(os.path.join(kit.dir, sub), os.path.join(kit.dir, f"{sub}-before-reset"))
    kit.owner = Owner(kit.dir, components=K.COMPONENTS, now_ms=NOW - 3600_000)
    kit.owner.clock = kit.clock
    for c in ("desk-core", "day-signer", "desk-export"):
        K._write_key(kit.dir, c, kit.owner.comp_keys[c])
    kit.desk = Desk(kit.dir, host=K.HOST, llm=kit.llm, clock=kit.clock)  # circles.db and its creds stay
    kit.router, kit.gate = RT.owner_router(kit.desk), RT.gate_router(kit.desk)
    assert kit.desk.view().askers == {}
    _, s, out = kit.ask()
    assert s == 403, out                                                # the old genesis's device counts for nothing
    _reinvite(kit)
    kit.owner.commit("askers", "asker.pending", kit.asker, {"asker": kit.asker, "cred_sha256": old_sha})
    assert kit.desk.view().device_state(kit.asker, old_sha) == "pending"   # registered again: unconfirmed
    a, s, out = kit.ask()
    assert s == 200, out
    kit.desk.process_pending()
    assert "unconfirmed_device" in [x["code"] for x in kit.card(a)[0]["risk"]]


def _suspend(kit, on):
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("askers", "asker.suspend", kit.asker, {"asker": kit.asker, "on": on})]))
    assert s == 200, out


def test_every_ready_reason_has_one_digest_group():
    """The guard: every reason _ready_reason can return (read from its code, not listed by hand) is in the shared
    table, in one of its four groups, and the table names nothing else."""
    import ast
    import inspect
    import os
    import textwrap

    from core_desk import Desk
    with open(os.path.join(os.path.dirname(D.__file__), "vectors", "digest_groups.json"), encoding="utf-8") as f:
        vec = json.load(f)
    assert vec["groups"] == ["ready", "held", "needs_answer", "review"] and vec == D.DIGEST_GROUPS
    fn = ast.parse(textwrap.dedent(inspect.getsource(Desk._ready_reason)))
    returned = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare) and isinstance(node.test.ops[0], ast.In) \
                and any(isinstance(x, ast.Return) and not isinstance(x.value, ast.Constant) for x in node.body):
            returned |= {e.value for e in node.test.comparators[0].elts}          # `if held in (...): return held`
        if isinstance(node, ast.Return):
            if isinstance(node.value, ast.Constant):
                returned.add(node.value.value)
            else:
                assert any(isinstance(n, ast.If) and node in n.body and isinstance(n.test, ast.Compare)
                           for n in ast.walk(fn)), ast.unparse(node)              # no other computed reason
    assert returned and returned == set(vec["reasons"]), returned ^ set(vec["reasons"])
    assert set(vec["reasons"].values()) <= set(vec["groups"])
    assert {r for r, g in vec["reasons"].items() if g == "ready"} == {"ready"}


def test_the_card_and_digest_words_read_as_agreed():
    """The words the apps vendor for a suspended card, its More item, the fell-back group and the review line."""
    import os
    root = os.path.dirname(D.__file__)
    with open(os.path.join(root, "core_words.json"), encoding="utf-8") as f:
        core = json.load(f)
    with open(os.path.join(root, "vectors", "words.json"), encoding="utf-8") as f:
        apps = json.load(f)["langs"]
    assert [apps[lang][k] for lang in ("en", "ru") for k in ("ready.suspended", "reason.suspended")] == [
        "Held: suspended", "Answers wait until you lift the suspension.",
        "Задержано: доступ приостановлен", "Ответы ждут, пока вы не снимете приостановку."]
    assert "{person}" not in "".join(apps[lang][k] for lang in ("en", "ru") for k in ("ready.suspended",
                                                                                      "reason.suspended"))
    assert (core["en"]["liftSuspension"], core["ru"]["liftSuspension"]) == ("Lift suspension", "Снять приостановку")
    # the questions screen's title as the apps' tab names it, and the pause in plain words, not "release"
    assert [core[lang][k] for lang in ("en", "ru") for k in ("title.asks", "stopAll", "liftStop",
                                                             "peer.refused.stopped")] == [
        "Questions", "Pause all answers", "Resume answers", "all answers are paused",
        "Вопросы", "Приостановить все ответы", "Возобновить ответы", "все ответы приостановлены"]
    assert {k: v for k, v in core["en"].items() if k.startswith(("summary.fell_back#", "lines.review#"))} == {
        "summary.fell_back#one": "{n} question came back to you instead:",
        "summary.fell_back#other": "{n} questions came back to you instead:",
        "lines.review#one": "{n} to review", "lines.review#other": "{n} to review"}
    assert {k: v for k, v in core["ru"].items() if k.startswith(("summary.fell_back#", "lines.review#"))} == {
        "summary.fell_back#one": "{n} вопрос вернулся к вам:", "summary.fell_back#few": "{n} вопроса вернулись к вам:",
        "summary.fell_back#many": "{n} вопросов вернулись к вам:",
        "summary.fell_back#other": "{n} вопроса вернулись к вам:",
        **{f"lines.review#{f}": "Проверить: {n}" for f in ("one", "few", "many", "other")}}
    assert {k: v for k, v in core["en"].items() if k.startswith("summary.line#")} == {
        "summary.line#one": "{n} answer went automatically", "summary.line#other": "{n} answers went automatically"}
    assert {k: v for k, v in core["ru"].items() if k.startswith("summary.line#")} == {
        "summary.line#one": "Автоматически ушёл {n} ответ", "summary.line#few": "Автоматически ушло {n} ответа",
        "summary.line#many": "Автоматически ушло {n} ответов", "summary.line#other": "Автоматически ушло {n} ответа"}
    assert [apps[lang][k] for lang in ("en", "ru") for k in ("widen.intent", "widen.contour", "widen.once")] == [
        "Share more: {intent} as “{precision}” instead of “{was}”", "Share more: also things from “{contour}”",
        "Only this once: {intent} as “{precision}”",
        "Делиться подробнее: {intent} — «{precision}» вместо «{was}»", "Делиться подробнее: ещё и из «{contour}»",
        "Только в этот раз: {intent} — «{precision}»"]
    assert [apps[lang]["ready.first_ask"] for lang in ("en", "ru")] == [
        "First question: check it before it goes", "Первый вопрос: проверьте перед отправкой"]
    # a fell-back line's reason says why: the senders sign an automatic answer only for days after his today
    # (sender.py, manifest["from"] < date), so one about today always comes back to him
    assert [apps[lang]["reason.today"] for lang in ("en", "ru")] == [
        "It's about today: automatic answers only cover the days after today.",
        "Это про сегодня: автоматические ответы бывают только про дни после сегодняшнего."]
    # the 422 `clock` refusal: {minutes} is rounded, at least 1; "мин." needs no plural forms
    assert [apps[lang][k] for lang in ("en", "ru") for k in ("clock.ahead", "clock.behind")] == [
        "This device's clock is {minutes} min ahead of the server's. Set the time automatically, then sign again.",
        "This device's clock is {minutes} min behind the server's. Set the time automatically, then sign again.",
        "Часы этого устройства спешат на {minutes} мин. Включите автоматическое время и подпишите ещё раз.",
        "Часы этого устройства отстают на {minutes} мин. Включите автоматическое время и подпишите ещё раз."]
    assert [core[lang][k] for lang in ("en", "ru") for k in ("line.device.copied", "asker.other_signed_in",
                                                             "asker.sign_out", "asker.heading_invite",
                                                             "asker.heading_signin", "asker.reinvite")] == [
        "Sign-in refused: this passkey may have been copied",
        "This browser already holds another invite", "Sign out",
        "You're invited to ask questions", "Welcome back", "Re-invite",
        "Вход отклонён: возможно, этот ключ доступа скопирован",
        "В этом браузере уже открыто другое приглашение", "Выйти",
        "Вас пригласили задавать вопросы", "С возвращением", "Пригласить заново"]
    # the asker page's question heading and the line under it; the ru heading puts the name after «Кому:», where a
    # name that is not declined reads right
    assert [core[lang][k] for lang in ("en", "ru") for k in ("asker.intro", "asker.intro_note")] == [
        "Ask {owner}", "Answers use only what {owner} chose to share with you.",
        "Кому: {owner}", "В ответах только то, чем {owner} разрешает с вами делиться."]
    # the dead-link and unreachable-desk headings and the line under each; neither names anyone (§9.1: the page has
    # only the name written in the link there, which anyone could forge)
    assert [core[lang][k] for lang in ("en", "ru") for k in ("asker.link_dead", "asker.link_dead_note", "asker.down",
                                                             "asker.down_note")] == [
        "This link doesn't work any more", "It was already used, or a newer link replaced it.",
        "Can't connect right now", "Nothing you typed is lost.",
        "Эта ссылка больше не работает", "Ею уже воспользовались, или её заменила новая.",
        "Сейчас не удаётся подключиться", "Всё, что вы ввели, на месте."]
    # a heading ends without a full stop
    for lang in ("en", "ru"):
        for k in ("asker.intro", "asker.link_dead", "asker.down",
                  *(k for k in core[lang] if k.startswith("asker.heading") and not k.endswith("_note"))):
            assert not core[lang][k].rstrip().endswith("."), f"{lang} {k}: a heading ends without a full stop"
    # confirming a phone by its number (the owner's "Confirm it's {person}"): the owner sends the number, calls or
    # meets the person, asks which number they see and taps it. Never by message: anyone with the link could send it.
    # The asker page says so, and says number where the owner's app does, never code
    assert [core[lang][k] for lang in ("en", "ru") for k in ("asker.step_code", "asker.step_code_note",
                                                             "asker.check_code_next", "asker.confirm_code",
                                                             "asker.confirm_code_note")] == [
        "Say a 6-digit number",
        "The person who invited you will call or meet you and ask for it. It shows it's really you.",
        "Tell {owner} the number", "{owner} will call or meet you and ask for this number",
        "Say it then. Don't send it in a message: anyone with your link could send one.",
        "Назовите число из 6 цифр",
        "Пригласивший позвонит или встретится с вами и спросит его. Так видно, что это действительно вы.",
        "Назовите число", "{owner} позвонит или встретится с вами и спросит это число",
        "Тогда и назовите его. Не отправляйте его сообщением: прислать число может любой, у кого есть ваша ссылка."]
    for lang, word in (("en", r"\bcodes?\b"), ("ru", r"\bкод")):
        assert not {k: v for k, v in core[lang].items() if k.startswith("asker.") and re.search(word, v, re.I)}, lang
    # the signing sheet's line for sending a phone its number, and the device row after it; the sheet shows the
    # person beside it, so neither names them
    assert [core[lang][k] for lang in ("en", "ru") for k in ("sendNumber", "line.device.nonce_sent")] == [
        "Send a number to their phone", "Number sent to their phone",
        "Отправить число на их телефон", "Число отправлено на их телефон"]
    # the approving devices' rows (GET /v1/approvers `state`); {date} is the app's, from provisional_until and the
    # pending revocation's effective_at
    assert [core[lang][k] for lang in ("en", "ru") for k in ("line.approver.provisional",
                                                             "line.approver.suspended")] == [
        "Added with the recovery code: can't remove other devices until {date}",
        "Suspended until {date}: a recovery is removing it",
        "Добавлено по коду восстановления: до {date} не может удалять другие устройства",
        "Приостановлено до {date}: его удаляют по коду восстановления"]


# the circle editor's words (a circle, a person), agreed with the apps; {circles} is the app's list of
# circle names, {n} a count
CIRCLE_EDITOR = ("circle.alsoIn", "circle.blocked.hint", "circle.blocks", "circle.count#", "circle.empty",
                 "person.", "members.edit")


def test_the_circle_editor_words_read_as_agreed():
    """Under the rules of PROTOCOL.md §4: only the signed Blocked marker blocks (or an old-form circle that shares
    nothing, until he saves it again); a circle that shares nothing simply shares nothing; someone in several circles
    gets what each shares, but a circle that blocks wins. So no word says a list that shares nothing blocks."""
    root = os.path.join(os.path.dirname(__file__), "..", "frontdesk")
    with open(os.path.join(root, "core_words.json"), encoding="utf-8") as f:
        core = json.load(f)
    with open(os.path.join(root, "vectors", "words.json"), encoding="utf-8") as f:
        apps = json.load(f)["langs"]
    assert {k: v for k, v in core["en"].items() if k.startswith(CIRCLE_EDITOR)} == {
        "circle.alsoIn": "Also in {circles}: gets what each circle shares",
        "circle.blocked.hint": "On: everyone in this circle gets nothing from any circle, even from their other circles.",
        "circle.blocks": "This circle is marked Blocked: anyone in it gets nothing from any circle, even from their "
                         "other circles. Their questions still come to you.",
        "circle.blocks.line": "Blocked: its people get nothing from any circle",
        "circle.blocks.old": "Saved before Blocked was its own choice, so it blocks until you change it: anyone in it "
                             "gets nothing from any circle, even from their other circles. Keep Blocked on, or switch "
                             "it off so that it blocks no one.",
        "circle.count#one": "{n}\u00a0person", "circle.count#other": "{n}\u00a0people",
        "circle.empty": "Shares nothing yet. Tick what this circle may get.",
        "circle.empty.line": "Shares nothing yet",
        "person.blocked": "Gets nothing from any circle: they are in {circles}, which blocks. Their questions still "
                          "come to you.",
        "person.circles": "Circles",
        "person.noCircle": "In no circle: they get nothing. Their questions wait until you choose a circle.",
        "person.nothingOn": "Nothing from your data. Their questions come to you.",
        "person.together": "What they get from all their circles together",
        "members.edit": "Add or remove people"}
    assert {k: v for k, v in core["ru"].items() if k.startswith(CIRCLE_EDITOR)} == {
        "circle.alsoIn": "Также в {circles}: получает то, чем делится каждый круг",
        "circle.blocked.hint": "Включено: все в этом круге ничего не получают ни от одного круга, даже от других "
                               "своих кругов.",
        "circle.blocks": "Этот круг отмечен как блокирующий: его люди ничего не получают ни от одного круга, даже от "
                         "других своих кругов. Их вопросы всё равно приходят вам.",
        "circle.blocks.line": "Блокирует: его люди ничего не получают ни от одного круга",
        "circle.blocks.old": "Сохранён до того, как «Заблокированные» стали отдельным выбором, поэтому блокирует, пока "
                             "вы это не измените: его люди ничего не получают ни от одного круга, даже от других своих "
                             "кругов. Оставьте переключатель «Заблокированные» включённым или выключите его, чтобы круг "
                             "никого не блокировал.",
        "circle.count#one": "{n}\u00a0человек", "circle.count#few": "{n}\u00a0человека",
        "circle.count#many": "{n}\u00a0человек", "circle.count#other": "{n}\u00a0человека",
        "circle.empty": "Пока ничем не делится. Отметьте, что может получать этот круг.",
        "circle.empty.line": "Пока ничем не делится",
        "person.blocked": "Ничего не получает ни из одного круга: состоит в круге «{circles}», который блокирует. "
                          "Вопросы всё равно приходят вам.",
        "person.circles": "Круги",
        "person.noCircle": "Ни в одном круге: ничего не получает. Вопросы ждут, пока вы не выберете круг.",
        "person.nothingOn": "Ничего из ваших данных. Вопросы приходят вам.",
        "person.together": "Что этот человек получает от всех своих кругов вместе",
        "members.edit": "Добавить или убрать людей"}
    # a Blocked card's line, and every other word about a person a circle blocks: the circle blocks, by its marker
    assert [apps[lang]["ready.blocked"] for lang in ("en", "ru")] == [
        "Blocked: only the polite no goes", "В круге, который блокирует: уходит только вежливый отказ"]
    blocked = {(lang, k): v for lang in ("en", "ru") for words in (core, apps) for k, v in words[lang].items()
               if "blocked" in k or "blocks" in k}
    assert len(blocked) == 38, sorted(blocked)
    for (lang, k), v in blocked.items():
        assert not re.search(r"(?i)shares nothing|\blist\b|списк|ничего не открывает,", v), f"{lang} {k}: {v}"
    # a count stays on the line of its noun (the Android review saw "пришёл 1 / вопрос" split at 360dp)
    for lang in ("en", "ru"):
        for k, v in core[lang].items():
            if k.startswith(("circle.count#", "confirm.line#")):
                assert "{n}\u00a0" in v and "{n} " not in v, f"{lang} {k}: {v}"


# the words the apps showed from their own pending list (suslik-android pending_words.json) until they were here
APPS_ONLY = ("copy", "copied", "recoveryCopied", "recovery.clipboard",    # the Android shell's clipboard
             "widen.confirm")                                             # "Remember for them" is gone (#250)


def test_the_apps_pending_words_read_as_agreed():
    """A sample of every screen they came from, in both languages. A phone is confirmed by its number, said on a call
    or in person, never sent in a message, and gets no answer until then; a circle saved in the old form blocks until
    he changes it; taking someone out of a circle is not removing the person; a count stays with its noun; the Russian
    declines no name and guesses no gender."""
    root = os.path.join(os.path.dirname(__file__), "..", "frontdesk")
    with open(os.path.join(root, "core_words.json"), encoding="utf-8") as f:
        core = json.load(f)
    with open(os.path.join(root, "vectors", "words.json"), encoding="utf-8") as f:
        apps = json.load(f)["langs"]

    def pin(words, *keys):
        return [words[lang][k] for lang in ("en", "ru") for k in keys]
    assert pin(core, "confirm.call", "confirm.call.note", "confirm.done.note", "confirm.foot",
               "confirm.removed.note") == [
        "Call {person} and ask which number they see",
        "Or meet. Not by message: anyone with the link could send you the number.",
        "Questions from this phone can be answered now.",
        "Only one of these numbers is on that phone. If {person} sees none of them, the phone isn't {person}'s.",
        "Nothing it asks reaches you. To let {person} ask again, send them a new invite from their page.",
        "Позвоните и спросите, какое число видит {person}",
        "Или при встрече. Не перепиской: число может прислать любой, у кого есть ссылка.",
        "Теперь на вопросы с этого телефона можно отвечать.",
        "На том телефоне только одно из этих чисел. Если {person} не видит ни одного, телефон чужой.",
        "Его вопросы до вас не дойдут. {person}: чтобы снова можно было спрашивать, отправьте новое приглашение на "
        "странице человека."]
    # the signing sheet's line for someone a circle's change takes out of it, beside "Remove person" (all of them)
    assert pin(core, "members.takeOut", "removePerson") == [
        "Take out of this circle", "Remove person", "Убрать из этого круга", "Удалить человека"]
    # a lifted block: who gets what their circles share again, and who waits in no circle
    assert pin(core, "circle.unblocked", "circle.unblocked.nobody", "circle.unblocked.line#one",
               "circle.unblocked.waits#other", "first.choose.blocked") == [
        "No longer Blocked", "Nobody is in it now",
        "{n}\u00a0person gets what their circles share again: {people}",
        "{n}\u00a0people in no circle get nothing, and their questions wait until you choose a circle: {people}",
        "{circle}: blocks, they would get nothing from any circle",
        "Больше не блокирует", "Сейчас в нём никого нет",
        "{n}\u00a0человек снова получает от своих кругов то, чем они делятся: {people}",
        "{n}\u00a0человека ни в одном круге — ничего не получают, а вопросы ждут, пока вы не выберете круг: {people}",
        "{circle}: блокирует, в нём ничего не получают ни от одного круга"]
    assert {k: v for k, v in core["ru"].items() if k.startswith("ago.d#")} == {
        "ago.d#one": "{n}\u00a0день назад", "ago.d#few": "{n}\u00a0дня назад", "ago.d#many": "{n}\u00a0дней назад",
        "ago.d#other": "{n}\u00a0дня назад"}
    assert pin(core, "ago.now", "ago.min#other", "setup.step#one", "hub.title", "settings.people", "start.title",
               "genesis.updateServer", "pause.ask") == [
        "just now", "{n}\u00a0min ago", "Step\u00a0{n} of {total}", "Circles", "Who can ask you",
        "Let people you trust ask your Suslik", "Update your Suslik server first, then set up circles.",
        "Pause all answers? Nothing goes out to anyone until you tap Resume answers.",
        "только что", "{n}\u00a0мин назад", "Шаг\u00a0{n} из {total}", "Круги", "Кто может вас спрашивать",
        "Пусть люди, которым вы доверяете, спрашивают вашего Суслика",
        "Сначала обновите сервер Суслика, потом настройте круги.",
        "Приостановить все ответы? Никому ничего не уйдёт, пока вы не нажмёте «Возобновить ответы»."]
    # the set-up number checks the server, so its words are the apps' own (beside genesis.compare), never the server's
    assert pin(apps, "setupNumber", "setupNumber.note") == [
        "Set-up number",
        "Your server shows the same number for circles. A different number means someone else set circles up first.",
        "Номер настройки",
        "Ваш сервер показывает для кругов тот же номер. Другой номер значит, что круги первым настроил кто-то другой."]
    for lang in ("en", "ru"):
        assert not {"setupNumber", "setupNumber.note"} & set(core[lang])
        assert not {k.split("#")[0] for k in (*core[lang], *apps[lang])} & set(APPS_ONLY), lang
        for k, v in core[lang].items():
            if k.startswith(("ago.", "circle.unblocked.line#", "circle.unblocked.waits#")) and "#" in k:
                assert "{n}\u00a0" in v and "{n} " not in v, f"{lang} {k}: {v}"
            if k.startswith("setup.step#"):                             # "Step 3 of 5": the noun comes first
                assert "\u00a0{n}" in v and " {n}" not in v, f"{lang} {k}: {v}"
    # the circle's name after в stays as it is, in quotes after круг: «состоит в Работа» can't be declined
    assert "в круге «{circles}»" in core["ru"]["person.blocked"] and "в {circles}" not in core["ru"]["person.blocked"]
    assert pin(core, "confirm.line.none") == [
        "Confirm that the phone that opened {person}'s invite is {person}'s.",
        "{person}: подтвердите, что приглашение открыто с телефона этого человека."]
    # the Questions tab's intro: nothing goes without Send, but a circle set to answer automatically sends by itself
    assert pin(core, "asks.intro") == [
        "Suslik wrote an answer to each question. Nothing goes out until you tap Send, except in circles you set to "
        "answer automatically: there it goes at the time shown unless you answer first.",
        "Суслик написал ответ на каждый вопрос. Ничего не уйдёт, пока вы не нажмёте «Отправить», кроме кругов с "
        "автоответами: там ответ уйдёт в указанное время, если вы не ответите раньше."]
    # nor "их" or a plural verb for one person whose gender it doesn't know
    for k in ("confirm.foot", "confirm.removed.note", "confirm.line.none"):
        assert not re.search(r"(?i)\b(их|могли)\b", core["ru"][k]), f"ru {k}: {core['ru'][k]}"


# -- the first-answer proof an automatic answer carries (`approved`, PROTOCOL.md §10)

def _approved_of(dec):
    return {k: dec[k] for k in ("C", "env", "sender", "sig")}


def _send_owner_words(kit, a, canon):
    """The owner answers ask `a` in his own words."""
    S.tick(kit.desk)
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=canon, extra={"body": {"text": canon}}))
    assert out["results"][0]["state"] == "queued", out


# -- the words commit: an own text the draft check held, a passkey that may have been copied, words without names

def test_a_check_left_waiting_by_the_removed_job_is_answered_when_an_old_build_polls_it(kit):
    """A request draft-check took before its removal and never finished stays "checking": an old build polling GET
    /check gets the `proceed` for that very text, so it signs and sends instead of waiting for ever."""
    import proto as P
    a = ready_ask(kit)
    sha = P.dhash({"text": "Yes, Wednesday works."})
    kit.desk.db.x("INSERT INTO checks(ask, body_sha256, signed, verdict, state, at) VALUES(?,?,?,?,?,?)",
                   a, sha, "{}", None, "checking", 1)
    s, out = kit.call("GET", f"/v1/asks/{a}/check")
    v = out["verdict"]
    assert s == 200 and out["state"] == "done" and v is not None and v["obj"]["body_sha256"] == sha, out
    assert v["obj"]["class"] == "proceed"
    assert P.component_verify(kit.owner.state().components["draft-check"], "draft-check", "verdict", v["obj"], v["sig"])

def _copied(kit, body):
    return kit.call("POST", "/v1/inbound", body, router=kit.gate)


def test_a_passkey_that_may_have_been_copied_is_flagged_until_revoked(kit):
    """fd-gate's report, exactly {type: "cred_count", cred_sha256}: the device row carries copied_at and its line says
    the passkey may have been copied. Another field or a malformed hash is refused; an unknown hash changes nothing;
    a revoke of the device clears the flag."""
    import assertion as AS
    kit.setup_person()
    sha = AS.cred_sha256(kit.cred_pub)

    def device():
        s, out = kit.call("GET", "/v1/askers")
        assert s == 200, out
        return next(d for p in out["people"] for d in p["devices"] if d["cred_sha256"] == sha), out["words"]
    assert device()[0]["copied_at"] is None
    for bad in ({"type": "cred_count", "cred_sha256": sha, "asker": kit.asker}, {"type": "cred_count"},
                {"type": "cred_count", "cred_sha256": sha.upper()}, {"type": "cred_count", "cred_sha256": sha[:-2]},
                {"type": "cred_count", "cred_sha256": 7}):
        s, out = _copied(kit, bad)
        assert (s, out["code"]) == (400, "bad_cred_count"), bad
    assert device()[0]["copied_at"] is None
    s, out = _copied(kit, {"type": "cred_count", "cred_sha256": "ab" * 32})       # unknown: answered, no change
    assert (s, out) == (200, {"ok": True})
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM copied")["n"] == 0
    at = kit.clock()
    s, out = _copied(kit, {"type": "cred_count", "cred_sha256": sha})
    assert (s, out) == (200, {"ok": True})
    d, w = device()
    assert d["copied_at"] == at and d["line"] == w["line.device.copied"] == \
        "Sign-in refused: this passkey may have been copied"
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker, "cred_sha256": sha})]))
    assert s == 200, out
    d, w = device()
    assert d["copied_at"] is None and d["state"] == "revoked"


def test_a_reinvite_clears_the_copied_flag(kit):
    import assertion as AS
    kit.setup_person()
    sha = AS.cred_sha256(kit.cred_pub)
    assert _copied(kit, {"type": "cred_count", "cred_sha256": sha})[0] == 200
    assert kit.desk.db.one("SELECT 1 FROM copied WHERE cred_sha=?", sha)
    _reinvite(kit)
    assert kit.desk.db.one("SELECT 1 FROM copied WHERE cred_sha=?", sha) is None


# lines shown under a card title that already names the person: never the name again
NAMELESS = ("ready.", "reason.", "widen.intent", "widen.contour", "widen.once")


def test_lines_under_a_card_title_do_not_repeat_the_name():
    import os
    root = os.path.join(os.path.dirname(__file__), "..", "frontdesk")
    with open(os.path.join(root, "vectors", "words.json"), encoding="utf-8") as f:
        app = json.load(f)["langs"]
    with open(os.path.join(root, "core_words.json"), encoding="utf-8") as f:
        core = json.load(f)
    seen = 0
    for words in (app, core):
        for lang, w in words.items():
            for k, v in w.items():
                if k.startswith(NAMELESS):
                    seen += 1
                    assert "{person}" not in v, f"{lang} {k}: {v}"
    assert seen > 60


# -- two changes of one object in one envelope: each names the version the one before it makes

def _new_device(kit) -> str:
    import assertion as AS
    import proto as P
    pub = P.pub_of(P.new_key())
    s, out = kit.call("POST", "/v1/inbound", {"type": "register", "asker": kit.asker, "cred": "bmV3", "cred_pub": pub},
                      router=kit.gate)
    assert s == 200, out
    return AS.cred_sha256(pub)


def _pending_and_nonce(kit, sha, versions=(0, 1), ops=("asker.pending", "asker.nonce"), **kw):
    """What both apps sign to confirm a device: asker.pending and asker.nonce in one envelope, each at the asker's
    version plus `versions`."""
    import proto as P
    n = kit.owner.state().versions.get(("askers", kit.asker), 0)
    body = {"asker": kit.asker, "cred_sha256": sha}
    nonce = {**body, "nonce": P.b64u(os.urandom(8)), "ts": kit.clock() - 10}
    leaves = [kit.owner.change("askers", op, kit.asker, nonce if op == "asker.nonce" else body, base_version=n + d)
              for op, d in zip(ops, versions)]
    return kit.owner.sign(ops[0], leaves, ts=kit.clock(), **kw)


def _files(kit) -> list:
    return sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))


def _relayed(kit) -> list:
    return [json.loads(r["item"]) for r in kit.desk.db.q("SELECT item FROM outbound ORDER BY cursor")
            if json.loads(r["item"])["type"] in ("nonce", "narrow")]


def test_a_device_is_confirmed_from_pending_and_nonce_in_one_envelope(kit):
    """Both leaves are appended, in order; desk-gate is sent the nonce's leaf alone, the only one it relays; and the
    same envelope again, its 200 lost on the way, is refused whole and writes nothing."""
    kit.setup_person()
    sha = _new_device(kit)
    signed, before = _pending_and_nonce(kit, sha), len(_relayed(kit))
    s, out = kit.call("POST", f"/v1/askers/{kit.asker}/nonce", json.loads(json.dumps(signed)))
    assert s == 200 and [r["chain"] for r in out["applied"]["records"]] == ["askers", "askers"], out
    assert [r.op for r in kit.desk.state().records["askers"][-2:]] == ["asker.pending", "asker.nonce"]
    assert kit.desk.view().device_state(kit.asker, sha) == "nonce_sent"
    (item,) = _relayed(kit)[before:]
    assert item == {"type": "nonce", "signed": {**{k: signed[k] for k in ("env", "sig")}, "leaves": signed["leaves"][1:]}}
    files = _files(kit)
    s, out = kit.call("POST", f"/v1/askers/{kit.asker}/nonce", signed)
    assert (s, out["code"]) == (409, "stale") and _files(kit) == files and len(_relayed(kit)) == before + 1
    s, out = kit.call("POST", f"/v1/askers/{kit.asker}/confirm", kit.signed([
        ("askers", "asker.confirm", kit.asker, {"asker": kit.asker, "cred_sha256": sha})]))
    assert s == 200 and kit.desk.view().device_state(kit.asker, sha) == "confirmed", out


@pytest.mark.parametrize("versions, reverse", [((-1, 0), False), ((0, 2), False), ((0, 0), False), ((1, 1), False),
                                               ((0, 1), True), ((1, 0), False)],
                         ids=["stale_first", "gap", "same_twice", "first_ahead", "wrong_order", "versions_swapped"])
def test_an_envelope_with_one_wrong_version_is_refused_whole(kit, versions, reverse):
    kit.setup_person()
    signed = _pending_and_nonce(kit, _new_device(kit), versions)
    if reverse:
        signed = {**signed, "leaves": signed["leaves"][::-1]}
    files, sent = _files(kit), len(_relayed(kit))
    s, out = kit.call("POST", f"/v1/askers/{kit.asker}/nonce", signed)
    assert (s, out["code"]) == (409, "stale"), out
    n = kit.owner.state().versions[("askers", kit.asker)]
    assert out["versions"] == {f"askers:{kit.asker}": n}                 # what the chain holds, to sign again at
    assert _files(kit) == files and len(_relayed(kit)) == sent


def test_every_standing_stop_is_lifted_in_one_envelope_and_desk_gate_hears_only_what_it_takes(kit):
    """Two lift.stop leaves of one object go in together. Beside another change, a stop.all still reaches desk-gate,
    alone: it refuses an envelope that shows it a leaf it does not take."""
    kit.setup_person()
    n = kit.owner.state().versions.get(("release", "stop"), 0)
    tone = kit.owner.change("changes", "settings.set", "settings:tone", {"key": "tone", "value": "warm"})
    stops = [kit.owner.change("release", "stop.all", "stop", {"on": True}, base_version=n + d) for d in (0, 1)]
    signed = kit.owner.sign("settings.set", [tone, *stops], ts=kit.clock())
    s, out = kit.call("POST", "/v1/circles/changes", signed)
    assert s == 200, out
    assert _relayed(kit)[-1]["signed"]["leaves"] == signed["leaves"][1:]
    standing = [h for h, on in kit.desk.view().stops.items() if on]
    assert len(standing) == 2
    sent = len(_relayed(kit))
    lifts = [kit.owner.change("release", "lift.stop", "stop", {"stop": h}, base_version=n + 2 + d)
             for d, h in enumerate(standing)]
    s, out = kit.call("POST", "/v1/circles/changes", kit.owner.sign("lift.stop", lifts, ts=kit.clock()))
    assert s == 200 and not kit.desk.view().stopped and len(_relayed(kit)) == sent, out


@pytest.mark.parametrize("order, off", [((False, True), False), ((True, False), True)], ids=["off_on", "on_off"])
def test_desk_gate_hears_of_a_switch_only_as_the_envelope_leaves_it(kit, order, off):
    kit.setup_person()
    kit.desk.auto_answers = True
    obj = f"auto:{kit.circle}:availability"
    leaves = [kit.owner.change("release", "auto_switch.set", obj,
                               {"circle": kit.circle, "intent": "availability", "on": on}, base_version=d)
              for d, on in enumerate(order)]
    signed, sent = kit.owner.sign("auto_switch.set", leaves, ts=kit.clock()), len(_relayed(kit))
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", signed)
    assert s == 200, out
    assert [i["signed"]["leaves"] for i in _relayed(kit)[sent:]] == ([signed["leaves"][1:]] if off else [])


def test_a_second_approvers_change_of_one_object_in_an_envelope_is_refused(kit):
    """The approvers rules are judged at the state before the envelope, so a second change of the same approver, which
    in order each rule would judge after the first, is never taken with it."""
    import proto as P
    kit.setup_person()
    pub = P.pub_of(P.new_key())
    body = {"key": P.key_id(pub), "pub": pub, "kind": "hardware"}
    obj = f"approver:{body['key']}"
    add = kit.owner.change("approvers", "approver.add", obj, body)
    for d, refusal in ((0, (400, "bad_leaf")), (1, (409, "stale"))):        # one approvers change at a time
        again = {**add, "salt": P.salt(), "base_version": d}
        files = _files(kit)
        s, out = kit.call("POST", "/v1/approvers", kit.owner.sign("approver.add", [add, again], ts=kit.clock()))
        assert (s, out["code"]) == refusal and _files(kit) == files, out
    s, out = kit.call("POST", "/v1/approvers", kit.signed([("approvers", "approver.add", obj, body)]))
    assert s == 200, out                                                   # alone it is taken


def test_a_decisions_envelope_takes_one_change_of_an_object(kit):
    """A decision reads one change of a kind beside it, so a second one of the same object, which the chain would take
    as the newest, is refused."""
    import core_ops as OPS
    import proto as P
    from fdhttp import HttpError
    kit.setup_person()
    ask = "ak_" + "A" * 16
    sub = kit.owner.change("release", "parse.substitute", f"parse:{ask}", {"ask": ask})
    again = {**sub, "salt": P.salt(), "base_version": 1}

    def verify(*leaves):
        return kit.desk.verify_envelope(kit.owner.sign(P.DECIDE_ONE, list(leaves), ts=kit.clock()),
                                        OPS.DECISION_CHANGES, decision=True)
    assert len(verify(sub)["changes"]) == 1
    with pytest.raises(HttpError) as e:
        verify(sub, again)
    assert (e.value.status, e.value.code) == (409, "stale")


# -- a circle's save and a person's move, each one signature

WIDE = "tc_BBBBBBBB"


def _two_circles(kit) -> None:
    """The kit's circle, its person in it with a remembered widening, and an empty one that tells more."""
    import chains as CH
    import proto as P
    kit.setup_person(intents={"availability": "free_busy_day"})
    h, row = CH.content_row("Wide circle")
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([
        ("changes", "circle.name", f"circle:{WIDE}", {"circle": WIDE, "name_sha": h, "urgent": False}),
        ("release", "policy.set", f"policy:{WIDE}", {"circle": WIDE, "contours": [], "trip_lead_days": 3,
                                                     "intents": {"availability": "segments"}, "quotes_auto": False}),
    ], content={h: P.dcbor_decode(row)}))
    assert s == 200, out
    kit.owner.commit("release", "policy.widen", f"widen:{kit.person}:whereabouts",     # one remembered before
                     {"person": kit.person, "intent": "whereabouts", "contour": None, "precision": "country",
                      "from_ask": None, "once": False, "void": False})
    assert _gets(kit)["remembered"] == 1
    assert _gets(kit)["desk"]["whereabouts"] == _gets(kit)["sender"]["whereabouts"] == "country"


def test_the_changes_route_takes_a_widening_only_to_void_one_made_before(kit):
    """No new "Remember for them": a widening signed on its own is refused unless it voids one remembered before (in
    the old form), which then stops counting for desk-core and the senders alike."""
    kit.setup_person(intents={"availability": "free_busy_day"})
    kit.owner.commit("release", "policy.widen", f"widen:{kit.person}:whereabouts",
                     {"person": kit.person, "intent": "whereabouts", "contour": None, "precision": "country",
                      "from_ask": None, "once": False, "void": False})
    assert _gets(kit)["remembered"] == 1 and _gets(kit)["sender"]["whereabouts"] == "country"
    n = len(kit.owner.state().records["release"])
    for body in ({"once": False, "void": False}, {"once": True, "void": False, "from_ask": "ak_" + "B" * 16}):
        s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
            ("release", "policy.widen", f"widen:{kit.person}:availability",
             {"person": kit.person, "intent": "availability", "contour": None, "precision": "segments",
              "from_ask": None, **body})]))
        assert (s, out["code"]) == (422, "not_void"), out
    assert len(kit.owner.state().records["release"]) == n
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "policy.widen", f"widen:{kit.person}:whereabouts",
         {"person": kit.person, "intent": "whereabouts", "contour": None, "precision": "country", "from_ask": None,
          "once": False, "void": True})]))
    assert s == 200, out
    assert _gets(kit)["remembered"] == 0 and _gets(kit)["sender"]["whereabouts"] == "none"


def _gets(kit) -> dict:
    """What the person may be told, as desk-core and as the senders read the chains."""
    import sender as SND
    v, rel = kit.desk.view(), SND.release_state(kit.desk.state())
    intents = rel.policy_for(kit.person)["intents"]
    return {"circle": (v.circles_of(kit.person), rel.circles_of(kit.person)),
            "remembered": len(v.widenings.get(kit.person, [])),
            "desk": {i: v.allowed(kit.person, i) for i in ("availability", "whereabouts")},
            "sender": {i: intents.get(i, "none") for i in ("availability", "whereabouts")}}


def _members(circle, *people):
    return ("release", "circle.members", f"members:{circle}", {"circle": circle, "people": list(people)})


@pytest.mark.parametrize("how", ["one_envelope", "joined_first", "two_routes"])
def test_a_move_to_a_circle_that_tells_more_voids_what_was_remembered(kit, how):
    """Both lists in one envelope to the changes route do what the two members routes do one after the other: the
    person has the new circle's policy and nothing remembered, and their open question is drafted again."""
    _two_circles(kit)
    ask, s, out = kit.ask()
    assert s == 200, out
    kit.desk.process_pending()
    before = kit.card(ask)[1]
    move = [_members(kit.circle), _members(WIDE, kit.person)]
    if how == "two_routes":
        for leaf in move:
            s, out = kit.call("PUT", f"/v1/trust-circles/{leaf[3]['circle']}/members", kit.signed([leaf]))
            assert s == 200, out
    else:
        s, out = kit.call("POST", "/v1/circles/changes", kit.signed(move[::-1] if how == "joined_first" else move))
        assert s == 200 and len(out["applied"]["records"]) == 2, out
    assert _gets(kit) == {"circle": ([WIDE], [WIDE]), "remembered": 0,
                          "desk": {"availability": "segments", "whereabouts": "none"},
                          "sender": {"availability": "segments", "whereabouts": "none"}}
    assert kit.card(ask)[1] != before


def test_a_move_is_taken_whole_or_not_at_all(kit):
    _two_circles(kit)
    was, files = _gets(kit), _files(kit)
    for stale in (0, 1):
        leaves = [kit.owner.change(*x) for x in (_members(kit.circle), _members(WIDE, kit.person))]
        leaves[stale]["base_version"] += 1
        s, out = kit.call("POST", "/v1/circles/changes", kit.owner.sign("circle.members", leaves, ts=kit.clock()))
        assert (s, out["code"]) == (409, "stale") and _files(kit) == files and _gets(kit) == was, out


@pytest.mark.parametrize("half", ["left", "joined"])
def test_half_a_move_does_what_a_plain_members_change_does(kit, half, tmp_path):
    got = []
    for n, route in enumerate(("changes", "members")):
        (tmp_path / str(n)).mkdir()
        k = Kit(tmp_path / str(n))
        _two_circles(k)
        leaf = _members(k.circle) if half == "left" else _members(WIDE, k.person)
        s, out = k.call(*(("POST", "/v1/circles/changes") if route == "changes" else
                          ("PUT", f"/v1/trust-circles/{leaf[3]['circle']}/members")), k.signed([leaf]))
        assert s == 200, out
        got.append(_gets(k))
    assert got[0] == got[1] and got[0]["remembered"] == 0, got


def test_someone_added_to_a_second_circle_is_in_both_and_gets_the_union(kit):
    """Circles are independent sets: adding a person to another circle keeps them in the first. desk-core and the
    senders read both, each intent at the finer circle's precision; adding them voids what was remembered, as a
    move does; the card and the people list name both circles. Taking them off one list leaves the other."""
    _two_circles(kit)
    ask, s, out = kit.ask()
    assert s == 200, out
    kit.desk.process_pending()
    s, out = kit.call("PUT", f"/v1/trust-circles/{WIDE}/members", kit.signed([_members(WIDE, kit.person)]))
    assert s == 200, out
    both = sorted([kit.circle, WIDE])
    assert _gets(kit) == {"circle": (both, both), "remembered": 0,
                          "desk": {"availability": "segments", "whereabouts": "none"},
                          "sender": {"availability": "segments", "whereabouts": "none"}}
    card = kit.card(ask)[0]
    assert (card["circles"], card["circle"]) == (both, None)
    s, out = kit.call("GET", "/v1/askers")
    [me] = [p for p in out["people"] if p["id"] == kit.person]
    assert (me["circles"], me["circle"]) == (both, None)
    s, out = kit.call("GET", "/v1/trust-circles")                # the owner is shown who is in several circles
    assert out["several"] == [{"person": kit.person, "circles": both, "blocked": []}] and out["words"]["circle.several"]
    s, out = kit.call("PUT", f"/v1/trust-circles/{WIDE}/members", kit.signed([_members(WIDE)]))
    assert s == 200, out
    assert _gets(kit)["circle"] == ([kit.circle], [kit.circle])
    assert kit.card(ask)[0]["circle"] == kit.circle
    assert kit.call("GET", "/v1/trust-circles")[1]["several"] == []


BLOCKED = "tc_CCCCCCCC"


def _blocked_circle(kit) -> None:
    """Blocked as the app makes it (a policy.set3 with the marker, named "Blocked"), with nobody on it yet."""
    import chains as CH
    h, row = CH.content_row("Blocked")
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([
        ("changes", "circle.name", f"circle:{BLOCKED}", {"circle": BLOCKED, "name_sha": h, "urgent": False}),
        ("release", "policy.set3", f"policy:{BLOCKED}", {"circle": BLOCKED, "parts": [], "facts_off": None,
                                                         "facts_on": None, "blocked": True})],
        content={h: P.dcbor_decode(row)}))
    assert s == 200, out


def test_the_owner_s_lists_say_who_a_list_that_shares_nothing_blocks(kit):
    """The review of #265, round 3 (what could confuse the owner, 4): she is in Friends, under its Automatic switch,
    and on Blocked's list. Friends' screen and his people list say she is blocked by Blocked and gets nothing
    (`blocked`, its line circle.member.blocked with {circle}), not only `several`; Blocked's own screen does not say it
    of itself. Off Blocked's list, nothing is said."""
    kit.setup_person()
    auto_on(kit, ready=False)
    _blocked_circle(kit)
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [kit.person]})

    def lists():
        s, out = kit.call("GET", "/v1/trust-circles")
        assert s == 200, out
        s, people = kit.call("GET", "/v1/askers")
        assert s == 200, people
        (me,) = [p for p in people["people"] if p["id"] == kit.person]
        return {c["id"]: c["blocked"] for c in out["circles"]}, me["blocked"], out["words"]
    circles, mine, words = lists()
    assert circles == {kit.circle: [{"person": kit.person, "by": [BLOCKED]}], BLOCKED: []}
    assert mine == [BLOCKED] and "{circle}" in words["circle.member.blocked"]
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": []})
    circles, mine, _ = lists()
    assert circles == {kit.circle: [], BLOCKED: []} and mine == []
    # the same list saved with nothing ticked and no marker simply shares nothing: nobody on it is blocked
    kit.owner.commit("release", "policy.set3", f"policy:{BLOCKED}",
                     {"circle": BLOCKED, "parts": [], "facts_off": None, "facts_on": None})
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [kit.person]})
    circles, mine, _ = lists()
    assert circles == {kit.circle: [], BLOCKED: []} and mine == []


@pytest.mark.parametrize("people", [["pe_CCCCCCCC", "pe_CCCCCCCC"], ["pe_CCCCCCCC", 3], "pe_CCCCCCCC", [""]])
def test_a_members_list_not_of_its_shape_is_never_appended(kit, people):
    """Every reader would read such a list as an empty circle (ticks.members_of): desk-core refuses it first, on
    every route that takes circle.members."""
    _two_circles(kit)
    files = _files(kit)
    leaf = ("release", "circle.members", f"members:{WIDE}", {"circle": WIDE, "people": people})
    for method, path in (("PUT", f"/v1/trust-circles/{WIDE}/members"), ("POST", "/v1/circles/changes"),
                         ("PATCH", f"/v1/trust-circles/{WIDE}")):
        s, out = kit.call(method, path, kit.signed([leaf]))
        assert (s, out["code"]) == (422, "bad_members") and _files(kit) == files, (path, out)
    s, out = kit.call("PUT", f"/v1/trust-circles/{WIDE}/members", kit.signed([
        ("release", "circle.members", f"members:{WIDE}", {"circle": WIDE, "people": [], "also": 1})]))
    assert (s, out["code"]) == (422, "bad_members"), out


def test_a_circles_save_takes_its_name_policy_and_members_and_no_other_circles(kit):
    import chains as CH
    import proto as P
    _two_circles(kit)
    h, row = CH.content_row("Renamed")
    save = [("changes", "circle.name", f"circle:{WIDE}", {"circle": WIDE, "name_sha": h, "urgent": True}),
            ("release", "policy.set", f"policy:{WIDE}", {"circle": WIDE, "contours": [], "trip_lead_days": 5,
                                                         "intents": {"availability": "free_busy_day"},
                                                         "quotes_auto": False}),
            _members(WIDE, "pe_CCCCCCCC")]
    files = _files(kit)
    s, out = kit.call("PATCH", f"/v1/trust-circles/{WIDE}", kit.signed([*save, _members(kit.circle)],
                                                                      content={h: P.dcbor_decode(row)}))
    assert (s, out["code"]) == (400, "bad_leaf") and _files(kit) == files, out
    s, out = kit.call("PATCH", f"/v1/trust-circles/{WIDE}", kit.signed(save, content={h: P.dcbor_decode(row)}))
    assert s == 200 and len(out["applied"]["records"]) == 3, out
    c = kit.desk.view().circles[WIDE]
    assert (c["members"], c["urgent"], c["policy"]["trip_lead_days"]) == (["pe_CCCCCCCC"], True, 5)


@pytest.mark.parametrize("what", ["an automatic switch", "Stop all", "a suspension"])
@pytest.mark.parametrize("first", ["the narrowing", "the widening"])
def test_the_second_of_two_changes_signed_at_one_version_is_stale(kit, what, first):
    """The owner signs a widening that gets stuck, then the narrowing that takes it back, both at the version his log
    shows. Whichever reaches desk-core first is taken. The other is 409 `stale` with the version to sign at, and
    changes nothing; the narrowing signed again there is taken, so his last word can hold (PROTOCOL.md §4)."""
    kit.setup_person()
    stop = None
    if what == "Stop all":                          # an older stop is on: the widening lifts that one
        s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "stop.all", "stop", {"on": True})]))
        assert s == 200, out
        stop = out["applied"]["heads"]["release"]

    def leaf(on):                                   # on: the widening
        return {"an automatic switch": ("release", "auto_switch.set", f"auto:{kit.circle}:availability",
                                        {"circle": kit.circle, "intent": "availability", "on": on}),
                "Stop all": ("release", "lift.stop" if on else "stop.all", "stop",
                             {"stop": stop} if on else {"on": True}),
                "a suspension": ("askers", "asker.suspend", kit.asker, {"asker": kit.asker, "on": not on})}[what]

    def post(signed):
        if what == "an automatic switch":
            return kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", signed)
        return kit.call("POST", "/v1/circles/changes", signed)

    def narrowed():
        v = kit.desk.view()
        return {"an automatic switch": not v.auto.get((kit.circle, "availability")), "Stop all": bool(v.stopped),
                "a suspension": v.askers[kit.asker].suspended}[what]
    widening = kit.signed([leaf(True)])
    narrowing = kit.signed([leaf(False)])
    order = [narrowing, widening] if first == "the narrowing" else [widening, narrowing]
    s, out = post(order[0])
    assert s == 200, out
    n = kit.owner.state().seq(leaf(True)[0])
    s, out = post(order[1])
    assert (s, out["code"]) == (409, "stale"), out
    assert kit.owner.state().seq(leaf(True)[0]) == n and narrowed() == (first == "the narrowing")
    assert list(out["versions"].values()) == [kit.owner.state().versions[(leaf(True)[0], leaf(True)[2])]]
    if first == "the widening":
        s, out = post(kit.signed([leaf(False)]))
        assert s == 200, out
    assert narrowed()


# ------------------------------------------------------------------------------------------------ his Send's copy

def test_an_answer_desk_gate_took_before_it_drew_a_time_keeps_its_copy_for_the_reissue(fk):
    """desk-gate acknowledges his answer before it says when it goes: the copy stays (it may still refuse it as
    stale), and a refusal then re-queues the same decision from it."""
    a = asked(fk)
    sends(fk, a)
    s, ob = fk.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=fk.gate)
    fk.call("GET", "/v1/outbound", query={"after": str(ob["cursor"]), "wait": "0"}, router=fk.gate)   # handled
    assert fk.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", a)["slot_at"] is None
    assert os.listdir(os.path.join(fk.desk.open_dir, "out"))
    s, out = fk.notice("refused", a, code="older_than_head")
    assert s == 200 and out["state"] == "reissued", out


# ------------------------------------------------------------------------------------- the day signer's co-signature

@pytest.mark.parametrize("cosig", ["day-signer", "another object", "another key", None])
def test_an_automatic_answer_goes_only_with_the_day_signers_cosignature(fk, monkeypatch, cosig):
    """The automatic path as it stands (no card passes its template rules now, so _auto_blocker and load_approval are
    stood in for): desk-core's bind waits in check-in/auto/, and the item goes to desk-gate only with the day signer's
    co-signature over that very bind, by the day signer's key. Anything else, and it does not go."""
    import compkey
    import sender as SND
    a = asked(fk)
    fk.owner.commit("release", "auto_switch.set", f"auto:{fk.circle}:availability",
                    {"circle": fk.circle, "intent": "availability", "on": True})
    monkeypatch.setattr(S, "_auto_blocker", lambda card, v, circle: None)
    monkeypatch.setattr(D, "load_approval", lambda desk, person: {"C": "00" * 32})
    monkeypatch.setattr(SND, "auto_draft", lambda *args: None)
    r, o, card = fk.desk.db.one("SELECT * FROM asks WHERE id=?", a), fk.desk.read_open(a), fk.card(a)[0]
    why, item = S.auto_item(fk.desk, r, card, o)
    assert why is None, why
    slot = fk.clock() + 60_000
    bind = S.sign_bind(fk.desk, r, card, item["draft"]["obj"]["text"], slot)
    os.makedirs(os.path.dirname(S._cosign_in(fk.desk, a)), exist_ok=True)
    with open(S._cosign_in(fk.desk, a), "w", encoding="utf-8") as f:
        json.dump({"item": {**item, "slot_at": slot}, "bind": bind}, f)
    fk.desk.db.x("UPDATE asks SET state='decided', decided_at=? WHERE id=?", fk.clock(), a)
    fk.desk.db.x("INSERT INTO decisions(ask, env_id, payload, state, slot_at, at, kind, person, intents, unedited) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?)", a, "auto", json.dumps({"cursor": None}), "cosign", slot, fk.clock(),
                 "auto", fk.person, json.dumps(["availability"]), 0)
    if cosig is not None:
        obj = dict(bind["obj"], body_sha256=D.body_sha256("Something else.")) if cosig == "another object" \
            else bind["obj"]
        key = P.new_key() if cosig == "another key" else fk.owner.comp_keys["day-signer"]
        os.makedirs(os.path.dirname(S._cosign_out(fk.desk, a)), exist_ok=True)
        with open(S._cosign_out(fk.desk, a), "w", encoding="utf-8") as f:
            json.dump(compkey.sign_obj(key, "day-signer", "bind", obj), f)
    S.collect_cosigns(fk.desk, fk.clock())
    s, ob = fk.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=fk.gate)
    went = [i["item"] for i in ob["items"] if i["item"]["type"] == "auto"]
    state = fk.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"]
    if cosig == "day-signer":
        assert state == "queued" and [x["bind"] for x in went] == [bind] and went[0]["cosig"]["by"] == "day-signer"
        s, out = fk.call("POST", "/v1/inbound", {"type": "sent", "ask": a, "C": P.item_commitment(went[0])},
                         router=fk.gate)             # desk-gate names it by the item's commitment
        assert s == 200 and out["state"] == "sent", out
    else:
        assert state == "cosign" and went == []


# ----------------------------------------------------------------------------- a decision's own change leaves

def test_a_template_decision_is_drafted_with_its_own_substitute_reading(kit, monkeypatch):
    """His own reading of a question no model read (parse.substitute) rides with his decision and counts for it: the
    card is drafted again with it, and what the body is rendered from is read with it. No template body renders now,
    so the renderer is stood in for by one that renders a fixed text from what it is given."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    a, s, _ = kit.ask(owner_only=True)
    kit.desk.process_pending()
    assert kit.card(a)[0]["parts"] == [] and kit.llm_calls == []
    sub = {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-22"}, "slot": None,
                     "topic": None}], "about": "owner", "lang": "en"}
    leaf = kit.owner.change("release", "parse.substitute", f"parse:{a}",
                            {"ask": a, "ask_sha256": kit.card(a)[0]["question"]["ask_sha256"], "parse": sub})
    seen = []

    def render(parse, *rest):
        seen.append(parse)
        return {"kind": "template", "text": "Busy then.", "lang": "en", "preview": "Busy then.", "preview_lang": "en"}
    monkeypatch.setattr(kit.desk, "render_body", render)
    leaves = kit.decision_leaves(a, body_text="Busy then.", preview_text="Busy then.")
    (s, out), _ = kit.decide(leaves + [leaf], op=P.DECIDE_ONE)
    assert out["results"][0]["state"] == "queued", out
    assert seen and all(p == sub for p in seen)
    d = kit.desk.db.one("SELECT intents FROM decisions WHERE ask=?", a)
    assert json.loads(d["intents"]) == ["availability"]           # the parts of the card drafted with his reading
