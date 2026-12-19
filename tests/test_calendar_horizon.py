# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/calendar-export.py --horizon (docs/CIRCLES.md §7.4 point 5): the unfiltered calendar list, every copy of
every event with the fields the day signer needs, into its own directory only. Invented calendars and events."""
import datetime as dt
import importlib.util
import json
import os

import daysign as DS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("calendar_export_horizon", os.path.join(ROOT, "scripts",
                                                                                    "calendar-export.py"))
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)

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
