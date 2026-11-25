# SPDX-License-Identifier: AGPL-3.0-only
"""A meeting's emoji and the people its calendar title names: from the summary, or filled later in batches;
names compared across scripts by transliteration; the owner by the API's "me" and the owner's own names."""
import hashlib
import json

from fastapi.testclient import TestClient

from app import looks, speakers, suggest, summarize, voice_eval, voices
from app.jobs import JobStore
from app.main import create_app

from helpers import SUMMARY, TOKEN, deps, settings


def done_job(store: JobStore, summary: dict, **meta) -> str:
    staged = store.jobs.parent / f"staged-{len(list(store.jobs.iterdir()))}.m4a"
    staged.write_bytes(b"x")
    job = store.create(sha256=hashlib.sha256(staged.name.encode()).hexdigest(), staged_audio=staged,
                       filename="Voice_261005_152926.m4a", size=1, recorded_at=None)[0]["id"]
    store.update(job, status="done", stage="done", meeting_start="2026-10-05T15:29:26", duration_s=60, **meta)
    (store.dir(job) / "summary.json").write_text(json.dumps(summary, ensure_ascii=False))
    return job


def test_summary_schema_asks_for_the_emoji_and_the_title_people():
    props = summarize.SUMMARY_SCHEMA["properties"]
    assert props["emoji"] == {"type": "string"} and "emoji" in summarize.SUMMARY_SCHEMA["required"]
    assert props["title_people"]["items"] == {"type": "string"}
    assert "emoji:" in summarize.SYSTEM and "title_people:" in summarize.SYSTEM


def test_clean_emoji_takes_one_emoji_only():
    assert looks.clean_emoji(" 🍽️ ") == "🍽️"
    assert looks.clean_emoji("👩‍💻") == "👩‍💻"
    for bad in ("", None, "dinner", "🍽 dinner", ":)", "🎉" * 9, "1️⃣"):
        assert looks.clean_emoji(bad) is None, bad


def test_fill_writes_the_look_and_the_list_shows_the_emoji(tmp_path):
    s = settings(tmp_path)
    store = JobStore(s.data_dir)
    old = done_job(store, SUMMARY, calendar={"title": "Обед с Сашей", "attendees": []})
    fresh = done_job(store, {**SUMMARY, "emoji": "💰", "title_people": [], "_calendar_title": ""})
    store.update(fresh, emoji="💰")
    failed = done_job(store, {**SUMMARY, "_error": "down"})
    asked = []

    def call(system, user, schema):
        asked.append(user)
        assert schema is looks.SCHEMA
        return {"meetings": [{"id": old, "emoji": "🍝", "title_people": ["Саша", "Robin"]}]}

    assert looks.fill(store, call, ["Robin"], {}, now=1e9) == [old]
    assert len(asked) == 1 and old in asked[0] and fresh not in asked[0] and failed not in asked[0]
    assert "Обед с Сашей" in asked[0]
    assert store.read(old)["emoji"] == "🍝"
    assert looks.title_people(store.dir(old), store.read(old)) == ["Саша", "Robin"]
    # the owner is never offered for an unknown voice
    assert suggest.names_in_title("Обед с Сашей", ["Robin"], read=looks.title_people(store.dir(old), store.read(old))) == ["Саша"]
    state = {}
    assert looks.fill(store, call, ["Robin"], state, now=2e9) == []      # nothing left to ask
    c = TestClient(create_app(s, deps(), start_worker=False))
    rows = {r["id"]: r for r in c.get("/v1/recordings", headers={"Authorization": f"Bearer {TOKEN}"}).json()["recordings"]}
    assert rows[old]["emoji"] == "🍝" and rows[fresh]["emoji"] == "💰" and "emoji" not in rows[failed]


def test_a_changed_calendar_title_is_read_again(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)
    job = done_job(store, {**SUMMARY, "emoji": "💰", "title_people": ["Maya"], "_calendar_title": "Maya x Sam"},
                   calendar={"title": "Maya x Sam"}, emoji="💰")
    assert looks.title_people(store.dir(job), store.read(job)) == ["Maya"]
    assert not looks.needs(store.dir(job), store.read(job))
    store.update(job, calendar={"title": "Dinner with Kiran"})
    assert looks.title_people(store.dir(job), store.read(job)) is None
    assert looks.needs(store.dir(job), store.read(job))


def test_a_failed_call_leaves_the_fields_absent_and_waits(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)
    job = done_job(store, SUMMARY)

    def down(system, user, schema):
        raise RuntimeError("usage limit")

    assert looks.fill(store, down, [], {}, now=1e9) == []
    assert "emoji" not in store.read(job) and looks.title_people(store.dir(job), store.read(job)) is None
    assert not looks.needs(store.dir(job), store.read(job), now=1e9 + 60)   # not asked again before RETRY_S
    assert looks.needs(store.dir(job), store.read(job), now=1e9 + looks.RETRY_S + 1)
    assert looks.fill(store, None, [], {}, now=1e9) == []     # no model configured: nothing happens


def test_the_batch_runs_at_most_every_few_minutes(tmp_path):
    store = JobStore(settings(tmp_path).data_dir)
    done_job(store, SUMMARY)
    calls = []
    state = {}
    looks.fill(store, lambda *a: calls.append(1) or {"meetings": []}, [], state, now=1000.0)
    looks.fill(store, lambda *a: calls.append(1) or {"meetings": []}, [], state, now=1000.0 + looks.EVERY_S - 1)
    assert len(calls) == 1


def test_names_compare_across_scripts_without_a_letter_table():
    assert suggest.norm("Щукин") == suggest.norm("Schukin") == suggest.norm("Shchukin")
    assert suggest.norm("Юрий") == suggest.norm("Yuriy") == suggest.norm("Iurii")
    assert suggest.norm("Хабаров") == suggest.norm("Habarov") == suggest.norm("Khabarov")
    assert suggest.norm("Майя") == suggest.norm("Maya")
    assert suggest.norm("Zoë 🦊") == "zoe"        # an emoji in a name is not spelled out
    assert suggest.same_name("Наталья", "Natalya")


def test_me_is_the_owner_and_so_are_the_owners_names(tmp_path):
    bank = voices.VoiceBank(tmp_path / "bank.json", "Robin", ("Роб",))
    for name in ("me", "ME", "Robin", "роб", voices.OWNER_ID):
        assert speakers.resolve_person(bank, name) == voices.OWNER_ID, name
    assert not speakers.is_me(bank, "я") and not speakers.is_me(bank, "owner") and not speakers.is_me(None, "Robin")
    assert speakers.is_me(None, "me")


def test_names_the_summarizer_was_given_by_voice_are_not_read_from_the_talk():
    summary = {"speakers": [{"speaker": 1, "name": "Robin", "evidence": "recognised"},
                            {"speaker": 2, "name": "Sasha", "evidence": "«Привет, Саша»"},
                            {"speaker": 3, "name": "Maya", "evidence": ""}],
               "_by_voice": {"1": "Robin"}}
    assert voice_eval.text_names(summary, voice_eval.given_by_voice(summary, {}, {})) == {2: "Sasha"}
    # an older summary: the voice bank's label stands in for what it was given
    old = {k: v for k, v in summary.items() if k != "_by_voice"}
    v = {"speakers": {1: {"person": "voice-0001"}, 2: {"person": "voice-0002"}}}
    people = {"voice-0001": {"name": "Robin"}, "voice-0002": {}}
    assert voice_eval.text_names(old, voice_eval.given_by_voice(old, v, people)) == {2: "Sasha"}
