# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
import os
import time
from pathlib import Path

import numpy as np

from app import speakers, voices
from app.jobs import JobStore
from app.pipeline import run_once, housekeeping

from helpers import SUMMARY, Counter, FakeTelegram, deps, fake_pdf, settings

SR = voices.SR
# A "voice" is encoded as the constant level of the fake audio; the fake models map it to a direction.
OWNER, SASHA, PETR, STRANGER = 0.1, 0.2, 0.3, 0.4
DIM = 16


def fake_model(seed, noise_seed=None):
    rng = np.random.default_rng(seed)
    basis = {round(v, 1): rng.normal(size=DIM) for v in (OWNER, SASHA, PETR, STRANGER, 0.5, 0.6)}
    if noise_seed is not None:
        rng = np.random.default_rng(noise_seed)

    def embed(x):
        level = round(float(np.mean(x)), 1)
        return voices.unit(basis[level] + rng.normal(scale=0.05, size=DIM))
    return embed


def embedders():
    return {"redimnet2plus": fake_model(1), "titanet": fake_model(2)}


def scribe_for(*voice_turns):
    """voice_turns: (speaker_id, seconds) in order -> Scribe payload."""
    words, t = [], 0.0
    for sid, secs in voice_turns:
        words.append({"text": f"word{len(words)}", "speaker_id": sid, "start": t, "end": t + secs, "type": "word"})
        words.append({"text": " ", "speaker_id": sid, "start": t + secs, "end": t + secs, "type": "spacing"})
        t += secs
    return {"language_code": "rus", "text": "x", "words": words}


def audio_for(levels_by_speaker, payload):
    end = max(w["end"] for w in payload["words"])
    a = np.zeros(int(end * SR) + SR, dtype=np.float32)
    for w in payload["words"]:
        if w["type"] == "word":
            a[int(w["start"] * SR):int(w["end"] * SR)] = levels_by_speaker[w["speaker_id"]]
    return a


def setup(tmp_path, owner_notes=5, forwarded=1):
    notes = tmp_path / "owner-voice"
    notes.mkdir()
    levels = {}
    for i in range(owner_notes):
        (notes / f"own{i}.ogg").write_bytes(b"x")
        levels[f"own{i}.ogg"] = OWNER
    for i in range(forwarded):
        (notes / f"fwd{i}.ogg").write_bytes(b"x")
        levels[f"fwd{i}.ogg"] = PETR
    (notes / "tiny.ogg").write_bytes(b"x")
    (notes / "photo.jpg").write_bytes(b"x")  # the real folder also holds images and documents
    s = settings(tmp_path, owner_name="Robin", owner_voice_dir=notes)
    store = JobStore(s.data_dir)
    bank = voices.VoiceBank(s.data_dir / "voices" / "bank.json", "Robin")

    def note_loader(p):
        if p.name == "tiny.ogg":
            return np.full(SR, OWNER, dtype=np.float32)  # 1 s: too short to enroll
        return np.full(10 * SR, levels[p.name], dtype=np.float32)

    voices.refresh_owner(bank, notes, s.data_dir / "voices" / voices.OWNER_CACHE, embedders(), note_loader)
    return s, store, bank


def run_meeting(tmp_path, s, store, bank, payload, levels, name, summary=None, tg=None):
    data = name.encode() + os.urandom(2048)
    staged = tmp_path / "staged.part"
    staged.write_bytes(data)
    meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged, filename=name,
                           size=len(data), recorded_at=None)
    summ = Counter(summary or {**SUMMARY, "speakers": []})
    d = deps(transcribe=Counter(payload), summarize=summ, telegram=tg)
    d.embedders, d.bank = embedders(), bank
    d.load_audio = lambda p, *a, **k: audio_for(levels, payload)
    assert run_once(store, s, d)
    m = store.read(meta["id"])
    assert m["status"] == "done", m.get("error")
    return meta["id"], d, summ


def note_of(store, job):
    placed = json.loads((store.dir(job) / "vault.json").read_text())
    return Path(placed["note"])


def edit_note(path: Path, n: int, value: str):
    text = path.read_text()
    text = "\n".join(f'speaker_{n}: "{value}"' if l.startswith(f"speaker_{n}:") else l for l in text.split("\n"))
    path.write_text(text)
    os.utime(path, (time.time() + 5, time.time() + 5))


def test_owner_voiceprint_ignores_forwarded_and_short_notes(tmp_path):
    s, store, bank = setup(tmp_path, owner_notes=5, forwarded=2)
    sources = sorted(x["source"] for x in bank.people[voices.OWNER_ID]["samples"])
    assert sources == [f"telegram:own{i}.ogg" for i in range(5)]
    cache = json.loads((s.data_dir / "voices" / voices.OWNER_CACHE).read_text())
    assert "photo.jpg" not in cache and cache["tiny.ogg"] is None


def test_owner_recognised_and_left_out_of_file_name(tmp_path):
    s, store, bank = setup(tmp_path)
    payload = scribe_for(("speaker_0", 6), ("speaker_1", 5), ("speaker_0", 4))
    job, d, summ = run_meeting(tmp_path, s, store, bank, payload, {"speaker_0": OWNER, "speaker_1": STRANGER},
                               "Voice_261005_152926.m4a")
    note = note_of(store, job)
    assert note.name == "15-29 Бюджет на квартал.md"  # only the owner is known
    text = note.read_text()
    assert 'speaker_1: "Robin"' in text and 'speaker_2: ""' in text and f"meeting_id: {job}" in text
    assert "**[00:00:00] Robin:**" in text and "**[00:00:06] Speaker 2:**" in text
    assert "unknown voice #1" in text
    args, kwargs = summ.kwargs[0]
    assert args[0].startswith("[00:00:00] Robin:")
    assert kwargs["speaker_key"] == "Recognised by voice: Speaker 1 = Robin - the person who recorded this meeting."


def test_naming_a_voice_in_obsidian_teaches_every_meeting(tmp_path):
    s, store, bank = setup(tmp_path)
    p1 = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    tg = FakeTelegram()
    job1, d, _ = run_meeting(tmp_path, s, store, bank, p1, {"speaker_0": OWNER, "speaker_1": SASHA},
                             "Voice_261005_152926.m4a", tg=tg)
    # same unknown voice in a second meeting: linked to the same anonymous person
    p2 = scribe_for(("speaker_0", 5), ("speaker_1", 6))
    job2, _, _ = run_meeting(tmp_path, s, store, bank, p2, {"speaker_0": SASHA, "speaker_1": OWNER},
                             "Voice_261006_101500.m4a")
    v1, v2 = speakers.load_voices(store.dir(job1)), speakers.load_voices(store.dir(job2))
    assert v1["speakers"][2]["person"] == v2["speakers"][1]["person"]
    # the confident second match was learned from: the voiceprint now has both meetings
    assert len(bank.people[v1["speakers"][2]["person"]]["samples"]) == 2
    assert "heard in 2 meetings" in note_of(store, job2).read_text()

    edit_note(note_of(store, job1), 2, "Sasha")
    changed = speakers.sync_notes(store, s, bank, fake_pdf)
    assert set(changed) == {job1, job2}

    n1, n2 = note_of(store, job1), note_of(store, job2)
    assert n1.name == "15-29 Бюджет на квартал — Sasha.md"
    assert n2.name == "10-15 Бюджет на квартал — Sasha.md"
    t2 = n2.read_text()
    assert 'speaker_1: "Sasha"' in t2 and "**[00:00:00] Sasha:**" in t2 and "**[00:00:05] Robin:**" in t2
    assert "![[10-15 Бюджет на квартал — Sasha.m4a]]" in t2 and "[[10-15 Бюджет на квартал — Sasha.pdf]]" in t2
    folder = n2.parent
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        ["10-15 Бюджет на квартал — Sasha" + e for e in (".m4a", ".md", ".pdf")])
    # the PDF was regenerated with the new names (fake_pdf writes the title; check it was rewritten after rename)
    assert Path(json.loads((store.dir(job2) / "vault.json").read_text())["pdf"]).exists()

    # a third meeting recognises Sasha on arrival, with Petr still unknown
    p3 = scribe_for(("speaker_0", 5), ("speaker_1", 5), ("speaker_2", 5))
    job3, _, _ = run_meeting(tmp_path, s, store, bank, p3, {"speaker_0": SASHA, "speaker_1": PETR, "speaker_2": OWNER},
                             "Voice_261007_090000.m4a")
    assert note_of(store, job3).name == "09-00 Бюджет на квартал — Sasha.md"
    # a sync with no edits changes nothing
    assert speakers.sync_notes(store, s, bank, fake_pdf) == []


def test_naming_anonymous_voice_as_known_person_merges_them(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    job1, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    edit_note(note_of(store, job1), 2, "Sasha")
    speakers.sync_notes(store, s, bank, fake_pdf)
    # Petr shows up twice anonymously, then is named in the second meeting
    job2, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261006_101500.m4a")
    job3, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261007_090000.m4a")
    edit_note(note_of(store, job3), 2, "petr")
    speakers.sync_notes(store, s, bank, fake_pdf)
    assert note_of(store, job2).name.endswith("— petr.md")
    named = sorted(p["name"] for p in bank.people.values() if p["name"])
    assert named == ["Robin", "Sasha", "petr"]


def test_correcting_and_clearing_names(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    note = note_of(store, job)
    edit_note(note, 2, "Sasha")
    speakers.sync_notes(store, s, bank, fake_pdf)
    sasha = bank.find_by_name("Sasha")
    # user says the voice was actually Masha: the sample moves to a new person, Sasha keeps her name
    edit_note(note_of(store, job), 2, "Masha")
    speakers.sync_notes(store, s, bank, fake_pdf)
    v = speakers.load_voices(store.dir(job))
    assert bank.name(v["speakers"][2]["person"]) == "Masha"
    assert note_of(store, job).name.endswith("— Masha.md")
    # clearing the name detaches the voice again
    edit_note(note_of(store, job), 2, "")
    speakers.sync_notes(store, s, bank, fake_pdf)
    v = speakers.load_voices(store.dir(job))
    assert bank.name(v["speakers"][2]["person"]) is None
    assert note_of(store, job).name == "15-29 Бюджет на квартал.md"
    assert bank.find_by_name("Sasha") == sasha  # the name stays known even though its only sample moved


def test_front_matter_helpers():
    note = '---\ndate: 2026-10-05\nspeaker_1: "Robin"\nspeaker_2: \'Саша\'\nspeaker_3:\nspeaker_4: null\ntags: [meeting]\n---\n# T\n'
    assert speakers.read_speaker_props(note) == {1: "Robin", 2: "Саша", 3: "", 4: ""}
    out = speakers.set_front_props(note, {"speaker_3": '"Petr"', "meeting_id": "j1"})
    assert speakers.read_speaker_props(out)[3] == "Petr"
    assert out.index("meeting_id: j1") < out.index("tags:") and out.endswith("---\n# T\n")
    assert speakers.read_speaker_props("# no front matter") == {}


def test_matching_needs_threshold_and_margin(tmp_path):
    bank = voices.VoiceBank(tmp_path / "b.json", "Me")
    e = embedders()
    a = voices.embed_all(np.full(SR * 3, SASHA, dtype=np.float32), e)
    pid = bank.new_person("Sasha")
    bank.add_sample(pid, "s1", a, 3)
    assert bank.match(voices.embed_all(np.full(SR * 3, SASHA, dtype=np.float32), e)).person == pid
    assert bank.match(voices.embed_all(np.full(SR * 3, PETR, dtype=np.float32), e)) is None
    twin = bank.new_person("Twin")
    bank.add_sample(twin, "s2", a, 3)  # two identical profiles: ambiguous -> no match
    assert bank.match(a) is None


def test_duplicate_anonymous_voices_are_consolidated(tmp_path):
    bank = voices.VoiceBank(tmp_path / "b.json", "Me")
    e = embedders()
    x = voices.embed_all(np.full(SR * 3, PETR, dtype=np.float32), e)
    a, b = bank.new_person(), bank.new_person()
    bank.add_sample(a, "m1", x, 3)
    bank.add_sample(b, "m2", x, 3)
    assert voices.consolidate(bank) == [(a, b)]
    assert a not in bank.people and len(bank.people[b]["samples"]) == 2


def test_voice_failure_never_blocks_the_meeting(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    staged = tmp_path / "x.part"
    staged.write_bytes(os.urandom(4096))
    meta, _ = store.create(sha256="f" * 64, staged_audio=staged, filename="Voice_261005_152926.m4a", size=4096, recorded_at=None)
    d = deps(transcribe=Counter(p))
    d.embedders, d.bank = embedders(), bank

    def broken(*a, **k):
        raise RuntimeError("ffmpeg exploded")
    d.load_audio = broken
    run_once(store, s, d)
    assert store.read(meta["id"])["status"] == "done"
    assert "ffmpeg exploded" in speakers.load_voices(store.dir(meta["id"]))["error"]


def test_backfill_gives_old_meetings_their_speakers(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    # processed before voice recognition existed: no embedders
    staged = tmp_path / "x.part"
    staged.write_bytes(os.urandom(4096))
    meta, _ = store.create(sha256="e" * 64, staged_audio=staged, filename="Voice_261005_152926.m4a", size=4096, recorded_at=None)
    run_once(store, s, deps(transcribe=Counter(p)))
    assert speakers.load_voices(store.dir(meta["id"])) is None
    d = deps()
    d.embedders, d.bank = embedders(), bank
    d.load_audio = lambda *a, **k: audio_for({"speaker_0": OWNER, "speaker_1": STRANGER}, p)
    housekeeping(store, s, d, {}, time.time())
    text = note_of(store, meta["id"]).read_text()
    assert 'speaker_1: "Robin"' in text and "**[00:00:00] Robin:**" in text


def test_anonymous_voice_named_as_existing_person_merges_across_meetings(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    # Petr was enrolled earlier from a recording that sounds different (another channel)
    petr = bank.new_person("Petr")
    bank.add_sample(petr, "earlier", voices.embed_all(np.full(SR * 5, 0.5, dtype=np.float32), embedders()), 5)
    bank.save()
    job1, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261005_152926.m4a")
    job2, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261006_101500.m4a")
    anon = speakers.load_voices(store.dir(job1))["speakers"][2]["person"]
    assert bank.name(anon) is None and anon != petr
    edit_note(note_of(store, job1), 2, "Petr")
    speakers.sync_notes(store, s, bank, fake_pdf)
    assert anon not in bank.people
    assert speakers.load_voices(store.dir(job2))["speakers"][2]["person"] == petr
    assert note_of(store, job2).name.endswith("— Petr.md")
    assert {x["source"] for x in bank.people[petr]["samples"]} >= {"earlier", f"meeting:{job1}:2", f"meeting:{job2}:2"}


def test_long_audio_is_embedded_in_short_windows():
    seen = []

    def model(x):
        seen.append(len(x))
        return voices.unit(np.ones(DIM))
    v = voices.embed_all(np.full(int(SR * 61.5), OWNER, dtype=np.float32), {"m": model})
    assert max(seen) <= voices.WINDOW_S * SR + voices.MIN_SEGMENT_S * SR
    assert sum(seen) == int(SR * 61.5) and len(seen) == 6  # 1.5 s tail joined the last window
    assert np.isclose(np.linalg.norm(v["m"]), 1.0)


def test_rerender_never_renames_across_mounts(tmp_path, monkeypatch):
    """In production /data and the vault are separate mounts: os.replace must stay within one directory."""
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    real_replace = os.replace

    def same_dir_only(src, dst):
        if Path(src).resolve().parent != Path(dst).resolve().parent:
            raise OSError(18, "Invalid cross-device link")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", same_dir_only)
    edit_note(note_of(store, job), 2, "Sasha")
    assert job in speakers.sync_notes(store, s, bank, fake_pdf)
    assert note_of(store, job).name.endswith("— Sasha.md")
    assert speakers.load_voices(store.dir(job))["written"] == {1: "Robin", 2: "Sasha"}


def test_owner_voiceprint_refreshes_when_notes_are_re_embedded(tmp_path):
    s, store, bank = setup(tmp_path)
    before = [x["vector"] for x in bank.people[voices.OWNER_ID]["samples"]]
    other = {"redimnet2plus": fake_model(1, 77), "titanet": fake_model(2, 78)}  # same voices, new embedding method
    voices.refresh_owner(bank, s.owner_voice_dir, s.data_dir / "voices" / "owner-notes-v2.json", other,
                         lambda p: np.full((1 if p.name == "tiny.ogg" else 10) * SR,
                                           PETR if p.name.startswith("fwd") else OWNER, dtype=np.float32))
    after = [x["vector"] for x in bank.people[voices.OWNER_ID]["samples"]]
    assert len(after) == len(before) and after != before  # same notes, fresh vectors


def test_unreadable_voice_notes_never_wipe_the_owner(tmp_path):
    s, store, bank = setup(tmp_path)
    n = len(bank.people[voices.OWNER_ID]["samples"])

    def broken(p):
        raise RuntimeError("ffmpeg missing")
    voices.refresh_owner(bank, s.owner_voice_dir, s.data_dir / "voices" / "fresh-cache.json", embedders(), broken)
    assert len(bank.people[voices.OWNER_ID]["samples"]) == n
    cache = s.data_dir / "voices" / "fresh-cache.json"
    assert not cache.exists() or json.loads(cache.read_text()) == {}  # failures are retried, not remembered


def test_failed_rerender_is_retried_on_next_sync(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 5))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    calls = {"n": 0}

    def flaky_pdf(m, dest):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(18, "Invalid cross-device link")
        fake_pdf(m, dest)
    edit_note(note_of(store, job), 2, "Sasha")
    speakers.sync_notes(store, s, bank, flaky_pdf)
    assert speakers.load_voices(store.dir(job))["needs_render"] is True
    speakers.sync_notes(store, s, bank, flaky_pdf)  # no new edits, but the failed render is retried
    v = speakers.load_voices(store.dir(job))
    assert not v["needs_render"] and v["written"] == {1: "Robin", 2: "Sasha"}
    assert calls["n"] == 2


def test_similarity_and_centroid_caches_follow_sample_changes(tmp_path):
    """The People lists ask for the same pairs thousands of times; the caches must never outlive a change."""
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin")
    rng = np.random.default_rng(7)
    vec = lambda base: {"titanet": voices.unit(base + rng.normal(scale=0.05, size=DIM)).tolist()}
    a_base, b_base = rng.normal(size=DIM), rng.normal(size=DIM)
    for pid, base in (("voice-0001", a_base), ("voice-0002", b_base)):
        bank.people[pid] = {"name": None, "samples": []}
        bank.add_sample(pid, f"meeting:{pid}:1", vec(base), 10.0)
    first = bank.similarity("voice-0001", "voice-0002")
    assert bank.similarity("voice-0002", "voice-0001") == first  # symmetric, one cache entry
    # voice 2 learns a clip that sounds exactly like voice 1: the score must move, and match a fresh bank
    bank.add_sample("voice-0002", "meeting:x:2", vec(a_base), 30.0)
    moved = bank.similarity("voice-0001", "voice-0002")
    fresh = voices.VoiceBank(tmp_path / "other.json", "Robin")
    fresh.people.update({k: {**p, "samples": list(p["samples"])} for k, p in bank.people.items()})
    assert moved > first and moved == fresh.similarity("voice-0001", "voice-0002")
    assert bank.centroid("voice-0002") == fresh.centroid("voice-0002")
    bank.people["voice-0002"]["samples"][1]["weight"] = 0.1  # a re-weighted sample changes the centroid
    assert bank.centroid("voice-0002") == voices.mean_vector([s["vector"] for s in bank.people["voice-0002"]["samples"]], [10.0, 0.1])
    bank.remove_sample("meeting:x:2")
    assert bank.similarity("voice-0001", "voice-0002") == first
