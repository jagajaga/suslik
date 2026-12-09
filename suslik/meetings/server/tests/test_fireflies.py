# SPDX-License-Identifier: AGPL-3.0-only
import json
import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import fireflies
from app.jobs import JobStore
from app.main import public_job
from app.pipeline import context_lines, when_and_where

from helpers import deps as make_deps, settings as make_settings

KEY = "ff-secret-key-1234567890"
NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc).timestamp()
HOUR = 3600


def url_for(fid: str) -> str:
    return f"https://cdn.fireflies.ai/{fid}/audio.mp3?Expires=1&Signature=SECRETSIG{fid}&Key-Pair-Id=K"


def meeting(fid, start_epoch, minutes=30.0, title="Weekly sync", audio=True, speakers=("Robin Rivera", "Jordan Patel")):
    return {"id": fid, "title": title, "date": int(start_epoch * 1000), "duration": minutes,
            "organizer_email": "owner@example.com", "participants": ["owner@example.com", "x@example.com"],
            "speakers": [{"name": s} for s in speakers], "audio_url": url_for(fid) if audio else None}


class FakeFireflies:
    """The GraphQL API and the CDN behind an httpx.MockTransport (exercises the real Client)."""

    def __init__(self, meetings, *, audio_status=200, rate_limit=False):
        self.meetings, self.audio_status, self.rate_limit = list(meetings), audio_status, rate_limit
        self.queries, self.downloads = [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.fireflies.ai":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            body = json.loads(request.content)
            self.queries.append(body["variables"])
            if self.rate_limit:
                return httpx.Response(429, headers={"Retry-After": "120"})
            if "id" in body["variables"]:
                found = [m for m in self.meetings if m["id"] == body["variables"]["id"]]
                return httpx.Response(200, json={"data": {"transcript": found[0] if found else None}})
            v = body["variables"]
            items = sorted(self.meetings, key=lambda m: -m["date"])
            if v.get("fromDate"):
                since = datetime.fromisoformat(v["fromDate"].replace("Z", "+00:00")).timestamp() * 1000
                items = [m for m in items if m["date"] >= since]
            assert v["limit"] <= 50
            return httpx.Response(200, json={"data": {"transcripts": items[v["skip"]:v["skip"] + v["limit"]]}})
        fid = request.url.path.split("/")[1]
        self.downloads.append(fid)
        if self.audio_status != 200:
            return httpx.Response(self.audio_status)
        return httpx.Response(200, content=f"ID3 audio of {fid} ".encode() * 200, headers={"content-type": "audio/mp3"})


def setup(tmp_path, meetings, now=NOW, **kw):
    fake = FakeFireflies(meetings, **{k: kw.pop(k) for k in ("audio_status", "rate_limit") if k in kw})
    s = make_settings(tmp_path, fireflies_api_key=KEY, **kw)
    store = JobStore(s.data_dir)
    client = fireflies.Client(KEY, http=httpx.Client(transport=httpx.MockTransport(fake)))
    clock = {"t": now}
    imp = fireflies.Importer(store, s, client, now=lambda: clock["t"])
    return imp, store, fake, clock


def state(imp):
    return json.loads(imp.path.read_text())


def test_first_run_imports_only_new_meetings(tmp_path):
    old = meeting("OLD", NOW - 5 * HOUR)
    imp, store, fake, clock = setup(tmp_path, [old])
    out = imp.poll()
    assert out["imported"] == [] and fake.downloads == []
    assert state(imp)["since"] == datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()

    fake.meetings.append(meeting("NEW", NOW + 1 * HOUR, minutes=20))
    clock["t"] = NOW + 3 * HOUR
    out = imp.poll()
    assert len(out["imported"]) == 1 and fake.downloads == ["NEW"]
    assert set(state(imp)["imported"]) == {"NEW"}
    assert state(imp)["since"] == datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()  # not moved


def test_since_env_backfills_and_can_be_widened(tmp_path):
    ms = [meeting("A", NOW - 3 * 86400), meeting("B", NOW - 10 * 86400)]
    imp, store, fake, _ = setup(tmp_path, ms, fireflies_since="2026-10-15")
    assert imp.poll()["imported"] and set(state(imp)["imported"]) == {"A"}

    wider = fireflies.Importer(store, make_settings(tmp_path, fireflies_api_key=KEY, fireflies_since="2026-10-01"),
                               imp.client, now=imp.now)
    wider.poll()
    assert set(state(imp)["imported"]) == {"A", "B"}
    assert fake.downloads.count("A") == 1  # never imported twice


def test_job_meta_and_api_source(tmp_path):
    start = NOW - 5 * HOUR
    imp, store, _, _ = setup(tmp_path, [meeting("M1", start, minutes=16, title="Robin <> Priya [GMeet]")],
                             fireflies_since="2026-10-01")
    (job_id,) = imp.poll()["imported"]
    meta = store.read(job_id)
    assert meta["source"] == "fireflies"
    assert meta["filename"] == "fireflies-robin-priya-gmeet.mp3" and meta["audio_ext"] == ".mp3"
    assert datetime.fromisoformat(meta["recorded_at"]).timestamp() == start
    assert datetime.fromisoformat(meta["recorded_at"]).tzinfo is not None
    assert meta["fireflies"]["id"] == "M1" and meta["fireflies"]["speakers"] == ["Robin Rivera", "Jordan Patel"]
    assert meta["fireflies"]["participants"] == ["owner@example.com", "x@example.com"]
    assert store.by_sha(meta["sha256"]) == job_id and (store.dir(job_id) / "audio.mp3").stat().st_size > 1024
    assert public_job(meta)["source"] == "fireflies"
    assert public_job({"id": "x"})["source"] == "phone"


def test_pipeline_dates_by_fireflies_start_and_gets_context(tmp_path):
    start = NOW - 5 * HOUR
    imp, store, _, _ = setup(tmp_path, [meeting("M1", start, title="abc-defg-hij")], fireflies_since="2026-10-01",
                             meeting_tz="America/New_York")
    (job_id,) = imp.poll()["imported"]
    meta = store.read(job_id)
    when, place, embedded = when_and_where(meta, imp.settings, make_deps(), None, 1800)
    assert when.source == "fireflies" and when.utc.timestamp() == start
    assert when.local == datetime(2026, 10, 21, 3, 0)  # 07:00 UTC in New York (EDT)
    ctx = context_lines(meta)
    assert "abc-defg-hij" in ctx and "Robin Rivera, Jordan Patel" in ctx and "x@example.com" in ctx
    assert context_lines({}) == ""


def test_short_meetings_are_skipped_for_good(tmp_path):
    imp, _, fake, _ = setup(tmp_path, [meeting("JUNK", NOW - 5 * HOUR, minutes=1)], fireflies_since="2026-10-01")
    out = imp.poll()
    assert out["imported"] == [] and out["skipped"] == 1 and fake.downloads == []
    assert state(imp)["skipped"]["JUNK"]["reason"] == "short"


def phone_job(store, start_epoch, duration_s, status="done"):
    staged = store.jobs.parent / "phone.part"
    staged.write_bytes(b"phone audio" * 200 + str(start_epoch).encode())
    meta, _ = store.create(sha256=f"{start_epoch:064.0f}"[-64:], staged_audio=staged, filename="Voice_1.m4a",
                           size=2200, recorded_at=None)
    upd = {"status": status, "duration_s": duration_s}
    if start_epoch is not None:
        upd["meeting_utc"] = datetime.fromtimestamp(start_epoch, tz=timezone.utc).isoformat()
    return store.update(meta["id"], **upd)


def test_meeting_covered_by_a_phone_recording_is_skipped(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("DUP", s, minutes=60), meeting("OTHER", s - 3 * HOUR, minutes=60)],
                                fireflies_since="2026-10-01")
    phone = phone_job(store, s + 20 * 60, 30 * 60)  # 30 min inside the 60-min call: 100% of the shorter
    phone_job(store, s - 3 * HOUR + 50 * 60, 40 * 60)  # 10 of 40 min overlap: 25%, not the same meeting
    out = imp.poll()
    assert fake.downloads == ["OTHER"] and len(out["imported"]) == 1
    assert state(imp)["skipped"]["DUP"] == {"reason": "overlap", "job": phone["id"], "title": "Weekly sync",
                                            "at": NOW}


def test_waits_for_undated_phone_upload_audio_and_grace(tmp_path):
    s = NOW - 6 * HOUR
    ms = [meeting("NOAUDIO", s - 10 * HOUR, audio=False), meeting("FRESH", NOW - 40 * 60, minutes=20),
          meeting("NEAR", s)]
    imp, store, fake, clock = setup(tmp_path, ms, fireflies_since="2026-10-01")
    staged = store.jobs.parent / "p.part"
    staged.write_bytes(b"x" * 2000)
    store.create(sha256="a" * 64, staged_audio=staged, filename="Voice.m4a", size=2000,
                 recorded_at=datetime.fromtimestamp(s + HOUR, tz=timezone.utc).isoformat())  # queued, undated
    out = imp.poll()
    assert out["imported"] == [] and out["waiting"] == 3 and not state(imp)["skipped"]
    assert state(imp)["settled"]["before"] < datetime.fromtimestamp(s - 10 * HOUR, tz=timezone.utc).isoformat()

    for d in store.jobs.iterdir():  # the phone upload got dated: elsewhere in time
        store.update(d.name, status="done", duration_s=600,
                     meeting_utc=datetime.fromtimestamp(s - 20 * HOUR, tz=timezone.utc).isoformat())
    fake.meetings[0]["audio_url"] = url_for("NOAUDIO")
    clock["t"] = NOW + HOUR
    out = imp.poll()
    assert sorted(fake.downloads) == ["FRESH", "NEAR", "NOAUDIO"]


def test_max_per_poll_trickles_and_never_reimports(tmp_path):
    ms = [meeting(f"M{i}", NOW - (i + 2) * 2 * HOUR) for i in range(7)]
    imp, store, fake, clock = setup(tmp_path, ms, fireflies_since="2026-10-01", fireflies_max_per_poll=5)
    assert len(imp.poll()["imported"]) == 5
    assert "settled" not in state(imp)  # not everything was looked at
    assert len(imp.poll()["imported"]) == 2
    assert len(imp.poll()["imported"]) == 0
    assert sorted(fake.downloads) == sorted(m["id"] for m in ms)
    assert len(list(store.jobs.iterdir())) == 7


def test_settled_window_limits_later_listing(tmp_path):
    ms = [meeting(f"M{i}", NOW - (i + 3) * 86400) for i in range(60)]  # more than one page
    imp, _, fake, clock = setup(tmp_path, ms, fireflies_since="2026-01-01", fireflies_max_per_poll=100)
    assert len(imp.poll()["imported"]) == 60
    assert [q["skip"] for q in fake.queries] == [0, 50]
    fake.queries.clear()
    imp.poll()
    assert len(fake.queries) == 1 and fake.queries[0]["fromDate"] > "2026-10-01"


def test_import_one_by_id(tmp_path):
    ms = [meeting("01M5D0X", NOW - 30 * 86400, minutes=16), meeting("JUNK", NOW - 86400, minutes=1)]
    imp, store, fake, _ = setup(tmp_path, ms)  # default window: new meetings only
    out = imp.import_one("01M5D0X")
    assert out["created"] and store.read(out["job"])["fireflies"]["id"] == "01M5D0X"
    assert imp.import_one("01M5D0X") == {"job": out["job"], "created": False}
    assert imp.import_one("JUNK")["verdict"] == "skip"
    assert imp.import_one("JUNK", force=True)["created"]
    assert fake.downloads == ["01M5D0X", "JUNK"]


def test_secrets_never_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    imp, store, fake, _ = setup(tmp_path, [meeting("BAD", NOW - 5 * HOUR), meeting("OK", NOW - 9 * HOUR)],
                                fireflies_since="2026-10-01", audio_status=403)
    out = imp.poll()
    assert out["failed"] == 2 and state(imp)["failures"] == {"BAD": 1, "OK": 1}
    fake.audio_status = 200
    assert len(imp.poll()["imported"]) == 2
    text = caplog.text + imp.path.read_text() + "".join(
        (d / "meta.json").read_text() for d in store.jobs.iterdir())
    assert "SECRETSIG" not in text and "Signature" not in text and KEY not in text
    assert "fireflies: imported OK" in caplog.text


def test_download_failures_give_up_eventually(tmp_path):
    imp, _, fake, _ = setup(tmp_path, [meeting("BAD", NOW - 5 * HOUR)], fireflies_since="2026-10-01",
                            audio_status=404)
    for _ in range(fireflies.MAX_FAILURES):
        imp.poll()
    assert state(imp)["skipped"]["BAD"]["reason"] == "download failed"
    imp.poll()
    assert len(fake.downloads) == fireflies.MAX_FAILURES


def test_rate_limit_is_reported(tmp_path):
    imp, *_ = setup(tmp_path, [], rate_limit=True)
    with pytest.raises(fireflies.RateLimited) as e:
        imp.poll()
    assert e.value.retry_after == 120 and KEY not in str(e.value)


def test_since_parsing_and_slug():
    assert fireflies.parse_since("2026-10-01").isoformat() == "2026-10-01T00:00:00+00:00"
    assert fireflies.parse_since("2026-10-01T09:00+02:00").isoformat() == "2026-10-01T07:00:00+00:00"
    with pytest.raises(RuntimeError):
        fireflies.parse_since("last week")
    assert fireflies.slug("Встреча / Q4: план") == "встреча-q4-план"
    assert fireflies.slug("") == "meeting"
    assert fireflies.overlap((0, 100), (50, 300)) == 0.5


def untranscribed_phone(store, end_epoch, *, reason=None, tag="1"):
    """A phone upload waiting for its transcript: recorded_at (the end, with the phone's offset) and an audio file."""
    staged = store.jobs.parent / f"u{tag}.part"
    staged.write_bytes(b"m4a" * 1000 + tag.encode())
    meta, _ = store.create(sha256=tag * 64, staged_audio=staged, filename="Call recording.m4a", size=3000,
                           recorded_at=datetime.fromtimestamp(end_epoch, tz=timezone(timedelta(hours=-8))).isoformat())
    if reason:
        meta = store.update(meta["id"], status="retry", stage="transcribing", reason=reason)
    return meta


def probe_minutes(minutes):
    return lambda audio: (minutes * 60.0, None)


def test_untranscribed_phone_call_has_a_span_and_does_not_block_other_meetings(tmp_path):
    """The live case: phone calls waiting for credits a couple of hours before a Fireflies meeting held every
    meeting within a day back ("not dated yet"), forever. They have a time; the meeting is imported."""
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("LATER", s)], fireflies_since="2026-10-01")
    imp.probe = probe_minutes(20)
    for i in range(4):
        untranscribed_phone(store, s - 80 * 60 + i * 60, reason=fireflies.OUT_OF_CREDITS, tag=str(i + 1))
    out = imp.poll()
    assert fake.downloads == ["LATER"] and len(out["imported"]) == 1
    assert state(imp)["settled"]["before"] == datetime.fromtimestamp(  # nothing holds the window back
        NOW - fireflies.SETTLE_MARGIN_S, tz=timezone.utc).isoformat()


def test_overlapping_phone_call_out_of_credits_lets_the_meeting_in(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("CALL", s, minutes=60)], fireflies_since="2026-10-01")
    imp.probe = probe_minutes(60)
    phone = untranscribed_phone(store, s + HOUR, reason=fireflies.OUT_OF_CREDITS)  # the same hour
    out = imp.poll()
    assert fake.downloads == ["CALL"] and len(out["imported"]) == 1 and not state(imp)["skipped"]
    assert (store.read(phone["id"]) or {})["status"] == "retry"  # the phone copy is kept, nothing merged or dropped


def test_overlapping_phone_call_in_the_queue_holds_the_meeting_back(tmp_path):
    """Credits are fine: the phone copy is transcribed soon and then wins (the meeting is skipped)."""
    s = NOW - 6 * HOUR
    imp, store, fake, clock = setup(tmp_path, [meeting("CALL", s, minutes=60)], fireflies_since="2026-10-01")
    imp.probe = probe_minutes(60)
    phone = untranscribed_phone(store, s + HOUR)  # recorded_at is the END: the span is the meeting's hour
    out = imp.poll()
    assert fake.downloads == [] and out["waiting"] == 1 and not state(imp)["skipped"]
    assert imp.verdict(meeting("CALL", s, minutes=60), *imp.spans()) == (
        "wait", {"reason": "phone upload not transcribed yet", "job": phone["id"]})
    store.update(phone["id"], status="retry", reason="The transcription service did not answer.")  # not credits
    assert imp.verdict(meeting("CALL", s, minutes=60), *imp.spans())[0] == "wait"

    store.update(phone["id"], status="done", duration_s=3600,
                 meeting_utc=datetime.fromtimestamp(s, tz=timezone.utc).isoformat())
    clock["t"] = NOW + HOUR
    imp.poll()
    assert fake.downloads == [] and state(imp)["skipped"]["CALL"]["job"] == phone["id"]


def test_phone_call_without_any_time_still_waits(tmp_path):
    s = NOW - 6 * HOUR
    imp, store, fake, _ = setup(tmp_path, [meeting("NEAR", s)], fireflies_since="2026-10-01")
    imp.probe = probe_minutes(20)
    staged = store.jobs.parent / "n.part"
    staged.write_bytes(b"x" * 2000)
    meta, _ = store.create(sha256="b" * 64, staged_audio=staged, filename="Voice.m4a", size=2000, recorded_at=None)
    store.update(meta["id"], received_at=s + HOUR)  # uploaded right after: no time but that
    assert imp.poll()["waiting"] == 1 and fake.downloads == []


def test_out_of_credits_reason_matches_the_pipeline():
    from app.pipeline import OUT_OF_CREDITS
    assert fireflies.OUT_OF_CREDITS == OUT_OF_CREDITS


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_probe_audio_reads_a_real_m4a(tmp_path):
    audio = tmp_path / "a.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "7", "-c:a", "aac",
                    "-metadata", "creation_time=2026-12-08T22:09:54Z", str(audio)], check=True)
    duration, created = fireflies.probe_audio(audio)
    assert abs(duration - 7) < 0.2 and created.startswith("2026-12-08T22:09:54")
    assert fireflies.probe_audio(tmp_path / "missing.m4a") == (None, None)
