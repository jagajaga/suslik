# SPDX-License-Identifier: AGPL-3.0-only
"""What moving the meetings service to another container, description or folder must leave as it is: its API routes
and which of them need no upload token (FastAPI's own pages aren't checked), half-finished uploads across a normal
restart (not a crash), and the Fireflies importer as a part of this service (its thread, files, start date and ids).

Everything here is made up and in the test's temporary folder: no model, data, login or setting of a real server."""

import base64
import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import fireflies, main
from app.jobs import JobStore
from app.main import create_app

from helpers import TOKEN, deps as make_deps, settings
from test_fireflies import HOUR, KEY, NOW, meeting, setup, state
from test_resumable import create, head_offset, patch


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    """The app may not build its real parts (which look for models in /models and read keys from the environment) or
    load its real settings, and its one path from the environment is in the temporary folder."""
    def refused(*args, **kwargs):
        raise AssertionError("this test would use the service's real models, keys or settings")

    monkeypatch.setattr(main, "default_deps", refused)
    monkeypatch.setattr(main, "load_settings", refused)
    monkeypatch.setenv("TELEGRAM_GROUPS", str(tmp_path / "telegram-groups.json"))


def make_settings(tmp_path, **kw):
    """The test settings with no provider login, and with every folder that has a default in the temporary one."""
    return settings(tmp_path, **{"elevenlabs_api_key": None, "telegram_bot_token": None, "telegram_chat_id": None,
                                 "voice_model_dir": tmp_path / "models", "owner_voice_dir": tmp_path / "owner-voice", **kw})


def make_app(tmp_path):
    return create_app(make_settings(tmp_path), make_deps(), start_worker=False)


# These need no upload token. The health check needs no key; the speed test's two paths check the short-lived key in
# their own link (403). FastAPI's own pages (its API description) aren't APIRoutes, so they aren't in these lists.
NO_TOKEN = {("GET", "/healthz"), ("GET", "/speedtest"), ("POST", "/speedtest/up")}
WITH_TOKEN = {tuple(line.split()) for line in """
POST /v1/speedtest/link
POST /v1/recordings
POST /v1/transcripts
GET /v1/calendar/current
OPTIONS /v1/uploads
POST /v1/uploads
HEAD /v1/uploads/{sha}
PATCH /v1/uploads/{sha}
DELETE /v1/uploads/{sha}
GET /v1/recordings
GET /v1/transcription
GET /v1/fireflies/skipped
GET /v1/recordings/sha/{sha}
GET /v1/recordings/{job_id}
GET /v1/voices/tasks
GET /v1/voices/tasks/{tid}
GET /v1/recordings/{job_id}/detail
POST /v1/recordings/{job_id}/speakers/match
POST /v1/recordings/{job_id}/lines
POST /v1/recordings/{job_id}/lines/undo
GET /v1/recordings/{job_id}/lines/suggestions
POST /v1/recordings/{job_id}/lines/suggestions/{n}/dismiss
GET /v1/recordings/{job_id}/audio
GET /v1/voices
GET /v1/voices/unknown
GET /v1/voices/{pid}
POST /v1/voices/split
POST /v1/voices/{pid}/samples/{source}/not
POST /v1/voices/{pid}/not
POST /v1/voices/{pid}/merge
GET /v1/recordings/{job_id}/speakers/{n}/sample
GET /v1/voices/{pid}/sample
POST /v1/voices/{pid}/name
POST /v1/voices/{pid}/unname
POST /v1/recordings/{job_id}/speakers/{n}/name
POST /v1/recordings/{job_id}/speakers/{n}/not
POST /v1/recordings/{job_id}/retranscribe
POST /v1/recordings/{job_id}/revoice
POST /v1/recordings/{job_id}/summary/retry
POST /v1/voices/{pid}/skip
GET /v1/people
GET /v1/people/questions
POST /v1/people/questions/answer
GET /v1/people/not-people
GET /v1/people/{pid}
POST /v1/people/{pid}/rename
POST /v1/people/{pid}/alias
POST /v1/people/{pid}/same
POST /v1/people/{pid}/different
POST /v1/people/{pid}/not-person
DELETE /v1/people/{pid}/not-person
POST /v1/people/{pid}/split
GET /v1/app-config
POST /v1/discussions
POST /v1/discussions/open
GET /v1/discussions/{payload}
POST /v1/discussions/{payload}/thread
GET /v1/discussions/threads/{thread_id}
GET /app/version.json
GET /app/latest.apk
""".strip().splitlines()}


def api_routes(app) -> set[tuple[str, str]]:
    return {(method, r.path) for r in app.routes if isinstance(r, APIRoute) for method in r.methods}


def test_the_api_routes_and_their_paths_are_todays(tmp_path):
    assert api_routes(make_app(tmp_path)) == NO_TOKEN | WITH_TOKEN


# The right token under Basic: plainly, after two spaces (the same length as "Bearer "), and as a name and password.
@pytest.mark.parametrize("header", [None, "Bearer wrong", "Basic wrong", f"Basic {TOKEN}", f"Basic  {TOKEN}",
                                    "Basic " + base64.b64encode(f"owner:{TOKEN}".encode()).decode()],
                         ids=["none", "wrong", "basic-wrong", "basic-right", "basic-right-two-spaces", "basic-encoded"])
def test_every_other_api_route_refuses_a_missing_or_wrong_token(tmp_path, header):
    app = make_app(tmp_path)
    c = TestClient(app)
    headers = {"Authorization": header} if header else {}
    for method, path in sorted(api_routes(app) - NO_TOKEN):
        r = c.request(method, re.sub(r"\{\w+\}", "1", path), headers=headers)
        assert r.status_code == 401, (method, path, r.status_code)


def test_the_speed_test_paths_still_check_their_own_key(tmp_path):
    c = TestClient(make_app(tmp_path))
    assert c.get("/speedtest").status_code == 403
    assert c.get("/speedtest", params={"k": "wrong"}).status_code == 403
    assert c.post("/speedtest/up", params={"k": "wrong"}, content=b"x").status_code == 403


def test_a_half_finished_upload_goes_on_after_a_normal_restart(tmp_path):
    data = bytes(range(256)) * 20
    sha = hashlib.sha256(data).hexdigest()
    with TestClient(make_app(tmp_path)) as before:
        assert create(before, data).status_code == 201
        assert patch(before, sha, 0, data[:2000]).status_code == 204
    with TestClient(make_app(tmp_path)) as after:      # its start-up clean-up runs too
        assert head_offset(after, sha) == 2000
        assert patch(after, sha, 2000, data[2000:]).status_code == 204
    data_dir = make_settings(tmp_path).data_dir
    (job,) = (data_dir / "jobs").iterdir()
    assert (job / "audio.m4a").read_bytes() == data
    assert json.loads((job / "meta.json").read_text())["status"] == "queued"
    assert JobStore(data_dir).by_sha(sha) == job.name


# ---- Fireflies is a part of this service, not one of its own

@pytest.mark.parametrize("key", [None, KEY], ids=["no-key", "key"])
def test_the_importer_is_this_services_own_thread_only_with_its_key(tmp_path, monkeypatch, key):
    seen = []

    def poller(store, settings, stop):
        seen.append((store, settings))
        stop.wait(10)

    monkeypatch.setattr(main, "worker_loop", lambda *args: None)
    monkeypatch.setattr(main.LineWorker, "loop", lambda self, stop: None)
    monkeypatch.setattr(fireflies, "poller", poller)
    s = make_settings(tmp_path, fireflies_api_key=key)
    app = create_app(s, make_deps())
    others = set(threading.enumerate())
    with TestClient(app):
        mine = [t for t in threading.enumerate() if t.name == "fireflies" and t not in others]
        assert len(mine) == (1 if key else 0)
    for t in mine:
        t.join(10)
        assert not t.is_alive()
    assert len(seen) == len(mine)
    assert all(store is app.state.store and settings is s for store, settings in seen)


def test_the_importers_files_stay_in_the_services_data(tmp_path):
    imp, store, _, _ = setup(tmp_path, [meeting("M1", NOW - 5 * HOUR)], fireflies_since="2026-10-01")
    (job_id,) = imp.poll()["imported"]
    data = imp.settings.data_dir
    assert imp.path == data / "fireflies.json" and imp.staging == data / "fireflies-incoming"
    assert (data / "fireflies.lock").exists() and not list(imp.staging.iterdir())
    assert store.dir(job_id) == data / "jobs" / job_id


def test_an_older_state_file_keeps_its_ids_and_the_fields_it_already_has(tmp_path):
    ms = [meeting("DONE", NOW - 5 * HOUR), meeting("SKIPPED", NOW - 8 * HOUR), meeting("NEW", NOW - 11 * HOUR)]
    imp, _, fake, _ = setup(tmp_path, ms)
    old = {"since": "2026-10-01T00:00:00+00:00", "imported": {"DONE": "20261021-080000-abcdef01"},
           "skipped": {"SKIPPED": {"reason": "short"}}, "another_field": {"kept": True}}
    imp.path.write_text(json.dumps(old))
    (job_id,) = imp.poll()["imported"]
    assert fake.downloads == ["NEW"]
    after = state(imp)
    assert after["imported"] == {**old["imported"], "NEW": job_id}
    assert {k: after[k] for k in ("since", "skipped", "another_field")} == \
        {k: old[k] for k in ("since", "skipped", "another_field")}


@pytest.mark.parametrize("from_setting", [False, True], ids=["saved", "setting-over-saved"])
def test_a_meeting_from_before_since_is_never_imported(tmp_path, monkeypatch, from_setting):
    """`since` is both what Fireflies is asked for and checked again here: this fake answers with an earlier meeting too."""
    since = datetime.fromtimestamp(NOW, tz=timezone.utc) - timedelta(days=2)
    ms = [meeting("NEW", NOW - 5 * HOUR), meeting("EARLIER", since.timestamp() - 5 * HOUR)]
    imp, store, fake, _ = setup(tmp_path, ms, fireflies_since=since.isoformat() if from_setting else None)
    imp.path.write_text(json.dumps({"since": "2026-01-01T00:00:00+00:00" if from_setting else since.isoformat()}))
    asked = []

    def transcripts(from_date, skip=0):
        asked.append(from_date)
        return ms[skip:]

    monkeypatch.setattr(imp.client, "transcripts", transcripts)
    (job_id,) = imp.poll()["imported"]
    assert asked == [since]
    assert fake.downloads == ["NEW"] and store.read(job_id)["fireflies"]["id"] == "NEW"
    assert state(imp)["imported"] == {"NEW": job_id} and len(list(store.jobs.iterdir())) == 1


def test_a_stop_between_the_new_job_and_its_saved_state_makes_no_second_job(tmp_path, monkeypatch):
    """This one point only, for a meeting with a start and a length: it says nothing about a stop anywhere else. How the
    next poll records the meeting is deliberately not checked; only that it isn't downloaded or made a job again."""
    class Stopped(BaseException):
        """Stands in for the process ending here: poll() catches every Exception, not this."""

    def stopped(_state):
        raise Stopped

    imp, store, fake, _ = setup(tmp_path, [meeting("M1", NOW - 5 * HOUR)], fireflies_since="2026-10-01")
    monkeypatch.setattr(imp, "save", stopped)
    with pytest.raises(Stopped):
        imp.poll()
    (job,) = store.jobs.iterdir()
    assert not imp.path.exists()

    again = fireflies.Importer(JobStore(imp.settings.data_dir), imp.settings, imp.client, now=imp.now)
    assert again.poll()["failed"] == 0
    assert fake.downloads == ["M1"] and [d.name for d in store.jobs.iterdir()] == [job.name]
    assert store.read(job.name)["fireflies"]["id"] == "M1"
