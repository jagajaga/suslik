# SPDX-License-Identifier: AGPL-3.0-only
"""A Live session (Mac, words only) and a recording of the same call (Fireflies, phone) are one meeting: the
recording wins, the Live notes are kept and merged into it, whichever arrived first."""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app import merge
from app.main import create_app
from app.pipeline import run_once

from helpers import TOKEN, deps, settings
from test_fireflies import HOUR, NOW, meeting, phone_job, setup, state
from test_live import GIVEN_SUMMARY, body, post
from test_pipeline import enqueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def live_job(store, start_epoch, duration_s, status="done"):
    """A Live job as live.create_job leaves it (recorded_at = started_at), already processed."""
    job_id = f"20261021-000000-{int(start_epoch) % 10**8:08d}"
    store.dir(job_id).mkdir(parents=True)
    store.write({"id": job_id, "sha256": "x" * 64, "filename": "Live transcript", "size": 0, "audio_ext": "",
                 "recorded_at": datetime.fromtimestamp(start_epoch, tz=timezone.utc).isoformat(),
                 "received_at": start_epoch, "status": status, "source": "live", "duration_s": duration_s,
                 "live": {"external_id": "live:x"}})
    return job_id


def test_live_first_then_fireflies_is_imported_and_merged(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("FF", s, minutes=60)], fireflies_since="2026-10-01")
    lv = live_job(store, s + 10 * 60, 64)  # one minute of Live inside the hour-long call
    (ff,) = imp.poll()["imported"]
    assert fake.downloads == ["FF"] and state(imp)["skipped"] == {}
    store.update(ff, meeting_utc=datetime.fromtimestamp(s, tz=timezone.utc).isoformat(), duration_s=3600)
    assert merge.link_new(store, ff) == [lv]
    assert store.read(ff)["merged_live"] == [lv] and store.read(lv)["merged_into"] == ff
    assert merge.hidden(store, store.read(lv)) and not merge.hidden(store, store.read(ff))
    assert merge.link_new(store, ff) == [] and merge.link_new(store, lv) == []  # idempotent


def test_fireflies_first_then_live_merges_in(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, _, _ = setup(tmp_path, [meeting("FF", s, minutes=60)], fireflies_since="2026-10-01")
    (ff,) = imp.poll()["imported"]
    lv = live_job(store, s + 5 * 60, 50 * 60)
    assert merge.link_new(store, lv) == [ff]  # the recording is the meeting, not the Live session
    assert store.read(ff)["merged_live"] == [lv] and store.read(lv)["merged_into"] == ff
    assert merge.hidden(store, store.read(lv))
    store.update(ff, status="failed")  # a recording that never finishes does not hide the Live notes
    assert not merge.hidden(store, store.read(lv))


def test_two_fireflies_of_one_call_stay_one(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("A", s, minutes=60), meeting("B", s + 60, minutes=58)],
                                fireflies_since="2026-10-01")
    out = imp.poll()
    assert len(out["imported"]) == 1 and out["skipped"] == 1 and len(fake.downloads) == 1
    (info,) = state(imp)["skipped"].values()
    assert info["reason"] == "overlap" and info["job"] == out["imported"][0]


def test_a_phone_recording_still_makes_fireflies_skip_even_with_live(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("FF", s, minutes=60)], fireflies_since="2026-10-01")
    live_job(store, s, 3600)
    phone = phone_job(store, s, 3600)
    assert imp.poll()["imported"] == [] and fake.downloads == []
    assert state(imp)["skipped"]["FF"]["job"] == phone["id"]


def test_meeting_skipped_for_a_live_session_is_imported_again(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, clock = setup(tmp_path, [meeting("FF", s, minutes=60)], fireflies_since="2026-10-01")
    lv = live_job(store, s + 600, 64)
    st = imp.load()
    st["skipped"]["FF"] = {"reason": "overlap", "job": lv, "title": "Weekly sync", "at": NOW}  # the old rule
    st["skipped"]["SHORT"] = {"reason": "short", "minutes": 1, "title": "x", "at": NOW}
    st["settled"] = {"since": "2026-10-01T00:00:00+00:00", "before": datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()}
    imp.save(st)
    (ff,) = imp.poll()["imported"]
    assert fake.downloads == ["FF"] and set(state(imp)["skipped"]) == {"SHORT"}
    assert state(imp)["imported"]["FF"] == ff


def test_import_one_by_id_heals_a_live_skip(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("FF", s, minutes=60)], fireflies_since="2026-10-01")
    lv = live_job(store, s + 600, 64)
    st = imp.load()
    st["skipped"]["FF"] = {"reason": "overlap", "job": lv, "title": "Weekly sync", "at": NOW}
    imp.save(st)
    out = imp.import_one("FF")
    assert out["created"] is True and fake.downloads == ["FF"] and state(imp)["skipped"] == {}


def test_api_shows_one_meeting_with_the_live_notes(tmp_path):
    s = settings(tmp_path, owner_name="Robin")
    d = deps()
    app = create_app(s, deps=d, start_worker=False)
    c, store = TestClient(app), app.state.store
    rec = enqueue(store, tmp_path)
    run_once(store, s, d)
    meta = store.read(rec)
    assert meta["status"] == "done", meta.get("error")
    started = datetime.fromisoformat(meta["meeting_utc"]).isoformat()
    lv = post(c, body(started_at=started, duration_s=meta["duration_s"], summary=GIVEN_SUMMARY)).json()["id"]
    run_once(store, s, d)  # the Live session arrives after the recording and merges into it
    assert store.read(lv)["status"] == "done" and store.read(lv)["merged_into"] == rec

    listed = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    assert [r["id"] for r in listed] == [rec]
    assert listed[0]["merged_live"] == [lv] and listed[0]["notice"] == "Merged with your Live notes"
    det = c.get(f"/v1/recordings/{rec}/detail", headers=AUTH).json()
    (notes,) = det["live_notes"]
    assert notes["id"] == lv and notes["summary"]["decisions"] == GIVEN_SUMMARY["decisions"]
    assert c.get(f"/v1/recordings/{lv}/detail", headers=AUTH).status_code == 200  # still opens on its own
    assert c.get(f"/v1/recordings/{lv}", headers=AUTH).json()["merged_into"] == rec


def test_skipped_fireflies_meetings_are_listed_with_the_reason(tmp_path):
    s = settings(tmp_path)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    (s.data_dir / "fireflies.json").write_text(json.dumps({"skipped": {
        "A": {"reason": "short", "minutes": 1, "title": "Junk", "at": 1},
        "B": {"reason": "overlap", "job": "j1", "title": "Call", "at": 2}}}))
    c = TestClient(create_app(s, deps=deps(), start_worker=False))
    rows = c.get("/v1/fireflies/skipped", headers=AUTH).json()["skipped"]
    assert [(r["id"], r["reason"], r["job"]) for r in rows] == [("B", "overlap", "j1"), ("A", "short", None)]
    assert c.get("/v1/fireflies/skipped").status_code == 401
