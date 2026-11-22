# SPDX-License-Identifier: AGPL-3.0-only
"""Voice changes as tasks (?async=true): steps, counts, matches, failures - what the app's progress sheet shows."""

import time

import pytest
from fastapi.testclient import TestClient

from app import speakers, voice_tasks, voices
from app.main import create_app

from helpers import TOKEN, deps as make_deps
from test_asking import fake_builder, meetings
from test_voices import OWNER, SASHA, fake_pdf, note_of, run_meeting, scribe_for

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def client(s, bank):
    d = make_deps()
    d.bank, d.embedders, d.write_pdf, d.build_voice = bank, {"x": None}, fake_pdf, fake_builder
    return TestClient(create_app(s, d, start_worker=False))


def wait(c, tid, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        t = c.get(f"/v1/voices/tasks/{tid}", headers=AUTH).json()
        if t["status"] != "running":
            return t
        time.sleep(0.02)
    raise AssertionError("task did not finish")


def steps(t):
    return {s["key"]: (s["state"], s["done"], s["total"]) for s in t["steps"]}


# --------------------------------------------------------------------------- the task itself


def test_steps_move_in_order_and_unrun_ones_are_skipped():
    t = voice_tasks.create("name", "voice-1", "Petr")
    assert [s["state"] for s in t.view()["steps"]] == ["running", "pending", "pending", "pending"]
    t.begin("searching", 4)          # learning never ran
    t.advance("searching", 2)
    v = t.view()
    assert [s["state"] for s in v["steps"]] == ["done", "skipped", "running", "pending"]
    assert v["steps"][2]["done"] == 2 and v["steps"][2]["total"] == 4
    t.advance("searching", 9)        # never past the total
    assert t.view()["steps"][2]["done"] == 4
    t.finish({"relabelled": 0})
    v = t.view()
    assert v["status"] == "done" and [s["state"] for s in v["steps"]] == ["done", "skipped", "done", "skipped"]
    assert v["result"] == {"relabelled": 0} and voice_tasks.get(t.id) is t


def test_failure_marks_the_running_step():
    t = voice_tasks.create("merge", None)
    t.begin("learning", 3)
    t.fail("unknown voice")
    v = t.view()
    assert v["status"] == "failed" and v["error"] == "unknown voice"
    assert [s["state"] for s in v["steps"]] == ["done", "failed", "pending", "pending"]


def test_old_finished_tasks_are_dropped(monkeypatch):
    monkeypatch.setattr(voice_tasks, "KEEP", 3)
    made = [voice_tasks.create("name", None) for _ in range(4)]
    running = made[0]
    for t in made[1:]:
        t.finish({})
    newest = voice_tasks.create("name", None)   # pruning happens as a task is made
    kept = {t.id for t in voice_tasks.recent()}
    assert newest.id in kept and running.id in kept   # a running task is never dropped
    assert made[1].id not in kept and len(kept) <= 3


def test_runner_reports_and_fails_with_a_reason():
    t = voice_tasks.create("name", None)

    def boom():
        assert voice_tasks.current() is t
        raise KeyError("x")
    voice_tasks.run(t, boom, {KeyError: "unknown voice"}).join(5)
    assert t.view()["error"] == "unknown voice" and voice_tasks.current() is None


# --------------------------------------------------------------------------- over the API


def test_async_naming_reports_every_step_and_relabels(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    c = client(s, bank)
    r = c.post(f"/v1/voices/{pid}/name?async=true", json={"name": "Petr"}, headers=AUTH)
    assert r.status_code == 202
    first = r.json()
    assert first["kind"] == "name" and first["voice"] == pid and first["name"] == "Petr" and first["status"] in ("running", "done")
    t = wait(c, first["id"])
    assert t["status"] == "done", t
    st = steps(t)
    samples = len(bank.people[pid]["samples"])
    others = sum(1 for o, p in bank.people.items() if o != pid and p["samples"])
    assert st["saving"][0] == "done"
    assert st["learning"] == ("done", samples, samples) and samples == 2
    assert st["searching"] == ("done", others, others) and others >= 1
    assert st["relabelling"] == ("done", 2, 2)
    assert t["result"] == {"person": pid, "name": "Petr", "meetings": 2, "merged_into": None, "relabelled": 2}
    for job in jobs:
        assert note_of(store, job).name.endswith("— Petr.md")
    assert t["id"] in [x["id"] for x in c.get("/v1/voices/tasks", headers=AUTH).json()["tasks"]]


def test_close_voices_are_listed_as_matches_with_their_meetings(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261020_100000.m4a")
    petr = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    sasha = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    assert petr != sasha
    real = bank.similarity

    def similarity(a, b):  # Sasha sounds like Petr, below the automatic merge
        return 0.55 if {a, b} == {petr, sasha} else min(real(a, b), 0.3)
    bank.similarity = similarity
    c = client(s, bank)
    t = wait(c, c.post(f"/v1/voices/{petr}/name?async=1", json={"name": "Petr"}, headers=AUTH).json()["id"])
    assert t["status"] == "done"
    assert [(m["id"], m["score"], m["state"], m["named"], m["meetings"]) for m in t["matches"]] == [(sasha, 0.55, "suggested", False, 1)]
    assert t["matches"][0]["recordings"][0]["id"] == job and t["matches"][0]["label"] == bank.anon_label(sasha)

    # "not the same" is remembered: the next search does not offer Sasha again
    n = c.post(f"/v1/voices/{petr}/not?async=true", json={"person": sasha}, headers=AUTH)
    assert n.status_code == 202 and wait(c, n.json()["id"])["status"] == "done"
    t = wait(c, c.post(f"/v1/voices/{petr}/name?async=true", json={"name": "Petr"}, headers=AUTH).json()["id"])
    assert t["matches"] == []


def test_confirming_a_match_merges_it_into_the_named_voice(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    p = scribe_for(("speaker_0", 6), ("speaker_1", 14), ("speaker_0", 3), ("speaker_1", 14))
    job, _, _ = run_meeting(tmp_path, s, store, bank, p, {"speaker_0": OWNER, "speaker_1": SASHA}, "Voice_261020_100000.m4a")
    petr = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    sasha = speakers.load_voices(store.dir(job))["speakers"][2]["person"]
    c = client(s, bank)
    assert wait(c, c.post(f"/v1/voices/{petr}/name?async=true", json={"name": "Petr"}, headers=AUTH).json()["id"])["status"] == "done"
    m = c.post(f"/v1/voices/{sasha}/merge?async=true", json={"into": petr}, headers=AUTH)
    assert m.status_code == 202 and m.json()["voice"] == petr
    t = wait(c, m.json()["id"])
    assert t["status"] == "done" and t["result"]["person"] == petr and t["result"]["relabelled"] == 3
    assert steps(t)["relabelling"] == ("done", 3, 3)
    assert note_of(store, job).name.endswith("— Petr.md")


def test_async_speaker_naming_follows_the_speakers_voice(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    c = client(s, bank)
    r = c.post(f"/v1/recordings/{jobs[0]}/speakers/2/name?async=true", json={"name": "Petr"}, headers=AUTH)
    assert r.status_code == 202 and r.json()["voice"] is None
    t = wait(c, r.json()["id"])
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    assert t["status"] == "done" and t["voice"] == pid and t["result"]["name"] == "Petr" and t["result"]["relabelled"] == 2
    assert steps(t)["searching"][0] == "done"


def test_async_failures_end_the_task_with_a_reason(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    c = client(s, bank)
    assert c.post("/v1/voices/voice-9999/name?async=true", json={"name": "X"}, headers=AUTH).status_code == 404
    assert c.post(f"/v1/voices/{pid}/name?async=true", json={"name": ""}, headers=AUTH).status_code == 400
    t = wait(c, c.post(f"/v1/voices/{pid}/merge?async=true", json={"into": "voice-9999"}, headers=AUTH).json()["id"])
    assert t["status"] == "failed" and t["error"] == "unknown voice"
    t = wait(c, c.post(f"/v1/voices/{voices.OWNER_ID}/name?async=true", json={"name": pid}, headers=AUTH).json()["id"])
    assert t["status"] in ("done", "failed")  # a name that is no one: stored as the name, or refused with a reason
    assert c.get("/v1/voices/tasks/vt-nope", headers=AUTH).status_code == 404
    assert c.get("/v1/voices/tasks", headers={}).status_code == 401


def test_synchronous_calls_are_unchanged(tmp_path):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    c = client(s, bank)
    r = c.post(f"/v1/voices/{pid}/name", json={"name": "Petr"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["relabelled"] == 2 and "steps" not in r.json()


def test_counts_rise_one_by_one_while_running(tmp_path, monkeypatch):
    """What the sheet sees between polls: "k of N" moves through every value while the step runs."""
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    seen = []
    touch = voice_tasks.Task._touch

    def record(self):
        touch(self)
        seen.extend((k, v["done"], v["total"]) for k, v in self.steps.items() if v["state"] == "running")
    monkeypatch.setattr(voice_tasks.Task, "_touch", record)
    c = client(s, bank)
    t = wait(c, c.post(f"/v1/voices/{pid}/name?async=true", json={"name": "Petr"}, headers=AUTH).json()["id"])
    assert t["status"] == "done"
    assert [x for x in seen if x[0] == "relabelling"] == [("relabelling", 0, 2), ("relabelling", 1, 2), ("relabelling", 2, 2)]
    others = steps(t)["searching"][2]
    assert [x[1] for x in seen if x[0] == "searching"] == list(range(others + 1))
    assert ("learning", 0, 2) in seen
