# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from app import context, pipeline, speakers, suggest, voices
from app.jobs import JobStore
from app.pipeline import housekeeping, run_once

from helpers import SUMMARY, Counter, FakeTelegram, deps, settings
from test_voices import OWNER, PETR, audio_for, embedders, run_meeting, scribe_for, setup

UTC = timezone.utc


def ev(summary, start, end, attendees=(), names=None, self_email="me@x.io", location="", all_day=False):
    return {"account": "x", "calendar": "me@x.io", "id": summary, "summary": summary, "start": start, "end": end,
            "all_day": all_day, "location": location, "attendees": sorted(set(attendees) | {self_email}),
            "attendee_names": names or {}, "self_email": self_email, "organizer": self_email}


_clock = [1_700_000_000.0]


def write_cal(path: Path, events):
    """Each write gets a strictly later mtime, like the hourly export (reload is keyed on mtime)."""
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    _clock[0] += 10
    os.utime(path, (_clock[0], _clock[0]))


def test_event_matching_and_attendee_names(tmp_path):
    cal_path = tmp_path / "cal.jsonl"
    (tmp_path / "contacts.json").write_text(json.dumps({"by_email": {"petr@y.com": "Пётр Иванов"}, "people": []}))
    write_cal(cal_path, [
        ev("Lunch", "2026-10-05T12:00:00+02:00", "2026-10-05T13:00:00+02:00"),                       # no attendees
        ev("Review", "2026-10-05T12:30:00+02:00", "2026-10-05T13:30:00+02:00",
           ["george@z.com", "petr@y.com", "tomas.becker@q.io"], {"george@z.com": "George Smith"}, location="Harbor Café"),
        ev("Holiday", "2026-10-05", "2026-10-06", all_day=True),
        ev("Brief", "2026-10-05T13:55:00+02:00", "2026-10-05T14:00:00+02:00", ["a@b.c"]),             # tiny overlap
    ])
    cal = context.Calendar(cal_path, context.Contacts(tmp_path / "contacts.json"))
    e = cal.event_for(datetime(2026, 10, 5, 10, 40, tzinfo=UTC), datetime(2026, 10, 5, 11, 50, tzinfo=UTC))
    assert e["title"] == "Review" and e["location"] == "Harbor Café"
    assert [(a["name"], a["source"]) for a in e["attendees"]] == [
        ("George Smith", "calendar"), ("Пётр Иванов", "contacts"), ("Tomas Becker", "email")]   # owner excluded
    assert cal.event_for(datetime(2026, 10, 5, 20, 0, tzinfo=UTC), datetime(2026, 10, 5, 21, 0, tzinfo=UTC)) is None
    # 5 min overlap of a 2 h meeting is not "this event"
    assert cal.event_for(datetime(2026, 10, 5, 11, 55, tzinfo=UTC), datetime(2026, 10, 5, 13, 55, tzinfo=UTC)) is None
    write_cal(cal_path, [ev("Moved", "2026-10-05T12:30:00+02:00", "2026-10-05T13:30:00+02:00", ["x@y.z"])])
    assert cal.event_for(datetime(2026, 10, 5, 10, 40, tzinfo=UTC), datetime(2026, 10, 5, 11, 50, tzinfo=UTC))["title"] == "Moved"


def test_new_meeting_carries_its_event_everywhere(tmp_path, monkeypatch):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [ev("Budget review", "2026-10-05T15:00:00+02:00", "2026-10-05T16:00:00+02:00",
                            ["sasha@x.io"], {"sasha@x.io": "Sasha K"}, location="Northwind office")])
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda a: None)
    tg = FakeTelegram()
    summ = Counter(SUMMARY)
    d = deps(telegram=tg, summarize=summ)
    d.calendar = context.Calendar(cal_path)
    data = b"\x51" * 4096
    staged = tmp_path / "s.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged,
                           filename="Voice_261005_152926.m4a", size=4096, recorded_at="2026-10-05T15:29:30+02:00")
    run_once(store, s, d)
    m = store.read(meta["id"])
    assert m["calendar"]["title"] == "Budget review" and m["place"]["label"] == "Northwind office"
    note = Path(json.loads((store.dir(meta["id"]) / "vault.json").read_text())["note"]).read_text()
    assert 'event: "Budget review"' in note and 'invited: ["Sasha K"]' in note
    assert "📅 **Budget review** · invited: Sasha K" in note
    assert "📅 Budget review" in tg.calls[1][2]
    ctx = summ.kwargs[0][1]["speaker_key"]
    assert "«Budget review» at Northwind office; also invited: Sasha K" in ctx


def test_events_appearing_later_are_attached(tmp_path, monkeypatch):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [])
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda a: None)
    d = deps()
    d.calendar = context.Calendar(cal_path)
    data = b"\x52" * 4096
    staged = tmp_path / "s.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged,
                           filename="Voice_261005_152926.m4a", size=4096, recorded_at="2026-10-05T15:29:30+02:00")
    run_once(store, s, d)
    assert store.read(meta["id"])["calendar"] is None
    state = {}
    housekeeping(store, s, d, state, 0)                     # calendar unchanged since: nothing to do
    write_cal(cal_path, [ev("Retro", "2026-10-05T15:00:00+02:00", "2026-10-05T16:00:00+02:00", ["p@q.r"], {"p@q.r": "Petr"})])
    housekeeping(store, s, d, state, 0)
    assert store.read(meta["id"])["calendar"]["title"] == "Retro"
    note = Path(json.loads((store.dir(meta["id"]) / "vault.json").read_text())["note"]).read_text()
    assert 'event: "Retro"' in note and 'invited: ["Petr"]' in note


def test_invitees_become_suggestions_and_combine_with_conversation(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    summary = {**SUMMARY, "speakers": [{"speaker": 2, "name": "Тома", "role": "", "evidence": "«Тома, привет»"}]}
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR},
                            "Voice_261005_152926.m4a", summary=summary)
    store.update(job, calendar={"title": "Sync", "attendees": [{"name": "Tomas Becker", "email": "r@a.io"}]})
    pid = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    top = suggest.suggest(store, bank, pid)[0]
    assert top.meetings == 1 and top.invited == 1 and top.confidence == "high"
    assert suggest.describe(top, "Robin").startswith("Probably ")
    assert "invited to this meeting" in suggest.describe(top, "Robin")


def test_prefix_names():
    assert suggest.same_name("Тома", "Tomas Becker")
    assert suggest.same_name("Alex", "Alexander")
    assert not suggest.same_name("Dan", "Daniel")      # too short to trust
    assert not suggest.same_name("Маша", "Саша")


def test_event_with_people_beats_a_bigger_solo_block(tmp_path):
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [
        ev("Focus time", "2026-10-05T09:00:00+02:00", "2026-10-05T18:00:00+02:00"),           # covers everything, nobody else
        ev("1:1 with Sasha", "2026-10-05T15:00:00+02:00", "2026-10-05T15:30:00+02:00", ["s@x.io"], {"s@x.io": "Sasha"}),
    ])
    e = context.Calendar(cal_path).event_for(datetime(2026, 10, 5, 13, 0, tzinfo=UTC), datetime(2026, 10, 5, 13, 50, tzinfo=UTC))
    assert e["title"] == "1:1 with Sasha"


def test_roster_names_the_one_contact_a_guess_points_to(tmp_path):
    r = tmp_path / "roster.json"
    r.write_text(json.dumps({
        "tg_1": {"canonical": "Томас Беккер", "aliases": ["Tomas Becker"], "is_group": False},
        "tg_2": {"canonical": "Саша Иванов", "aliases": [], "is_group": False},
        "tg_3": {"canonical": "Саша Петров", "aliases": [], "is_group": False},
        "g_1": {"canonical": "Тома чат", "aliases": [], "is_group": True},
    }))
    roster = context.Roster(r)
    assert suggest.roster_match("Тома", roster) == "Томас Беккер"
    assert suggest.roster_match("Саша", roster) is None          # two Sashas: don't guess
    assert suggest.roster_match("George", roster) is None


def test_multi_day_listings_are_not_meetings(tmp_path):
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [
        ev("Craft Fair Pop-up", "2026-10-06T10:00:00-07:00", "2026-10-10T18:00:00-07:00", location="Expo Hall"),
        ev("Coffee with Maya", "2026-10-07T12:00:00-07:00", "2026-10-07T13:00:00-07:00"),
        ev("Day block", "2026-10-07T09:00:00-07:00", "2026-10-07T16:00:00-07:00"),
    ])
    cal = context.Calendar(cal_path)
    pdt = lambda h, m: datetime(2026, 10, 7, h, m, tzinfo=UTC) + __import__("datetime").timedelta(hours=7)
    assert cal.event_for(pdt(12, 3), pdt(12, 50))["title"] == "Coffee with Maya"   # tightest fit beats a 7 h block
    assert cal.event_for(pdt(17, 0), pdt(17, 30)) is None                         # only the week-long listing covers it


def test_wrong_older_matches_are_rechecked_and_cleared(tmp_path, monkeypatch):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [ev("Pop-up week", "2026-10-01T00:00:00+02:00", "2026-10-09T00:00:00+02:00", location="Store")])
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda a: None)
    d = deps()
    d.calendar = context.Calendar(cal_path)
    data = b"\x53" * 4096
    staged = tmp_path / "s.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged,
                           filename="Voice_261005_152926.m4a", size=4096, recorded_at="2026-10-05T15:29:30+02:00")
    run_once(store, s, d)
    # simulate a match made by the old rules
    store.update(meta["id"], calendar={"title": "Pop-up week", "attendees": [], "location": "Store"},
                 place={"label": "Store", "kind": "calendar"}, calendar_version=1)
    housekeeping(store, s, d, {}, 0)
    m = store.read(meta["id"])
    assert m["calendar"] is None and m["place"] is None and m["calendar_version"] == pipeline.CALENDAR_MATCH_VERSION


def test_overlapping_solo_rsvps_are_ambiguous_but_people_still_win(tmp_path):
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [
        ev("Keynote talk", "2026-10-07T12:00:00-07:00", "2026-10-07T13:00:00-07:00"),
        ev("Workshop 101", "2026-10-07T12:00:00-07:00", "2026-10-07T13:30:00-07:00"),
    ])
    cal = context.Calendar(cal_path)
    t = lambda h, m: datetime(2026, 10, 7, h, m, tzinfo=UTC) + __import__("datetime").timedelta(hours=7)
    assert cal.event_for(t(12, 3), t(12, 50)) is None
    write_cal(cal_path, [
        ev("Keynote talk", "2026-10-07T12:00:00-07:00", "2026-10-07T13:00:00-07:00"),
        ev("Workshop 101", "2026-10-07T12:00:00-07:00", "2026-10-07T13:30:00-07:00"),
        ev("Lunch with Sam", "2026-10-07T12:00:00-07:00", "2026-10-07T13:00:00-07:00", ["v@x.io"]),
    ])
    assert cal.event_for(t(12, 3), t(12, 50))["title"] == "Lunch with Sam"
    write_cal(cal_path, [ev("Drive to Springfield", "2026-10-07T09:00:00-07:00", "2026-10-07T13:00:00-07:00")])
    assert cal.event_for(t(12, 3), t(12, 50))["title"] == "Drive to Springfield"   # a single solo event is fine


def test_api_lists_place_event_participants_and_nearby(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from helpers import TOKEN
    from test_voices import SASHA
    s, store, bank = setup(tmp_path)
    s = s.__class__(**{**s.__dict__, "meeting_tz": "America/New_York"})
    cal_path = tmp_path / "cal.jsonl"
    write_cal(cal_path, [
        ev("Lunch with Sasha", "2026-10-05T09:00:00-04:00", "2026-10-05T10:00:00-04:00", ["s@x.io"], {"s@x.io": "Sasha"},
           location="Harbor Café"),
        ev("Dentist", "2026-10-05T11:30:00-04:00", "2026-10-05T12:00:00-04:00"),
        ev("Pop-up week", "2026-10-01T00:00:00-04:00", "2026-10-09T00:00:00-04:00"),
    ])
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, d, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    store.update(job, meeting_utc="2026-10-05T13:29:26+00:00", duration_s=40, tz="America/New_York",
                 place={"label": "Harbor Café", "lat": 48.85, "lng": 2.35, "kind": "visit"})
    d.calendar = context.Calendar(cal_path)
    c = TestClient(create_app(s, d, start_worker=False))
    H = {"Authorization": f"Bearer {TOKEN}"}
    row = c.get("/v1/recordings", headers=H).json()["recordings"][0]
    assert row["place"] == {"label": "Harbor Café", "lat": 48.85, "lng": 2.35}
    assert [(x["label"], x["owner"], x["named"]) for x in row["participants"]][0] == ("Robin", True, True)
    sasha = row["participants"][1]["person"]
    assert [r["id"] for r in c.get(f"/v1/recordings?person={sasha}", headers=H).json()["recordings"]] == [job]
    assert c.get("/v1/recordings?person=voice-9999", headers=H).json()["recordings"] == []
    det = c.get(f"/v1/recordings/{job}/detail", headers=H).json()
    assert [(e["title"], e["overlaps"]) for e in det["nearby_events"]] == [("Lunch with Sasha", True), ("Dentist", False)]
    assert det["nearby_events"][0]["start"] == "2026-10-05T09:00:00"   # the meeting zone's wall clock, not UTC
    assert det["place_detail"]["lat"] == 48.85
    v = c.get(f"/v1/voices/{sasha}", headers=H).json()
    assert v["last_seen"].startswith("2026-10-05") and v["samples"][0]["lat"] == 48.85


def test_names_in_event_titles_read_by_the_summarizer():
    me = ["Robin", "Robin Rivera", "Rivera", "Роб"]
    # the summarizer's read is taken as it is, minus the owner and repeats
    assert suggest.names_in_title("Обед с Иваном", me, read=["Иван"]) == ["Иван"]
    assert suggest.names_in_title("Maya x Rivera", me, read=["Maya", "Robin", "maya"]) == ["Maya"]
    assert suggest.names_in_title("Quiz Evening | Partiful", me, read=[]) == []
    assert suggest.names_in_title("", me, read=["Maya"]) == []


def test_names_in_event_titles_from_known_people():
    """Without the summarizer's read: only names the owner's data knows, never the shape of the title."""
    me = ["Robin", "Robin Rivera", "Rivera", "Роб"]
    known = ["Maya Chen", "Sam", "Jordan Patel", "Priya Nair", "Sasha", "Kiran", "Иван Петров"]
    cases = {
        "Maya x Rivera — Harbor Café (Pier 9)": ["Maya"],
        "Robin <> Sam _ in person": ["Sam"],
        "Jordan Patel and Priya Nair": ["Jordan Patel", "Priya Nair"],
        "Lunch with Sasha": ["Sasha"],
        "Kiran": ["Kiran"],
        "Ivan Petrov dinner": ["Ivan Petrov"],           # any script: a known name in the other one
        "Nadia": [],                                       # nobody the owner knows
        "Quiz Evening | Partiful": [],
        "Status call — Project": [],
        "Focus time": [],
        "": [],
    }
    for title, want in cases.items():
        assert suggest.names_in_title(title, me, known) == want, title
    kn = suggest.KnownNames(known)
    assert suggest.names_in_title("Lunch with Sasha", me, kn.plus(["Nadia"])) == ["Sasha"]
    assert suggest.names_in_title("Nadia", me, kn.plus(["Nadia"])) == ["Nadia"]


def test_event_title_names_the_only_unknown_speaker(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261005_152926.m4a")
    store.update(job, calendar={"title": "Maya x Rivera — Harbor Café", "attendees": []})
    (store.dir(job) / "look.json").write_text(json.dumps({"title_people": ["Maya"], "calendar_title": "Maya x Rivera — Harbor Café"}))
    bank.people[voices.OWNER_ID]["aliases"] = ["Rivera"]
    pid = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    top = suggest.suggest(store, bank, pid)[0]
    assert (top.name, top.titled, top.confidence) == ("Maya", 1, "high")
    assert "named in the calendar event" in suggest.describe(top, "Robin")
