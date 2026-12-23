# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's two to-dos above his questions (frontdesk/desk_todo.py; suslik/docs/API.md "Asks"), on the real
desk-core: a phone that opened an invite and that he has not confirmed ("Tomas Vell · Opened your invite 10 min ago.
The phone that opened Tomas's invite asked 1 question. It reaches you once you confirm that phone is Tomas's"), and
someone in no circle who asked ("Put Nina in Friends and family?"). Until he acts neither question is a card, nothing
of it reaches a model (no parse, no draft), and no count of the digest holds it. Invented names, ids and keys only."""
import os

import pytest

import assertion as AS
import chains as CH
import core_desk
import proto as P
from frontdesk_core_kit import NOW, Kit

DAY = 86400_000


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def asks_page(kit):
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200, out
    return out


def cards(kit):
    return [c["card"]["obj"]["ask"] for c in asks_page(kit)["cards"] if c["card"]]


def held(kit, sha, n, asker=None):
    return kit.call("POST", "/v1/inbound", {"type": "held", "asker": asker or kit.asker, "cred_sha256": sha, "n": n},
                    router=kit.gate)


def another_device(kit):
    """A second phone that opened the person's invite: registered with desk-core, not named in the askers chain."""
    pub = P.pub_of(P.new_key())
    s, out = kit.call("POST", "/v1/inbound", {"type": "register", "asker": kit.asker, "cred": "c2Vjb25k",
                                              "cred_pub": pub}, router=kit.gate)
    assert s == 200, out
    return AS.cred_sha256(pub), pub


def confirm(kit):
    sha = AS.cred_sha256(kit.cred_pub)
    s, out = kit.call("POST", f"/v1/askers/{kit.asker}/confirm", kit.signed([
        ("askers", "asker.confirm", kit.asker, {"asker": kit.asker, "cred_sha256": sha})]))
    assert s == 200, out


def circle(kit, cid, name, people=()):
    h, row = CH.content_row(name)
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([
        ("changes", "circle.name", f"circle:{cid}", {"circle": cid, "name_sha": h, "urgent": False}),
        ("release", "policy.set", f"policy:{cid}", {"circle": cid, "contours": [], "trip_lead_days": 3,
                                                    "intents": {"availability": "free_busy_day"},
                                                    "quotes_auto": False}),
        ("release", "circle.members", f"members:{cid}", {"circle": cid, "people": list(people)}),
    ], content={h: P.dcbor_decode(row)}))
    assert s == 200, out


def members(kit, cid, people):
    return kit.call("PUT", f"/v1/trust-circles/{cid}/members", kit.signed([
        ("release", "circle.members", f"members:{cid}", {"circle": cid, "people": list(people)})]))


def unplaced(kit):
    """Dana, invited, her phone confirmed, and in no circle: taken out of the one she was put in."""
    kit.setup_person()
    s, out = members(kit, kit.circle, [])
    assert s == 200, out
    kit.days(kit.person, "2027-01-20", 3)


def place(kit, cid, people, extra=()):
    return kit.call("POST", f"/v1/circles/people/{kit.person}/place", kit.signed([
        ("release", "circle.members", f"members:{cid}", {"circle": cid, "people": list(people)}), *extra]))


# ── a phone to confirm ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_phone_that_opened_the_invite_is_a_to_do_with_what_desk_gate_holds_for_it(kit):
    kit.setup_person()
    kit.clock.t += 10 * 60_000
    sha, pub = another_device(kit)
    assert held(kit, sha, 1) == (200, {"ok": True})
    (row,) = asks_page(kit)["to_confirm"]
    assert row == {"asker": kit.asker, "person": kit.person, "circle": kit.circle, "circles": [kit.circle],
                   "cred_sha256": sha, "cred_pub": pub,
                   "state": "registered", "opened_at": kit.clock(), "held": 1,
                   "line": "The phone that opened {person}'s invite asked 1\u00a0question. It reaches you once you "
                           "confirm that phone is {person}'s."}
    assert held(kit, sha, 3)[0] == 200 and asks_page(kit)["to_confirm"][0]["held"] == 3     # the newest count
    assert held(kit, sha, 0)[0] == 200
    (row,) = asks_page(kit)["to_confirm"]
    assert row["held"] == 0 and row["line"] == "Confirm that the phone that opened {person}'s invite is {person}'s."
    assert kit.desk.db.q("SELECT * FROM held_asks") == []
    # in two circles: both named, and no one `circle` (apps that show one show none)
    kit.owner.commit("release", "circle.members", "members:tc_BBBBBBBB", {"circle": "tc_BBBBBBBB",
                                                                          "people": [kit.person]})
    (row,) = asks_page(kit)["to_confirm"]
    assert (row["circle"], row["circles"]) == (None, sorted([kit.circle, "tc_BBBBBBBB"]))


def test_its_questions_wait_out_of_the_cards_and_come_once_he_confirms(kit):
    kit.setup_person(confirm=False)                      # named and its code sent: nonce_sent
    kit.days(kit.person, "2027-01-20", 3)
    a, s, _ = kit.ask()
    assert s == 200
    kit.desk.process_pending()
    page = asks_page(kit)
    assert page["cards"] == [] and page["first_asks"] == []
    (row,) = page["to_confirm"]
    assert (row["state"], row["held"]) == ("nonce_sent", 1)                  # desk-core's own, then desk-gate's
    assert held(kit, row["cred_sha256"], 2)[0] == 200 and asks_page(kit)["to_confirm"][0]["held"] == 3
    s, d = kit.call("GET", "/v1/asks/digest")
    assert s == 200 and d["ready"] == [] and set(d["counts"].values()) == {0}
    held(kit, row["cred_sha256"], 0)
    confirm(kit)
    page = asks_page(kit)
    assert page["to_confirm"] == [] and cards(kit) == [a]
    card = page["cards"][0]["card"]["obj"]
    assert card["device"] == "confirmed" and card["ready_reason"] != "unconfirmed" and card["body"] is not None


def test_no_answer_of_any_kind_is_taken_for_a_phone_he_has_not_confirmed(kit):
    """CIRCLES-RULES S8 on desk-core: the question reaches him (its card waits under "a phone to confirm"), but
    nothing he signs for it is taken: the polite no, his own words, a template, a card in a batch, and "Tell {person}
    no" after Decline are each refused as `unconfirmed`, and nothing is queued for desk-gate. Once he confirms the
    phone, the same polite no goes, and the senders take it."""
    from test_frontdesk_core import answers, sender_state
    import sender as SND
    kit.setup_person(confirm=False)                      # named and its code sent: nonce_sent
    kit.days(kit.person, "2027-01-20", 3)
    a, s, _ = kit.ask()
    assert s == 200
    kit.desk.process_pending()
    card, _ = kit.card(a)
    assert card["device"] == "pending" and card["body"] is None
    (row,) = asks_page(kit)["to_confirm"]                                         # his question is in front of him
    assert row["state"] == "nonce_sent"
    no = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a))
    own = "Sorry, I'm away then."

    def polite_no():
        return kit.decision_leaves(a, kind="refusal", body_text=no["text"], preview_text=no["preview"])
    tries = {"the polite no": (polite_no(), None),
             "his own words": (kit.decision_leaves(a, kind="owner", body_text=own, preview_text=own,
                                                   extra={"body": {"text": own}}), None),
             "a template": (kit.decision_leaves(a, body_text="Alex is free.", preview_text="Alex is free."), None),
             "a card in a batch": (polite_no(), P.DECIDE_BATCH)}
    for name, (leaves, op) in tries.items():
        (s, out), _ = kit.decide(leaves, op=op)
        assert s == 200 and out["results"][0]["state"] == "refused", (name, out)
        assert out["results"][0]["code"] == "unconfirmed", (name, out)
    s, out = kit.call("POST", "/v1/asks/dismiss", {"asks": [a]})                    # Decline: quiet
    assert s == 200 and out["dismissed"] == [a]
    (s, out), _ = kit.decide(polite_no())                                           # then "Tell {person} no"
    assert out["results"][0]["code"] == "unconfirmed", out
    assert answers(kit, a) == [] and kit.desk.db.q("SELECT * FROM decisions WHERE ask=?", a) == []
    confirm(kit)
    (s, out), _ = kit.decide(polite_no())
    assert s == 200 and out["results"][0]["state"] == "queued", out
    (it,) = answers(kit, a)
    assert SND.check_outbound(it, sender_state(kit, a), SND.Ledger(), kit.clock()).ok


def drafter_of(kit):
    """A drafter that writes down the question it was given and drafts nothing (no try left)."""
    def drafter(ask, sig, rows, manifest, hisdays, parse=None):
        drafter.got.append(ask["text"])
        raise core_desk.NoReading("model", final=True)
    drafter.got = []
    kit.desk.drafter = drafter
    return drafter.got


def worker(kit, rounds=3):
    """What core.py's loop does between requests: a reading due, a draft due, a minute on."""
    for _ in range(rounds):
        kit.desk.read_again()
        kit.desk.suggest_again()
        kit.clock.t += 60_000


def test_no_model_reads_a_question_from_a_phone_he_has_not_confirmed_until_he_does(kit):
    kit.setup_person(confirm=False)                      # named and its code sent: nonce_sent
    kit.days(kit.person, "2027-01-20", 3)
    drafted = drafter_of(kit)
    kit.llm_calls.clear()
    kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()
    worker(kit)
    assert kit.llm_calls == [] and drafted == []          # neither the parse nor the drafter: not the question, no row
    assert kit.desk.read_again() is False                 # and nothing due: the worker does not spin on it
    confirm(kit)
    assert [a["text"] for a, _ in kit.llm_calls] == ["Free on the 21st?"]    # read as he confirms
    worker(kit)
    assert drafted and set(drafted) == {"Free on the 21st?"}


def test_no_model_reads_a_question_from_someone_in_no_circle_until_he_places_them(kit):
    unplaced(kit)
    drafted = drafter_of(kit)
    kit.llm_calls.clear()
    kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()
    worker(kit)
    assert kit.llm_calls == [] and drafted == []
    s, out = place(kit, kit.circle, [kit.person])
    assert s == 200, out
    assert [a["text"] for a, _ in kit.llm_calls] == ["Free on the 21st?"]    # read as he places them
    kit.days(kit.person, "2027-01-20", 3)                                    # rows for them from the next run
    worker(kit)
    assert drafted and set(drafted) == {"Free on the 21st?"}


def test_no_model_drafts_a_question_read_before_its_person_left_every_circle(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    drafted = drafter_of(kit)
    a, _, _ = kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()                                               # read while they were in a circle
    assert kit.desk.read_open(a).get("parse") is not None
    assert members(kit, kit.circle, [])[0] == 200                            # then in none: it waits on him again
    worker(kit)
    assert drafted == []
    assert [r["asks"] for r in asks_page(kit)["first_asks"]] == [[a]]


BLOCKED = "tc_CCCCCCCC"


def test_no_model_reads_a_question_from_someone_on_a_list_that_shares_nothing(kit):
    """The review of #265, round 3: someone on a list that shares nothing (Blocked) gets only the polite no, whatever
    their other circles allow. So no question of theirs goes to a model, neither one asked now (no parse) nor one read
    before they were put on it (no draft), and none is urgent, though their other circle is: the card says why
    (`blocked`) and offers nothing but the no. Off that list, they are read, drafted and urgent as anyone else."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    before, _, _ = kit.ask(text="Free on the 20th?")
    kit.desk.process_pending()
    assert kit.desk.read_open(before).get("parse") is not None                # read while only in that circle
    kit.owner.commit("changes", "circle.name", f"circle:{kit.circle}", {
        "circle": kit.circle, "name_sha": kit.desk.view().circles[kit.circle]["name_sha"], "urgent": True})
    kit.owner.commit("release", "policy.set", f"policy:{BLOCKED}", {"circle": BLOCKED, "intents": {}, "contours": [],
                                                                    "trip_lead_days": 3})
    assert members(kit, BLOCKED, [kit.person])[0] == 200
    drafted = drafter_of(kit)
    kit.llm_calls.clear()
    a, _, _ = kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()
    worker(kit)
    assert kit.llm_calls == [] and drafted == []          # neither the parse nor the drafter, for either question
    assert kit.desk.read_again() is False                 # and nothing due: the worker does not spin on it
    assert kit.desk.redraft_waiting() == 0                # nor is its card signed again and again
    for x in (before, a):
        card = kit.card(x)[0]
        assert (card["ready_reason"], card["parts"], card["body"]) == ("blocked", [], None), card["ready_reason"]
        assert card["suggestion"] == {"state": "failed", "why": "blocked", "signed": None}
    assert [r["urgent"] for r in kit.desk.db.q("SELECT urgent FROM asks ORDER BY received_at")] == [0, 0]
    assert members(kit, BLOCKED, [])[0] == 200
    assert kit.desk.read_again() is True and kit.desk.redraft_waiting() >= 1
    assert [x["text"] for x, _ in kit.llm_calls] == ["Free on the 21st?"]    # read once off that list
    assert kit.card(a)[0]["ready_reason"] != "blocked" and kit.card(a)[0]["parts"]
    assert kit.desk.db.one("SELECT urgent FROM asks WHERE id=?", a)["urgent"] == 1        # its circle is urgent
    worker(kit)
    assert set(drafted) == {"Free on the 20th?", "Free on the 21st?"}


@pytest.mark.parametrize("marker", [True, False])
def test_desk_core_blocks_by_the_signed_marker_never_by_a_circle_that_shares_nothing(kit, marker):
    """The owner's rule for Blocked: a policy.set3 blocks by its signed marker alone. Signed as Blocked
    (`blocked: true`), her question gets only the polite no (no model reads it, not urgent, `ready_reason`
    `blocked`); a circle saved with nothing ticked and no marker simply shares nothing, and her question is read and
    marked urgent as her other circle says, as if that circle were not there."""
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.owner.commit("changes", "circle.name", f"circle:{kit.circle}", {
        "circle": kit.circle, "name_sha": kit.desk.view().circles[kit.circle]["name_sha"], "urgent": True})
    s, out = kit.call("PUT", f"/v1/trust-circles/{BLOCKED}/policy", kit.signed([
        ("release", "policy.set3", f"policy:{BLOCKED}", {"circle": BLOCKED, "parts": [], "facts_off": None,
                                                         "facts_on": None, **({"blocked": True} if marker else {})})]))
    assert s == 200, out
    assert members(kit, BLOCKED, [kit.person])[0] == 200
    kit.llm_calls.clear()
    a, _, _ = kit.ask(text="Free on the 21st?")
    kit.desk.process_pending()
    worker(kit)
    card = kit.card(a)[0]
    urgent = kit.desk.db.one("SELECT urgent FROM asks WHERE id=?", a)["urgent"]
    if marker:
        assert kit.llm_calls == [] and (card["ready_reason"], card["parts"]) == ("blocked", []) and urgent == 0
    else:
        assert [x["text"] for x, _ in kit.llm_calls] == ["Free on the 21st?"]
        assert card["ready_reason"] != "blocked" and card["parts"] and urgent == 1


def test_no_phone_to_confirm_once_confirmed_revoked_or_copied(kit):
    kit.setup_person()
    assert asks_page(kit)["to_confirm"] == []                                # confirmed
    sha, _ = another_device(kit)
    kit.call("POST", "/v1/inbound", {"type": "cred_count", "cred_sha256": sha}, router=kit.gate)
    assert asks_page(kit)["to_confirm"] == []                                # its passkey may have been copied
    kit.desk.db.x("DELETE FROM copied")
    assert len(asks_page(kit)["to_confirm"]) == 1
    pub = P.pub_of(P.new_key())                                              # a third phone, before the revoke below
    kit.call("POST", "/v1/inbound", {"type": "register", "asker": kit.asker, "cred": "dGhpcmQ", "cred_pub": pub},
             router=kit.gate)
    kit.clock.t += 60_000
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker, "cred_sha256": sha})]))
    assert s == 200, out
    # that device revoked; one device's revoke cuts off no other
    assert [r["cred_sha256"] for r in asks_page(kit)["to_confirm"]] == [AS.cred_sha256(pub)]


def test_a_phone_from_before_a_whole_revoke_stays_cut_off_after_a_re_invite(kit):
    kit.setup_person()
    another_device(kit)
    kit.clock.t += 60_000
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})]))
    assert s == 200, out
    assert asks_page(kit)["to_confirm"] == []
    kit.clock.t += 60_000
    s, out = kit.call("POST", "/v1/askers/invites", kit.signed([
        ("askers", "asker.invite", kit.asker, {"asker": kit.asker, "person": kit.person,
                                               "token_sha256": P.hx(os.urandom(16)), "expires_at": NOW + 9 * DAY,
                                               "fingerprint": kit.owner.state().fingerprint})]))
    assert s == 200, out
    assert asks_page(kit)["to_confirm"] == []                                # desk-gate cuts it off: nothing to confirm
    kit.clock.t += 60_000
    pub = P.pub_of(P.new_key())
    kit.call("POST", "/v1/inbound", {"type": "register", "asker": kit.asker, "cred": "dGhpcmQ", "cred_pub": pub},
             router=kit.gate)
    assert [r["cred_sha256"] for r in asks_page(kit)["to_confirm"]] == [AS.cred_sha256(pub)]     # a new one is


def test_no_phone_to_confirm_after_a_whole_revoke_signed_on_a_clock_behind_desk_core(kit):
    kit.setup_person()
    another_device(kit)                                                      # registered at desk-core's now
    s, out = kit.call("DELETE", f"/v1/askers/{kit.asker}", kit.signed([
        ("askers", "asker.revoke", kit.asker, {"asker": kit.asker})], ts=kit.clock() - 5_000))
    assert s == 200, out
    assert asks_page(kit)["to_confirm"] == []                                # the asker is revoked: none of its phones


def test_a_held_count_is_exactly_its_four_fields_and_a_device_desk_core_knows(kit):
    kit.setup_person()
    sha, _ = another_device(kit)
    for bad in ({"n": True}, {"n": 21}, {"n": -1}, {"n": 1.0}, {"cred_sha256": sha.upper()}, {"cred_sha256": sha[:63]},
                {"extra": 1}, {"asker": None}):
        body = {"type": "held", "asker": kit.asker, "cred_sha256": sha, "n": 1, **bad}
        s, out = kit.call("POST", "/v1/inbound", body, router=kit.gate)
        assert (s, out.get("code")) == (400, "bad_held"), bad
    assert held(kit, sha, core_desk.HELD_MAX)[0] == 200
    other = AS.cred_sha256(P.pub_of(P.new_key()))
    assert held(kit, other, 2) == (200, {"ok": True})                        # unknown: answered alike, nothing kept
    assert held(kit, sha, 2, asker="as_BBBBBBBB") == (200, {"ok": True})     # another asker's: the same
    assert [dict(r) for r in kit.desk.db.q("SELECT cred_sha, n FROM held_asks")] == \
        [{"cred_sha": sha, "n": core_desk.HELD_MAX}]


# ── someone in no circle who asked ──────────────────────────────────────────────────────────────────────────────

def test_a_person_in_no_circle_who_asks_is_a_to_do_and_their_question_waits(kit):
    unplaced(kit)
    a, _, _ = kit.ask()
    kit.desk.process_pending()
    page = asks_page(kit)
    assert page["cards"] == [] and page["to_confirm"] == []
    (row,) = page["first_asks"]
    assert row == {"person": kit.person, "registry_id": None, "circle": None, "asks": [a], "count": 1,
                   "asked_at": kit.clock(), "first": True, "suggested": None,
                   "line": "Their question waits until you choose."}
    assert kit.card(a)[0]["body"] is None                                    # nothing drafted for them
    s, d = kit.call("GET", "/v1/asks/digest")
    assert s == 200 and set(d["counts"].values()) == {0}
    kit.clock.t += 60_000
    b, _, _ = kit.ask(text="And on the 22nd?")
    kit.desk.process_pending()
    (row,) = asks_page(kit)["first_asks"]
    assert row["asks"] == [a, b] and row["count"] == 2 and row["asked_at"] == kit.clock() - 60_000
    assert row["line"] == "Their questions wait until you choose."


def test_first_only_when_nothing_was_asked_before_and_desk_core_still_keeps_all_they_asked(kit):
    unplaced(kit)
    kit.desk.db.x("INSERT INTO asks(id, asker, person, received_at, expires_at, state) VALUES(?,?,?,?,?,?)",
                  "ak_EARLIER", kit.asker, kit.person, kit.clock() - DAY, kit.clock(), "closed")
    kit.ask()
    kit.desk.process_pending()
    assert asks_page(kit)["first_asks"][0]["first"] is False                 # asked before
    kit.desk.db.x("DELETE FROM asks WHERE id='ak_EARLIER'")
    assert asks_page(kit)["first_asks"][0]["first"] is True
    kit.desk.audit_days = 0                                                  # invited before what desk-core keeps
    kit.clock.t += 1
    assert asks_page(kit)["first_asks"][0]["first"] is False


def test_placing_them_releases_their_question_as_a_card(kit):
    unplaced(kit)
    a, _, _ = kit.ask()
    kit.desk.process_pending()
    s, out = place(kit, kit.circle, [kit.person])
    assert s == 200, out
    assert (out["person"], out["circles"], out["released"]) == (kit.person, [kit.circle], [a])
    page = asks_page(kit)
    assert page["first_asks"] == [] and cards(kit) == [a]
    assert page["cards"][0]["card"]["obj"]["circle"] == kit.circle
    kit.days(kit.person, "2027-01-20", 3)                                    # the next run has rows for them now
    kit.desk.redraft_waiting()
    card = asks_page(kit)["cards"][0]["card"]["obj"]
    assert card["circle"] == kit.circle and card["body"] is not None           # drafted for that circle


def test_placing_adds_that_person_alone_to_a_circle_as_it_is(kit):
    unplaced(kit)
    circle(kit, "tc_FRIENDSAA", "Friends and family", people=["pe_OTHERAAA"])
    kit.ask()
    kit.desk.process_pending()
    assert place(kit, "tc_FRIENDSAA", [kit.person])[1]["code"] == "bad_members"               # drops someone
    assert place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person, "pe_THIRDAAA"])[1]["code"] == "bad_members"
    assert place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person, kit.person])[1]["code"] == "bad_members"
    assert place(kit, "tc_NOSUCHAA", [kit.person])[1]["code"] == "unknown_circle"
    other = [("changes", "person.name", f"person:{kit.person}", {"person": kit.person, "name_sha": "0" * 64})]
    assert place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person], extra=other)[1]["code"] == "op_not_here"
    wrong = [("release", "circle.members", f"members:{kit.circle}", {"circle": kit.circle, "people": []})]
    assert place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person], extra=wrong)[1]["code"] == "bad_members"
    s, out = place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person])
    assert s == 200, out
    s, out = place(kit, kit.circle, [kit.person])
    assert (s, out["code"]) == (409, "placed")                               # a move goes through /circles/changes
    s, out = kit.call("POST", "/v1/circles/people/pe_NOBODYAA/place", kit.signed([
        ("release", "circle.members", f"members:{kit.circle}", {"circle": kit.circle, "people": ["pe_NOBODYAA"]})]))
    assert (s, out["code"]) == (404, "unknown_person")


def test_placing_in_several_circles_lists_them_in_each_and_releases_once(kit):
    unplaced(kit)
    circle(kit, "tc_FRIENDSAA", "Friends and family", people=["pe_OTHERAAA"])
    a, _, _ = kit.ask()
    kit.desk.process_pending()
    both = [("release", "circle.members", f"members:{kit.circle}", {"circle": kit.circle, "people": [kit.person]})]
    s, out = place(kit, "tc_FRIENDSAA", ["pe_OTHERAAA", kit.person], extra=both)
    assert s == 200, out
    assert (out["circles"], out["released"]) == (["tc_FRIENDSAA", kit.circle], [a])
    v = kit.desk.view()
    assert v.circles["tc_FRIENDSAA"]["members"] == ["pe_OTHERAAA", kit.person]
    assert v.circles[kit.circle]["members"] == [kit.person]
    assert asks_page(kit)["first_asks"] == [] and cards(kit) == [a]


def test_placing_is_checked_again_as_it_is_applied(kit):
    unplaced(kit)
    circle(kit, "tc_FRIENDSAA", "Friends and family")
    circle(kit, "tc_OTHERAAA", "Climbing friends")
    real = kit.desk.apply

    def meanwhile(b, checked, **kw):                     # placed elsewhere between the route's checks and its write
        kit.desk.apply = real
        assert members(kit, "tc_OTHERAAA", [kit.person])[0] == 200
        return real(b, checked, **kw)
    kit.desk.apply = meanwhile
    s, out = place(kit, "tc_FRIENDSAA", [kit.person])
    assert (s, out["code"]) == (409, "placed")
    assert kit.person not in kit.desk.view().circles["tc_FRIENDSAA"]["members"]


def test_a_deleted_circle_takes_nobody(kit):
    unplaced(kit)
    circle(kit, "tc_GONEAAAA", "Work", people=[kit.person])
    s, out = kit.call("DELETE", "/v1/trust-circles/tc_GONEAAAA", kit.signed([
        ("release", "circle.delete", "circle:tc_GONEAAAA", {"circle": "tc_GONEAAAA"})]))
    assert s == 200, out
    a, _, _ = kit.ask()                                                      # its list places nobody: in no circle
    kit.desk.process_pending()
    assert [r["asks"] for r in asks_page(kit)["first_asks"]] == [[a]]
    assert place(kit, "tc_GONEAAAA", [kit.person])[1]["code"] == "unknown_circle"


def test_the_ready_made_circles_are_his_circles_named_so_and_only_one_of_each(kit):
    kit.setup_person()                                                       # the kit's circle is "Inner circle"
    circle(kit, "tc_FRIENDSAA", "Friends and family")
    circle(kit, "tc_KNOWNAAA", "Знакомые")                                    # in Russian
    circle(kit, "tc_MINEAAAA", "Climbing friends")                           # one of his own
    circle(kit, "tc_WORKAAAA", "Work ")                                      # spaces around a name do not count
    assert asks_page(kit)["registry_circles"] == {"inner": kit.circle, "family_friends": "tc_FRIENDSAA",
                                                  "known": "tc_KNOWNAAA", "work": "tc_WORKAAAA"}
    circle(kit, "tc_FRIENDSBB", "Friends and family")                        # two of one name: neither
    assert "family_friends" not in asks_page(kit)["registry_circles"]


def test_the_closed_list_has_no_to_dos(kit):
    unplaced(kit)
    another_device(kit)
    kit.ask()
    kit.desk.process_pending()
    page = asks_page(kit)
    assert len(page["to_confirm"]) == 1 and len(page["first_asks"]) == 1    # on the open list
    s, out = kit.call("GET", "/v1/asks", query={"state": "closed"})
    assert s == 200 and (out["to_confirm"], out["first_asks"], out["registry_circles"]) == ([], [], {})


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
