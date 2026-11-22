# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
from pathlib import Path

from app import pipeline
from app.jobs import JobStore
from app.pipeline import housekeeping, run_once

from helpers import Counter, FakeTelegram, deps, settings
from test_meetingdate import timeline


def make_job(store, tmp_path, name, recorded_at, data):
    staged = tmp_path / "s.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged, filename=name,
                           size=len(data), recorded_at=recorded_at)
    return meta["id"]


def note(store, job):
    return Path(json.loads((store.dir(job) / "vault.json").read_text())["note"])


def test_copy_dated_recording_is_redated_and_moved(tmp_path, monkeypatch):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    # processed before the fix: dated by the phone's copy date
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: None)
    job = make_job(store, tmp_path, "Voice 003.m4a", "2021-04-14T05:27:00-07:00", b"\x31" * 4096)
    run_once(store, s, deps())
    old = note(store, job)
    assert old.parent.name == "2021-04-14"

    # the audio actually says it ended 2019-04-11 12:27:49Z; Timeline puts the owner in Athens
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: "2019-04-11T12:27:49.000000Z")
    monkeypatch.setattr(pipeline, "probe_duration", lambda audio: 3508.0)
    store.update(job, duration_s=3508.0)
    d = deps()
    (tmp_path / "tl").mkdir(exist_ok=True)
    d.timeline = timeline(tmp_path / "tl")
    d.geocoder = None
    housekeeping(store, s, d, {}, 0)

    meta = store.read(job)
    assert meta["meeting_start"] == "2019-04-11T14:29:21" and meta["date_source"] == "embedded"
    assert meta["tz"] == "Europe/Athens" and meta["place"]["name"] == "Central Station"
    new = note(store, job)
    assert new.parent.name == "2019-04-11" and new.name.startswith("14-29 ")
    text = new.read_text()
    assert "date: 2019-04-11" in text and 'time: "14:29"' in text and 'place: "Central Station"' in text
    assert f"![[{new.stem}.m4a]]" in text and (new.parent / f"{new.stem}.pdf").exists()
    assert not old.parent.exists()  # empty 2021-04-14 folder removed
    assert json.loads((s.data_dir / pipeline.REDATE_MARK).read_text())[0][2] == "2019-04-11T14:29:21"
    # runs once
    store.update(job, meeting_start="2001-01-01T00:00:00")
    housekeeping(store, s, d, {}, 0)
    assert store.read(job)["meeting_start"] == "2001-01-01T00:00:00"


def test_new_meeting_gets_place_and_embedded_date(tmp_path, monkeypatch):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: "2019-04-11T12:27:49Z")
    monkeypatch.setattr(pipeline, "probe_duration", lambda audio: 3508.0)
    (tmp_path / "tl").mkdir()
    d = deps(telegram=FakeTelegram())
    d.timeline = timeline(tmp_path / "tl")
    d.geocoder = None
    job = make_job(store, tmp_path, "Voice 003.m4a", "2021-04-14T05:27:00-07:00", b"\x32" * 4096)
    run_once(store, s, d)
    text = note(store, job).read_text()
    assert note(store, job).parent.name == "2019-04-11" and 'place: "Central Station"' in text
    assert "📍 Central Station" in d.telegram.calls[1][2]


def test_same_time_of_day_on_another_date_still_moves_folder(tmp_path, monkeypatch):
    from app import speakers
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    monkeypatch.setattr(pipeline, "probe_creation_time", lambda audio: None)
    job = make_job(store, tmp_path, "Voice_200322_052700.m4a", None, b"\x33" * 4096)
    run_once(store, s, deps())
    before = note(store, job)
    store.update(job, meeting_start="2019-04-11T05:27:00")  # only the date is different
    assert speakers.rerender(store, job, s, None, lambda m, dest: Path(dest).write_bytes(b"%PDF"), force_pdf=True)
    after = note(store, job)
    assert after.parent.name == "2019-04-11" and after.name == before.name
    assert "date: 2019-04-11" in after.read_text()
