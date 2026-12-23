# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core (docs/CIRCLES.md §6, §7, §8; frontdesk/core_*.py): asks, cards, decisions, budgets, probes, the sealed
audit, and what leaves desk-core. Invented names, ids and keys only."""
import json
import os

import pytest

import assertion as AS
import chains as CH
import compkey
import core_decide as D
import core_sched as S
import proto as P
import sender as SND
from frontdesk_core_kit import HOST, NOW, Kit


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def ready_ask(kit, **kw):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    ask_id, s, out = kit.ask(**kw)
    assert s == 200, out
    kit.desk.process_pending()
    return ask_id


def test_an_ask_becomes_a_signed_card_with_a_draft(kit):
    ask_id = ready_ask(kit)
    card, sha = kit.card(ask_id)
    signed = kit.desk.load_card(ask_id)[1]
    assert P.component_verify(P.pub_of(kit.owner.comp_keys["desk-core"]), "desk-core", "card", card, signed)
    assert P.dhash(card) == sha
    assert [p["status"] for p in card["parts"]] == ["draft"]
    assert card["parts"][0]["rows"] == [f"d:{kit.person}:2027-01-2{i}" for i in range(3)]
    assert card["body"]["text"] and card["body"]["preview"] and card["body"]["lang"] == "en"
    assert card["first"] is True and card["ready"] is False and card["ready_reason"] == "first_ask"
    assert card["device"] == "confirmed"
    # the parser got the question and its assertion, and nothing else
    (ask, sig), = kit.llm_calls
    assert set(ask) == {"text", "owner_only", "lang", "tz"} and sig["kind"] == "assertion"


def test_the_card_listing_carries_words_and_the_signed_card(kit):
    ask_id = ready_ask(kit)
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200 and out["words"]["send"] and out["title"]
    (item,) = out["cards"]
    assert item["card"]["by"] == "desk-core" and item["card"]["obj"]["ask"] == ask_id


@pytest.mark.parametrize("tamper, code", [
    ({"text": "Is Alex free in March?"}, "assertion"),          # a reworded question
    ({"owner_only": True}, "assertion"),                       # owner_only flipped
    ({"tz": "Asia/Tokyo"}, "assertion"),
])
def test_desk_core_refuses_a_question_its_assertion_does_not_cover(kit, tamper, code):
    kit.setup_person()
    _, s, out = kit.ask(tamper=tamper)
    assert s == 403 and out["code"] == code


def test_old_assertions_replays_and_unknown_credentials_are_refused(kit):
    kit.setup_person()
    _, s, out = kit.ask(ts=NOW - 8 * 86400_000)
    assert s == 403 and out["code"] == "assertion"
    # the same assertion twice, under two ask ids
    ask = {"text": "Free on the 21st?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    import assertion as AS
    a = AS.make(kit.cred, ask, HOST, P.b64u(os.urandom(16)), NOW)
    body = {"type": "ask", "asker": kit.asker, "ask": ask, "assertion": a, "received_at": NOW}
    s, _ = kit.call("POST", "/v1/inbound", {**body, "ask_id": "ak_" + "B" * 16}, router=kit.gate)
    assert s == 200
    s, out = kit.call("POST", "/v1/inbound", {**body, "ask_id": "ak_" + "C" * 16}, router=kit.gate)
    assert s == 409 and out["code"] == "replay"
    # a passkey nobody registered for this asker
    a2 = dict(a, cred="b3RoZXI")
    s, out = kit.call("POST", "/v1/inbound", {**body, "ask_id": "ak_" + "D" * 16, "assertion": a2}, router=kit.gate)
    assert s == 403 and out["code"] == "unknown_cred"
    # a passkey that was registered but never entered the askers chain
    kit.desk.db.x("INSERT INTO creds(cred_sha, cred_id, asker, cred_pub, at) VALUES(?,?,?,?,?)", "ee" * 32,
                  "c2Vjb25k", kit.asker, P.pub_of(P.new_key()), NOW)
    s, out = kit.call("POST", "/v1/inbound", {**body, "ask_id": "ak_" + "E" * 16, "assertion": dict(a, cred="c2Vjb25k")},
                      router=kit.gate)
    assert s == 403


def test_a_wrong_origin_or_rp_or_no_user_verification_is_refused(kit):
    import assertion as AS
    kit.setup_person()
    ask = {"text": "Free?", "owner_only": False, "lang": "en", "tz": "UTC"}
    for a in (AS.make(kit.cred, ask, "evil.example.test", P.b64u(os.urandom(16)), NOW),
              AS.make(kit.cred, ask, HOST, P.b64u(os.urandom(16)), NOW, uv=False)):
        with pytest.raises(AS.AssertionError_):
            AS.check(a, ask, kit.cred_pub, HOST, NOW, 7 * 86400_000)


def test_an_unconfirmed_device_gets_no_drafts(kit):
    kit.setup_person(confirm=False)
    kit.days(kit.person, "2027-01-20", 3)
    ask_id, s, _ = kit.ask()
    kit.desk.process_pending()
    card, _ = kit.card(ask_id)
    assert card["device"] == "pending" and card["parts"] == [] and card["body"] is None
    assert kit.llm_calls == []                             # not even read: nothing of it reaches a model (desk_todo)


def test_a_policy_without_the_intent_drafts_nothing_and_offers_remember(kit):
    """His circle tells where he is but not his days. (A circle that shares nothing at all is a block: its people
    get no Remember either, see test_someone_on_blocked_and_in_another_circle_gets_nothing_from_desk_core_either.)"""
    kit.setup_person(intents={"whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    ask_id, _, _ = kit.ask()
    kit.desk.process_pending()
    card, _ = kit.card(ask_id)
    assert card["parts"][0]["reason"] == "policy_intent" and card["parts"][0]["rows"] == []
    assert card["widen"] == {"person": kit.person, "intent": "availability", "contour": None,
                             "precision": "free_busy_day", "was": "none", "once_ok": True}


def test_a_stale_or_missing_release_store_drafts_nothing(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3, at=NOW - 3 * 3600_000)      # its rows lapsed an hour ago
    ask_id, _, _ = kit.ask()
    kit.desk.process_pending()
    card, _ = kit.card(ask_id)
    assert card["parts"][0]["status"] == "no_draft" and card["ready_reason"] == "stale"


def test_a_row_signed_by_another_key_is_not_used(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.his_days_waits = True                       # the statement comes first, then the row is changed under it
    ask_id, _, _ = kit.ask()
    kit.desk.process_pending()
    kit.release_run()
    p = os.path.join(kit.dir, "days", kit.person, "2027-01-21.json")
    s = json.load(open(p))
    s["obj"]["state"] = "free"
    json.dump(s, open(p, "w"))
    kit.desk.draft_and_sign(ask_id)
    card, _ = kit.card(ask_id)
    assert card["hisdays"] is not None and card["parts"][0]["status"] == "no_draft"


# ------------------------------------------------------------------------------------------------ decisions

def test_a_decision_queues_an_answer_and_forgets_the_question(kit):
    ask_id = ready_ask(kit)
    (s, out), signed = kit.decide(kit.decision_leaves(ask_id))
    assert s == 200, out
    (res,) = out["results"]
    assert res["state"] == "queued" and res["slot_at"] is None             # desk-gate draws the time (test_circles_undo)
    # the question stays in desk-open/ until the answer is delivered, the ask closes, or ask_ttl passes (§7.6)
    expires = kit.desk.db.one("SELECT expires_at FROM asks WHERE id=?", ask_id)["expires_at"]
    S.drop_sent(kit.desk, expires - 1)
    assert kit.desk.read_open(ask_id) is not None
    S.drop_sent(kit.desk, expires)
    assert kit.desk.read_open(ask_id) is None and kit.desk.load_card(ask_id) is None
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    (it,) = [i["item"] for i in ob["items"] if i["item"]["type"] == "answer"]
    assert it["ask"] == ask_id and it["decision"]["C"] == P.commitment(signed["env"]).hex()
    assert len(it["rows"]) == 3 and all(r["by"] == "day-signer" for r in it["rows"])
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM released WHERE ask_id=?", ask_id)["n"] == 1


# ------------------------------------------------------------------------------------------------ a signer runs between

def answers(kit, ask_id):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    return [i["item"] for i in ob["items"] if i["item"].get("ask") == ask_id and i["item"]["type"] == "answer"]


def test_a_card_waits_for_its_flag_and_is_redrafted_when_it_arrives(kit):
    """No flag statement yet: the card is not ready ("checking"), approving it gives "changed" and never a queued
    item; once the day signer answers, the open card is redrafted with the flag. (The run that states his days for a
    new question makes its flag too: here that flag is not there yet.)"""
    kit.flags_wait = True
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    card, _ = kit.card(ask_id)
    assert card["flag"] is None and card["ready_reason"] == "checking"
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})     # the day signer answers before he approves
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert (out["results"][0]["state"], out["results"][0]["code"]) == ("changed", "changed")
    assert answers(kit, ask_id) == []
    # a second ask waiting for its flag is redrafted as soon as the flag is written
    second, s, out = kit.ask(text="And the 23rd?")
    kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": "2027-01-23", "to": "2027-01-23"})])
    kit.days(kit.person, "2027-01-23", 1)
    kit.desk.process_pending()
    assert kit.card(second)[0]["flag"] is None
    kit.flag(kit.person, {"from": "2027-01-23", "to": "2027-01-23"})
    assert kit.desk.refresh_flags() >= 1
    card, _ = kit.card(second)
    assert card["flag"]["obj"]["from"] == "2027-01-23" and card["ready_reason"] != "checking"


def test_a_signer_run_that_changes_nothing_between_draft_and_approval_still_delivers(kit):
    import sender as SND
    ask_id = ready_ask(kit)
    kit.release_run()                                     # a new export_seq; the same days, the same flag
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, ask_id)
    res = SND.check_outbound(it, sender_state(kit, ask_id), SND.Ledger(), NOW)
    assert res.ok, res.code


def test_a_refusal_after_a_signer_run_reissues_the_same_decision(kit):
    """The senders refuse an item whose slices a newer run superseded; desk-core fetches them again and re-queues
    the owner's signed decision unchanged, a bounded number of times, and logs each."""
    import sender as SND
    ask_id = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    (old,) = answers(kit, ask_id)
    kit.release_run()
    state = sender_state(kit, ask_id)
    code = SND.check_outbound(old, state, SND.Ledger(), NOW).code
    assert code in D.FRESHNESS, code
    s, out = kit.notice("refused", ask_id, code=code)
    assert s == 200 and out["state"] == "reissued", out
    new = answers(kit, ask_id)[-1]
    assert new["decision"] == old["decision"] and new["rows"] != old["rows"]
    res = SND.check_outbound(new, state, SND.Ledger(), NOW)
    assert res.ok, res.code
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM audit WHERE ask_id=? AND kind='message.sent'", ask_id)["n"] == 1
    for _ in range(D.MAX_REISSUES - 1):
        s, out = kit.notice("refused", ask_id, code=code)
        assert out["state"] == "reissued"
    s, out = kit.notice("refused", ask_id, code=code)
    assert out["state"] == "changed"                       # the cap: the owner looks again instead
    s, out = kit.notice("refused", "ak_" + "A" * 16, code=code)
    assert out["state"] == "unknown"


def test_a_signer_run_that_changes_the_days_puts_the_card_back_and_never_sends(kit):
    ask_id = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    n = len(answers(kit, ask_id))
    kit.days(kit.person, "2027-01-20", 3, state="free", at=NOW + 60_000)
    s, out = kit.notice("refused", ask_id, code="older_than_head")
    assert out["state"] == "changed", out
    assert len(answers(kit, ask_id)) == n
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "open"
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", ask_id)["state"] == "changed"
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM released WHERE ask_id=?", ask_id)["n"] == 0
    assert any(e["kind"] == "changed" for e in kit.desk.events_after(0))


def test_a_reissue_whose_body_would_differ_goes_back_to_the_owner(kit):
    """Same days, same flag, but the body would no longer be the one the owner signed (here his name changed)."""
    ask_id = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    n = len(answers(kit, ask_id))
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "owner.name", "owner.name", {"name": "Alexander", "lang": "en"})]))
    assert s == 200, out
    s, out = kit.notice("refused", ask_id, code="older_than_head")
    assert out["state"] == "changed", out
    assert len(answers(kit, ask_id)) == n


def another_day(kit, day="2027-01-22", text="And on the 22nd?", lang="en"):
    """A further ask about another range (the same range again would be a repeat, §7.6), with its flag answered."""
    kit.parse = dict(kit.parse, asks=[dict(kit.parse["asks"][0], range={"from": day, "to": day})])
    ask_id, s, out = kit.ask(text=text, lang=lang)
    assert s == 200, out
    kit.desk.process_pending()
    kit.release_run()
    kit.desk.refresh_flags()
    return ask_id


def opened_summary(kit, day=None):
    """The day's automatic-answer summary as the owner's app opens it: every sealed part, merged."""
    day = day or kit.desk.today(kit.desk.home_tz()).isoformat()
    s = S.read_summary(kit.desk, day)
    if s is None:
        return None
    parts = [P.dcbor_decode(P.open_sealed(kit.owner.audit_seed, "digest", x)) for x in s["sealed"]]
    assert all(x["k"] == "auto_summary" and x["day"] == day for x in parts)
    out = {"sent": [y for x in parts for y in x["sent"]], "fell_back": [y for x in parts for y in x["fell_back"]]}
    assert (len(out["sent"]), len(out["fell_back"])) == (s["sent"], s["fell_back"])
    return out


def sender_state(kit, ask_id):
    import sender as SND
    st = CH.verify(kit.dir)
    row = kit.desk.db.one("SELECT received_at, cred_sha FROM asks WHERE id=?", ask_id)
    o = {"asker": kit.asker, "ask": kit.desk.read_open(ask_id)["ask"] if kit.desk.read_open(ask_id) else None,
         "received_at": row["received_at"], "cred": row["cred_sha"]}        # the phone that asked, as desk-gate keeps it
    heads = {"day-signer": json.load(open(os.path.join(kit.dir, "days", "head.json"))),
             "desk-export": json.load(open(os.path.join(kit.dir, "release-head", "head.json")))}
    return SND.SenderState(rel=SND.release_state(st), heads=heads, channel="link", asks={ask_id: o},
                           chains=SND.GATE_CHAINS)


def test_the_sender_accepts_what_desk_core_hands_it(kit):
    """The real check (frontdesk/sender.py) over the item desk-core built: a card desk-core drafted, a decision the
    owner signed, and nothing desk-core could change without the sender refusing."""
    import sender as SND
    ask_id = ready_ask(kit)
    state = sender_state(kit, ask_id)
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    (it,) = [i["item"] for i in ob["items"] if i["item"]["type"] == "answer"]
    res = SND.check_outbound(it, state, SND.Ledger(), NOW)
    assert res.ok, res.code
    # a day row desk-core changes is refused by the sender
    bad = json.loads(json.dumps(it))
    bad["rows"][0]["obj"]["state"] = "free"
    assert not SND.check_outbound(bad, state, SND.Ledger(), NOW).ok
    bad = json.loads(json.dumps(it))
    bad["rows"] = bad["rows"][1:]
    assert not SND.check_outbound(bad, state, SND.Ledger(), NOW).ok


def test_a_decision_replayed_moved_or_on_a_changed_card_is_refused(kit):
    ask_id = ready_ask(kit)
    leaves = kit.decision_leaves(ask_id)
    # moved to another asker
    bad = [dict(x, to={**x["to"], "asker": "as_ZZZZZZZZ"}) for x in leaves]
    bad[1]["page_leaf"] = P.leaf_hash(bad[0]).hex()
    (s, out), _ = kit.decide(bad)
    assert out["results"][0]["code"] == "recipient"
    # a body desk-core did not draft
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id, body_text="Alex is free all month"))
    assert out["results"][0]["code"] == "bad_body"
    # signed over a card desk-core no longer shows
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id, extra={"card_sha256": "0" * 64}))
    assert (out["results"][0]["state"], out["results"][0]["code"]) == ("changed", "stale_card")
    (s, out), signed = kit.decide(leaves)
    assert out["results"][0]["state"] == "queued"
    s, out = kit.call("POST", "/v1/asks/decisions", signed)
    assert s == 409 and out["code"] == "replay"
    (s, out), _ = kit.decide(kit.decision_leaves.__self__ and leaves)
    assert out["results"][0]["code"] == "decided"


def test_a_change_leaf_in_a_batch_is_refused(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    a1, _, _ = kit.ask(text="Free on the 20th?")
    a2, _, _ = kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()
    st = kit.owner.state()
    widen = kit.owner.change("release", "policy.widen", f"widen:{kit.person}:availability",
                             {"person": kit.person, "intent": "availability", "contour": None,
                              "precision": "segments", "from_ask": a1, "once": False, "void": False}, st=st)
    (s, out), _ = kit.decide(kit.decision_leaves(a1) + kit.decision_leaves(a2) + [widen])
    assert s == 422 and out["code"] == "batch_change"


def test_an_owner_body_goes_with_no_check(kit):
    """His own words need nothing but his signed decision. An old build still posts them to /check first: it gets the
    canonical form to sign, or 422 with it when it signed another."""
    ask_id = ready_ask(kit)
    text = "Sorry,   I'm away then."
    canon = "Sorry, I'm away then."
    s, out = kit.call("POST", f"/v1/asks/{ask_id}/check", {**kit.text_signed("draft.check", P.dhash({"text": text})),
                                                           "text": text, "lang": "en"})
    assert s == 422 and out["code"] == "not_canonical" and out["body"] == canon
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id, kind="owner", body_text=canon, extra={"body": {"text": canon}}))
    assert out["results"][0]["state"] == "queued", out
    assert not os.path.exists(os.path.join(kit.dir, "check-in", f"{ask_id}.json"))      # nothing asked of anyone


def _outbound(kit):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    return [i["item"] for i in ob["items"]]


def _declined_card(kit, ask_id):
    s, out = kit.call("GET", "/v1/asks")
    return [c for c in out["cards"] if c.get("card") and c["card"]["obj"]["ask"] == ask_id]


def test_a_decline_is_quiet_and_its_card_waits_for_tell_them_no_then_goes(kit):
    """Decline sends nothing, not even desk-gate's close: the asker's page shows "No answer" when the question
    expires. The card stays, declined, with "Tell {person} no" for DECLINE_KEEP_MS; after that the text goes here and
    at desk-gate, and a polite no comes too late."""
    ask_id = ready_ask(kit)
    before = _outbound(kit)
    s, out = kit.call("POST", "/v1/asks/dismiss", {"asks": [ask_id]})
    assert s == 200 and out["dismissed"] == [ask_id] and out["words"]["deny"] == "Decline"
    assert _outbound(kit) == before and kit.desk.read_open(ask_id) is not None
    (c,) = _declined_card(kit, ask_id)
    assert c["declined"] == {"until": kit.clock() + D.DECLINE_KEEP_MS, "person": kit.person,
                             "title": "You declined just now",
                             "line": "{person} gets no reply; their page shows “No answer” when the question expires",
                             "tell_no": "Tell {person} no"} and c["decided"] is None
    S.tick(kit.desk)                                         # still in time: nothing changes
    assert _outbound(kit) == before and _declined_card(kit, ask_id)
    kit.clock.t += D.DECLINE_KEEP_MS
    rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id))
    late = kit.decision_leaves(ask_id, kind="refusal", body_text=rb["text"], preview_text=rb["preview"])
    (s, out), _ = kit.decide(late)
    assert out["results"][0]["code"] == "declined" and answers(kit, ask_id) == []     # too late, before the sweep
    S.tick(kit.desk)
    assert _outbound(kit)[-1] == {"type": "close", "ask": ask_id} and kit.desk.read_open(ask_id) is None
    assert not _declined_card(kit, ask_id)
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "dismissed"
    (s, out), _ = kit.decide(late)
    assert out["results"][0]["code"] == "expired" and answers(kit, ask_id) == []


def test_tell_them_no_after_a_decline_sends_the_polite_no_under_one_signature(kit):
    """On the declined card, "Tell {person} no" is one signed refusal decision: queued, the senders take it, and the
    card leaves the declined list. Only a polite no: an answer from the draft is refused once he declined."""
    ask_id = ready_ask(kit)
    kit.call("POST", "/v1/asks/dismiss", {"asks": [ask_id]})
    kit.clock.t += D.DECLINE_KEEP_MS - 1000
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["code"] == "declined" and answers(kit, ask_id) == []
    rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", ask_id))
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id, kind="refusal", body_text=rb["text"],
                                                 preview_text=rb["preview"]))
    assert s == 200 and out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, ask_id)
    assert SND.check_outbound(it, sender_state(kit, ask_id), SND.Ledger(), kit.clock()).ok
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "decided"
    kit.clock.t += 2000
    S.tick(kit.desk)                                         # a decided ask is not the sweep's: no close is sent
    assert {"type": "close", "ask": ask_id} not in _outbound(kit)


def test_undo_until_the_slot(kit):
    ask_id = ready_ask(kit)
    kit.decide(kit.decision_leaves(ask_id))
    s, out = kit.call("POST", f"/v1/asks/{ask_id}/undo", kit.signed([("release", "asks.undo", f"undo:{ask_id}",
                                                                      {"ask": ask_id})]))
    assert s == 200 and out["decided"]["state"] == "undoing", out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "decided"
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    assert ob["items"][-1]["item"]["type"] == "narrow"
    s, out = kit.notice("undone", ask_id)     # desk-gate's word
    assert s == 200 and out["state"] == "undone", out
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", ask_id)["state"] == "open"
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM released")["n"] == 0


# ------------------------------------------------------------------------------------------------ signed changes

def test_signed_changes_are_checked_before_they_are_appended(kit):
    kit.setup_person()
    st = kit.owner.state()
    # a stale base_version
    leaf = kit.owner.change("release", "policy.set", f"policy:{kit.circle}", {"circle": kit.circle}, base_version=0,
                            st=st)
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/policy", kit.owner.sign("policy.set", [leaf]))
    assert s == 409 and out["code"] == "stale"
    # an op on a route that does not take it
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("askers", "asker.revoke", kit.asker,
                                                                  {"asker": kit.asker, "cred_sha256": None})]))
    assert s == 400 and out["code"] == "op_not_here"
    # an obj that does not match the body
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "owner.name", "policy:tc_X",
                                                                  {"name": "Alex", "lang": "en"})]))
    assert s == 400 and out["code"] == "op_not_here"
    # a key that is not an approver
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "owner.name", "owner.name",
                                                                  {"name": "Alex", "lang": "en"})],
                                                                key=P.new_key()))
    assert s == 403 and out["code"] == "not_approver"
    # a content row that does not match its hash
    h, _ = CH.content_row("Somebody")
    s, out = kit.call("POST", "/v1/circles/people", kit.signed([
        ("changes", "person.name", "person:pe_BBBBBBBB", {"person": "pe_BBBBBBBB", "name_sha": h})],
        content={h: {"salt": P.salt(), "text": "Somebody else"}}))
    assert s == 400 and out["code"] == "bad_content"


with open(os.path.join(os.path.dirname(os.path.abspath(D.__file__)), "core_words.json"), encoding="utf-8") as _f:
    CORE_WORDS = json.load(_f)


def _contours(*ids, deleted=(), kinds=None):
    return {"contours": [{"id": i, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
                          "deleted": i in deleted, **({"kind": kinds[i]} if i in (kinds or {}) else {})} for i in ids]}


def _name_contours(kit, names: dict, contours=None, key=None, wrong=None):
    """One save of signed contour names, then the contours themselves if given (the app's order: desk-core takes an
    envelope's op from its first leaf): (status, answer, part -> its name's hash)."""
    leaves, content, hashes = [], {}, {}
    for ct, text in names.items():
        h, row = CH.content_row(text)
        hashes[ct] = h
        content[h] = wrong or P.dcbor_decode(row)
        leaves.append(("changes", "contour.name", f"contour:{ct}", {"contour": ct, "name_sha": h}))
    if contours:
        leaves.append(("release", "contours.set", "contours", contours))
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed(leaves, content=content, key=key))
    return s, out, hashes


def _contour_list(kit) -> dict:
    s, out = kit.call("GET", "/v1/trust-circles")
    assert s == 200, out
    return {c["id"]: c["name_sha"] for c in out["contours"]}


def test_contour_names_are_signed_several_in_one_save_and_the_rest_later(kit):
    """The parts Suslik found and their names in one envelope; one left out is listed without a name until signed."""
    s, out, h = _name_contours(kit, {"ct_home": "Home", "ct_work": "Work"}, _contours("ct_home", "ct_work", "ct_club"))
    assert s == 200, out
    assert _contour_list(kit) == {**h, "ct_club": None}
    s, out, later = _name_contours(kit, {"ct_club": "Rowing club"})
    assert s == 200, out
    assert _contour_list(kit) == {**h, **later}
    s, out = kit.call("GET", "/v1/logs")                                 # where an app reads the names from
    rows = {k: P.dcbor_decode(P.unb64u(v))["text"] for k, v in out["content"].items()}
    assert {ct: rows[x] for ct, x in {**h, **later}.items()} == {"ct_home": "Home", "ct_work": "Work",
                                                                 "ct_club": "Rowing club"}


def test_one_confirm_signs_the_found_parts_names_and_kinds_and_their_proposals_come_out(kit):
    """The owner: "no-one will label anything, do that automatically". His one Confirm on Circles signs each part's
    name and the contours.set that adds them with the kind the parts job gave each: one envelope, one fingerprint.
    Then every part has its kind, and Suslik proposes a circle for each, with nothing more to do."""
    kinds = {"ct_tennis": "interests", "ct_budgets": "work", "ct_family": "personal_life"}
    s, out, h = _name_contours(kit, {"ct_tennis": "Tennis", "ct_budgets": "Company budgets", "ct_family": "Family"},
                               _contours(*kinds, kinds=kinds))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/trust-circles")
    assert {c["id"]: (c["kind"], c["name_sha"]) for c in out["contours"]} == {c: (k, h[c]) for c, k in kinds.items()}
    s, out = kit.call("GET", "/v1/trust-circles/proposals")
    assert s == 200, out
    assert sorted(p["part"] for p in out["proposals"]) == sorted(kinds)


def test_a_contour_name_stays_until_the_rename_is_signed(kit):
    """A rename is a new signed record. A new contours.set, which follows every change in Memory, changes no name."""
    _, _, old = _name_contours(kit, {"ct_home": "Home"}, _contours("ct_home"))
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "contours.set", "contours", {"contours": [{**_contours("ct_home")["contours"][0], "version": 2}]})]))
    assert s == 200 and _contour_list(kit) == old, out
    s, out, new = _name_contours(kit, {"ct_home": "Household"})
    assert s == 200, out
    assert _contour_list(kit) == new != old


def test_a_contour_name_with_a_wrong_hash_is_refused(kit):
    _, _, old = _name_contours(kit, {"ct_home": "Home"}, _contours("ct_home"))
    s, out, _ = _name_contours(kit, {"ct_home": "Work"}, wrong={"salt": P.salt(), "text": "Everyone"})
    assert (s, out["code"]) == (400, "bad_content") and _contour_list(kit) == old
    h, _ = CH.content_row("Work")                                        # and one whose text never came
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("changes", "contour.name", "contour:ct_home", {"contour": "ct_home", "name_sha": h})]))
    assert (s, out["code"]) == (400, "bad_content") and _contour_list(kit) == old


def test_a_contour_name_needs_a_live_contour(kit):
    """One of the newest contours.set, or of the one in the same envelope: never one nobody set, or a deleted one."""
    s, out, _ = _name_contours(kit, {"ct_home": "Home"})
    assert (s, out["code"]) == (422, "unknown_contour") and out["error"] == CORE_WORDS["en"]["contour.name.unknown"]
    assert _name_contours(kit, {"ct_home": "Home"}, _contours("ct_home", "ct_old", deleted=["ct_old"]))[0] == 200
    for names in ({"ct_old": "Old"}, {"ct_other": "Other"}, {"ct_home": "Home", "ct_other": "Other"}):
        s, out, _ = _name_contours(kit, names)
        assert (s, out["code"]) == (422, "unknown_contour"), names
    s, out, _ = _name_contours(kit, {"ct_home": "Home"}, _contours("ct_new"))       # the set in the envelope counts
    assert (s, out["code"]) == (422, "unknown_contour")
    assert len(kit.owner.state().records["changes"]) == 1


@pytest.mark.parametrize("text", ["", " ", "\u200b\u3164\u2800"])
def test_a_contour_name_that_shows_nothing_is_refused(kit, text):
    s, out, _ = _name_contours(kit, {"ct_home": text}, _contours("ct_home"))
    assert (s, out["code"]) == (400, "bad_content")


@pytest.mark.parametrize("over", [{"name": "Home"}, {"name_sha": None}])
def test_a_contour_name_holds_its_two_fields_only(kit, over):
    _name_contours(kit, {"ct_home": "Home"}, _contours("ct_home"))
    h, row = CH.content_row("Work")
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("changes", "contour.name", "contour:ct_home", {"contour": "ct_home", "name_sha": h, **over})],
        content={h: P.dcbor_decode(row)}))
    assert (s, out["code"]) == (400, "bad_leaf")


def test_a_contour_name_is_signed_by_an_approver(kit):
    _name_contours(kit, {"ct_home": "Home"}, _contours("ct_home"))
    s, out, _ = _name_contours(kit, {"ct_home": "Work"}, key=P.new_key())
    assert (s, out["code"]) == (403, "not_approver")


def test_a_record_desk_core_did_not_get_signed_stops_everything(kit):
    kit.setup_person()
    st = kit.owner.state()
    rec = P.dcbor_decode(open(CH.record_path(kit.dir, "release", 2), "rb").read())
    rec["leaf"]["body"]["people"] = ["pe_AAAAAAAA", "pe_INTRUDER"]
    open(CH.record_path(kit.dir, "release", 2), "wb").write(P.dcbor(rec))
    s, out = kit.call("GET", "/v1/trust-circles")
    assert s == 503 and out["code"] == "chains"
    assert st


# ------------------------------------------------------------------------------------------------ budgets, probes

def test_no_ask_budget_holds_a_question_back(kit):
    """No count of questions a day, a month or in the first week stops one (the owner, 2026-12-21: "no per-day
    question limits"), whatever budget was signed: each is read and drafted. An old build's collapsed ask is read too."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.budget(kit.person, first_week_day=1, asks_day=1, first_week_total=1, asks_month=1)
    ids = []
    for i in range(7):
        kit.clock.t += 60_000 * 20
        ids.append(kit.ask(text=f"Free on day {i}?")[0])
        kit.desk.process_pending()
    cards = [kit.card(a)[0] for a in ids]
    assert "over_budget" not in [c["ready_reason"] for c in cards] and all(c["parts"] for c in cards)
    assert len(kit.llm_calls) == 7
    kit.desk.db.x("UPDATE asks SET collapsed=1 WHERE id=?", ids[0])          # held over budget by an old build
    assert kit.desk.held_now(kit.desk.db.one("SELECT * FROM asks WHERE id=?", ids[0])) is None
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert not out["collapsed"]


def test_asks_arriving_together_count_toward_a_burst_in_turn(kit):
    """A burst is counted as it is processed: of five that arrive together, the first four are read and the fifth
    raises the abuse probe's hold (five in an hour, far above the person's own rate)."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    ids = [kit.ask(text=f"Free on the {20 + i}th?")[0] for i in range(5)]
    kit.desk.process_pending()
    assert len(kit.llm_calls) == 4
    assert kit.card(ids[4])[0]["ready_reason"] == "hold"


def test_a_held_ask_reaches_the_parser_only_once_the_hold_is_lifted(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    kit.desk._alert(kit.person, "sweep")
    a = kit.ask()[0]
    kit.desk.process_pending()
    assert kit.card(a)[0]["ready_reason"] == "hold" and kit.card(a)[0]["parts"] == [] and kit.llm_calls == []
    s, out = kit.call("POST", f"/v1/asks/{a}/release-hold", kit.signed([
        ("changes", "hold.lift", f"hold:{kit.person}", {"person": kit.person})]))
    assert s == 200 and out["released"] == [a], out
    assert len(kit.llm_calls) == 1
    card = kit.card(a)[0]
    assert card["ready_reason"] != "hold" and [p["status"] for p in card["parts"]] == ["draft"], card


def test_a_sudden_rate_holds_the_person_and_raises_a_security_item(kit):
    kit.setup_person()
    kit.desk.db.x("UPDATE asks SET received_at=0")       # an old asker: past the first week
    kit.desk.db.x("INSERT INTO asks(id, asker, person, received_at, state) VALUES('ak_OLDOLDOLDOLDOLDO', ?, ?, ?, "
                  "'closed')", kit.asker, kit.person, NOW - 20 * 86400_000)
    for i in range(6):
        kit.clock.t += 1000
        kit.ask(text=f"Day {i}?")
        kit.desk.process_pending()
    assert kit.desk.db.one("SELECT reason FROM holds WHERE person=?", kit.person)["reason"] == "rate"
    ev = kit.desk.events_after(0)
    assert any(e["kind"] == "security" and e["through_quiet"] for e in ev)


# ------------------------------------------------------------------------------------------------ the audit

def test_the_audit_is_sealed_to_the_audit_key_and_chained(kit):
    ask_id = ready_ask(kit, text="A canary question CANARY-7Q")
    rows = kit.desk.db.q("SELECT * FROM audit WHERE ask_id=? AND sealed != ''", ask_id)
    assert rows
    raw = open(os.path.join(kit.dir, "desk", "circles.db"), "rb").read()
    assert b"CANARY-7Q" not in raw
    opened = [P.dcbor_decode(P.open_sealed(kit.owner.audit_seed, "audit", r["sealed"])) for r in rows]
    assert {"question": "A canary question CANARY-7Q"} in opened
    assert kit.desk.audit.verify()
    kit.desk.db.x("UPDATE audit SET kind='export.ran' WHERE seq=2")
    assert not kit.desk.audit.verify()


def test_the_signed_audit_head(kit):
    ready_ask(kit)
    h = kit.desk.audit.sign_head(NOW)
    assert P.component_verify(P.pub_of(kit.owner.comp_keys["desk-core"]), "desk-core", "audit", h["obj"], h["sig"])


# ------------------------------------------------------------------------------------------------ previews

def test_a_preview_drafts_and_counts_nothing(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    ask = {"text": "Free on the 21st?", "owner_only": False, "lang": "en", "tz": "UTC"}
    s, out = kit.call("POST", f"/v1/circles/people/{kit.person}/preview",
                      {**kit.text_signed("preview", P.ask_sha256(ask)), "ask": ask})
    assert s == 200, out
    assert out["card"]["obj"]["ask"] == "preview" and out["card"]["obj"]["parts"][0]["status"] == "draft"
    assert kit.llm_calls[-1][1]["kind"] == "preview"
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM asks")["n"] == 0
    assert kit.desk.db.one("SELECT COUNT(*) AS n FROM released")["n"] == 0
    # the signature must cover this exact question
    s, out = kit.call("POST", f"/v1/circles/people/{kit.person}/preview",
                      {**kit.text_signed("preview", P.ask_sha256(ask)), "ask": {**ask, "text": "Where is he?"}})
    assert s == 400


# ------------------------------------------------------------------------------------------------ bits out

ANSWER_UNSIGNED = {"type", "ask"}
ANSWER_BOUND = {"quotes"}              # desk-core's ranked choice of quotes: bound by the body hash the owner signed


def test_bits_out_of_desk_core(kit):
    """Every byte desk-core can influence that leaves without an owner signature or a sender's re-render: the item
    type and the ask id the gate assigned (plus the timing of each). Everything else in an outbound
    item is an object signed by someone else, or the owner's own envelope. A new field fails this test."""
    ask_id = ready_ask(kit)
    kit.decide(kit.decision_leaves(ask_id))
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    assert ob["items"]
    for i in ob["items"]:
        assert set(i) == {"cursor", "item"} and isinstance(i["cursor"], int)
        it = i["item"]
        assert set(it) <= D.OUTBOUND_KEYS
        if it["type"] == "answer":
            assert set(it) == ANSWER_UNSIGNED | ANSWER_BOUND | {"decision", "rows", "manifest", "flag", "hisdays",
                                                                "parse"}
            assert set(it["decision"]) == {"C", "env", "page", "sender", "sig"}
            for r in it["rows"]:
                assert set(r) == {"obj", "sig", "by"} and r["by"] in ("day-signer", "desk-export")
            for k in ("manifest", "flag", "hisdays", "parse"):
                assert it[k] is None or set(it[k]) == {"obj", "sig", "by"}
            assert it["hisdays"]["by"] == "day-signer"
    assert D.OUTBOUND_KEYS == {"type", "ask", "decision", "rows", "manifest", "flag", "hisdays", "parse", "quotes",
                               "slot_at", "switches", "signed", "asker", "nonce", "bind", "cosig",
                               "approved", "draft"}


def test_the_mount_for_federation(kit):
    import types

    import core_routes as R

    def ping(ctx, body):
        return 200, {"heads": ctx.chains.heads["approvers"], "q": body["_query"]}
    mod = types.SimpleNamespace(ROUTES=[("GET", "/v1/peers/ping", ping)])
    assert R.mount_peers(kit.router, kit.desk, mod) == 1
    s, out = kit.call("GET", "/v1/peers/ping", query={"x": "1"})
    assert s == 200 and out["q"] == {"x": "1"}
    with pytest.raises(ValueError):
        R.mount_peers(kit.router, kit.desk, types.SimpleNamespace(ROUTES=[("GET", "/v1/asks", ping)]))


def test_the_dates_in_the_words_are_the_language_packs_and_the_vector_pins_them():
    """The apps fill {date} from the words pack's `date.*`: the month and weekday names, the cards' form and the
    range are the language pack's own (one date style on a card, whoever wrote it), and dates.json is what
    core_routes.format_date writes."""
    import datetime as dt

    import core_routes as R
    import render as RN
    for lang in ("en", "ru"):
        w, p = R.words(lang), RN.pack(lang)
        assert [w[f"date.month.{i}"] for i in range(1, 13)] == p["months"]
        assert [w[f"date.weekday.{i}"] for i in range(1, 8)] == p["weekdays"]
        assert (w["date.weekday_day"], w["date.range"]) == (p["t"]["date"], p["t"]["range"])
        d = dt.date(2027, 1, 14)
        assert R.format_date(lang, d, "weekday") == RN._T(lang, None).date(d)
    vec = json.load(open(os.path.join(os.path.dirname(__file__), "..", "frontdesk", "vectors", "dates.json"),
                         encoding="utf-8"))
    for c in vec["cases"]:
        if "from" in c:
            got = R.format_range(c["lang"], dt.date.fromisoformat(c["from"]), dt.date.fromisoformat(c["to"]))
        else:
            got = R.format_date(c["lang"], dt.date.fromisoformat(c["date"]), c["form"])
        assert got == c["text"], c
    assert {c["text"] for c in vec["cases"] if c["lang"] == "ru" and c["date" if "date" in c else "from"] ==
            "2027-01-05" and c["form"] == "day" and "from" not in c} == {"5 янв"}           # no full stop


def test_every_answer_carries_the_words_the_apps_read(kit):
    """The keys suslik/docs/API.md lists under `Words`, in every language the desk speaks; an app never has its own."""
    import re

    import core_routes as R
    api = open(os.path.join(os.path.dirname(__file__), "..", "suslik", "docs", "API.md"), encoding="utf-8").read()
    block = api[api.index("- **`Words` keys** on the circles screens"):api.index("- **Offline.** Reads are ordinary")]
    keys = set(re.findall(r"`([a-zA-Z][\w.]*)`", block)) - {"Words"}
    assert {"send", "delete", "recoveryTypeBack", "needsServer", "label.inYourLanguage", "label.machineTranslation",
            "line.asks", "line.asks.none", "line.asks.allClear", "removePerson", "inviteLink", "askerWillSee", "held",
            "namesSomeone", "touches", "confirmHeld", "checkFailed", "enrol", "device.passkey",
            "reinvited", "budget.asks_day", "budget.days", "budget.scope.person", "homeTimeZone", "homeTimeZone.unset",
            "segment.morning", "segment.everyDay", "weekday.1", "wording.edited", "wording.placeholders",
            "wording.noPlaceholders", "narrow.waiting", "narrow.no_page", "grant.unnamed", "grant.unshown",
            "name.unsigned", "sign.cancelled", "sign.keyGone", "withdrawQuote", "yourData", "answers.approve",
            "circle.oldForm", "date.month.1", "date.day", "date.range", "circle.count", "circle.empty",
            "circle.blocks", "person.blocked", "part.kind.none.line", "members.edit", "circle.blocks.old",
            "circle.unblocked.line", "members.takeOut", "confirm.call.note", "ago.d"} <= keys

    def base(w):                                                   # a counted word is listed by its bare key
        return {k.split("#")[0] for k in w}
    for lang in ("en", "ru"):
        w = R.words(lang)
        assert keys <= base(w), keys - base(w)
    en, ru = R.words("en"), R.words("ru")
    assert {"asker.unchecked", "asker.new_device", "asker.record_note"} <= set(en)    # the asker page's source
    assert base(en) == base(ru), base(en) ^ base(ru)               # every word in both languages
    # a ru asker-page line names no one where the name would have to be declined (after a preposition, or as the one
    # shown or sent to) or would need a gender (a past-tense verb); where the nominative fits, it names the owner
    ru_drops = {k: {"{owner}"} for k in (
        "asker.check_code_next", "asker.check_title", "asker.failed", "asker.from_auto", "asker.held",
        "asker.placeholder", "asker.placeholder_more", "asker.unchecked", "asker.unconfirmed",   # declined
        "asker.check_started", "asker.confirmed")}                                                 # a gender
    for k in base(en):                                             # with the same placeholders in every form
        assert set().union(*(re.findall(r"{\w+}", v) for x, v in en.items() if x.split("#")[0] == k)) - \
            ru_drops.get(k, set()) == \
            set().union(*(re.findall(r"{\w+}", v) for x, v in ru.items() if x.split("#")[0] == k)), k
    kit.setup_person()
    s, out = kit.call("GET", "/v1/trust-circles")
    assert keys <= base(out["words"])


@pytest.mark.parametrize("where, counted", [("core_words.json", 25), ("vectors/words.json", 1)])
def test_counted_words_carry_every_plural_form_of_their_language(where, counted):
    """In every words file the apps or the page read (the server's and the apps' own), a word with a count has no bare
    key, only "<key>#<form>" for exactly its language's CLDR forms, each with the count in it; each language's map
    says which language it is ("lang", metadata, not a word)."""
    import re

    import plural as PL
    with open(os.path.join(os.path.dirname(PL.__file__), where), encoding="utf-8") as f:
        words = json.load(f)
    words = words.get("langs", words)
    assert set(words) == set(PL.FORMS)
    bases = {}
    for lang, w in words.items():
        assert w["lang"] == lang                                   # the language actually in this map
        forms = {}
        for k, v in w.items():
            if k == "lang":
                continue
            if "#" not in k:
                assert "{n}" not in v, f"{lang} {k}: a counted word needs its plural forms, not a bare key"
                continue
            key, form = k.split("#")
            assert form in PL.FORMS[lang], f"{lang} {k}: {lang} has no form {form!r}"
            assert "{n}" in v, f"{lang} {k}: a plural form without its count"
            assert key not in w, f"{lang} {key}: a bare key beside its forms"
            forms.setdefault(key, set()).add(form)
        for key, got in forms.items():
            assert got == set(PL.FORMS[lang]), f"{lang} {key}: forms {sorted(got)}, not {list(PL.FORMS[lang])}"
        bases[lang] = set(forms)
    assert bases["en"] == bases["ru"] and len(bases["en"]) == counted, bases
    assert not re.search(r"{\w+}", words["en"]["lang"] + words["ru"]["lang"])
    assert "дн." not in json.dumps(words["ru"], ensure_ascii=False)      # full forms, never the abbreviation
    for k, v in words["ru"].items():          # a name cannot be declined, nor its gender guessed: nominative, first
        assert "(а)" not in v, f"ru {k}: {v}"
        assert not re.search(r"(?i)(^|\s)(от|для|у|к|ко|с|со|о|об|при|по|без|про|до|из|за) \{(person|owner)\}", v), \
            f"ru {k}: a declined name: {v}"
        assert "Suslik" not in v, f"ru {k}: the Russian words say Суслик, not Suslik: {v}"


def test_the_plural_forms_follow_cldr_and_the_shared_vectors():
    import plural as PL
    en = {0: "other", 1: "one", 2: "other", 5: "other", 11: "other", 21: "other", 22: "other", 25: "other"}
    ru = {0: "many", 1: "one", 2: "few", 5: "many", 11: "many", 21: "one", 22: "few", 25: "many"}
    assert {n: PL.plural("en", n) for n in en} == en
    assert {n: PL.plural("ru", n) for n in ru} == ru
    assert PL.plural("ru", 1.5) == PL.plural("en", 1.5) == "other"
    with open(os.path.join(os.path.dirname(PL.__file__), "plural_vectors.json"), encoding="utf-8") as f:
        vec = json.load(f)
    ns = [0, 1, 2, 3, 4, 5, 11, 12, 14, 21, 22, 25, 101, 111, 1001]
    assert {lang: list(m) for lang, m in vec.items()} == {lang: [str(n) for n in ns] for lang in PL.FORMS}
    for lang, m in vec.items():
        for n, form in m.items():
            assert PL.plural(lang, int(n)) == form, (lang, n)
        assert set(m.values()) == set(PL.FORMS[lang]) - {"other"} if lang == "ru" else set(PL.FORMS[lang])
    assert PL.plural("xx", 1) == "other"                           # never throws, like the page's


def test_the_server_fills_a_count_with_its_languages_form():
    import core_routes as R
    import plural as PL
    ru, en = R.words("ru"), R.words("en")
    assert [PL.counted(ru, "line.asks", n) for n in (1, 3, 11, 21, 22, 25)] == [
        "1 вопрос ждёт вас", "3 вопроса ждут вас", "11 вопросов ждут вас", "21 вопрос ждёт вас", "22 вопроса ждут вас",
        "25 вопросов ждут вас"]
    assert [PL.counted(en, "summary.line", n) for n in (1, 2)] == [
        "1 answer went automatically", "2 answers went automatically"]
    assert [PL.counted(ru, "summary.line", n) for n in (1, 3, 5)] == [
        "Автоматически ушёл 1 ответ", "Автоматически ушло 3 ответа", "Автоматически ушло 5 ответов"]
    assert PL.counted(en, "auto.line", 3, total=5) == "Unedited sends in a row: 3 of 5 recommended"
    assert R.words("xx")["lang"] == "en"                           # the fallback says it is English


def test_an_invite_says_when_it_was_opened_and_that_someone_joined(kit):
    kit.setup_person()
    s, out = kit.call("GET", "/v1/askers")
    assert s == 200, out
    (p,) = out["people"]
    (inv,) = p["invites"]
    assert inv["state"] == "used" and inv["line"] == out["words"]["line.invite.used"] == "Joined on {date}"
    assert inv["opened_at"] == kit.desk.db.one("SELECT at FROM creds WHERE asker=?", kit.asker)["at"]
    assert p["devices"][0]["state"] == "confirmed"


def test_a_persons_summary_counts_the_days_and_trips_told(kit):
    kit.setup_person()
    for vals in ({"days": {"2027-01-20": "busy", "2027-01-21": "free"}, "trips": []},
                 {"days": {"2027-01-21": "free"}, "trips": [{"from": "2027-02-01", "to": "2027-02-04", "country": "XM"}]},
                 {"days": {}, "trips": [{"from": "2027-02-01", "to": "2027-02-04", "country": "XM"},
                                        {"from": "2027-03-10", "to": "2027-03-12", "country": None}]}):
        kit.desk.db.x("INSERT INTO released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at) "
                      "VALUES('ak_X', ?, 'availability', '[]', '[]', ?, ?)", kit.person, json.dumps(vals), NOW)
    s, out = kit.call("GET", "/v1/askers")
    (p,) = out["people"]
    assert p["summary"] == {"released_days": 2, "released_trips": 2, "line": "Told about 2 days and 2 trips"}


def test_settings_fill_every_line_from_the_words(kit):
    """No empty `line` reaches the apps: each calendar says how it is sorted, each trip that it is confirmed, and the
    asker address where invite links open, or that it must be set first."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 1)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert s == 200 and out["calendars"] == [], out          # the day signer decides whose each is: nothing to list
    import daysign as DS
    cal = DS.calendar_hash(kit.CAL)
    kit.owner.commit("changes", "calendar.classify", f"calendar:{cal}", {"calendar": cal, "class": "mine"})  # older app
    s, out = kit.call("GET", "/v1/circles-settings")
    assert s == 200, out
    w = out["words"]
    assert out["calendars"] and all(c["line"] == w[f"calendar.{c['class']}" if c["class"] else "isThisYourCalendar"]
                                    for c in out["calendars"])
    assert all(t["line"] == w["line.trip.confirmed"] and t["sources"] == [] for t in out["trips"])   # his own word
    assert out["asker_host"]["line"] == w["line.askerHost"].replace("{host}", HOST) and HOST in out["asker_host"]["line"]
    assert w["empty.calendars"] and w["empty.trips"]
    kit.desk.host = None
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["asker_host"]["line"] == w["invite.refused.no_host"]


def test_settings_list_a_found_trip_until_he_says_it_is_not_right(kit):
    """Suslik finds his trips itself (graph-tools/trip_detect.py) and never asks; Settings lists each one the day
    signer signed, and "Not right?" signs a deleted trip.confirm of its id: from then on it is neither listed nor
    signed, and a deleted trip is no confirmed one either."""
    import reader as RD
    found = "tf_" + "1f" * 16
    intents = {"availability": "free_busy_travel_day", "whereabouts": "country"}
    kit.setup_person(intents=intents)
    kit.owner.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": ["ct_open"], "intents": intents, "trip_lead_days": 3, "quotes_auto": False})
    RD.write_json(os.path.join(kit.dir, "trips-found", "candidates.json"), {"v": 1, "at": kit.clock(), "trips": [
        {"id": found, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": "Fredburg", "events": [],
         "contours": ["ct_open"], "held": False, "sources": ["notes"]}]})
    kit.days(kit.person, "2027-01-27", 1)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert s == 200, out
    assert out["trips"] == [{"id": found, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": None,
                             "sha": None, "state": "candidate", "line": out["words"]["line.trip.found"],
                             "sources": ["notes"]}]                      # where Suslik found it, for his app
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "trip.confirm", f"trip:{found}", {"trip": found, "contours": [], "deleted": True})]))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["trips"] == []
    kit.days(kit.person, "2027-01-27", 1)
    assert not os.path.exists(os.path.join(kit.dir, "days", kit.person, "trips", f"{found}.json"))


def test_a_found_trip_names_its_sources_or_is_not_listed(monkeypatch):
    """`sources` is "calendar", "notes" or both, in that order; a signed list that says anything else, or nothing, is
    not one his app can name a source from: that trip is not listed."""
    import core_release as CR
    trip = {"id": "tf_" + "4c" * 16, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": None,
            "held": False}
    for sources, ok in ((["calendar"], True), (["notes"], True), (["calendar", "notes"], True), ([], False),
                        (["notes", "calendar"], False), (["notes", "notes"], False), (["mail"], False),
                        ("notes", False), (None, False)):
        found = {"obj": {"k": "found", "export_seq": 1, "trips": [{**trip, "sources": sources}]}}
        monkeypatch.setattr(CR.ReleaseStore, "_signed", lambda self, rel, signer, kind, f=found:
                            f if kind == "found" else {"obj": {"export_seq": 1}})
        got = CR.ReleaseStore("/nonexistent", {}, NOW).found_trips()
        assert got == ([{**trip, "sources": sources}] if ok else []), sources


def test_settings_list_a_held_found_trip_and_his_not_right_on_its_days(kit):
    """A found trip no one may receive still makes its days busy: Settings lists it, held, with "Not right?". That
    signs its dates as well as its id, and from then on no found trip on those days is listed, whatever its id (the
    next run may cite one item more and give it a new one)."""
    import reader as RD
    held, again = "tf_" + "2e" * 16, "tf_" + "3d" * 16
    kit.setup_person(intents={"availability": "free_busy_travel_day", "whereabouts": "country"})
    RD.write_json(os.path.join(kit.dir, "trips-found", "candidates.json"), {"v": 1, "at": kit.clock(), "trips": [
        {"id": held, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": None, "events": [],
         "contours": ["ct_open"], "held": True, "sources": ["notes"]}]})
    kit.days(kit.person, "2027-01-27", 1)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert s == 200, out
    w = out["words"]
    assert out["trips"] == [{"id": held, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": None,
                             "sha": None, "state": "held", "line": w["line.trip.held"], "sources": ["notes"]}]
    assert w["line.trip.held"] != w["line.trip.found"]
    path = os.path.join(kit.dir, "days", "found.json")
    with open(path, "rb") as f:
        listed = f.read()
    os.remove(os.path.join(kit.dir, "trips-found", "candidates.json"))
    kit.days(kit.person, "2027-01-27", 1)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["trips"] == []
    with open(path, "wb") as f:                                 # the older list, still signed: stale
        f.write(listed)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["trips"] == []
    signed = json.loads(listed)
    signed["obj"]["export_seq"] += 100                          # newer than the head, but no longer the signer's
    with open(path, "w", encoding="utf-8") as f:
        json.dump(signed, f)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["trips"] == []
    RD.write_json(os.path.join(kit.dir, "trips-found", "candidates.json"), {"v": 1, "at": kit.clock(), "trips": [
        {"id": held, "from": "2027-01-25", "to": "2027-01-26", "country": "DE", "city": None, "events": [],
         "contours": ["ct_open"], "held": True, "sources": ["notes"]}]})
    kit.days(kit.person, "2027-01-27", 1)
    s, out = kit.call("GET", "/v1/circles-settings")
    assert [t["id"] for t in out["trips"]] == [held]
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([
        ("release", "trip.confirm", f"trip:{again}", {"trip": again, "contours": [], "deleted": True,
                                                      "from": "2027-01-26", "to": "2027-01-28", "country": "DE"})]))
    assert s == 200, out
    s, out = kit.call("GET", "/v1/circles-settings")
    assert out["trips"] == []                                   # before the day signer's next run too


def test_settings_list_every_languages_templates_changed_or_not(kit):
    """The standard texts are there to edit before the owner has changed any: one entry per language pack, with his
    own texts where he has some. A change for a language with no pack shows nowhere and breaks nothing."""
    import render as RN
    kit.setup_person()

    def wording():
        s, out = kit.call("GET", "/v1/circles-settings")
        assert s == 200, out
        return {x["lang"]: x for x in out["wording"]}
    w = wording()
    assert list(w) == RN.languages() and {"en", "ru"} <= set(w)
    assert all(x["templates"] == {} and x["defaults"] == RN.pack(k)["t"] for k, x in w.items())
    mine = {"refusal": RN.pack("en")["t"]["refusal"] + " Sorry."}
    for lang in ("en", "zz"):
        kit.owner.commit("release", "wording.set", f"wording:{lang}", {"lang": lang, "templates": mine})
    w = wording()
    assert list(w) == RN.languages()
    assert w["en"]["templates"] == mine and w["en"]["defaults"] == RN.pack("en")["t"] and w["ru"]["templates"] == {}


def test_an_automatic_answer_is_what_the_sender_checks_and_needs_the_switch(kit):
    """Phase 3: at a release moment desk-core hands desk-gate {type: "auto", ask, switches, rows, manifest, flag, parse,
    slot_at} for an open ask the owner's signed switch covers, and the sender (_check_auto) accepts exactly that item."""
    import core_sched as S
    import sender as SND
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    assert out["results"][0]["state"] == "queued", out
    kit.days(kit.person, "2027-01-20", 3)                 # the manifest starts today; the asked days are later
    # no switch: the second ask stays a card
    second = another_day(kit)
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", kit.signed([
        ("release", "auto_switch.set", f"auto:{kit.circle}:availability",
         {"circle": kit.circle, "intent": "availability", "on": True})]))
    assert s == 200, out
    state = sender_state(kit, second)
    state.asks[second]["cred"] = AS.cred_sha256(kit.cred_pub)
    assert S.auto_release(kit.desk, NOW + 3600_000) == []     # no draft of Suslik's: nothing goes, never the template
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", second)["state"] == "open"
    text = kit.auto_ready(second)
    sent = S.auto_release(kit.desk, NOW + 3600_000)
    assert [x["ask"] for x in sent] == [second] and sent[0]["body"] == text
    assert answers(kit, second) == [] and not [i for i in kit.call("GET", "/v1/outbound", query={
        "after": "0", "wait": "0"}, router=kit.gate)[1]["items"] if i["item"]["type"] == "auto"]   # not co-signed yet
    kit.cosign()
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    (it,) = [i["item"] for i in ob["items"] if i["item"]["type"] == "auto"]
    assert set(it) == {"type", "ask", "switches", "rows", "manifest", "flag", "hisdays", "parse", "bind", "cosig",
                       "slot_at", "approved", "draft"} \
        and set(it) <= D.OUTBOUND_KEYS
    assert it["bind"]["obj"]["body_sha256"] == P.dhash({"text": text}) and it["draft"]["obj"]["text"] == text
    ledger = SND.Ledger()
    res = SND.check_outbound(it, state, ledger, NOW)
    assert res.ok, res.code
    assert SND.check_approved(it["approved"], state.rel, kit.person) == it["approved"]["C"]   # the first answer's proof
    for gone in (None, {**it["approved"], "C": "00" * 32}):        # no proof, or one that is not the owner's decision
        bad = {**json.loads(json.dumps(it)), "approved": gone}
        assert SND.check_outbound(bad, state, ledger, NOW).code == "first_ask"
    bad = json.loads(json.dumps(it))
    bad["switches"] = []
    assert SND.check_outbound(bad, state, ledger, NOW).code == "auto_off"
    bad = json.loads(json.dumps(it))
    bad["rows"][0]["obj"]["state"] = "free"
    assert not SND.check_outbound(bad, state, ledger, NOW).ok
    S.drop_sent(kit.desk, kit.desk.db.one("SELECT expires_at FROM asks WHERE id=?", second)["expires_at"])
    assert kit.desk.load_card(second) is None                 # decided and past its ask_ttl: its open text is gone


def test_an_automatic_answer_falls_back_when_the_day_signer_holds_it(kit):
    """A pattern the owner never labelled himself (the day signer's flag says auto: false) keeps the ask a card."""
    import core_sched as S
    (s, out), _ = kit.decide(kit.decision_leaves(ready_ask(kit)))
    assert out["results"][0]["state"] == "queued", out
    kit.days(kit.person, "2027-01-20", 3, labelled_by="model")
    second = another_day(kit)
    card, _ = kit.card(second)
    assert card["flag"]["obj"]["flag"] is False and card["flag"]["obj"]["auto"] is False
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", kit.signed([
        ("release", "auto_switch.set", f"auto:{kit.circle}:availability",
         {"circle": kit.circle, "intent": "availability", "on": True})]))
    assert s == 200, out
    assert S.auto_release(kit.desk, NOW + 3600_000) == []       # desk-core holds it by the card's flag, draft or not
    assert [x["reason"] for x in opened_summary(kit)["fell_back"]] == ["auto_blocked"]
    assert kit.card(second)[0] is not None


def test_desk_core_publishes_its_heads_for_the_readers_trigger(kit):
    import dirty
    kit.setup_person()
    with open(os.path.join(kit.dir, "desk", "heads.json"), encoding="utf-8") as f:
        pub = json.load(f)
    assert pub["heads"] == kit.owner.state().heads
    # the day signer has no marks yet: a run is due; with marks at these heads and a fresh head file, it is not
    head = {"obj": {"at": NOW}}
    CH.write_atomic(os.path.join(kit.dir, "days", "head.json"), json.dumps(head).encode())
    heads_file = os.path.join(kit.dir, "desk", "heads.json")
    assert dirty.due(kit.dir, "day-signer", heads_file, os.path.join("days", "head.json"), 3600_000, NOW)
    for c, h in pub["heads"].items():
        CH.write_atomic(os.path.join(kit.dir, "marks", "day-signer", f"{c}.json"), json.dumps({"head": h}).encode())
    assert not dirty.due(kit.dir, "day-signer", heads_file, os.path.join("days", "head.json"), 3600_000, NOW)

# ------------------------------------------------------------------------------------------------ his days
# desk-core drafts a question about days only from the day signer's his-days statement: the card answers HIS dates,
# names the statement it drew on, and has no draft where the statement says there is none. A substituted reading has
# no statement. desk-core never works out his dates itself.

WEDNESDAY = {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-20"}, "slot": None,
                       "topic": None}], "about": "owner", "lang": "en"}
COUNTRY = {"availability": "free_busy_day", "whereabouts": "country"}


@pytest.fixture
def his_kit(tmp_path):
    """Home in Berlin; the asker in Tokyo asks about Wednesday 20 January."""
    k = Kit(tmp_path, parse=WEDNESDAY)
    k.home_zone = "Europe/Berlin"
    return k


def _his_ask(kit, intents=COUNTRY, tz="Asia/Tokyo"):
    kit.setup_person(intents=intents)
    kit.days(kit.person, "2027-01-19", 4)
    a, s, out = kit.ask(text="Are you free on Wednesday?", tz=tz)
    assert s == 200, out
    kit.desk.process_pending()
    return a


def test_a_question_from_another_zone_is_answered_for_his_own_date(his_kit):
    kit = his_kit
    """Wednesday asked from Tokyo begins on his Tuesday afternoon in Berlin: the card answers his Wednesday, says it
    is his ("in Germany"), names the statement, and the senders take the answer with it."""
    a = _his_ask(kit)
    card, _ = kit.card(a)
    (p,) = card["parts"]
    assert p["status"] == "draft" and p["range"] == {"from": "2027-01-20", "to": "2027-01-20"}
    assert p["rows"] == [f"d:{kit.person}:2027-01-20"]
    his = card["hisdays"]["obj"]
    assert his["parts"][0]["dates"] == ["2027-01-20"] and his["parts"][0]["dropped"] == ["2027-01-19"]
    assert his["parts"][0]["name_place"] is True and card["hisdays_sha256"] == P.dhash(his)
    assert "Germany" in card["body"]["text"]
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-20"})
    kit.desk.draft_and_sign(a)
    state = sender_state(kit, a)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, a)
    assert it["hisdays"]["obj"]["id"] == f"h:{kit.person}:{a}"
    res = SND.check_outbound(it, state, SND.Ledger(), kit.clock())
    assert res.ok, res.code


def test_no_draft_where_his_date_cannot_be_told_as_his(his_kit):
    kit = his_kit
    """A circle that may not know where he is: the Tokyo Wednesday touches two of his days, and the card says so."""
    a = _his_ask(kit, intents={"availability": "free_busy_day"})
    card, _ = kit.card(a)
    assert card["parts"][0]["status"] == "no_draft" and card["parts"][0]["reason"] == "two_days"
    assert card["body"] is None and card["hisdays"]["obj"]["parts"][0]["reason"] == "two_days"


def test_a_meeting_at_his_night_has_no_draft(his_kit):
    kit = his_kit
    kit.parse = {"asks": [{"intent": "meeting_request", "range": None,
                           "slot": {"start": "2027-01-20T09:00", "minutes": 60}, "topic": None}],
                 "about": "owner", "lang": "en"}                        # 01:00 his time
    a = _his_ask(kit, intents={"meeting_request": "free_busy_day"})
    assert kit.card(a)[0]["parts"][0]["reason"] == "night"


def test_the_card_waits_for_the_statement_and_is_drafted_when_it_comes(his_kit):
    kit = his_kit
    kit.his_days_waits = True
    a = _his_ask(kit)
    card, _ = kit.card(a)
    assert card["parts"][0]["reason"] == "stale" and card["hisdays"] is None
    assert os.path.exists(os.path.join(kit.dir, "check-in", "hisdays", f"{a}.json"))
    kit.release_run()
    kit.desk.redraft_waiting()
    card, _ = kit.card(a)
    assert card["parts"][0]["status"] == "draft" and card["hisdays"] is not None


def test_a_statement_for_another_question_is_not_drafted_from(his_kit):
    kit = his_kit
    """The statement must be for this very ask, its time, zone and reading: one the day signer made for another
    reading (a parse of the same words asked another day) is asked for again, never used."""
    a = _his_ask(kit)
    path = os.path.join(kit.dir, "days", "hisdays", f"{kit.person}_{a}.json")
    s = json.load(open(path))
    s["obj"]["asked_at"] -= 86_400_000
    json.dump(compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "hisdays", s["obj"]), open(path, "w"))
    kit.his_days_waits = True
    kit.desk.draft_and_sign(a)
    card, _ = kit.card(a)
    assert card["hisdays"] is None and card["parts"][0]["reason"] == "stale"


def test_a_request_goes_once_its_question_is_answered(his_kit):
    kit = his_kit
    a = _his_ask(kit)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-20"})
    kit.desk.draft_and_sign(a)
    req = os.path.join(kit.dir, "check-in", "hisdays", f"{a}.json")
    assert os.path.exists(req)
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "queued", out
    kit.desk.drop_his_requests()
    assert os.path.exists(req)                              # its answer still waits at its slot
    kit.desk.db.x("UPDATE decisions SET state='sent' WHERE ask=?", a)
    kit.desk.drop_his_requests()
    assert not os.path.exists(req)


def test_an_answer_about_his_other_date_never_goes_automatically():
    """The senders take an automatic answer only about the asker's own dates, whole; desk-core falls back first."""
    base = {"device": "confirmed", "first": False, "body": {"text": "x"}, "flag": {"obj": {"flag": False, "auto": True}},
            "parse": {"obj": {"parse": WEDNESDAY}}}
    plain = {"n": 0, "dates": ["2027-01-20"], "cut": {}, "dropped": [], "name_place": False, "whole": False,
             "reason": None}
    assert S._his_plain({**base, "hisdays": {"obj": {"parts": [plain]}}})
    for over in ({"dropped": ["2027-01-19"]}, {"name_place": True}, {"cut": {"2027-01-20": ["morning", "afternoon"]}},
                 {"dates": ["2027-01-19"]}, {"whole": True}):
        assert not S._his_plain({**base, "hisdays": {"obj": {"parts": [{**plain, **over}]}}}), over


def test_desk_core_never_works_out_his_dates_itself():
    """His dates come from the day signer's statement only: no module of desk-core imports the his-days rules, and
    drafting never reads the owner's home zone (desk-core's own summaries do, for his "today")."""
    import ast
    import inspect
    from pathlib import Path

    import core_desk
    root = Path(__file__).resolve().parent.parent / "frontdesk"
    for f in sorted(root.glob("core*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names} | \
            {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        assert not {"hisdays", "daysign"} & names, f.name
    for fn in (core_desk.Desk.draft, core_desk.Desk._part, core_desk.Desk.his_statement, core_desk.Desk.render_body):
        assert "home_tz" not in inspect.getsource(fn), fn.__name__


def test_an_answer_whose_his_days_moved_since_the_card_goes_back_to_him(his_kit):
    """The day signer's later statement says other dates than the card he signed: nothing is queued, the card is
    drafted again."""
    kit = his_kit
    a = _his_ask(kit)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-20"})
    kit.desk.draft_and_sign(a)
    leaves = kit.decision_leaves(a)
    path = os.path.join(kit.dir, "days", "hisdays", f"{kit.person}_{a}.json")
    s = json.load(open(path))
    s["obj"]["parts"][0]["cut"] = {"2027-01-20": ["afternoon", "evening"]}
    json.dump(compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "hisdays", s["obj"]), open(path, "w"))
    (st, out), _ = kit.decide(leaves)
    assert out["results"][0]["state"] == "changed", out
    assert answers(kit, a) == []


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
