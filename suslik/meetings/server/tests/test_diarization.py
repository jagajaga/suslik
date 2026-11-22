# SPDX-License-Identifier: AGPL-3.0-only
"""Scribe over-segments (low diarization threshold); our voice models merge fragments of one person."""

import json
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import config, scribe, speakers, voices
from app.jobs import JobStore
from app.main import create_app
from app.pipeline import run_once
from app.transcript import Turn, build_turns, speaker_ids

from helpers import SUMMARY, TOKEN, Counter, FakeTelegram, deps, settings
from test_voices import OWNER, SASHA, STRANGER, audio_for, embedders, note_of, run_meeting, scribe_for, setup

DIM = 16
MODELS = ("redimnet2plus", "titanet")


# --------------------------------------------------------------------------- synthetic voices


def basis(seed: int) -> np.ndarray:
    return voices.unit(np.random.default_rng(seed).normal(size=DIM))


def orthogonal(a: np.ndarray, seed: int) -> np.ndarray:
    b = np.random.default_rng(seed).normal(size=DIM)
    return voices.unit(b - (b @ a) * a)


def speaker(direction: np.ndarray, clips: int = 6, seed: int = 0, secs: float | None = None) -> dict:
    rng = np.random.default_rng(seed)
    vecs = [{m: voices.unit(direction + rng.normal(scale=0.02, size=DIM)).tolist() for m in MODELS} for _ in range(clips)]
    return {"vector": voices.mean_vector(vecs, [1.0] * clips), "clips": [voices.pack(v) for v in vecs],
            "seconds": secs if secs is not None else 5.0 * clips}


def turns_of(*seq: tuple[int, float, float]) -> list[Turn]:
    return [Turn(n, a, b, "x") for n, a, b in seq]


def apart() -> list[Turn]:
    """Speakers 1 and 2 never overlap in time (2 talks with 3 later on)."""
    return turns_of((1, 0, 5), (3, 5, 9), (1, 9, 14), (3, 14, 18), (2, 60, 65), (3, 65, 69), (2, 69, 74))


def interleaved() -> list[Turn]:
    """1 and 2 both speak all along, but each only ever answers 3."""
    return turns_of((1, 0, 5), (3, 5, 9), (2, 9, 14), (3, 14, 18), (1, 18, 23), (3, 23, 27), (2, 27, 32))


def dialogue() -> list[Turn]:
    """1 and 2 answer each other."""
    return turns_of((1, 0, 5), (2, 5, 9), (1, 9, 14), (2, 14, 18), (1, 18, 23), (2, 23, 27))


def bank_with(tmp_path, **people: np.ndarray) -> voices.VoiceBank:
    """owner=direction (the owner), anon=direction (anonymous voice), any other key: a named person."""
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    for i, (key, direction) in enumerate(sorted(people.items())):
        pid = voices.OWNER_ID if key == "owner" else bank.new_person(None if key.startswith("anon") else key)
        s = speaker(direction, clips=8, seed=100 + i)
        bank.add_sample(pid, f"telegram:{key}", s["vector"], s["seconds"], s["clips"])
    return bank


A = basis(1)
X = orthogonal(A, 2)
LIKE_A = voices.unit(0.55 * A + np.sqrt(1 - 0.55 ** 2) * orthogonal(A, 3))  # ~0.55 similar to A


# --------------------------------------------------------------------------- merge rules


def test_same_voice_in_different_parts_of_the_meeting_is_merged():
    sp = {1: speaker(A, seed=1, secs=40), 2: speaker(A, seed=2, secs=30), 3: speaker(X, seed=3)}
    res = voices.merge_speakers(sp, None, apart())
    assert res.mapping == {2: 1}
    assert res.merged[0]["reason"] == "same voice, different parts of the meeting"
    assert res.merged[0]["from"] == 2 and res.merged[0]["into"] == 1 and res.merged[0]["similarity"] > 0.9


def test_the_speaker_with_more_speech_keeps_its_number():
    sp = {1: speaker(A, seed=1, secs=10), 2: speaker(A, seed=2, secs=30), 3: speaker(X, seed=3)}
    assert voices.merge_speakers(sp, None, apart()).mapping == {1: 2}


def test_similar_voices_speaking_all_along_are_kept_apart():
    """Two similar-sounding people in one room: similarity alone is not enough."""
    sp = {1: speaker(A, seed=1), 2: speaker(A, seed=2), 3: speaker(X, seed=3)}
    res = voices.merge_speakers(sp, None, interleaved())
    assert res.mapping == {}
    assert {k["speaker"]: k["reason"] for k in res.kept}[1] == "similar voices speaking at the same time"


def test_people_who_talk_to_each_other_are_never_merged(tmp_path):
    bank = bank_with(tmp_path, owner=A)  # both even sound like the owner
    sp = {1: speaker(A, seed=1), 2: speaker(A, seed=2)}
    res = voices.merge_speakers(sp, bank, dialogue())
    assert res.mapping == {}
    assert res.kept[0]["reason"] == "they talk to each other"


def test_two_fragments_of_the_owner_are_merged_even_when_interleaved(tmp_path):
    bank = bank_with(tmp_path, owner=A, anon=X)
    sp = {1: speaker(A, seed=1), 2: speaker(A, seed=2), 3: speaker(X, seed=3)}
    res = voices.merge_speakers(sp, bank, interleaved())
    assert res.mapping == {2: 1}
    assert res.merged[0]["reason"] == "same known voice" and res.merged[0]["person"] == voices.OWNER_ID


def test_known_route_needs_some_agreement_between_the_fragments(tmp_path):
    """Both lean towards the owner, but are only ~0.36 alike: not enough even for a known voice."""
    left = voices.unit(A + 0.8 * orthogonal(A, 5))
    right = voices.unit(A - 0.8 * orthogonal(A, 5))
    bank = bank_with(tmp_path, owner=A)
    sp = {1: speaker(left, seed=1), 2: speaker(right, seed=2)}
    assert voices.known_voice(bank, sp[1])[0] == voices.known_voice(bank, sp[2])[0] == voices.OWNER_ID
    assert voices.meeting_similarity(sp[1]["clips"], sp[2]["clips"]) < voices.SAME_VOICE_KNOWN
    assert voices.merge_speakers(sp, bank, interleaved()).mapping == {}


def test_known_route_is_only_for_the_owner_and_named_people(tmp_path):
    """An anonymous voice may itself be two people the bank once confused."""
    anon = voices.merge_speakers({1: speaker(A, seed=1), 2: speaker(A, seed=2), 3: speaker(X, seed=3)},
                                 bank_with(tmp_path / "a", anon=A), interleaved())
    named = voices.merge_speakers({1: speaker(A, seed=1), 2: speaker(A, seed=2), 3: speaker(X, seed=3)},
                                  bank_with(tmp_path / "b", Sasha=A), interleaved())
    assert anon.mapping == {}
    assert named.mapping == {2: 1}


def test_a_short_interjection_is_never_merged():
    sp = {1: speaker(A, seed=1), 2: speaker(A, clips=voices.MIN_MERGE_CLIPS - 1, seed=2), 3: speaker(X, seed=3)}
    res = voices.merge_speakers(sp, None, apart())
    assert res.mapping == {}
    assert {"speaker": 2, "reason": "too little speech to compare", "clips": 2} in res.kept


def test_different_voices_are_kept():
    sp = {1: speaker(A, seed=1), 2: speaker(LIKE_A, seed=2)}
    res = voices.merge_speakers(sp, None, apart())
    assert res.mapping == {}
    assert 0.45 < res.kept[0]["similarity"] < voices.SAME_VOICE
    assert res.kept[0]["reason"] == "different voices"


def test_two_different_known_people_are_never_merged(tmp_path):
    sasha = voices.unit(A + X)  # 0.7 like the owner: the fragments are alike, but each is clearly someone else
    bank = bank_with(tmp_path, owner=A, Sasha=sasha)
    sp = {1: speaker(A, seed=1), 2: speaker(sasha, seed=2)}
    assert voices.meeting_similarity(sp[1]["clips"], sp[2]["clips"]) >= voices.SAME_VOICE
    res = voices.merge_speakers(sp, bank, apart())
    assert res.mapping == {}
    assert res.kept[0]["reason"] == "different known people"


def test_one_sounds_like_a_known_person_and_the_other_clearly_not(tmp_path):
    bank = bank_with(tmp_path, owner=A)
    a = voices.unit(A + X)          # 0.71 like the owner
    b = voices.unit(0.2 * A + X)    # 0.2 like the owner, yet 0.83 like `a`
    sp = {1: speaker(a, seed=1), 2: speaker(b, seed=2)}
    res = voices.merge_speakers(sp, bank, apart())
    assert res.mapping == {}
    assert res.kept[0]["reason"] == "the voice bank tells them apart"


def test_without_turns_nothing_is_merged_on_voice_alone():
    sp = {1: speaker(A, seed=1), 2: speaker(A, seed=2)}
    assert voices.conversation([], [1], [2]) == (0.0, 1.0)
    assert voices.merge_speakers(sp, None).mapping == {}


def test_three_fragments_end_up_as_one_speaker_deterministically():
    sp = {1: speaker(A, seed=1, secs=20), 2: speaker(A, seed=2, secs=50), 4: speaker(A, seed=4, secs=10),
          3: speaker(X, seed=3)}
    turns = turns_of((1, 0, 5), (3, 5, 9), (2, 50, 55), (3, 55, 60), (4, 100, 105), (3, 105, 110))
    first = voices.merge_speakers(sp, None, turns)
    assert first.mapping == {1: 2, 4: 2}
    assert first == voices.merge_speakers(dict(reversed(list(sp.items()))), None, turns)


# --------------------------------------------------------------------------- transcript


def test_build_turns_follows_speaker_merges():
    payload = scribe_for(("speaker_0", 3), ("speaker_1", 3), ("speaker_2", 3), ("speaker_1", 3), ("speaker_3", 3))
    payload["speaker_merges"] = {"speaker_2": "speaker_3", "speaker_3": "speaker_0"}  # chains are followed
    assert [t.speaker for t in build_turns(payload)] == [1, 2, 1, 2, 1]
    assert speaker_ids(payload) == {1: "speaker_0", 2: "speaker_1"}
    assert [t.speaker for t in build_turns(payload, apply_merges=False)] == [1, 2, 3, 2, 4]
    assert speaker_ids(payload, apply_merges=False) == {1: "speaker_0", 2: "speaker_1", 3: "speaker_2", 4: "speaker_3"}
    payload["speaker_merges"] = {"speaker_0": "speaker_1", "speaker_1": "speaker_0"}  # a loop does not hang
    assert len(build_turns(payload)) >= 1


# --------------------------------------------------------------------------- Scribe call and setting


def fake_scribe(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read())
        return httpx.Response(200, json={"text": "hi", "words": []})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_scribe_sends_the_diarization_threshold(tmp_path):
    audio = tmp_path / "a.m4a"
    audio.write_bytes(b"x")
    seen = []
    out = scribe.transcribe(audio, "k", diarization_threshold=0.1, client=fake_scribe(seen))
    assert b'name="diarization_threshold"\r\n\r\n0.1\r\n' in seen[0]
    assert out["diarization_threshold"] == 0.1
    out = scribe.transcribe(audio, "k", client=fake_scribe(seen))
    assert b"diarization_threshold" not in seen[1] and "diarization_threshold" not in out


def test_threshold_setting():
    assert config.diarization_threshold(None) == 0.10
    assert config.diarization_threshold("0.15") == 0.15
    assert config.diarization_threshold("default") is None
    with pytest.raises(RuntimeError):
        config.diarization_threshold("0.05")  # Scribe rejects anything below 0.1


# --------------------------------------------------------------------------- pipeline


def owner_split_payload():
    """Scribe called the owner speaker_0 at first and speaker_2 later; speaker_1 is someone else."""
    return scribe_for(("speaker_0", 3), ("speaker_1", 3), ("speaker_0", 3), ("speaker_1", 3), ("speaker_0", 3),
                      ("speaker_1", 3), ("speaker_2", 3), ("speaker_1", 3), ("speaker_2", 3), ("speaker_1", 3),
                      ("speaker_2", 3))


LEVELS = {"speaker_0": OWNER, "speaker_1": STRANGER, "speaker_2": OWNER}


def test_pipeline_merges_fragments_of_one_voice(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d, summ = run_meeting(tmp_path, s, store, bank, owner_split_payload(), LEVELS, "Voice_261005_152926.m4a")
    raw = json.loads((store.dir(job) / "scribe.json").read_text())
    assert raw["speaker_merges"] == {"speaker_2": "speaker_0"}
    v = speakers.load_voices(store.dir(job))
    assert sorted(v["speakers"]) == [1, 2]
    assert v["speakers"][1]["person"] == voices.OWNER_ID and v["speakers"][1]["seconds"] == 18.0
    assert [(m["from"], m["into"], m["reason"]) for m in v["merged_speakers"]] == [
        ("speaker_2", "speaker_0", "same known voice")]
    text = summ.kwargs[0][0][0]
    assert "Speaker 3" not in text and text.count("Robin:") == 6
    note = note_of(store, job).read_text()
    assert "speaker_3" not in note and 'speaker_1: "Robin"' in note
    # the bank learned one sample for the merged speaker, under its final number
    assert [x["source"] for x in bank.people[voices.OWNER_ID]["samples"] if x["source"].startswith("meeting:")] == [
        f"meeting:{job}:1"]


def test_retranscribe_redoes_a_meeting_in_place_without_telegram(tmp_path):
    s, store, bank = setup(tmp_path)
    first = scribe_for(("speaker_0", 6), ("speaker_1", 5), ("speaker_0", 4))
    tg = FakeTelegram()
    job, _, _ = run_meeting(tmp_path, s, store, bank, first, {"speaker_0": OWNER, "speaker_1": STRANGER},
                            "Voice_261005_152926.m4a", tg=tg)
    sent = list(tg.calls)
    note_path = note_of(store, job)
    audio = Path(json.loads((store.dir(job) / "vault.json").read_text())["audio"])

    meta = speakers.retranscribe(store, bank, job)
    assert meta["status"] == "queued" and meta["retranscribe"]
    d = store.dir(job)
    assert (d / "scribe.prev.json").exists() and not (d / "voices.json").exists() and not (d / "summary.json").exists()
    assert not any(x["source"].startswith(f"meeting:{job}:") for p in bank.people.values() for x in p["samples"])

    second = scribe_for(("speaker_0", 4), ("speaker_1", 4), ("speaker_2", 4), ("speaker_0", 4), ("speaker_2", 4))
    transcribe = Counter(second)
    dd = deps(transcribe=transcribe, summarize=Counter({**SUMMARY, "description": "Новое описание.", "speakers": []}),
              telegram=tg)
    dd.embedders, dd.bank = embedders(), bank
    dd.load_audio = lambda p, *a, **k: audio_for({"speaker_0": OWNER, "speaker_1": STRANGER, "speaker_2": SASHA}, second)
    assert run_once(store, s, dd)
    meta = store.read(job)
    assert meta["status"] == "done" and meta.get("retranscribe") is None and meta["retranscribed_at"]
    assert transcribe.kwargs[0][0][0] == audio  # the vault copy: the upload was deleted long ago
    assert tg.calls == sent                     # nothing new on Telegram
    note = note_of(store, job)
    assert note == note_path                    # same title, same files
    text = note.read_text()
    assert "speakers: 3" in text and "Новое описание." in text and "Обсудили бюджет." not in text  # all of it redone
    assert 'speaker_3: ""' in text and "**[00:00:08] Speaker 3:**" in text
    assert sorted(p.name for p in note.parent.iterdir()) == sorted(note_path.stem + e for e in (".m4a", ".md", ".pdf"))
    v = speakers.load_voices(d)
    assert v["written"] == {1: "Robin", 2: "", 3: ""} and v["note_mtime"] == note.stat().st_mtime
    assert speakers.sync_notes(store, s, bank, lambda m, p: Path(p).write_bytes(b"%PDF")) == []


def test_revoice_merges_an_old_meeting_without_transcribing_again(tmp_path):
    """An old meeting transcribed before the merge step existed: re-voicing folds the split owner back."""
    s, store, bank = setup(tmp_path)
    old = owner_split_payload()
    job, _, _ = run_meeting(tmp_path, s, store, bank, old, LEVELS, "Voice_261005_152926.m4a")
    d = store.dir(job)
    # pretend it predates the merge step: three speakers in the note and no merge recorded
    raw = json.loads((d / "scribe.json").read_text())
    raw.pop("speaker_merges", None)
    (d / "scribe.json").write_text(json.dumps(raw))
    before = (d / "scribe.json").read_text()

    meta = speakers.retranscribe(store, bank, job, keep_transcript=True)
    assert meta["status"] == "queued" and (d / "scribe.json").read_text() == before
    assert not (d / "scribe.prev.json").exists() and not (d / "voices.json").exists() and not (d / "summary.json").exists()

    transcribe = Counter(scribe_for(("speaker_0", 1)))
    dd = deps(transcribe=transcribe, summarize=Counter(SUMMARY), telegram=FakeTelegram())
    dd.embedders, dd.bank = embedders(), bank
    dd.load_audio = lambda p, *a, **k: audio_for(LEVELS, raw)
    assert run_once(store, s, dd)
    assert transcribe.kwargs == []                     # ElevenLabs was not called
    assert json.loads((d / "scribe.json").read_text())["speaker_merges"] == {"speaker_2": "speaker_0"}
    assert sorted(speakers.load_voices(d)["speakers"]) == [1, 2]
    assert "speaker_3" not in note_of(store, job).read_text()


def test_revoice_api(tmp_path):
    s = settings(tmp_path)
    app = create_app(s, start_worker=False)
    c = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    store: JobStore = app.state.store
    assert c.post("/v1/recordings/20261009-000000-deadbeef/revoice", headers=auth).status_code == 404
    staged = tmp_path / "x.part"
    staged.write_bytes(b"a" * 2000)
    meta, _ = store.create(sha256="0" * 64, staged_audio=staged, filename="a.m4a", size=2000, recorded_at=None)
    job = meta["id"]
    vault_audio = tmp_path / "vault.m4a"
    vault_audio.write_bytes(b"a")
    (store.dir(job) / "vault.json").write_text(json.dumps({"audio": str(vault_audio), "note": str(tmp_path / "n.md")}))
    (store.dir(job) / "scribe.json").write_text('{"words": []}')
    store.update(job, status="done")
    assert c.post(f"/v1/recordings/{job}/revoice").status_code == 401
    r = c.post(f"/v1/recordings/{job}/revoice", headers=auth)
    assert r.status_code == 202 and r.json()["status"] == "queued", r.text
    assert (store.dir(job) / "scribe.json").read_text() == '{"words": []}'


def test_retranscribe_keeps_a_name_known_only_from_this_meeting(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    speakers.name_speaker(store, s, bank, job, 2, "Sasha", lambda m, dest: Path(dest).write_bytes(b"%PDF"))
    sasha = bank.find_by_name("Sasha")
    speakers.retranscribe(store, bank, job)
    assert [x["source"] for x in bank.people[sasha]["samples"]] == [f"retranscribed:{job}:2"]
    assert not [x for x in bank.people[voices.OWNER_ID]["samples"] if job in x["source"]]


def test_retranscribe_api(tmp_path):
    s = settings(tmp_path)
    app = create_app(s, start_worker=False)
    c = TestClient(app)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    store: JobStore = app.state.store
    assert c.post("/v1/recordings/20261009-000000-deadbeef/retranscribe", headers=auth).status_code == 404
    staged = tmp_path / "x.part"
    staged.write_bytes(b"a" * 2000)
    meta, _ = store.create(sha256="0" * 64, staged_audio=staged, filename="a.m4a", size=2000, recorded_at=None)
    job = meta["id"]
    assert c.post(f"/v1/recordings/{job}/retranscribe", headers=auth).status_code == 404  # not processed yet
    with pytest.raises(ValueError, match="queued, not done"):
        speakers.retranscribe(store, None, job)
    vault_audio = tmp_path / "vault.m4a"
    vault_audio.write_bytes(b"a")
    (store.dir(job) / "vault.json").write_text(json.dumps({"audio": str(vault_audio), "note": str(tmp_path / "n.md")}))
    (store.dir(job) / "scribe.json").write_text("{}")
    store.update(job, status="done")
    assert c.post(f"/v1/recordings/{job}/retranscribe").status_code == 401
    r = c.post(f"/v1/recordings/{job}/retranscribe", headers=auth)
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued" and r.json()["diarization_threshold"] == 0.10
    vault_audio.unlink()
    store.update(job, status="done")
    r = c.post(f"/v1/recordings/{job}/retranscribe", headers=auth)
    assert r.status_code == 409 and "not in the vault" in r.text


def test_most_similar_pair_is_merged_first():
    """1 and 3 are one voice; 2 only sounds like them and talks with 3. Merging 1+2 first would be wrong."""
    like = voices.unit(0.65 * A + np.sqrt(1 - 0.65 ** 2) * orthogonal(A, 7))
    sp = {1: speaker(A, seed=1, secs=40), 2: speaker(like, seed=2, secs=30), 3: speaker(A, seed=3, secs=30)}
    turns = turns_of((1, 0, 5), (2, 50, 55), (3, 55, 60), (2, 60, 65), (3, 65, 70), (2, 70, 75))
    assert voices.merge_speakers(sp, None, turns).mapping == {3: 1}


def test_known_voice_needs_a_learn_level_score_and_a_clear_margin(tmp_path):
    near = voices.unit(A + 0.15 * X)  # a second person almost like the owner
    assert voices.known_voice(bank_with(tmp_path / "a", owner=A), speaker(A, seed=1))[0] == voices.OWNER_ID
    assert voices.known_voice(bank_with(tmp_path / "b", owner=A, anon=near), speaker(A, seed=1))[0] is None
    weak = voices.unit(A + 1.5 * X)  # 0.55 like the owner: plausible, not confident
    pid, sc = voices.known_voice(bank_with(tmp_path / "c", owner=A), speaker(weak, seed=1))
    assert pid is None and 0.5 < sc < voices.LEARN_THRESHOLD
