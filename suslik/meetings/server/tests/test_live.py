# SPDX-License-Identifier: AGPL-3.0-only
"""Meetings from live transcripts (POST /v1/transcripts) and what is on the calendar now (GET /v1/calendar/current).

The owner's rule: a live meeting keeps its transcript only. No audio is accepted, stored or sent anywhere."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import context, speakers
from app.main import AUDIO_EXT, create_app
from app.pipeline import run_once
from app.transcript import build_turns

from helpers import TOKEN, Counter, FakeTelegram, deps, settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER = "Robin"

SEGMENTS = [
    {"speaker": "me", "start": 0.5, "end": 3.0, "text": "Hi Anna, thanks for joining."},
    {"speaker": "them", "start": 3.2, "end": 6.0, "text": "Hi! Let's talk about the budget."},
    {"speaker": "me", "start": 6.5, "end": 9.0, "text": "Sure, we need it by Friday."},
]

GIVEN_SUMMARY = {
    "title": "Budget for next quarter",
    "description": "Robin and Anna discussed the budget.",
    "key_points": ["Budget is due", " "],
    "decisions": ["Send the budget by Friday"],
    "action_items": [{"task": "Prepare the budget table", "owner": "Anna", "due": "Friday"}],
    "speakers": [{"speaker": "them", "name": "Anna", "role": "finance", "evidence": "Hi Anna"}],
    "language": "en",
}


def body(**kw) -> dict:
    b = {"external_id": "live:abc123", "source": "live", "started_at": "2026-11-20T15:00:00+01:00",
         "duration_s": 600, "language": "en", "owner_speaker": "me", "segments": SEGMENTS}
    b.update(kw)
    return b


def setup(tmp_path, summarize=None, **kw):
    s = settings(tmp_path, owner_name=OWNER, owner_emails=("robin@example.com",), **kw)
    tg = FakeTelegram()
    d = deps(telegram=tg, summarize=summarize or Counter({**GIVEN_SUMMARY, "speakers": [], "title": "From Claude"}))
    app = create_app(s, deps=d, start_worker=False)
    return TestClient(app), app.state.store, s, d, tg


def post(c, payload, **headers):
    return c.post("/v1/transcripts", content=json.dumps(payload), headers={**AUTH, "Content-Type": "application/json",
                                                                           **headers})


def audio_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and (p.suffix.lower() in AUDIO_EXT or p.stem == "audio")]


# ---------------------------------------------------------------------------------------------- the request


def test_create_then_same_external_id_is_idempotent(tmp_path):
    c, store, s, _, _ = setup(tmp_path)
    r = post(c, body())
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["status"] == "queued" and first["duplicate"] is False and set(first) == {"id", "status", "duplicate"}
    again = post(c, body(segments=SEGMENTS[:1]))
    assert again.status_code == 200 and again.json()["id"] == first["id"] and again.json()["duplicate"] is True
    assert len([d for d in store.jobs.iterdir() if d.is_dir()]) == 1
    other = post(c, body(external_id="live:other"))
    assert other.status_code == 201 and other.json()["id"] != first["id"]

    meta = store.read(first["id"])
    assert meta["source"] == "live" and meta["audio_ext"] == "" and meta["recorded_at"] == "2026-11-20T15:00:00+01:00"
    assert meta["live"]["external_id"] == "live:abc123" and meta["live"]["speakers"] == {"me": 1, "them": 2}
    d = store.dir(first["id"])
    assert speakers.load_voices(d) == {"speakers": {}, "overrides": {1: OWNER}, "written": {}}
    turns = build_turns(json.loads((d / "scribe.json").read_text()))
    assert [(t.speaker, t.text) for t in turns] == [(1, "Hi Anna, thanks for joining."),
                                                    (2, "Hi! Let's talk about the budget."),
                                                    (1, "Sure, we need it by Friday.")]
    assert turns[0].start == 0.5 and turns[0].end == 3.0
    assert not (d / "summary.json").exists()  # none given: the summarizer writes it


def test_auth_is_required(tmp_path):
    c, *_ = setup(tmp_path)
    r = c.post("/v1/transcripts", content=json.dumps(body()), headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    assert c.get("/v1/calendar/current").status_code == 401


@pytest.mark.parametrize("field,where", [("audio", "top"), ("pcm", "top"), ("data", "top"), ("file", "top"),
                                         ("audio", "segment"), ("audio_url", "summary"), ("audio", "event")])
def test_any_unknown_field_audio_included_is_refused(tmp_path, field, where):
    c, store, *_ = setup(tmp_path)
    b = body(event={"title": "Budget", "start": "2026-11-20T15:00:00+01:00", "end": "2026-11-20T16:00:00+01:00",
                    "attendees": []}, summary=dict(GIVEN_SUMMARY), segments=[dict(x) for x in SEGMENTS])
    target = {"top": b, "segment": b["segments"][0], "summary": b["summary"], "event": b["event"]}[where]
    target[field] = "UklGRiQAAABXQVZFZm10IBAAAAABAAEA"
    r = post(c, b)
    assert r.status_code == 422, r.text
    assert any(e["type"] == "extra_forbidden" and e["loc"][-1] == field for e in r.json()["detail"])
    assert "UklGR" not in r.text  # what was sent is never echoed back
    assert not any(store.jobs.iterdir())


@pytest.mark.parametrize("ctype", ["application/octet-stream", "audio/wav", "text/plain", "multipart/form-data; boundary=x",
                                   None])
def test_only_json_is_accepted(tmp_path, ctype):
    c, store, *_ = setup(tmp_path)
    headers = {**AUTH, **({"Content-Type": ctype} if ctype else {})}
    r = c.post("/v1/transcripts", content=json.dumps(body()).encode(), headers=headers)
    assert r.status_code == 415
    assert not any(store.jobs.iterdir())


def test_charset_is_fine_and_big_bodies_are_refused(tmp_path):
    c, store, *_ = setup(tmp_path)
    assert post(c, body(), **{"Content-Type": "application/json; charset=utf-8"}).status_code == 201
    huge = body(external_id="live:big", segments=[{"speaker": "me", "start": i, "end": i + 1, "text": "x" * 4000}
                                                  for i in range(1400)])
    assert post(c, huge).status_code == 413


@pytest.mark.parametrize("change", [
    {"source": "phone"}, {"started_at": "2026-11-20T15:00:00"}, {"segments": []}, {"external_id": ""},
    {"external_id": "x" * 101}, {"segments": [{"speaker": "me", "start": 0, "end": 1, "text": "x" * 4001}]},
    {"segments": [{"speaker": "m" * 41, "start": 0, "end": 1, "text": "hi"}]}, {"language": "english!"},
    {"segments": [{"speaker": "me", "start": 0, "end": 1, "text": "   "}]},
])
def test_bad_bodies_are_422(tmp_path, change):
    c, store, *_ = setup(tmp_path)
    assert post(c, body(**change)).status_code == 422
    assert not any(store.jobs.iterdir())


def test_owner_is_speaker_one_even_when_the_other_side_speaks_first(tmp_path):
    c, store, *_ = setup(tmp_path)
    segs = [{"speaker": "them", "start": 0.0, "end": 2.0, "text": "Hello?"},
            {"speaker": "guest", "start": 2.0, "end": 3.0, "text": "Hi all."},
            {"speaker": "me", "start": 3.0, "end": 5.0, "text": "Hi, can you hear me?"}]
    job = post(c, body(segments=segs)).json()["id"]
    raw = json.loads((store.dir(job) / "scribe.json").read_text())
    assert [(t.speaker, t.text) for t in build_turns(raw)] == [(2, "Hello?"), (3, "Hi all."), (1, "Hi, can you hear me?")]
    assert store.read(job)["live"]["speakers"] == {"me": 1, "them": 2, "guest": 3}


def test_owner_silent_means_no_one_is_named_the_owner(tmp_path):
    c, store, *_ = setup(tmp_path)
    job = post(c, body(segments=[{"speaker": "them", "start": 0, "end": 2, "text": "Talking alone."}])).json()["id"]
    assert speakers.load_voices(store.dir(job))["overrides"] == {}
    raw = json.loads((store.dir(job) / "scribe.json").read_text())
    assert [t.speaker for t in build_turns(raw)] == [1]


# ---------------------------------------------------------------------------------------------- the pipeline


def note_of(s, job_meta) -> tuple[Path, str]:
    note = Path(job_meta["result"]["note"])
    return note, note.read_text()


def test_given_summary_lands_in_vault_without_audio_and_without_the_summarizer(tmp_path):
    c, store, s, d, tg = setup(tmp_path)
    b = body(summary=GIVEN_SUMMARY, title="Budget call",
             participants=[{"name": "Anna Petrova", "email": "Anna@Example.com"}])
    job = post(c, b).json()["id"]
    assert run_once(store, s, d) is True
    meta = store.read(job)
    assert meta["status"] == "done", meta.get("error")
    assert d.summarize.n == 0 and d.transcribe.n == 0
    assert meta["meeting_start"] == "2026-11-20T15:00:00" and meta["tz"] == "+01:00" and meta["date_source"] == "live"
    assert meta["duration_s"] == 600

    note, text = note_of(s, meta)
    assert note.parent == s.meetings_dir / "2026-11-20" and note.name.startswith("15-00 Budget for next quarter")
    assert sorted(p.suffix for p in note.parent.iterdir()) == [".md", ".pdf"]
    assert "![[" not in text and f"PDF: [[{note.stem}.pdf]]" in text
    assert f"\nmeeting_id: {job}\n" in text and "\nsource: live\n" in text
    assert f'speaker_1: "{OWNER}"' in text and 'speaker_2: ""' in text
    assert f"**[00:00:00] {OWNER}:** Hi Anna, thanks for joining." in text
    assert "**[00:00:03] Speaker 2 (Anna?):** Hi! Let's talk about the budget." in text
    assert "- [ ] Prepare the budget table (Anna, Friday)" in text and "- Budget is due" in text
    assert json.loads((store.dir(job) / "summary.json").read_text())["key_points"] == ["Budget is due"]
    # Telegram: the PDF with the summary, never audio
    assert [x[0] for x in tg.calls] == ["pdf"]
    assert "Budget for next quarter" in tg.calls[0][2]
    assert meta["result"]["audio"] is None
    assert audio_files(s.data_dir) == [] and audio_files(s.meetings_dir) == []


def test_without_summary_the_summarizer_runs_with_the_live_context(tmp_path):
    c, store, s, d, tg = setup(tmp_path)
    job = post(c, body(participants=[{"name": "Anna Petrova", "email": "anna@example.com"}])).json()["id"]
    run_once(store, s, d)
    meta = store.read(job)
    assert meta["status"] == "done", meta.get("error")
    assert d.summarize.n == 1
    args, kwargs = d.summarize.kwargs[0]
    assert args[0].startswith(f"[00:00:00] {OWNER}: Hi Anna")
    assert "Transcribed live on the owner's Mac" in kwargs["speaker_key"]
    assert "speaker 1 is the owner" in kwargs["speaker_key"]
    assert "Anna Petrova <anna@example.com>" in kwargs["speaker_key"]
    assert kwargs["meeting_start"] == "2026-11-20 15:00"
    _, text = note_of(s, meta)
    assert "# From Claude" in text and "![[" not in text
    assert [x[0] for x in tg.calls] == ["pdf"]


def test_summarizer_down_uses_the_given_title(tmp_path):
    c, store, s, d, _ = setup(tmp_path, summarize=Counter(fail=10))
    job = post(c, body(title="Weekly sync")).json()["id"]
    run_once(store, s, d)
    meta = store.read(job)
    assert meta["status"] == "done" and meta["result"]["title"] == "Weekly sync"


def test_given_event_is_the_meetings_calendar_event(tmp_path):
    c, store, s, d, _ = setup(tmp_path)
    ev = {"title": "Budget review", "start": "2026-11-20T15:00:00+01:00", "end": "2026-11-20T16:00:00+01:00",
          "location": "Zoom", "attendees": [{"name": "Robin", "email": "robin@example.com"},
                                            {"name": "Anna Petrova", "email": "anna@example.com"}]}
    job = post(c, body(event=ev, summary=GIVEN_SUMMARY)).json()["id"]
    run_once(store, s, d)
    meta = store.read(job)
    assert meta["calendar"]["title"] == "Budget review"
    assert [(a["name"], a["email"]) for a in meta["calendar"]["attendees"]] == [("Anna Petrova", "anna@example.com")]
    _, text = note_of(s, meta)
    assert 'event: "Budget review"' in text and 'invited: ["Anna Petrova"]' in text


def test_detail_list_and_audio_routes(tmp_path):
    c, store, s, d, _ = setup(tmp_path)
    job = post(c, body(summary=GIVEN_SUMMARY)).json()["id"]
    run_once(store, s, d)
    det = c.get(f"/v1/recordings/{job}/detail", headers=AUTH)
    assert det.status_code == 200, det.text
    j = det.json()
    assert j["source"] == "live" and j["audio"] is None and j["title"] == "Budget for next quarter"
    assert [(t["speaker"], t["text"]) for t in j["turns"]] == [(1, "Hi Anna, thanks for joining."),
                                                               (2, "Hi! Let's talk about the budget."),
                                                               (1, "Sure, we need it by Friday.")]
    rows = {r["speaker"]: r for r in j["speakers"]}
    assert rows[1]["label"] == OWNER and rows[1]["owner"] is True and rows[1]["named"] is True
    assert rows[2]["owner"] is False and rows[2]["named"] is False
    assert c.get(f"/v1/recordings/{job}/audio", headers=AUTH).status_code == 404
    listed = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    assert listed[0]["id"] == job and listed[0]["source"] == "live"
    assert listed[0]["participants"] == [{"speaker": 1, "person": None, "named": True, "owner": True, "label": OWNER}]
    assert c.post(f"/v1/recordings/{job}/retranscribe", headers=AUTH).status_code == 409
    assert c.post(f"/v1/recordings/{job}/revoice", headers=AUTH).status_code == 409


def test_rerender_renames_a_note_without_audio(tmp_path):
    c, store, s, d, _ = setup(tmp_path)
    job = post(c, body(summary=GIVEN_SUMMARY)).json()["id"]
    run_once(store, s, d)
    dj = store.dir(job)
    summary = json.loads((dj / "summary.json").read_text())
    (dj / "summary.json").write_text(json.dumps({**summary, "title": "Renamed call"}))
    assert speakers.rerender(store, job, s, None, d.write_pdf, force_pdf=True)
    placed = json.loads((dj / "vault.json").read_text())
    assert Path(placed["note"]).name.startswith("15-00 Renamed call") and placed["audio"] is None
    folder = Path(placed["folder"])
    assert sorted(p.suffix for p in folder.iterdir()) == [".md", ".pdf"]
    text = Path(placed["note"]).read_text()
    assert "![[" not in text and f"[[{Path(placed['pdf']).name}]]" in text and f"meeting_id: {job}" in text


def test_no_audio_file_is_ever_created_for_a_live_job(tmp_path):
    """Guard: the whole life of a live meeting (create, process, re-render) leaves no audio file anywhere."""
    c, store, s, d, _ = setup(tmp_path)
    job = post(c, body()).json()["id"]
    assert audio_files(store.dir(job)) == []
    run_once(store, s, d)
    speakers.rerender(store, job, s, None, d.write_pdf, force_pdf=True)
    assert store.read(job)["status"] == "done"
    names = sorted(p.name for p in store.dir(job).iterdir())
    assert not [n for n in names if Path(n).suffix.lower() in AUDIO_EXT or n.startswith("audio")], names
    assert audio_files(s.data_dir) == [] and audio_files(s.meetings_dir) == []


# ---------------------------------------------------------------------------------------------- calendar/current


def upcoming_file(tmp_path: Path, events: list[dict]) -> Path:
    p = tmp_path / "bot" / "calendar-upcoming.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    base = {"account": "personal", "calendar": "Main", "all_day": False, "location": "", "attendees": [],
            "attendee_names": {}, "self_email": "robin@example.com", "self_response": "accepted", "time_zone": ""}
    p.write_text("".join(json.dumps({**base, "id": str(i), **e}) + "\n" for i, e in enumerate(events)))
    return p


def ev(title, start, minutes, **kw):
    s = datetime.fromisoformat(start)
    return {"summary": title, "start": s.isoformat(), "end": (s + timedelta(minutes=minutes)).isoformat(), **kw}


EVENTS = [
    {"summary": "Week", "start": "2026-11-19", "end": "2026-11-26", "all_day": True},
    ev("Focus time", "2026-11-20T14:00:00+01:00", 120),
    ev("Budget review", "2026-11-20T14:30:00+01:00", 60, location="Zoom",
       attendees=["anna@example.com", "robin@example.com"], attendee_names={"anna@example.com": "Anna Petrova"}),
    ev("Declined thing", "2026-11-20T15:00:00+01:00", 30, attendees=["x@example.com"], self_response="declined"),
    ev("Design sync", "2026-11-20T16:00:00+01:00", 30, attendees=["bob@example.com"]),
    ev("Late dinner", "2026-11-20T19:00:00+01:00", 60),
]


def calendar_client(tmp_path, events=EVENTS):
    s = settings(tmp_path, owner_name=OWNER)
    d = deps()
    d.upcoming = context.Upcoming(upcoming_file(tmp_path, events), None, ("robin@example.com",))
    return TestClient(create_app(s, deps=d, start_worker=False))


def current(c, at: str) -> dict:
    r = c.get("/v1/calendar/current", params={"at": at}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def test_calendar_current_in_progress_prefers_events_with_people(tmp_path):
    c = calendar_client(tmp_path)
    got = current(c, "2026-11-20T14:40:00+01:00")
    assert got["event"] == {"title": "Budget review", "start": "2026-11-20T14:30:00+01:00",
                            "end": "2026-11-20T15:30:00+01:00", "location": "Zoom",
                            "attendees": [{"name": "Anna Petrova", "email": "anna@example.com"}]}
    assert [e["title"] for e in got["upcoming"]] == ["Design sync"]  # declined, all-day and > 2 h left out
    # the same moment in UTC, with an unencoded "+"
    r = c.get("/v1/calendar/current?at=2026-11-20T13:40:00+00:00", headers=AUTH)
    assert r.json()["event"]["title"] == "Budget review"


def test_calendar_current_people_beat_a_later_solo_block(tmp_path):
    c = calendar_client(tmp_path, [ev("Call with Anna", "2026-11-20T14:30:00+01:00", 60, attendees=["anna@example.com"]),
                                   ev("Hold: lunch", "2026-11-20T14:35:00+01:00", 60, attendees=["robin@example.com"])])
    assert current(c, "2026-11-20T14:40:00+01:00")["event"]["title"] == "Call with Anna"


def test_calendar_current_starting_soon(tmp_path):
    c = calendar_client(tmp_path)
    got = current(c, "2026-11-20T15:52:00+01:00")  # Budget review is over; Design sync starts in 8 minutes
    assert got["event"]["title"] == "Design sync"
    assert got["event"]["attendees"] == [{"name": "Bob", "email": "bob@example.com"}]
    assert got["upcoming"] == []
    # 20 minutes before: nothing yet, but it is upcoming (Focus time, solo, is the current one)
    got = current(c, "2026-11-20T15:40:00+01:00")
    assert got["event"]["title"] == "Focus time" and [e["title"] for e in got["upcoming"]] == ["Design sync"]


def test_calendar_current_none(tmp_path):
    c = calendar_client(tmp_path)
    got = current(c, "2026-11-20T16:45:00+01:00")
    assert got == {"event": None, "upcoming": []}
    got = current(c, "2026-11-20T17:30:00+01:00")
    assert got["event"] is None and [e["title"] for e in got["upcoming"]] == ["Late dinner"]
    assert c.get("/v1/calendar/current", params={"at": "2026-11-20T17:30:00"}, headers=AUTH).status_code == 400
    assert c.get("/v1/calendar/current", params={"at": "soon"}, headers=AUTH).status_code == 400


def test_calendar_current_without_an_export(tmp_path):
    s = settings(tmp_path)
    c = TestClient(create_app(s, deps=deps(), start_worker=False))
    assert c.get("/v1/calendar/current", headers=AUTH).json() == {"event": None, "upcoming": []}
    d = deps()
    d.upcoming = context.Upcoming(tmp_path / "missing.jsonl")
    c = TestClient(create_app(settings(tmp_path / "2"), deps=d, start_worker=False))
    assert c.get("/v1/calendar/current", headers=AUTH).json() == {"event": None, "upcoming": []}


def test_calendar_current_counts_an_event_in_two_calendars_once(tmp_path):
    e = ev("Budget review", "2026-11-20T14:30:00+01:00", 60, attendees=["anna@example.com"])
    c = calendar_client(tmp_path, [e, {**e, "calendar": "Work"}, ev("Next", "2026-11-20T15:30:00+01:00", 30)])
    got = current(c, "2026-11-20T14:40:00+01:00")
    assert got["event"]["title"] == "Budget review" and [x["title"] for x in got["upcoming"]] == ["Next"]


def test_upcoming_reads_the_exports_own_format(tmp_path):
    """The record shape written by scripts/calendar-export.py (upcoming_record)."""
    rec = {"account": "work", "calendar": "Work", "id": "abc", "summary": "Standup",
           "start": "2026-11-20T10:00:00+01:00", "end": "2026-11-20T10:15:00+01:00", "all_day": False,
           "location": "", "attendees": ["a@example.com", "robin@example.com"],
           "attendee_names": {"a@example.com": "Alice A"}, "self_email": "robin@example.com",
           "organizer": "a@example.com", "organizer_name": "Alice A", "description": "",
           "self_response": "needsAction", "time_zone": "Europe/Berlin"}
    p = tmp_path / "u.jsonl"
    p.write_text(json.dumps(rec) + "\n")
    got = context.Upcoming(p).current(datetime(2026, 11, 20, 9, 5, tzinfo=timezone.utc))
    assert got["event"]["title"] == "Standup" and got["event"]["attendees"] == [{"name": "Alice A",
                                                                                 "email": "a@example.com"}]
