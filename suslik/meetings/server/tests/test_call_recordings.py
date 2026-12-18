# SPDX-License-Identifier: AGPL-3.0-only
"""Recordings the Mac's call recorder makes: the title and the channels it sends, who spoke by channel (with the other
side's echo in the microphone, a silent side, no key), CAF files, and one meeting per call when Live ran too."""
import base64
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import channels, merge, speakers, vault, voices
from app.jobs import JobStore
from app.main import clean_title, create_app
from app.meetingdate import resolve
from app.pipeline import run_once

from helpers import SUMMARY, TOKEN, Counter, deps, fake_pdf, settings
from test_live import body, post
from test_voices import OWNER, PETR, SASHA, SR, embedders, note_of, setup

AUTH = {"Authorization": f"Bearer {TOKEN}"}
TUS = {**AUTH, "Tus-Resumable": "1.0.0"}
pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")

# (side, Scribe's speaker, seconds): a call of the owner with two people. Scribe took one line of each side for a
# speaker of the other.
TALK = [("me", "speaker_0", 8), ("them", "speaker_1", 8), ("them", "speaker_2", 8), ("me", "speaker_0", 8),
        ("them", "speaker_0", 1), ("them", "speaker_1", 8), ("me", "speaker_1", 2), ("them", "speaker_2", 8),
        ("me", "speaker_0", 8)]


def payload(talk=TALK):
    words, t = [], 1.0
    for _, sid, secs in talk:
        for k in range(secs * 2):
            words.append({"text": f"w{len(words)}", "speaker_id": sid, "start": t, "end": t + 0.4, "type": "word"})
            words.append({"text": " ", "speaker_id": sid, "start": t + 0.4, "end": t + 0.5, "type": "spacing"})
            t += 0.5
        t += 0.5
    return {"language_code": "eng", "text": "x", "words": words}


def sound(talk=TALK, *, mic=0.2, echo=0.0, them=True, me=True, seed=1):
    """[samples, 2] at 16 kHz: noise bursts where each side talks; `echo` of the right comes back into the microphone
    120 ms later."""
    rng = np.random.default_rng(seed)
    raw = payload(talk)
    n = int((max(w["end"] for w in raw["words"]) + 1) * SR)
    left, right = np.zeros(n), np.zeros(n)
    side_of = [side for side, _, secs in talk for _ in range(secs * 2)]
    for w, side in zip([w for w in raw["words"] if w["type"] == "word"], side_of):
        a, b = int(w["start"] * SR), int(w["end"] * SR)
        (left if side == "me" else right)[a:b] += rng.normal(0, mic if side == "me" else 0.2, b - a)
    left, right = left * me, right * them
    lag = int(0.12 * SR)
    left[lag:] += echo * right[:-lag]
    return np.stack([left + (rng.normal(0, 0.001, n) if me else 0), right], axis=1)


def encode(x, dest, *how):
    raw = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", str(x.shape[1]), "-i", "-",
                    *how, str(dest)], input=raw, check=True)
    return dest


def upload(c, data, name="Zoom call 2026-12-17 14.30.m4a", recorded_at="2026-12-17T13:30:20Z", **more):
    sha = hashlib.sha256(data).hexdigest()
    pairs = {"sha256": sha, "filename": name, "recorded_at": recorded_at, **more}
    md = ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in pairs.items())
    r = c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(len(data)), "Upload-Metadata": md})
    assert r.status_code == 201, r.text
    half = len(data) // 2
    for a, b in ((0, half), (half, len(data))):  # the keys outlive a chunk
        r = c.patch(f"/v1/uploads/{sha}", content=data[a:b], headers={
            **TUS, "Upload-Offset": str(a), "Content-Type": "application/offset+octet-stream"})
        assert r.status_code == 204, r.text
    return r.headers["X-Recording-Id"]


def server(tmp_path, transcript=None, **kw):
    s = settings(tmp_path, owner_name="Robin", **kw)
    d = deps(transcribe=Counter(transcript or payload()), summarize=Counter({**SUMMARY, "speakers": []}))
    app = create_app(s, deps=d, start_worker=False)
    return TestClient(app), app.state.store, s, d


def said(raw):
    return [(w["text"], w["speaker_id"]) for w in raw["words"] if w["type"] == "word"]


# ---- title -----------------------------------------------------------------------------------------


def test_the_title_stands_until_the_summary_names_the_meeting(tmp_path):
    c, store, s, d = server(tmp_path)
    job = upload(c, b"\x01" * 4096, title="Zoom call")
    assert c.get(f"/v1/recordings/{job}", headers=AUTH).json()["title"] == "Zoom call"
    assert c.get("/v1/recordings", headers=AUTH).json()["recordings"][0]["title"] == "Zoom call"
    run_once(store, s, d)
    assert c.get(f"/v1/recordings/{job}", headers=AUTH).json()["title"] == SUMMARY["title"]


def test_the_title_names_a_meeting_whose_summary_failed(tmp_path):
    c, store, s, d = server(tmp_path)
    d.summarize = Counter(fail=9)
    job = upload(c, b"\x01" * 4096, title="Zoom call")
    run_once(store, s, d)
    assert store.read(job)["status"] == "done"
    assert c.get(f"/v1/recordings/{job}", headers=AUTH).json()["title"] == "Zoom call"


@pytest.mark.parametrize("given,kept", [
    ("  Zoom\n call\t", "Zoom call"), ("Zoom\x00\x1b call‮", "Zoom call"), ("Café 📞", "Café 📞"),
    ("​\x07 ", None), ("", None), (None, None), ("a" * 500, "a" * 120)])
def test_a_title_is_one_readable_line(given, kept):
    assert clean_title(given) == kept


def test_an_old_app_sends_neither_key(tmp_path):
    c, store, s, d = server(tmp_path)
    data = encode(sound(), tmp_path / "x.m4a", "-c:a", "aac").read_bytes()
    job = upload(c, data)
    assert "title" not in c.get(f"/v1/recordings/{job}", headers=AUTH).json()
    run_once(store, s, d)
    raw = json.loads((store.dir(job) / "scribe.json").read_text())
    assert raw == payload()  # stereo alone says nothing: Scribe's speakers stay


# ---- who spoke, by channel --------------------------------------------------------------------------


@pytest.mark.parametrize("kw", [{}, {"mic": 0.02}, {"echo": 0.3}, {"echo": 1.0}, {"echo": 0.5, "mic": 0.1}],
                         ids=["headphones", "quiet microphone", "echo", "loud echo", "echo, quiet microphone"])
def test_left_is_the_owner_and_the_right_keeps_its_voices(tmp_path, kw):
    raw = channels.apply(payload(), encode(sound(**kw), tmp_path / "c.m4a", "-c:a", "aac", "-b:a", "96k"))
    assert raw["channels"] == "me,them"
    want = []
    for side, sid, secs in TALK:
        # the stray second of "speaker_0" (the owner's) on the right goes to whoever spoke nearest there
        want += [("me" if side == "me" else "speaker_1" if sid == "speaker_0" else sid)] * (secs * 2)
    assert [sid for _, sid in said(raw)] == want
    assert [w["text"] for w in raw["words"]] == [w["text"] for w in payload()["words"]]


def test_one_voice_for_both_sides_becomes_two_speakers(tmp_path):
    talk = [(side, "speaker_0", secs) for side, _, secs in TALK]
    raw = channels.apply(payload(talk), encode(sound(talk), tmp_path / "c.m4a", "-c:a", "aac"))
    assert {sid for _, sid in said(raw)} == {"me", "speaker_0"}


def test_an_owner_who_only_listens_on_speakers_says_nothing(tmp_path):
    talk = [t for t in TALK if t[0] == "them"]
    raw = channels.apply(payload(talk), encode(sound(talk, echo=0.8), tmp_path / "c.m4a", "-c:a", "aac"))
    assert raw["channels"] == "me,them" and "me" not in {sid for _, sid in said(raw)}


@pytest.mark.parametrize("kw,why", [({"them": False}, "silent: them"), ({"me": False}, "silent: me")])
def test_a_silent_side_leaves_the_speakers_to_scribe(tmp_path, kw, why):
    raw = channels.apply(payload(), encode(sound(**kw), tmp_path / "c.m4a", "-c:a", "aac"))
    assert raw == {**payload(), "channels": why}


def test_a_mono_file_leaves_the_speakers_to_scribe(tmp_path):
    raw = channels.apply(payload(), encode(sound()[:, :1], tmp_path / "c.m4a", "-c:a", "aac"))
    assert raw == {**payload(), "channels": "not stereo"}


@pytest.mark.parametrize("value,layout", [("me,them", "me,them"), (" Me, Them ", "me,them"), ("them,me", None),
                                          ("stereo", None), ("", None), (None, None)])
def test_only_the_known_layout_counts(value, layout):
    assert channels.valid(value) == layout


def test_a_call_names_the_owner_without_voice_models(tmp_path):
    c, store, s, d = server(tmp_path)
    job = upload(c, encode(sound(echo=0.3), tmp_path / "x.m4a", "-c:a", "aac").read_bytes(), channels="me,them")
    run_once(store, s, d)
    det = c.get(f"/v1/recordings/{job}/detail", headers=AUTH).json()
    note = note_of(store, job).read_text()
    assert store.read(job)["status"] == "done" and det["title"] == SUMMARY["title"]
    assert 'speaker_1: "Robin"' in note and 'speaker_2: ""' in note and 'speaker_3: ""' in note and "speaker_4" not in note


def test_voices_are_learned_from_their_own_side_and_never_mixed(tmp_path):
    """The bank would take the second voice of the right for the owner (it sounds like him): the channel decides."""
    s, store, bank = setup(tmp_path)
    data = encode(sound(echo=0.3), tmp_path / "x.m4a", "-c:a", "aac").read_bytes()
    staged = tmp_path / "staged.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged, size=len(data),
                           filename="Zoom call 2026-12-17 14.30.m4a", recorded_at="2026-12-17T13:30:20Z",
                           extra={"channels": "me,them"})
    asked = []

    def load(path, *a, channel=None, **k):
        asked.append(channel)
        level = {"me": PETR, "speaker_0": SASHA, "speaker_1": SASHA, "speaker_2": OWNER}
        out = np.zeros(80 * SR, dtype=np.float32)
        t = 1.0
        for side, sid, secs in TALK:
            if (side == "me") == (channel == 0):
                out[int(t * SR):int((t + secs) * SR)] = level["me" if side == "me" else sid]
            t += secs + 0.5
        return out

    d = deps(transcribe=Counter(payload()), summarize=Counter({**SUMMARY, "speakers": []}))
    d.embedders, d.bank, d.load_audio, d.write_pdf = embedders(), bank, load, fake_pdf
    own_samples = len(bank.people[voices.OWNER_ID]["samples"])
    assert run_once(store, s, d)
    assert store.read(meta["id"])["status"] == "done", store.read(meta["id"]).get("error")
    v = speakers.load_voices(store.dir(meta["id"]))
    assert "error" not in v and asked == [0, 1]
    people = {n: x["person"] for n, x in v["speakers"].items()}
    assert people[1] == voices.OWNER_ID and voices.OWNER_ID not in (people[2], people[3]) and people[2] != people[3]
    assert len(bank.people[voices.OWNER_ID]["samples"]) == own_samples  # it did not sound like him: not learned

    speakers.retranscribe(store, bank, meta["id"], keep_transcript=True)  # a re-voice keeps the sides
    assert run_once(store, s, d)
    v = speakers.load_voices(store.dir(meta["id"]))
    assert v["speakers"][1]["person"] == voices.OWNER_ID and len(v["speakers"]) == 3


# ---- CAF --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("codec", ["alac", "pcm_s16le"])
def test_a_caf_is_taken_and_kept_as_m4a(tmp_path, codec):
    c, store, s, d = server(tmp_path)
    data = encode(sound(), tmp_path / "x.caf", "-c:a", codec).read_bytes()
    job = upload(c, data, name="Zoom call 2026-12-17 14.30.caf", channels="me,them")
    run_once(store, s, d)
    meta = store.read(job)
    assert meta["status"] == "done", meta.get("error")
    (heard,), _ = d.transcribe.kwargs[0]
    assert heard.suffix == ".m4a"
    kept = vault.audio_of(meta["result"])
    assert kept.suffix == ".m4a" and kept.read_bytes()[4:8] == b"ftyp"
    assert channels.levels(kept) is not None  # still stereo
    assert c.get(f"/v1/recordings/{job}/audio", headers=AUTH).headers["content-type"] == "audio/mp4"
    assert not list(store.dir(job).glob("audio*"))


def test_a_broken_caf_says_so(tmp_path):
    c, store, s, d = server(tmp_path)
    job = upload(c, b"caff" + b"\x00" * 4096, name="x.caf")
    run_once(store, s, d)
    assert "could not be read" in store.read(job)["reason"]


# ---- when it was ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,start,local,tz", [
    ("Zoom call 2026-12-17 14.30.m4a", "2026-12-17T13:30:20Z", "14:30", "UTC+01:00"),
    ("Zoom call 2026-12-17 05.30.m4a", "2026-12-17T13:30:20Z", "05:30", "America/Los_Angeles"),
    ("Zoom call 2026-12-17 19.00.m4a", "2026-12-17T13:30:20Z", "19:00", "UTC+05:30"),
    ("Zoom call 2026-12-17 13.30.m4a", "2026-12-17T13:30:20Z", "13:30", "UTC"),
])
@pytest.mark.parametrize("minutes", [7, 30, 60])
def test_the_macs_utc_start_and_local_name_give_the_zone(name, start, local, tz, minutes):
    """The app of #89 sends no key: its stamp is the start, in UTC, and the name the local time. It was dated as if the
    name were UTC, hours from the Live session of the same call, so the two stayed two meetings."""
    w = resolve(name, start, "America/Los_Angeles", duration_s=minutes * 60 + 5)
    assert (f"{w.local:%H:%M}", w.tz) == (local, tz)
    assert w.utc == datetime(2026, 12, 17, 13, 30, 20, tzinfo=timezone.utc)


def test_a_call_recordings_time_is_its_start():
    w = resolve("Zoom call 2026-12-17 14.30.m4a", "2026-12-17T14:30:20+01:00", "America/Los_Angeles",
                duration_s=3600, starts=True)
    assert w.utc == datetime(2026, 12, 17, 13, 30, 20, tzinfo=timezone.utc) and w.local == datetime(2026, 12, 17, 14, 30, 20)
    w = resolve("Zoom call 2026-12-17 14.30.m4a", "2026-12-17T13:30:20Z", "America/Los_Angeles", duration_s=3600, starts=True)
    assert w.tz == "UTC+01:00" and w.local == datetime(2026, 12, 17, 14, 30, 20)
    w = resolve("call.m4a", "2026-12-17T13:30:20Z", "America/Los_Angeles", duration_s=3600, starts=True)
    assert w.local == datetime(2026, 12, 17, 5, 30, 20)


def test_a_name_that_fits_no_zone_is_dated_as_before():
    w = resolve("Voice_261217_143000.m4a", "2026-12-17T13:37:00Z", "America/Los_Angeles", duration_s=60)
    assert w.utc == datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)


# ---- one call, one meeting --------------------------------------------------------------------------

START = datetime(2026, 12, 17, 13, 30, 20, tzinfo=timezone.utc)


def live_call(c, start="2026-12-17T13:31:00.000Z", words=(0, 60), duration=None, ident="live:1"):
    """Live as the gateway sends it: the start in UTC, the length to when the session was closed."""
    seg = [{"speaker": "them", "start": words[0], "end": words[1], "text": "we should agree on the budget"}]
    r = post(c, body(external_id=ident, started_at=start, duration_s=duration or words[1], segments=seg, event=None,
                     participants=None, summary=None))
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.mark.parametrize("keys", [{}, {"channels": "me,them", "title": "Zoom call"}], ids=["app of #89", "with the keys"])
@pytest.mark.parametrize("order", ["live first", "recording first", "both waiting"])
def test_live_and_the_recorder_make_one_meeting(tmp_path, order, keys):
    c, store, s, d = server(tmp_path)
    data = encode(sound(), tmp_path / "x.m4a", "-c:a", "aac").read_bytes()  # 1:05, in Paris
    if order != "recording first":
        lv = live_call(c, words=(0, 25), duration=4 * 3600)  # closed hours later: the Mac slept
        if order == "live first":
            run_once(store, s, d)
    rec = upload(c, data, **keys)
    if order == "recording first":
        run_once(store, s, d)
        lv = live_call(c, words=(0, 25), duration=4 * 3600)
    while run_once(store, s, d):
        pass
    assert store.read(rec)["status"] == store.read(lv)["status"] == "done"
    assert store.read(lv)["merged_into"] == rec and store.read(rec)["merged_live"] == [lv]
    assert store.read(rec)["date_source"] == ("recorded_at" if keys else "filename")
    assert store.read(rec)["meeting_utc"] == START.isoformat()
    assert [r["id"] for r in c.get("/v1/recordings", headers=AUTH).json()["recordings"]] == [rec]


@pytest.mark.parametrize("live_first", [True, False])
@pytest.mark.parametrize("start,words", [
    ("2026-12-17T13:32:00.000Z", (0, 600)),   # the next call
    ("2026-12-17T14:30:20.000Z", (0, 60)),    # an hour later: what a wrong zone would put on top of it
    ("2026-12-17T13:10:00.000Z", (0, 3600)),  # a long Live session, and a short other call taken during it
])
def test_two_different_calls_stay_two(tmp_path, live_first, start, words):
    c, store, s, d = server(tmp_path)
    data = encode(sound(), tmp_path / "x.m4a", "-c:a", "aac").read_bytes()
    add = [lambda: live_call(c, start=start, words=words), lambda: upload(c, data, channels="me,them")]
    for go in add if live_first else add[::-1]:
        go()
        run_once(store, s, d)
    rows = c.get("/v1/recordings", headers=AUTH).json()["recordings"]
    assert len(rows) == 2 and not any(r.get("merged_live") or r.get("merged_into") for r in rows)


def test_the_short_other_call_does_not_take_lives_notes_from_its_own(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)

    def job(name, at, secs, **kw):
        store.dir(name).mkdir(parents=True)
        when = datetime.fromtimestamp(START.timestamp() + at, tz=timezone.utc).isoformat()
        store.write({"id": name, "status": "done", "meeting_utc": when, "recorded_at": when, "duration_s": secs, **kw})

    job("live", 0, 3600, source="live")
    job("aside", 600, 120)
    assert merge.link_new(store, "aside") == []
    job("call", -30, 3700)
    assert merge.link_new(store, "call") == ["live"]
