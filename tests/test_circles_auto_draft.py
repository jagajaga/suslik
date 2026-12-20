# SPDX-License-Identifier: AGPL-3.0-only
"""An automatic circle sends Suslik's answer if the owner does not (frontdesk/core_sched.py `auto_release`,
`auto_item`; frontdesk/sender.py `auto_draft`; frontdesk/draftcheck.py `drafted`; PROTOCOL.md §10 "Suslik's written
answer"): what goes at the release moment is the drafter's text, exactly, after the checks an answer the owner sends
passes (the senders' row check of every fact it was given, the draft check, the circle's policy then); with no ready
answer, or any check failing, nothing goes and the question waits for him, never a template in its place. Invented
names, ids and keys only."""
import json
import os

import pytest

import assertion as AS
import chains as CH
import compkey
import core_decide as D
import core_sched as S
import daysign as DS
import draftcheck as DC
import proto as P
import sender as SND
from frontdesk_core_kit import NOW, Kit
from test_frontdesk_core import another_day, answers, opened_summary, ready_ask, sender_state
from test_frontdesk_core_review import _suspend, auto_on, first_then_another

RELEASE = NOW + 3600_000                    # a release moment: the digest's (NOW + 15 min) plus 45 minutes
MOMENT = RELEASE - S.RELEASE_DELAY_MS


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def autos(kit):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    return [i["item"] for i in ob["items"] if i["item"]["type"] == "auto"]


def fell(kit):
    return [x["reason"] for x in (opened_summary(kit) or {"fell_back": []})["fell_back"]]


def is_open(kit, a):
    return kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


def card_item(kit, a):
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200, out
    (it,) = [c for c in out["cards"] if c["card"] and c["card"]["obj"]["ask"] == a]
    return it, out["words"]


def checker(kit, a):
    """The senders' state for the ask, as desk-gate holds it: the device credential that sent it."""
    state = sender_state(kit, a)
    state.asks[a]["cred"] = AS.cred_sha256(kit.cred_pub)
    return state


# ------------------------------------------------------------------------------------------------ what goes

def test_what_goes_by_itself_is_suslik_s_draft_and_every_checker_takes_it(kit):
    """The owner's decision: "send Suslik's answer if I don't". The draft's text is what desk-core binds, what the
    real day signer co-signs after its own checks, what the senders' check passes, and what the summary says went."""
    first, a = first_then_another(kit)
    auto_on(kit)
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    template = kit.card(a)[0]["body"]["text"]
    assert text != template
    (sent,) = S.auto_release(kit.desk, RELEASE)
    assert sent["ask"] == a and sent["body"] == text
    assert not is_open(kit, a) and autos(kit) == []                 # nothing leaves before the day signer co-signs
    got = DS.cosign(kit.dir, kit.clock(), state_dir=kit.ds_state)  # the real day signer, its own checks
    assert got["signed"] == 1, got
    S.collect_cosigns(kit.desk, kit.clock())
    (it,) = autos(kit)
    assert set(it) <= D.OUTBOUND_KEYS and {"draft", "verdict"} <= set(it)
    assert it["draft"]["obj"]["text"] == text and it["bind"]["obj"]["body_sha256"] == P.dhash({"text": text})
    res = SND.check_outbound(it, checker(kit, a), SND.Ledger(), kit.clock())
    assert res.ok and res.auto and res.body == text, res.code
    assert [x["body"] for x in opened_summary(kit)["sent"]] == [text]
    assert template.encode() not in json.dumps(it, ensure_ascii=False).encode()


def test_with_no_ready_draft_nothing_goes_and_never_the_template(kit):
    """A drafter that wrote nothing, or none at all: the question waits for him, though a template could be rendered."""
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    assert kit.card(a)[0]["body"] is not None and kit.card(a)[0]["ready"]
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["no_draft"] and autos(kit) == []
    kit.drafting()
    kit.model.answers = [RuntimeError("down")]
    kit.desk.suggest(a)                                            # the model away: no draft yet
    assert S.auto_release(kit.desk, RELEASE + 86400_000) == []
    assert is_open(kit, a) and autos(kit) == []


@pytest.mark.parametrize("kind", ["holding", "decline"])
def test_a_holding_reply_or_a_polite_no_never_goes_by_itself(kit, kind):
    first, a = first_then_another(kit)
    kit.drafting({"kind": kind, "text": "Thanks, I'll come back to you on this.", "preview": "", "used": [],
                  "missing": []})
    auto_on(kit)
    assert kit.desk.read_open(a)["suggestion"]["state"] == "ready"
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["not_an_answer"]


def test_the_draft_goes_only_once_draft_check_passed_its_very_text(kit):
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    text = kit.auto_ready(a, verdict=None)
    assert S.auto_release(kit.desk, RELEASE) == []                 # asked, not yet answered
    assert fell(kit) == ["checking"]
    kit.auto_verdict(a, text + " ")                                # a verdict over another text is not this one's
    assert S.auto_release(kit.desk, RELEASE + 86400_000) == [] and is_open(kit, a)


@pytest.mark.parametrize("cls", ["held", "failed"])
def test_a_draft_draft_check_held_or_could_not_check_waits_for_him(kit, cls):
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    kit.auto_ready(a, verdict=cls)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["held"]


def test_a_held_check_of_his_own_words_blocks_it(kit):
    """The Android review: auto_release ignored check_held. His own text held by the draft check (he has to confirm
    it again), or any text of his sent to the check: he is answering, and nothing goes by itself."""
    first, a = first_then_another(kit)
    auto_on(kit)
    mine = "Sorry, I am away then."
    kit.ask_check(a, mine)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert fell(kit) == ["writing"]
    obj = {"v": 1, "k": "verdict", "body_sha256": P.dhash({"text": mine}), "class": "held", "detail": "",
           "at": kit.clock()}
    CH.write_atomic(os.path.join(kit.dir, "check-out", f"{a}.json"), json.dumps(
        compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", obj)).encode())
    assert kit.check_state(a) == ("done", "held")
    assert kit.card(a)[0]["ready_reason"] == "check_held"
    assert S.auto_release(kit.desk, RELEASE + 86400_000) == [] and is_open(kit, a)
    assert fell(kit)[-1] == "check_held"


def test_his_check_of_the_draft_itself_does_not_stop_it(kit):
    """Tapping Send on the draft checks the very same text: it is still Suslik's answer that goes, once."""
    first, a = first_then_another(kit)
    auto_on(kit)
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    kit.ask_check(a, text)
    assert [x["ask"] for x in S.auto_release(kit.desk, RELEASE)] == [a]


@pytest.mark.parametrize("what", ["hold", "suspended", "over_budget"])
def test_a_hold_a_suspension_or_being_over_budget_blocks_it(kit, what):
    first, a = first_then_another(kit)
    auto_on(kit)
    if what == "hold":
        kit.desk._alert(kit.person, "sweep")
    elif what == "suspended":
        _suspend(kit, True)
    else:
        kit.desk.db.x("UPDATE asks SET collapsed=1 WHERE id=?", a)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == [what] and autos(kit) == []


def test_a_first_answer_to_a_new_person_waits_for_him(kit):
    a = ready_ask(kit)
    auto_on(kit)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["first_ask"]


def test_a_fact_that_changed_since_the_draft_keeps_it_waiting(kit):
    """The senders' row check: every row the draft was written from still passes, saying the same. A changed fact
    has the drafter write again (and that draft waits for the next digest); here the draft still there was written
    from other facts than the rows say now (the 22nd free, no row for it), before the drafter looked again."""
    import draft_schema as DSC
    first, a = first_then_another(kit)
    auto_on(kit)
    o = kit.desk.read_open(a)
    d = o["suggestion"]["signed"]["obj"]
    o["suggestion"]["signed"] = compkey.sign_obj(kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "draft",
                                                 {**d, "context_sha256": DSC.context_sha256([], None, [])})
    kit.desk._write_open(a, o)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["auto_context"]


def test_the_circles_policy_at_release_time_decides(kit):
    """The circle's policy changed since the draft was written (it shares his whereabouts now): the draft was written
    for another circle than the one there is, and nothing goes. Switched off since: nothing goes either."""
    first, a = first_then_another(kit)
    auto_on(kit)
    pol = SND.release_state(kit.owner.state()).policies[kit.circle]
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": pol["contours"], "intents": {**pol["intents"], "whereabouts": "country"},
        "trip_lead_days": 3, "quotes_auto": False})
    assert S.auto_release(kit.desk, RELEASE) == [] and is_open(kit, a)
    assert fell(kit) == ["auto_context"]
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", kit.signed([
        ("release", "auto_switch.set", f"auto:{kit.circle}:availability",
         {"circle": kit.circle, "intent": "availability", "on": False})]))
    assert s == 200, out
    n = len(fell(kit))
    assert S.auto_release(kit.desk, RELEASE + 86400_000) == [] and is_open(kit, a)
    assert len(fell(kit)) == n                                     # not an automatic circle now: nothing to say


def test_only_what_he_had_in_front_of_him_at_the_digest_goes(kit):
    """A draft ready after the digest's moment (or an ask that came after it) waits for the next digest's release:
    he has had it in front of him for the whole delay before it goes."""
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    received = kit.clock() - 120_000                               # the ask came two minutes before its draft
    kit.desk.db.x("UPDATE asks SET received_at=? WHERE id=?", received, a)
    assert kit.auto_ready(a)
    ready = kit.desk.read_open(a)["suggestion"]["ready_at"]
    assert ready == kit.clock()
    for moment in (received - 1, ready - 1):                       # before the ask; after it, before its draft
        assert S.auto_release(kit.desk, moment + S.RELEASE_DELAY_MS) == []
        assert is_open(kit, a) and fell(kit) == []                 # not fallen back: it is for the next one
    assert [x["ask"] for x in S.auto_release(kit.desk, ready + S.RELEASE_DELAY_MS)] == [a]


# ------------------------------------------------------------------------------------------------ the app

def test_the_app_is_told_whether_and_when_it_goes(kit):
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    it, words = card_item(kit, a)
    assert it["auto"] == {"goes": False, "release_at": None, "why": "no_draft"}
    kit.auto_ready(a, verdict=None)
    it, words = card_item(kit, a)
    assert it["auto"] == {"goes": False, "release_at": None, "why": "checking"}
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    kit.auto_verdict(a, text)
    it, words = card_item(kit, a)
    digest = kit.desk.today(kit.desk.home_tz())
    moments = [m for m in D.digest_moments(kit.desk, digest, kit.desk.view()) if m >= kit.clock()]
    assert it["auto"] == {"goes": True, "release_at": moments[0] + S.RELEASE_DELAY_MS, "why": None}
    assert words["auto.goes"] == "Goes automatically at {time} unless you answer first"
    _suspend(kit, True)
    it, _ = card_item(kit, a)
    assert it["auto"] == {"goes": False, "release_at": None, "why": "suspended"}


def test_an_ask_of_a_circle_that_does_not_answer_by_itself_says_nothing(kit):
    first, a = first_then_another(kit)
    it, _ = card_item(kit, a)
    assert it["auto"] is None


def test_desk_core_asks_draft_check_about_the_draft_as_soon_as_it_is_ready(kit):
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    kit.drafting()
    kit.desk.suggest(a)
    S.tick(kit.desk)
    with open(os.path.join(kit.dir, "check-in", f"{a}.auto.json"), encoding="utf-8") as f:
        req = json.load(f)
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    assert req["text"] == text and req["draft"] == kit.desk.read_open(a)["suggestion"]["signed"]
    assert kit.desk.db.one("SELECT 1 FROM checks WHERE ask=?", a) is None       # never his own check: no "writing"
    kit.auto_verdict(a, text)
    kit.desk.db.x("UPDATE asks SET state='closed' WHERE id=?", a)
    S.tick(kit.desk)
    assert not os.path.exists(os.path.join(kit.dir, "check-in", f"{a}.auto.json"))
    assert not os.path.exists(os.path.join(kit.dir, "check-out", f"{a}.auto.json"))


# ------------------------------------------------------------------------------------------------ draft-check

def test_draft_check_takes_only_a_proxy_signed_answer_over_exactly_its_text(kit):
    kit.setup_person()
    st = kit.owner.state()
    key = kit.owner.comp_keys["desk-llm-proxy"]
    obj = {"v": 1, "k": "draft", "ask_sha256": "ab" * 32, "asker": kit.asker, "context_sha256": "cd" * 32,
           "dropped": 0, "kind": "answer", "why": None, "text": "Free then.", "preview": None, "lang": "en",
           "used": [], "missing": [], "model": "m", "at": NOW}
    good = compkey.sign_obj(key, "desk-llm-proxy", "draft", obj)
    assert DC.drafted(good, "Free then.", st)
    assert not DC.drafted(good, "Free then!", st)
    assert not DC.drafted(compkey.sign_obj(key, "desk-llm-proxy", "draft", {**obj, "kind": "holding"}), "Free then.", st)
    assert not DC.drafted(compkey.sign_obj(P.new_key(), "desk-llm-proxy", "draft", obj), "Free then.", st)
    assert not DC.drafted(compkey.sign_obj(kit.owner.comp_keys["desk-core"], "desk-core", "draft", obj),
                          "Free then.", st)
    assert not DC.drafted({**good, "obj": {**obj, "text": "Busy."}}, "Busy.", st)
    assert not DC.drafted(None, "Free then.", st)


def test_the_real_draft_check_answers_desk_cores_request_and_a_failed_check_sends_nothing(kit):
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    kit.auto_ready(a, verdict=None)
    kit.draft_check_ready()
    out = kit.draft_check()
    assert out["checked"] == 1, out
    text = kit.desk.read_open(a)["suggestion"]["signed"]["obj"]["text"]
    v = S.auto_verdict(kit.desk, a, text)
    assert v is not None and v["obj"]["body_sha256"] == P.dhash({"text": text})
    if v["obj"]["class"] == "proceed":
        assert [x["ask"] for x in S.auto_release(kit.desk, RELEASE)] == [a]
    else:                                                          # no registry snapshot here: it cannot say clean
        assert S.auto_release(kit.desk, RELEASE) == [] and fell(kit) == ["held"]


# ------------------------------------------------------------------------------------------------ the checkers

def _cosign_entry(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, RELEASE)] == [a]
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        return a, json.load(f)


@pytest.mark.parametrize("what, code", [
    ("holding", "auto_draft"), ("other_ask", "auto_draft"), ("dropped", "auto_draft"), ("row_gone", "auto_context"),
    ("verdict_held", "held"), ("verdict_other", "verdict_mismatch"), ("no_verdict", "signed_shape"),
    ("his_other", "wrong_statement")])
def test_the_senders_and_the_day_signer_refuse_a_draft_item_desk_core_changed(kit, what, code):
    a, entry = _cosign_entry(kit)
    item = json.loads(json.dumps(entry["item"]))
    key = kit.owner.comp_keys["desk-llm-proxy"]
    d = item["draft"]["obj"]
    if what == "holding":
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {**d, "kind": "holding"})
    elif what == "other_ask":
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {**d, "ask_sha256": "ab" * 32})
    elif what == "dropped":
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {**d, "dropped": 1})
    elif what == "row_gone":
        item["rows"] = item["rows"][1:]
    elif what == "his_other":                                      # a his-days statement for another question,
        import draft_schema as DSC                                 # the draft written from it
        his = {**item["hisdays"]["obj"], "ask_sha256": "ab" * 32}
        item["hisdays"] = compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "hisdays", his)
        rel = SND.release_state(kit.owner.state())
        pol = SND._auto_policy(item, rel, kit.person, item["parse"]["obj"])[2]
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {
            **d, "context_sha256": DSC.context_sha256([r["obj"] for r in item["rows"]], his, DSC.not_ticked(pol))})
    else:
        v = {"v": 1, "k": "verdict", "body_sha256": P.dhash({"text": d["text"] if what == "verdict_held" else "x"}),
             "class": "held" if what == "verdict_held" else "proceed", "detail": "", "at": kit.clock()}
        item["verdict"] = None if what == "no_verdict" else \
            compkey.sign_obj(kit.owner.comp_keys["draft-check"], "draft-check", "verdict", v)
    st = SND.release_state(kit.owner.state())
    with open(os.path.join(kit.dir, "days", "head.json"), encoding="utf-8") as f:
        head = SND._signed(json.load(f), "head", st, "day-signer")
    with pytest.raises(SND.Refusal) as e:
        SND.cosign_check({"item": item, "bind": entry["bind"]}, st, head, SND.Ledger(), a, kit.clock())
    assert e.value.code == code
    state = checker(kit, a)
    full = {**item, "bind": entry["bind"], "cosig": {"sig": compkey.sign_obj(
        kit.owner.comp_keys["day-signer"], "day-signer", "bind", entry["bind"]["obj"])["sig"], "by": "day-signer"}}
    assert SND.check_outbound(full, state, SND.Ledger(), kit.clock()).code == code
    good = {**entry["item"], "bind": entry["bind"], "cosig": full["cosig"]}
    assert SND.check_outbound(good, state, SND.Ledger(), kit.clock()).ok


def test_a_refused_draft_goes_again_only_while_what_it_was_written_from_holds(kit):
    """A stale slice: desk-core fetches the rows again and re-queues Suslik's same draft; once a fact changed, the
    question is back in front of the owner instead."""
    a, entry = _cosign_entry(kit)
    DS.cosign(kit.dir, kit.clock(), state_dir=kit.ds_state)
    S.collect_cosigns(kit.desk, kit.clock())
    (it,) = autos(kit)
    kit.release_run()
    s, out = kit.notice("refused", a, code="older_than_head")
    assert out["state"] == "reissued", out
    again = autos(kit)[-1]
    assert again["draft"] == it["draft"] and again["bind"] == it["bind"]
    kit.days(kit.person, "2027-01-22", 1, state="free")
    s, out = kit.notice("refused", a, code="older_than_head")
    assert out["state"] == "changed" and is_open(kit, a), out


# ------------------------------------------------------------------------------------------------ the review of #270

SWIM = "I swim at the Northside pool every Sunday at seven."


def _kinds(rows):
    return sorted({r["obj"]["k"] for r in rows})


def test_an_automatic_circles_draft_is_written_without_his_own_words_and_parts(kit):
    """policy.set2 never lets quotes go by themselves (quotes_auto): a circle that answers by itself gets a draft
    written from his days and trips alone, so no quote or part of his can ride in what goes without him."""
    first, a = first_then_another(kit)
    pol = SND.release_state(kit.owner.state()).policies[kit.circle]
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {      # his likes are the circle's to hear
        "circle": kit.circle, "contours": pol["contours"], "intents": {**pol["intents"], "preference": "quotable"},
        "trip_lead_days": pol["trip_lead_days"], "quotes_auto": False})
    kit.quote(SWIM)
    kit.release_run()
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    o = kit.desk.read_open(a)
    assert "quote" in _kinds(kit.desk.context_rows(r, o, kit.desk._parse_of_open(r, o))["rows"])    # his to be told
    auto_on(kit)
    assert "quote" not in _kinds(kit.desk.context_rows(r, o, kit.desk._parse_of_open(r, o))["rows"])
    (sent,) = S.auto_release(kit.desk, RELEASE)
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        handed = json.load(f)
    assert set(_kinds(handed["item"]["rows"])) <= {"day", "trip"}
    assert SWIM not in json.dumps(handed, ensure_ascii=False)
    kit.cosign()
    (it,) = autos(kit)                                             # what reaches desk-gate
    assert set(_kinds(it["rows"])) <= {"day", "trip"} and SWIM not in json.dumps(it, ensure_ascii=False)


def test_an_answer_he_took_back_never_goes_by_itself(kit):
    """He answered, then took it back: the ask is open again, but its answer is never sent without him (the day
    signer and the senders refuse it as a replay), so desk-core neither binds it nor tells the app it goes."""
    from test_frontdesk_core_review import _gate_says, _undo
    first, a = first_then_another(kit)
    kit.decide(kit.decision_leaves(a))
    s, out = _undo(kit, a)
    assert s == 200, out
    assert _gate_says(kit, a, type="undone") == "undone" and is_open(kit, a)
    auto_on(kit)
    it, _ = card_item(kit, a)
    assert it["auto"] == {"goes": False, "release_at": None, "why": "undone"}
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["undone"]
    assert kit.desk.db.one("SELECT state FROM decisions WHERE ask=?", a)["state"] != "cosign"


def test_a_reading_he_picked_waits_for_him(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    card = kit.card(a)[0]
    kit.owner.commit("release", "parse.substitute", f"parse:{a}", {
        "ask": a, "ask_sha256": card["question"]["ask_sha256"], "parse": {**card["parse"]["obj"]["parse"],
                                                                          "about": "owner"}})
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["substitute"]


def test_without_an_answer_he_sent_this_person_nothing_goes(kit):
    """desk-core keeps the newest answer he sent the person (`approved`); without it, it binds nothing."""
    import core_decide as CD
    first, a = first_then_another(kit)
    auto_on(kit)
    os.remove(CD._approval_path(kit.desk, kit.person))
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["no_approval"]


def test_between_a_digest_and_its_release_the_app_is_told_that_release(kit, monkeypatch):
    """The draft was there at the digest's moment: it goes at that digest's release, 45 minutes on, even when the app
    asks in between (not at the next digest's)."""
    first, a = first_then_another(kit)
    auto_on(kit)
    import core_decide as CD
    monkeypatch.setattr(S, "auto_item", lambda *x, **k: (None, {}))   # every check passes: the moment alone
    today = kit.desk.today(kit.desk.home_tz())
    m = min(m for m in CD.digest_moments(kit.desk, today, kit.desk.view()) if m >= kit.clock())
    kit.clock.t = m + 60_000                                        # a minute after the digest he had it at
    it, _ = card_item(kit, a)
    assert it["auto"] == {"goes": True, "release_at": m + S.RELEASE_DELAY_MS, "why": None}
