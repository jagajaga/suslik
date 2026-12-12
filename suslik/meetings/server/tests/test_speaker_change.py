# SPDX-License-Identifier: AGPL-3.0-only
"""Saying a meeting's speaker is someone else (the apps' "Change…" on a speaker): the whole meeting follows - who
the transcript says spoke, who the summary says did what, the person the voice is linked to - swapping two speakers
works, and no name ever becomes someone's alias on the way."""

import json

import pytest

from app import attribution, speakers, voices

from helpers import SUMMARY
from test_people import AUTH, registry, world  # noqa: F401 - the fixture
from test_voices import OWNER, PETR, SASHA, run_meeting, scribe_for

# ----------------------------------------------------------------------------------------------- the summary


WRITTEN = {
    "title": "Budget",
    "description": "Robin and Speaker 2 went through the budget; Speaker 3 agreed.",
    "key_points": ["Speaker 2 wants a bigger budget", "Speaker 12 is not in this meeting"],
    "decisions": ["Speaker 3 signs off"],
    "action_items": [{"task": "Send the sheet to Speaker 3", "owner": "Speaker 2", "due": "Friday"},
                     {"task": "Book a room", "owner": "Robin", "due": ""}],
    "speakers": [{"speaker": 1, "name": "Robin", "role": "chair", "evidence": ""},
                 {"speaker": 2, "name": "", "role": "finance", "evidence": ""},
                 {"speaker": 3, "name": "", "role": "approves", "evidence": ""}],
    "_by_voice": {"1": "Robin"},
}


def test_a_named_speaker_takes_over_its_attributions():
    out = attribution.relabel(WRITTEN, {1: "Robin", 2: "Alex Kim"}, {1, 2, 3})
    assert out["description"] == "Robin and Alex Kim went through the budget; Speaker 3 agreed."
    assert out["key_points"] == ["Alex Kim wants a bigger budget", "Speaker 12 is not in this meeting"]
    assert out["action_items"][0] == {"task": "Send the sheet to Speaker 3", "owner": "Alex Kim", "due": "Friday"}
    assert out["speakers"][1]["name"] == "Alex Kim"
    assert WRITTEN["action_items"][0]["owner"] == "Speaker 2"                 # the summary as written is left alone


def test_swapping_two_speakers_swaps_what_they_did():
    first = attribution.relabel(WRITTEN, {1: "Robin", 2: "Alex Kim", 3: "Dana Lee"}, {1, 2, 3})
    written = {**first, "_by_voice": {"1": "Robin", "2": "Alex Kim", "3": "Dana Lee"}}   # summarized after naming
    out = attribution.relabel(written, {1: "Robin", 2: "Dana Lee", 3: "Alex Kim"}, {1, 2, 3})
    assert out["description"] == "Robin and Dana Lee went through the budget; Alex Kim agreed."
    assert out["action_items"][0]["owner"] == "Dana Lee"
    assert out["action_items"][0]["task"] == "Send the sheet to Alex Kim"
    assert [s["name"] for s in out["speakers"]] == ["Robin", "Dana Lee", "Alex Kim"]


def test_the_owner_changed_to_someone_else_and_a_name_taken_back():
    written = {**WRITTEN, "_by_voice": {"1": "Robin", "2": "Alex Kim"},
               "description": "Robin and Alex Kim talked.", "speakers": [
                   {"speaker": 1, "name": "Robin", "role": "chair", "evidence": ""},
                   {"speaker": 2, "name": "Alex Kim", "role": "finance", "evidence": "named"}]}
    out = attribution.relabel(written, {1: "Dana Lee"}, {1, 2})              # 1 is not me; 2 is nobody known
    assert out["description"] == "Dana Lee and Speaker 2 talked."
    assert out["speakers"][1] == {"speaker": 2, "name": "", "role": "finance", "evidence": ""}
    assert out["action_items"][1]["owner"] == "Dana Lee"


def test_a_guess_follows_the_name_but_a_shared_guess_is_nobodys():
    written = {**WRITTEN, "description": "Sasha and Speaker 3 talked to Sasha.",
               "speakers": [{"speaker": 2, "name": "Sasha", "role": "", "evidence": "hi Sasha"},
                            {"speaker": 3, "name": "Sasha", "role": "", "evidence": "hi Sasha"}]}
    out = attribution.relabel(written, {1: "Robin", 2: "Alex Kim"}, {1, 2, 3})
    assert out["description"] == "Sasha and Speaker 3 talked to Sasha."       # two speakers were "Sasha": left alone
    only = {**written, "speakers": written["speakers"][:1]}
    assert attribution.relabel(only, {1: "Robin", 2: "Alex Kim"}, {1, 2, 3})["description"] == \
        "Alex Kim and Speaker 3 talked to Alex Kim."
    unnamed = attribution.relabel(only, {1: "Robin"}, {1, 2, 3})               # still a guess: stays one
    assert unnamed is only


def test_nothing_changed_is_the_same_summary():
    assert attribution.relabel(WRITTEN, {1: "Robin"}, {1, 2, 3}) is WRITTEN
    assert attribution.relabel(SUMMARY, {}, {1, 2}) is SUMMARY
    assert attribution.relabel({"_error": "x"}, {2: "A"}, {2})["_error"] == "x"


# ----------------------------------------------------------------------------------------------- one meeting


def aliases(w) -> dict[str, set[str]]:
    reg = registry(w["db"])
    try:
        out: dict[str, set[str]] = {}
        for r in reg.db.execute("SELECT person_id, text FROM alias"):
            out.setdefault(reg.resolve(r["person_id"]), set()).add(r["text"])
        return out
    finally:
        reg.db.close()


def linked(w, voice) -> str | None:
    reg = registry(w["db"])
    try:
        return reg.by_identifier("voice", w["bank"].resolve_id(voice))
    finally:
        reg.db.close()


def bank_aliases(bank) -> dict[str, list[str]]:
    return {pid: sorted(p.get("aliases", [])) for pid, p in bank.people.items()
            if p.get("aliases") and pid != voices.OWNER_ID}


@pytest.fixture
def three(world, tmp_path):  # noqa: F811
    """A meeting of the owner and two others; the summary written when nobody else had a name."""
    w = world
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_2", 12), ("speaker_1", 10), ("speaker_2", 9))
    summary = {**WRITTEN, "speakers": WRITTEN["speakers"][1:], "description": "Speaker 2 and Speaker 3 talked."}
    summary.pop("_by_voice")
    job, _, _ = run_meeting(tmp_path, w["settings"], w["store"], w["bank"], p,
                            {"speaker_0": OWNER, "speaker_1": SASHA, "speaker_2": PETR}, "Voice_261007_090000.m4a",
                            summary=summary)
    v = speakers.load_voices(w["store"].dir(job))
    assert sorted(v["speakers"]) == [1, 2, 3] and v["speakers"][1]["person"] == voices.OWNER_ID
    return {**w, "job": job}


def name(w, n, name, person_id=None):
    body = {"name": name, **({"person_id": person_id} if person_id else {})}
    r = w["c"].post(f"/v1/recordings/{w['job']}/speakers/{n}/name", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def detail(w) -> dict:
    return w["c"].get(f"/v1/recordings/{w['job']}/detail", headers=AUTH).json()


def labels(d) -> dict[int, str]:
    return {s["speaker"]: s["label"] for s in d["speakers"]}


def test_changing_and_swapping_speakers_follows_through_the_meeting(three):
    w = three
    before = aliases(w)
    name(w, 2, "Alexander Petrov", w["ids"]["petrov"])
    name(w, 3, "Maria Ivanova", w["ids"]["maria"])
    d = detail(w)
    assert labels(d) == {1: "Robin", 2: "Alexander Petrov", 3: "Maria Ivanova"}
    assert d["summary"]["description"] == "Alexander Petrov and Maria Ivanova talked."
    assert d["summary"]["action_items"][0]["owner"] == "Alexander Petrov"
    voices_now = {n: s["person"] for n, s in speakers.load_voices(w["store"].dir(w["job"]))["speakers"].items()}
    assert linked(w, voices_now[2]) == w["ids"]["petrov"] and linked(w, voices_now[3]) == w["ids"]["maria"]

    # They were the other way round: say so one speaker at a time.
    name(w, 2, "Maria Ivanova", w["ids"]["maria"])
    name(w, 3, "Alexander Petrov", w["ids"]["petrov"])
    d = detail(w)
    assert labels(d) == {1: "Robin", 2: "Maria Ivanova", 3: "Alexander Petrov"}
    assert d["summary"]["description"] == "Maria Ivanova and Alexander Petrov talked."
    assert d["summary"]["action_items"][0]["owner"] == "Maria Ivanova"
    assert d["summary"]["action_items"][0]["task"] == "Send the sheet to Alexander Petrov"
    by = {t["speaker"] for t in d["turns"]}
    assert by == {1, 2, 3}                                                     # lines stay with their speakers
    now = {n: s["person"] for n, s in speakers.load_voices(w["store"].dir(w["job"]))["speakers"].items()}
    assert linked(w, now[2]) == w["ids"]["maria"] and linked(w, now[3]) == w["ids"]["petrov"]
    assert now[2] != now[3]
    # The PDF is drawn from the same.
    d_ = w["store"].dir(w["job"])
    m, _ = speakers.build_meeting(w["store"].read(w["job"]), d_, w["settings"], w["bank"], speakers.load_voices(d_),
                                  json.loads((d_ / "vault.json").read_text()))
    assert m.summary["action_items"][0]["owner"] == "Maria Ivanova"

    # No name became anyone's alias, in the registry or the voice bank.
    after = aliases(w)
    assert {p: a for p, a in after.items() if p in before} == before
    assert after.get(w["ids"]["petrov"]) == before[w["ids"]["petrov"]]
    assert after.get(w["ids"]["maria"]) == before[w["ids"]["maria"]]
    assert bank_aliases(w["bank"]) == {}


def test_a_new_name_you_and_unknown_add_no_aliases(three):
    w = three
    name(w, 2, "Alexander Petrov", w["ids"]["petrov"])
    before = aliases(w)
    r = name(w, 2, "Dana Lee")                                                 # a new name: a new person
    assert r["name"] == "Dana Lee"
    after = aliases(w)
    assert after[w["ids"]["petrov"]] == before[w["ids"]["petrov"]]           # "Dana Lee" is not Petrov's alias
    dana = [p for p, a in after.items() if "Dana Lee" in a]
    assert len(dana) == 1 and after[dana[0]] == {"Dana Lee"}                  # nor is "Alexander Petrov" hers
    assert name(w, 2, "me")["name"] == "Robin"                                 # "You"
    assert labels(detail(w))[2] == "Robin"
    name(w, 2, "")                                                             # someone else / unknown
    assert labels(detail(w))[2] != "Robin"                                    # (voice matching may know them)
    assert aliases(w) == after
    assert bank_aliases(w["bank"]) == {}
    owner = w["bank"].people[voices.OWNER_ID]
    assert not {"Dana Lee", "Alexander Petrov"} & set(owner.get("aliases", []))
