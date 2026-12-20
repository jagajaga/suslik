# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/calendar-export.py's upcoming export, as an experimental instance copies it (desk-inputs): beside the accounts'
time zones, calendar-settings.json names each account's own address and each exported calendar's access role, primary
and data owner; each upcoming record names him by his addresses (organizer_me, creator_me, my_response), since
Google's self flags are about the calendar a copy is on. Invented accounts, calendars and events.

CALENDAR_EXPORT_UNDER_TEST points these tests at another copy of the script (tests/test_calendar_export_mutants.py)."""
import importlib.util
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("MYBOT_CONFIG_DIR", os.path.join(ROOT, "config"))
spec = importlib.util.spec_from_file_location(
    "calendar_export_roles",
    os.environ.get("CALENDAR_EXPORT_UNDER_TEST") or os.path.join(ROOT, "scripts", "calendar-export.py"))
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)

EVENT = {"id": "ev1", "iCalUID": "ev1@example.test", "status": "confirmed",
         "start": {"dateTime": "2027-01-12T09:00:00+01:00", "timeZone": "Europe/Berlin"},
         "end": {"dateTime": "2027-01-12T10:00:00+01:00"}, "summary": "Invented review",
         "organizer": {"email": "someone@example.test"},
         "attendees": [{"email": "a@example.test"}]}


@pytest.fixture(autouse=True)
def no_gmail(monkeypatch):
    """No test here asks Google for an account's aliases unless it says so."""
    monkeypatch.setattr(cal, "send_as", lambda tok: [])


def export(tmp_path, monkeypatch, lists: dict, events) -> tuple[dict, list[dict]]:
    """One `--upcoming-only` run over invented accounts (token = the key of `lists`); events(tok, cal_id) gives each
    calendar's events. Returns calendar-settings.json and the upcoming records."""
    for name in ("OUT_UPCOMING", "OUT_SETTINGS"):
        monkeypatch.setattr(cal, name, str(tmp_path / f"{name}.json"))
    monkeypatch.setattr(cal, "read_secrets", lambda: {f"GOOGLE_REFRESH_TOKEN_{k.upper()}": k for k in lists})
    monkeypatch.setattr(cal, "access_token", lambda sec, rt: rt)
    monkeypatch.setattr(cal, "list_calendars", lambda tok: lists[tok])
    monkeypatch.setattr(cal, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(cal, "upcoming_events", lambda tok, cid, days, now=None: events(tok, cid))
    monkeypatch.setattr(cal.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["calendar-export.py", "--upcoming-only"])
    cal.main()
    settings = json.loads((tmp_path / "OUT_SETTINGS.json").read_text())
    rows = [json.loads(x) for x in (tmp_path / "OUT_UPCOMING.json").read_text().splitlines()]
    return settings, rows


def test_the_upcoming_export_names_each_calendars_role_and_each_accounts_address(tmp_path, monkeypatch):
    lists = {"home": [{"id": "dana@example.test", "summary": "Dana", "accessRole": "owner", "primary": True},
                      {"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                       "dataOwner": "kim@example.test"},
                      {"id": "t@group.calendar.google.com", "summary": "Trips", "summaryOverride": "My trips",
                       "accessRole": "owner", "dataOwner": "dana@example.test"},
                      {"id": "x@group.v.calendar.google.com", "summary": "Holidays", "accessRole": "reader"}],
             "work": [{"id": "o@group.calendar.google.com", "summary": "Office", "accessRole": "reader"}]}
    settings, rows = export(tmp_path, monkeypatch, lists, lambda tok, cid: [{**EVENT, "id": cid, "iCalUID": cid}])
    assert settings.get("time_zones") == {"home": "UTC", "work": "UTC"} and settings.get("upcoming_days") == 7
    assert settings.get("addresses") == {"home": "dana@example.test"}        # work has no primary calendar listed
    # only the calendars it exports (Google's generated ones are skipped), by the name their records carry
    assert [(c.get("account"), c.get("calendar"), c.get("access_role"), c.get("primary"), c.get("data_owner"))
            for c in settings.get("calendars") or []] == [
        ("home", "Dana", "owner", True, ""), ("home", "Family", "writer", False, "kim@example.test"),
        ("home", "My trips", "owner", False, "dana@example.test"), ("work", "Office", "reader", False, "")]
    assert {r["calendar"] for r in rows} == {"Dana", "Family", "My trips", "Office"}
    # someone else organised each, and he is no attendee: nothing of it is his
    assert {(r.get("organizer_me"), r.get("creator_me"), r.get("my_response")) for r in rows} == {(False, False, "")}


def test_an_upcoming_record_names_him_by_address_not_by_googles_self_flags():
    """On Kim's calendar Kim is "self": his own answer is the attendee with his address, in any case."""
    kim = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
           "creator": {"email": "KIM@example.test", "self": True},
           "attendees": [{"email": "room@example.test", "resource": True, "responseStatus": "accepted"},
                         {"email": "kim@example.test", "self": True, "responseStatus": "accepted"},
                         {"email": "Dana@Example.test", "responseStatus": "declined"}]}
    mine = frozenset({"dana@example.test"})
    r = cal.upcoming_record("home", "Family", kim, mine)
    assert r["self_response"] == "accepted"                                 # Kim's, as before
    assert (r.get("organizer_me"), r.get("creator_me"), r.get("my_response")) == (False, False, "declined")
    r = cal.upcoming_record("home", "Family", {**kim, "creator": {"email": "dana@example.test"}}, mine)
    assert (r.get("organizer_me"), r.get("creator_me")) == (False, True)
    r = cal.upcoming_record("home", "Family", {**kim, "organizer": {"email": "DANA@example.test"}}, mine)
    assert (r.get("organizer_me"), r.get("creator_me")) == (True, False)
    # a room booked under his address is not his answer
    room = {**kim, "attendees": [{"email": "dana@example.test", "resource": True, "responseStatus": "accepted"}]}
    assert cal.upcoming_record("home", "Family", room, mine).get("my_response") == ""
    r = cal.upcoming_record("home", "Family", kim)                          # no address known: nothing his
    assert (r.get("organizer_me"), r.get("creator_me"), r.get("my_response")) == (False, False, "")


def test_his_addresses_come_from_every_account_before_any_event_is_read(tmp_path, monkeypatch):
    """Kim's family calendar is listed under his home account; he answered at his work address, whose account is
    read after it."""
    lists = {"home": [{"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                       "dataOwner": "kim@example.test"}],
             "work": [{"id": "Dana@Work.example", "summary": "Work", "accessRole": "owner", "primary": True}]}
    ev = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
          "attendees": [{"email": "dana@work.example", "responseStatus": "tentative"}]}
    settings, rows = export(tmp_path, monkeypatch, lists,
                            lambda tok, cid: [{**ev, "id": cid, "iCalUID": cid}])
    assert settings.get("addresses") == {"work": "Dana@Work.example"}
    assert {r["calendar"]: r.get("my_response") for r in rows} == {"Family": "tentative", "Work": "tentative"}


def test_his_send_as_aliases_are_his_addresses_too(tmp_path, monkeypatch):
    """Kim invites him at an alias of his: his answer is that attendee's."""
    lists = {"home": [{"id": "dana@example.test", "summary": "Dana", "accessRole": "owner", "primary": True},
                      {"id": "f@group.calendar.google.com", "summary": "Family", "accessRole": "writer",
                       "dataOwner": "kim@example.test"}]}
    ev = {**EVENT, "organizer": {"email": "kim@example.test", "self": True},
          "attendees": [{"email": "kim@example.test", "self": True, "responseStatus": "accepted"},
                        {"email": "Dana.Alias@example.test", "responseStatus": "declined"}]}
    monkeypatch.setattr(cal, "send_as", lambda tok: ["dana.alias@example.test"] if tok == "home" else [])
    settings, rows = export(tmp_path, monkeypatch, lists, lambda tok, cid: [{**ev, "id": cid, "iCalUID": cid}])
    assert {r.get("my_response") for r in rows} == {"declined"}
    assert settings.get("addresses") == {"home": "dana@example.test"}       # the account's own address only


def test_asking_gmail_for_the_aliases_is_best_effort(monkeypatch):
    """An account linked before its Gmail scope, or any error: no aliases, never a stop."""
    answers = iter([{"sendAs": [{"sendAsEmail": "dana@example.test"}, {"sendAsEmail": "Dana.Alias@example.test"},
                                {"displayName": "no address"}, "x"]},
                    RuntimeError("HTTP 403"), OSError("unreachable"), ValueError("not JSON")])

    def gmail(url, data=None, headers=None):
        assert url == f"{cal.GMAIL}/users/me/settings/sendAs" and headers == {"Authorization": "Bearer tok"}
        got = next(answers)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.undo()
    monkeypatch.setattr(cal, "http_json", gmail)
    got = []
    for _ in range(4):
        try:
            got.append(cal.send_as("tok"))
        except Exception as e:                  # noqa: BLE001 - a raise is the failure this test names
            got.append(f"it raised {type(e).__name__}")
    assert got == [["dana@example.test", "Dana.Alias@example.test"], [], [], []]
