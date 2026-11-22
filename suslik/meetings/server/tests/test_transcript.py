# SPDX-License-Identifier: AGPL-3.0-only
from app.transcript import build_turns, duration_label, hms, render_markdown, render_plain, speaker_count


def w(text, sid, start, end=None, kind="word"):
    return {"text": text, "speaker_id": sid, "start": start, "end": end if end is not None else start + 0.3, "type": kind}


def sp(sid, start):
    return w(" ", sid, start, start, "spacing")


def test_turns_numbered_by_first_appearance_and_grouped():
    payload = {"words": [
        w("Привет,", "speaker_3", 0.0), sp("speaker_3", 0.3), w("как", "speaker_3", 0.4), sp("speaker_0", 0.7),
        w("Нормально.", "speaker_0", 1.0), sp("speaker_0", 1.3), w("А", "speaker_0", 1.4),
        sp("speaker_3", 1.7), w("Тоже.", "speaker_3", 2.0),
    ]}
    turns = build_turns(payload)
    assert [(t.speaker, t.text) for t in turns] == [(1, "Привет, как"), (2, "Нормально. А"), (1, "Тоже.")]
    assert turns[1].start == 1.0
    assert speaker_count(turns) == 2


def test_audio_events_and_spacing_never_become_speakers():
    payload = {"words": [
        w("Я", "speaker_0", 0.0), sp("speaker_1", 0.3), w("[шум дороги]", "speaker_1", 0.5, kind="audio_event"),
        sp("speaker_0", 0.9), w("еду.", "speaker_0", 1.0),
    ]}
    turns = build_turns(payload)
    assert [(t.speaker, t.text) for t in turns] == [(1, "Я [шум дороги] еду.")]


def test_leading_audio_event_attaches_to_first_turn():
    payload = {"words": [w("[music]", "speaker_5", 0.0, kind="audio_event"), sp("speaker_0", 0.5), w("hi", "speaker_0", 1.0)]}
    assert [(t.speaker, t.text) for t in build_turns(payload)] == [(1, "[music] hi")]


def test_long_pause_starts_new_paragraph_for_same_speaker():
    payload = {"words": [w("one", "s0", 0.0, 0.5), sp("s0", 0.5), w("two", "s0", 4.0, 4.5)]}
    turns = build_turns(payload)
    assert [(t.speaker, t.text, t.start) for t in turns] == [(1, "one", 0.0), (1, "two", 4.0)]


def test_flat_text_fallback_when_no_words():
    assert [(t.speaker, t.text) for t in build_turns({"text": "  just   text "})] == [(1, "just text")]
    assert build_turns({"text": ""}) == []


def test_rendering_and_time_labels():
    turns = build_turns({"words": [w("hi", "a", 3725.0), sp("b", 3726), w("yo", "b", 3727.0)]})
    assert hms(3725.9) == "01:02:05"
    assert duration_label(531.9) == "8:52"
    assert duration_label(3725) == "1:02:05"
    assert render_plain(turns) == "[01:02:05] Speaker 1: hi\n[01:02:07] Speaker 2: yo"
    assert render_markdown(turns, {2: "Alex"}) == "**[01:02:05] Speaker 1:** hi\n\n**[01:02:07] Alex:** yo"
    assert render_markdown(turns, {}, {1: "Bo"}) == "**[01:02:05] Speaker 1 (Bo?):** hi\n\n**[01:02:07] Speaker 2:** yo"
    assert render_plain(turns, {1: "Robin"}) == "[01:02:05] Robin: hi\n[01:02:07] Speaker 2: yo"
