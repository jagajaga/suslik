# SPDX-License-Identifier: AGPL-3.0-only
"""Which day a question is about (docs/CIRCLES.md §6.3; frontdesk/PROTOCOL.md §9 "Parse"): the one it was when the
asker signed it, by his clock, however late it is read or drafted; none once that day is over. desk-core, the reading
part and the signers are real; the model is a stand-in that counts from the "Today" it is given, as the real one is
asked to. Invented people, zones and days only."""
import datetime as dt
import json
import os
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

import chains as CH
import compkey
import core as CORE
import core_decide as D
import core_sched as S
import fdhttp as H
import llmproxy as LP
import proto as P
import sender as SND
from core_desk import Desk
from frontdesk_core_kit import HOST, NOW, Kit, _write_key
from test_circles_undo import decide, fetched, front, pass_the_slot  # noqa: F401

MIN, HOUR = 60_000, 3600_000
DAYS = {"today": 0, "tomorrow": 1}


class Model:
    """Reads "tomorrow" as the day after the "Today" it was told."""

    def __init__(self):
        self.down, self.systems = False, []

    def __call__(self, body):
        if self.down:
            raise ConnectionRefusedError
        self.systems.append(body["system"])
        today = dt.date.fromisoformat(re.search(r"^Today: (\S+)", body["system"], re.M).group(1))
        text = body["messages"][0]["content"]
        d = (today + dt.timedelta(days=next(n for w, n in DAYS.items() if w in text))).isoformat()
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(
            {"asks": [{"intent": "availability", "range": {"from": d, "to": d}, "slot": None, "topic": None}],
             "about": "owner", "lang": "en"})}]}


@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    k.setup_person()
    _write_key(k.dir, "desk-llm-proxy", k.owner.comp_keys["desk-llm-proxy"])
    k.model = Model()
    k.proxy = LP.Proxy(k.dir, HOST, k.model, str(tmp_path / "proxy-state"), clock=k.clock)
    srv = H.serve(LP.router(k.proxy), "127.0.0.1", 0, "p" * 40, "desk-llm-proxy")
    k.desk.llm = k.client = CORE.llm_client(f"http://127.0.0.1:{srv.server_address[1]}", "p" * 40)
    k.days(k.person, "2027-01-20", 3)
    yield k
    srv.shutdown()


def at(kit, when: str, zone="UTC"):
    """Move the one clock there; the signers run as they do every hour."""
    kit.clock.t = int(dt.datetime.fromisoformat(when).replace(tzinfo=ZoneInfo(zone)).timestamp() * 1000)
    kit.days(kit.person, "2027-01-20", 3)


def ask(kit, text, **kw) -> str:
    a, s, out = kit.ask(text=text, **kw)
    assert s == 200, out
    kit.desk.process_pending()
    return a


def part(kit, a) -> tuple:
    """(status, reason, the day) of the card's one part."""
    (p,) = kit.card(a)[0]["parts"]
    assert p["range"] is None or p["range"]["from"] == p["range"]["to"]
    return p["status"], p["reason"], p["range"] and p["range"]["from"]


# ------------------------------------------------------------------------------------------------ read late

@pytest.mark.parametrize("zone,asked,today", [
    ("Europe/Lisbon", "2027-01-15T20:00", "2027-01-15 (Friday)"),
    ("Europe/Lisbon", "2027-01-15T23:59", "2027-01-15 (Friday)"),
    ("Asia/Tokyo", "2027-01-16T00:01", "2027-01-16 (Saturday)"),             # still Friday for him
    ("America/New_York", "2027-01-15T22:00", "2027-01-15 (Friday)"),         # already Saturday for him
    ("Pacific/Kiritimati", "2027-01-17T01:00", "2027-01-17 (Sunday)"),       # either side of the date line
    ("Pacific/Pago_Pago", "2027-01-15T23:00", "2027-01-15 (Friday)"),
    ("Asia/Calcutta", "2027-01-16T04:00", "2027-01-16 (Saturday)"),          # 22:30 in UTC: an old name is no UTC
])
def test_the_day_is_the_askers_when_he_signed_it_however_late_it_is_read(kit, zone, asked, today):
    at(kit, asked, zone)
    a, s, _ = kit.ask(text="Are you free tomorrow?", tz=zone)
    signed_at = kit.clock()
    kit.clock.t += 9 * HOUR
    kit.desk.process_pending()
    (system,) = kit.model.systems
    assert re.search(r"^Today: (.*)$", system, re.M).group(1) == today
    obj = kit.desk.read_open(a)["parse"]["obj"]
    assert obj["asked_at"] == signed_at and obj["at"] == kit.clock()
    want = (dt.date.fromisoformat(today[:10]) + dt.timedelta(days=1)).isoformat()
    assert obj["parse"]["asks"][0]["range"] == {"from": want, "to": want}


@pytest.mark.parametrize("lc", ["C", "de_DE.UTF-8", "ru_RU.UTF-8"])
def test_the_model_is_told_the_weekday_in_english_whatever_the_locale(lc):
    """A week of days in a fresh desk-llm-proxy process, whatever locale the container was given. A locale that is not
    installed here proves nothing: the test says so and skips."""
    env = {**os.environ, "LC_ALL": lc, "LANG": lc, "LC_TIME": lc,
           "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontdesk")}
    probe = subprocess.run([sys.executable, "-c", "import calendar, locale; locale.setlocale(locale.LC_ALL, ''); "
                            "print(calendar.day_name[0])"], env=env, capture_output=True, text=True, timeout=60)
    if probe.returncode != 0:
        pytest.skip(f"the locale {lc} is not installed here")
    assert (probe.stdout.strip() == "Monday") is (lc == "C")        # once set, the locale's own names would show
    code = ("import datetime as dt, json, llmproxy; print(json.dumps([llmproxy.preamble(dt.date(2027, 1, 11) + "
            "dt.timedelta(days=i), {'tz': 'UTC', 'lang': 'en'}, 'en').splitlines()[0] for i in range(7)]))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(out.stdout) == [f"Today: 2027-01-{11 + i} ({d})" for i, d in enumerate(
        ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))]


def test_a_held_question_keeps_its_day_over_midnight(kit):
    """Asked on Friday evening and released on Saturday, "tomorrow" is still Saturday."""
    at(kit, "2027-01-15T22:00")
    for i in range(5):
        a = ask(kit, f"Are you free tomorrow? ({i})")
    assert kit.card(a)[0]["ready_reason"] == "hold"
    read = len(kit.model.systems)
    later = ask(kit, "Are you free tomorrow? (again)")
    assert kit.desk.read_open(later)["parse"] is None and len(kit.model.systems) == read
    at(kit, "2027-01-16T09:00")
    s, out = kit.call("POST", f"/v1/asks/{later}/release-hold",
                      kit.signed([("changes", "hold.lift", f"hold:{kit.person}", {"person": kit.person})]))
    assert s == 200, out
    assert len(kit.model.systems) == read + 2                                # the one that raised the hold, and this
    for x in (a, later):
        assert part(kit, x) == ("draft", "today", "2027-01-16"), x


def test_a_question_the_model_missed_keeps_its_day_over_midnight_and_a_restart(kit):
    at(kit, "2027-01-15T23:30")
    kit.model.down = True
    a = ask(kit, "Are you free tomorrow?")
    b = ask(kit, "Are you free today?")
    kit.model.down = False
    at(kit, "2027-01-16T00:40")
    kit.desk = Desk(kit.dir, host=HOST, llm=kit.client, clock=kit.clock)
    while kit.desk.read_again():
        pass
    S.tick(kit.desk)
    assert part(kit, a) == ("draft", "today", "2027-01-16")
    assert part(kit, b) == ("no_draft", "past", None) and kit.card(b)[0]["body"] is None


def test_when_desk_core_says_it_came_changes_no_day(kit):
    """The day comes from the signed time alone: desk-core's own record of the arrival is not asked."""
    at(kit, "2027-01-15T20:00")
    a, _, _ = kit.ask(text="Are you free tomorrow?")
    kit.desk.db.x("UPDATE asks SET received_at=received_at+? WHERE id=?", 40 * HOUR, a)
    kit.desk.process_pending()
    assert part(kit, a) == ("draft", "ok", "2027-01-16")


def test_a_preview_counts_from_the_time_he_signed_it(kit):
    at(kit, "2027-01-15T23:58")
    wording = {"text": "Are you free tomorrow?", "owner_only": False, "lang": "en", "tz": "UTC"}
    signed = kit.text_signed("preview", P.ask_sha256(wording))
    kit.clock.t += 4 * MIN
    out = kit.proxy.parse({"text_obj": wording, "signature": {"kind": "preview", "signed": signed}})
    assert out["obj"]["asked_at"] == signed["env"]["ts"]
    assert out["obj"]["parse"]["asks"][0]["range"]["from"] == "2027-01-16"


# ------------------------------------------------------------------------------------------------ whose reading

def test_the_reading_of_the_same_words_on_another_day_is_refused(kit):
    """Both ways round, and from a reading part of before this field by its own time."""
    at(kit, "2027-01-15T20:00")
    old = kit.desk.read_open(ask(kit, "Are you free tomorrow?"))["parse"]
    at(kit, "2027-01-16T20:00")
    kit.desk.llm = lambda *_: old
    b = ask(kit, "Are you free tomorrow?")
    assert kit.desk.read_open(b)["parse"] is None
    kit.desk.llm = kit.client
    kit.clock.t += 2 * MIN
    assert kit.desk.read_again()
    new = kit.desk.read_open(b)["parse"]["obj"]
    assert new["ask_sha256"] == old["obj"]["ask_sha256"]
    assert SND.read_for(new, new["asked_at"]) and not SND.read_for(old["obj"], new["asked_at"])
    assert not SND.read_for(new, old["obj"]["asked_at"])
    before = {k: x for k, x in old["obj"].items() if k != "asked_at"}
    assert SND.read_for(before, old["obj"]["asked_at"]) and not SND.read_for(before, new["asked_at"])
    assert not SND.read_for(before, old["obj"]["asked_at"], before_field=False)      # an automatic answer's
    for bad in (None, True, "1", 1.5):
        assert not SND.read_for({**new, "asked_at": bad}, new["asked_at"]) and not SND.read_for(new, bad)


def test_a_question_read_before_the_field_came_is_drafted_and_answered(kit):
    """What was open when the server was updated: its reading has no `asked_at`, and nothing is stuck."""
    def before(ask_, sig):
        obj = {k: x for k, x in kit.client(ask_, sig)["obj"].items() if k != "asked_at"}
        return compkey.sign_obj(kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", obj)
    at(kit, "2027-01-15T20:00")
    kit.desk.llm = before
    a = ask(kit, "Are you free tomorrow?")
    assert "asked_at" not in kit.desk.read_open(a)["parse"]["obj"]
    kit.desk.llm = kit.client
    kit.desk.redraft(kit.person)
    assert part(kit, a) == ("draft", "ok", "2027-01-16") and len(kit.model.systems) == 1


def unstamped(front) -> None:  # noqa: F811
    """desk-llm-proxy as it was before the update: its readings name no time of the question."""
    real = front.desk.llm

    def before(ask_, sig):
        obj = {k: x for k, x in real(ask_, sig)["obj"].items() if k != "asked_at"}
        return compkey.sign_obj(front.kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", obj)
    front.desk.llm = before


def test_a_question_read_before_the_update_is_still_answered(front):  # noqa: F811
    """Read before the update, approved and sent after it: desk-core, desk-gate and the senders all take it."""
    unstamped(front)
    a, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    assert "asked_at" not in front.desk.read_open(a)["parse"]["obj"]
    decide(front, a)
    pass_the_slot(front, fetched(front, a))
    assert front.page_asks()[a]["state"] == "answered"


def test_mondays_old_reading_is_refused_for_thursdays_question(front):  # noqa: F811
    """A reading made before the update for Monday's question, handed over for the same words on Thursday: desk-core
    refuses it and reads the question again; put into Thursday's approved answer, desk-gate refuses that answer."""
    unstamped(front)
    monday, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    old = front.desk.read_open(monday)["parse"]
    assert "asked_at" not in old["obj"]
    front.at(front.now_ms + 3 * 24 * HOUR)
    front.release_store()
    fresh, front.desk.llm = front.desk.llm, lambda *_: old
    thursday, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    assert front.desk.read_open(thursday)["parse"] is None
    front.desk.llm = fresh
    front.at(front.now_ms + 2 * MIN)
    assert front.desk.read_again()
    new = front.desk.read_open(thursday)["parse"]
    assert new["obj"]["ask_sha256"] == old["obj"]["ask_sha256"] and new["obj"]["at"] > old["obj"]["at"] + 2 * 24 * HOUR
    front.gate_round()
    decide(front, thursday)
    cursor = json.loads(front.desk.db.one("SELECT payload FROM decisions WHERE ask=?", thursday)["payload"])["cursor"]
    item = D.outbound_item(front.desk, cursor)
    item["parse"] = old
    CH.write_atomic(D._out_path(front.desk, cursor), json.dumps(item).encode(), mode=0o600)
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    assert front.gate.store.one("SELECT delivered FROM asks WHERE id=?", (thursday,))[0] == 0
    assert [json.loads(i)["code"] for k, i in front.gate.store.q("SELECT kind, item FROM inbound")
            if k == "refused"] == ["wrong_parse"]


def asked_slowly(front) -> str:  # noqa: F811
    """A question whose passkey took two seconds: signed at the gate's time, received two seconds later."""
    real = front.auth.assert_

    def slow(challenge):
        front.at(front.now_ms + 2000)
        return real(challenge)
    front.auth.assert_ = slow
    a, _ = front.ask("Is Alex free on the 21st?")
    front.gate_round()
    o = front.desk.read_open(a)
    assert o["parse"]["obj"]["asked_at"] == o["assertion"]["ts"] == front.now_ms - 2000
    return a


@pytest.mark.parametrize("shift", [-24 * HOUR, 2000], ids=["a_day_before", "when_it_came"])
def test_desk_gate_holds_a_reading_to_the_time_in_the_question_it_received(front, shift):  # noqa: F811
    """The senders compare a reading with the time signed in the question that desk-gate kept, not with when the question
    reached desk-gate (two seconds later here)."""
    a = asked_slowly(front)
    decide(front, a)
    cursor = json.loads(front.desk.db.one("SELECT payload FROM decisions WHERE ask=?", a)["payload"])["cursor"]
    item = D.outbound_item(front.desk, cursor)
    obj = item["parse"]["obj"]
    item["parse"] = compkey.sign_obj(front.kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse",
                                     {**obj, "asked_at": obj["asked_at"] + shift})
    CH.write_atomic(D._out_path(front.desk, cursor), json.dumps(item).encode(), mode=0o600)
    front.gate.poll_outbound(wait_s=0)
    assert front.gate.store.one("SELECT delivered FROM asks WHERE id=?", (a,))[0] == 0
    assert [json.loads(i)["code"] for k, i in front.gate.store.q("SELECT kind, item FROM inbound")
            if k == "refused"] == ["wrong_parse"]


def test_an_answer_taken_back_at_its_release_and_sent_again_keeps_the_questions_time(front):  # noqa: F811
    """desk-gate drops the question once it has taken the answer, and keeps its signed time for the next try."""
    front.at(int(dt.datetime(2027, 1, 15, 23, 52, tzinfo=dt.timezone.utc).timestamp() * 1000))
    front.release_store()
    a = asked_slowly(front)
    decide(front, a)
    fetched(front, a)
    # its re-check runs only after home midnight (the gate's clock stood still a while): the rows are old
    pass_the_slot(front, int(dt.datetime(2027, 1, 16, 0, 5, tzinfo=dt.timezone.utc).timestamp() * 1000))
    assert front.page_asks()[a]["state"] == "waiting"
    front.release_store()
    front.gate_round()
    at = front.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (a,))
    assert at[0] == 1
    pass_the_slot(front, int(at[1] * 1000))
    assert front.page_asks()[a]["state"] == "answered"


# ------------------------------------------------------------------------------------------------ the day is over

def test_no_draft_once_the_day_is_over_for_the_asker_and_an_open_card_says_so(kit):
    """In Tokyo the 16th ends at 15:00 of his 16th. The card that drafted an answer before loses it."""
    at(kit, "2027-01-16T23:30", "Asia/Tokyo")
    a = ask(kit, "Are you free today?", tz="Asia/Tokyo")
    assert part(kit, a) == ("draft", "today", "2027-01-16")
    kit.clock.t += 29 * MIN                                                  # 23:59 there
    S.tick(kit.desk)
    assert part(kit, a)[0] == "draft"
    kit.clock.t += MIN
    S.tick(kit.desk)
    card = kit.card(a)[0]
    assert part(kit, a) == ("no_draft", "past", "2027-01-16") and card["body"] is None
    assert card["ready_reason"] == "no_draft"
    sha = kit.card(a)[1]
    S.tick(kit.desk)
    assert kit.card(a)[1] == sha                                             # once, not at every tick


def test_a_day_that_is_over_for_him_has_no_draft_either(kit):
    at(kit, "2027-01-16T00:20")
    a = ask(kit, "Are you free today?", tz="America/New_York")               # 19:20 on the 15th there
    # what is left of the asker's 15th is his night: the his-days statement says "night", not "past"
    assert part(kit, a) == ("no_draft", "night", None)


# ------------------------------------------------------------------------------------------------ zones

@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "America", "UTC+3"])
def test_a_zone_that_does_not_exist_is_never_read_as_another(kit, zone):
    """desk-gate refuses it at the page; one that reaches the reading part all the same waits for him, unread."""
    a = ask(kit, "Are you free tomorrow?", tz=zone)
    assert kit.model.systems == [] and kit.card(a)[0]["ready_reason"] == "unreadable"
    kit.clock.t += 30 * MIN
    assert not kit.desk.read_again()


@pytest.mark.parametrize("old,new", [("Asia/Calcutta", "Asia/Kolkata"), ("Europe/Kiev", "Europe/Kyiv"),
                                     ("US/Eastern", "America/New_York"), ("Etc/GMT+3", "America/Sao_Paulo")])
def test_an_old_name_is_the_same_zone_as_its_new_one(old, new):
    noon = dt.datetime(2027, 1, 15, 12)
    assert noon.replace(tzinfo=P.zone(old)).utcoffset() == noon.replace(tzinfo=P.zone(new)).utcoffset()


@pytest.mark.parametrize("zone,today", [("Asia/Calcutta", "2027-01-16"), ("US/Eastern", "2027-01-15")])
def test_his_home_zone_may_have_an_old_name_too(tmp_path, zone, today):
    """At 20:00 UTC on the 15th it is the 16th in Calcutta. Without the zone the day signer signs nothing at all."""
    kit = Kit(tmp_path)
    kit.home_zone = zone
    kit.setup_person()
    kit.clock.t = NOW + 12 * HOUR
    kit.days(kit.person, "2027-01-20", 3)
    with open(os.path.join(kit.dir, "days", kit.person, "manifest.json"), encoding="utf-8") as f:
        assert json.load(f)["obj"]["from"] == today


# ------------------------------------------------------------------------------------------------ hours and the update

def test_days_signed_with_hours_this_person_may_not_hear_wait_for_the_next_run(tmp_path):
    """Right after the update the store still has the rows of before it, with hours for who may hear the country only.
    The senders refuse those, so there is no draft from them; the day signer's next run brings the draft by itself.
    The question's own run (his days for it) would sign them again: here it comes first, and the old rows after."""
    kit = Kit(tmp_path)
    kit.setup_person(intents={"availability": "segments", "whereabouts": "country"})
    kit.days(kit.person, "2027-01-20", 3)
    kit.his_days_waits = True
    a = kit.ask()[0]
    kit.desk.process_pending()
    kit.release_run()
    d = os.path.join(kit.dir, "days", kit.person)
    for day in ("2027-01-20", "2027-01-21", "2027-01-22"):
        path = os.path.join(d, f"{day}.json")
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)["obj"]
        assert obj["segs"] and obj["times"] is None
        obj["times"] = {s: [NOW, NOW + HOUR] for s in ("morning", "afternoon", "evening")}
        CH.write_atomic(path, json.dumps(compkey.sign_obj(kit.owner.comp_keys["day-signer"], "day-signer", "row",
                                                          obj)).encode())
    S.tick(kit.desk)
    card = kit.card(a)[0]
    assert card["hisdays"] is not None and card["body"] is None and \
        [(p["status"], p["reason"]) for p in card["parts"]] == [("no_draft", "stale")]
    S.tick(kit.desk)
    assert kit.card(a)[0]["body"] is None
    kit.clock.t += MIN
    kit.days(kit.person, "2027-01-20", 3)
    S.tick(kit.desk)
    assert kit.card(a)[0]["body"] is not None


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
