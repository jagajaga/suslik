# SPDX-License-Identifier: AGPL-3.0-only
import shutil
import time as _time
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import asking, speakers, voices
from app.main import create_app

from helpers import TOKEN
from test_voices import OWNER, PETR, SASHA, STRANGER, fake_pdf, note_of, run_meeting, scribe_for, setup

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def at(hour, day=12):
    return datetime(2026, 10, day, hour, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()


class FakeTG:
    def __init__(self):
        self.voices = []

    def send_voice(self, path, *, caption):
        self.voices.append((Path(path).read_bytes(), caption))


def fake_builder(clips, dest):
    Path(dest).write_bytes(b"OggS" + repr([(str(c.audio), round(c.start, 1), round(c.duration, 1)) for c in clips]).encode())
    return Path(dest)


def meetings(tmp_path, n_petr=2, petr_secs=12):
    s, store, bank = setup(tmp_path)
    s = s.__class__(**{**s.__dict__, "meeting_tz": "America/New_York"})
    jobs = []
    for i in range(n_petr):
        p = scribe_for(("speaker_0", 6), ("speaker_1", petr_secs), ("speaker_0", 4), ("speaker_1", 5))
        job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR},
                                f"Voice_2610{10 + i:02d}_100000.m4a")
        jobs.append(job)
    return s, store, bank, jobs


def test_pacing_rules():
    state = {"asked": {}, "sent": [], "open": None}
    assert asking.may_ask(state, at(10), "America/New_York")
    assert not asking.may_ask(state, at(23), "America/New_York") and not asking.may_ask(state, at(7), "America/New_York")
    assert not asking.may_ask({**state, "open": {"pid": "x", "at": at(9)}}, at(12), "America/New_York")
    assert not asking.may_ask({**state, "open": {"pid": "x", "at": at(18, day=11)}}, at(12), "America/New_York")  # 18 h ago
    assert asking.may_ask({**state, "open": {"pid": "x", "at": at(9, day=10)}}, at(12), "America/New_York")
    assert not asking.may_ask({**state, "sent": [at(9), at(10), at(11)]}, at(12), "America/New_York")


def test_asks_about_recurring_unknown_voice_with_clips_from_different_meetings(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    tg = FakeTG()
    sp = s.data_dir / "voices" / "questions.json"
    assert asking.ask(store, s, bank, tg, sp, at(11), fake_builder) == pid
    audio, cap = tg.voices[0]
    assert cap.startswith(f"🗣 Who is this? — {bank.anon_label(pid)}, heard in 2 meetings")
    assert cap.rstrip().endswith(f"ref: {pid}") and "“me”" in cap and len(cap) <= 1024
    assert "Oct 11" in cap and "Oct 10" in cap  # one clip from each meeting first
    played = eval(audio[4:].decode())
    assert len(played) == 3 and len({a for a, _, _ in played}) == 2 and max(d for _, _, d in played) <= asking.CLIP_MAX_S
    # an open question holds the next one back; the same voice is not asked again
    assert asking.ask(store, s, bank, tg, sp, at(12), fake_builder) is None
    asking.answered(sp, pid)
    assert asking.ask(store, s, bank, tg, sp, at(13), fake_builder) is None and len(tg.voices) == 1


def test_never_asks_about_known_or_barely_heard_voices(tmp_path):
    s, store, bank, jobs = meetings(tmp_path, n_petr=1, petr_secs=3)  # Petr speaks ~8 s in total
    tg = FakeTG()
    assert asking.ask(store, s, bank, tg, s.data_dir / "q.json", at(11), fake_builder) is None
    assert tg.voices == []


def test_naming_through_api_relabels_every_meeting(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf, d.build_voice = bank, {"x": None}, fake_pdf, fake_builder
    c = TestClient(create_app(s, d, start_worker=False))
    sp = s.data_dir / "voices" / "questions.json"
    asking.ask(store, s, bank, FakeTG(), sp, at(11), fake_builder)

    unknown = c.get("/v1/voices/unknown", headers=AUTH).json()["voices"]
    assert [v["id"] for v in unknown] == [pid] and unknown[0]["meetings"] == 2
    assert c.get(f"/v1/voices/{pid}/sample", headers=AUTH).content.startswith(b"OggS")

    r = c.post(f"/v1/voices/{pid}/name", json={"name": "Petr"}, headers=AUTH)
    assert r.status_code == 200 and r.json() == {"person": pid, "name": "Petr", "meetings": 2, "merged_into": None, "relabelled": 2}
    for job in jobs:
        assert note_of(store, job).name.endswith("— Petr.md")
        assert "**[00:00:06] Petr:**" in note_of(store, job).read_text()
    assert asking.load_state(sp)["open"] is None
    assert c.get("/v1/voices/unknown", headers=AUTH).json()["voices"] == []
    names = {v["label"] for v in c.get("/v1/voices", headers=AUTH).json()["voices"]}
    assert {"Robin", "Petr"} <= names

    detail = c.get(f"/v1/recordings/{jobs[0]}/detail", headers=AUTH).json()
    assert [(p["speaker"], p["label"], p["named"]) for p in detail["speakers"]] == [(1, "Robin", True), (2, "Petr", True)]
    assert detail["turns"][1] == {"speaker": 2, "start": 6.0, "end": 18.0, "text": "word2", "w0": 2, "w1": 2}
    assert detail["summary"]["title"] and detail["audio"] == f"/v1/recordings/{jobs[0]}/audio"
    part = c.get(detail["audio"], headers={**AUTH, "Range": "bytes=0-9"})
    assert part.status_code == 206 and len(part.content) == 10

    assert c.post(f"/v1/voices/{pid}/name", json={"name": ""}, headers=AUTH).status_code == 400
    assert c.post(f"/v1/voices/{pid}/name", json={"name": "x" * 81}, headers=AUTH).status_code == 400
    assert c.post("/v1/voices/voice-9999/name", json={"name": "X"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/voices/{pid}/name", json={"name": "Y"}).status_code == 401


def test_answer_me_merges_into_owner_and_skip_silences(tmp_path):
    s, store, bank, jobs = meetings(tmp_path, n_petr=1)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    c = TestClient(create_app(s, d, start_worker=False))
    r = c.post(f"/v1/voices/{pid}/name", json={"name": "me"}, headers=AUTH).json()
    assert r["person"] == voices.OWNER_ID and r["merged_into"] == voices.OWNER_ID and pid not in bank.people
    assert "**[00:00:06] Robin:**" in note_of(store, jobs[0]).read_text()

    # a new unknown voice, skipped
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261020_100000.m4a")
    sasha = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    assert [v["id"] for v in c.get("/v1/voices/unknown", headers=AUTH).json()["voices"]] == [sasha]  # askable before skip
    assert c.post(f"/v1/voices/{sasha}/skip", headers=AUTH).json() == {"skipped": sasha}
    assert asking.ask(store, s, bank, FakeTG(), s.data_dir / "q.json", at(11, day=21), fake_builder) is None
    assert c.get("/v1/voices/unknown", headers=AUTH).json()["voices"] == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_real_clip_stitching(tmp_path):
    src = tmp_path / "m.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=30", str(src)], check=True)
    clips = [asking.Clip(src, 2, 5, "a", "t", datetime(2026, 10, 5)), asking.Clip(src, 20, 4, "b", "t", datetime(2026, 10, 5))]
    out = asking.build_voice(clips, tmp_path / "q.ogg")
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)],
                               capture_output=True, text=True).stdout)
    assert out.read_bytes()[:4] == b"OggS" and 10.0 <= dur <= 11.0  # 5 + 4 s of audio + two 0.7 s gaps


def test_app_names_and_corrects_one_speaker_in_one_meeting(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    c = TestClient(create_app(s, d, start_worker=False))
    r = c.post(f"/v1/recordings/{jobs[0]}/speakers/2/name", json={"name": "Petr"}, headers=AUTH).json()
    assert r["name"] == "Petr" and r["relabelled"] == 2   # both meetings rewritten before the answer
    # the voice is the same person in the other meeting, so it is relabelled there too
    assert note_of(store, jobs[1]).name.endswith("— Petr.md")
    detail = c.get(f"/v1/recordings/{jobs[1]}/detail", headers=AUTH).json()
    assert [p["label"] for p in detail["speakers"]] == ["Robin", "Petr"]
    # correcting just this meeting: it was actually Sasha here
    c.post(f"/v1/recordings/{jobs[0]}/speakers/2/name", json={"name": "Sasha"}, headers=AUTH)
    assert note_of(store, jobs[0]).name.endswith("— Sasha.md") and note_of(store, jobs[1]).name.endswith("— Petr.md")
    assert 'speaker_2: "Sasha"' in note_of(store, jobs[0]).read_text()
    # an Obsidian sync afterwards sees no pending edits
    assert speakers.sync_notes(store, s, bank, fake_pdf) == []
    assert c.post(f"/v1/recordings/{jobs[0]}/speakers/2/name", json={"name": "me"}, headers=AUTH).json()["name"] == "Robin"
    assert c.post("/v1/recordings/nope-0000/speakers/2/name", json={"name": "X"}, headers=AUTH).status_code == 404


def test_read_endpoints_answer_while_the_worker_holds_the_voice_lock(tmp_path):
    import threading
    import time as _t
    s, store, bank, jobs = meetings(tmp_path)
    d = __import__("helpers").deps()
    d.bank, d.embedders = bank, {"x": None}
    c = TestClient(create_app(s, d, start_worker=False))
    held, release = threading.Event(), threading.Event()

    def worker():
        with speakers.VOICE_LOCK:
            held.set()
            release.wait(10)
    t = threading.Thread(target=worker)
    t.start()
    held.wait()
    try:
        start = _t.time()
        assert len(c.get("/v1/voices/unknown", headers=AUTH).json()["voices"]) == 1
        assert c.get("/v1/voices", headers=AUTH).status_code == 200
        assert c.get(f"/v1/recordings/{jobs[0]}/detail", headers=AUTH).status_code == 200
        assert _t.time() - start < 3
    finally:
        release.set()
        t.join()


def test_voice_index_is_one_pass(tmp_path, monkeypatch):
    s, store, bank, jobs = meetings(tmp_path)
    reads = []
    real = speakers.load_voices
    monkeypatch.setattr(speakers, "load_voices", lambda d: reads.append(d) or real(d))
    idx = asking.voice_index(store)
    assert len(reads) <= len(list(store.jobs.iterdir())) and len(set(reads)) == len(reads)
    pid = next(iter(p for p in idx if p != voices.OWNER_ID))
    assert len(idx[pid]["jobs"]) == 2 and idx[pid]["seconds"] > 20
    reads.clear()
    assert asking.voice_index(store) == idx and reads == []  # unchanged meetings are not parsed again
    v = speakers.load_voices(store.dir(jobs[0]))
    for sp in v["speakers"].values():
        if sp.get("person") == pid:
            sp["person"] = None
    speakers.save_voices(store.dir(jobs[0]), v)
    reads.clear()
    after = asking.voice_index(store)
    assert [d.name for d in reads] == [jobs[0]] and len(after.get(pid, {"jobs": ()})["jobs"]) < 2


class VoiceForbiddenTG:
    """Like the owner's Telegram: voice messages from the bot are refused by privacy settings."""

    def __init__(self, audio_ok=True):
        self.calls, self.audio_ok = [], audio_ok

    def send_voice(self, path, *, caption):
        from app.telegram import TelegramError
        self.calls.append(("voice", caption))
        raise TelegramError("sendVoice: 400 Bad Request: VOICE_MESSAGES_FORBIDDEN")

    def send_audio(self, path, *, caption, title, duration_s, performer="Meeting", mime=None):
        from app.telegram import TelegramError
        self.calls.append(("audio", caption, title, performer, mime, duration_s))
        if not self.audio_ok:
            raise TelegramError("sendAudio: 400 Bad Request: something else")

    def send_document(self, path, *, caption, mime="application/pdf"):
        self.calls.append(("document", caption, mime))


def test_voice_forbidden_falls_back_to_audio_and_is_remembered(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    tg, sp = VoiceForbiddenTG(), s.data_dir / "voices" / "questions.json"
    assert asking.ask(store, s, bank, tg, sp, at(11), fake_builder) == pid
    kind, cap, title, performer, mime, length = tg.calls[1]
    assert [c[0] for c in tg.calls] == ["voice", "audio"]
    assert kind == "audio" and title == f"Who is this? — {bank.anon_label(pid)}" and performer == "Suslik meetings"
    assert mime == "audio/ogg" and 0 < length <= 3 * (asking.CLIP_MAX_S + asking.GAP_S)
    assert cap == tg.calls[0][1] and cap.rstrip().endswith(f"ref: {pid}")  # the bot's reply handling still works
    state = asking.load_state(sp)
    assert state["voice_forbidden_at"] == at(11) and state["open"]["pid"] == pid and state["asked"][pid] == at(11)
    # the next question goes straight to sendAudio, without trying a voice message first
    tg.calls.clear()
    state.update(open=None, asked={})
    asking.save_state(sp, state)
    assert asking.ask(store, s, bank, tg, sp, at(15), fake_builder) == pid
    assert [c[0] for c in tg.calls] == ["audio"]
    # a month later voice is tried once more (the owner may have changed the setting)
    tg.calls.clear()
    state = asking.load_state(sp)
    state.update(open=None, asked={}, sent=[])
    asking.save_state(sp, state)
    assert asking.ask(store, s, bank, tg, sp, at(11) + asking.VOICE_REPROBE_S + 3600, fake_builder) == pid
    assert [c[0] for c in tg.calls] == ["voice", "audio"]


def test_audio_refused_too_sends_a_document(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    tg, sp = VoiceForbiddenTG(audio_ok=False), s.data_dir / "voices" / "questions.json"
    assert asking.ask(store, s, bank, tg, sp, at(11), fake_builder) == pid
    assert [c[0] for c in tg.calls] == ["voice", "audio", "document"]
    assert tg.calls[2][2] == "audio/ogg" and tg.calls[2][1].rstrip().endswith(f"ref: {pid}")


class DownTG(FakeTG):
    def send_voice(self, path, *, caption):
        from app.telegram import TelegramError
        self.voices.append(caption)
        raise TelegramError("sendVoice: 502 Bad Gateway")


def test_send_failure_backs_off_instead_of_retrying_every_tick(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    tg, sp = DownTG(), s.data_dir / "voices" / "questions.json"
    assert asking.ask(store, s, bank, tg, sp, at(11), fake_builder) is None  # logged, not raised
    assert len(tg.voices) == 1
    for minutes in (15, 30, 45):  # the pipeline's 15-minute ticks
        assert asking.ask(store, s, bank, tg, sp, at(11) + minutes * 60, fake_builder) is None
    assert len(tg.voices) == 1
    assert asking.ask(store, s, bank, tg, sp, at(11) + asking.SEND_BACKOFF_S[0] + 1, fake_builder) is None
    assert len(tg.voices) == 2 and asking.load_state(sp)["send_failed"]["count"] == 2
    # the second failure waits longer; a later success clears it
    assert asking.ask(store, s, bank, tg, sp, at(11) + asking.SEND_BACKOFF_S[0] + 2 * 3600, fake_builder) is None
    assert len(tg.voices) == 2
    ok = FakeTG()
    pid = asking.ask(store, s, bank, ok, sp, at(11) + asking.SEND_BACKOFF_S[0] + asking.SEND_BACKOFF_S[1] + 2, fake_builder)
    assert pid and len(ok.voices) == 1 and "send_failed" not in asking.load_state(sp)


def test_real_telegram_client_sends_audio_with_title_and_performer(tmp_path):
    import httpx
    from app.telegram import Telegram, TelegramError, voice_forbidden
    seen = []

    def handler(request):
        seen.append((request.url.path.rsplit("/", 1)[-1], request.content))
        if request.url.path.endswith("sendVoice"):
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: VOICE_MESSAGES_FORBIDDEN"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    tg = Telegram("T", "42", client=httpx.Client(transport=httpx.MockTransport(handler)))
    f = tmp_path / "voice-0007.ogg"
    f.write_bytes(b"OggS....")
    with pytest.raises(TelegramError) as e:
        tg.send_voice(f, caption="c")
    assert voice_forbidden(e.value)
    state = {}
    assert asking.send_question(tg, state, f, "cap\nref: voice-0007", "Who is this? — voice #7", 12.3, 100.0) == "audio"
    method, body = seen[-1]
    assert method == "sendAudio" and b"Suslik meetings" in body and b"Who is this? \xe2\x80\x94 voice #7" in body
    assert b"ref: voice-0007" in body and b"audio/ogg" in body and state["voice_forbidden_at"] == 100.0


def test_unknown_voices_list_is_cached_until_something_it_reads_changes(tmp_path, monkeypatch):
    """The People tab: computing the list scores every voice against everyone (seconds on real data), so a
    repeat request is served from cache - but never stale: any naming, meeting change or snooze shows up."""
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    d = __import__("helpers").deps()
    d.bank, d.embedders = bank, {"x": None}
    c = TestClient(create_app(s, d, start_worker=False))
    computed = []
    real = asking.candidates
    monkeypatch.setattr(asking, "candidates", lambda *a, **k: computed.append(1) or real(*a, **k))
    ids = lambda: [v["id"] for v in c.get("/v1/voices/unknown", headers=AUTH).json()["voices"]]

    assert ids() == [pid] and ids() == [pid] and len(computed) == 1  # the repeat came from cache
    bank.people[pid]["name"] = "Petr"  # named outside a request (the worker, Telegram)
    assert ids() == [] and len(computed) == 2
    bank.people[pid]["name"] = None
    assert ids() == [pid]
    bank.people[pid]["skip_until"] = _time.time() + 0.3  # snoozed: gone, and back once the snooze ends
    assert ids() == []
    _time.sleep(0.4)
    assert ids() == [pid]
    n = len(computed)
    v = speakers.load_voices(store.dir(jobs[0]))  # a meeting changed on disk: its speaker is someone else now
    for sp in v["speakers"].values():
        if sp.get("person") == pid:
            sp["person"] = None
    speakers.save_voices(store.dir(jobs[0]), v)
    # one meeting is too little speech to ask about: the list empties, recomputed exactly once
    assert ids() == [] and ids() == [] and len(computed) == n + 1
