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


def test_an_ask_before_the_first_answers_gets_no_day(kit):
    """An ask that comes first is not answered from a guess: its card says there is no calendar, and has no draft."""
    set_home(kit)
    kit.setup_person()
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    assert "digest: 2" in run(kit) and rows(kit) == []
    part = kit.card(ask_id)[0]["parts"][0]
    assert (part["status"], part["reason"], part["rows"]) == ("no_draft", "stale", []) and kit.card(ask_id)[0]["body"] is None
