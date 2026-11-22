# SPDX-License-Identifier: AGPL-3.0-only
"""Speaker -> person matching from the summary's guesses (app/match.py)."""

import json

from app import match

INVITEES = ["Ivan Petrov", "Jordan Patel", "Priya Nair", "S Okafor"]
GUESSES = [
    {"speaker": 3, "name": "Robin", "role": "host", "evidence": "voice"},
    {"speaker": 5, "name": "Ваня Петров", "role": "expert", "evidence": "«как Ваня Петров говорит»"},
    {"speaker": 8, "name": "Джордан Пател", "role": "languages", "evidence": "«Джордан, который Пател»"},
    {"speaker": 11, "name": "", "role": "listener", "evidence": ""},
    {"speaker": 20, "name": "Прия Наир", "role": "ops", "evidence": "«Прия, расскажи…» — «Да, всем привет»"},
]


def fake(answer):
    calls = []

    def call(system, user, schema):
        calls.append(user)
        return answer
    call.calls = calls
    return call


def test_request_lists_only_unnamed_speakers_with_a_guess():
    user = match.request(GUESSES, {5, 8, 11, 20}, INVITEES, ["Sasha"], "Robin")
    assert "Speaker 5" in user and "Speaker 8" in user and "Speaker 20" in user
    assert "Speaker 3" not in user and "Speaker 11" not in user   # named already / no guess
    assert "- Ivan Petrov" in user and "- Sasha" in user


def test_nothing_to_match_needs_no_model_call(tmp_path):
    call = fake({"matches": []})
    assert match.compute(tmp_path, {"speakers": GUESSES[:1]}, 1.0, {3}, INVITEES, [], "Robin", {"robin"}, call) == {}
    assert call.calls == []
    assert match.load(tmp_path, 1.0) == {}


def test_clean_keeps_evidence_backed_matches_and_exact_invitees():
    raw = {"matches": [
        {"speaker": 5, "name": "Ivan Petrov", "invitee": "ivan petrov", "confidence": 0.93, "evidence": "«как Ваня Петров говорит»"},
        {"speaker": 8, "name": "Jordan Patel", "invitee": "Jordan Patel", "confidence": 1.4, "evidence": "named"},
        {"speaker": 20, "name": "Priya Nair", "invitee": "", "confidence": 0.8, "evidence": ""},      # no evidence
        {"speaker": 3, "name": "Someone", "invitee": "", "confidence": 0.9, "evidence": "x"},               # named speaker
        {"speaker": 11, "name": "Robin", "invitee": "", "confidence": 0.9, "evidence": "x"},              # the owner
        {"speaker": "x", "name": "Bad", "invitee": "", "confidence": 0.9, "evidence": "x"},
    ]}
    out = match.clean(raw, {5, 8, 11, 20}, INVITEES, {"robin"})
    assert out == {
        5: {"name": "Ivan Petrov", "invitee": True, "confidence": 0.93, "evidence": "«как Ваня Петров говорит»"},
        8: {"name": "Jordan Patel", "invitee": True, "confidence": 1.0, "evidence": "named"},
    }


def test_one_person_for_two_speakers_keeps_the_clearer_one():
    raw = {"matches": [
        {"speaker": 1, "name": "Tom Becker", "invitee": "", "confidence": 0.7, "evidence": "«Том очень правильно сказал»"},
        {"speaker": 12, "name": "Tom Becker", "invitee": "", "confidence": 0.9, "evidence": "«Да, Том?» then speaks"},
    ]}
    out = match.clean(raw, {1, 12}, [], set())
    assert out[12]["confidence"] == 0.9
    assert 1 not in out            # halved to 0.35: below what is shown


def test_low_confidence_is_not_suggested():
    raw = {"matches": [{"speaker": 4, "name": "Dmitry", "invitee": "", "confidence": 0.45, "evidence": "«Дима?»"}]}
    assert match.clean(raw, {4}, [], set()) == {}


def test_stored_matches_follow_the_summary(tmp_path):
    call = fake({"matches": [{"speaker": 5, "name": "Ivan Petrov", "invitee": "Ivan Petrov", "confidence": 0.9,
                              "evidence": "named"}]})
    out = match.compute(tmp_path, {"speakers": GUESSES}, 10.0, {5, 8, 20}, INVITEES, [], "Robin", {"robin"}, call)
    assert out[5]["name"] == "Ivan Petrov" and len(call.calls) == 1
    assert match.load(tmp_path, 10.0) == out
    assert match.load(tmp_path, 11.0) is None      # the summary changed: match again
    assert json.loads((tmp_path / match.MATCH_FILE).read_text())["summary_mtime"] == 10.0
