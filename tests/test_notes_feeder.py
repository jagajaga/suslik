# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/notes_feeder.py, notes_folders.py and notes-incremental.sh: the owner's diary and notes into memory,
every few hours.

Pinned: the folders fed are the owner's own writing (default_folders and own_writing_folders), never a folder another
source feeds (as the sources describe themselves, not a list of names here), and nothing is sent when which those are
is not known; a run resumes per file and feeds a changed file again; it stops at --max-episodes and at the
subscription cap's pause, saving what it fed; each entry keeps its own date; the wrapper books the pass and says
`RESULT <n> note`; and the Memory page shows notes as a source fed by that job, on by default. All data invented."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
from datetime import datetime, timezone

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "graphiti-feeder"), str(ROOT / "scripts"), str(ROOT / "config"), str(ROOT / "graph-tools")]

import notes_feeder as NF  # noqa: E402
import notes_folders as NFO  # noqa: E402
import subscription_cap  # noqa: E402

OTHERS = {"Telegram": "telegram", "WhatsApp": "whatsapp", "Gmail": "gmail", "Real Meetings": "meetings",
          "Calendar": "calendar"}
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
OLD = NOW - 30 * 86400


# ----------------------------------------------------------------------------- which folders

def test_the_own_writing_folders_are_default_and_own_writing_together_each_once():
    assert NFO.own_writing({"default_folders": ["Diary"], "own_writing_folders": ["Diary", "Daily", " Zine "]}) \
        == ["Diary", "Daily", "Zine"]
    assert NFO.own_writing({"default_folders": ["Diary"]}) == ["Diary"]
    assert NF.DEFAULT_FOLDERS == ["Дневник", "Daily", "Zine"]          # tests/fixtures/rules/notes_folders.json


@pytest.mark.parametrize("folder", ["Telegram", "telegram", "Telegram/Some Chat", "Real Meetings/2026-11-02",
                                    "Calendar/", "./Gmail"])
def test_a_folder_another_source_feeds_or_one_inside_it_is_refused(folder):
    assert NFO.refusal(folder, OTHERS)


@pytest.mark.parametrize("folder", ["", ".", "/", "Archive"])
def test_a_folder_that_holds_another_sources_folder_is_refused(folder):
    assert NFO.refusal(folder, {**OTHERS, "Archive/Mail": "gmail"})


@pytest.mark.parametrize("folder", ["../elsewhere", "/etc", "Diary/../../x"])
def test_a_folder_outside_the_vault_is_refused(folder):
    assert NFO.refusal(folder, {}) == "it is not a folder inside the vault"


def test_the_owners_own_folders_are_fed_in_his_order():
    fed, refused = NFO.select(["Дневник", "Daily", "Telegram", "Daily/", "Telegrams", "Travel Notes"], OTHERS)
    assert fed == ["Дневник", "Daily", "Telegrams", "Travel Notes"]
    assert refused == [("Telegram", "telegram feeds it")]


def test_the_other_sources_folders_are_what_the_sources_say_about_themselves():
    """The health catalog's vault folders, read without importing graph-tools, and the assistant's own chat."""
    import graphs_api as GA
    import sources
    got = sources.other_folders("notes")
    catalog = {e["vault"]: e["id"] for e in GA.LEGACY_CATALOG if e["vault"]}
    assert len(catalog) >= 5 and catalog.items() <= got.items()
    assert got["Telegram/Мой_Ассистент"] == "assistant"                # tests/fixtures/rules/own_chat.json
    assert "notes" not in got.values()
    assert sources.other_folders("telegram").get("Telegram") is None    # a source's own folder is not "other"


def test_a_description_with_a_store_in_the_vault_names_its_folder(monkeypatch):
    import connectors_registry as cr
    import sources
    fake = [{"id": "journal-app", "place": "catalog", "memory": {"source": "journal"},
             "stores": [{"name": "notes", "what": "x", "at": "vault:Journal App"}]},
            {"id": "vault", "place": "platform", "memory": {"source": "notes"},
             "stores": [{"name": "mine", "what": "x", "at": "vault:Mine"}]}]
    monkeypatch.setattr(cr, "catalogue", lambda roots: type("C", (), {"extensions": fake})())
    got = sources.other_folders("notes")
    assert got["Journal App"] == "journal" and "Mine" not in got


def test_the_memory_page_lists_the_folders_fed_and_the_ones_refused(monkeypatch, tmp_path):
    import sources
    rules = tmp_path / "rules"
    shutil.copytree(ROOT / "tests" / "fixtures" / "rules", rules)
    data = json.loads((rules / "notes_folders.json").read_text())
    data["own_writing_folders"].append("Gmail")
    (rules / "notes_folders.json").write_text(json.dumps(data))
    monkeypatch.setenv("MYBOT_RULES_DIR", str(rules))
    scope = {e["id"]: e for e in sources.notes_scope({})}
    assert scope["folders"]["items"] == ["Дневник", "Daily", "Zine"]
    assert scope["folders"]["rule"].startswith("Your diary and notes are added to memory every few hours")
    assert scope["refused"]["items"] == ["Gmail: gmail feeds it"]


# ----------------------------------------------------------------------------- the feeder

class Sink:
    def __init__(self, pause_at=None, why=None, fail=0):
        self.added, self.closed, self.pause_at, self.why, self.fail = [], False, pause_at, why, fail

    def add(self, name, body, source_description, reference_time, group_id, source_type="message"):
        if self.pause_at is not None and len(self.added) >= self.pause_at:
            if self.why:                                          # the sink's own error, with its paused() saying why
                raise RuntimeError("429 from the model")
            raise subscription_cap.CapPaused("the feeders' share of the week is used", NOW + 86400)
        if self.fail:
            self.fail -= 1
            raise RuntimeError("the graph is down")
        self.added.append((name, body, reference_time, group_id, source_type))

    def paused(self):
        return (self.why, NOW + 86400) if self.why and self.pause_at is not None and len(self.added) >= self.pause_at \
            else None

    def close(self):
        self.closed = True


@pytest.fixture
def vault(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    monkeypatch.setattr(NF, "VAULT_DIR", str(v))
    monkeypatch.setattr(NF, "NOTES_STATE_FILE", str(tmp_path / "state" / "notes-feeder-state.json"))
    monkeypatch.setenv("NOTES_OTHER_FOLDERS", json.dumps(OTHERS))
    v.mkdir()
    return v


def note(vault, rel, text, mtime=OLD):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def run(capsys, *argv, sink=None):
    sink = sink if sink is not None else Sink()
    rc = NF.main(list(argv), make_sink=lambda: sink, now=NOW)
    out = capsys.readouterr()
    done = [ln for ln in out.out.splitlines() if ln.startswith("DONE:")]
    assert len(done) == 1 and out.out.rstrip().endswith(done[0])
    return rc, sink, done[0], out


def diary(vault, n):
    return [note(vault, f"Daily/2024-01-{d:02d}.md", f"**2024-01-{d:02d} 21:30**\n\nWalked with Bella Fictional {d}.")
            for d in range(1, n + 1)]


def test_a_run_feeds_each_entry_once_with_its_own_date_and_the_next_run_resumes(vault, capsys):
    diary(vault, 3)
    rc, sink, done, _ = run(capsys, "--max-episodes", "2")
    assert rc == 0 and done == "DONE: 2 ingested, 0 already-done, 0 failed."
    assert [a[2] for a in sink.added] == [datetime(2024, 1, d, 21, 30, tzinfo=timezone.utc) for d in (1, 2)]
    assert {a[3] for a in sink.added} == {"notes_daily"} and {a[4] for a in sink.added} == {"text"}
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 1 ingested, 2 already-done, 0 failed." and sink.added[0][2].day == 3
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 0 ingested, 3 already-done, 0 failed." and not sink.added


def test_a_changed_entry_is_fed_again_and_an_unchanged_one_is_not(vault, capsys):
    first = diary(vault, 2)[0]
    run(capsys)
    note(vault, "Daily/2024-01-01.md", first.read_text() + "\nLater: Bella called back.")
    rc, sink, done, out = run(capsys)
    assert done == "DONE: 1 ingested, 1 already-done, 0 failed."
    assert "Bella called back" in sink.added[0][1] and "changed since they were fed" in out.out


def test_an_entry_being_written_waits_for_a_later_run(vault, capsys):
    note(vault, "Daily/2024-01-01.md", "**2024-01-01**\n\nHalf a thought", mtime=NOW - 60)
    rc, sink, done, out = run(capsys)
    assert done == "DONE: 0 ingested, 0 already-done, 0 failed." and "a later run feeds them" in out.out


def test_the_cap_pausing_stops_the_run_and_keeps_what_went_in(vault, capsys):
    diary(vault, 4)
    rc, sink, done, out = run(capsys, sink=Sink(pause_at=1))
    assert rc == 0 and done == "DONE: 1 ingested, 0 already-done, 0 failed."
    assert "paused by the subscription cap" in out.out and sink.closed
    rc, sink, done, _ = run(capsys, sink=Sink(pause_at=2, why="429: the subscription is limiting"))
    assert done == "DONE: 2 ingested, 1 already-done, 0 failed."      # the sink's paused() stops it too
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 1 ingested, 3 already-done, 0 failed."


def test_a_failed_entry_is_counted_and_retried_next_run(vault, capsys):
    diary(vault, 2)
    rc, sink, done, _ = run(capsys, sink=Sink(fail=1))
    assert done == "DONE: 1 ingested, 0 already-done, 1 failed."
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 1 ingested, 1 already-done, 0 failed."


def test_a_folder_another_source_feeds_is_never_read(vault, capsys):
    note(vault, "Telegram/Bella Fictional/Bella Fictional (2024).md", "**2024-01-01 09:00 · Bella Fictional**  \nhi")
    diary(vault, 1)
    rc, sink, done, out = run(capsys, "--folders", "Telegram,Daily")
    assert done == "DONE: 1 ingested, 0 already-done, 0 failed." and sink.added[0][3] == "notes_daily"
    assert "not fed: Telegram: telegram feeds it" in out.err


def test_without_the_other_sources_folders_nothing_is_sent(vault, capsys, monkeypatch):
    diary(vault, 1)
    monkeypatch.delenv("NOTES_OTHER_FOLDERS")
    rc, sink, done, _ = run(capsys)
    assert rc == 2 and done == "DONE: 0 ingested, 0 already-done, 0 failed." and not sink.added
    rc, sink, done, _ = run(capsys, "--dry-run")                    # a dry run still says what would go
    assert rc == 0 and done.startswith("DONE: 1 ingested") and not sink.added


def test_the_one_off_watermark_is_carried_over_without_feeding_again(vault, capsys):
    a, b = diary(vault, 2)
    state = pathlib.Path(NF.NOTES_STATE_FILE)
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"notes_done": {"notes_daily": {os.path.join(NF.VAULT_DIR, "Daily/2024-01-01.md"): 1}}}))
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 1 ingested, 1 already-done, 0 failed." and sink.added[0][2].day == 2
    note(vault, "Daily/2024-01-01.md", a.read_text() + "\nmore")       # adopted with its hash: an edit is seen
    rc, sink, done, _ = run(capsys)
    assert done == "DONE: 1 ingested, 1 already-done, 0 failed."


# ----------------------------------------------------------------------------- the wrapper

FAKE_GUARD = r'''
call() { echo "$*" >> "$CALLS"; }
source_on() { call "source_on $1 $2"; [ -z "${FAKE_OFF:-}" ] || { SOURCE_OFF_WHY="notes: feeding into memory is off"; return 1; }; }
feeder_cap_paused() { [ -n "${FAKE_PAUSED:-}" ] && { FEEDER_CAP_WHY="paused until Monday"; return 0; }; return 1; }
import_reserve() { call "import_reserve $1 $2"; IMPORT_GRANT="${FAKE_GRANT:-all}"; }
feeder_wait_resources() { return 0; }
feeder_slot_acquire() { return 0; }
feeder_slot_release() { :; }
'''
FAKE_SOURCES = 'import json, sys\nassert sys.argv[1:] == ["other-folders", "notes"]\nprint(json.dumps({"Telegram": "telegram"}))\n'
FAKE_IMPORT = ('import os, sys\nassert sys.argv[1] == "settle"\n'
               'open(os.environ["CALLS"], "a").write("settle " + " ".join(sys.argv[2:]) + "\\n")\n')
FAKE_COMPOSE = r'''#!/usr/bin/env bash
echo "run $*" >> "$CALLS"
for a in "$@"; do case "$a" in NOTES_OTHER_FOLDERS=*) echo "env ${a}" >> "$CALLS" ;; esac; done
echo "  … 2 ingested"
echo "${FAKE_DONE-DONE: 3 ingested, 5 already-done, 0 failed.}"
'''


@pytest.fixture
def wrapper(tmp_path):
    repo = tmp_path / "repo"
    for d in ("config", "scripts", "bin"):
        (repo / d).mkdir(parents=True)
    shutil.copy(ROOT / "notes-incremental.sh", repo)
    (repo / "config" / "instance_settings.sh").write_text("true\n")
    (repo / "scripts" / "feeder-guard.sh").write_text(FAKE_GUARD)
    (repo / "scripts" / "sources.py").write_text(FAKE_SOURCES)
    (repo / "scripts" / "memory_import.py").write_text(FAKE_IMPORT)
    (repo / "bin" / "docker-compose").write_text(FAKE_COMPOSE)
    (repo / "bin" / "docker-compose").chmod(0o755)
    calls = tmp_path / "calls"

    def go(*args, **env):
        r = subprocess.run(["bash", str(repo / "notes-incremental.sh"), *args], cwd=repo, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{repo / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls),
                                "GRAPH_LLM_PROVIDER": "claude-subscription", "GRAPH_LLM_MODEL": "selected",
                                "GRAPH_LLM_BASE_URL": "", **env},
                           timeout=60)
        r.calls = calls.read_text().splitlines() if calls.exists() else []
        r.log = (repo / "notes-incremental.log").read_text() if (repo / "notes-incremental.log").exists() else ""
        calls.unlink(missing_ok=True)
        return r
    return go


def results(stdout):
    return [ln for ln in stdout.splitlines() if ln.startswith("RESULT ")]


def test_no_provider_stops_before_sending_notes(wrapper):
    out = wrapper(GRAPH_LLM_PROVIDER="")
    assert out.returncode and "GRAPH_LLM_PROVIDER" in out.stderr
    assert not any(c.startswith("run ") for c in out.calls)


def test_the_wrapper_feeds_under_the_cap_and_says_what_went_in(wrapper):
    out = wrapper()
    assert out.returncode == 0 and results(out.stdout) == ["RESULT 3 note"], out.stdout + out.stderr
    assert out.calls[0] == "source_on memory notes" and out.calls[1] == "import_reserve notes 100"
    run = next(c for c in out.calls if c.startswith("run "))
    assert "FEEDER_LLM_PROVIDER=claude-subscription" in run and "FEEDER_LLM_MODEL=selected" in run
    assert "deepseek" not in run.lower()
    assert "notes-feeder --max-episodes 100" in run and "--profile feeder" in run
    assert 'env NOTES_OTHER_FOLDERS={"Telegram": "telegram"}' in out.calls
    assert out.calls[-1] == "settle --source notes --reserved 0 --episodes 3"
    assert "DONE: 3 ingested" in out.log


def test_the_wrapper_sends_only_the_grant_and_books_it(wrapper):
    out = wrapper(FAKE_GRANT="7")
    assert "notes-feeder --max-episodes 7" in next(c for c in out.calls if c.startswith("run "))
    assert out.calls[-1] == "settle --source notes --reserved 7 --episodes 3"


@pytest.mark.parametrize("env, said", [({"FAKE_OFF": "1"}, "skipping: notes: feeding into memory is off"),
                                       ({"FAKE_PAUSED": "1"}, "paused: paused until Monday"),
                                       ({"FAKE_GRANT": "0"}, "the memory-import cap is reached")])
def test_the_wrapper_runs_nothing_when_off_paused_or_capped(wrapper, env, said):
    out = wrapper(**env)
    assert out.returncode == 0 and not [c for c in out.calls if c.startswith("run ")] and not results(out.stdout)
    assert said in out.log


def test_a_pass_that_did_not_finish_or_a_dry_run_says_no_count(wrapper):
    out = wrapper(FAKE_DONE="crashed")
    assert results(out.stdout) == [] and out.calls[-1] == "settle --source notes --reserved 0 --episodes "
    out = wrapper("--dry-run")
    assert results(out.stdout) == [] and out.calls[-1] == "settle --source notes --reserved 0 --episodes 0"


# ----------------------------------------------------------------------------- the Memory page

def test_notes_is_a_source_fed_by_its_job_and_on_by_default(tmp_path, monkeypatch):
    import connectors_registry as cr
    import extension_gen as g
    import jobs
    import sources
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(tmp_path / "none.json"))
    cat = cr.catalogue(cr.Roots())
    assert g.source_views(cat)["notes"]["memory"] == {"feed": True}
    mem = sources.spec()["notes"]["memory"]
    assert mem["job"] == "notes-incremental" and mem["lock"] == ".notes-incremental.lock"
    assert mem["lock"] in (ROOT / "notes-incremental.sh").read_text()          # the lock a removal waits for
    job = jobs.known()["notes-incremental"]                    # generated from the vault's description (its run)
    assert job.run == [["./notes-incremental.sh"]] and job.interval() <= 6 * 3600 and job.paused_by == "notes"
    assert sources.clean("notes", {})["memory"] is True
    assert sources.check_request({"id": "a" * 16, "source": "notes", "action": "feed-now"}) is None
    assert "notes-incremental" in g.backup_plan(cat, layout="hardened", settings={"PROJECT_ROOT": str(ROOT)}).writer_jobs
