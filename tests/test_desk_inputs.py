# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/desk-inputs.py calendar against the real day signer (frontdesk/daysign.py): an export of the main instance's
that lacks an account or a calendar looks whole, and must never make a day look free without a warning. Invented
calendars and events only."""
import datetime as dt
import importlib.util
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "frontdesk"))
import chains as CH  # noqa: E402
import daysign as DS  # noqa: E402
import job_status as JS  # noqa: E402
import proto as P  # noqa: E402
import reader as RD  # noqa: E402
from test_frontdesk_daysign import HOUR, NOW, PERSON, Cal  # noqa: E402

spec = importlib.util.spec_from_file_location("desk_inputs_calendar", ROOT / "scripts" / "desk-inputs.py")
DI = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DI)

MIN = 60_000
WORK, FAMILY, SIDE = "personal/Work", "personal/Family", "side/Projects"
# calendar -> its one event: (day, from, to); the day signer's clock starts at NOW, 09:00 UTC on Monday 11 January 2027
EVENTS = {WORK: ("2027-01-14", "08:00", "23:00"), FAMILY: ("2027-01-12", "08:00", "23:00"),
          SIDE: ("2027-01-15", "08:00", "23:00")}
ADDRESSES = {"personal": "dana@example.test"}           # each account's own address, as the main export names it
# what the main export says of each calendar (scripts/calendar-export.py calendar_role): Work is his primary one, and
# Family he can write but someone else owns
ROLES = [{"account": "personal", "calendar": "Work", "access_role": "owner", "primary": True, "data_owner": ""},
         {"account": "personal", "calendar": "Family", "access_role": "writer", "primary": False,
          "data_owner": "kim@example.test"}]
ASKED = "2027-01-17"                                     # a day nothing is known of: the one that must carry the warning


def record(cal, day, a, b, eid=None):
    account, name = cal.split("/")
    eid = eid or f"ev-{name}"
    return {"account": account, "calendar": name, "id": eid, "uid": eid, "start": f"{day}T{a}:00+00:00",
            "end": f"{day}T{b}:00+00:00", "all_day": False, "summary": "Invented event", "organizer": "", "attendees": [],
            "self_email": "", "self_response": "accepted"}


class Desk:
    """The main instance's two files, the copy, and the day signer's answer to "may this day go out?"."""

    def __init__(self, tmp: Path):
        self.main, self.cal = tmp / "main", Cal(tmp)
        self.main.mkdir()
        self.circles = self.cal.dir
        os.makedirs(os.path.join(self.circles, "calendar"), exist_ok=True)

    def export(self, at, calendars=(WORK, FAMILY), accounts=("personal",), extra=(), settings_at=None, roles=None):
        rows = [record(c, *EVENTS[c]) for c in calendars] + list(extra)
        f = self.main / "calendar-upcoming.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(f, ns=(at * 1_000_000,) * 2)
        when = dt.datetime.fromtimestamp((settings_at or at) / 1000, dt.timezone.utc).isoformat(timespec="seconds")
        (self.main / "calendar-settings.json").write_text(json.dumps(
            {"exported_at": when, "upcoming_days": 7, "time_zones": {a: "UTC" for a in accounts},
             **({"calendars": roles, "addresses": ADDRESSES} if roles is not None else {})}))

    def copy(self, at, accept=False):
        """"" when it was copied, else the refusal's exit code."""
        try:
            self.said = DI.calendar(str(self.main), self.circles, at / 1000, accept)
            return ""
        except DI.Refused as e:
            self.said = str(e)
            return e.code

    def set_up(self, calendars=(WORK, FAMILY)):   # () : he signed no class, as no app asks for one now
        """The owner classed these calendars (the copy says no access role, so the day signer cannot tell whose they
        are); the day signer has its marks."""
        for c in calendars:
            self.cal.classify(c, "mine")
        with pytest.raises(RD.NotReady):
            DS.run(self.circles, NOW - 2 * HOUR, state_dir=self.cal.state_dir)
        st = self.cal.w.state()
        self.cal.w.commit("release", "heads.accept", "heads.accept",
                          {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})

    def read(self, name) -> str:
        return Path(self.circles, "calendar", name).read_text()

    def asked(self, at, day=ASKED) -> tuple:
        """(flag, auto) of the statement the real day signer signs about that day."""
        CH.write_atomic(os.path.join(self.circles, "check-in", "flags", f"{PERSON}_{day}_{day}"), b"")
        DS.run(self.circles, at, state_dir=self.cal.state_dir)
        with open(os.path.join(self.circles, "days", "flags", f"{PERSON}_{day}_{day}.json"), encoding="utf-8") as f:
            obj = json.load(f)["obj"]
        return obj["flag"], obj["auto"]

    def state(self, day) -> str:
        with open(os.path.join(self.circles, "days", PERSON, f"{day}.json"), encoding="utf-8") as f:
            return json.load(f)["obj"]["state"]

    def lacks(self, at) -> list:
        return JS.incomplete(self.circles, at)


CLEAR, FLAGGED = (False, True), (True, False)
T = NOW + MIN                                            # the first copy's export


@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path)
    d.export(T)
    assert d.copy(T + MIN) == ""
    d.set_up()
    assert d.asked(T + 2 * MIN) == CLEAR and d.lacks(T + 2 * MIN) == []
    return d


def test_the_first_copy_says_what_to_compare_and_names_nothing(tmp_path):
    d = Desk(tmp_path)
    d.export(T, extra=[record(WORK, "2027-01-13", "10:00", "11:00", "ev-2")], accounts=("personal", "side"))
    assert d.copy(T) == ""
    assert "the first copy, to compare with the main instance: 2 accounts, events per calendar [2, 1]" in d.said
    assert not any(w in d.said for w in ("Work", "Family", "personal", "Invented"))
    assert d.copy(T + MIN) == "" and "compare" not in d.said


def test_a_missing_calendar_is_waited_for_then_flags_every_day_until_it_is_back(desk):
    at = T + 179 * MIN                                                       # 2 h 59 min after the last good export
    was = {n: desk.read(n) for n in ("events.jsonl", "calendars.json", "last-copy.json")}
    desk.export(at, calendars=(FAMILY,))
    assert desk.copy(at) == 4 and "Work" not in desk.said
    assert was == {n: desk.read(n) for n in was}                             # the last copy, as it was, and still good
    assert desk.asked(at) == CLEAR and desk.state("2027-01-14") == "busy"
    (line, how) = desk.lacks(at)
    assert "calendar Work (personal) is missing" in line and "accept-calendars" in how

    at = T + 181 * MIN                                                       # 3 h 1 min
    desk.export(at, calendars=(FAMILY,))
    key = DS._watch_key(desk.circles)
    assert desk.copy(at) == "" and DS._watch_key(desk.circles) != key        # the day signer sees it at its next look
    assert desk.asked(at) == FLAGGED and desk.state("2027-01-14") == "busy"  # every day, and what was known stays busy
    assert len(desk.lacks(at)) == 2

    at += 30 * MIN                                                           # still missing: taken at once, not held again
    desk.export(at, calendars=(FAMILY,), extra=[record(FAMILY, "2027-01-13", "08:00", "23:00", "ev-new")])
    assert desk.copy(at) == "" and "ev-new" in desk.read("events.jsonl")
    assert desk.asked(at) == FLAGGED

    at += 30 * MIN
    desk.export(at)
    assert desk.copy(at) == "" and desk.lacks(at) == []
    assert desk.asked(at) == CLEAR and desk.state("2027-01-14") == "busy"


def test_the_flag_ends_when_the_last_event_the_missing_calendar_had_is_over(desk):
    at = T + 181 * MIN
    desk.export(at, calendars=(WORK,))                                       # Family's only event ends on the 12th, 23:00
    assert desk.copy(at) == "" and desk.asked(at) == FLAGGED
    end = int(dt.datetime(2027, 1, 12, 23, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    desk.export(end - 30 * MIN, calendars=(WORK,))
    assert desk.copy(end - 30 * MIN) == "" and desk.asked(end - MIN) == FLAGGED
    assert desk.asked(end + MIN) == CLEAR                                    # by the day signer's own clock, same copy
    desk.export(end + 5 * MIN, calendars=(WORK,))
    assert desk.copy(end + 5 * MIN) == "" and desk.lacks(end + 5 * MIN) == []
    assert json.loads(desk.read("calendars.json"))["missing"] == [] and "ev-Family" not in desk.read("events.jsonl")


def test_two_calendars_missing_each_keep_the_flag_up(tmp_path):
    d = Desk(tmp_path)
    every = (WORK, FAMILY, SIDE)
    d.export(T, calendars=every, accounts=("personal", "side"))
    assert d.copy(T) == ""
    d.set_up(every)
    at = T + 181 * MIN
    d.export(at, calendars=(SIDE,), accounts=("personal", "side"))
    assert d.copy(at) == "" and d.asked(at) == FLAGGED and len(d.lacks(at)) == 3
    at += 30 * MIN
    d.export(at, calendars=(SIDE, WORK), accounts=("personal", "side"))      # one is back
    assert d.copy(at) == "" and d.asked(at) == FLAGGED
    assert [m["id"] for m in json.loads(d.read("calendars.json"))["missing"]] == [FAMILY]
    at += 30 * MIN                                                           # and another one goes: held for its 3 hours
    d.export(at, calendars=(WORK,), accounts=("personal", "side"))
    assert d.copy(at) == 4 and d.asked(at) == FLAGGED
    at += 180 * MIN
    d.export(at, calendars=(WORK,), accounts=("personal", "side"))
    assert d.copy(at) == "" and d.asked(at) == FLAGGED
    assert [m["id"] for m in json.loads(d.read("calendars.json"))["missing"]] == [FAMILY, SIDE]
    at += 30 * MIN
    d.export(at, calendars=every, accounts=("personal", "side"))
    assert d.copy(at) == "" and d.asked(at) == CLEAR


@pytest.mark.parametrize("stops_at", ["events.jsonl", "calendars.json", "last-copy.json"])
def test_a_stop_in_the_middle_of_a_copy_forgets_no_missing_calendar(desk, monkeypatch, stops_at):
    at = T + 181 * MIN
    desk.export(at, calendars=(FAMILY,))
    real = DI.write

    def stopped(out, name, text):
        if name == stops_at:
            raise KeyboardInterrupt
        real(out, name, text)
    monkeypatch.setattr(DI, "write", stopped)
    with pytest.raises(KeyboardInterrupt):
        desk.copy(at)
    monkeypatch.undo()
    desk.export(at + 30 * MIN, calendars=(FAMILY,))
    assert desk.copy(at + 30 * MIN) == "" and desk.asked(at + 30 * MIN) == FLAGGED
    assert desk.state("2027-01-14") == "busy"
    (m,) = json.loads(desk.read("calendars.json"))["missing"]
    assert m["id"] == WORK and m["since"] <= at + 30 * MIN


def test_the_day_it_went_missing_is_kept_from_the_first_look(desk):
    first = T + 60 * MIN
    for at in (first, T + 181 * MIN, T + 240 * MIN):
        desk.export(at, calendars=(FAMILY,))
        desk.copy(at)
        (m,) = json.loads(desk.read("incomplete.json"))["calendars"]
        assert m["since"] == first
    assert json.loads(desk.read("calendars.json"))["missing"][0]["since"] == first


def test_a_missing_account_stops_the_copy_until_it_answers_or_the_owner_says_so(tmp_path):
    d = Desk(tmp_path)
    both = ("personal", "side")
    d.export(T, calendars=(WORK, SIDE), accounts=both)
    assert d.copy(T) == ""
    d.set_up((WORK, SIDE))
    was = d.read("calendars.json")
    for late in (60, 181, 3 * 24 * 60):                                      # however long it lasts
        at = T + late * MIN
        d.export(at, calendars=(WORK,), accounts=("personal",))
        assert d.copy(at) == 1 and "an account did not answer" in d.said and "side" not in d.said
        assert d.read("calendars.json") == was and "calendar account side did not answer" in d.lacks(at)[0]
        if late > 180:
            with pytest.raises(RD.NotReady, match="not fresh"):              # nothing is drafted
                d.asked(at)
        else:
            assert d.asked(at) == CLEAR
    at = T + 3 * 60 * MIN
    d.export(at, calendars=(WORK, SIDE), accounts=both)
    assert d.copy(at) == "" and d.lacks(at) == [] and d.asked(at) == CLEAR   # it answers again
    at += 30 * MIN
    d.export(at, calendars=(WORK,), accounts=("personal",))                  # he unlinked it
    assert d.copy(at) == 1
    assert d.copy(at, accept=True) == "" and "accepted" in d.said and d.lacks(at) == []
    assert d.asked(at) == CLEAR and d.copy(at + MIN) == ""                   # and the new list is what counts from now on


def test_an_account_without_events_that_stops_answering_is_missed_too(tmp_path):
    """Its calendars are in no line of the events, so only the list of accounts shows it."""
    d = Desk(tmp_path)
    d.export(T, calendars=(WORK,), accounts=("personal", "side"))
    assert d.copy(T) == ""
    d.export(T + 30 * MIN, calendars=(WORK,), accounts=("personal",))
    assert d.copy(T + 30 * MIN) == 1


@pytest.mark.parametrize("apart", [-61, 61], ids=["older accounts", "newer accounts"])
def test_the_files_of_two_runs_are_not_put_together(desk, apart):
    at = T + 30 * MIN
    was = desk.read("calendars.json")
    desk.export(at, settings_at=at + apart * 1000)
    assert desk.copy(at + 2 * MIN) == 4 and desk.read("calendars.json") == was
    desk.export(at, settings_at=at + 2000)
    assert desk.copy(at + 2 * MIN) == ""


@pytest.mark.parametrize("what,why", [
    ("no setting", "calendar export is not there (EXPERIMENTAL_OF_CALENDAR)"), ("no list", "accounts cannot be read (No such file"),
    ("no account", "no account answered"), ("a broken list", "list of calendar accounts cannot be read")],
    ids=["no setting", "no list", "no account", "a broken list"])
def test_an_export_that_cannot_be_judged_is_refused(desk, monkeypatch, what, why):
    at = T + 30 * MIN
    desk.export(at)
    f = desk.main / "calendar-settings.json"
    if what == "no setting":                                                 # compose mounts /dev/null then
        monkeypatch.setattr(DI, "read_main", lambda p, w, real=DI.read_main: real("/dev/null", w))
    elif what == "no list":
        f.unlink()
    elif what == "no account":
        desk.export(at, calendars=(), accounts=())
    else:
        f.write_text("{")
    was = desk.read("calendars.json")
    assert desk.copy(at) == 1 and desk.read("calendars.json") == was and why in desk.said
    Path(desk.circles, "calendar", "last-copy.json").unlink()                       # nor as the first copy
    assert desk.copy(at) == 1 and desk.read("calendars.json") == was and why in desk.said


def test_a_calendar_with_nothing_ahead_may_go(desk):
    """Its event was over, so nothing it could hide was known: a calendar that is simply quiet stops nothing."""
    end = int(dt.datetime(2027, 1, 12, 23, 30, tzinfo=dt.timezone.utc).timestamp() * 1000)
    desk.export(end - 60 * MIN)
    assert desk.copy(end - 60 * MIN) == ""
    desk.export(end, calendars=(WORK,))
    assert desk.copy(end) == "" and json.loads(desk.read("calendars.json"))["missing"] == []


def test_an_all_day_event_is_over_only_when_its_day_is_over_everywhere():
    e = {"all_day": True, "start": "2027-01-12", "end": "2027-01-13"}
    assert DI.end_ms(e) == dt.datetime(2027, 1, 13, 12, tzinfo=dt.timezone.utc).timestamp() * 1000
    assert DI.end_ms({"all_day": False, "end": "2027-01-12T10:00:00-05:00"}) == \
        dt.datetime(2027, 1, 12, 15, tzinfo=dt.timezone.utc).timestamp() * 1000


def test_what_is_missing_fails_the_doctor_and_reaches_no_app(desk, capsys):
    at = int(time.time() * 1000)
    for job in JS.JOBS:
        JS.write(desk.circles, job, 0)
    assert JS.main(["show", desk.circles]) == 0
    Path(desk.circles, "calendar", "incomplete.json").write_text(json.dumps({"accounts": ["side"], "calendars": [
        {"id": WORK, "account": "personal", "name": "Work", "since": at, "until": at + HOUR}]}))
    capsys.readouterr()
    assert JS.main(["show", desk.circles]) == 1
    out = capsys.readouterr().out
    assert "calendar Work (personal)" in out and "calendar account side" in out
    assert "Work" not in json.dumps(JS.rows(desk.circles, at))               # what desk-core gives the apps
    shutil.rmtree(os.path.join(desk.circles, "calendar"))
    assert JS.incomplete(desk.circles, at) == []


def test_the_main_exports_roles_decide_whose_each_calendar_is_and_an_older_export_flags(tmp_path):
    """No one asks him whose a calendar is. An export from before the main instance named each calendar's access role
    and owner tells nothing: every day is flagged. Once it names them, the day signer decides: his own calendar's
    events count, and on the one someone else owns only what he takes part in."""
    d = Desk(tmp_path)
    shared = record(FAMILY, "2027-01-13", "08:00", "23:00", "ev-kim")
    d.export(T, extra=[{**shared, "self_response": ""}])
    assert d.copy(T + MIN) == ""
    d.set_up(calendars=())
    assert d.asked(T + 2 * MIN) == FLAGGED
    assert all(c["access_role"] == "" and "account_address" not in c
               for c in json.loads(d.read("calendars.json"))["calendars"])
    # the main export names him by address too: Family's event of the 12th he accepted, Kim's of the 13th not his
    him = {"organizer_me": False, "creator_me": False}
    d.export(T + 3 * MIN, calendars=(WORK,), roles=ROLES,
             extra=[{**record(FAMILY, *EVENTS[FAMILY]), **him, "my_response": "accepted"},
                    {**shared, "self_response": "accepted", **him, "my_response": ""}])
    assert d.copy(T + 3 * MIN) == ""
    cals = {c["id"]: c for c in json.loads(d.read("calendars.json"))["calendars"]}
    assert (cals[WORK]["access_role"], cals[WORK]["primary"], cals[WORK].get("account_address")) == \
        ("owner", True, "dana@example.test")
    assert (cals[FAMILY]["access_role"], cals[FAMILY]["data_owner"]) == ("writer", "kim@example.test")
    assert d.asked(T + 4 * MIN) == CLEAR
    assert d.state("2027-01-14") == "busy"                 # his own calendar
    assert d.state("2027-01-12") == "busy"                 # on Family, one he accepted
    assert d.state("2027-01-13") == "free"                 # on Family, Kim's plans, though "self" on Kim's copy
    copied = {e["id"]: e for e in map(json.loads, d.read("events.jsonl").splitlines())}
    assert (copied["ev-kim"].get("organizer_me"), copied["ev-kim"].get("my_response")) == (False, "")


def test_the_roles_are_read_strictly_and_an_unclear_one_is_left_out():
    good = {"account": "personal", "calendar": "Work", "access_role": "owner", "primary": True, "data_owner": ""}
    roles, addresses = DI.roles_of(json.dumps({"calendars": [good], "addresses": {"personal": "dana@example.test"}}))
    assert roles == {WORK: {"access_role": "owner", "primary": True, "data_owner": ""}}
    assert addresses == {"personal": "dana@example.test"}
    for text in ("not json", "[]", json.dumps({"time_zones": {"personal": "UTC"}}),            # an older export
                 json.dumps({"calendars": "x", "addresses": ["dana@example.test"]})):
        assert DI.roles_of(text) == ({}, {}), text
    bad = [{**good, "primary": "yes"}, {**good, "access_role": None}, {**good, "data_owner": 1}, {**good, "account": 2},
           {k: v for k, v in good.items() if k != "calendar"}, "Work"]
    assert DI.roles_of(json.dumps({"calendars": bad}))[0] == {}
    twice = [good, {**good, "access_role": "reader"}]                       # two calendars of one name: whose is whose?
    assert DI.roles_of(json.dumps({"calendars": twice}))[0] == {}
    assert DI.roles_of(json.dumps({"addresses": {"personal": "", "side": None}}))[1] == {}
