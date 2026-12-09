# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.main import create_app

from helpers import TOKEN, settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def client(tmp_path):
    s = settings(tmp_path)
    return TestClient(create_app(s, start_worker=False)), s


def upload(c, data, name="Voice_261005_152926.m4a", **headers):
    h = {**AUTH, "X-Filename": quote(name), **headers}
    return c.post("/v1/recordings", content=data, headers=h)


def test_healthz_is_open_everything_else_needs_token(tmp_path):
    c, _ = client(tmp_path)
    assert c.get("/healthz").json() == {"ok": True}
    assert c.post("/v1/recordings", content=b"x" * 2048, headers={"X-Filename": "a.m4a"}).status_code == 401
    bad = {"Authorization": "Bearer nope", "X-Filename": "a.m4a"}
    assert c.post("/v1/recordings", content=b"x" * 2048, headers=bad).status_code == 401
    assert c.get("/app/version.json").status_code == 401


def test_upload_creates_job_and_dedupes(tmp_path):
    c, s = client(tmp_path)
    data = b"\x07" * 5000
    sha = hashlib.sha256(data).hexdigest()
    r = upload(c, data, name="Встреча 2026-10-05 15.29.m4a", **{"X-Recorded-At": "2026-10-05T15:29:00+02:00"})
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["duplicate"] is False and job["status"] == "queued"
    meta = json.loads((s.data_dir / "jobs" / job["id"] / "meta.json").read_text())
    assert meta["filename"] == "Встреча 2026-10-05 15.29.m4a" and meta["sha256"] == sha
    assert (s.data_dir / "jobs" / job["id"] / "audio.m4a").read_bytes() == data

    # pre-check by checksum, then a re-upload is short-circuited without a body
    assert c.get(f"/v1/recordings/sha/{sha}", headers=AUTH).json()["id"] == job["id"]
    again = upload(c, b"", **{"X-Content-SHA256": sha})
    assert again.status_code == 200 and again.json()["duplicate"] is True and again.json()["id"] == job["id"]
    # same bytes without a claimed checksum are still recognized
    third = upload(c, data)
    assert third.status_code == 200 and third.json()["id"] == job["id"]
    assert len(list((s.data_dir / "jobs").iterdir())) == 1
    assert not list((s.data_dir / "incoming").iterdir())
    assert c.get(f"/v1/recordings/{job['id']}", headers=AUTH).json()["status"] == "queued"


def test_rejects_bad_uploads(tmp_path):
    c, s = client(tmp_path)
    assert upload(c, b"x" * 2048, name="notes.txt").status_code == 415
    assert upload(c, b"x" * 10).status_code == 400
    wrong = upload(c, b"x" * 2048, **{"X-Content-SHA256": "0" * 64})
    assert wrong.status_code == 400 and "checksum" in wrong.text
    assert upload(c, b"x" * 2048, **{"X-Content-SHA256": "zz"}).status_code == 400
    assert c.get("/v1/recordings/sha/" + "1" * 64, headers=AUTH).status_code == 404
    assert c.get("/v1/recordings/../../etc", headers=AUTH).status_code == 404
    assert not list((s.data_dir / "incoming").iterdir())
    assert not list((s.data_dir / "jobs").iterdir())


def test_path_in_filename_is_stripped(tmp_path):
    c, s = client(tmp_path)
    r = upload(c, b"\x09" * 2048, name="../../etc/evil.m4a")
    assert r.status_code == 202
    assert json.loads((s.data_dir / "jobs" / r.json()["id"] / "meta.json").read_text())["filename"] == "evil.m4a"


def test_app_update_endpoints(tmp_path):
    c, s = client(tmp_path)
    assert c.get("/app/version.json", headers=AUTH).status_code == 404
    s.app_dir.mkdir(parents=True)
    (s.app_dir / "version.json").write_text('{"versionCode": 7}')
    (s.app_dir / "meeting-sync.apk").write_bytes(b"PK apk")
    assert c.get("/app/version.json", headers=AUTH).json() == {"versionCode": 7}
    assert c.get("/app/latest.apk", headers=AUTH).content == b"PK apk"


def test_recent_lists_newest_first_with_titles(tmp_path):
    c, s = client(tmp_path)
    first = upload(c, b"\x11" * 2048, name="a.m4a").json()["id"]
    second = upload(c, b"\x12" * 2048, name="b.m4a").json()["id"]
    c.app.state.store.update(first, status="done", result={"title": "Budget"}, received_at=1.0)
    c.app.state.store.update(second, received_at=2.0)
    rows = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    assert [r["id"] for r in rows] == [second, first]
    assert rows[1]["title"] == "Budget" and rows[1]["status"] == "done"
    assert c.get("/v1/recordings?limit=1", headers=AUTH).json()["recordings"][0]["id"] == second
    assert c.get("/v1/recordings").status_code == 401


def test_recent_orders_by_when_recorded_not_when_uploaded(tmp_path):
    c, s = client(tmp_path)
    late, early, pending = (upload(c, bytes([n]) * 2048, name=f"{n}.m4a").json()["id"] for n in (0x21, 0x22, 0x23))
    st = c.app.state.store
    # The 19:05 recording reached the server last, after the 23:31 one: it still belongs below it.
    st.update(late, status="done", meeting_utc="2026-10-19T06:31:00+00:00", received_at=10.0)
    st.update(early, status="done", meeting_utc="2026-10-19T02:05:00+00:00", received_at=30.0)
    # Not dated by the pipeline yet: the phone's offset-aware recorded_at decides.
    st.update(pending, recorded_at="2026-10-18T21:28:00-07:00", received_at=20.0)
    rows = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    assert [r["id"] for r in rows] == [late, pending, early]


def test_request_urls_with_bot_token_are_not_logged():
    import logging
    from app.main import configure_logging

    configure_logging()
    for name in ("httpx", "httpcore", "weasyprint"):
        assert logging.getLogger(name).level >= logging.WARNING, name


def test_transcription_says_when_recordings_wait_for_credits(tmp_path):
    from app.jobs import JobStore
    from app.pipeline import OUT_OF_CREDITS
    c, s = client(tmp_path)
    assert c.get("/v1/transcription").status_code == 401
    assert c.get("/v1/transcription", headers=AUTH).json() == {"outOfCredits": False, "waiting": 0, "reason": None}
    ids = [upload(c, bytes([i]) * 3000, name=f"Call {i}.m4a").json()["id"] for i in range(3)]
    store = JobStore(s.data_dir)
    store.update(ids[0], status="retry", stage="transcribing", reason=OUT_OF_CREDITS)
    store.update(ids[1], status="retry", stage="transcribing", reason=OUT_OF_CREDITS)
    store.update(ids[2], status="retry", stage="transcribing", reason="Something else.")
    assert c.get("/v1/transcription", headers=AUTH).json() == {"outOfCredits": True, "waiting": 2,
                                                               "reason": OUT_OF_CREDITS}
    rows = {r["id"]: r for r in c.get("/v1/recordings", headers=AUTH).json()["recordings"]}
    assert rows[ids[0]]["reason"] == OUT_OF_CREDITS  # the meetings list says it on each waiting recording
