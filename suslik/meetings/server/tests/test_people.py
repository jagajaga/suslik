# SPDX-License-Identifier: AGPL-3.0-only
"""People registry integration: search, person cards, "same person?" answers, and voices linked to people.

Runs against a minimal fake of the bot's registry (tests/fake_registry). Point PEOPLE_REGISTRY_DIR at
a checkout of the real skill (openclaw/skills/people-registry) to run the same tests against it.
"""

import importlib
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import context, speakers
from app.main import create_app
from app.people import People

from helpers import TOKEN, fake_pdf
from test_voices import OWNER, PETR, SASHA, edit_note, note_of, run_meeting, scribe_for, setup

AUTH = {"Authorization": f"Bearer {TOKEN}"}
CODE = Path(os.environ.get("PEOPLE_REGISTRY_DIR") or Path(__file__).parent / "fake_registry")


def registry(db: Path):
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    return importlib.import_module("people_registry").Registry(db)


def seed(db: Path) -> dict:
    """A small registry: the owner, a Telegram + contacts person, a calendar-only person, a namesake."""
    reg = registry(db)
    ids = {}
    ids["owner"] = reg.new_person("Robin Rivera", "owner", owner=True)
    reg.add_identifier(ids["owner"], "voice", "owner", "meeting-sync", verified=True)
    reg.add_identifier(ids["owner"], "email", "robin@example.com", "calendar", verified=True)
    ids["petrov"] = reg.new_person("Alexander Petrov", "telegram")
    reg.add_identifier(ids["petrov"], "tg", "1001", "telegram")
    reg.add_identifier(ids["petrov"], "email", "a.petrov@acme.example", "google-contacts")
    reg.add_identifier(ids["petrov"], "phone", "+1 555 010-45-67", "google-contacts")
    reg.add_alias(ids["petrov"], "Sasha Petrov", "telegram")
    ids["maria"] = reg.new_person("Maria Ivanova", "calendar")
    reg.add_identifier(ids["maria"], "email", "maria.ivanova@example.org", "calendar")
    ids["maria2"] = reg.new_person("Maria Ivanova", "google-contacts")
    reg.add_identifier(ids["maria2"], "phone", "+1 555 0199", "google-contacts")
    reg.db.execute("INSERT INTO candidate(a, b, score, rule, evidence, created_at) VALUES (?,?,?,?,?,?)",
                   (ids["maria"], ids["maria2"], 0.95, "full_name", json.dumps({"why": "maria ivanova"}), 0))
    reg.db.close()
    return ids


@pytest.fixture
def world(tmp_path):
    """Two meetings (Sasha's voice, Petr's voice) + an app wired to a seeded registry and a calendar."""
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job1, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    job2, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": PETR}, "Voice_261006_101500.m4a")
    db = tmp_path / "people" / "people.db"
    db.parent.mkdir()
    ids = seed(db)
    cal = tmp_path / "calendar-events.jsonl"
    cal.write_text("\n".join(json.dumps(e) for e in [
        {"id": "e1", "summary": "Budget with Sasha", "start": "2026-09-01T10:00:00+02:00", "end": "2026-09-01T11:00:00+02:00",
         "attendees": ["a.petrov@acme.example", "robin@example.com"], "attendee_names": {"a.petrov@acme.example": "Alexander Petrov"}},
        {"id": "e2", "summary": "Unrelated", "start": "2026-09-02T10:00:00+02:00", "end": "2026-09-02T11:00:00+02:00",
         "attendees": ["x@y.z"]},
    ]))
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    d.people = People(CODE, db)
    d.calendar = context.Calendar(cal, None, ("robin@example.com",))
    c = TestClient(create_app(s, d, start_worker=False))
    voices = {"sasha": speakers.load_voices(store.dir(job1))["speakers"][2]["person"],
              "petr": speakers.load_voices(store.dir(job2))["speakers"][2]["person"]}
    return {"c": c, "ids": ids, "db": db, "bank": bank, "store": store, "jobs": (job1, job2), "voices": voices,
            "people": d.people, "settings": s}


def voice_owner(w, voice):
    reg = registry(w["db"])
    try:
        pid = reg.by_identifier("voice", voice)
        return pid, (reg.person(pid)["display_name"] if pid else None)
    finally:
        reg.db.close()


def test_registry_missing_fails_open(tmp_path):
    s, store, bank = setup(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261005_152926.m4a")
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf = bank, {"x": None}, fake_pdf
    d.people = People(tmp_path / "no-code", tmp_path / "no.db")
    c = TestClient(create_app(s, d, start_worker=False))
    assert c.get("/v1/people?q=x", headers=AUTH).status_code == 503
    assert c.get("/v1/people/questions", headers=AUTH).status_code == 503
    voice = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    r = c.post(f"/v1/voices/{voice}/name", json={"name": "Sasha Petrov"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["name"] == "Sasha Petrov"   # naming never depends on the registry
    assert not (tmp_path / "no.db").exists()                             # and never creates a stray database
    # code present but database not mounted: still off, and nothing is created
    (tmp_path / "missing").mkdir()
    d.people = People(CODE, tmp_path / "missing" / "people.db")
    c = TestClient(create_app(s, d, start_worker=False))
    assert c.get("/v1/people?q=x", headers=AUTH).status_code == 503
    assert not d.people.available and not (tmp_path / "missing" / "people.db").exists()


def test_people_endpoints_need_the_token(world):
    assert world["c"].get("/v1/people?q=a").status_code == 401
    assert world["c"].get(f"/v1/people/{world['ids']['petrov']}").status_code == 401


def test_search_by_name_prefix_email_and_phone(world):
    c, ids = world["c"], world["ids"]

    def found(q):
        return [p["id"] for p in c.get("/v1/people", params={"q": q}, headers=AUTH).json()["people"]]

    assert found("alex") == [ids["petrov"]]
    assert found("petrov ale") == [ids["petrov"]]          # any word order, word prefixes
    assert found("Sasha") == [ids["petrov"]]               # other names count
    assert found("acme.example") == [ids["petrov"]]             # email substring
    assert found("a.petrov@acme.example") == [ids["petrov"]]
    assert found("4567") == [ids["petrov"]]                # phone digits
    assert set(found("maria")) == {ids["maria"], ids["maria2"]}
    assert found("nobody-like-this") == []
    row = c.get("/v1/people", params={"q": "alex"}, headers=AUTH).json()["people"][0]
    assert row["name"] == "Alexander Petrov" and row["aliases"] == ["Sasha Petrov"]
    assert row["sources"] == ["telegram", "contacts"] and set(row["hints"]) == {"acme.example", "…4567"}
    assert row["recordings"] == 0 and row["voices"] == []


def test_people_with_recordings_come_first(world):
    c, ids, w = world["c"], world["ids"], world
    c.post(f"/v1/voices/{w['voices']['petr']}/name", json={"name": "Maria Ivanova", "person_id": ids["maria2"]}, headers=AUTH)
    reg = registry(w["db"])
    just_maria = reg.new_person("Maria", "telegram")                         # matches "maria" exactly, never met
    reg.db.close()
    rows = c.get("/v1/people", params={"q": "maria"}, headers=AUTH).json()["people"]
    assert [r["id"] for r in rows] == [ids["maria2"], just_maria, ids["maria"]]
    assert rows[0]["recordings"] == 1 and rows[0]["voices"] == [w["voices"]["petr"]] and "voice" in rows[0]["sources"]
    everyone = c.get("/v1/people", headers=AUTH).json()["people"]          # empty query: people with voices
    assert [r["id"] for r in everyone] == [ids["owner"], ids["maria2"]] and everyone[0]["recordings"] == 2


def test_naming_a_voice_links_it_and_renaming_moves_it(world):
    c, w = world["c"], world
    sasha = w["voices"]["sasha"]
    c.post(f"/v1/voices/{sasha}/name", json={"name": "Alexander Petrov"}, headers=AUTH)
    assert voice_owner(w, sasha) == (w["ids"]["petrov"], "Alexander Petrov")   # unique full name: that person
    assert w["bank"].people[sasha]["registry_name"] == "Alexander Petrov"
    # the person card now shows the meetings the voice spoke in
    card = c.get(f"/v1/people/{sasha}", headers=AUTH).json()                   # looked up by voice id
    assert card["id"] == w["ids"]["petrov"] and [r["id"] for r in card["recordings"]] == [w["jobs"][0]]
    assert card["voices"][0] == {"id": sasha, "label": "Alexander Petrov", "named": True, "owner": False, "meetings": 1}

    petr = w["voices"]["petr"]
    c.post(f"/v1/voices/{petr}/name", json={"name": "Pyotr"}, headers=AUTH)
    first, _ = voice_owner(w, petr)
    assert first and first not in w["ids"].values()                            # a new voice person
    c.post(f"/v1/voices/{petr}/name", json={"name": "Pyotr Ivanov"}, headers=AUTH)
    assert voice_owner(w, petr) == (first, "Pyotr Ivanov")                     # voice-only person: renamed


def test_picked_person_is_linked_even_when_the_name_is_ambiguous(world):
    c, w = world["c"], world
    sasha = w["voices"]["sasha"]
    r = c.post(f"/v1/voices/{sasha}/name", json={"name": "Maria Ivanova", "person_id": w["ids"]["maria"]}, headers=AUTH)
    assert r.status_code == 200
    assert voice_owner(w, sasha)[0] == w["ids"]["maria"]
    # the same works when naming one speaker in one meeting; the voice bank unites the two same-named
    # voices and the surviving voice follows the latest pick
    job2 = w["jobs"][1]
    c.post(f"/v1/recordings/{job2}/speakers/2/name", json={"name": "Maria Ivanova", "person_id": w["ids"]["maria2"]}, headers=AUTH)
    assert w["bank"].resolve_id(w["voices"]["petr"]) == sasha
    assert voice_owner(w, sasha)[0] == w["ids"]["maria2"]
    assert c.post(f"/v1/voices/{sasha}/name", json={"name": "X", "person_id": "../etc"}, headers=AUTH).status_code == 400


def test_obsidian_names_and_voice_merges_reach_the_registry(world):
    c, w = world["c"], world
    sasha, petr = w["voices"]["sasha"], w["voices"]["petr"]
    edit_note(note_of(w["store"], w["jobs"][0]), 2, "Alexander Petrov")
    with speakers.VOICE_LOCK:
        speakers.sync_notes(w["store"], w["settings"], w["bank"], fake_pdf)
    assert voice_owner(w, sasha)[0] == w["ids"]["petrov"]
    # Petr's voice is named separately (a new person), then the user unites the two voices
    c.post(f"/v1/voices/{petr}/name", json={"name": "Sanya"}, headers=AUTH)
    other, _ = voice_owner(w, petr)
    assert other != w["ids"]["petrov"]
    c.post(f"/v1/voices/{petr}/merge", json={"into": sasha}, headers=AUTH)
    reg = registry(w["db"])
    try:
        assert reg.resolve(other) == w["ids"]["petrov"]                       # the two people are one now
        assert reg.by_identifier("voice", petr) == w["ids"]["petrov"]
    finally:
        reg.db.close()


def test_backfill_links_named_voices_once(world):
    w = world
    bank, sasha = w["bank"], w["voices"]["sasha"]
    bank.people[sasha]["name"] = "Alexander Petrov"                            # named before the registry existed
    assert w["people"].backfill(bank) == 1
    assert voice_owner(w, sasha)[0] == w["ids"]["petrov"]
    assert w["people"].backfill(bank) == 0                                     # idempotent


def test_person_card_has_names_identifiers_events_and_recordings(world):
    c, w = world["c"], world
    c.post(f"/v1/voices/{w['voices']['sasha']}/name", json={"name": "Alexander Petrov"}, headers=AUTH)
    card = c.get(f"/v1/people/{w['ids']['petrov']}", headers=AUTH).json()
    assert card["name"] == "Alexander Petrov" and card["aliases"] == ["Sasha Petrov"]
    kinds = {(i["kind"], i["value"]) for i in card["identifiers"]}
    assert {("tg", "1001"), ("email", "a.petrov@acme.example"), ("phone", "15550104567")} <= kinds
    assert [e["title"] for e in card["events"]] == ["Budget with Sasha"]
    assert card["events"][0]["start"] == "2026-09-01T10:00:00+02:00" and card["events"][0]["attendees"] == ["Alexander Petrov"]
    assert len(card["recordings"]) == 1 and card["recordings"][0]["participants"]
    assert c.get("/v1/people/p_0000000000", headers=AUTH).status_code == 404
    assert c.get("/v1/people/voice-9999", headers=AUTH).status_code == 404


def test_rename_alias_same_different_split(world):
    c, w, ids = world["c"], world, world["ids"]
    sasha = w["voices"]["sasha"]
    c.post(f"/v1/voices/{sasha}/name", json={"name": "Alexander Petrov"}, headers=AUTH)

    r = c.post(f"/v1/people/{ids['petrov']}/rename", json={"name": "Alex Petrov"}, headers=AUTH).json()
    assert r["name"] == "Alex Petrov" and "Alexander Petrov" in r["aliases"] and r["relabelled"] >= 1
    assert w["bank"].name(sasha) == "Alex Petrov"                              # the voice and its meetings follow
    assert note_of(w["store"], w["jobs"][0]).name.endswith("— Alex Petrov.md")
    assert voice_owner(w, sasha)[0] == ids["petrov"]                           # and the voice stays with them

    r = c.post(f"/v1/people/{ids['petrov']}/alias", json={"text": "Шурик"}, headers=AUTH).json()
    assert "Шурик" in r["aliases"]
    r = c.post(f"/v1/people/{ids['petrov']}/alias", json={"text": "Шурик", "remove": True}, headers=AUTH).json()
    assert "Шурик" not in r["aliases"]
    assert c.post(f"/v1/people/{ids['petrov']}/alias", json={"text": " "}, headers=AUTH).status_code == 400

    r = c.post(f"/v1/people/{ids['maria']}/different", json={"other": ids["maria2"]}, headers=AUTH)
    assert r.status_code == 200
    assert c.get("/v1/people/questions", headers=AUTH).json()["remaining"] == 0   # no longer asked
    r = c.post(f"/v1/people/{ids['maria']}/same", json={"other": ids["maria2"]}, headers=AUTH).json()
    assert r["id"] == ids["maria"] and "…0199" in r["hints"]                   # changed their mind: merged anyway
    assert c.get(f"/v1/people/{ids['maria2']}", headers=AUTH).json()["id"] == ids["maria"]

    r = c.post(f"/v1/people/{ids['petrov']}/split", json={"kind": "email", "value": "a.petrov@acme.example"}, headers=AUTH).json()
    assert r["from"] == ids["petrov"] and r["person"] != ids["petrov"]
    card = c.get(f"/v1/people/{ids['petrov']}", headers=AUTH).json()
    assert not any(i["kind"] == "email" for i in card["identifiers"]) and card["events"] == []
    assert c.post(f"/v1/people/{ids['petrov']}/split", json={"kind": "email", "value": "x@y.z"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/people/{ids['owner']}/split", json={"kind": "voice", "value": "owner"}, headers=AUTH).status_code == 400
    r = c.post(f"/v1/people/{ids['petrov']}/split", json={"kind": "voice", "value": sasha}, headers=AUTH).json()
    assert voice_owner(w, sasha) == (r["person"], "Alex Petrov")               # named after the voice


def test_not_a_person_leaves_search_and_comes_back_when_unmarked(world):
    c, ids = world["c"], world["ids"]
    pid = ids["maria2"]
    assert c.post(f"/v1/people/{pid}/not-person", json={"what": "robot"}, headers=AUTH).status_code == 400
    assert c.post(f"/v1/people/{ids['owner']}/not-person", json={"what": "bot"}, headers=AUTH).status_code == 400
    r = c.post(f"/v1/people/{pid}/not-person", json={"what": "bot"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["id"] == pid and r.json()["notPerson"] == "bot"
    found = {p["id"] for p in c.get("/v1/people", params={"q": "Maria Ivanova"}, headers=AUTH).json()["people"]}
    assert found == {ids["maria"]}                                            # no longer one of his people
    assert c.get(f"/v1/people/{pid}", headers=AUTH).json()["notPerson"] == "bot"    # still shown on its own
    assert c.post(f"/v1/people/{pid}/rename", json={"name": "X"}, headers=AUTH).status_code == 404
    assert [(r["id"], r["name"], r["what"]) for r in c.get("/v1/people/not-people", headers=AUTH).json()["records"]] == [
        (pid, "Maria Ivanova", "bot")]
    r = c.delete(f"/v1/people/{pid}/not-person", headers=AUTH)
    assert r.status_code == 200 and r.json()["notPerson"] is None
    found = {p["id"] for p in c.get("/v1/people", params={"q": "Maria Ivanova"}, headers=AUTH).json()["people"]}
    assert found == {ids["maria"], pid}
    assert c.get("/v1/people/not-people", headers=AUTH).json()["records"] == []
    assert c.delete("/v1/people/p_0000000000/not-person", headers=AUTH).status_code == 404


def test_same_person_questions(world):
    c, ids = world["c"], world["ids"]
    q = c.get("/v1/people/questions", params={"n": 5}, headers=AUTH).json()
    assert q["remaining"] == 1 and len(q["groups"]) == 1
    g = q["groups"][0]
    assert {m["id"] for m in g["members"]} == {ids["maria"], ids["maria2"]} and g["rule"] == "full_name"
    assert {tuple(m["sources"]) for m in g["members"]} == {("calendar",), ("contacts",)}
    members = [m["id"] for m in g["members"]]
    bad = [({"members": members, "verdict": "maybe"}, 400), ({"members": members[:1], "verdict": "same"}, 400),
           ({"members": members, "verdict": "same", "picks": [0]}, 400), ({"members": members, "verdict": "same", "picks": [5]}, 400),
           ({"members": [members[0], "p_0000000000"], "verdict": "same"}, 404)]
    for body, code in bad:
        assert c.post("/v1/people/questions/answer", json=body, headers=AUTH).status_code == code, body
    r = c.post("/v1/people/questions/answer", json={"members": members, "verdict": "skip"}, headers=AUTH).json()
    assert r == {"person": None, "remaining": 0}
    reg = registry(world["db"])
    reg.db.execute("UPDATE candidate SET state='pending'")
    reg.db.close()
    r = c.post("/v1/people/questions/answer", json={"members": members, "verdict": "same"}, headers=AUTH).json()
    assert r["person"] in members and r["remaining"] == 0
    assert c.get(f"/v1/people/{members[1]}", headers=AUTH).json()["id"] == r["person"]


def test_suggestions_offer_the_one_registry_person_with_that_full_name(world, monkeypatch):
    c, w = world["c"], world
    from app import suggest

    def fake(store, bank, pid, **kw):
        return [suggest.Suggestion(name="Alexander Petrov", meetings=2), suggest.Suggestion(name="Maria Ivanova", meetings=1),
                suggest.Suggestion(name="Sasha", meetings=1)]
    monkeypatch.setattr(suggest, "suggest", fake)
    reg = registry(w["db"])
    reg.add_alias(w["ids"]["petrov"], "Sasha", "telegram")               # the only "Sasha" - still just a first name
    reg.db.close()
    sugs = c.get(f"/v1/voices/{w['voices']['sasha']}", headers=AUTH).json()["suggestions"]
    by = {s["name"]: s for s in sugs}
    assert by["Alexander Petrov"]["person_id"] == w["ids"]["petrov"]
    assert "person_id" not in by["Maria Ivanova"]          # two Marias: never guess between them
    assert "person_id" not in by["Sasha"]                  # a first name alone never matches


def test_unnaming_a_wrongly_named_voice(world):
    """Named from one meeting, but the voice was someone else: take the name back everywhere."""
    c, w = world["c"], world
    sasha = w["voices"]["sasha"]
    c.post(f"/v1/voices/{sasha}/name", json={"name": "Alexander Petrov"}, headers=AUTH)
    note = lambda: Path(json.loads((w["store"].dir(w["jobs"][0]) / "vault.json").read_text())["note"])
    assert "Alexander Petrov" in note().read_text() and "Alexander Petrov" in note().name

    r = c.post(f"/v1/voices/{sasha}/unname", headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json() == {"person": sasha, "was": "Alexander Petrov", "meetings": 1, "relabelled": 1}
    assert not w["bank"].people[sasha].get("name") and "registry_name" not in w["bank"].people[sasha]
    assert voice_owner(w, sasha) == (None, None)                                  # registry link removed
    assert "Alexander Petrov" not in note().read_text() and "Alexander Petrov" not in note().name  # anonymous again
    assert w["bank"].people[sasha]["samples"]                                       # the voice itself is kept
    # now the name can go to a different voice without being merged back into this one
    petr = w["voices"]["petr"]
    assert c.post(f"/v1/voices/{petr}/name", json={"name": "Alexander Petrov"}, headers=AUTH).json()["person"] == petr

    assert c.post(f"/v1/voices/{sasha}/unname", headers=AUTH).status_code == 400   # no name to forget
    assert c.post("/v1/voices/owner/unname", headers=AUTH).status_code == 400
    assert c.post("/v1/voices/voice-9999/unname", headers=AUTH).status_code == 404
    assert c.post(f"/v1/voices/{sasha}/unname").status_code == 401
