# SPDX-License-Identifier: AGPL-3.0-only
"""Every meeting's start is one instant: the list says it with its offset, and an imported (Fireflies) meeting is
dated in the zone the owner was in, not in MEETING_TZ."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import pipeline
from app.jobs import JobStore
from app.main import create_app, public_job, start_with_offset
from app.pipeline import fireflies_zone, housekeeping, owner_offset_near, run_once, when_and_where

from helpers import TOKEN, deps, settings
from test_meetingdate import timeline

AUTH = {"Authorization": f"Bearer {TOKEN}"}
FF_START = "2026-11-17T20:05:00+00:00"  # an imported call: 12:05 in California, 15:05 in New York


def utc(iso):
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


# ------------------------------------------------------------------------------------------------ the list's time


def test_start_carries_the_offset_of_its_zone():
    assert start_with_offset({"meeting_start": "2026-11-17T21:05:00", "meeting_utc": FF_START}) == "2026-11-17T21:05:00+01:00"
    assert start_with_offset({"meeting_start": "2026-11-17T13:01:55",
                              "meeting_utc": "2026-11-17T21:01:55+00:00"}) == "2026-11-17T13:01:55-08:00"
    assert start_with_offset({"meeting_start": "2026-11-17T02:35:00",
                              "meeting_utc": "2026-11-16T21:05:00+00:00"}) == "2026-11-17T02:35:00+05:30"
    assert start_with_offset({"meeting_start": "2026-11-17T20:05:00", "meeting_utc": FF_START}) == "2026-11-17T20:05:00+00:00"


def test_start_offset_ignores_the_seconds_an_embedded_date_drops():
    # meeting_start is cut to the second, meeting_utc keeps the recorder's fraction: still exactly +03:00
    meta = {"meeting_start": "2026-11-16T09:53:12", "meeting_utc": "2026-11-16T06:53:12.734000+00:00"}
    assert start_with_offset(meta) == "2026-11-16T09:53:12+03:00"
    meta = {"meeting_start": "2026-11-16T09:53:12.500000", "meeting_utc": "2026-11-16T06:53:12+00:00"}
    assert start_with_offset(meta) == "2026-11-16T09:53:12+03:00"


def test_start_without_a_known_instant_stays_as_it_was():
    assert start_with_offset({}) is None
    assert start_with_offset({"meeting_start": None, "meeting_utc": FF_START}) is None
    assert start_with_offset({"meeting_start": "2026-11-17T21:05:00"}) == "2026-11-17T21:05:00"
    assert start_with_offset({"meeting_start": "2026-11-17T21:05:00", "meeting_utc": "junk"}) == "2026-11-17T21:05:00"
    assert start_with_offset({"meeting_start": "2026-11-17T21:05:00",
                              "meeting_utc": "2026-11-17T20:05:00"}) == "2026-11-17T21:05:00"  # naive: no instant
    assert start_with_offset({"meeting_start": "2026-11-17T21:05:00+01:00", "meeting_utc": FF_START}) == \
        "2026-11-17T21:05:00+01:00"
    # a day apart is not an offset (a re-dated start with a stale meeting_utc): not made up
    assert start_with_offset({"meeting_start": "2026-11-18T21:05:00", "meeting_utc": FF_START}) == "2026-11-18T21:05:00"
    assert start_with_offset({"meeting_start": "2026-11-18T11:05:00", "meeting_utc": FF_START}) == "2026-11-18T11:05:00"
    assert start_with_offset({"meeting_start": "2026-11-18T10:05:00", "meeting_utc": "2026-11-17T20:05:00+00:00"}) == \
        "2026-11-18T10:05:00+14:00"


def test_list_rows_are_instants_newest_first(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    rows = [("ff", "2026-11-17T21:05:00", FF_START), ("phone", "2026-11-17T13:01:55", "2026-11-17T21:01:55+00:00"),
            ("hf", "2026-11-17T20:00:00", "2026-11-17T19:00:00+00:00")]
    for i, (name, start, at) in enumerate(rows):
        staged = tmp_path / f"{name}.part"
        staged.write_bytes(name.encode() * 100)
        meta, _ = store.create(sha256=hashlib.sha256(name.encode()).hexdigest(), staged_audio=staged,
                               filename=f"{name}.m4a", size=300, recorded_at=at)
        store.update(meta["id"], status="done", meeting_start=start, meeting_utc=at, duration_s=60.0 * (i + 1))
    app = create_app(s, deps(), start_worker=False)
    with TestClient(app) as c:
        got = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    instants = [utc(r["meeting_start"]) for r in got]
    assert [r["filename"] for r in got] == ["phone.m4a", "ff.m4a", "hf.m4a"]
    assert instants == sorted(instants, reverse=True)
    assert instants[1] == utc(FF_START)  # not 21:05 wherever the app is
    assert all(r["received_at"] for r in got)
    assert public_job({"id": "x"})["meeting_start"] is None


# ------------------------------------------------------------------------------------------- an import's zone


def phone(store, tmp_path, name, recorded_at, source=None):
    staged = tmp_path / f"{name}.part"
    staged.write_bytes(name.encode() * 400)
    meta, _ = store.create(sha256=hashlib.sha256(name.encode()).hexdigest(), staged_audio=staged,
                           filename=f"{name}.m4a", size=400 * len(name), recorded_at=recorded_at,
                           extra={"source": source} if source else None)
    return meta["id"]


def test_owner_offset_comes_from_his_own_recordings_nearest_in_a_day(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)
    at = utc(FF_START)
    assert owner_offset_near(None, at) is None
    assert owner_offset_near(store, at) is None
    phone(store, tmp_path, "far", "2026-11-16T10:00:00+03:00")  # 37 h before: too far
    phone(store, tmp_path, "naive", "2026-11-17T20:00:00")  # no offset: says nothing
    phone(store, tmp_path, "imported", "2026-11-17T20:30:00+00:00", source="fireflies")  # Fireflies: UTC, not him
    assert owner_offset_near(store, at) is None
    phone(store, tmp_path, "edge", "2026-11-18T20:05:00+04:00")  # 20 h after: inside the day
    assert owner_offset_near(store, at).utcoffset(None).total_seconds() == 4 * 3600
    phone(store, tmp_path, "harbor", "2026-11-17T13:57:23-08:00")  # 1 h 52 min after
    phone(store, tmp_path, "live", "2026-11-17T08:00:00-07:00", source="live")  # 5 h before
    assert owner_offset_near(store, at).utcoffset(None).total_seconds() == -8 * 3600
    phone(store, tmp_path, "lera", "2026-11-17T19:20:00Z")  # 45 min before, a phone in UTC
    assert owner_offset_near(store, at).utcoffset(None).total_seconds() == 0


def test_fireflies_zone_order_timeline_then_owner_then_default(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)
    at = utc(FF_START)
    zone, name = fireflies_zone(at, None, store, "America/New_York")
    assert name == "America/New_York" and at.astimezone(zone).hour == 15
    phone(store, tmp_path, "harbor", "2026-11-17T13:57:23-08:00")
    zone, name = fireflies_zone(at, None, store, "America/New_York")
    assert name == "UTC-08:00" and at.astimezone(zone).hour == 12
    zone, name = fireflies_zone(at, "Asia/Tokyo", store, "America/New_York")
    assert name == "Asia/Tokyo" and at.astimezone(zone).hour == 5
    # the owner's offset is MEETING_TZ's offset then: the zone keeps its name (and its DST rules)
    zone, name = fireflies_zone(at, None, store, "America/Los_Angeles")
    assert name == "America/Los_Angeles" and at.astimezone(zone).hour == 12
    zone, name = fireflies_zone(at, None, store, "No/Such_Zone")
    assert name == "UTC-08:00"


def test_imported_meeting_is_dated_where_the_owner_was(tmp_path):
    s = settings(tmp_path, meeting_tz="America/New_York")
    store = JobStore(s.data_dir)
    phone(store, tmp_path, "harbor", "2026-11-17T13:57:23-08:00")
    meta = {"source": "fireflies", "recorded_at": FF_START, "filename": "fireflies-review.mp3"}
    when, _, _ = when_and_where(meta, s, deps(), None, 2421.0, store)
    assert when.source == "fireflies" and when.utc == utc(FF_START)
    assert when.local == datetime(2026, 11, 17, 12, 5) and when.tz == "UTC-08:00"
    when, _, _ = when_and_where(meta, s, deps(), None, 2421.0)  # no store: MEETING_TZ as before
    assert when.local == datetime(2026, 11, 17, 15, 5) and when.tz == "America/New_York"


# -------------------------------------------------------------------------------------------------- backfill


def ff_job(store, tmp_path, fid, start, location=""):
    staged = tmp_path / f"{fid}.part"
    staged.write_bytes(fid.encode() * 2000)
    extra = {"source": "fireflies", "fireflies": {"id": fid, "title": "Quarterly Review", "organizer_email": "o@example.com",
                                                  "participants": [], "speakers": [], "start": start, "duration_s": 2460.0}}
    meta, _ = store.create(sha256=hashlib.sha256(fid.encode()).hexdigest(), staged_audio=staged,
                           filename=f"fireflies-{fid.lower()}.mp3", size=2000 * len(fid), recorded_at=start, extra=extra)
    return meta["id"]


def note(store, job):
    return Path(json.loads((store.dir(job) / "vault.json").read_text())["note"])


def test_imports_dated_in_meeting_tz_are_redated_once(tmp_path, monkeypatch):
    s = settings(tmp_path, meeting_tz="America/New_York")
    store = JobStore(s.data_dir)
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: None)
    monkeypatch.setattr(pipeline, "probe_duration", lambda audio: 2421.456)
    (s.data_dir / pipeline.REDATE_MARK).write_text("[]")  # the old one-time re-dating ran long ago
    # imported while nothing of his own was near: dated in MEETING_TZ, as the server did until now
    ff = ff_job(store, tmp_path, "REVIEW", FF_START)
    lone = ff_job(store, tmp_path, "LONE", "2026-10-26T13:30:00+00:00")
    d = deps()
    run_once(store, s, d)
    run_once(store, s, d)
    assert store.read(ff)["meeting_start"] == "2026-11-17T15:05:00" and note(store, ff).name.startswith("15-05 ")
    old_lone = store.read(lone)
    # then his phone recording of the same evening arrives (dated by its file name, so it is not re-dated)
    ph = phone(store, tmp_path, "Call 2026-11-17_13-01-55", "2026-11-17T13:57:23-08:00")
    run_once(store, s, d)
    store.update(ph, meeting_start="2026-11-17T13:02:00")  # set by hand: only imports are re-dated
    phone_before = store.read(ph)
    old_note = note(store, ff)

    housekeeping(store, s, d, {}, 0)

    meta = store.read(ff)
    assert meta["meeting_start"] == "2026-11-17T12:05:00" and meta["tz"] == "UTC-08:00"
    assert meta["meeting_utc"] == FF_START and meta["date_source"] == "fireflies"
    assert meta["duration_s"] == 2421.456
    assert public_job(meta)["meeting_start"] == "2026-11-17T12:05:00-08:00"
    new = note(store, ff)
    assert new.name.startswith("12-05 ") and not old_note.exists()
    assert 'time: "12:05"' in new.read_text()
    # nothing of his near the lone one: it keeps MEETING_TZ; the phone recording is not touched
    assert {k: store.read(lone)[k] for k in ("meeting_start", "tz")} == {k: old_lone[k] for k in ("meeting_start", "tz")}
    assert store.read(ph) == phone_before
    moved = json.loads((s.data_dir / pipeline.FIREFLIES_REDATE_MARK).read_text())
    assert moved == [[ff, "2026-11-17T15:05:00", "2026-11-17T12:05:00"]]
    # once only
    store.update(ff, meeting_start="2001-01-01T00:00:00")
    housekeeping(store, s, d, {}, 0)
    assert store.read(ff)["meeting_start"] == "2001-01-01T00:00:00"


def test_redating_keeps_a_place_that_came_from_the_calendar(tmp_path, monkeypatch):
    s = settings(tmp_path, meeting_tz="America/New_York")
    store = JobStore(s.data_dir)
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: None)
    ff = ff_job(store, tmp_path, "ROOM", FF_START)
    d = deps()
    run_once(store, s, d)
    event = {"title": "Review", "start": "2026-11-17T20:00:00+00:00", "end": "2026-11-17T20:30:00+00:00",
             "location": "Ragnarok HQ", "attendees": []}
    store.update(ff, calendar=event, place=pipeline.event_place(event))
    phone(store, tmp_path, "evening", "2026-11-17T13:57:23-08:00")
    (tmp_path / "tl").mkdir()
    d.timeline = timeline(tmp_path / "tl")  # knows nothing of that day
    d.geocoder = None
    pipeline.redate_meetings(store, s, d, only=pipeline.is_fireflies)
    assert store.read(ff)["place"]["label"] == "Ragnarok HQ"
    assert store.read(ff)["meeting_start"] == "2026-11-17T12:05:00"


def test_new_import_next_to_his_recording_is_dated_in_his_zone(tmp_path, monkeypatch):
    s = settings(tmp_path, meeting_tz="America/New_York")
    store = JobStore(s.data_dir)
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: None)
    phone(store, tmp_path, "Call 2026-11-17_13-01-55", "2026-11-17T13:57:23-08:00")
    ff = ff_job(store, tmp_path, "HF", "2026-11-17T19:00:00+00:00")
    d = deps()
    run_once(store, s, d)
    run_once(store, s, d)
    meta = store.read(ff)
    assert meta["status"] == "done" and meta["meeting_start"] == "2026-11-17T11:00:00" and meta["tz"] == "UTC-08:00"
    assert note(store, ff).name.startswith("11-00 ")


def test_meeting_tz_is_the_configured_zone_else_the_containers_else_utc(monkeypatch):
    from app.config import load_settings
    monkeypatch.setenv("UPLOAD_TOKEN", TOKEN)
    for name in ("MEETING_TZ", "OWNER_TZ", "TZ"):
        monkeypatch.delenv(name, raising=False)
    assert load_settings().meeting_tz == "UTC"
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert load_settings().meeting_tz == "Asia/Tokyo"
    monkeypatch.setenv("OWNER_TZ", "America/Chicago")
    assert load_settings().meeting_tz == "America/Chicago"
    monkeypatch.setenv("MEETING_TZ", "America/New_York")
    assert load_settings().meeting_tz == "America/New_York"



# ------------------------------------------------------------------------- a voice's last meeting and its dates


def two_zones(tmp_path):
    """Petr's two meetings: at 21:00 in Berlin, and half an hour later at 15:30 in New York (whose wall-clock text
    sorts first)."""
    from test_asking import meetings
    s, store, bank, jobs = meetings(tmp_path)
    store.update(jobs[0], meeting_start="2026-10-10T21:00:00", meeting_utc="2026-10-10T19:00:00+00:00")
    store.update(jobs[1], meeting_start="2026-10-10T15:30:00", meeting_utc="2026-10-10T19:30:00+00:00")
    return s, store, bank, jobs


def test_last_seen_is_the_newest_meeting_with_its_offset(tmp_path):
    from app import speakers
    from test_voice_tasks import client
    s, store, bank, jobs = two_zones(tmp_path)
    petr = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    with client(s, bank) as c:
        got = next(v for v in c.get("/v1/voices", headers=AUTH).json()["voices"] if v["id"] == petr)
        assert got["meetings"] == 2
        assert got["last_seen"] == "2026-10-10T15:30:00-04:00"  # the later instant, said as he lived it
        assert c.get(f"/v1/voices/{petr}", headers=AUTH).json()["last_seen"] == "2026-10-10T15:30:00-04:00"


def test_a_voices_meetings_in_a_naming_task_carry_their_offset(tmp_path):
    from app import speakers
    from test_voice_tasks import client, wait
    from test_voices import OWNER, SASHA, run_meeting, scribe_for
    s, store, bank, jobs = two_zones(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261020_100000.m4a")
    petr = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    sasha = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    real = bank.similarity
    bank.similarity = lambda a, b: 0.55 if {a, b} == {petr, sasha} else min(real(a, b), 0.3)
    with client(s, bank) as c:
        t = wait(c, c.post(f"/v1/voices/{sasha}/name?async=true", json={"name": "Sasha"}, headers=AUTH).json()["id"])
    assert t["status"] == "done", t
    match = next(m for m in t["matches"] if m["id"] == petr)
    assert [(r["id"], r["date"]) for r in match["recordings"]] == [(jobs[1], "2026-10-10T15:30:00-04:00"),
                                                                 (jobs[0], "2026-10-10T21:00:00+02:00")]
