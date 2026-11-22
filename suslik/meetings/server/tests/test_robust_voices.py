# SPDX-License-Identifier: AGPL-3.0-only
import json
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from app import asking, speakers, suggest, voices
from app.jobs import JobStore
from app.main import create_app
from app.pipeline import housekeeping

from helpers import TOKEN, SUMMARY
from test_voices import (DIM, OWNER, PETR, SASHA, STRANGER, SR, embedders, fake_pdf, note_of, run_meeting,
                         scribe_for, setup)

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def vec(level, models=None):
    return voices.embed_all(np.full(SR * 4, level, dtype=np.float32), models or embedders())


def info(level, models=None, n_clips=3):
    e = models or embedders()
    clips = [voices.pack(voices.embed_all(np.full(SR * 4, level, dtype=np.float32), e)) for _ in range(n_clips)]
    return {"vector": vec(level, e), "clips": clips, "seconds": 12.0}


def test_cross_condition_voice_matches_through_nearest_clips(tmp_path):
    """Owner enrolled in four very different conditions; averaging them would blur them all."""
    e = embedders()
    bank = voices.VoiceBank(tmp_path / "b.json", "Robin")
    conditions = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]  # quiet, street, whisper, loud, car, phone - each its own direction
    for i, level in enumerate(conditions):
        x = info(level, e)
        bank.add_sample(voices.OWNER_ID, f"telegram:n{i}.ogg", x["vector"], 10, x["clips"], confirmed=True)
    q = info(0.6, e)  # a new whispered recording
    centroid_score = voices.score(q["vector"], voices.mean_vector(
        [s["vector"] for s in bank.people["owner"]["samples"]], [1] * 6))
    assert centroid_score < voices.MATCH_THRESHOLD           # the old method misses it
    m = bank.match(q)
    assert m and m.person == voices.OWNER_ID and m.score > 0.9  # nearest clips find it


def test_duplicate_cascade_is_merged_not_blocked(tmp_path):
    bank = voices.VoiceBank(tmp_path / "b.json", "Robin")
    e = embedders()
    x = info(OWNER, e)
    bank.add_sample(voices.OWNER_ID, "telegram:a.ogg", x["vector"], 10, x["clips"], confirmed=True)
    dup = bank.new_person()  # an earlier miss left a duplicate of the owner
    y = info(OWNER, e)
    bank.add_sample(dup, "meeting:j0:2", y["vector"], 10, y["clips"])
    m = bank.match(info(OWNER, e))
    assert m and m.person == voices.OWNER_ID
    assert dup not in bank.people and bank.merged == [(dup, voices.OWNER_ID)]
    assert bank.resolve_id(dup) == voices.OWNER_ID


def test_split_sample_stays_apart_through_consolidation(tmp_path):
    bank = voices.VoiceBank(tmp_path / "b.json", "Robin")
    e = embedders()
    p = bank.new_person("Sasha")
    for i in range(2):
        x = info(SASHA, e)
        bank.add_sample(p, f"meeting:j{i}:1", x["vector"], 10, x["clips"])
    new = bank.split("meeting:j1:1")
    assert [s["source"] for s in bank.people[p]["samples"]] == ["meeting:j0:1"]
    assert voices.consolidate(bank) == []          # same voice, but the user said "not her"
    assert p in bank.people[new]["not"] and new in bank.people[p]["not"]


def test_api_merge_split_and_voice_detail(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job1, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    job2, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261006_101500.m4a")
    sasha = speakers.load_voices(store.dir(job1))["speakers"][2]["person"]
    petr = speakers.load_voices(store.dir(job2))["speakers"][2]["person"]
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    d.build_voice = lambda clips, dest: (Path(dest).write_bytes(b"OggS" + str(len(clips)).encode()), Path(dest))[1]
    c = TestClient(create_app(s, d, start_worker=False))

    detail = c.get(f"/v1/voices/{sasha}", headers=AUTH).json()
    assert detail["samples"][0]["source"] == f"meeting:{job1}:2" and detail["samples"][0]["title"]
    assert c.get(f"/v1/recordings/{job1}/speakers/2/sample", headers=AUTH).content.startswith(b"OggS")

    c.post(f"/v1/voices/{sasha}/name", json={"name": "Sasha"}, headers=AUTH)
    r = c.post(f"/v1/voices/{petr}/merge", json={"into": sasha}, headers=AUTH).json()
    assert r == {"person": sasha, "name": "Sasha", "meetings": 2, "relabelled": 2}
    assert note_of(store, job2).name.endswith("— Sasha.md")
    # an old Telegram question about the merged voice still resolves
    assert c.get(f"/v1/voices/{petr}", headers=AUTH).json()["id"] == sasha

    r = c.post("/v1/voices/split", json={"source": f"meeting:{job2}:2"}, headers=AUTH).json()
    assert r["from"] == sasha and r["person"] != sasha and r["relabelled"] == 2
    assert not note_of(store, job2).name.endswith("— Sasha.md")
    assert speakers.load_voices(store.dir(job2))["speakers"][2]["person"] == r["person"]
    assert c.post("/v1/voices/split", json={"source": "meeting:nope:1"}, headers=AUTH).status_code == 404


def test_suggestions_pool_conversation_guesses_and_owner_aliases(tmp_path):
    s, store, bank = setup(tmp_path)
    bank.people[voices.OWNER_ID]["aliases"] = ["Робин", "Роб"]
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    jobs = []
    for i, guess in enumerate(["Георгий", "Georgiy", "Жора"]):
        summary = {**SUMMARY, "speakers": [{"speaker": 2, "name": guess, "role": "", "evidence": f"«{guess}, привет»"}]}
        job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR},
                                f"Voice_2610{10 + i:02d}_100000.m4a", summary=summary)
        jobs.append(job)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    sug = suggest.suggest(store, bank, pid)
    assert sug[0].name in ("Георгий", "Georgiy") and sug[0].meetings == 2 and sug[0].confidence == "high"
    assert any(x.name == "Жора" and x.meetings == 1 for x in sug)
    assert suggest.describe(sug[0], "Robin").startswith("Probably ")

    # a guess that is one of the owner's aliases points at the owner
    summary = {**SUMMARY, "speakers": [{"speaker": 2, "name": "Роб", "role": "", "evidence": "«Роб, ты где?»"}]}
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": SASHA, "speaker_1": STRANGER},
                            "Voice_261020_100000.m4a", summary=summary)
    other = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    top = suggest.suggest(store, bank, other)[0]
    assert top.person == voices.OWNER_ID and suggest.describe(top, "Robin").endswith("you in 1 meeting") is False
    assert "you" in suggest.describe(top, "Robin")


def test_question_caption_offers_the_suggestion(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    summary = {**SUMMARY, "speakers": [{"speaker": 2, "name": "George", "role": "", "evidence": "«Thanks, George»"}]}
    for i in range(2):
        run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR},
                    f"Voice_2610{10 + i:02d}_100000.m4a", summary=summary)
    pid = next(pp for pp, d in bank.people.items() if not d.get("name"))
    hints = suggest.suggest(store, bank, pid, limit=1)
    cap = asking.caption(bank, pid, asking.pick_clips(store, pid), 2, hints)
    assert "💡 Probably George — named George in 2 meetings" in cap
    assert cap.endswith(f"ref: {pid}\nsuggest: George") and "“yes”" in cap and len(cap) <= 1024


def test_norm_and_same_name():
    assert suggest.norm("Алексей") == suggest.norm("Aleksey") == suggest.norm("aleksei")
    assert suggest.same_name("Джордан Пател", "Джордан")
    assert not suggest.same_name("Саша", "Маша")
    assert not suggest.same_name("Al", "Alexander")


def test_migration_rebuilds_a_fragmented_bank(tmp_path):
    """A v1 bank where the owner was split into duplicates gets clip voiceprints, then is rebuilt."""
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    jobs = [run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA},
                        f"Voice_2610{10 + i:02d}_100000.m4a")[0] for i in range(3)]
    sasha = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    bank.people[sasha]["name"] = "Sasha"  # the user named her
    # simulate the old cascade: the owner's speech in meeting 3 landed in a duplicate, and nothing has clips
    v3 = speakers.load_voices(store.dir(jobs[2]))
    dup = bank.new_person()
    bank.add_sample(dup, f"meeting:{jobs[2]}:1", v3["speakers"][1]["vector"], 10)
    v3["speakers"][1]["person"] = dup
    speakers.save_voices(store.dir(jobs[2]), v3)
    for job in jobs:
        v = speakers.load_voices(store.dir(job))
        for sp in v["speakers"].values():
            sp.pop("clips", None)
        speakers.save_voices(store.dir(job), v)
    for p_ in bank.people.values():
        for smp in p_["samples"]:
            smp.pop("clips", None)
    bank.version = 1
    bank.save()

    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, embedders(), fake_pdf
    levels = {"speaker_0": OWNER, "speaker_1": SASHA}
    d.load_audio = lambda *a, **k: __import__("test_voices").audio_for(levels, p)
    state = {}
    for _ in range(5):
        housekeeping(store, s, d, state, 0)
    assert bank.version == 2 and not speakers.jobs_missing_clips(store)
    for job in jobs:
        v = speakers.load_voices(store.dir(job))
        assert v["speakers"][1]["person"] == voices.OWNER_ID and v["speakers"][2]["person"] == sasha
        assert "**[00:00:00] Robin:**" in note_of(store, job).read_text()
    assert bank.resolve_id(dup) == voices.OWNER_ID
    assert bank.name(sasha) == "Sasha"
