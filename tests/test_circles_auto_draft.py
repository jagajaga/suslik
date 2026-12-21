# SPDX-License-Identifier: AGPL-3.0-only
"""An automatic circle sends Suslik's answer if the owner does not (frontdesk/core_sched.py `auto_release`,
`auto_item`; frontdesk/sender.py `auto_draft`; frontdesk/draftcheck.py `drafted`; PROTOCOL.md §10 "Suslik's written
answer"): what goes at the release moment is the drafter's text, exactly, after the checks an answer the owner sends
passes (the senders' row check of every fact it was given, the draft check, the circle's policy then); with no ready
answer, or any check failing, nothing goes and the question waits for him, never a template in its place. Invented
names, ids and keys only."""
import datetime as dt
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


def test_an_automatic_answer_asks_the_askers_log_now_never_the_card_s_copy(kit):
    """CIRCLES-RULES S8: at the moment it would go, auto_item reads whether the phone that asked is confirmed in the
    askers log as it is then. A card drafted while it was confirmed says nothing of a revoke since, and nothing goes."""
    first, a = first_then_another(kit)
    auto_on(kit)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    card, o = kit.card(a)[0], kit.desk.read_open(a)
    assert card["device"] == "confirmed" and S.auto_item(kit.desk, r, card, o)[0] is None
    kit.owner.commit("askers", "asker.revoke", kit.asker, {"asker": kit.asker, "cred_sha256": r["cred_sha"]})
    assert S.auto_item(kit.desk, r, card, o) == ("unconfirmed", None)       # the card's copy still says confirmed


OTHER = "tc_BBBBBBBB"          # sorts after the kit's circle, so the kit's circle is the one that answers by itself


def test_someone_in_two_circles_gets_the_automatic_circle_s_own_answer(kit):
    """The review of #265, round 3 (its probe A6b): she is in the circle that answers by itself, and in another that
    shares his own words. Their union shares more than that circle alone (the parts not shared differ), so a draft
    written from the union says another context than the one the senders check it against, and it never went.
    desk-core and the proxy write it from that circle's own policy (sender.draft_policy, from the proxy's reading of
    the ask), and it goes, through the real day signer and the senders."""
    import draft_schema as DSC
    first, a = first_then_another(kit)
    o = kit.owner
    if "ct_open" not in SND.release_state(o.state()).contours:
        o.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
             "deleted": False}]})
    o.commit("release", "policy.set", f"policy:{OTHER}", {"circle": OTHER, "contours": ["ct_open"], "trip_lead_days": 3,
                                                          "intents": {"status": "quotable"}, "quotes_auto": False})
    o.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})
    kit.release_run()
    kit.desk.refresh_flags()
    kit.desk.redraft(kit.person)
    auto_on(kit)
    rel = SND.release_state(o.state())
    own = DSC.not_ticked(SND.auto_policy(rel, kit.circle))
    assert DSC.not_ticked(rel.policy_for(kit.person)) != own                   # the union shares more
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    opened = kit.desk.read_open(a)
    ctx = kit.desk.context_rows(r, opened, kit.desk._parse_of_open(r, opened))
    assert ctx["unticked"] == own and ctx["parse"] == opened["parse"]          # what desk-core hands the proxy
    d = opened["suggestion"]["signed"]["obj"]
    assert d["context_sha256"] == DSC.context_sha256([x["obj"] for x in ctx["rows"]],
                                                     (ctx["hisdays"] or {}).get("obj"), own)
    assert card_item(kit, a)[0]["auto"]["goes"], card_item(kit, a)[0]["auto"]
    (sent,) = S.auto_release(kit.desk, RELEASE)
    assert sent["ask"] == a and sent["body"] == d["text"]
    got = DS.cosign(kit.dir, kit.clock(), state_dir=kit.ds_state)
    assert got["signed"] == 1, got
    S.collect_cosigns(kit.desk, kit.clock())
    (it,) = autos(kit)
    res = SND.check_outbound(it, checker(kit, a), SND.Ledger(), kit.clock())
    assert res.ok and res.auto, res.code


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


def test_a_question_waiting_for_him_to_place_its_asker_never_goes_by_itself(kit):
    """#259 with #270: he took the person out of the automatic circle after Suslik's draft was written and passed, so
    they are in no circle and their question waits for him to place them (GET /v1/asks `first_asks`). Nothing of it
    goes at the release moment, not that draft, not a template, at no later release either."""
    first, a = first_then_another(kit)
    auto_on(kit)
    assert kit.desk.read_open(a)["suggestion"]["state"] == "ready"
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/members", kit.signed([
        ("release", "circle.members", f"members:{kit.circle}", {"circle": kit.circle, "people": []})]))
    assert s == 200, out
    s, page = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200, page
    assert [x["asks"] for x in page["first_asks"]] == [[a]]
    assert a not in [c["card"]["obj"]["ask"] for c in page["cards"] if c["card"]]
    for at in (RELEASE, RELEASE + 86400_000):                     # the card signed in the circle is still there
        assert S.auto_release(kit.desk, at) == []
        assert is_open(kit, a) and autos(kit) == []
        assert fell(kit) == []                     # not an automatic answer that fell back: theirs is no circle yet
        assert not os.path.exists(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"))
        S.tick(kit.desk)
    assert kit.desk.db.one("SELECT 1 FROM decisions WHERE ask=?", a) is None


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
    o = kit.desk.read_open(a)
    o["suggestion"]["ready_at"] = ready + 600_000                  # written again after the moment, the same text
    kit.desk._write_open(a, o)
    assert S.auto_release(kit.desk, ready + S.RELEASE_DELAY_MS) == [] and is_open(kit, a) and fell(kit) == []
    assert [x["ask"] for x in S.auto_release(kit.desk, ready + 600_000 + S.RELEASE_DELAY_MS)] == [a]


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


def test_nothing_goes_by_itself_unless_its_card_said_so_since_the_digest(kit):
    """The review of #270: the card said it waits for him ("Nothing goes out until you tap Send": no draft yet, then
    draft-check not done), and the draft then went at the release. A draft goes at a release only when its card has
    said "Goes automatically at {time}" since that digest's moment, without a break; then {time} is that release."""
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    assert card_item(kit, a)[0]["auto"]["why"] == "no_draft"
    text = kit.auto_ready(a, verdict=None)                         # ready long before the digest's moment
    assert card_item(kit, a)[0]["auto"]["why"] == "checking"
    m = min(m for m in D.digest_moments(kit.desk, kit.desk.today(kit.desk.home_tz()), kit.desk.view())
            if m >= kit.clock())
    kit.clock.t = m + 60_000                                       # draft-check passes it a minute after it
    kit.auto_verdict(a, text)
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] and it["auto"]["release_at"] > m + S.RELEASE_DELAY_MS     # the next digest's
    assert S.auto_release(kit.desk, m + S.RELEASE_DELAY_MS) == [] and is_open(kit, a)
    assert fell(kit) == [] and autos(kit) == []                    # not fallen back: it is for the next release
    assert [x["ask"] for x in S.auto_release(kit.desk, kit.clock() + S.RELEASE_DELAY_MS)] == [a]


def test_a_break_in_the_cards_word_after_the_digest_holds_it_to_the_next_release(kit):
    """The card said it goes, then, after the digest's moment, that it waits for him (a hold, lifted again): it goes
    at no release whose moment came before the card said it goes again."""
    first, a = first_then_another(kit)
    auto_on(kit)
    it, _ = card_item(kit, a)
    release = it["auto"]["release_at"]                             # the first digest's, as the card says
    assert it["auto"]["goes"] and release > kit.clock()
    kit.clock.t = release - S.RELEASE_DELAY_MS + 60_000            # a minute after that digest's moment
    kit.desk.db.x("INSERT INTO holds(person, since, reason) VALUES(?,?,?)", kit.person, kit.clock(), "probe")
    assert card_item(kit, a)[0]["auto"] == {"goes": False, "release_at": None, "why": "hold"}
    kit.desk.db.x("DELETE FROM holds WHERE person=?", kit.person)
    kit.clock.t += 60_000
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] and it["auto"]["release_at"] > release
    assert S.auto_release(kit.desk, release) == [] and is_open(kit, a) and fell(kit) == []
    assert [x["ask"] for x in S.auto_release(kit.desk, kit.clock() + S.RELEASE_DELAY_MS)] == [a]


def _hhmm(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M")       # the kit's home zone: UTC


def _decided(kit, a) -> bool:
    return kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "decided"


def _goes_only_at_the_time_shown(kit, a, said_at: int, release: int) -> None:
    """From `said_at` the card says it goes at `release`, at least the whole delay later; a tick every five minutes up
    to a minute before it sends nothing, and the tick at that very time sends it. The day signer and desk-export run
    first, as their timers do, so the rows hold to the end."""
    assert S.RELEASE_DELAY_MS <= release - said_at < 2 * 3600_000, (said_at, release)
    kit.release_run()
    t = kit.clock()
    while t < release - 60_000:
        t = min(t + 5 * 60_000, release - 60_000)
        kit.clock.t = t
        S.tick(kit.desk)
        assert is_open(kit, a), f"it went at {_hhmm(t)}, the card said {_hhmm(release)}"
        assert card_item(kit, a)[0]["auto"] == {"goes": True, "release_at": release, "why": None}
    kit.clock.t = release
    S.tick(kit.desk)
    assert _decided(kit, a)


@pytest.mark.parametrize("before, past", [(10, "08:01"), (55, "08:01"), (55, "08:47")])
def test_his_digest_moved_to_a_moment_past_never_sends_it_before_the_time_he_was_shown(kit, before, past):
    """The review of #270 (round 3): the card says "Goes automatically at 09:45" (the 09:00 digest). `before` minutes
    before that he moves his digest times to `past` (a moment already gone) and 10:00. That digest goes late, and
    nothing goes at its release (10 or 55 minutes before the time he was shown, or at once); from the change the card
    says 10:45, the time it goes. At 08:50 the 08:47 digest is only 3 minutes late, so it counts as on time: the
    card's word starting again over the new times is what holds it then."""
    first, a = first_then_another(kit)
    auto_on(kit)
    it, _ = card_item(kit, a)
    old = it["auto"]["release_at"]
    assert it["auto"]["goes"] and _hhmm(old) == "09:45" and _hhmm(NOW) == "08:00"
    S.tick(kit.desk)
    kit.clock.t = old - before * 60_000
    kit.owner.commit("changes", "settings.set", "settings:digest",
                     {"key": "digest", "value": {"times": [past, "10:00"]}})
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] and _hhmm(it["auto"]["release_at"]) == "10:45", it["auto"]
    S.tick(kit.desk)                                               # the moved digest, late
    assert is_open(kit, a) and not _decided(kit, a)
    _goes_only_at_the_time_shown(kit, a, kit.clock(), it["auto"]["release_at"])


def test_his_home_zone_moved_east_never_sends_it_before_the_time_he_was_shown(kit):
    """The review of #270 (round 3), by reading: at 08:03 (UTC) his home zone moves to Berlin, where it is 09:03, so
    the 09:00 digest's moment is 08:00 UTC, three minutes past, and that digest goes on time. Nothing goes at its
    release, 08:45, though the card said 09:45 (UTC) until 08:03; from then the card says a time at least the whole
    delay away. Two things hold it: the card's word starts again over the new zone (_same_times), and his days move
    with his zone, so Suslik's draft is written again (a new ready_at)."""
    first, a = first_then_another(kit)
    auto_on(kit)
    it, _ = card_item(kit, a)
    assert _hhmm(it["auto"]["release_at"]) == "09:45"
    S.tick(kit.desk)
    kit.clock.t = NOW + 3 * 60_000
    kit.owner.commit("changes", "home.set", "home", {"sha": kit._content(json.dumps({"tz": "Europe/Berlin",
                                                                                    "days": {}}))})
    said = kit.clock()
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] is False or it["auto"]["release_at"] >= said + S.RELEASE_DELAY_MS, it["auto"]
    for t in range(said, NOW + 60 * 60_000, 5 * 60_000):          # through the 09:00 Berlin digest's release
        kit.clock.t = t
        S.tick(kit.desk)
        assert is_open(kit, a), f"it went at {_hhmm(t)} UTC"


def test_a_digest_sent_late_after_a_restart_releases_nothing_and_the_card_says_the_next(kit):
    """The review of #270 (round 3, LOW): desk-core down over the 09:00 digest and its 09:45 release. Back at 09:50,
    the app reads the card first: it says 11:45 (his next digest's), not "now". The late digest goes, and no release
    runs with it; the draft goes at 11:45, which he has had in front of him since 09:50."""
    first, a = first_then_another(kit)
    kit.owner.commit("changes", "settings.set", "settings:digest",
                     {"key": "digest", "value": {"times": ["09:00", "11:00"]}})
    auto_on(kit)
    it, _ = card_item(kit, a)
    assert _hhmm(it["auto"]["release_at"]) == "09:45"
    S.tick(kit.desk)
    kit.clock.t = it["auto"]["release_at"] + 5 * 60_000            # 09:50, no tick since 08:00
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] and _hhmm(it["auto"]["release_at"]) == "11:45", it["auto"]
    S.tick(kit.desk)                                               # the 09:00 digest, 50 minutes late
    assert is_open(kit, a) and not _decided(kit, a)
    assert card_item(kit, a)[0]["auto"] == it["auto"]
    _goes_only_at_the_time_shown(kit, a, kit.clock(), it["auto"]["release_at"])


def test_taken_out_of_the_circle_and_back_before_a_tick_starts_the_cards_word_again(kit):
    """The review of #270 (round 3, LOW): after the digest's moment he takes the person out of the circle (the card
    is gone: they wait to be placed), then puts them back a minute later, with no tick in between. The card's word
    was broken: nothing goes at that digest's release."""
    first, a = first_then_another(kit)
    auto_on(kit)
    assert card_item(kit, a)[0]["auto"]["goes"]
    kit.clock.t = MOMENT + 5 * 60_000

    def members(people):
        s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/members", kit.signed([
            ("release", "circle.members", f"members:{kit.circle}", {"circle": kit.circle, "people": people})]))
        assert s == 200, out
    members([])
    kit.clock.t += 60_000
    members([kit.person])
    assert S.auto_release(kit.desk, RELEASE) == [] and is_open(kit, a) and fell(kit) == []
    it, _ = card_item(kit, a)
    assert it["auto"]["goes"] and it["auto"]["release_at"] > RELEASE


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
    S.auto_checks(kit.desk)                                        # desk-core's next tick reads the verdict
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
    ("his_other", "wrong_statement"), ("uncited", "auto_uncited"), ("cites_another", "auto_uncited"),
    # the review of #270 (round 3): each rule of auto_draft on its own, so a slip in the one shared function fails here
    ("flag_blocking", "auto_blocked"), ("part_row", "auto_quote"), ("verdict_signer", "wrong_signer"),
    ("his_stale", "stale"), ("template", "auto_template")])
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
    elif what in ("uncited", "cites_another"):                     # a proxy that says it told nothing, or a row
        assert d["used"] and set(d["used"]) <= {r["obj"]["id"] for r in item["rows"]}     # it was not given
        used = [] if what == "uncited" else [*d["used"], "dy_not_given"]
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {**d, "used": used})
    elif what in ("his_other", "his_stale"):                       # a his-days statement for another question, or
        import draft_schema as DSC                                 # one past its not_after: the draft written from it
        his = {**item["hisdays"]["obj"], **({"ask_sha256": "ab" * 32} if what == "his_other" else
                                            {"not_after": kit.clock() - 1})}
        item["hisdays"] = compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "hisdays", his)
        rel = SND.release_state(kit.owner.state())
        pol = SND._auto_policy(item, rel, kit.person, item["parse"]["obj"])[2]
        item["draft"] = compkey.sign_obj(key, "desk-llm-proxy", "draft", {
            **d, "context_sha256": DSC.context_sha256([r["obj"] for r in item["rows"]], his, DSC.not_ticked(pol))})
    elif what == "flag_blocking":                                  # the day signer's "flag", though it says auto
        item["flag"] = compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "flags",
                                        {**item["flag"]["obj"], "flag": True, "auto": True})
    elif what == "part_row":                                       # one of his own parts' facts, desk-export's
        obj = {"v": 1, "k": "part", "id": f"p:{kit.person}:edge:likes", "person": kit.person, "key": "edge:likes",
               "text": SWIM, "sha256": P.hx(SWIM.encode("utf-8")), "never": [], "tier": 1, "contours": ["ct_open"]}
        item["rows"].append(compkey.sign_obj(kit.owner.comp_keys["desk-export"], "desk-export", "row", obj))
    elif what == "verdict_signer":                                 # a verdict any component signed but draft-check
        item["verdict"] = compkey.sign_obj(kit.owner.comp_keys["desk-core"], "desk-core", "verdict",
                                           item["verdict"]["obj"])
    elif what == "template":                                       # never the template: no draft, no verdict
        del item["draft"], item["verdict"]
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


def _grant(kit, level):
    """The circle grants availability at `level`. It still tells his country, so it shares something: a circle that
    shares nothing at all is a block (sender.ReleaseState.blocked_by), and its people get no word of it either."""
    pol = SND.release_state(kit.owner.state()).policies[kit.circle]
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": pol["contours"],
        "intents": {**pol["intents"], "whereabouts": "country", "availability": level},
        "trip_lead_days": 3, "quotes_auto": False})


def test_what_the_circle_grants_nothing_of_is_refused_by_auto_draft_itself(kit):
    """Defence in depth: the circle grants availability at `none` now. sender.auto_draft refuses it by its own rule
    (`auto_ungranted`), read from the policy alone, before resolve_parts would (`policy_intent`) and whatever the
    part's status: the day signer's co-sign, the senders and desk-core's reissue of a refused draft all run it."""
    a, entry = _cosign_entry(kit)
    _grant(kit, "none")
    st = SND.release_state(kit.owner.state())
    with open(os.path.join(kit.dir, "days", "head.json"), encoding="utf-8") as f:
        head = SND._signed(json.load(f), "head", st, "day-signer")
    with pytest.raises(SND.Refusal) as e:
        SND.cosign_check({"item": entry["item"], "bind": entry["bind"]}, st, head, SND.Ledger(), a, kit.clock())
    assert e.value.code == "auto_ungranted"
    full = {**entry["item"], "bind": entry["bind"], "cosig": {"sig": compkey.sign_obj(
        kit.owner.comp_keys["day-signer"], "day-signer", "bind", entry["bind"]["obj"])["sig"], "by": "day-signer"}}
    assert SND.check_outbound(full, checker(kit, a), SND.Ledger(), kit.clock()).code == "auto_ungranted"


def test_the_app_is_told_the_circle_grants_nothing_of_it(kit):
    """desk-core mirrors that rule (_auto_blocker), so the card says why, not `no_draft` or `policy_precision`."""
    first, a = first_then_another(kit)
    auto_on(kit)
    assert card_item(kit, a)[0]["auto"]["goes"]
    _grant(kit, "none")
    assert card_item(kit, a)[0]["auto"] == {"goes": False, "release_at": None, "why": "auto_ungranted"}
    assert S.auto_release(kit.desk, RELEASE) == [] and is_open(kit, a)
    assert fell(kit) == ["auto_ungranted"]


def test_a_draft_that_cites_none_of_its_rows_waits_for_him_and_the_app_is_told(kit):
    """A proxy-signed answer that names no row it was given: desk-core says so at once (`auto_uncited`), before it
    asks draft-check, and nothing goes."""
    first, a = first_then_another(kit)
    auto_on(kit, ready=False)
    kit.drafting()
    kit.desk.suggest(a)
    o = kit.desk.read_open(a)
    d = o["suggestion"]["signed"]["obj"]
    o["suggestion"]["signed"] = compkey.sign_obj(kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "draft",
                                                 {**d, "used": []})
    kit.desk._write_open(a, o)
    assert card_item(kit, a)[0]["auto"] == {"goes": False, "release_at": None, "why": "auto_uncited"}
    S.auto_checks(kit.desk)
    assert not os.path.exists(os.path.join(kit.dir, "check-in", f"{a}.auto.json"))
    assert S.auto_release(kit.desk, RELEASE) == [] and fell(kit) == ["auto_uncited"]


def test_a_switch_is_never_turned_on_for_what_the_circle_grants_nothing_of(kit):
    """core_routes' _auto_leaves: on only for an intent the circle grants above `none` once the save is applied (its
    own policy leaf, else the policy now); the switch screen does not offer it."""
    kit.setup_person()
    path = f"/v1/trust-circles/{kit.circle}"

    def switch(intent, on=True):
        return ("release", "auto_switch.set", f"auto:{kit.circle}:{intent}",
                {"circle": kit.circle, "intent": intent, "on": on})

    def policy(intents):
        return ("release", "policy.set", f"policy:{kit.circle}", {"circle": kit.circle, "contours": [],
                                                                  "intents": intents, "trip_lead_days": 3,
                                                                  "quotes_auto": False})
    seq = len(kit.owner.state().records["release"])
    s, out = kit.call("PUT", path + "/auto", kit.signed([switch("plans")]))
    assert (s, out.get("code")) == (422, "auto_ungranted"), out
    s, out = kit.call("PATCH", path, kit.signed([policy({"availability": "none"}), switch("availability")]))
    assert (s, out.get("code")) == (422, "auto_ungranted"), out
    assert len(kit.owner.state().records["release"]) == seq and not kit.desk.view().auto
    _s, got = kit.call("GET", path + "/auto")
    rows = {x["intent"]: x["allowed"] for x in got["rows"]}
    assert rows["availability"] is True and rows["plans"] is False
    s, out = kit.call("PATCH", path, kit.signed([policy({"availability": "free_busy_day", "plans": "free_busy_day"}),
                                                 switch("plans")]))
    assert s == 200, out
    assert kit.desk.view().auto.get((kit.circle, "plans"))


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
    draft = kit.desk.read_open(a)["suggestion"]["signed"]
    monkeypatch.setattr(S, "auto_item", lambda *x, **k: (None, {"draft": draft}))   # every check passes: the moment

    today = kit.desk.today(kit.desk.home_tz())
    m = min(m for m in CD.digest_moments(kit.desk, today, kit.desk.view()) if m >= kit.clock())
    kit.clock.t = m + 60_000                                        # a minute after the digest he had it at
    it, _ = card_item(kit, a)
    assert it["auto"] == {"goes": True, "release_at": m + S.RELEASE_DELAY_MS, "why": None}
