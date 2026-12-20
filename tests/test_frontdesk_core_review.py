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
from test_frontdesk_core import another_day, answers, opened_summary, ready_ask


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def auto_on(kit, intent="availability", ready=True):
    """The circle answers `intent` by itself; with `ready`, Suslik's draft of every open ask is written now and
    draft-check has passed it (kit.auto_ready): what goes at the release moment is that draft."""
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

def test_the_same_range_again_within_a_week_is_over_budget(kit):
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    again, s, out = kit.ask(text="Is Alex free on the 20th to 22nd?")
    kit.desk.process_pending()
    card, _ = kit.card(again)
    assert card["parts"][0]["reason"] == "over_budget" and card["ready_reason"] == "over_budget"


def test_released_days_per_ask_and_per_month_are_budgets(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    kit.budget(kit.person, days_ask=2)
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"
    kit.budget(kit.person, days_ask=120, days_month=2)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"
    kit.budget(kit.person, days_ask=120, days_month=180)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["status"] == "draft"


def test_quotes_per_week_are_a_budget(kit):
    kit.setup_person(intents={"availability": "free_busy_day", "preference": "quotable"})
    for t in ("I mostly cycle to work.", "Tea in the morning, coffee never.", "Chess on Friday evenings."):
        kit.quote(t)
    kit.days(kit.person, "2027-01-20", 3)
    text = "Does Alex cycle to work?"
    kit.parse = {"asks": [{"intent": "preference", "range": None, "slot": None, "topic": [[10, 23]]}],
                 "about": "owner", "lang": "en"}
    a, s, _ = kit.ask(text=text)
    kit.desk.process_pending()
    part = kit.card(a)[0]["parts"][0]
    assert part["status"] == "draft" and part["quotes"], part
    kit.budget(kit.person, quotes_week=0)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"


# ------------------------------------------------------------------------------------------------ holds (§7.1 step 5)

def test_a_hold_raised_after_the_draft_stops_the_owners_send(kit):
    first, a = first_then_another(kit)
    assert kit.card(a)[0]["ready"], kit.card(a)[0]["ready_reason"]
    kit.desk._alert(kit.person, "rate")
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "changed"
    assert answers(kit, a) == []
    assert kit.card(a)[0]["parts"][0]["reason"] == "hold"


def test_a_hold_raised_after_the_digest_stops_the_automatic_answer(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    kit.desk._alert(kit.person, "sweep")
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert [x["reason"] for x in opened_summary(kit)["fell_back"]] == ["hold"]


# ------------------------------------------------------------------------------------------------ the ledger (§7.4)

def test_an_automatic_answer_is_written_to_the_released_ledger(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]
    rows = kit.desk.db.q("SELECT row_ids, values_json, sent_at FROM released WHERE ask_id=?", a)
    assert rows and rows[0]["sent_at"] == NOW + 3600_000
    assert json.loads(rows[0]["values_json"])["days"] == {"2027-01-22": "busy"}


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


def test_answer_items_and_the_daily_summary_never_sit_in_circles_db(kit):
    """circles.db is backed up: an owner's own words, the rows an answer carries and who got what automatically live
    only in desk-open/ (never backed up), and go after OUTBOUND_KEEP_MS."""
    import os
    import compkey
    import chains as CH
    import proto as P
    proof = ready_ask(kit)                                    # a template send: the proof automatic answers carry
    (s, out), _ = kit.decide(kit.decision_leaves(proof))
    assert out["results"][0]["state"] == "queued", out
    a = another_day(kit)
    canon = "Sorry, I am away with Jordan Placeholder then."
    sha = P.dhash({"text": canon})
    kit.call("POST", f"/v1/asks/{a}/check", {**kit.text_signed("draft.check", sha), "text": canon})
    verdict = {"v": 1, "k": "verdict", "body_sha256": sha, "class": "proceed", "detail": "", "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    S.tick(kit.desk)
    assert not os.path.exists(os.path.join(kit.dir, "check-in", f"{a}.json"))     # collected without the app
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=canon,
                                                 extra={"body": {"text": canon}, "check": P.dhash(verdict)}))
    assert out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, a)
    assert it["decision"]["sender"]["leaf"]["kind"] == "owner"
    raw = _raw_db(kit)
    assert canon.encode() not in raw and b"Jordan" not in raw
    kit.days(kit.person, "2027-01-20", 5)
    second = another_day(kit, day="2027-01-23", text="And on the 23rd?")
    auto_on(kit)
    sent = S.auto_release(kit.desk, NOW + 3600_000)
    assert [x["ask"] for x in sent] == [second]
    kit.cosign()
    body = sent[0]["body"]
    assert body.encode() not in _raw_db(kit) and b'"day-signer"' not in _raw_db(kit)
    assert opened_summary(kit)["sent"][0]["body"] == body
    kit.clock.t = NOW + D.OUTBOUND_KEEP_MS + 3600_000 + 1
    S._prune(kit.desk, kit.clock())
    assert answers(kit, a) == [] and not os.listdir(os.path.join(kit.desk.open_dir, "out"))


def test_after_a_phase_3_day_no_question_body_or_recipient_is_left_in_clear(kit):
    """A day with an owner's own words and an automatic answer, desk-gate acknowledging what it handled, and the slots
    past by the re-issue window: no question, body or owner's word sits in clear anywhere under DATA_DIR/circles, and
    who got what automatically is readable only with the audit key."""
    import os
    import compkey
    import chains as CH
    import proto as P
    q1, q2 = "And for the Quillfeather picnic on the 22nd?", "And the Brindlemoor fair on the 23rd?"
    proof = ready_ask(kit)                                    # a template send: the proof automatic answers carry
    (s, out), _ = kit.decide(kit.decision_leaves(proof))
    assert out["results"][0]["state"] == "queued", out
    a = another_day(kit, text=q1)
    canon = "Sorry, I am away with Jordan Placeholder then."
    sha = P.dhash({"text": canon})
    kit.call("POST", f"/v1/asks/{a}/check", {**kit.text_signed("draft.check", sha), "text": canon})
    verdict = {"v": 1, "k": "verdict", "body_sha256": sha, "class": "proceed", "detail": "", "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    S.tick(kit.desk)
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=canon,
                                                 extra={"body": {"text": canon}, "check": P.dhash(verdict)}))
    assert out["results"][0]["state"] == "queued", out
    kit.days(kit.person, "2027-01-20", 5)
    second = another_day(kit, day="2027-01-23", text=q2)
    auto_on(kit)
    release_at = NOW + 3600_000
    (sent,) = S.auto_release(kit.desk, release_at)
    assert sent["ask"] == second
    kit.cosign()
    day = kit.desk.today(kit.desk.home_tz()).isoformat()
    with open(os.path.join(kit.desk.open_dir, "summary", f"{day}.json"), "rb") as f:
        on_disk = f.read()
    assert sent["body"].encode() not in on_disk and kit.person.encode() not in on_disk and second.encode() not in on_disk
    assert opened_summary(kit)["sent"] == [{"ask": second, "person": kit.person, "intent": "availability",
                                            "body": sent["body"], "preview": sent["preview"]}]
    _poll(kit, _poll(kit, 0)["cursor"])                       # desk-gate has handled both
    for x in (proof, a, second):                              # and sent them
        s, r = kit.notice("sent", x)
        assert r["state"] == "sent", r
    kit.clock.t = release_at + D.REISSUE_WINDOW_MS
    S.tick(kit.desk)
    secrets = [q1, q2, canon, "Jordan Placeholder", "Quillfeather", "Brindlemoor", sent["body"]]
    found = []
    for p in Path(kit.dir).rglob("*"):
        if p.is_file():
            raw = p.read_bytes()
            found += [(str(p.relative_to(kit.dir)), x) for x in secrets if x.encode() in raw]
    assert found == []


def test_a_decision_is_good_for_24_hours_up_to_its_latest_slot(kit):
    """The senders refuse a decision older than 24 hours at its slot (decision_expired), and desk-gate draws the slot,
    so desk-core queues none whose latest slot is past them: a second either side of the edge, and the same edge at
    the time it is posted. desk-gate never draws a later one, wherever in a slot the approval falls."""
    import random

    import gate as G
    import sender as SND
    from core_desk import DAY_MS
    from test_frontdesk_core import sender_state
    a = ready_ask(kit)
    received = kit.desk.db.one("SELECT received_at FROM asks WHERE id=?", a)["received_at"]
    for at in range(NOW, NOW + 40 * 60_000, 61_000):
        kit.clock.t = at
        latest = D.latest_slot(kit.desk, received)
        gate = type("Gate", (), {"rand": random.Random(at), "slot_after": G.Gate.slot_after})()
        drawn = [gate.slot_after(max(at, received + D.MIN_SLOT_DELAY_MS) / 1000) * 1000 for _ in range(50)]
        assert max(drawn) <= latest <= max(at, received + D.MIN_SLOT_DELAY_MS) + 2 * D.SLOT_MS
    kit.clock.t = NOW
    slot = D.latest_slot(kit.desk, received)
    (s, out), _ = kit.decide(kit.decision_leaves(a), ts=slot - DAY_MS - 1000)
    assert out["results"][0]["state"] == "refused" and out["results"][0]["code"] == "expired", out
    assert answers(kit, a) == []
    (s, out), _ = kit.decide(kit.decision_leaves(a), ts=NOW - DAY_MS - 1000)
    assert s == 422 and out["code"] == "expired", out
    (s, out), _ = kit.decide(kit.decision_leaves(a), ts=slot - DAY_MS + 1000)
    assert out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, a)
    kit.clock.t = slot
    res = SND.check_outbound(it, sender_state(kit, a), SND.Ledger(), slot)
    assert res.ok, res.code


def test_a_refusal_after_the_copy_has_gone_puts_the_card_back(kit):
    """desk-gate may refuse late (it was down at the slot, or could not read the chains): with the queued copy gone,
    the ask is open again with a fresh card and the owner is told, never lost as "unknown"."""
    import os
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    _poll(kit, _poll(kit, 0)["cursor"])
    slot = kit.slot_drawn(a)
    kit.clock.t = slot + D.REISSUE_WINDOW_MS + 1
    S.tick(kit.desk)
    assert not os.listdir(os.path.join(kit.desk.open_dir, "out"))           # the copy has gone
    s, r = kit.notice("refused", a, code="stale")
    assert r["state"] == "changed", r
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert kit.desk.load_card(a) is not None
    assert any(e["kind"] == "changed" for e in kit.desk.events_after(0))


def test_a_refusal_after_the_question_has_gone_closes_the_ask_and_says_so(kit):
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    kit.clock.t = kit.desk.db.one("SELECT expires_at FROM asks WHERE id=?", a)["expires_at"]       # ask_ttl passed
    S.tick(kit.desk)
    assert kit.desk.read_open(a) is None
    s, r = kit.notice("refused", a, code="stale")
    assert r["state"] == "changed", r
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "closed"
    assert any(e["kind"] == "changed" for e in kit.desk.events_after(0))


def test_revoking_the_asker_closes_an_answered_ask_and_drops_its_question(kit):
    """The third end of a decided ask's clear text (§7.6): the ask closes when its asker is revoked."""
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert kit.desk.read_open(a) is not None
    s, r = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})]))
    assert s == 200, r
    assert kit.desk.read_open(a) is None and kit.desk.load_card(a) is None
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "closed"
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "closed"


def test_the_backup_exclude_is_desk_cores_own_open_directory(kit):
    """connector.json's exclude names the directory desk-core writes clear text to, so the two can never drift."""
    import os
    from proto import OPEN_DIR
    root = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(root, "connectors", "platform", "circles", "connector.json"), encoding="utf-8") as f:
        excl = [x["glob"] for x in json.load(f)["backup"]["exclude"] if x["store"] == "circles"]
    assert OPEN_DIR in excl and OPEN_DIR == "desk-open"
    assert os.path.dirname(kit.desk.open_dir) == kit.dir and os.path.basename(kit.desk.open_dir) == OPEN_DIR


def test_desk_gate_saying_an_answer_went_drops_its_question_card_and_copy(kit):
    import os
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    s, r = kit.notice("sent", a)
    assert r["state"] == "sent", r
    assert kit.desk.read_open(a) is None and kit.desk.load_card(a) is None
    assert not os.listdir(os.path.join(kit.desk.open_dir, "out")) and answers(kit, a) == []
    s, r = kit.notice("sent", a)
    assert r["state"] == "unknown"
    s, r = kit.notice("sent", "../x")
    assert s == 400


# ------------------------------------------------------------------------------------------------ §12: the bind

def _auto_waiting(kit):
    """An automatic answer handed to the day signer: (ask, the check-in/auto file desk-core wrote)."""
    import os
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        return a, json.load(f)


@pytest.mark.parametrize("lang", ["en", "ru"])
def test_a_line_the_server_returns_is_filled_except_the_three_the_app_fills(tmp_path, lang):
    """suslik/docs/API.md: only decided.line ({time} from slot_at), an invite's line ({date} from opened_at) and a
    collapsed group's ({person}) are the app's to fill, each with its field beside it; a queued answer with no slot_at
    has a line without {time}. The kit checks every answer of every test for any other (frontdesk_core_kit.unfilled)."""
    from frontdesk_core_kit import APP_FILLS, unfilled
    kit = Kit(tmp_path, genesis_ms=NOW)
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "queued", out
    kit.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": lang})
    kit.gate_looks()                                     # else the line says that the answer waits for desk-gate

    def decided():
        _s, page = kit.call("GET", "/v1/asks", query={"state": "closed"})
        return page, next(c["decided"] for c in page["cards"] if a in (c.get("ask"), c["card"] and c["card"]["obj"]["ask"]))
    page, d = decided()
    assert d["slot_at"] is None and d["line"] == page["words"]["decided.queued.untimed"] and unfilled(page) == []
    at = kit.slot_drawn(a)
    page, d = decided()
    assert "{time}" in d["line"] and d["slot_at"] == at and unfilled(page) == [("decided", "{time}", "slot_at")]
    kit.desk.db.x("UPDATE decisions SET state='undoing' WHERE ask=?", a)
    page, d = decided()
    assert d["line"] == page["words"]["decided.undoing"] and unfilled(page) == []
    kit.desk.db.x("UPDATE decisions SET state='suspended' WHERE ask=?", a)
    assert decided()[1]["line"] == page["words"]["decided.suspended"]
    _s, people = kit.call("GET", "/v1/askers")
    assert set(unfilled(people)) == {("invites", "{date}", "opened_at")} < APP_FILLS
    for path in ("/v1/circles/state", "/v1/approvers", "/v1/asks", "/v1/asks/digest", "/v1/trust-circles",
                 f"/v1/trust-circles/{kit.circle}/auto", "/v1/circles-settings"):
        s, got = kit.call("GET", path)
        assert s == 200 and unfilled(got) == [], (path, got)


def test_sending_at_once_is_refused_and_said_to_be_unavailable(kit):
    """desk-gate draws when an answer leaves and never sees the setting, so "now" is not offered: refused with the
    owner's line, a value stored before ignored by the settings answer and by the decision."""
    a = ready_ask(kit)

    def put(v):
        return kit.call("POST", "/v1/circles/changes", kit.signed([
            ("changes", "settings.set", "settings:delivery", {"key": "delivery", "value": v})]))
    for v in ("now", "digest", None):
        s, out = put(v)
        assert (s, out["code"]) == (409, "delivery_unavailable") and "isn't available yet" in out["error"], out
    assert put("slots")[0] == 200
    kit.owner.commit("changes", "settings.set", "settings:delivery", {"key": "delivery", "value": "now"})
    _s, st = kit.call("GET", "/v1/circles-settings")
    assert st["delivery"] == "slots" and st["send_now_line"] == out["error"]
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "queued", out
    assert kit.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", a)["slot_at"] is None
    assert set(answers(kit, a)[0]) & {"slot_at", "delivery"} == set()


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


def test_while_unavailable_a_signed_switch_releases_nothing(kit):
    """A switch signed while it was available: the ask stays an ordinary card, and the summary says nothing of it."""
    first, a = first_then_another(kit)
    auto_on(kit)
    kit.desk.auto_answers = False
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open" and answers(kit, a) == []
    assert not kit.desk.db.q("SELECT 1 FROM decisions WHERE ask=?", a)
    assert not (opened_summary(kit) or {}).get("fell_back")


def test_an_answer_waiting_for_its_cosignature_is_a_card_again_once_unavailable(kit):
    a, _got = _auto_waiting(kit)
    kit.desk.auto_answers = False
    kit.cosign()
    assert answers(kit, a) == []
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open" and kit.card(a)[0] is not None


def test_desk_core_binds_an_automatic_answer_to_its_ask_asker_and_body(kit):
    """desk-core's bind names this ask, its hash, the link asker and person, the body the senders render, and when it
    signed; it is signed under kind "bind", which a card signature can never pass for, nor it for a card."""
    import proto as P
    a, got = _auto_waiting(kit)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]          # Suslik's draft, never the template
    assert got["bind"]["obj"] == {"v": 1, "k": "auto", "ask": a, "ask_sha256": P.ask_sha256(kit.desk.read_open(a)["ask"]),
                                  "to": {"channel": "link", "asker": kit.asker, "person": kit.person},
                                  "body_sha256": P.dhash({"text": text}), "at": kit.clock()}
    assert text != kit.card(a)[0]["body"]["text"]
    assert r["received_at"] <= got["bind"]["obj"]["at"] <= got["item"]["slot_at"]
    assert set(got["bind"]["obj"]) == P.BIND_FIELDS
    pub = P.pub_of(kit.owner.comp_keys["desk-core"])
    assert got["bind"]["by"] == "desk-core"
    assert P.component_verify(pub, "desk-core", "bind", got["bind"]["obj"], got["bind"]["sig"])
    assert not P.component_verify(pub, "desk-core", "card", got["bind"]["obj"], got["bind"]["sig"])
    signed_card = kit.desk.load_card(a)
    assert not P.component_verify(pub, "desk-core", "bind", signed_card[0], signed_card[1])
    assert set(got["item"]) == {"type", "ask", "switches", "rows", "manifest", "flag", "hisdays", "parse", "slot_at",
                                "approved", "draft", "verdict"}


def test_the_bind_hashes_the_body_the_asker_reads_not_the_owners_preview(kit):
    """An answer rendered in the asker's language: the bind covers that text, never the owner's preview of it."""
    import os
    import proto as P
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    kit.parse = dict(kit.parse, lang="ru")
    a = another_day(kit, lang="ru")
    kit.drafting({"kind": "answer", "text": "Я занят в эти дни, по моему времени.",
                  "preview": "I'm busy on those days, my time.", "used": ["d1"], "missing": []})
    auto_on(kit)
    (sent,) = S.auto_release(kit.desk, NOW + 3600_000)
    assert sent["ask"] == a and sent["body"] == "Я занят в эти дни, по моему времени." \
        and sent["preview"] == "I'm busy on those days, my time."
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        got = json.load(f)
    assert got["bind"]["obj"]["body_sha256"] == P.dhash({"text": sent["body"]})


def test_an_automatic_answer_goes_only_with_the_day_signers_cosignature(kit):
    import os
    import compkey
    import proto as P
    a, got = _auto_waiting(kit)
    assert answers(kit, a) == []
    S.collect_cosigns(kit.desk, kit.clock())                  # nothing from the day signer yet: it waits
    assert answers(kit, a) == [] and kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "cosign"
    kit.cosign(mutate=lambda o: dict(o, at=o["at"] + 1))      # a co-signature over anything else is no co-signature
    out = os.path.join(kit.dir, "days", "auto", f"{a}.json")
    other = compkey.sign_obj(P.new_key(), "day-signer", "bind", got["bind"]["obj"])
    with open(out, "w", encoding="utf-8") as f:              # nor one by another key
        json.dump(other, f)
    S.collect_cosigns(kit.desk, kit.clock())
    assert answers(kit, a) == []
    kit.cosign()
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    (it,) = [i["item"] for i in ob["items"] if i["item"].get("ask") == a]
    assert it["bind"] == got["bind"] and it["cosig"]["by"] == "day-signer"
    assert P.component_verify(P.pub_of(kit.owner.comp_keys["day-signer"]), "day-signer", "bind", got["bind"]["obj"],
                              it["cosig"]["sig"])
    assert not os.path.exists(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"))
    assert [x["ask"] for x in opened_summary(kit)["sent"]] == [a]


def test_an_automatic_answer_never_cosigned_is_a_card_again(kit):
    a, got = _auto_waiting(kit)
    S.collect_cosigns(kit.desk, got["item"]["slot_at"] + S.AUTO_COSIGN_WAIT_MS)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "cosign"
    S.collect_cosigns(kit.desk, got["item"]["slot_at"] + S.AUTO_COSIGN_WAIT_MS + 1)
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open" and kit.card(a)[0] is not None
    assert kit.desk.db.q("SELECT 1 FROM released WHERE ask_id=?", a) == []
    assert [x["reason"] for x in opened_summary(kit)["fell_back"]] == ["no_cosign"]
    kit.cosign()                                              # too late: nothing goes
    assert answers(kit, a) == []


def test_a_release_run_late_still_signs_at_or_before_the_slot(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    kit.clock.t = NOW + 3600_000 + 5_000                      # the tick runs after the release moment
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]
    with open(f"{kit.dir}/check-in/auto/{a}.json", encoding="utf-8") as f:
        got = json.load(f)
    # the next whole minute: desk-gate takes a release moment on a whole minute only (§12), and a tick is never on one
    assert got["bind"]["obj"]["at"] == kit.clock() and got["item"]["slot_at"] == NOW + 3600_000 + 60_000


@pytest.mark.parametrize("what", ["asker", "ask_sha256", "body", "late", "early"])
def test_desk_core_signs_no_bind_that_disagrees(kit, what):
    import proto as P
    first, a = first_then_another(kit)
    auto_on(kit)
    r = dict(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a))
    card, _ = kit.card(a)
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    slot = NOW + 3600_000
    assert S.sign_bind(kit.desk, r, card, text, slot) is not None
    if what == "asker":
        card = dict(card, parse=dict(card["parse"], obj=dict(card["parse"]["obj"], asker="as_ZZZZZZZZ")))
    elif what == "ask_sha256":
        card = dict(card, parse=dict(card["parse"], obj=dict(card["parse"]["obj"], ask_sha256=P.dhash({"x": 1}))))
    elif what == "body":
        text = ""
    elif what == "late":
        slot = NOW - 1
    else:
        r["received_at"] = kit.clock() + 1
    assert S.sign_bind(kit.desk, r, card, text, slot) is None


def _poll(kit, after):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": str(after), "wait": "0"}, router=kit.gate)
    assert s == 200, ob
    return ob


def test_an_item_desk_gate_has_acknowledged_loses_its_clear_text(kit):
    """desk-gate asks for what follows a cursor only once it has handled the items up to it. An acknowledged answer
    stays only while a stale refusal could still re-queue it (its decision queued, its slot not told yet or
    not past the re-issue window); any other acknowledged item, a superseded answer included, goes at once. OUTBOUND_KEEP_MS (above) is the
    most any item waits."""
    import os
    import sender as SND
    from test_frontdesk_core import sender_state
    out_dir = os.path.join(kit.desk.open_dir, "out")
    a = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    first = _poll(kit, 0)["cursor"]
    _poll(kit, first)
    assert os.listdir(out_dir) == [f"{first}.json"]            # held: desk-gate may still refuse it as stale
    kit.release_run()
    (old,) = answers(kit, a)
    code = SND.check_outbound(old, sender_state(kit, a), SND.Ledger(), NOW).code
    s, r = kit.notice("refused", a, code=code)
    assert r["state"] == "reissued", r                        # from the acknowledged copy
    second = _poll(kit, first)["cursor"]
    _poll(kit, second)
    assert os.listdir(out_dir) == [f"{second}.json"]          # the superseded one went at the acknowledgement
    assert kit.desk.db.one("SELECT count(*) n FROM outbound WHERE cursor=?", first)["n"] == 0
    kit.clock.t += D.OUTBOUND_KEEP_MS // 2                    # no slot told yet: kept, until OUTBOUND_KEEP_MS
    S.tick(kit.desk)
    assert os.listdir(out_dir) == [f"{second}.json"]
    slot = kit.slot_drawn(a)
    kit.clock.t = slot + D.REISSUE_WINDOW_MS - 1
    S.tick(kit.desk)
    assert os.listdir(out_dir) == [f"{second}.json"]
    kit.clock.t = slot + D.REISSUE_WINDOW_MS
    S.tick(kit.desk)
    assert os.listdir(out_dir) == [] and kit.desk.db.one("SELECT count(*) n FROM outbound")["n"] == 0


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


def test_no_ai_reads_this_with_a_substitute_parse_about_days_has_no_draft(kit):
    """His own reading of a question no model read names no time zone the day signer verified, so there is no his-days
    statement for it (PROTOCOL.md §9: a substitute reading is reserved): its parts that tell days get no draft and he
    answers in his own words."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask(owner_only=True)
    kit.desk.process_pending()
    assert kit.card(a)[0]["parts"] == [] and kit.llm_calls == []
    sub = {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-22"},
                     "slot": None, "topic": None}], "about": "owner", "lang": "en"}
    leaf = kit.owner.change("release", "parse.substitute", f"parse:{a}",
                            {"ask": a, "ask_sha256": kit.card(a)[0]["question"]["ask_sha256"], "parse": sub})
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    eff = kit.desk.draft(r, kit.desk.read_open(a), pending=[leaf])
    assert [(p["status"], p["reason"]) for p in eff["parts"]] == [("no_draft", "no_statement")]
    assert eff["body"] is None and eff["hisdays"] is None
    assert not os.path.exists(os.path.join(kit.dir, "check-in", "hisdays", f"{a}.json"))


def test_a_widening_in_the_decision_is_sent_at_its_precision(kit):
    """"add …?" on a card: a widening for this one answer rides with its decision."""
    kit.setup_person(intents={"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    assert kit.card(a)[0]["parts"][0]["reason"] == "policy_intent"
    w = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability",
                         {"person": kit.person, "intent": "availability", "contour": None,
                          "precision": "free_busy_day", "from_ask": a, "once": True, "void": False})
    (s, out), _ = _decide_with(kit, a, w)
    assert out["results"][0]["state"] == "queued", out
    _sender_ok(kit, a)
    assert kit.desk.view().widenings[kit.person][0]["once"] is True
    assert kit.desk.view().allowed(kit.person, "availability") == "none"      # nothing remembered for them


@pytest.mark.parametrize("body", [{"once": False}, {"once": True, "void": True}], ids=["remember", "void"])
def test_a_remember_is_refused_and_nothing_is_written(kit, body):
    """A circle is one level of access: "Remember for them" is gone, so a decision whose widening is not for this
    answer alone is refused before anything is queued or appended, and the card stays open."""
    kit.setup_person(intents={"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    import proto as P
    wide = {"person": kit.person, "intent": "availability", "contour": None, "precision": "free_busy_day",
            "from_ask": a, "once": True, "void": False}
    w = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability", {**wide, **body})
    eff = kit.desk.draft(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a), kit.desk.read_open(a),
                         pending=[dict(w, body=wide)])             # the body as "add …?" would draft it
    (s, out), _ = kit.decide(kit.decision_leaves(a, body_text=eff["body"]["text"], preview_text=eff["body"]["preview"],
                                                 extra={"widen": P.leaf_hash(w).hex()}) + [w])
    assert out["results"][0]["code"] == "not_once", out
    assert answers(kit, a) == [] and kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert not any(r.op == "policy.widen" for r in kit.owner.state().records["release"])


def test_a_remember_refused_where_it_appends_leaves_its_card_open_for_the_retry(kit):
    """A Remember (decide1 with its widen) checked just before a heads.accept from another device lands, and written
    after it: refused (409 `heads`) before anything is written (no statement but reads reaches the database, so nothing
    is written and undone either), so the card is still open, nothing is queued and no widen appended; the app's
    re-signed retry is queued with its widen and the senders take it."""
    import threading
    kit.setup_person(intents={"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    body = {"person": kit.person, "intent": "availability", "contour": None, "precision": "free_busy_day",
            "from_ask": a, "once": True, "void": False}
    real, inside, go = kit.desk._replay_check, threading.Event(), threading.Event()

    def paused(env, until):                              # after decide's own checks, before its writes
        real(env, until)
        if threading.current_thread().name == "remember" and not inside.is_set():
            inside.set()
            go.wait(10)
    kit.desk._replay_check = paused
    w = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability", body)
    got = {}
    t = threading.Thread(target=lambda: got.setdefault("first", _decide_with(kit, a, w)[0]), name="remember")
    t.start()
    assert inside.wait(10)
    _accept_now(kit)
    ran = []                                             # what the database is asked once the heads have moved
    kit.desk.db.c.set_trace_callback(ran.append)
    go.set()
    t.join(10)
    s, out = got["first"]
    wrote = [x for x in ran if not x.startswith("SELECT ")]
    assert (s, out["code"], wrote) == (409, "heads", []), out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert kit.desk.db.q("SELECT 1 FROM decisions WHERE ask=?", a) == [] and answers(kit, a) == []
    assert not any(r.op == "policy.widen" for r in kit.owner.state().records["release"])
    w = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability", body)
    (s, out), _ = _decide_with(kit, a, w)
    assert out["results"][0]["state"] == "queued", out
    assert any(x.startswith("INSERT OR REPLACE INTO decisions") for x in ran)      # the record does see a write
    _sender_ok(kit, a)


@pytest.mark.parametrize("op", ["policy.widen", "slot.accept"])
@pytest.mark.parametrize("fault", ["counter", "chain_refuses", "disk"])
def test_a_decision_whose_change_is_not_appended_leaves_its_card_open(kit, monkeypatch, op, fault):
    """A Remember or an accepted slot rides with its card's answer, all or nothing. A counter an earlier change used is
    refused before anything is written; an append the chains refuse, or a disk that fails under it, undoes the
    decision: the card open, nothing queued, released or left in clear, and the change on no chain. Signed again, it
    goes through."""
    import chains as CH
    import proto as P
    kit.setup_person(intents={"availability": "free_busy_day"} if op == "slot.accept" else {"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    out_dir = os.path.join(kit.desk.open_dir, "out")
    before = sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []

    def decide(**kw):
        if op == "policy.widen":
            leaf = kit.owner.change("release", op, f"widen:{kit.person}:availability", {
                "person": kit.person, "intent": "availability", "contour": None, "precision": "free_busy_day",
                "from_ask": a, "once": True, "void": False})
            content = {}
        else:
            h, row = CH.content_row(json.dumps({"start": "2027-01-21T10:00", "minutes": 30, "tz": "Europe/Lisbon"}))
            leaf, content = kit.owner.change("changes", op, f"slot:{a}", {"ask": a, "sha": h}), {h: P.dcbor_decode(row)}
        eff = kit.desk.draft(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a), kit.desk.read_open(a), pending=[leaf])
        extra = {"widen": P.leaf_hash(leaf).hex()} if op == "policy.widen" else None
        leaves = kit.decision_leaves(a, body_text=eff["body"]["text"], preview_text=eff["body"]["preview"],
                                     extra=extra) + [leaf]
        return kit.call("POST", "/v1/asks/decisions", {**kit.owner.sign(P.DECIDE_ONE, leaves, **kw), "content": content})

    if fault == "counter":
        used = kit.owner.state().records["release"][-1].env["ctr"]
        writes = []
        with monkeypatch.context() as m:
            m.setattr(D, "_decide_one", lambda *a, **kw: writes.append(a))
            s, out = decide(ctr=used)
        assert (s, out["code"], writes) == (409, "replay", []), out
    else:
        real = CH.write_atomic

        def fails(path, data, **kw):
            if f"{os.sep}log{os.sep}" in path and path.endswith(".cbor") and "content" not in path:
                raise OSError(28, "No space left on device") if fault == "disk" else CH.ChainError("refused")
            return real(path, data, **kw)
        with monkeypatch.context() as m:
            m.setattr(CH, "write_atomic", fails)
            if fault == "disk":
                with pytest.raises(OSError):
                    decide()
            else:
                s, out = decide()
                assert (s, out["code"]) == (422, "refused"), out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert answers(kit, a) == []
    for table, col in (("decisions", "ask"), ("released", "ask_id")):
        assert kit.desk.db.q(f"SELECT 1 FROM {table} WHERE {col}=?", a) == [], table
    assert (sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []) == before
    st = kit.owner.state()
    assert not any(r.op == op for c in P.CHAINS for r in st.records[c])
    s, out = decide()
    assert s == 200 and out["results"][0]["state"] == "queued", out
    assert [r["chain"] for r in out["applied"]["records"]] == ["release" if op == "policy.widen" else "changes"]


@pytest.mark.parametrize("wrong", ["unnamed", "another_person", "another_ask"])
def test_a_remember_is_the_widen_its_card_names_for_its_person_and_ask(kit, wrong):
    """As the senders check (wrong_widen): desk-core refuses a Remember its sender leaf does not name, or one for
    another person or ask, before anything is queued."""
    kit.setup_person(intents={"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    body = {"person": kit.person, "intent": "availability", "contour": None, "precision": "free_busy_day",
            "from_ask": a, "once": True, "void": False}
    body.update({"another_person": {"person": "pe_BBBBBBBB"}, "another_ask": {"from_ask": "ak_" + "B" * 16}}.get(
        wrong, {}))
    w = kit.owner.change("release", "policy.widen", f"widen:{body['person']}:availability", body)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    ok = dict(w, body=dict(body, person=kit.person, from_ask=a))
    eff = kit.desk.draft(r, kit.desk.read_open(a), pending=[ok])
    import proto as P
    extra = None if wrong == "unnamed" else {"widen": P.leaf_hash(w).hex()}
    leaves = kit.decision_leaves(a, body_text=eff["body"]["text"], preview_text=eff["body"]["preview"],
                                 extra=extra) + [w]
    (s, out), _ = kit.decide(leaves)
    assert out["results"][0]["code"] == "wrong_widen", out
    assert answers(kit, a) == []


def _undo(kit, a, **kw):
    return kit.call("POST", f"/v1/asks/{a}/undo", kit.signed([("release", "asks.undo", f"undo:{a}", {"ask": a})], **kw))


def _gate_says(kit, a, **b):
    s, out = kit.notice(b.pop("type"), a, **b)
    assert s == 200, out
    return out["state"]


def test_after_undo_the_ask_can_be_decided_again(kit):
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    s, out = _undo(kit, a)
    assert s == 200, out
    assert _gate_says(kit, a, type="undone") == "undone"
    assert kit.desk.read_open(a) is not None and kit.desk.load_card(a) is not None
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "queued", out


@pytest.mark.parametrize("says, state, ask", [
    ({"type": "undone"}, "undone", "open"), ({"type": "refused", "code": "gate_undone"}, "undone", "open"),
    ({"type": "refused", "code": "undone"}, "undone", "open"), ({"type": "refused", "code": "stale"}, "undone", "open"),
    ({"type": "sent"}, "sent", "decided")], ids=["undone", "gate_undone", "senders_undone", "stale", "sent"])
def test_an_undo_is_done_only_when_desk_gate_says_so(kit, says, state, ask):
    """desk-core holds it as `undoing` (nothing taken out of the released ledger yet) until desk-gate's one notice:
    taken back or refused for any reason (never sent again: that is what he asked for), or gone."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    s, out = _undo(kit, a)
    assert (s, out["decided"]["state"]) == (200, "undoing"), out
    assert kit.desk.db.one("SELECT COUNT(*) n FROM released")["n"] == 1 and len(answers(kit, a)) == 1
    assert _gate_says(kit, a, **says) == state
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == state
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == ask
    assert kit.desk.db.one("SELECT COUNT(*) n FROM released")["n"] == (1 if state == "sent" else 0)
    assert len(answers(kit, a)) <= 1                                               # nothing queued again
    assert not kit.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")
    s, out = _undo(kit, a)                                   # once more: taken for one that came back, not one that went
    assert s == (422 if state == "sent" else 200), out


@pytest.mark.parametrize("says", [{"type": "undone"}, {"type": "refused", "code": "gate_undone"},
                                  {"type": "refused", "code": "undone"}], ids=["undone", "gate_undone", "senders_undone"])
def test_an_undo_desk_gate_had_first_takes_the_answer_back_here_too(kit, says):
    """The app posts an undo on the direct path as well, and that one may be first: nothing is sent again, and the
    app's own post to desk-core is still taken (the chain needs the record)."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    assert _gate_says(kit, a, **says) == "undone"
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "undone"
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open" and len(answers(kit, a)) <= 1
    assert not kit.desk.db.q("SELECT 1 FROM events WHERE kind='changed'")
    s, out = _undo(kit, a)
    assert (s, out["decided"]["state"]) == (200, "undone") and kit.owner.state().records["release"][-1].op == "asks.undo"


def test_the_released_log_and_the_decision_take_the_time_desk_gate_drew(kit):
    """Also for one being taken back (he may read when it would have gone), never for one that has gone."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))

    def times():
        return (kit.desk.db.one("SELECT slot_at FROM decisions WHERE ask=?", a)["slot_at"],
                kit.desk.db.one("SELECT sent_at FROM released WHERE ask_id=?", a)["sent_at"])
    at = kit.slot_drawn(a)
    assert times() == (at, at)
    _undo(kit, a)
    at = kit.slot_drawn(a, after_ms=40 * 60_000)
    assert times() == (at, at)
    assert _gate_says(kit, a, type="sent") == "sent"
    assert _gate_says(kit, a, type="slot", slot_at=at + 1) == "unknown" and times()[0] == at


def test_an_answer_queued_again_has_no_time_until_desk_gate_draws_one(kit):
    """The time of the copy that did not leave is no one's: a re-issue and a lifted suspension start without one."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))

    def slot():
        d = kit.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", a)
        return d["state"], d["slot_at"]
    kit.slot_drawn(a)
    assert _gate_says(kit, a, type="refused", code="stale") == "reissued" and slot() == ("queued", None)
    kit.slot_drawn(a)
    _suspend(kit, True)
    assert _gate_says(kit, a, type="refused", code="asker_suspended") == "held" and slot()[0] == "suspended"
    _suspend(kit, False)
    assert slot() == ("queued", None)


def test_revoking_the_asker_ends_an_undo_still_waiting_for_desk_gate(kit):
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    _undo(kit, a)
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})]))
    assert s == 200, out
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "closed"


def test_an_undo_of_an_answer_held_for_a_suspended_asker_is_done_at_once(kit):
    """The senders refused and desk-core holds it: desk-gate has nothing to take back, so nothing to say."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    kit.desk.db.x("UPDATE decisions SET state='suspended' WHERE ask=?", a)
    s, out = _undo(kit, a)
    assert (s, out["decided"]["state"]) == (200, "undone"), out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


def test_an_undo_of_an_answer_desk_gate_has_called_sent_is_too_late(kit):
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    assert _gate_says(kit, a, type="sent") == "sent"
    s, out = _undo(kit, a)
    assert (s, out["code"]) == (422, "too_late")
    assert _gate_says(kit, a, type="undone") == "unknown"


@pytest.mark.parametrize("b", [{"type": "slot"}, {"type": "slot", "slot_at": "soon"}, {"type": "slot", "slot_at": True},
                               {"type": "slot", "slot_at": 0}, {"type": "slot", "slot_at": NOW, "x": 1},
                               {"type": "undone", "x": 1}, {"type": "undone", "C": None}, {"type": "sent", "C": "AB" * 32},
                               {"type": "sent", "x": 1}, {"type": "refused", "code": "stale", "x": 1}, {"type": "refused"},
                               {"type": "refused", "code": "stale", "C": "ab"}, {"type": "refused", "code": 7}])
def test_desk_gate_s_notices_have_one_shape(kit, b):
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    s, out = kit.notice(b["type"], a, **{k: v for k, v in b.items() if k != "type"})
    assert s == 400, out
    d = kit.desk.db.one("SELECT state, slot_at FROM decisions WHERE ask=?", a)
    assert (d["state"], d["slot_at"]) == ("queued", None)
    c = kit.commitment(a)
    for bad in ({"type": "slot", "ask": "ak_x", "slot_at": NOW, "C": c}, {"type": "undone", "ask": None, "C": c},
                {"type": "undone", "ask": a}, {"type": "sent", "ask": a}, {"type": "refused", "ask": a, "code": "stale"}):
        assert kit.call("POST", "/v1/inbound", bad, router=kit.gate)[0] == 400


@pytest.mark.parametrize("says", [{"type": "slot", "slot_at": NOW + 1}, {"type": "undone"}, {"type": "sent"},
                                  {"type": "refused", "code": "stale"}, {"type": "refused", "code": "gate_undone"}],
                         ids=["slot", "undone", "sent", "stale", "gate_undone"])
def test_a_notice_about_the_decision_before_changes_nothing(kit, says):
    """It is answered as done, so desk-gate stops sending it; the decision it names is the one before."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    old = kit.commitment(a)
    s, out = _undo(kit, a)
    assert _gate_says(kit, a, type="undone") == "undone"
    (s, r), _ = kit.decide(kit.decision_leaves(a), heads=out["applied"]["heads"])
    assert r["results"][0]["state"] == "queued" and kit.commitment(a) != old, r

    def all_of_it():
        return (kit.desk.db.one("SELECT * FROM decisions WHERE ask=?", a), kit.desk.db.q("SELECT * FROM released"),
                kit.desk.db.one("SELECT state FROM asks WHERE id=?", a), answers(kit, a))
    before = [list(x) if x is not None and not isinstance(x, list) else x for x in all_of_it()]
    assert _gate_says(kit, a, C=old, **says) == "unknown"
    assert [list(x) if x is not None and not isinstance(x, list) else x for x in all_of_it()] == before
    assert _gate_says(kit, a, **says) != "unknown"                      # the same words about this decision count


def test_an_automatic_answer_is_named_by_its_bound_object_and_the_owner_s_by_its_envelope(kit):
    a = ready_ask(kit)
    (_, signed) = kit.decide(kit.decision_leaves(a))
    (item,) = answers(kit, a)
    assert kit.commitment(a) == P.commitment(signed["env"]).hex() == P.item_commitment({**item, "rows": []})
    obj = {"v": 1, "k": "auto", "ask": a}
    auto = {"type": "auto", "ask": a, "bind": {"obj": obj, "sig": "x", "by": "desk-core"}}
    assert P.item_commitment(auto) == P.dhash(obj) != P.item_commitment({**auto, "bind": {"obj": {**obj, "ask": "b"}}})
    for bad in ({}, {"type": "auto"}, {"type": "auto", "bind": None}, {"type": "answer", "decision": {"env": {}}}, None):
        assert P.item_commitment(bad) is None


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


def test_an_answer_older_than_his_newest_change_waits_for_the_signers_and_goes_again_as_often_as_he_changes(kit):
    a = _older_than_his_change(kit)
    n = len(answers(kit, a))
    for i in range(D.MAX_REISSUES + 2):
        told = _told(kit, a)
        assert told == {"state": "queued", "slot_at": None, "waits_for": ["day-signer"],
                        "line": "Waiting for the calendar check"}
        S.tick(kit.desk)
        assert _gate_says(kit, a, type="refused", code="gate_heads_min") == "waiting"
        assert len(answers(kit, a)) == n + i                           # not again until a signer has run
        kit.release_run()
        S.tick(kit.desk)
        assert len(answers(kit, a)) == n + i + 1 and "waits_for" not in _told(kit, a)
        kit.slot_drawn(a)
        kit.budget("default", days_ask=21 + i)
        assert _gate_says(kit, a, type="refused", code="gate_heads_min") == "waiting"
    kit.release_run()
    assert _gate_says(kit, a, type="refused", code="gate_heads_min") == "reissued"      # the signers were faster
    for _ in range(D.MAX_REISSUES):                                    # and the three tries of a stale one are whole
        assert _gate_says(kit, a, type="refused", code="stale") == "reissued"
    assert _gate_says(kit, a, type="refused", code="stale") == "changed"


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


def test_an_undo_while_an_answer_waits_is_done_at_once_and_it_is_not_sent(kit):
    a = _older_than_his_change(kit)
    n = len(answers(kit, a))
    s, out = _undo(kit, a)
    assert s == 200 and out["decided"]["state"] == "undone" and "waits_for" not in out["decided"], out
    kit.release_run()
    S.tick(kit.desk)
    assert len(answers(kit, a)) == n


def test_an_answer_undone_meanwhile_is_not_sent_by_the_clock_that_read_it_before(kit):
    a = _older_than_his_change(kit)
    kit.release_run()
    d = kit.desk.db.one("SELECT * FROM decisions WHERE ask=?", a)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    prev = D.outbound_item(kit.desk, json.loads(d["payload"])["cursor"])
    card = kit.desk.load_card(a)[0]
    n = len(answers(kit, a))
    kit.desk.db.x("UPDATE decisions SET state='undoing' WHERE ask=?", a)
    assert D._with_newer_heads(kit.desk, r, d, card, prev, "gate_heads_min") == "unknown"
    assert len(answers(kit, a)) == n


def test_the_wait_ends_with_the_ask_and_he_hears_of_it(kit):
    a = _older_than_his_change(kit)
    kit.clock.t = kit.desk.db.one("SELECT expires_at FROM asks WHERE id=?", a)["expires_at"] + 1
    S.tick(kit.desk)
    S.tick(kit.desk)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "changed"
    assert [e["kind"] for e in kit.desk.events_after(0)].count("changed") == 1


@pytest.mark.parametrize("lost", ["card", "copy"])
def test_an_answer_that_waits_and_lost_its_texts_goes_back_to_him(kit, lost):
    """desk-open/ is not backed up: after a restore the card or the copy for desk-gate is gone, and the answer cannot
    be made again from newer rows. He hears that it did not leave; it never waits in silence for the ask's whole life."""
    a = _older_than_his_change(kit)
    if lost == "card":
        os.unlink(kit.desk._open_path(a)[:-5] + ".card.cbor")
    else:
        cur = json.loads(kit.desk.db.one("SELECT payload FROM decisions WHERE ask=?", a)["payload"])["cursor"]
        os.unlink(D._out_path(kit.desk, cur))
    S.tick(kit.desk)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "changed"
    assert [e["kind"] for e in kit.desk.events_after(0)].count("changed") == 1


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


def test_a_decision_must_have_seen_every_undo_of_its_ask(kit):
    """409 `heads`, as for a heads.accept, with the heads to sign at; nothing is spent, and another ask's undo asks
    for nothing. By the chain's order: a later clock does not help."""
    a = ready_ask(kit)
    old = dict(kit.owner.state().heads)
    kit.decide(kit.decision_leaves(a))
    s, out = _undo(kit, a)
    assert _gate_says(kit, a, type="undone") == "undone"
    (s, r), _ = kit.decide(kit.decision_leaves(a), heads=old, ts=NOW + 4 * 60_000)
    assert (s, r["code"]) == (409, "heads") and r["heads"] == out["applied"]["heads"], r
    assert r["seqs"]["release"] == kit.owner.state().seq("release")
    b = another_day(kit)
    (s, r), _ = kit.decide(kit.decision_leaves(b), heads=old)
    assert s == 200 and r["results"][0]["state"] == "queued", r
    (s, r), _ = kit.decide(kit.decision_leaves(a), heads=out["applied"]["heads"])
    assert r["results"][0]["state"] == "queued", r


def _waiting(kit, n: int) -> list:
    """Open asks with no row for their days: no draft."""
    asks = [kit.ask()[0] for _ in range(n)]
    kit.desk.process_pending()
    S.tick(kit.desk)
    for a in asks:
        card, _ = kit.card(a)
        assert card["body"] is None and card["parts"][0]["reason"] in ("stale", "beyond_calendar"), card["parts"]
    return asks


def test_a_card_that_waited_for_rows_is_drafted_when_they_come(kit):
    """Not the one he has begun to answer in his own words, nor one he has closed; and he is not pushed again."""
    kit.setup_person()
    waits, writes, gone = _waiting(kit, 3)
    assert kit.call("POST", "/v1/asks/dismiss", {"asks": [gone]})[0] == 200
    text = "I will tell you on Monday."
    s, out = kit.call("POST", f"/v1/asks/{writes}/check", {**kit.text_signed("draft.check", D.body_sha256(text)),
                                                           "text": text, "lang": "en"})
    assert s == 200, out
    was = kit.card(writes)[1]

    def pushes():                                             # but the digests', which come at their times
        return [tuple(e) for e in kit.desk.db.q("SELECT kind, dedupe FROM events WHERE kind != 'digest'")]
    pushed = pushes()
    kit.days(kit.person, "2027-01-20", 3)
    S.tick(kit.desk)
    card, _ = kit.card(waits)
    assert card["parts"][0]["status"] == "draft" and card["body"]["text"]
    assert kit.card(writes)[1] == was and kit.desk.load_card(gone)[0]["body"] is None     # declined: not drafted
    assert pushes() == pushed


def test_a_card_that_waited_for_his_name_is_drafted_when_he_gives_it(kit):
    kit.owner.commit("release", "owner.name", "owner.name", {"name": "", "lang": "en"})        # setup_person skips it
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    S.tick(kit.desk)
    assert kit.card(ask_id)[0]["body"] is None
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})]))
    assert s == 200, out
    S.tick(kit.desk)
    assert "Alex" in kit.card(ask_id)[0]["body"]["text"]


def test_a_card_that_still_cannot_be_drafted_keeps_its_reason_and_is_tried_once_a_run(kit, monkeypatch):
    kit.setup_person()
    (ask_id,) = _waiting(kit, 1)
    (was, sha), draft, drafted = kit.card(ask_id), kit.desk.draft, []

    def still_stale(r, *a, **kw):                             # a trip's row is missing, say
        drafted.append(r["id"])
        return {**draft(r, *a, **kw), **{k: was[k] for k in ("parts", "body", "ready_reason")}}
    monkeypatch.setattr(kit.desk, "draft", still_stale)
    kit.days(kit.person, "2027-01-20", 3)
    for runs in (1, 2):
        for _ in range(3):
            S.tick(kit.desk)
        assert drafted == [ask_id] * runs and kit.card(ask_id) == (was, sha)
        kit.release_run()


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


@pytest.mark.parametrize("was, now", [("free_busy_day", "segments"), ("segments", "free_busy_day")])
def test_a_circle_changed_under_an_open_ask_leaves_no_card_without_a_draft(kit, was, now):
    """The day signer's rows say less, or more, than the circle may hear now, so the card drafted at once has no
    draft. The signer's next run brings it back within a tick, not at the next digest."""
    ask_id = _ready(kit, was)
    _change_circle(kit, {"availability": now})
    S.tick(kit.desk)
    assert kit.card(ask_id)[0]["body"] is None
    kit.release_run()
    S.tick(kit.desk)                                          # the draft, and a request for its flag statement
    kit.release_run()
    S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert card["body"] and card["parts"][0]["precision"] == now, card["parts"]
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out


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


def test_a_card_is_drafted_again_before_its_flag_statement_ends(kit):
    """Statements hold two hours, and a new one comes every 15 minutes: the card takes a new one near its end, once,
    and only then (also a peer card, which carries a flag statement alone). The one he is writing on stays while he is:
    a text at the draft check half an hour ago, checked or not, is no reason any more."""
    kit.owner.commit("changes", "settings.set", "settings:digest", {"key": "digest", "value": {"times": ["23:00"]}})
    ask_id, peer_id, writes = _ready(kit), _peer_ask(kit), kit.ask()[0]
    kit.desk.process_pending()
    S.tick(kit.desk)
    (card, was), (peer_card, peer_was) = kit.card(ask_id), kit.card(peer_id)
    other, old = kit.card(writes)[1], kit.decision_leaves(ask_id)
    assert kit.card(writes)[0]["flag"]
    _later(kit, 80)
    assert kit.card(ask_id)[1] == was and kit.card(peer_id)[1] == peer_was
    text = "I will tell you on Monday."
    s, out = kit.call("POST", f"/v1/asks/{writes}/check", {**kit.text_signed("draft.check", D.body_sha256(text)),
                                                           "text": text, "lang": "en"})
    assert s == 200, out
    _later(kit, 15)
    (new, sha), (peer_new, peer_sha) = kit.card(ask_id), kit.card(peer_id)
    assert sha != was and new["flag"]["obj"]["not_after"] == card["flag"]["obj"]["not_after"] + 95 * 60_000
    assert peer_sha != peer_was \
        and peer_new["flag"]["obj"]["not_after"] == peer_card["flag"]["obj"]["not_after"] + 95 * 60_000
    S.tick(kit.desk)
    assert kit.card(ask_id)[1] == sha and kit.card(peer_id)[1] == peer_sha and kit.card(writes)[1] == other
    _later(kit, 16)
    again = kit.card(writes)
    assert again[1] != other and again[0]["flag"]["obj"]["not_after"] > kit.clock.t + core_desk.RENEW_MS
    assert kit.card(ask_id)[1] == sha and kit.card(peer_id)[1] == peer_sha
    (s, out), _ = kit.decide(old)                             # signed over the card he had open
    assert (out["results"][0]["state"], out["results"][0]["code"]) == ("changed", "stale_card"), out
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out


def test_a_text_that_comes_while_the_cards_are_drafted_again_keeps_its_card(kit, monkeypatch):
    """He sends his own words just as the pass reaches his card: the card he wrote them over stays."""
    kit.setup_person()
    (ask_id,) = _waiting(kit, 1)
    was, there = kit.card(ask_id)[1], kit.desk._there

    def he_writes(*a):
        kit.desk.db.x("INSERT INTO checks(ask, state, at) VALUES(?,'checking',?)", ask_id, kit.clock.t)
        return there(*a)
    monkeypatch.setattr(kit.desk, "_there", he_writes)
    kit.days(kit.person, "2027-01-20", 3)
    S.tick(kit.desk)
    assert kit.desk.db.one("SELECT 1 FROM checks WHERE ask=?", ask_id) and kit.card(ask_id)[1] == was


def test_a_card_whose_rows_ended_says_that_it_waits_for_the_day_signer(kit):
    """The day signer has stopped. The card is not touched until he answers it; then it has no draft any more."""
    kit.owner.commit("changes", "settings.set", "settings:digest", {"key": "digest", "value": {"times": ["23:00"]}})
    ask_id, peer_id = _ready(kit), _peer_ask(kit)

    def listed(aid=ask_id):
        s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
        (x,) = [c for c in out["cards"] if c["card"]["obj"]["ask"] == aid]
        return x["card_sha256"], "day-signer" in x["waits_for"], x["waits_line"] == "Waiting for the calendar check"
    was, peer_was = kit.card(ask_id)[1], kit.card(peer_id)[1]
    assert listed() == (was, False, False) and listed(peer_id) == (peer_was, False, False)
    _later(kit, 95, signer=False)
    assert listed() == (was, False, False) and listed(peer_id) == (peer_was, False, False), \
        "drafted again with no later statement"
    _later(kit, 85, signer=False)
    assert listed() == (was, True, True) and listed(peer_id) == (peer_was, True, True)
    marks = os.path.join(kit.dir, "marks", "day-signer")
    os.rename(marks, marks + ".away")
    assert listed() == (was, True, True), "its marks are gone too, and the line names another"
    os.rename(marks + ".away", marks)
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "changed", out
    assert (kit.card(ask_id)[0]["body"], kit.card(ask_id)[0]["ready_reason"]) == (None, "stale")
    assert listed()[1:] == (True, True)
    kit.days(kit.person, "2027-01-20", 3)
    S.tick(kit.desk)
    assert kit.card(ask_id)[0]["body"] and not listed()[1]


def test_a_permission_taken_away_takes_the_draft_with_it(kit):
    """The card he had open offered the day; after the change neither the old card nor the new one does. The circle
    still shares something (his statements): one that shares nothing at all is a block, whose card has no parts."""
    ask_id = _ready(kit)
    old = kit.decision_leaves(ask_id)
    _change_circle(kit, {"availability": "none", "status": "quotable"})
    for _ in range(2):
        (s, out), _s = kit.decide(old)
        assert (out["results"][0]["state"], out["results"][0]["code"]) == ("changed", "stale_card"), out
        kit.release_run()
        S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert card["body"] is None and card["parts"][0]["rows"] == [] and card["flag"] is None
    assert card["parts"][0]["reason"] in ("policy_intent", "policy_precision") and answers(kit, ask_id) == []


def test_a_card_whose_days_have_no_row_waits_for_them(kit, monkeypatch):
    """The signer ran, but its calendar ends before the days asked about: nothing this card wants has come."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-17", 1)
    (ask_id,) = _waiting(kit, 1)
    assert kit.card(ask_id)[0]["parts"][0]["range"] == {"from": "2027-01-20", "to": "2027-01-22"}
    monkeypatch.setattr(kit.desk, "draft", lambda *a, **kw: pytest.fail("no row of its days is there"))
    kit.release_run()
    S.tick(kit.desk)
    monkeypatch.undo()
    kit.days(kit.person, "2027-01-20", 3)
    S.tick(kit.desk)
    assert kit.card(ask_id)[0]["body"] is not None


def test_only_so_many_cards_are_drafted_again_in_one_pass(kit):
    kit.setup_person()
    asks = sorted(_waiting(kit, 3))                           # received at one moment: then by id
    kit.days(kit.person, "2027-01-20", 3)
    assert kit.desk.redraft_waiting(at_most=2) == 2
    assert [kit.card(a)[0]["body"] is not None for a in asks] == [True, True, False]
    assert kit.desk.redraft_waiting(at_most=2) == 1 and kit.card(asks[2])[0]["body"] is not None
    assert kit.desk.redraft_waiting() == 0


def test_the_ledger_records_what_the_body_tells(kit):
    """An Adjust that keeps one day records that day only; a polite no records nothing (the person is still asking
    for the first time)."""
    first, a = first_then_another(kit, day_range=("2027-01-20", "2027-01-22"))
    card, _ = kit.card(a)
    mat = D.material(kit.desk, None, kit.desk.read_open(a), card)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    adjust = [{"n": 0, "range": {"from": "2027-01-21", "to": "2027-01-21"}}]
    b = kit.desk.render_body(mat["parse"], adjust, mat["policy"], mat["quotes"], mat["first_day"], mat["rows"],
                             mat["rel"], r)
    (s, out), _ = kit.decide(kit.decision_leaves(a, body_text=b["text"], preview_text=b["preview"],
                                                 extra={"parts": adjust}))
    assert out["results"][0]["state"] == "queued", out
    (row,) = kit.desk.db.q("SELECT row_ids, values_json FROM released WHERE ask_id=?", a)
    assert json.loads(row["values_json"])["days"] == {"2027-01-21": "busy"}
    assert json.loads(row["row_ids"]) == [f"d:{kit.person}:2027-01-21"]
    assert _decided_audit(kit, a) == {"do": "template", "body": b["text"]}          # as adjusted, not the draft
    assert b["text"] != card["body"]["text"]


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

def test_change_leaves_and_owner_words_ride_only_under_decide1(kit):
    """No reader can count a batch through the padding, so asks.decide (a batch, even of one card) takes plain
    decisions only; one card's decision with a change leaf or the owner's own words is asks.decide1."""
    import proto as P
    a = ready_ask(kit)
    w = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability",
                         {"person": kit.person, "intent": "availability", "contour": None,
                          "precision": "free_busy_day", "from_ask": a, "once": False, "void": False})
    (s, out), _ = kit.decide(kit.decision_leaves(a) + [w], op=P.DECIDE_BATCH)
    assert s == 422 and out["code"] == "batch_change", out
    canon = "Sorry, I am away then."
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=canon, extra={"body": {"text": canon}}),
                             op=P.DECIDE_BATCH)
    assert out["results"][0]["code"] == "owner_in_batch", out
    b = another_day(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(a) + kit.decision_leaves(b), op=P.DECIDE_ONE)
    assert s == 400 and out["code"] == "bad_envelope", out
    (s, out), _ = kit.decide(kit.decision_leaves(a) + kit.decision_leaves(b))      # the batch op: both go
    assert [x["state"] for x in out["results"]] == ["queued", "queued"], out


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


@pytest.mark.parametrize("page", [
    lambda pl: pl.update(to=dict(pl["to"], person="pe_BBBBBBBB")),
    lambda pl: pl.update(heads_approvers="00" * 32),
    lambda pl: pl.update(ask="ak_" + "B" * 16),
    lambda pl: pl.pop("ask"),
    lambda pl: pl.update(extra="x"),
], ids=["to", "heads_approvers", "another_ask", "no_ask", "unknown_field"])
def test_the_page_leaf_binds_the_recipient_and_the_approvers_head(kit, page):
    """What the asker page shows is bound to what the sender sends: the page's recipient, its ask (PROTOCOL §3:
    the answer is bound to its ask) and the approver head it was signed under must be the sender leaf's and the
    envelope's, and the page leaf has exactly its fields."""
    a = ready_ask(kit)
    r = _result(kit, _leaves(kit, a, page=page))
    assert (r["ask"], r["state"], r["code"]) == (a, "refused", "bad_leaf")
    assert _result(kit, _leaves(kit, a))["state"] == "queued"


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


def test_two_decisions_for_one_ask_at_once_queue_one(kit):
    """Two devices decide the same card at once: the person's lock keeps the second's checks until the first has
    written, so it finds the ask decided (refused `decided`) and only one answer is queued."""
    import threading
    a = ready_ask(kit)
    one, two = kit.decision_leaves(a), kit.decision_leaves(a)
    real, inside, go = kit.desk.load_card, threading.Event(), threading.Event()

    def paused(ask_id):
        if threading.current_thread().name == "first" and not inside.is_set():
            inside.set()
            go.wait(10)
        return real(ask_id)
    kit.desk.load_card = paused
    got = {}
    first = threading.Thread(target=lambda: got.setdefault("first", kit.decide(one)[0]), name="first")
    first.start()
    assert inside.wait(10)                               # past its checks, before its writes
    second = threading.Thread(target=lambda: got.setdefault("second", kit.decide(two)[0]), name="second")
    second.start()
    second.join(0.5)
    assert second.is_alive()                             # waiting on the person's lock
    go.set()
    first.join(10)
    second.join(10)
    states = sorted(x[1]["results"][0]["state"] for x in got.values())
    assert states == ["queued", "refused"], got
    assert got["second"][1]["results"][0]["code"] == "decided", got
    assert len(kit.desk.db.q("SELECT 1 FROM decisions WHERE ask=?", a)) == 1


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
    readers = ("day-signer", "desk-export", "draft-check")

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


def test_a_decision_signed_before_its_ask_expired_and_sent_after_is_refused(kit):
    """The ask's expiry is judged at desk-core's clock when the decision arrives, not at the signed ts."""
    import proto as P
    a = ready_ask(kit)
    kit.desk.db.x("UPDATE asks SET expires_at=? WHERE id=?", kit.clock() + 1000, a)
    signed = kit.owner.sign(P.DECIDE_ONE, kit.decision_leaves(a), ts=kit.clock())
    kit.clock.t += 2000
    s, out = kit.call("POST", "/v1/asks/decisions", signed)
    assert (s, out["results"][0]["state"], out["results"][0]["code"]) == (200, "refused", "expired"), out
    assert answers(kit, a) == []


def test_a_decision_by_a_key_revoked_after_it_was_signed_is_refused(kit):
    """The signer's key is judged when the decision arrives: one signed by a device the phone revokes before it is
    posted is refused (403), whatever key was valid at its ts."""
    import proto as P
    a = ready_ask(kit)
    mac = P.new_key()
    kid = P.key_id(P.pub_of(mac))
    s, out = kit.call("POST", "/v1/approvers", kit.signed([
        ("approvers", "approver.add", f"approver:{kid}", {"key": kid, "pub": P.pub_of(mac), "kind": "hardware"})]))
    assert s == 200, out
    signed = kit.owner.sign(P.DECIDE_ONE, kit.decision_leaves(a), key=mac, ts=kit.clock())
    s, out = kit.call("DELETE", f"/v1/approvers/{kid}", kit.signed([
        ("approvers", "approver.revoke", f"approver:{kid}", {"key": kid})]))
    assert s == 200, out
    s, out = kit.call("POST", "/v1/asks/decisions", signed)
    assert (s, out["code"]) == (403, "not_approver"), out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


def test_an_ask_past_its_life_is_never_decided(kit):
    a = ready_ask(kit)
    kit.desk.db.x("UPDATE asks SET expires_at=? WHERE id=?", kit.clock(), a)     # the sweep has not run yet
    assert _result(kit, _leaves(kit, a))["code"] == "expired"
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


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


def test_a_blocking_card_never_goes_in_a_batch(kit, monkeypatch):
    first, a = first_then_another(kit)
    b = another_day(kit, day="2027-01-21", text="And on the 21st?")
    _blocking(kit, monkeypatch, a)
    (s, out), _ = kit.decide(kit.decision_leaves(a) + kit.decision_leaves(b))
    assert s == 200, out
    assert [(r["ask"], r["state"], r["code"]) for r in out["results"]] == [
        (a, "refused", "blocking_in_batch"), (b, "queued", None)]


def test_a_blocking_card_goes_only_flagged(kit, monkeypatch):
    a = ready_ask(kit)
    _blocking(kit, monkeypatch, a)
    assert _result(kit, _leaves(kit, a))["code"] == "flagged"
    assert _result(kit, _leaves(kit, a, extra={"flagged": True}))["state"] == "queued"


def test_a_calendar_that_goes_missing_takes_every_card_out_of_a_batch(kit):
    """scripts/desk-inputs.py names a calendar that could not be read and the real day signer flags every range for it:
    one card was drafted before, one after. Neither leaves in a batch; alone, only under its warning."""
    kit.flags_wait = True                              # each card's flag comes with kit.flag
    kit.setup_person()
    kit.days(kit.person, "2027-01-16", 10, "free")
    path = os.path.join(kit.dir, "calendar", "calendars.json")
    with open(path, encoding="utf-8") as f:
        meta = json.load(f)
    asks = []
    for day, missing in (("2027-01-20", []), ("2027-01-21", [{"id": "personal/Work", "until": kit.clock() + 86400_000}])):
        with open(path, "w", encoding="utf-8") as f:
            json.dump({**meta, "missing": missing}, f)
        kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": day, "to": day})])
        a, s, out = kit.ask(text=f"Is Alex free on {day}?")
        kit.desk.process_pending()
        kit.flag(kit.person, {"from": day, "to": day})
        assert kit.desk.refresh_flags() == 1
        asks.append(a)
    before, after = asks
    assert [any(r["blocking"] for r in kit.card(a)[0]["risk"]) for a in asks] == [False, True]
    (s, out), _ = kit.decide(kit.decision_leaves(after) + kit.decision_leaves(before))
    assert s == 200 and [(r["ask"], r["code"]) for r in out["results"]] == [
        (after, "blocking_in_batch"), (before, "changed")], out
    assert any(r["blocking"] for r in kit.card(before)[0]["risk"]) and not answers(kit, before)     # drafted again, flagged
    (s, out), _ = kit.decide(kit.decision_leaves(after) + kit.decision_leaves(before))
    assert [r["code"] for r in out["results"]] == ["blocking_in_batch"] * 2
    assert _result(kit, _leaves(kit, after))["code"] == "flagged"
    assert _result(kit, _leaves(kit, after, extra={"flagged": True}))["state"] == "queued"


def _checked(kit, a, text, cls):
    """An owner body checked by draft-check with verdict `cls`; the verdict's hash for the leaf."""
    import os

    import chains as CH
    import compkey
    import proto as P
    sha = P.dhash({"text": text})
    s, out = kit.call("POST", f"/v1/asks/{a}/check", {**kit.text_signed("draft.check", sha), "text": text})
    assert s == 200, out
    verdict = {"v": 1, "k": "verdict", "body_sha256": sha, "class": cls, "detail": "", "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    kit.call("GET", f"/v1/asks/{a}/check")
    return P.dhash(verdict)


def test_an_owner_body_is_the_one_the_leaves_hash(kit):
    """The checked text rides in the sender leaf; its hash must be the one the page and sender leaves bind."""
    a = ready_ask(kit)
    text = "Sorry, I'm away then."
    check = _checked(kit, a, text, "proceed")
    other = {"body": {"text": text}, "check": check}
    assert _result(kit, _leaves(kit, a, kind="owner", body_text="Yes, I'm free then.", extra=other))["code"] == \
        "bad_leaf"
    assert _result(kit, _leaves(kit, a, kind="owner", body_text=text, extra=other))["state"] == "queued"


def test_a_failed_check_never_sends_even_confirmed(kit):
    a = ready_ask(kit)
    text = "Sorry, I'm away then."
    check = _checked(kit, a, text, "failed")
    extra = {"body": {"text": text}, "check": check, "second": True}
    assert _result(kit, _leaves(kit, a, kind="owner", body_text=text, extra=extra))["state"] == "refused"


def test_a_template_decision_binds_the_owners_preview_too(kit):
    a = ready_ask(kit)
    card, _ = kit.card(a)
    assert _result(kit, _leaves(kit, a, preview_text=card["body"]["preview"] + " "))["code"] == "bad_body"
    assert _result(kit, _leaves(kit, a))["state"] == "queued"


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


def test_a_suspension_holds_the_answer_and_nothing_else(kit):
    """§9.1: the ask still arrives and is parsed and drafted; its card is held ("suspended"), the owner's decision is
    refused, and lifting the suspension drafts it again so it can go."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    _suspend(kit, True)
    a, s, out = kit.ask()
    assert s == 200, out
    kit.desk.process_pending()
    card, _ = kit.card(a)
    assert card["parse"] is not None and card["ready_reason"] == "suspended"
    assert kit.desk.view().device_state(kit.asker, kit.desk.db.one("SELECT cred_sha FROM asks WHERE id=?", a)[
        "cred_sha"]) == "confirmed"                                    # the device stays confirmed
    assert card["body"] is None                                        # held: no draft to send
    held = kit.decision_leaves(a, body_text="Alex is busy on Wed 20 Jan.", preview_text="Alex is busy on Wed 20 Jan.")
    assert kit.decide(held)[0][1]["results"][0]["code"] == D.SUSPENDED == "asker_suspended"
    assert answers(kit, a) == []
    _suspend(kit, False)
    assert kit.card(a)[0]["ready_reason"] != "suspended"               # drafted again on the lift
    assert kit.decide(kit.decision_leaves(a))[0][1]["results"][0]["state"] == "queued"


def test_the_digest_groups_cards_by_the_shared_table(kit):
    """frontdesk/vectors/digest_groups.json is the one grouping of ready_reason: the digest's counts and lines use it,
    and so do the apps' Asks row. A first answer is to review, not "your own answer"; a suspended card is held."""
    a = ready_ask(kit)

    def digest():
        s, out = kit.call("GET", "/v1/asks/digest")
        assert s == 200, out
        return out
    out = digest()
    assert kit.card(a)[0]["ready_reason"] == "first_ask"
    assert out["counts"] == {"ready": 0, "no_draft": 0, "review": 1, "held": 0, "expiring": 0}
    assert [x["id"] for x in out["lines"]] == ["review"] and out["lines"][0]["text"] == "1 to review"
    (s, r), _ = kit.decide(kit.decision_leaves(a))
    assert r["results"][0]["state"] == "queued", r
    b = another_day(kit)
    kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": "2027-01-21", "to": "2027-01-21"})])
    c, s, r = kit.ask(text="Please answer this one yourself.", owner_only=True)
    assert s == 200, r
    kit.desk.process_pending()
    assert [kit.card(x)[0]["ready_reason"] for x in (b, c)] == ["ready", "owner_only"]
    out = digest()
    assert out["ready"] == [kit.card(b)[0]["id"]]
    assert out["counts"] == {"ready": 1, "no_draft": 1, "review": 0, "held": 0, "expiring": 0}
    assert [x["text"] for x in out["lines"]] == ["1 needs your own answer"]
    _suspend(kit, True)
    assert [kit.card(x)[0]["ready_reason"] for x in (b, c)] == ["suspended", "suspended"]
    out = digest()
    assert out["ready"] == [] and out["counts"] == {"ready": 0, "no_draft": 0, "review": 0, "held": 2, "expiring": 0}
    assert [x["text"] for x in out["lines"]] == ["2 are held"]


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


# the circle editor's words (a circle, a person, a part's kind), agreed with the apps; {circles} is the app's list of
# circle names, {n} a count
CIRCLE_EDITOR = ("circle.alsoIn", "circle.blocked.hint", "circle.blocks", "circle.count#", "circle.empty",
                 "part.kind", "person.", "members.edit")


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
        "part.kind": "What it is", "part.kind.interests": "A hobby", "part.kind.none": "Not set",
        "part.kind.none.line": "Not set: Suslik proposes no circle for it",
        "part.kind.personal_life": "Personal life", "part.kind.unsigned": "Confirm this part's name first",
        "part.kind.work": "A job",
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
        "part.kind": "Что это", "part.kind.interests": "Увлечение", "part.kind.none": "Не указано",
        "part.kind.none.line": "Не указано: Суслик не предлагает для неё круг",
        "part.kind.personal_life": "Личная жизнь", "part.kind.unsigned": "Сначала подтвердите название этой части",
        "part.kind.work": "Работа",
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
    assert len(blocked) == 40, sorted(blocked)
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


def test_no_automatic_answer_goes_to_a_suspended_asker(kit):
    import os
    first, a = first_then_another(kit)
    auto_on(kit)
    _suspend(kit, True)
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert not os.path.exists(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"))
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


def test_a_sender_finding_the_asker_suspended_holds_the_answer_until_the_lift(kit):
    """The race: queued, then suspended before the senders took it. Their asker_suspended is a hold, not a void:
    the owner's signed decision waits and goes once he lifts the suspension."""
    a = ready_ask(kit)
    kit.decide(kit.decision_leaves(a))
    (before,) = answers(kit, a)
    _suspend(kit, True)
    s, out = kit.notice("refused", a, code=D.SUSPENDED)
    assert (s, out["state"]) == (200, "held"), out
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "suspended"
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "decided"
    _suspend(kit, False)
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] == "queued"
    after = answers(kit, a)
    assert after and after[-1]["decision"] == before["decision"]       # the same owner-signed decision, again


# -- the first-answer proof an automatic answer carries (`approved`, PROTOCOL.md §10)

def _approved_of(dec):
    return {k: dec[k] for k in ("C", "env", "sender", "sig")}


@pytest.mark.parametrize("newer", ["send", "refusal"])
def test_an_automatic_answer_carries_the_newest_send_the_owner_signed_to_that_person(kit, newer):
    """`approved` is item.decision without its page leaf: the owner's newest signed send to this person, never a
    refusal however new, the same object in check-in/auto and in what desk-gate gets, and never inside the bind."""
    import os
    first, second = first_then_another(kit)
    (older,) = answers(kit, first)
    kit.clock.t = NOW + 60_000
    if newer == "send":
        (s, out), _ = kit.decide(kit.decision_leaves(second))
    else:
        rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", second))
        (s, out), _ = kit.decide(kit.decision_leaves(second, kind="refusal", body_text=rb["text"],
                                                     preview_text=rb["preview"]))
    assert out["results"][0]["state"] == "queued", out
    (newest,) = answers(kit, second)
    kit.days(kit.person, "2027-01-20", 5)
    b = another_day(kit, day="2027-01-23", text="And on the 23rd?")
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [b]
    with open(os.path.join(kit.dir, "check-in", "auto", f"{b}.json"), encoding="utf-8") as f:
        got = json.load(f)
    want = newest if newer == "send" else older
    assert got["item"]["approved"] == _approved_of(want["decision"])
    assert "approved" not in got["bind"]["obj"]
    kit.cosign()
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    (it,) = [i["item"] for i in ob["items"] if i["item"].get("ask") == b]
    assert it["approved"] == got["item"]["approved"]
    assert set(it) == {"type", "ask", "switches", "rows", "manifest", "flag", "hisdays", "parse", "slot_at", "approved",
                       "bind", "cosig", "draft", "verdict"}


def _send_owner_words(kit, a, canon):
    """The owner answers ask `a` in his own words, checked by draft-check first."""
    import os
    import compkey
    import chains as CH
    import proto as P
    sha = P.dhash({"text": canon})
    kit.call("POST", f"/v1/asks/{a}/check", {**kit.text_signed("draft.check", sha), "text": canon})
    verdict = {"v": 1, "k": "verdict", "body_sha256": sha, "class": "proceed", "detail": "", "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    S.tick(kit.desk)
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=canon,
                                                 extra={"body": {"text": canon}, "check": P.dhash(verdict)}))
    assert out["results"][0]["state"] == "queued", out


def test_a_person_whose_only_sends_carry_owner_words_gets_no_automatic_answer(kit):
    """The proof never keeps the owner's own words (§7.6): a person whose every send carried an added sentence has no
    proof, so the next answer falls back with no_approval; one planted on disk is refused all the same. The proofs
    sit under desk-open/, which the backup excludes."""
    import os

    import compkey
    import chains as CH
    import core_decide as DD
    import proto as P
    a = ready_ask(kit)
    _send_owner_words(kit, a, "Sorry, I am away with Jordan Placeholder then.")
    (it,) = answers(kit, a)
    path = DD._approval_path(kit.desk, kit.person)
    assert not os.path.exists(path) and DD.load_approval(kit.desk, kit.person) is None
    assert os.path.commonpath([path, kit.desk.open_dir]) == kit.desk.open_dir    # under desk-open/: never backed up
    dec = it["decision"]
    for kind in ("template", "owner"):                                 # a template with an added sentence too
        sender = dict(dec["sender"], leaf=dict(dec["sender"]["leaf"], kind=kind))
        CH.write_atomic(path, json.dumps({"C": dec["C"], "env": dec["env"], "sender": sender,
                                          "sig": dec["sig"]}).encode())
        assert DD.load_approval(kit.desk, kit.person) is None, kind    # planted: still not a proof (the last stays)
    second = another_day(kit)
    card = kit.card(second)[0]
    assert card["ready"] is False and card["ready_reason"] == "no_approval"     # §8.4: and the card says why
    auto_on(kit)
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", second)["state"] == "open"
    assert opened_summary(kit)["fell_back"] == [{"ask": second, "person": kit.person, "reason": "no_approval"}]
    root = os.path.join(os.path.dirname(__file__), "..", "frontdesk")
    with open(os.path.join(root, "core_words.json"), encoding="utf-8") as f:
        core = json.load(f)
    with open(os.path.join(root, "vectors", "words.json"), encoding="utf-8") as f:
        apps = json.load(f)["langs"]
    for lang in ("en", "ru"):                                           # one line, the same wherever it is read
        line = core[lang]["reason.no_approval"]
        assert "{person}" not in line and apps[lang]["ready.no_approval"] == apps[lang]["reason.no_approval"] == line
    assert core["en"]["reason.no_approval"] == "Automatic answers start after you answer them once."
    third = another_day(kit, day="2027-01-21", text="And on the 21st?")  # one standard answer, and it is ready
    (s, out), _ = kit.decide(kit.decision_leaves(third))
    assert out["results"][0]["state"] == "queued", out
    assert DD.load_approval(kit.desk, kit.person) is not None
    assert kit.card(second)[0]["ready_reason"] != "no_approval"


def test_a_first_standard_answer_redrafts_only_the_cards_waiting_on_it(kit):
    """Sending a no_approval card's template is the proof; the person's other open cards that were not waiting on it
    keep the card the owner may be about to sign."""
    import core_decide as DD
    a = ready_ask(kit)
    _send_owner_words(kit, a, "Sorry, I am away then.")
    kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": "2027-01-21", "to": "2027-01-21"})])
    mine, s, out = kit.ask(text="Answer this one yourself, please.", owner_only=True)
    assert s == 200, out
    kit.desk.process_pending()
    second = another_day(kit)
    assert kit.card(second)[0]["ready_reason"] == "no_approval"
    before = kit.card(mine)[0]
    assert before["ready_reason"] == "owner_only"
    (s, out), _ = kit.decide(kit.decision_leaves(second))
    assert out["results"][0]["state"] == "queued", out
    assert DD.load_approval(kit.desk, kit.person) is not None
    assert kit.card(mine)[0]["id"] == before["id"]


def test_no_proof_for_this_person_means_no_automatic_answer(kit):
    """Another person's decision is never the proof, and with none for this person the answer is a card."""
    import os

    import core_decide as DD
    first, a = first_then_another(kit)
    path = DD._approval_path(kit.desk, kit.person)
    mine = DD.load_approval(kit.desk, kit.person)
    assert mine is not None and mine["sender"]["leaf"]["to"]["person"] == kit.person
    os.rename(path, DD._approval_path(kit.desk, "pe_BBBBBBBB"))       # someone else's proof
    assert DD.load_approval(kit.desk, "pe_BBBBBBBB") is None
    with open(DD._approval_path(kit.desk, kit.person), "w", encoding="utf-8") as f:
        json.dump(mine | {"sender": dict(mine["sender"], leaf=dict(
            mine["sender"]["leaf"], to=dict(mine["sender"]["leaf"]["to"], person="pe_BBBBBBBB")))}, f)
    assert DD.load_approval(kit.desk, kit.person) is None              # a proof addressed to another person
    auto_on(kit)
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"
    assert not os.path.exists(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"))


# -- the words commit: an own text the draft check held, a passkey that may have been copied, words without names

def _own_text_checked(kit, a, cls, text="Sorry, I'm away then."):
    import os

    import chains as CH
    import compkey
    import proto as P
    sha = P.dhash({"text": text})
    s, out = kit.call("POST", f"/v1/asks/{a}/check", {**kit.text_signed("draft.check", sha), "text": text})
    assert s == 200 and out["state"] == "checking", out
    verdict = {"v": 1, "k": "verdict", "body_sha256": sha, "class": cls, "detail": "", "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", verdict)).encode())
    s, out = kit.call("GET", f"/v1/asks/{a}/check")
    assert out["state"] == "done" and out["verdict"]["obj"]["class"] == cls, out


def test_an_own_text_the_draft_check_held_holds_its_card(kit):
    """A card whose own text the draft check held reads check_held (counted as held, not ready) until the owner
    confirms it again or writes another text; a text the check let through leaves the card as it was."""
    a = ready_ask(kit)
    (s, r), _ = kit.decide(kit.decision_leaves(a))                          # the first answer: a template proof
    assert r["results"][0]["state"] == "queued", r
    b = another_day(kit)
    assert kit.card(b)[0]["ready_reason"] == "ready"
    _own_text_checked(kit, b, "proceed")
    assert kit.card(b)[0]["ready_reason"] == "ready"
    _own_text_checked(kit, b, "held", "Not that week, sorry.")
    card = kit.card(b)[0]
    assert (card["ready_reason"], card["ready"]) == ("check_held", False)
    s, out = kit.call("GET", "/v1/asks/digest")
    assert out["ready"] == [] and out["counts"]["held"] == 1 and out["counts"]["ready"] == 0, out
    import proto as P
    s, out = kit.call("POST", f"/v1/asks/{b}/check", {**kit.text_signed("draft.check", P.dhash({"text": "Yes."})),
                                                      "text": "Yes."})
    assert s == 200 and kit.card(b)[0]["ready_reason"] == "ready"           # another text: checking, not held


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


def test_an_automatic_answers_summary_row_carries_the_owners_preview(kit):
    """Each answer that went automatically is listed with its owner-language preview: the preview of the very draft
    the bind was signed over, both where auto_release hands it on and in the sealed summary."""
    first, a = first_then_another(kit)
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "owner.name", "owner.name", {"name": "Alex", "lang": "ru"})]))
    assert s == 200, out
    text, preview = "I'm busy on those days, my time.", "Я занят в эти дни, по моему времени."
    kit.drafting({"kind": "answer", "text": text, "preview": preview, "used": ["d1"], "missing": []})
    auto_on(kit)                                                     # an English asker, a Russian-speaking owner
    d = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]
    assert (d["text"], d["preview"]) == (text, preview)
    (sent,) = S.auto_release(kit.desk, NOW + 3600_000)
    assert (sent["body"], sent["preview"]) == (text, preview)
    kit.cosign()
    (row,) = opened_summary(kit)["sent"]
    assert (row["ask"], row["body"], row["preview"]) == (a, text, preview)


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
    """Blocked as the registry makes it (its template's policy.set2, named "Blocked"), with nobody on it yet."""
    import chains as CH
    import ticks as TK
    h, row = CH.content_row("Blocked")
    [(_, choice)] = TK.template("blocked")
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([
        ("changes", "circle.name", f"circle:{BLOCKED}", {"circle": BLOCKED, "name_sha": h, "urgent": False}),
        ("release", "policy.set2", f"policy:{BLOCKED}", TK.set2_body(BLOCKED, choice, {}))],
        content={h: P.dcbor_decode(row)}))
    assert s == 200, out


def test_someone_on_blocked_and_in_another_circle_gets_nothing_from_desk_core_either(kit):
    """The review's high, as desk-core reads it (sender.blocked_by, the check the senders and the day signer run): her
    automatic answer was ready in Friends, then an old move put her on Blocked's list without re-signing Friends'. No
    automatic answer is handed on, nor counted as fallen back (no circle answers for her); her card drafts nothing and
    offers no widening, and one riding on a decision counts for her nowhere; the owner's list shows her once, with the
    circle that blocks, so he can fix it."""
    import sender as SND
    first, a = first_then_another(kit)
    auto_on(kit)
    assert kit.card(a)[0]["ready"], kit.card(a)[0]["ready_reason"]
    _blocked_circle(kit)
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [kit.person]})
    assert S.auto_release(kit.desk, NOW + 3600_000) == []                 # the card was drafted before: still ready
    assert not (opened_summary(kit) or {}).get("fell_back")
    s, out = kit.call("GET", "/v1/trust-circles")
    assert out["several"] == [{"person": kit.person, "circles": sorted([kit.circle, BLOCKED]), "blocked": [BLOCKED]}]
    assert "{circles}" in out["words"]["circle.several.blocked"] and "{blocked}" in out["words"]["circle.several.blocked"]
    kit.desk.redraft(kit.person)
    card = kit.card(a)[0]
    assert (card["parts"], card["ready_reason"], card["widen"]) == ([], "blocked", None), card   # only the no
    rel = SND.release_state(kit.desk.state())
    widen = {"op": "policy.widen", "body": {"person": kit.person, "intent": "availability", "contour": None,
                                            "precision": "segments", "from_ask": a, "once": True, "void": False}}
    pol, _ = kit.desk.with_pending(rel, rel.policy_for(kit.person, a), None, [widen], kit.person, a)
    assert pol["intents"] == {} and pol["each"] == []
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": []})
    s, out = kit.call("GET", "/v1/trust-circles")
    assert out["several"] == []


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
    import ticks as TK
    kit.owner.commit("release", "policy.set2", f"policy:{BLOCKED}",
                     TK.set2_body(BLOCKED, {"levels": {}, "parts": {}}, {}))
    kit.owner.commit("release", "circle.members", f"members:{BLOCKED}", {"circle": BLOCKED, "people": [kit.person]})
    circles, mine, _ = lists()
    assert circles == {kit.circle: [], BLOCKED: []} and mine == []


def test_an_automatic_answer_whose_rows_tell_more_than_its_circle_falls_back_at_once(kit):
    """The review's medium: she is in Friends, which answers automatically with her segments and tells nothing of where
    he is, and in a circle that tells his city too, so the day signer's rows carry clock hours (that circle alone allows
    both). The answer goes through Friends alone, whose senders refuse those rows: desk-core runs the senders' own
    check against that circle (sender.auto_draft) and falls back to a card at once, never handing on one to wait 30
    minutes for a co-signature that will not come."""
    first, a = first_then_another(kit)
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": [], "intents": {"availability": "segments"}, "trip_lead_days": 3,
        "quotes_auto": False})
    auto_on(kit)
    kit.owner.commit("release", "policy.set", f"policy:{WIDE}", {
        "circle": WIDE, "contours": [], "intents": {"availability": "segments", "whereabouts": "city"},
        "trip_lead_days": 3, "quotes_auto": False})
    kit.owner.commit("release", "circle.members", f"members:{WIDE}", {"circle": WIDE, "people": [kit.person]})
    kit.release_run()
    kit.desk.refresh_flags()
    kit.desk.redraft(kit.person)
    card = kit.card(a)[0]
    assert card["ready"], card["ready_reason"]
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    assert [x["reason"] for x in opened_summary(kit)["fell_back"]] == ["row_precision"]      # the senders' own
    assert kit.desk.db.one("SELECT 1 FROM decisions WHERE ask=?", a) is None
    # with the city in Friends too, hours come from one circle, and it goes
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": [], "intents": {"availability": "segments", "whereabouts": "city"},
        "trip_lead_days": 3, "quotes_auto": False})
    kit.desk.redraft(kit.person)
    kit.auto_ready(a)                                       # Suslik's draft, written again from the rows as they are
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]


def test_desk_core_takes_clock_hours_only_where_one_circle_tells_both(kit):
    """Rows signed with clock hours while her circle told the city; now it tells only the country, and the city comes
    from another circle that tells only free or busy. The union has segments and the city, but no one circle does:
    desk-core reads hours as the senders do (sender.hours_allowed) and drafts nothing from those rows ("stale": the
    next rows are near), rather than a card the senders refuse."""
    kit.setup_person(intents={"availability": "segments", "whereabouts": "city"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    a, s, out = kit.ask()
    assert s == 200, out
    kit.desk.process_pending()
    [part] = kit.card(a)[0]["parts"]
    assert part["status"] == "draft", part                        # rows with hours, which her circle allowed
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": [], "intents": {"availability": "segments", "whereabouts": "country"},
        "trip_lead_days": 3, "quotes_auto": False})
    kit.owner.commit("release", "policy.set", f"policy:{WIDE}", {
        "circle": WIDE, "contours": [], "intents": {"availability": "free_busy_day", "whereabouts": "city"},
        "trip_lead_days": 3, "quotes_auto": False})
    kit.owner.commit("release", "circle.members", f"members:{WIDE}", {"circle": WIDE, "people": [kit.person]})
    kit.desk.redraft(kit.person)                                  # before the day signer signs her rows again
    [part] = kit.card(a)[0]["parts"]
    assert (part["status"], part["reason"]) == ("no_draft", "stale"), part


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


# ------------------------------------------------------------------------------- one verdict file, many requests (§7.6)

def _own_text_kit(kit):
    a = ready_ask(kit)
    kit.draft_check_ready()
    return a


def _send_own(kit, a, text):
    import proto as P
    s, out = kit.call("GET", f"/v1/asks/{a}/check")
    (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=text, extra={
        "body": {"text": text}, "check": P.dhash(out["verdict"]["obj"])}))
    return out["results"][0]


def test_an_edited_own_text_is_checked_by_the_real_draft_check_and_goes_out(kit):
    """The owner writes his own answer, has it checked, edits it and has that checked: the real draft-check checks the
    second text too, and desk-core sends it. One verdict file per ask, so the first text's verdict is never taken as
    the second's, whichever of the two runs first."""
    a = _own_text_kit(kit)
    first, edited = "Sorry, I am busy that day.", "Sorry, that day does not work."
    kit.ask_check(a, first)
    assert kit.draft_check()["checked"] == 1
    f_in, f_out = (os.stat(os.path.join(kit.dir, d, f"{a}.json")).st_mtime_ns for d in ("check-in", "check-out"))
    assert f_in == f_out                                                # a verdict has its request's file time
    assert kit.check_state(a) == ("done", "proceed")
    kit.clock.t += 60_000
    kit.ask_check(a, edited)
    assert kit.check_state(a) == ("checking", None)                     # the first text's verdict is still there
    S.tick(kit.desk)                                                    # the scheduler's look takes it no more than his
    assert kit.check_state(a) == ("checking", None)
    assert os.path.exists(os.path.join(kit.dir, "check-in", f"{a}.json"))          # still asked for
    assert kit.draft_check()["checked"] == 1
    assert kit.draft_check()["checked"] == 0                            # answered, not yet collected: not again
    assert kit.check_state(a) == ("done", "proceed")
    r = _send_own(kit, a, edited)
    assert r["state"] == "queued", r
    (it,) = answers(kit, a)
    assert it["decision"]["sender"]["leaf"]["body"] == {"text": edited}


def test_the_same_own_text_can_be_checked_again_after_a_failed_check(kit):
    """A check that could not run (the graph was down) says `failed`; asked for again with the same words, it is
    checked again, and the old `failed` is not taken as the new answer. Each finished check is an event of its own."""
    a = _own_text_kit(kit)
    text = "Sorry, I am busy that day."
    kit.ask_check(a, text)
    assert kit.draft_check(driver=None)["checked"] == 1 and kit.check_state(a) == ("failed", "failed")
    kit.clock.t += 60_000
    kit.ask_check(a, text)
    assert kit.check_state(a) == ("checking", None)
    assert kit.draft_check()["checked"] == 1 and kit.check_state(a) == ("done", "proceed")
    done = [e for e in kit.desk.db.q("SELECT kind, dedupe FROM events WHERE kind='check'")]
    assert len(done) == 2, [dict(e) for e in done]


def test_a_verdict_for_this_request_with_a_bad_signature_fails_the_check(kit):
    """A file that claims to answer this very request but that draft-check did not sign fails the check; one asked for
    again is checked afresh over it."""
    a = _own_text_kit(kit)
    text = "Sorry, I am busy that day."
    kit.ask_check(a, text)
    kit.draft_check()
    path = os.path.join(kit.dir, "check-out", f"{a}.json")
    with open(path, encoding="utf-8") as f:
        v = json.load(f)
    v["obj"]["class"] = "held"                                                  # the signature no longer covers it
    with open(path, "w", encoding="utf-8") as f:
        json.dump(v, f)
    assert kit.check_state(a) == ("failed", None)
    kit.ask_check(a, text)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(v, f)
    assert kit.draft_check()["checked"] == 1                                     # a forged verdict answers nothing
    assert kit.check_state(a) == ("done", "proceed")


def test_a_run_that_read_the_earlier_text_does_not_answer_the_edited_one(kit, monkeypatch):
    """draft-check read the first text, then the owner sent the second, then the run wrote its verdict: desk-core waits
    for the second text's own."""
    import draftcheck as DC
    a = _own_text_kit(kit)
    kit.ask_check(a, "Sorry, I am busy that day.")
    real = DC.verdict

    def slow(*args, **kw):                                  # in the same ms, so only the text tells the two apart
        kit.ask_check(a, "Sorry, that day does not work.")
        return real(*args, **kw)

    monkeypatch.setattr(DC, "verdict", slow)
    assert kit.draft_check()["checked"] == 1
    monkeypatch.undo()
    assert kit.check_state(a) == ("checking", None)
    f_in, f_out = (os.stat(os.path.join(kit.dir, d, f"{a}.json")).st_mtime_ns for d in ("check-in", "check-out"))
    assert f_in != f_out                                    # so scripts/circles-jobs.sh starts a run for the second
    kit.clock.t += 1
    assert kit.draft_check()["checked"] == 1 and kit.check_state(a) == ("done", "proceed")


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
