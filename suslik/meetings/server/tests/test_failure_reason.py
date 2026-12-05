# SPDX-License-Identifier: AGPL-3.0-only
"""A recording that failed (or waits to be tried again) says why in plain words, from the real failure (what was caught:
its type, an HTTP status, an errno): the apps show `reason` as it is, so it never carries an exception's class, a status
number or a library's name."""
import errno
import re
import subprocess

import httpx

import pytest
from fastapi.testclient import TestClient

from app.jobs import JobStore, failure_reason
from app.main import create_app
from app.pipeline import NO_KEY, RecordingProblem, run_once
from app.scribe import ScribeError

from helpers import SCRIBE, TOKEN, deps, settings
from test_pipeline import enqueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}
JARGON = re.compile(r"Error\b|HTTP|\b\d{3}\b|scribe|ffmpeg|ffprobe|Timeout|Exception|Traceback|_", re.I)


class Raises:
    def __init__(self, exc):
        self.exc = exc

    def __call__(self, *a, **kw):
        raise self.exc


def failed_row(tmp_path, transcribe, attempts=1):
    """Run one recording through the pipeline with this transcription, then read it as the apps do."""
    s = settings(tmp_path, max_attempts=attempts)
    store = JobStore(s.data_dir)
    job = enqueue(store, tmp_path)
    run_once(store, s, deps(transcribe=transcribe))
    with TestClient(create_app(s, deps(), start_worker=False)) as c:
        listed = {r["id"]: r for r in c.get("/v1/recordings", headers=AUTH).json()["recordings"]}[job]
        one = c.get(f"/v1/recordings/{job}", headers=AUTH).json()
    assert listed["reason"] == one["reason"]
    return listed


@pytest.mark.parametrize("exc, words", [
    (ScribeError('scribe HTTP 401: {"detail":{"status":"invalid_api_key"}}', status=401), "did not accept the ElevenLabs API key"),
    (ScribeError("scribe HTTP 503: upstream unavailable", status=503), "had a problem on its side"),
    (ScribeError("scribe HTTP 429: too many requests", status=429), "was busy"),
    (ScribeError("unexpected scribe payload: []"), "had a problem on its side"),
    (RecordingProblem("ELEVENLABS_API_KEY is not set", NO_KEY), "add the ElevenLabs API key in Settings ▸ Secrets"),
    (httpx.ConnectError("[Errno -2] Name or service not known"), "could not reach the transcription service"),
    (httpx.ReadTimeout("timed out"), "could not reach the transcription service"),
    (subprocess.CalledProcessError(1, ["ffmpeg", "-i", "x"]), "could not be read"),
    (OSError(errno.ENOSPC, "No space left on device"), "ran out of disk space"),
    (KeyError("words"), "while turning the audio into text"),   # nothing known: the stage it stopped at
])
def test_failed_recording_says_why_in_plain_words(tmp_path, exc, words):
    row = failed_row(tmp_path, Raises(exc))
    assert row["status"] == "failed" and row["error"]            # the raw error stays, for the log and old readers
    assert words in row["reason"]
    assert not JARGON.search(row["reason"]), row["reason"]
    assert row["reason"].endswith(".") and "\n" not in row["reason"]


def test_retry_says_why_and_quota_says_it_waits(tmp_path):
    row = failed_row(tmp_path, Raises(ScribeError("scribe HTTP 503: down")), attempts=3)
    assert row["status"] == "retry" and "had a problem on its side" in row["reason"]
    row = failed_row(tmp_path / "q", Raises(ScribeError('scribe HTTP 402: {"status":"quota_exceeded"}', status=402)), attempts=3)
    assert row["status"] == "retry" and "run out of credits" in row["reason"]


def test_a_recording_with_no_speech_says_so(tmp_path):
    from helpers import Counter
    row = failed_row(tmp_path, Counter({"language_code": "en", "text": "", "words": []}))
    assert row["status"] == "failed" and row["reason"] == "No speech was heard in this recording."


def test_a_recording_that_failed_before_reasons_were_kept_says_its_stage():
    assert failure_reason({"status": "failed", "stage": "summarizing", "error": "KeyError: 'x'"}) == \
        "It stopped while writing the summary."
    assert failure_reason({"status": "failed", "reason": "No speech was heard in this recording."}) == \
        "No speech was heard in this recording."


def test_no_reason_unless_it_failed_or_waits(tmp_path):
    from helpers import Counter
    row = failed_row(tmp_path, Counter(SCRIBE))
    assert row["status"] == "done" and row["reason"] is None
    assert failure_reason({"status": "queued", "error": "boom", "reason": "No speech was heard in this recording."}) is None
    assert failure_reason({"status": "processing", "stage": "transcribing"}) is None
    assert failure_reason({"status": "failed"}) == "It stopped with an error that Suslik did not expect."
