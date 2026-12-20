# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/calendar-export.py --horizon (docs/CIRCLES.md §7.4 point 5): the unfiltered calendar list, every copy of
every event with the fields the day signer needs, into its own directory only. Invented calendars and events."""
import datetime as dt
import importlib.util
import json
import os

import pytest

import daysign as DS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("calendar_export_horizon", os.path.join(ROOT, "scripts",
                                                                                    "calendar-export.py"))
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)

@pytest.fixture(autouse=True)
def no_gmail(monkeypatch):
    """No test here asks Google for an account's aliases."""
    monkeypatch.setattr(cal, "send_as", lambda tok: [])


EVENT = {"id": "ev1", "iCalUID": "ev1@example.test", "status": "confirmed", "eventType": "default",
         "start": {"dateTime": "2027-01-12T09:00:00+01:00", "timeZone": "Europe/Berlin"},
         "end": {"dateTime": "2027-01-12T10:00:00+01:00"}, "updated": "2027-01-01T10:00:00.000Z",
         "summary": "Invented review", "organizer": {"email": "someone@example.test"},
         "attendees": [{"email": "me@example.test", "self": True, "responseStatus": "needsAction"},
                       {"email": "a@example.test"}, {"email": "room@example.test", "resource": True}],
         "extendedProperties": {"private": {cal.ASSISTANT_TAG: "1"}}}


def test_a_horizon_record_carries_what_the_day_signer_reads():
    r = cal.horizon_record("personal", "cal-1@example.test", EVENT)
    assert r["calendar_id"] == "cal-1@example.test" and r["organizer_self"] is False
    assert r["self_response"] == "needsAction" and r["others"] == 1 and r["assistant"] is True
    assert r["transparency"] == "opaque" and r["event_type"] == "default" and r["updated"] == EVENT["updated"]
    bare = cal.horizon_record("personal", "c", {"id": "x", "start": {"date": "2027-01-12"},
                                                "end": {"date": "2027-01-13"}})
    assert bare["organizer_self"] is False and bare["all_day"] is True    # unknown: not organised by the owner


def test_horizon_writes_only_its_own_directory_and_keeps_every_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(cal, "access_token", lambda sec, rt: "tok")
    monkeypatch.setattr(cal, "account_timezone", lambda tok: "Europe/Berlin")
    monkeypatch.setattr(cal, "list_calendars", lambda tok: [
        {"id": "cal-1@example.test", "summary": "Mine", "accessRole": "owner", "primary": True},
        {"id": "x@group.v.calendar.google.com", "summary": "Holidays", "accessRole": "reader"},
        {"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
         "dataOwner": "kim@example.test"}])
    monkeypatch.setattr(cal, "upcoming_events", lambda tok, cid, days, now=None: [EVENT])
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    for name in ("OUT_UPCOMING", "OUT_SETTINGS", "OUT_JSONL"):
        monkeypatch.setattr(cal, name, str(tmp_path / "must-not-exist" / name))
    out = tmp_path / "calendar"
    now = dt.datetime(2027, 1, 11, 9, tzinfo=dt.timezone.utc)
    cal.horizon({"personal": "rt"}, {}, 366, str(out), False, now)
    assert not (tmp_path / "must-not-exist").exists()
    meta = json.load(open(out / "calendars.json"))
    assert [c["generated"] for c in meta["calendars"]] == [False, True, False]   # the unfiltered list
    # what the day signer decides whose each is from: his primary one, a generated one, and one someone else owns
    assert [c["data_owner"] for c in meta["calendars"]] == ["", "", "kim@example.test"]
    assert list(DS.classes(meta["calendars"], {"classes": {}}).values()) == ["mine", "not_mine", "shared"]
    assert meta["until"] == "2028-01-12" and meta["covers_to"] == int((now + dt.timedelta(days=366)).timestamp() * 1000)
    assert meta["fetched_at"] == int(now.timestamp() * 1000)
    cals, events, m = DS.load_calendar(str(out), int(now.timestamp() * 1000))
    assert len(events) == 3 and {e["calendar_id"] for e in events} == {c["id"] for c in cals}
    assert json.load(open(out / "settings.json"))["time_zones"] == {"personal": "Europe/Berlin"}


def test_him_on_each_copy_is_found_by_his_addresses():
    """Google's self flags are about the calendar a copy is on: on Kim's calendar Kim is "self". The export also names
    him by his accounts' addresses: the organizer, the creator, and the answer of the attendee with his address."""
    mine = frozenset({"dana@example.test", "dana@work.example"})
    kim = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
           "creator": {"email": "kim@example.test", "self": True},
           "attendees": [{"email": "kim@example.test", "self": True, "responseStatus": "accepted"},
                         {"email": "Dana@Work.example", "responseStatus": "declined"}]}
    r = cal.horizon_record("personal", "family@example.test", kim, mine)
    assert (r["organizer_self"], r["self_response"]) == (True, "accepted")          # Kim's, on Kim's calendar
    assert (r["organizer_me"], r["creator_me"], r["my_response"]) == (False, False, "declined")
    made = {**kim, "creator": {"email": "dana@example.test"}, "attendees": []}
    r = cal.horizon_record("personal", "family@example.test", made, mine)
    assert (r["organizer_me"], r["creator_me"], r["my_response"]) == (False, True, "")
    r = cal.horizon_record("personal", "family@example.test", kim)                  # no address known: nothing his
    assert (r["organizer_me"], r["creator_me"], r["my_response"]) == (False, False, "")


def test_the_horizon_knows_his_addresses_from_every_account_before_it_reads_an_event(tmp_path, monkeypatch):
    lists = {"h": [{"id": "dana@example.test", "summary": "Dana", "accessRole": "owner", "primary": True}],
             "w": [{"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                    "dataOwner": "kim@example.test"},
                   {"id": "Dana@Work.example", "summary": "Work", "accessRole": "owner", "primary": True}]}
    ev = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
          "attendees": [{"email": "dana@example.test", "responseStatus": "tentative"},
                        {"email": "dana@work.example", "responseStatus": "accepted"}]}
    monkeypatch.setattr(cal, "access_token", lambda sec, rt: rt)
    monkeypatch.setattr(cal, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(cal, "list_calendars", lambda tok: lists[tok])
    monkeypatch.setattr(cal, "upcoming_events", lambda tok, cid, days, now=None: [ev])
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    out = tmp_path / "calendar"
    cal.horizon({"a": "h", "b": "w"}, {}, 30, str(out), False, dt.datetime(2027, 1, 11, 9, tzinfo=dt.timezone.utc))
    rows = [json.loads(x) for x in (out / "events.jsonl").read_text().splitlines()]
    assert {r["calendar_id"]: r["my_response"] for r in rows} == {"dana@example.test": "tentative",
                                                                  "f@group.calendar.google.com": "tentative",
                                                                  "Dana@Work.example": "tentative"}


def test_the_upcoming_export_names_each_calendars_role_for_an_experimental_copy(tmp_path, monkeypatch):
    """The main instance's upcoming export (what an experimental instance's desk-inputs copies) says, beside the
    accounts' time zones, each account's own address and each exported calendar's access role, primary and data
    owner, by the name its records carry: from them the copy's day signer decides whose each calendar is."""
    import sys
    spec = importlib.util.spec_from_file_location("desk_inputs_roles", os.path.join(ROOT, "scripts", "desk-inputs.py"))
    di = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(di)
    for name in ("OUT_UPCOMING", "OUT_SETTINGS"):
        monkeypatch.setattr(cal, name, str(tmp_path / f"{name}.json"))
    lists = {"home": [{"id": "dana@example.test", "summary": "Dana", "accessRole": "owner", "primary": True},
                      {"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                       "dataOwner": "kim@example.test"},
                      {"id": "t@group.calendar.google.com", "summary": "Trips", "accessRole": "owner",
                       "dataOwner": "dana@example.test"},
                      {"id": "x@group.v.calendar.google.com", "summary": "Holidays", "accessRole": "reader"}],
             "work": [{"id": "o@group.calendar.google.com", "summary": "Office", "accessRole": "reader"}]}
    monkeypatch.setattr(cal, "read_secrets", lambda: {"GOOGLE_REFRESH_TOKEN_HOME": "h", "GOOGLE_REFRESH_TOKEN_WORK": "w"})
    monkeypatch.setattr(cal, "access_token", lambda sec, rt: rt)
    monkeypatch.setattr(cal, "list_calendars", lambda tok: lists["home" if tok == "h" else "work"])
    monkeypatch.setattr(cal, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(cal, "upcoming_events", lambda tok, cid, days, now=None: [{**EVENT, "id": cid,
                                                                                  "iCalUID": cid}])
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["calendar-export.py", "--upcoming-only"])
    cal.main()
    settings = open(tmp_path / "OUT_SETTINGS.json").read()
    got = json.loads(settings)
    assert got["addresses"] == {"home": "dana@example.test"}             # work has no primary calendar listed
    assert [(c["account"], c["calendar"], c["access_role"], c["primary"], c["data_owner"]) for c in got["calendars"]] \
        == [("home", "Dana", "owner", True, ""), ("home", "Family", "writer", False, "kim@example.test"),
            ("home", "Trips", "owner", False, "dana@example.test"), ("work", "Office", "reader", False, "")]
    lines = open(tmp_path / "OUT_UPCOMING.json").read().splitlines()
    # each record names him by his address too: EVENT's organizer is someone else, he is no attendee
    assert {(r["calendar"], r["organizer_me"], r["creator_me"], r["my_response"]) for r in map(json.loads, lines)} \
        == {(c, False, False, "") for c in ("Dana", "Family", "Trips", "Office")}
    meta, _ = di.horizon_from_upcoming(lines, 0, *di.roles_of(settings))
    assert DS.classes(meta["calendars"], {"classes": {}}) == {"home/Dana": "mine", "home/Family": "shared",
                                                              "home/Trips": "mine", "work/Office": "not_mine"}


def test_an_upcoming_record_names_him_by_address():
    """The upcoming export an experimental instance copies: on Kim's calendar Kim is "self"; his own answer is the
    attendee with his address."""
    kim = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
           "creator": {"email": "KIM@example.test", "self": True},
           "attendees": [{"email": "kim@example.test", "self": True, "responseStatus": "accepted"},
                         {"email": "Dana@example.test", "responseStatus": "declined"}]}
    r = cal.upcoming_record("home", "Family", kim, frozenset({"dana@example.test"}))
    assert r["self_response"] == "accepted"
    assert (r.get("organizer_me"), r.get("creator_me"), r.get("my_response")) == (False, False, "declined")
    r = cal.upcoming_record("home", "Family", {**kim, "creator": {"email": "dana@example.test"}},
                            frozenset({"dana@example.test"}))
    assert r.get("creator_me") is True


def test_his_send_as_aliases_are_his_addresses_too(tmp_path, monkeypatch):
    """Kim invites him at an alias of his: his answer is that attendee's. Asking Gmail for them may fail (an account
    linked before its scope): then none, never a stop."""
    lists = {"h": [{"id": "dana@example.test", "summary": "Dana", "accessRole": "owner", "primary": True},
                   {"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                    "dataOwner": "kim@example.test"}]}
    ev = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
          "attendees": [{"email": "kim@example.test", "self": True, "responseStatus": "accepted"},
                        {"email": "Dana.Alias@example.test", "responseStatus": "declined"}]}
    monkeypatch.setattr(cal, "send_as", lambda tok: ["dana.alias@example.test"])
    monkeypatch.setattr(cal, "access_token", lambda sec, rt: rt)
    monkeypatch.setattr(cal, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(cal, "list_calendars", lambda tok: lists[tok])
    monkeypatch.setattr(cal, "upcoming_events", lambda tok, cid, days, now=None: [ev])
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    out = tmp_path / "calendar"
    cal.horizon({"a": "h"}, {}, 30, str(out), False, dt.datetime(2027, 1, 11, 9, tzinfo=dt.timezone.utc))
    rows = [json.loads(x) for x in (out / "events.jsonl").read_text().splitlines()]
    assert {r.get("my_response") for r in rows} == {"declined"}
    answers = iter([{"sendAs": [{"sendAsEmail": "dana@example.test"}, {"sendAsEmail": "Dana.Alias@example.test"},
                                {"displayName": "no address"}, "x"]}, RuntimeError("HTTP 403")])

    def gmail(url, data=None, headers=None):
        got = next(answers)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.undo()
    monkeypatch.setattr(cal, "http_json", gmail)
    assert cal.send_as("tok") == ["dana@example.test", "Dana.Alias@example.test"]
    try:
        got = cal.send_as("tok")
    except RuntimeError:
        got = "it raised"
    assert got == []
