# SPDX-License-Identifier: AGPL-3.0-only
"""The day signer's first two questions, from an empty circles directory to an answer about a day that leaves: which
calendar is his, and what is in it ("Seen all"). Nothing but his answers to the questions as they are asked is signed
for them, and until both are answered no row exists. The calendar is the file scripts/calendar-export.py writes from
Google's answers (faked here). Invented calendar, events and names only."""
import datetime as dt
import importlib.util
import json
import os

import pytest

import core_sched as S
import daysign as DS
import proto as P
import reader as RD
import sender as SND
from frontdesk_core_kit import NOW, Kit
from test_frontdesk_core import answers, sender_state

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("calendar_export_first", os.path.join(ROOT, "scripts",
                                                                                   "calendar-export.py"))
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)
MIN = 60_000
BUSY = "2027-01-21"
EVENT = {"id": "ev1", "iCalUID": "ev1@example.test", "status": "confirmed", "eventType": "default", "updated": "1",
         "start": {"dateTime": f"{BUSY}T08:00:00Z", "timeZone": "UTC"}, "end": {"dateTime": f"{BUSY}T18:00:00Z"},
         "summary": "Invented review", "organizer": {"email": "me@example.test", "self": True}}


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """The owner right after his set-up: the genesis is signed, nothing else."""
    kit = Kit(tmp_path)
    kit.clock.t = NOW - 86400_000 + MIN                       # the kit signs its genesis a day before NOW
    monkeypatch.setattr(export, "access_token", lambda sec, rt: "tok")
    monkeypatch.setattr(export, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(export, "list_calendars", lambda tok: [
        {"id": "cal-1@example.test", "summary": "Mine", "accessRole": "owner", "primary": True}])
    monkeypatch.setattr(export, "upcoming_events", lambda tok, cid, days, now=None: [EVENT])
    monkeypatch.setattr(export.time, "sleep", lambda s: None)
    return kit


def run(kit):
    """The calendar fetched again, then one run of the day signer: why it signed no row, or None."""
    at = dt.datetime.fromtimestamp(kit.clock() / 1000, dt.timezone.utc)
    export.horizon({"personal": "rt"}, {}, 60, os.path.join(kit.dir, "calendar"), False, at)
    try:
        DS.run(kit.dir, kit.clock(), state_dir=os.path.join(kit.state, "ds"))
    except RD.NotReady as e:
        return str(e)
    return None


def questions(kit) -> dict:
    """The questions as his app gets and opens them: GET /v1/asks/digest, each sealed to his audit key."""
    s, out = kit.call("GET", "/v1/asks/digest")
    assert s == 200
    qs = [P.dcbor_decode(P.open_sealed(kit.owner.audit_seed, "digest", q["sealed"])) for q in out["questions"]]
    assert len({q["kind"] for q in qs}) == len(qs)
    return {q["kind"]: q for q in qs}


def tap(kit, q: dict, answer: str) -> None:
    """Signs exactly the change the question carries."""
    c = next(a["change"] for a in q["answers"] if a["id"] == answer)
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([(c["chain"], c["op"], c["obj"], c["body"])]))
    assert s == 200, out
    kit.clock.t += MIN


def set_home(kit) -> None:
    sha = kit._content(json.dumps({"tz": "UTC", "days": {}}))
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("changes", "home.set", "home", {"sha": sha})]))
    assert s == 200, out
    kit.clock.t += MIN


def rows(kit) -> list:
    d = os.path.join(kit.dir, "days")
    return sorted(os.path.relpath(os.path.join(r, n), d) for r, _, ns in os.walk(d) for n in ns)


@pytest.mark.parametrize("order", [("calendar", "seen"), ("seen", "calendar")])
def test_from_an_empty_directory_to_an_answer_about_a_day(kit, order):
    tapped = {"calendar": "mine", "seen": "seen_all"}
    assert "home time zone" in run(kit) and questions(kit) == {}              # first his zone: a reason, no question
    set_home(kit)
    assert "digest: 2" in run(kit)                                     # both at once, with no ask there
    assert set(questions(kit)) == {"calendar", "seen"} and rows(kit) == []
    assert "Invented review" in questions(kit)["seen"]["detail"]
    tap(kit, questions(kit)[order[0]], tapped[order[0]])
    assert "digest: 1" in run(kit)
    assert set(questions(kit)) == {order[1]} and rows(kit) == []
    tap(kit, questions(kit)[order[1]], tapped[order[1]])
    assert run(kit) is None and questions(kit) == {} and "head.json" in rows(kit)

    kit.setup_person()
    kit.parse["asks"][0]["range"] = {"from": BUSY, "to": BUSY}
    kit.clock.t += MIN
    kit.release_run()
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    kit.release_run()                                                         # the flag statement desk-core asked for
    kit.desk.refresh_flags()
    card, _ = kit.card(ask_id)
    assert card["parts"][0]["status"] == "draft" and card["parts"][0]["rows"] == [f"d:{kit.person}:{BUSY}"]
    assert "busy" in card["body"]["text"].lower()
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out
    (item,) = answers(kit, ask_id)
    assert [r["obj"]["state"] for r in item["rows"]] == ["busy"]
    res = SND.check_outbound(item, sender_state(kit, ask_id), SND.Ledger(), kit.clock())
    assert res.ok, res.code


def test_the_first_questions_move_the_day_signers_mark(kit):
    """It has read his signed changes, so his app must not say that it lags behind."""
    set_home(kit)
    run(kit)
    (mark,) = [m for m in kit.desk.marks() if m["by"] == "day-signer"]
    assert mark["obj"]["heads"] == dict(kit.owner.state().heads)


def test_an_ask_before_the_first_answers_is_drafted_when_the_rows_come(kit):
    """No day is guessed while the questions wait, and he need not touch the ask once he has answered them."""
    kit.setup_person()
    set_home(kit)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    assert "digest: 2" in run(kit) and rows(kit) == []
    S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert (card["parts"][0]["status"], card["parts"][0]["rows"], card["body"]) == ("no_draft", [], None)
    qs = questions(kit)
    tap(kit, qs["calendar"], "mine")
    tap(kit, qs["seen"], "seen_all")
    assert run(kit) is None
    S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert card["parts"][0]["status"] == "draft" and "Alex" in card["body"]["text"]


# ------------------------------------------------------------------------------------------------ time passes

def ready_card(kit) -> str:
    """A ready card about BUSY with a flag statement, his calendar sorted and one standard answer behind him."""
    set_home(kit)
    run(kit)
    qs = questions(kit)
    tap(kit, qs["calendar"], "mine")
    tap(kit, qs["seen"], "seen_all")
    kit.setup_person()
    kit.parse["asks"][0]["range"] = {"from": BUSY, "to": BUSY}
    run(kit)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    run(kit)
    S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert card["flag"] and card["body"], card["parts"]
    return ask_id


def pass_time(kit, until: int, signer=True, each=None) -> None:
    """The day signer every 15 minutes unless it is stopped, and desk-core's clock after it."""
    while kit.clock.t < until:
        kit.clock.t = min(kit.clock.t + 15 * MIN, until)
        if signer:
            run(kit)
        S.tick(kit.desk)
        if each:
            each()


def late_digest(kit) -> None:
    """Every card is drafted again at the digest's times too: not in these hours."""
    kit.owner.commit("changes", "settings.set", "settings:digest", {"key": "digest", "value": {"times": ["23:00"]}})


def pushed(kit) -> list:
    return kit.desk.db.q("SELECT kind, dedupe FROM events WHERE kind != 'digest' ORDER BY dedupe")


def listed(kit) -> dict:
    """The one open ask as his app gets it."""
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200 and len(out["cards"]) == 1, out
    return out["cards"][0]


def at(hour: int, day: int = 14) -> int:
    return int(dt.datetime(2027, 1, day, hour, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)


@pytest.mark.parametrize("until", [None, at(0, 15) + 20 * MIN, at(9, 15)], ids=["3 hours", "past midnight", "morning"])
def test_an_open_card_never_outlives_its_flag(kit, until):
    """Whenever he opens it, what he sees is still vouched for, for a while yet, and he can answer it. (At midnight in
    his home zone every row ends: until the day signer's next run there is nothing to renew it with.)"""
    ask_id = ready_card(kit)
    events, ids, start = pushed(kit), set(), kit.clock.t

    def each():
        card, _ = kit.card(ask_id)
        ids.add(card["id"])
        midnight = at(0, 15) - 30 * MIN <= kit.clock.t < at(0, 15) + 15 * MIN
        assert midnight or card["flag"]["obj"]["not_after"] - kit.clock.t > 15 * MIN, kit.clock.t - start
    pass_time(kit, until or start + 180 * MIN, each=each)
    assert 1 < len(ids) <= 2 + (kit.clock.t - start) // (60 * MIN) and pushed(kit) == events   # not once a run
    kit.release_run()                                                         # desk-export's head, for the senders
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out
    (item,) = answers(kit, ask_id)
    assert SND.check_outbound(item, sender_state(kit, ask_id), SND.Ledger(), kit.clock()).ok


def test_with_the_day_signer_stopped_a_card_waits_and_comes_back(kit):
    """Nothing fresh is there to draft it from: it stays as it is, his answer is refused with a word and stays his to
    give, and the signer's next run makes the card whole again."""
    late_digest(kit)
    ask_id = ready_card(kit)
    was = kit.card(ask_id)[1]
    pass_time(kit, kit.clock.t + 180 * MIN, signer=False)
    assert kit.card(ask_id)[1] == was and listed(kit)["waits_for"][0] == "day-signer"
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "changed" and answers(kit, ask_id) == []
    card, _ = kit.card(ask_id)
    assert (card["body"], card["ready_reason"], card["parts"][0]["reason"]) == (None, "stale", "stale")
    x = listed(kit)
    assert x["waits_for"][0] == "day-signer" and x["waits_line"] == "Waiting for the calendar check"
    run(kit)
    S.tick(kit.desk)
    S.tick(kit.desk)
    assert "day-signer" not in listed(kit)["waits_for"]
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out


def test_a_signature_over_the_card_before_is_answered_and_the_ask_stays_his(kit):
    """He had the card open while it was drafted again: he is told that it changed, nothing leaves, nothing is
    closed, and the new card takes his answer."""
    ask_id = ready_card(kit)
    old, was = kit.decision_leaves(ask_id), kit.card(ask_id)[1]
    pass_time(kit, kit.clock.t + 180 * MIN)
    assert kit.card(ask_id)[1] != was
    (s, out), _ = kit.decide(old)
    r = out["results"][0]
    assert s == 200 and (r["ask"], r["state"], r["code"]) == (ask_id, "changed", "stale_card"), out
    assert answers(kit, ask_id) == []
    assert listed(kit)["card"]["obj"]["ask"] == ask_id
    (s, out), _ = kit.decide(kit.decision_leaves(ask_id))
    assert out["results"][0]["state"] == "queued", out


def test_a_card_renewed_under_a_warning_shows_it(kit, monkeypatch):
    """Something he has not seen moved on that day: the card drafted again carries the warning and is not ready."""
    late_digest(kit)
    ask_id = ready_card(kit)
    card, _ = kit.card(ask_id)
    assert not card["flag"]["obj"]["flag"] and not any(x["blocking"] for x in card["risk"])
    moved = {**EVENT, "updated": "2", "end": {"dateTime": f"{BUSY}T23:00:00Z"}}
    monkeypatch.setattr(export, "upcoming_events", lambda tok, cid, days, now=None: [moved])
    pass_time(kit, kit.clock.t + 120 * MIN)
    card, _ = kit.card(ask_id)
    assert card["flag"]["obj"]["flag"] and not card["ready"] and card["ready_reason"] == "blocking"
    assert [x["code"] for x in card["risk"] if x["blocking"]] == ["blocking_run"]


def test_a_card_he_is_writing_on_is_renewed_only_after_he_stopped(kit):
    """His text went to the draft check near the statement's end: the card stays for half an hour, then it takes the
    newest statement, and his text and its check are as he left them."""
    late_digest(kit)
    ask_id, start = ready_card(kit), kit.clock.t
    was = kit.card(ask_id)[1]
    pass_time(kit, start + 85 * MIN)
    text = "I will tell you on Monday."
    s, out = kit.call("POST", f"/v1/asks/{ask_id}/check", {**kit.text_signed("draft.check", P.dhash({"text": text})),
                                                           "text": text, "lang": "en"})
    assert s == 200, out
    his = kit.call("GET", f"/v1/asks/{ask_id}/check")
    pass_time(kit, start + 110 * MIN)
    assert kit.card(ask_id)[1] == was
    pass_time(kit, start + 180 * MIN)
    card, sha = kit.card(ask_id)
    assert sha != was and card["flag"]["obj"]["not_after"] > kit.clock.t
    assert kit.call("GET", f"/v1/asks/{ask_id}/check") == his and his[1]["body_sha256"] == out["body_sha256"]
