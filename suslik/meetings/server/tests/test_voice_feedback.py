# SPDX-License-Identifier: AGPL-3.0-only
"""Learning from "this is X / this is not X": negatives, trust, cleaning, informative questions, eval."""

import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import asking, speakers, suggest, voice_eval, voices
from app.main import create_app

from helpers import TOKEN
from test_voices import DIM, OWNER, PETR, SASHA, SR, audio_for, fake_pdf, note_of, scribe_for, setup
import test_voices

AUTH = {"Authorization": f"Bearer {TOKEN}"}
TWIN = 0.5  # a friend who sounds like the owner (cosine ~0.8 to the owner)


def twin_model(seed):
    rng = np.random.default_rng(seed)
    basis = {round(v, 1): rng.normal(size=DIM) for v in (OWNER, SASHA, PETR, 0.4, 0.6)}
    basis[TWIN] = voices.unit(voices.unit(basis[OWNER]) * 0.8 + voices.unit(rng.normal(size=DIM)) * 0.6) \
        * np.linalg.norm(basis[OWNER])

    def embed(x):
        return voices.unit(basis[round(float(np.mean(x)), 1)] + rng.normal(scale=0.05, size=DIM))
    return embed


@pytest.fixture(autouse=True)
def twin_embedders(monkeypatch):
    models = {"redimnet2plus": twin_model(1), "titanet": twin_model(2)}
    monkeypatch.setattr(test_voices, "embedders", lambda: models)
    return models


def voice(level, n_clips=4):
    e = test_voices.embedders()
    clips = [voices.pack({m: f(np.full(SR * 4, level, dtype=np.float32)) for m, f in e.items()}) for _ in range(n_clips)]
    vec = voices.embed_all(np.full(SR * 4, level, dtype=np.float32), e)
    return {"vector": vec, "clips": clips, "seconds": 12.0}


def mix(a, b, w, n_clips=4):
    """A voice between two others: w of a, 1 - w of b (in every model)."""
    x, y = voice(a, n_clips), voice(b, n_clips)
    clips = []
    for ca, cb in zip(x["clips"], y["clips"]):
        ua, ub = voices.unpack(ca), voices.unpack(cb)
        clips.append(voices.pack({m: w * ua[m] + (1 - w) * ub[m] for m in ua}))
    return {"vector": {m: (w * voices.unit(x["vector"][m]) + (1 - w) * voices.unit(y["vector"][m])).tolist()
                       for m in x["vector"]}, "clips": clips, "seconds": 12.0}


def owner_bank(tmp_path, auto_twin=0, meetings=3):
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    for i in range(3):
        x = voice(OWNER)
        bank.add_sample(voices.OWNER_ID, f"telegram:n{i}.ogg", x["vector"], 10, x["clips"], confirmed=True)
    for i in range(meetings):
        x = voice(OWNER)
        bank.add_sample(voices.OWNER_ID, f"meeting:own{i}:1", x["vector"], 10, x["clips"])
    for i in range(auto_twin):  # learned by mistake
        x = voice(TWIN)
        bank.add_sample(voices.OWNER_ID, f"meeting:twin{i}:2", x["vector"], 10, x["clips"])
    return bank


# --------------------------------------------------------------------------- bank


def test_twin_matches_the_owner_until_the_user_says_not_me(tmp_path):
    bank = owner_bank(tmp_path)
    assert bank.decide(bank.ranked(voice(TWIN))).person == voices.OWNER_ID  # the mistake to learn from
    first = voice(TWIN)
    bank.add_negative(voices.OWNER_ID, "meeting:j1:2", first["vector"], first["clips"])
    assert bank.decide(bank.ranked(voice(TWIN))) is None              # the friend: never the owner again
    assert bank.person_score(voice(TWIN), voices.OWNER_ID) == voices.VETOED
    m = bank.decide(bank.ranked(voice(OWNER)))
    assert m.person == voices.OWNER_ID and m.score > 0.9              # the owner still is


def test_negative_margin_decides_how_close_is_too_close(tmp_path, monkeypatch):
    bank = owner_bank(tmp_path)
    neg = voice(TWIN)
    bank.add_negative(voices.OWNER_ID, "meeting:j1:2", neg["vector"], neg["clips"])
    monkeypatch.setattr(voices, "NEGATIVE_MARGIN", -0.5)  # "only when far closer to the negative"
    assert bank.decide(bank.ranked(voice(TWIN))).person == voices.OWNER_ID


def test_negatives_are_bounded_and_answers_can_be_taken_back(tmp_path):
    bank = owner_bank(tmp_path)
    x = voice(TWIN)
    for i in range(voices.MAX_NEGATIVES + 5):
        bank.add_negative(voices.OWNER_ID, f"meeting:j{i}:2", x["vector"], x["clips"])
    negs = bank.people[voices.OWNER_ID]["negatives"]
    assert len(negs) == voices.MAX_NEGATIVES and negs[-1]["source"] == f"meeting:j{voices.MAX_NEGATIVES + 4}:2"
    other = owner_bank(tmp_path / "b")
    for _ in range(2):  # the same answer twice is one negative
        other.add_negative(voices.OWNER_ID, "meeting:j0:2", x["vector"], x["clips"])
    assert len(other.people[voices.OWNER_ID]["negatives"]) == 1
    bank.add_sample(voices.OWNER_ID, negs[-1]["source"], x["vector"], 10, x["clips"])  # auto-learning: no
    assert any(n["source"] == negs[-1]["source"] for n in bank.people[voices.OWNER_ID]["negatives"])
    bank.add_sample(voices.OWNER_ID, negs[-1]["source"], x["vector"], 10, x["clips"], confirmed=True)  # "it is me"
    assert all(n["source"] != negs[-1]["source"] for n in bank.people[voices.OWNER_ID]["negatives"])
    bank.add_negative("voice-9999", "meeting:x:1", x["vector"], x["clips"])  # unknown person: ignored
    bank.add_negative(voices.OWNER_ID, "meeting:x:1", None, None)          # nothing to remember: ignored
    assert all(n["source"] != "meeting:x:1" for n in bank.people[voices.OWNER_ID]["negatives"])


def test_negatives_survive_a_round_trip_and_old_banks_load(tmp_path):
    bank = owner_bank(tmp_path)
    x = voice(TWIN)
    bank.add_negative(voices.OWNER_ID, "meeting:j1:2", x["vector"], x["clips"])
    bank.save()
    again = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    assert again.decide(again.ranked(voice(TWIN))) is None
    data = json.loads((tmp_path / "bank.json").read_text())
    del data["people"][voices.OWNER_ID]["negatives"]  # a bank.json from before negatives
    (tmp_path / "old.json").write_text(json.dumps(data))
    old = voices.VoiceBank(tmp_path / "old.json", "Robin")
    assert old.decide(old.ranked(voice(TWIN))).person == voices.OWNER_ID


def test_cleaning_drops_wrong_auto_samples_and_keeps_the_owners(tmp_path):
    bank = owner_bank(tmp_path, auto_twin=3)
    x = voice(TWIN)
    bank.add_negative(voices.OWNER_ID, "meeting:j9:2", x["vector"], x["clips"])
    removed = bank.clean(voices.OWNER_ID)
    assert sorted(s["source"] for s in removed) == [f"meeting:twin{i}:2" for i in range(3)]
    left = sorted(s["source"] for s in bank.people[voices.OWNER_ID]["samples"])
    assert left == [f"meeting:own{i}:1" for i in range(3)] + [f"telegram:n{i}.ogg" for i in range(3)]
    assert [c["source"] for c in bank.cleaned] == [f"meeting:twin{i}:2" for i in range(3)]
    assert bank.clean(voices.OWNER_ID) == []


def direction(*xs):
    """A clip/voice along an explicit direction (same in both models): exact geometry for cleaning."""
    v = voices.unit(np.array(list(xs) + [0.0] * (DIM - len(xs))))
    vec = {m: v.tolist() for m in ("redimnet2plus", "titanet")}
    return {"vector": vec, "clips": [voices.pack(vec)], "seconds": 10.0}


def test_cleaning_keeps_a_suspect_that_the_rest_of_the_voiceprint_vouches_for(tmp_path):
    """x sounds more like the negative than like the voice notes (a different channel), but just like the
    owner's other meeting samples: kept. Without that rest it could not be told apart: kept as well."""
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    note, x, y, neg = direction(1), direction(1, 0.9), direction(1, 0.5), direction(1, 0.9, 0.6)
    bank.add_sample(voices.OWNER_ID, "telegram:n.ogg", note["vector"], 10, note["clips"], confirmed=True)
    bank.add_sample(voices.OWNER_ID, "meeting:x:1", x["vector"], 10, x["clips"])
    bank.add_negative(voices.OWNER_ID, "meeting:n:1", neg["vector"], neg["clips"])
    assert bank.clean(voices.OWNER_ID) == []        # (a) suspects it, but nothing else to compare with
    bank.add_sample(voices.OWNER_ID, "meeting:y:1", y["vector"], 10, y["clips"])
    assert bank.clean(voices.OWNER_ID) == []        # (b) y vouches for x
    z = direction(0.2, 0.9, 0.7)                    # and one that only sounds like the negative
    bank.add_sample(voices.OWNER_ID, "meeting:z:1", z["vector"], 10, z["clips"])
    assert [s["source"] for s in bank.clean(voices.OWNER_ID)] == ["meeting:z:1"]


def test_cleaning_does_not_let_a_meeting_vouch_for_itself(tmp_path):
    """Petr's two fragments of one meeting must not keep each other in Sasha's voiceprint."""
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    p = bank.new_person()
    for i in range(3):
        x = voice(SASHA)
        bank.add_sample(p, f"meeting:s{i}:1", x["vector"], 10, x["clips"])
    for n in (1, 2):
        x = voice(PETR)
        bank.add_sample(p, f"meeting:p0:{n}", x["vector"], 10, x["clips"])
    bank.add_negative(p, "meeting:p1:1", voice(PETR)["vector"], voice(PETR)["clips"])
    assert sorted(s["source"] for s in bank.clean(p)) == ["meeting:p0:1", "meeting:p0:2"]


def test_voice_notes_are_trusted_even_without_the_flag():
    assert voices.trusted({"source": "telegram:a.ogg"}) and voices.trusted({"source": "meeting:j:1", "confirmed": True})
    assert not voices.trusted({"source": "meeting:j:1", "confirmed": False})


def test_cleaning_a_person_nobody_confirmed_compares_with_the_rest(tmp_path):
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    p = bank.new_person()
    for i in range(3):
        x = voice(SASHA)
        bank.add_sample(p, f"meeting:s{i}:1", x["vector"], 10, x["clips"])
    x = voice(PETR)
    bank.add_sample(p, "meeting:p0:1", x["vector"], 10, x["clips"])  # Petr, mixed in
    bank.add_negative(p, "meeting:p1:1", voice(PETR)["vector"], voice(PETR)["clips"])
    assert [s["source"] for s in bank.clean(p)] == ["meeting:p0:1"]
    assert len(bank.people[p]["samples"]) == 3


def test_cleaning_keeps_what_it_cannot_tell_apart(tmp_path):
    """Every sample sounds like the negative: no reference left, so nothing is removed."""
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    p = bank.new_person()
    for i in range(2):
        x = voice(SASHA)
        bank.add_sample(p, f"meeting:s{i}:1", x["vector"], 10, x["clips"])
    bank.add_negative(p, "meeting:s9:1", voice(SASHA)["vector"], voice(SASHA)["clips"])
    assert bank.clean(p) == [] and len(bank.people[p]["samples"]) == 2


def test_one_mistaken_not_me_does_not_strip_the_owner(tmp_path):
    """The owner's meeting samples are protected by each other, not only by the phone voice notes."""
    bank = owner_bank(tmp_path)
    x = voice(OWNER)
    bank.add_negative(voices.OWNER_ID, "meeting:oops:1", x["vector"], x["clips"])
    assert bank.clean(voices.OWNER_ID) == []


def test_confirmed_clips_come_first_and_auto_clips_count_less(tmp_path, monkeypatch):
    bank = owner_bank(tmp_path)
    monkeypatch.setattr(voices, "MAX_PERSON_CLIPS", 12)
    big = voice(OWNER, n_clips=12)
    bank.add_sample(voices.OWNER_ID, "meeting:big:1", big["vector"], 500, big["clips"])  # heaviest, auto
    m, pen = bank._clips(voices.OWNER_ID)
    assert len(pen) == 12 and not pen.any()        # the 12 confirmed clips fill the cap first
    monkeypatch.setattr(voices, "MAX_PERSON_CLIPS", 400)
    bank._matrix.clear()
    m, pen = bank._clips(voices.OWNER_ID)
    assert pen[:12].sum() == 0 and np.allclose(pen[12:], voices.AUTO_DISCOUNT)
    anon = bank.new_person()
    x = voice(SASHA)
    bank.add_sample(anon, "meeting:a:1", x["vector"], 10, x["clips"])
    assert bank._clips(anon)[1] is None             # nobody confirmed anything: plain scores
    q = voice(OWNER)
    full = bank.person_score(q, voices.OWNER_ID)
    monkeypatch.setattr(voices, "AUTO_DISCOUNT", 0.0)
    bank._matrix.clear()
    assert bank.person_score(q, voices.OWNER_ID) >= full


def test_knn_penalty_is_subtracted_per_reference_clip():
    q = {"m": np.eye(2, dtype=np.float32)[:1]}
    r = {"m": np.eye(2, dtype=np.float32)}
    assert voices.knn_score(q, r, k=1) == pytest.approx(1.0)
    assert voices.knn_score(q, r, k=1, penalty=np.array([0.5, 0.0], dtype=np.float32)) == pytest.approx(0.5)


def test_merge_keeps_negatives_and_consolidation_respects_them(tmp_path):
    bank = owner_bank(tmp_path)
    tw = bank.new_person()
    x = voice(TWIN)
    bank.add_sample(tw, "meeting:t1:2", x["vector"], 10, x["clips"])
    assert bank.mergeable(tw, voices.OWNER_ID)
    bank.add_negative(voices.OWNER_ID, "meeting:t0:2", x["vector"], x["clips"])
    assert not bank.mergeable(tw, voices.OWNER_ID) and not bank.mergeable(voices.OWNER_ID, tw)
    assert voices.consolidate(bank) == []
    a, b = bank.new_person(), bank.new_person()
    bank.add_sample(a, "meeting:a:1", x["vector"], 10, x["clips"])
    bank.add_negative(a, "meeting:z:1", voice(PETR)["vector"], voice(PETR)["clips"])
    bank.add_negative(b, "meeting:a:1", x["vector"], x["clips"])  # becomes a's own sample: dropped
    bank.merge(b, a)
    assert [n["source"] for n in bank.people[a]["negatives"]] == ["meeting:z:1"]


def test_split_remembers_the_sample_as_not_them(tmp_path):
    bank = owner_bank(tmp_path)
    x = voice(TWIN)
    bank.add_sample(voices.OWNER_ID, "meeting:t:2", x["vector"], 10, x["clips"])
    new = bank.split("meeting:t:2")
    assert [n["source"] for n in bank.people[voices.OWNER_ID]["negatives"]] == ["meeting:t:2"]
    assert bank.decide(bank.ranked(voice(TWIN))).person == new


def test_owner_refresh_leaves_out_rejected_voice_notes(tmp_path):
    s, store, bank = setup(tmp_path)
    note = next(x for x in bank.people[voices.OWNER_ID]["samples"] if x["source"] == "telegram:own0.ogg")
    bank.add_negative(voices.OWNER_ID, note["source"], note["vector"], note["clips"])
    bank.remove_sample(note["source"])
    (s.owner_voice_dir / "own9.ogg").write_bytes(b"x")  # a new note forces the refresh to rebuild
    voices.refresh_owner(bank, s.owner_voice_dir, s.data_dir / "voices" / voices.OWNER_CACHE,
                         test_voices.embedders(), lambda p: np.full(10 * SR, OWNER, dtype=np.float32))
    sources = {x["source"] for x in bank.people[voices.OWNER_ID]["samples"]}
    assert "telegram:own9.ogg" in sources and "telegram:own0.ogg" not in sources


# --------------------------------------------------------------------------- meetings and API


def client(tmp_path, s, bank):
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    d.build_voice = lambda clips, dest: (Path(dest).write_bytes(b"OggS"), Path(dest))[1]
    return TestClient(create_app(s, d, start_worker=False))


PAYLOAD = scribe_for(("speaker_0", 14), ("speaker_1", 14), ("speaker_0", 14), ("speaker_1", 14))


def test_not_me_on_a_meeting_speaker(tmp_path):
    s, store, bank = setup(tmp_path)
    job1, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                         "Voice_261005_152926.m4a")
    assert speakers.load_voices(store.dir(job1))["speakers"][2]["person"] == voices.OWNER_ID  # the mistake
    c = client(tmp_path, s, bank)
    r = c.post(f"/v1/recordings/{job1}/speakers/2/not", json={"person": "me"}, headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["not"] == voices.OWNER_ID and body["person"] != voices.OWNER_ID and body["label"].startswith("voice #")
    v = speakers.load_voices(store.dir(job1))
    assert v["speakers"][2]["person"] == body["person"] and v["speakers"][1]["person"] == voices.OWNER_ID
    assert 'speaker_2: ""' in note_of(store, job1).read_text()      # relabelled
    owner = bank.people[voices.OWNER_ID]
    assert [n["source"] for n in owner["negatives"]] == [f"meeting:{job1}:2"]
    assert all(x["source"] != f"meeting:{job1}:2" for x in owner["samples"])
    assert voices.OWNER_ID in bank.people[body["person"]]["not"]
    # the next meeting with the same friend: not the owner, but the same (anonymous) friend
    job2, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                         "Voice_261006_101500.m4a")
    v2 = speakers.load_voices(store.dir(job2))["speakers"]
    assert v2[1]["person"] == voices.OWNER_ID and v2[2]["person"] == body["person"]
    assert c.post(f"/v1/recordings/{job1}/speakers/9/not", json={"person": "me"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/recordings/{job1}/speakers/2/not", json={"person": "Nobody"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/recordings/{job1}/speakers/2/not", json={}, headers=AUTH).status_code == 400


def test_not_me_cleans_and_relabels_other_meetings(tmp_path):
    s, store, bank = setup(tmp_path)
    jobs = [test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                    f"Voice_2610{10 + i:02d}_100000.m4a")[0] for i in range(3)]
    assert all(speakers.load_voices(store.dir(j))["speakers"][2]["person"] == voices.OWNER_ID for j in jobs)
    c = client(tmp_path, s, bank)
    r = c.post(f"/v1/recordings/{jobs[0]}/speakers/2/not", json={"person": voices.OWNER_ID}, headers=AUTH).json()
    assert r["cleaned"] == 2 and r["relabelled"] == 3
    persons = {speakers.load_voices(store.dir(j))["speakers"][2]["person"] for j in jobs}
    assert voices.OWNER_ID not in persons and len(persons) == 1    # all three meetings: the same friend
    assert all(speakers.load_voices(store.dir(j))["speakers"][1]["person"] == voices.OWNER_ID for j in jobs)
    assert not any(x["source"].endswith(":2") for x in bank.people[voices.OWNER_ID]["samples"])


def test_not_me_moves_the_speaker_to_the_person_it_really_is(tmp_path):
    s, store, bank = setup(tmp_path)
    job1, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                         "Voice_261005_152926.m4a")
    kolya = bank.new_person("Kolya")  # known meanwhile, from elsewhere
    for i in range(2):
        x = voice(TWIN)
        bank.add_sample(kolya, f"meeting:k{i}:1", x["vector"], 10, x["clips"], confirmed=True)
    r = client(tmp_path, s, bank).post(f"/v1/recordings/{job1}/speakers/2/not", json={"person": "me"}, headers=AUTH)
    assert r.json()["person"] == kolya and r.json()["name"] == "Kolya"
    assert not bank.redirects  # matched directly, no throwaway voice made and merged away
    assert 'speaker_2: "Kolya"' in note_of(store, job1).read_text()


def test_a_cleaned_speaker_that_still_sounds_like_them_stays(tmp_path, monkeypatch):
    s, store, bank = setup(tmp_path)
    jobs = [test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                    f"Voice_2610{10 + i:02d}_100000.m4a")[0] for i in range(2)]
    monkeypatch.setattr(voices, "NEGATIVE_MARGIN", -1.0)  # negatives clean, but no longer veto
    x = voice(TWIN)
    bank.add_negative(voices.OWNER_ID, "meeting:elsewhere:2", x["vector"], x["clips"])
    assert len(bank.clean(voices.OWNER_ID)) == 2
    assert speakers.reassign_cleaned(store, bank) == (set(), set())
    assert all(speakers.load_voices(store.dir(j))["speakers"][2]["person"] == voices.OWNER_ID for j in jobs)
    assert not any(x["source"].endswith(":2") for x in bank.people[voices.OWNER_ID]["samples"])


def test_not_this_person_on_a_sample(tmp_path):
    s, store, bank = setup(tmp_path)
    job1, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": SASHA},
                                         "Voice_261005_152926.m4a")
    c = client(tmp_path, s, bank)
    sasha = speakers.load_voices(store.dir(job1))["speakers"][2]["person"]
    c.post(f"/v1/voices/{sasha}/name", json={"name": "Sasha"}, headers=AUTH)
    r = c.post(f"/v1/voices/{sasha}/samples/meeting:{job1}:2/not", headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["person"] != sasha and bank.people[sasha]["negatives"][0]["source"] == f"meeting:{job1}:2"
    assert not note_of(store, job1).name.endswith("— Sasha.md")
    detail = c.get(f"/v1/voices/{sasha}", headers=AUTH).json()
    assert detail["recognition"] == {"samples": 0, "confirmed": 0, "negatives": 1}
    owner = c.get(f"/v1/voices/{voices.OWNER_ID}", headers=AUTH).json()
    assert owner["recognition"]["confirmed"] == 5
    # a voice note that is not the owner (forwarded): split off, remembered
    r = c.post(f"/v1/voices/{voices.OWNER_ID}/samples/telegram:own1.ogg/not", headers=AUTH)
    assert r.status_code == 200 and r.json()["from"] == voices.OWNER_ID
    assert c.post(f"/v1/voices/{voices.OWNER_ID}/samples/telegram:nope.ogg/not", headers=AUTH).status_code == 404
    assert c.post(f"/v1/voices/{sasha}/samples/meeting:{job1}:1/not", headers=AUTH).status_code == 404  # the owner's
    assert c.post(f"/v1/voices/{sasha}/samples/meeting:..:1/not", headers=AUTH).status_code == 404
    assert c.post("/v1/voices/voice-9999/samples/telegram:own2.ogg/not", headers=AUTH).status_code == 404


def test_not_this_voice_from_a_suggestion(tmp_path):
    s, store, bank = setup(tmp_path)
    job1, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": SASHA},
                                         "Voice_261005_152926.m4a")
    job2, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": PETR},
                                         "Voice_261006_101500.m4a")
    c = client(tmp_path, s, bank)
    sasha = speakers.load_voices(store.dir(job1))["speakers"][2]["person"]
    petr = speakers.load_voices(store.dir(job2))["speakers"][2]["person"]
    c.post(f"/v1/voices/{sasha}/name", json={"name": "Sasha"}, headers=AUTH)
    monkey = suggest.SOUNDS_LIKE_MIN
    suggest.SOUNDS_LIKE_MIN = -1.0  # everyone "sounds like" everyone: Sasha is offered for Petr's voice
    try:
        assert any(x.person == sasha for x in suggest.suggest(store, bank, petr))
        r = c.post(f"/v1/voices/{petr}/not", json={"person": "Sasha"}, headers=AUTH)
        assert r.status_code == 200 and r.json() == {"person": petr, "not": sasha, "relabelled": 2}
        assert not any(x.person == sasha for x in suggest.suggest(store, bank, petr))
    finally:
        suggest.SOUNDS_LIKE_MIN = monkey
    assert sasha in bank.people[petr]["not"] and petr in bank.people[sasha]["not"]
    assert bank.people[sasha]["negatives"][0]["source"] == f"meeting:{job2}:2"
    assert not bank.mergeable(petr, sasha)
    assert c.post(f"/v1/voices/{petr}/not", json={"person": petr}, headers=AUTH).status_code == 400
    assert c.post(f"/v1/voices/{petr}/not", json={"person": "Nobody"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/voices/{petr}/not", json={}, headers=AUTH).status_code == 400


def test_naming_confirms_with_clips_and_correcting_remembers_not_them(tmp_path):
    s, store, bank = setup(tmp_path)
    job1, _, _ = test_voices.run_meeting(tmp_path, s, store, bank, PAYLOAD, {"speaker_0": OWNER, "speaker_1": TWIN},
                                         "Voice_261005_152926.m4a")
    c = client(tmp_path, s, bank)
    r = c.post(f"/v1/recordings/{job1}/speakers/2/name", json={"name": "Kolya"}, headers=AUTH).json()
    kolya = r["person"]
    smp = next(x for x in bank.people[kolya]["samples"] if x["source"] == f"meeting:{job1}:2")
    assert smp["confirmed"] and len(smp["clips"]) >= 3
    assert bank.people[voices.OWNER_ID]["negatives"][0]["source"] == f"meeting:{job1}:2"
    # confirming the owner's own speaker keeps clips too
    c.post(f"/v1/recordings/{job1}/speakers/1/name", json={"name": "me"}, headers=AUTH)
    own = next(x for x in bank.people[voices.OWNER_ID]["samples"] if x["source"] == f"meeting:{job1}:1")
    assert own["confirmed"] and own["clips"]
    # clearing a name: "not them"
    c.post(f"/v1/recordings/{job1}/speakers/2/name", json={"name": ""}, headers=AUTH)
    assert bank.people[kolya]["negatives"][0]["source"] == f"meeting:{job1}:2"


# --------------------------------------------------------------------------- questions


def test_undecided_voices_are_asked_first(tmp_path):
    bank = owner_bank(tmp_path)
    near, far = bank.new_person(), bank.new_person()
    x = voice(TWIN)  # ~0.8 to the owner: well above the threshold, not undecided
    bank.add_sample(far, "meeting:f:1", voice(SASHA)["vector"], 10, voice(SASHA)["clips"])
    bank.add_sample(near, "meeting:n:1", x["vector"], 10, x["clips"])
    assert asking.uncertainty(bank, far) == 0.0
    close = bank.similarity(near, voices.OWNER_ID)
    assert asking.uncertainty(bank, near) == pytest.approx(max(0.0, 1 - abs(close - voices.MATCH_THRESHOLD) / asking.BORDER_WIDTH))

    class Store:  # two voices, same meetings and speech
        pass
    index = {near: {"jobs": {"a"}, "seconds": 30.0}, far: {"jobs": {"a", "b"}, "seconds": 30.0}}
    state = {"asked": {}, "sent": [], "open": None}
    assert asking.candidates(Store(), bank.people, state, 10**9, index) == [far, near]  # by meetings alone
    halfway = bank.new_person()
    h = mix(OWNER, SASHA, 0.4)
    bank.add_sample(halfway, "meeting:h:1", h["vector"], 10, h["clips"])
    assert asking.uncertainty(bank, halfway) > 0.5  # near the owner's match threshold
    del bank.people[halfway]
    tie = bank.new_person("Kolya")  # sounds just like the owner
    y = voice(OWNER)
    bank.add_sample(tie, "meeting:t:1", y["vector"], 10, y["clips"])
    assert asking.uncertainty(bank, near) == 1.0  # torn between the owner and Kolya
    assert asking.candidates(Store(), bank.people, state, 10**9, index, bank=bank) == [near, far]
    bank.people[near]["not"] = [tie, voices.OWNER_ID]  # the user already said it's neither
    assert asking.uncertainty(bank, near) == 0.0


# --------------------------------------------------------------------------- evaluation


def eval_people(tmp_path):
    bank = owner_bank(tmp_path)
    sasha = bank.new_person("Sasha")
    for i in range(3):
        x = voice(SASHA)
        bank.add_sample(sasha, f"meeting:m{i}:2", x["vector"], 10, x["clips"])
    anon = bank.new_person()
    x = voice(PETR)
    bank.add_sample(anon, "meeting:m0:3", x["vector"], 10, x["clips"])
    bank.add_negative(voices.OWNER_ID, "meeting:m1:3", x["vector"], x["clips"])
    return bank.people, sasha


def test_eval_labels_and_leave_one_out(tmp_path):
    people, sasha = eval_people(tmp_path)
    qs = voice_eval.labelled_queries(people, {}, silver=False)
    by = {q.source: q for q in qs}
    assert by["telegram:n0.ogg"].truth == voices.OWNER_ID and by["meeting:m0:2"].truth == sasha
    assert by["meeting:m1:3"].truth is None and by["meeting:m1:3"].not_ == {voices.OWNER_ID}
    assert "meeting:own0:1" not in by and "meeting:m0:3" not in by  # auto-learned: not a label
    assert by["meeting:m0:2"].group == "meeting:m0" and by["telegram:n0.ogg"].group == "telegram:n0.ogg"
    r = voice_eval.evaluate(people, qs, "Robin")
    s = r.summary()
    assert s["accuracy"] == 1.0 and s["false_accepts"] == 0 and s["eer"] == 0.0
    assert s["not_only"] == 1 and s["trials"]["genuine"] == 6
    # leakage guard: a query never sees its own meeting (m0's Sasha query must not see m0:3 either)
    seen = []
    orig = voice_eval.gallery

    def spy(people_, drop, *a, **k):
        seen.append({src for p in people_.values() for src in [x["source"] for x in p["samples"]] if drop(src)})
        return orig(people_, drop, *a, **k)
    voice_eval.gallery = spy
    try:
        voice_eval.evaluate(people, [by["meeting:m0:2"]], "Robin")
    finally:
        voice_eval.gallery = orig
    assert seen == [{"meeting:m0:2", "meeting:m0:3"}]


def test_eval_open_set_and_false_accepts(tmp_path):
    people, sasha = eval_people(tmp_path)
    q = voice_eval.Query("meeting:z:1", "meeting:z", voice(TWIN)["clips"], voice(TWIN)["vector"], None, {voices.OWNER_ID})
    people[voices.OWNER_ID]["negatives"] = []
    row = voice_eval.evaluate(people, [q], "Robin").rows[0]
    assert row["kind"] == "not" and row["outcome"] == "false accept" and row["got"] == voices.OWNER_ID
    lone = voice_eval.Query("meeting:m0:9", "meeting:m0", voice(SASHA)["clips"], voice(SASHA)["vector"], "voice-x")
    row = voice_eval.evaluate(people, [lone], "Robin").rows[0]
    assert row["kind"] == "open" and row["outcome"] == "false accept"  # its person is gone, it took Sasha
    rep = voice_eval.evaluate(people, [q, q], "Robin", replay=True)
    assert [r["outcome"] for r in rep.rows] == ["false accept", "false accept"]  # same meeting: never sees the answer
    q2 = voice_eval.Query("meeting:y:1", "meeting:y", voice(TWIN)["clips"], voice(TWIN)["vector"], None, {voices.OWNER_ID})
    rep = voice_eval.evaluate(people, [q, q2], "Robin", replay=True)
    assert [r["outcome"] for r in rep.rows] == ["false accept", "ok"]   # learned from the first answer
    assert "negatives" not in people[voices.OWNER_ID] or people[voices.OWNER_ID]["negatives"] == []


def test_eer():
    assert voice_eval.eer([0.9, 0.8], [0.1, 0.2]) == 0.0
    assert voice_eval.eer([0.5, 0.9], [0.6, 0.1]) == 0.5
    assert voice_eval.eer([], [0.1]) is None


def test_eval_drift_finds_and_cleans_a_wrong_voice(tmp_path):
    bank = owner_bank(tmp_path)
    tw = bank.new_person()
    for i in range(4):
        x = voice(TWIN)
        bank.add_sample(tw, f"meeting:t{i}:2", x["vector"], 10, x["clips"])
    rows = voice_eval.drift(bank.people, voices.OWNER_ID, "Robin")
    assert rows == [{"voice": tw, "injected": 3, "before": voices.OWNER_ID, "after": None,
                     "cleaned_injected": 2, "cleaned_own": 0, "cleaned_own_labelled": 0}]
    assert all(not s["source"].startswith("meeting:t") for s in bank.people[voices.OWNER_ID]["samples"])
    assert voice_eval.linking(bank.people, "Robin")["linked"] == 1.0
