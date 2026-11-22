# SPDX-License-Identifier: AGPL-3.0-only
"""Who spoke one line: per-line corrections, learning from them, suggestions."""

import json
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from app import lines, speakers, voices
from app.main import LineWorker, create_app
from app.pipeline import run_once
from app.transcript import build_turns

import test_voices
from helpers import SUMMARY, TOKEN, Counter, FakeTelegram, deps, fake_pdf
from test_voices import OWNER, PETR, SASHA, SR, embedders, note_of, setup

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def w(text, sid, start, end, kind="word"):
    return {"text": text, "speaker_id": sid, "start": start, "end": end, "type": kind}


# --------------------------------------------------------------------------- turns with corrections


def test_a_corrected_line_is_its_own_turn_and_numbering_stays():
    words = [w("a", "s0", 0, 1), w(" ", "s0", 1, 1, "spacing"), w("b", "s0", 1, 2), w(" ", "s0", 2, 2, "spacing"),
             w("c", "s0", 2, 3), w(" ", "s1", 3, 3, "spacing"), w("d", "s1", 3, 4)]
    payload = {"words": words}
    base = build_turns(payload)
    assert [(t.speaker, t.text, t.w0, t.w1, t.by) for t in base] == [(1, "a b c", 0, 4, None), (2, "d", 6, 6, None)]
    turns = build_turns(payload, overrides=[{"w0": 2, "w1": 2, "speaker": 3}])
    assert [(t.speaker, t.text, t.w0, t.w1, t.by) for t in turns] == [
        (1, "a", 0, 0, None), (3, "b", 2, 2, "user"), (1, "c", 4, 4, None), (2, "d", 6, 6, None)]
    # a line given to the speaker after it stays a line of its own (its identity), Scribe's numbers stay
    turns = build_turns(payload, overrides=[{"w0": 4, "w1": 4, "speaker": 2, "by": "suggestion"}])
    assert [(t.speaker, t.text, t.by) for t in turns] == [(1, "a b", None), (2, "c", "suggestion"), (2, "d", None)]
    # a correction that empties speaker 1 leaves speaker 2 numbered 2
    turns = build_turns(payload, overrides=[{"w0": 0, "w1": 4, "speaker": 5}])
    assert [t.speaker for t in turns] == [5, 2]


def test_lines_are_found_by_word_range_or_shown_times():
    payload = {"words": [w("a", "s0", 0, 1.004), w("b", "s1", 2, 3), w("c", "s0", 4, 5.5)]}
    turns = build_turns(payload)
    assert [t.w0 for t in lines.locate(turns, [{"w0": 2, "w1": 2}, {"start": 0.0, "end": 1.0}])] == [2, 0]
    assert lines.locate(turns, [{"start": 2.0, "end": 3.0}, {"w0": 1, "w1": 1}]) == [turns[1]]  # same line once
    for bad in ({"start": 2.0, "end": 3.2}, {"w0": 0, "w1": 1}):
        try:
            lines.locate(turns, [bad])
            raise AssertionError("found a line that is not there")
        except KeyError:
            pass


def test_corrections_follow_their_time_range_into_a_new_transcript():
    new = {"words": [w("x", "a", 0, 1), w("y", "b", 1.2, 2), w("z", "b", 2.1, 3), w("q", "a", 3.5, 4)]}
    kept = [{"w0": 7, "w1": 9, "start": 1.1, "end": 3.05, "speaker": 4}, {"w0": 20, "w1": 21, "start": 9, "end": 10}]
    assert lines.remap_by_time(kept, new) == [{"w0": 1, "w1": 2, "start": 1.1, "end": 3.05, "speaker": 4}]


def test_line_windows_are_at_most_ten_seconds_and_short_lines_are_not_embedded(tmp_path):
    pieces = lines.split(np.zeros(int(23 * SR)))
    assert len(pieces) == 3 and sum(map(len, pieces)) == 23 * SR and all(abs(len(p) / SR - 23 / 3) < 0.01 for p in pieces)
    assert lines.split(np.zeros(5 * SR))[0].shape == (5 * SR,)
    calls = []
    loader = lambda p, start, dur: (calls.append((start, dur)), np.full(int(dur * SR), SASHA, np.float32))[1]  # noqa: E731
    assert lines.embed_span(tmp_path / "a.m4a", 3.0, 4.2, embedders(), loader) is None and calls == []
    e = lines.embed_span(tmp_path / "a.m4a", 3.0, 50.0, embedders(), loader)
    assert calls == [(3.0, lines.LINE_MAX_S)] and len(e["clips"]) == 3 and e["seconds"] == 30.0


# --------------------------------------------------------------------------- a meeting where Scribe merged two people

# speaker_0 is the owner, but Scribe also gave it Sasha's lines; speaker_1 is Petr.
SCRIPT = [("speaker_0", OWNER, 6), ("speaker_1", PETR, 4), ("speaker_0", SASHA, 5), ("speaker_1", PETR, 3),
          ("speaker_0", OWNER, 6), ("speaker_1", PETR, 3), ("speaker_0", SASHA, 4), ("speaker_1", PETR, 3),
          ("speaker_0", OWNER, 5), ("speaker_1", PETR, 3), ("speaker_0", SASHA, 6), ("speaker_1", PETR, 3),
          ("speaker_0", OWNER, 1.7), ("speaker_1", PETR, 3), ("speaker_0", OWNER, 5)]


def mixed_meeting():
    words, t = [], 0.0
    for sid, _, secs in SCRIPT:
        words.append({"text": f"w{len(words)}", "speaker_id": sid, "start": t, "end": t + secs, "type": "word"})
        words.append({"text": " ", "speaker_id": sid, "start": t + secs, "end": t + secs, "type": "spacing"})
        t += secs
    audio = np.zeros(int(t * SR) + SR, dtype=np.float32)
    for (_, voice, _), word in zip(SCRIPT, words[::2]):
        audio[int(word["start"] * SR):int(word["end"] * SR)] = voice
    return {"language_code": "rus", "text": "x", "words": words}, audio


def run_mixed(tmp_path, s, store, bank, name="Voice_261005_152926.m4a"):
    payload, audio = mixed_meeting()
    staged = tmp_path / "staged.part"
    staged.write_bytes(name.encode() * 200)
    meta, _ = store.create(sha256=str(abs(hash(name))).rjust(64, "0")[:64], staged_audio=staged, filename=name,
                           size=staged.stat().st_size, recorded_at=None)
    d = deps(transcribe=Counter(payload), summarize=Counter({**SUMMARY, "speakers": []}), telegram=FakeTelegram())
    d.embedders, d.bank, d.write_pdf = embedders(), bank, fake_pdf
    d.load_audio = loader(audio)
    assert run_once(store, s, d)
    assert store.read(meta["id"])["status"] == "done"
    return meta["id"], d


def loader(audio):
    def load(p, start=None, duration=None):
        if start is None:
            return audio
        return audio[int(start * SR):int((start + duration) * SR)]
    return load


def client(s, d):
    app = create_app(s, d, start_worker=False)
    return TestClient(app), app.state.line_worker


def line(turn) -> dict:
    return {"start": turn["start"], "end": turn["end"]}


def detail(c, job):
    r = c.get(f"/v1/recordings/{job}/detail", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def sasha_rows(turns):
    """Lines of the transcript that Sasha really said (by the script)."""
    starts = []
    t = 0.0
    for sid, voice, secs in SCRIPT:
        if voice == SASHA:
            starts.append(round(t, 2))
        t += secs
    return [x for x in turns if x["start"] in starts]


def test_giving_a_line_to_someone_teaches_and_suggests_the_rest(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    v = speakers.load_voices(store.dir(job))
    assert v["speakers"][1]["person"] == voices.OWNER_ID  # Scribe's mix still sounds mostly like the owner
    c, worker = client(s, d)
    before = detail(c, job)
    sasha = sasha_rows(before["turns"])
    assert len(sasha) == 3 and all(x["speaker"] == 1 for x in sasha)

    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(sasha[0])], "name": "Sasha"}, headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["speaker"] == 3 and body["name"] == "Sasha" and body["label"] == "Sasha"
    assert body["lines"] == [{"w0": sasha[0]["w0"], "w1": sasha[0]["w1"], "start": sasha[0]["start"],
                              "end": sasha[0]["end"], "speaker": 3}]
    assert body["line_suggestions"]["pending"] is True
    shown = {x["w0"]: x for x in body["turns"]}
    assert shown[sasha[0]["w0"]]["speaker"] == 3 and shown[sasha[0]["w0"]]["by"] == "user"
    assert [(p["speaker"], p["label"]) for p in body["speakers"]] == [(1, "Robin"), (2, "Speaker 2"), (3, "Sasha")]
    # playing "speaker 1" no longer plays Sasha; her new speaker has that line
    from app import asking
    assert sasha[0]["start"] not in [c.start for c in asking.pick_clips(store, "", 20, (job, 1))]
    assert [c.start for c in asking.pick_clips(store, "", 20, (job, 3))] == [sasha[0]["start"]]
    # a voice bank rebuild copes with a speaker that has no voiceprint yet
    speakers.rebuild(store, s, bank, fake_pdf)
    # the note, its file name and the PDF already follow
    note = note_of(store, job)
    text = note.read_text()
    assert note.name == "15-29 Бюджет на квартал — Sasha.md"
    assert 'speaker_3: "Sasha"' in text and f"**[00:00:10] Sasha:** w{sasha[0]['w0']}" in text
    # the notes sync does not read the new speaker_3 as the user naming anyone
    assert speakers.sync_notes(store, s, bank, fake_pdf) == []

    # background: learn, then suggest the other two Sasha lines (never the owner's)
    worker.drain()
    sasha_pid = bank.find_by_name("Sasha")
    src = f"lines:{job}:3"
    sample = next(x for x in bank.people[sasha_pid]["samples"] if x["source"] == src)
    assert sample["confirmed"] and len(sample["clips"]) == 1
    assert [n["source"] for n in bank.people[voices.OWNER_ID]["negatives"]] == [src]
    v = speakers.load_voices(store.dir(job))
    assert v["speakers"][3]["vector"] and v["lines_pending"] is False
    # speaker 1's voiceprint no longer contains Sasha's line
    assert v["speakers"][1]["lines_out"] == [f"{sasha[0]['w0']}-{sasha[0]['w1']}"]
    sug = c.get(f"/v1/recordings/{job}/lines/suggestions", headers=AUTH).json()
    assert sug["pending"] is False and len(sug["items"]) == 1
    item = sug["items"][0]
    assert (item["speaker"], item["label"], item["count"]) == (3, "Sasha", 2)
    assert {x["w0"] for x in item["lines"]} == {x["w0"] for x in sasha[1:]}

    # one tap applies them; applied suggestions are attributed but teach nothing on their own
    r = c.post(f"/v1/recordings/{job}/lines", headers=AUTH,
               json={"lines": [{"w0": x["w0"], "w1": x["w1"]} for x in item["lines"]], "speaker": 3, "suggested": True})
    assert r.status_code == 200 and r.json()["line_suggestions"]["items"] == []
    worker.drain()
    assert len(next(x for x in bank.people[sasha_pid]["samples"] if x["source"] == src)["clips"]) == 1
    rows = {x["w0"]: x for x in detail(c, job)["turns"]}
    assert all(rows[x["w0"]]["speaker"] == 3 and rows[x["w0"]]["by"] == "suggestion" for x in sasha[1:])
    assert note_of(store, job).read_text().count("Sasha:**") == 3

    # undo everything: back to Scribe, the speaker and what was learned go away
    r = c.post(f"/v1/recordings/{job}/lines/undo", json={"lines": [{"w0": x["w0"], "w1": x["w1"]} for x in sasha]},
               headers=AUTH)
    assert r.status_code == 200 and r.json()["removed"] == 3
    assert [p["speaker"] for p in r.json()["speakers"]] == [1, 2]
    worker.drain()
    assert all(x["source"] != src for x in bank.people[sasha_pid]["samples"])
    assert not bank.people[voices.OWNER_ID].get("negatives")
    v = speakers.load_voices(store.dir(job))
    assert 3 not in v["speakers"] and v["line_overrides"] == [] and v["speakers"][1]["lines_out"] == []
    text = note_of(store, job).read_text()
    assert "speaker_3" not in text and note_of(store, job).name == "15-29 Бюджет на квартал.md"
    assert speakers.sync_notes(store, s, bank, fake_pdf) == []


def test_targets_me_existing_speaker_new_and_short_lines(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, worker = client(s, d)
    turns = detail(c, job)["turns"]
    sasha = sasha_rows(turns)
    petr = [x for x in turns if x["speaker"] == 2]
    short = next(x for x in turns if x["end"] - x["start"] < 2)
    # a Petr line given to the owner ("me") lands on the owner's speaker
    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(petr[0])], "person": "me"}, headers=AUTH).json()
    assert r["speaker"] == 1 and r["person"] == voices.OWNER_ID
    # to an existing speaker by number
    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(petr[0])], "speaker": 2}, headers=AUTH).json()
    assert r["speaker"] == 2
    # two lines to someone new at once: one new anonymous voice
    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(x) for x in sasha[:2]], "new": True},
               headers=AUTH).json()
    assert r["speaker"] == 3 and r["name"] is None and r["label"].startswith("voice #") and len(r["lines"]) == 2
    new_pid = r["person"]
    # a short line keeps its label but teaches nothing
    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(short)], "person": new_pid}, headers=AUTH).json()
    assert r["speaker"] == 3
    worker.drain()
    sample = next(x for x in bank.people[new_pid]["samples"] if x["source"] == f"lines:{job}:3")
    assert len(sample["clips"]) == 2 and sample["weight"] == 9.0  # the 1.7 s line: labelled, not learned
    # Petr's line confirmed as speaker 2: a sample of speaker 2's voice, no counter-example (same person)
    assert any(x["source"] == f"lines:{job}:2" for x in bank.people[speakers.load_voices(store.dir(job))["speakers"][2]["person"]]["samples"])
    negs = {n["source"] for n in bank.people[voices.OWNER_ID].get("negatives", [])}
    assert negs == {f"lines:{job}:3"}
    assert not bank.people[speakers.load_voices(store.dir(job))["speakers"][2]["person"]].get("negatives")
    # "not them" on what the new voice learned from lines: forgotten and not learned again
    r = c.post(f"/v1/voices/{new_pid}/samples/lines:{job}:3/not", headers=AUTH)
    assert r.status_code == 200, r.text
    worker.add(job)
    worker.drain()
    assert all(x["source"] != f"lines:{job}:3" for x in bank.people[new_pid]["samples"])
    assert detail(c, job)["turns"][[x["w0"] for x in turns].index(sasha[0]["w0"])]["speaker"] == 3  # labels stay


def test_bad_requests(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, _ = client(s, d)
    first = detail(c, job)["turns"][0]
    url = f"/v1/recordings/{job}/lines"
    assert c.post(url, json={"lines": [line(first)], "speaker": 1}).status_code == 401
    assert c.post(url, json={"lines": [], "speaker": 1}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [{"start": "x", "end": 1}], "speaker": 1}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [{"start": 1}], "speaker": 1}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [line(first)]}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [line(first)], "speaker": 1, "new": True}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [line(first)], "name": "x" * 81}, headers=AUTH).status_code == 400
    assert c.post(url, json={"lines": [{"start": 999, "end": 1000}], "speaker": 1}, headers=AUTH).status_code == 404
    assert c.post(url, json={"lines": [line(first)], "speaker": 9}, headers=AUTH).status_code == 404
    assert c.post(url, json={"lines": [line(first)], "person": "voice-9999"}, headers=AUTH).status_code == 404
    assert c.post("/v1/recordings/20991231-000000-deadbeef/lines", json={"lines": [line(first)], "speaker": 1},
                  headers=AUTH).status_code == 404
    assert c.post(f"/v1/recordings/{job}/lines/suggestions/3/dismiss", headers=AUTH).status_code == 404
    assert speakers.load_voices(store.dir(job)).get("line_overrides") in (None, [])


def test_dismissed_suggestions_are_not_offered_again(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, worker = client(s, d)
    sasha = sasha_rows(detail(c, job)["turns"])
    c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(sasha[0])], "name": "Sasha"}, headers=AUTH)
    worker.drain()
    assert detail(c, job)["line_suggestions"]["items"][0]["count"] == 2
    r = c.post(f"/v1/recordings/{job}/lines/suggestions/3/dismiss", headers=AUTH)
    assert r.status_code == 200 and r.json()["items"] == []
    c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(sasha[0])], "name": "Sasha"}, headers=AUTH)
    worker.drain()
    assert detail(c, job)["line_suggestions"]["items"] == []


def test_suggestions_need_a_clear_margin(tmp_path, monkeypatch):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, worker = client(s, d)
    sasha = sasha_rows(detail(c, job)["turns"])
    c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(sasha[0])], "name": "Sasha"}, headers=AUTH)
    monkeypatch.setattr(lines, "SUGGEST_SCORE", 1.01)
    worker.drain()
    assert detail(c, job)["line_suggestions"] == {"pending": False, "items": []}
    monkeypatch.setattr(lines, "SUGGEST_SCORE", 0.5)
    monkeypatch.setattr(lines, "SUGGEST_MARGIN", 2.0)
    worker.add(job)
    speakers.save_voices(store.dir(job), {**speakers.load_voices(store.dir(job)), "lines_pending": True})
    worker.drain()
    assert detail(c, job)["line_suggestions"]["items"] == []


def test_suggestion_scoring_against_the_owner_and_the_labelled_lines():
    """Pure scoring: the owner (from their voice notes elsewhere) competes with the labelled lines."""
    bank = voices.VoiceBank(Path("/nonexistent/bank.json"), "Me")
    e = embedders()
    clip = lambda level: voices.pack({m: f(np.full(SR * 3, level, np.float32)) for m, f in e.items()})  # noqa: E731
    bank.people[voices.OWNER_ID]["samples"] = [
        {"source": "telegram:a.ogg", "vector": None, "clips": [clip(OWNER)], "weight": 3, "confirmed": True},
        {"source": "meeting:J:1", "vector": None, "clips": [clip(SASHA)] * 3, "weight": 3, "confirmed": True}]
    payload = {"words": [w("a", "s0", 0, 3), w("b", "s1", 3, 6), w("c", "s0", 6, 9), w("d", "s1", 9, 12),
                         w("e", "s0", 12, 15)]}
    v = {"speakers": {1: {"person": voices.OWNER_ID}, 3: {"person": "voice-0001"}},
         "line_overrides": [{"w0": 0, "w1": 0, "speaker": 3, "from": 1, "by": "user"}]}
    emb = {"0-0": {"clips": [clip(SASHA)], "seconds": 3}, "2-2": {"clips": [clip(SASHA)], "seconds": 3},
           "4-4": {"clips": [clip(OWNER)], "seconds": 3}, "1-1": {"clips": [clip(PETR)], "seconds": 3}}
    turns = build_turns(payload, overrides=v["line_overrides"])
    out = lines.suggest(bank, "J", v, turns, emb)
    # line 2-2 (Sasha) is suggested; the owner's own line is not; speaker 2's line is not a candidate;
    # the owner's sample from this very meeting (which holds Sasha) does not count for the owner
    assert [(i["speaker"], [x["w0"] for x in i["lines"]]) for i in out["items"]] == [(3, [2])]
    v["line_dismissed"] = ["2-2:3"]
    assert lines.suggest(bank, "J", v, turns, emb)["items"] == []
    # lines the user confirmed as the owner's make the owner a contender, never a suggestion for their own lines
    v["line_dismissed"] = []
    v["line_overrides"].append({"w0": 4, "w1": 4, "speaker": 1, "from": 1, "by": "user"})
    payload["words"].append(w("f", "s0", 15, 18))
    emb["5-5"] = {"clips": [clip(OWNER)], "seconds": 3}
    turns = build_turns(payload, overrides=v["line_overrides"])
    assert [(i["speaker"], [x["w0"] for x in i["lines"]]) for i in lines.suggest(bank, "J", v, turns, emb)["items"]] \
        == [(3, [2])]
    # a line the user confirmed is never suggested away, however it sounds
    v["line_overrides"].append({"w0": 2, "w1": 2, "speaker": 1, "from": 1, "by": "user"})
    turns = build_turns(payload, overrides=v["line_overrides"])
    assert lines.suggest(bank, "J", v, turns, emb)["items"] == []


def test_a_new_counter_example_cleans_what_the_person_learned_on_their_own():
    bank = voices.VoiceBank(Path("/nonexistent/bank.json"), "Me")
    e = embedders()
    clip = lambda level: voices.pack({m: f(np.full(SR * 3, level, np.float32)) for m, f in e.items()})  # noqa: E731
    vec = lambda level: {m: voices.unit(f(np.full(SR * 3, level, np.float32))).tolist() for m, f in e.items()}  # noqa: E731
    bank.people[voices.OWNER_ID]["samples"] = [
        {"source": "telegram:a.ogg", "vector": vec(OWNER), "clips": [clip(OWNER)] * 3, "weight": 3, "confirmed": True},
        {"source": "meeting:K:1", "vector": vec(OWNER), "clips": [clip(OWNER)] * 3, "weight": 3, "confirmed": False},
        {"source": "meeting:X:2", "vector": vec(SASHA), "clips": [clip(SASHA)] * 3, "weight": 3, "confirmed": False}]
    sasha = bank.new_person("Sasha")
    said = [clip(SASHA)]  # the fake models are noisy: one embedding, used twice
    changed = lines.apply_learning(bank, "J", {"lines:J:3": (sasha, said, 3.0)}, {(voices.OWNER_ID, "lines:J:3"): said})
    assert changed == {voices.OWNER_ID, sasha}
    assert [x["source"] for x in bank.people[voices.OWNER_ID]["samples"]] == ["telegram:a.ogg", "meeting:K:1"]
    assert bank.cleaned == [{"person": voices.OWNER_ID, "source": "meeting:X:2"}]
    # the same plan again changes nothing
    assert lines.apply_learning(bank, "J", {"lines:J:3": (sasha, said, 3.0)},
                                {(voices.OWNER_ID, "lines:J:3"): said}) == set()


def test_a_person_with_two_speakers_gets_the_one_still_speaking():
    raw = {"words": [w("a", "s0", 0, 1), w("b", "s1", 1, 2)]}
    v = {"speakers": {1: {"person": "owner", "seconds": 1.0}, 4: {"person": "owner", "seconds": 30.0, "lines": True}}}
    bank = voices.VoiceBank(Path("/nonexistent/bank.json"), "Me")
    assert speakers.line_target(bank, v, raw, {"person": "me"}) == (1, set())


def test_corrections_survive_a_revoice(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, worker = client(s, d)
    sasha = sasha_rows(detail(c, job)["turns"])
    c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(x) for x in sasha], "name": "Sasha"}, headers=AUTH)
    worker.drain()
    speakers.retranscribe(store, bank, job, keep_transcript=True)
    payload, audio = mixed_meeting()
    dd = deps(transcribe=Counter(payload), summarize=Counter({**SUMMARY, "speakers": []}), telegram=FakeTelegram())
    dd.embedders, dd.bank, dd.write_pdf, dd.load_audio = embedders(), bank, fake_pdf, loader(audio)
    assert run_once(store, s, dd)
    v = speakers.load_voices(store.dir(job))
    assert len(v["line_overrides"]) == 3 and v["lines_pending"] is True
    n = v["line_overrides"][0]["speaker"]
    assert bank.name(v["speakers"][n]["person"]) == "Sasha"
    rows = detail(c, job)["turns"]
    assert sum(1 for x in rows if x.get("by") == "user") == 3
    assert note_of(store, job).read_text().count("Sasha:**") == 3
    # the summarizer saw the corrected transcript
    assert dd.summarize.kwargs[0][0][0].count("Sasha:") == 3
    assert not (store.dir(job) / "lines.keep.json").exists()


def test_participants_leave_out_a_speaker_whose_lines_all_went_to_others(tmp_path):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, _ = client(s, d)
    speakers.name_speaker(store, s, bank, job, 2, "Pavel", fake_pdf)  # a wrong name, then every line corrected
    assert note_of(store, job).name.endswith("— Pavel.md")
    petr = [x for x in detail(c, job)["turns"] if x["speaker"] == 2]
    r = c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(x) for x in petr], "name": "Petr"}, headers=AUTH)
    assert [p["speaker"] for p in r.json()["speakers"]] == [1, 3]
    assert note_of(store, job).name == "15-29 Бюджет на квартал — Petr.md"
    rec = next(x for x in c.get("/v1/recordings", headers=AUTH).json()["recordings"] if x["id"] == job)
    assert sorted(p["speaker"] for p in rec["participants"]) == [1, 3]
    text = note_of(store, job).read_text()
    assert "speaker_2" not in text and 'speaker_3: "Petr"' in text


def test_line_worker_scans_for_pending_meetings():
    seen = []
    worker = LineWorker(seen.append, lambda: ["j1"])
    worker.add("j2")
    worker.add("j2")
    worker.drain()
    assert seen == ["j2"]


def test_without_voice_recognition_a_line_can_still_be_given_a_name(tmp_path):
    from helpers import settings
    s = settings(tmp_path)
    payload, _ = mixed_meeting()
    staged = tmp_path / "staged.part"
    staged.write_bytes(b"x" * 4000)
    from app.jobs import JobStore
    store = JobStore(s.data_dir)
    meta, _ = store.create(sha256="1" * 64, staged_audio=staged, filename="Voice_261005_152926.m4a", size=4000,
                           recorded_at=None)
    d = deps(transcribe=Counter(payload), summarize=Counter({**SUMMARY, "speakers": []}), telegram=FakeTelegram())
    d.write_pdf = fake_pdf
    assert run_once(store, s, d)
    c, worker = client(s, d)
    first = detail(c, meta["id"])["turns"][2]
    r = c.post(f"/v1/recordings/{meta['id']}/lines", json={"lines": [line(first)], "name": "Sasha"}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert (r.json()["speaker"], r.json()["label"]) == (3, "Sasha")
    assert 'speaker_3: "Sasha"' in note_of(store, meta["id"]).read_text()
    assert c.post(f"/v1/recordings/{meta['id']}/lines", json={"lines": [line(first)], "person": "me"},
                  headers=AUTH).status_code == 404
    worker.drain()
    assert detail(c, meta["id"])["line_suggestions"] == {"pending": False, "items": []}


def test_learning_stops_when_the_lines_changed_meanwhile(tmp_path, monkeypatch):
    s, store, bank = setup(tmp_path)
    job, d = run_mixed(tmp_path, s, store, bank)
    c, worker = client(s, d)
    sasha = sasha_rows(detail(c, job)["turns"])
    c.post(f"/v1/recordings/{job}/lines", json={"lines": [line(sasha[0])], "name": "Sasha"}, headers=AUTH)
    real = lines.embed_lines

    def meanwhile(*a, **k):  # the user corrects another line while the audio is being embedded
        out = real(*a, **k)
        v = speakers.load_voices(store.dir(job))
        v["line_overrides"].append({**v["line_overrides"][0], "w0": sasha[1]["w0"], "w1": sasha[1]["w1"]})
        speakers.save_voices(store.dir(job), v)
        return out
    monkeypatch.setattr(lines, "embed_lines", meanwhile)
    assert speakers.learn_lines(store, s, bank, d.embedders, job, d.load_audio, fake_pdf) == {"stale": True}
    assert not any(x["source"].startswith("lines:") for p in bank.people.values() for x in p["samples"])
