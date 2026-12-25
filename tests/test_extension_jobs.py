# SPDX-License-Identifier: AGPL-3.0-only
"""Jobs come from descriptions (docs: the one extension standard, §4.5, §5.1, §11.6): one Job per scheduled run of
an extension, exactly the job it replaces (the goldens are today's jobs.toml entries, captured before the change);
an `ext:<id>` job runs while the registry says the extension is on and, for a run that feeds memory, while its
source is not paused; the scheduler, the health monitor and the sources page read the manifest and the generated
jobs together. The fixture tree (tests/fixtures/extensions/tree) is read by tests only."""
import dataclasses
import importlib.util
import json
import os
import pathlib
import shutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_registry as r  # noqa: E402
import extension_gen as g  # noqa: E402
import jobs  # noqa: E402

GOLD = pathlib.Path(__file__).parent / "fixtures/extensions/golden/jobs"
TREE = os.path.join(ROOT, "tests", "fixtures", "extensions", "tree")


def _roots(tree: str) -> r.Roots:
    return r.Roots(catalog=os.path.join(tree, "catalog"), platform=os.path.join(tree, "platform"),
                   destinations=os.path.join(tree, "destinations"), custom_root=os.path.join(tree, "custom"))


@pytest.fixture
def fixture_catalogue():
    return r.catalogue(_roots(TREE))


@pytest.fixture
def tree(tmp_path):
    """A copy of the fixture tree to change one description in."""
    shutil.copytree(TREE, tmp_path / "tree")
    return tmp_path / "tree"


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    """config/jobs.toml as the migration leaves it: the two jobs the fixture's descriptions now generate are gone."""
    import tomllib
    text = open(jobs.MANIFEST, encoding="utf-8").read()
    assert {"telegram-backup", "telegram-incremental"} <= set(tomllib.loads(text)["jobs"])
    kept, skip = [], False
    for line in text.splitlines():
        if line.startswith("["):
            skip = line in ("[jobs.telegram-backup]", "[jobs.telegram-incremental]")
        if not skip:
            kept.append(line)
    path = tmp_path / "jobs.toml"
    path.write_text("\n".join(kept) + "\n")
    assert set(jobs.load(path)) == set(jobs.load()) - {"telegram-backup", "telegram-incremental"}
    monkeypatch.setattr(jobs, "MANIFEST", str(path))
    return str(path)


def _edit_chatapp(tree, change):
    p = tree / "catalog" / "chatapp" / "connector.json"
    d = json.loads(p.read_text())
    change(d)
    p.write_text(json.dumps(d))
    return r.catalogue(_roots(str(tree)))


def _plain(job) -> dict:
    """A Job as its JSON golden reads (the calendars' frozensets as sorted lists)."""
    return json.loads(json.dumps(dataclasses.asdict(job), default=sorted))


# ── the goldens ──────────────────────────────────────────────────────────────────────────────────
def test_generated_jobs_equal_golden(fixture_catalogue):
    got = {n: _plain(j) for n, j in g.jobs(fixture_catalogue).items()}
    golden = sorted(GOLD.glob("*.json"))
    assert [p.stem for p in golden] == ["telegram-backup", "telegram-incremental"]
    for p in golden:
        want = json.loads(p.read_text())
        assert got[p.stem]["module"] == "ext:chatapp", p.stem
        assert {k: v for k, v in got[p.stem].items() if k != "module"} == \
               {k: v for k, v in want.items() if k != "module"}, p.stem


@pytest.mark.parametrize("field,value", [("timeout", "5h"), ("catch_up", False), ("job", "telegram-backups")])
def test_the_golden_comparison_fails_on_a_changed_field(tree, field, value):
    """Mutant: a description that drifts from today's job by one field no longer equals its golden."""
    def change(d):
        run = next(x for x in d["runs"] if x["id"] == ("feed" if field == "catch_up" else "backup"))
        run[field] = value
    got = {n: _plain(j) for n, j in g.jobs(_edit_chatapp(tree, change)).items()}
    name = "telegram-incremental" if field == "catch_up" else "telegram-backup"
    want = json.loads((GOLD / f"{name}.json").read_text())
    assert name not in got or {k: v for k, v in got[name].items() if k != "module"} != \
           {k: v for k, v in want.items() if k != "module"}


def test_one_job_per_scheduled_run_with_the_default_name(tree):
    def change(d):
        del next(x for x in d["runs"] if x["id"] == "feed")["job"]
        d["runs"].append({"id": "upload", "role": "import", "run": ["scripts/chat-backup.sh"],
                          "schedule": {"on": "upload"}})
    js = g.jobs(_edit_chatapp(tree, change))
    # signin and an upload-only run have no schedule to keep; the feed run's job is named <id>-<run>
    assert sorted(js) == ["chatapp-feed", "mailco-token-check", "telegram-backup"]
    assert js["mailco-token-check"].module == "ext:mailco" and js["mailco-token-check"].systemd == "mailco-token-check"
    assert all(j.runner == "scheduler" and j.cwd == "." for j in js.values())


def test_every_and_on_failure_are_copied(tree):
    def change(d):
        run = next(x for x in d["runs"] if x["id"] == "feed")
        run["schedule"] = {"every": "30m", "on": "upload"}
        run.update(on_failure="notify", jitter="2m", timeout="1d")
    j = g.jobs(_edit_chatapp(tree, change))["telegram-incremental"]
    assert (j.every, j.cron, j.calendars, j.on_failure, j.jitter, j.timeout) == (1800, [], [], "notify", 120, 86400)


def test_the_golden_is_still_todays_manifest_entry():
    """While a golden's job is still in jobs.toml, the golden is that entry exactly (skipped once it is migrated)."""
    today = jobs.load()
    checked = 0
    for p in sorted(GOLD.glob("*.json")):
        if p.stem not in today:
            continue
        assert _plain(today[p.stem]) == json.loads(p.read_text()), p.stem
        checked += 1
    if not checked:
        pytest.skip("every golden's job is migrated: jobs.toml has none of them")


def _description(cid, runs, order=None):
    d = {"id": cid, "version": 1, "title": "Copies", "blurb": "An invented description for the tests.", "runs": runs}
    return {**d, **({"order": order} if order else {})}


def _add(tree, d):
    (tree / "catalog" / d["id"]).mkdir()
    (tree / "catalog" / d["id"] / "connector.json").write_text(json.dumps(d))
    return r.catalogue(_roots(str(tree)))


def test_a_run_that_cannot_be_scheduled_is_refused_at_the_catalogue(tree):
    """A description with a schedule the scheduler cannot keep is refused where it is read (both validators say
    why: tests/fixtures/extensions/invalid/catalog--cron-*.json); the others' jobs are generated as before."""
    r._warned.clear()
    cat = _add(tree, _description("badclock", [{"id": "copy", "run": ["./copy.sh"],
                                                "schedule": {"cron": ["0 12 1 * *"]}}]))
    assert cat.get("badclock") is None and [x for x in cat.refused if x.startswith("catalog/badclock is refused")]
    assert {"telegram-backup", "telegram-incremental", "mailco-token-check"} <= set(g.jobs(cat))


def test_a_description_whose_jobs_cannot_be_made_is_left_out_alone(fixture_catalogue):
    """Past the validators (a catalogue built by hand): only that description's jobs go, and it is said why."""
    import types
    bad = _description("twoclocks", [{"id": "copy", "run": ["./copy.sh"],
                                      "schedule": {"cron": ["0 12 * * *"], "every": "1h"}}])
    cat = types.SimpleNamespace(extensions=fixture_catalogue.extensions + [bad])
    refused = []
    js = g.jobs(cat, refused=refused)
    assert {"telegram-backup", "telegram-incremental", "mailco-token-check"} == set(js)
    assert len(refused) == 1 and refused[0].startswith("twoclocks: its jobs are left out")
    with pytest.raises(jobs.ManifestError):
        g.jobs(cat, strict=True)


def test_a_clashing_name_leaves_out_that_job_only(tree):
    cat = _add(tree, _description("chatcopy", [
        {"id": "copy", "job": "telegram-backup", "run": ["./copy.sh"], "schedule": {"every": "1h"}},
        {"id": "sync", "run": ["./sync.sh"], "schedule": {"every": "2h"}}]))
    refused = []
    js = g.jobs(cat, refused=refused)
    assert js["telegram-backup"].module == "ext:chatapp" and "chatcopy-sync" in js
    assert refused == ["chatcopy: the job telegram-backup is left out (the name is a job of chatapp)"]
    refused = []
    js = g.jobs(cat, taken=frozenset({"chatcopy-sync"}), refused=refused)
    assert "chatcopy-sync" not in js and "telegram-backup" in js
    assert "chatcopy: the job chatcopy-sync is left out (the name is a job in the manifest)" in refused


# ── which generated jobs run ─────────────────────────────────────────────────────────────────────
def test_ext_job_active_only_when_on_and_not_paused(fixture_catalogue):
    js = g.jobs(fixture_catalogue)
    assert "telegram-incremental" not in jobs.active(js, set(), ext_on=frozenset())
    assert "telegram-incremental" in jobs.active(js, set(), ext_on=frozenset({"chatapp"}))
    assert "telegram-incremental" not in jobs.active(js, set(), ext_on=frozenset({"chatapp"}),
                                                     paused=frozenset({"chatapp"}))
    # the copy run does not feed memory: the memory pause does not stop it
    assert "telegram-backup" in jobs.active(js, set(), ext_on=frozenset({"chatapp"}), paused=frozenset({"chatapp"}))
    # MODULES does not switch an extension's jobs (the registry does: §5.3), nor does another runner start them
    assert not jobs.active(js, {"chatapp", "telegram"})
    assert not jobs.active(js, set(), runner="host", ext_on=frozenset({"chatapp", "mailco"}))


def test_a_run_that_feeds_is_paused_with_its_source(tree):
    cat = _edit_chatapp(tree, lambda d: next(x for x in d["runs"] if x["id"] == "backup").update(feeds=True))
    js = g.jobs(cat)
    assert "telegram-backup" not in jobs.active(js, set(), ext_on=frozenset({"chatapp"}), paused=frozenset({"chatapp"}))
    assert "telegram-backup" in jobs.active(js, set(), ext_on=frozenset({"chatapp"}), paused=frozenset({"other"}))


def test_manifest_jobs_are_filtered_as_before(fixture_catalogue, migrated):
    every = jobs.load_all(migrated, fixture_catalogue)
    on = jobs.active(every, {"gmail"}, ext_on=frozenset({"mailco"}), paused=frozenset({"gmail"}))
    assert {"health-monitor", "gmail-incremental", "mailco-token-check"} <= set(on)
    assert "telegram-incremental" not in on


# ── the manifest and the generated jobs together ─────────────────────────────────────────────────
def test_name_clash_with_manifest_refused(tmp_path, fixture_catalogue):
    (tmp_path / "jobs.toml").write_text('[jobs.telegram-incremental]\nmodule="core"\nevery="1h"\nrun=["true"]\n')
    with pytest.raises(ValueError):
        jobs.load_all(tmp_path / "jobs.toml", fixture_catalogue)


def test_outside_strict_mode_the_manifest_wins_a_clash(tmp_path, fixture_catalogue):
    (tmp_path / "jobs.toml").write_text('[jobs.telegram-incremental]\nmodule="core"\nevery="1h"\nrun=["true"]\n')
    refused = []
    every = jobs.load_all(tmp_path / "jobs.toml", fixture_catalogue, strict=False, refused=refused)
    assert every["telegram-incremental"].module == "core" and every["telegram-backup"].module == "ext:chatapp"
    assert refused == ["chatapp: the job telegram-incremental is left out (the name is a job in the manifest)"]


def test_load_all_takes_the_manifest_already_loaded(tmp_path, fixture_catalogue):
    base = {"solo": jobs._job("solo", {"module": "core", "every": "1h", "run": ["true"]})}
    assert list(jobs.load_all(tmp_path / "nowhere.toml", fixture_catalogue, base=base))[0] == "solo"


def test_load_all_is_the_manifest_and_the_generated_jobs(tmp_path, fixture_catalogue):
    (tmp_path / "jobs.toml").write_text('[jobs.solo]\nmodule="core"\nevery="1h"\nrun=["true"]\n')
    assert list(jobs.load_all(tmp_path / "jobs.toml", fixture_catalogue)) == \
           ["solo", "telegram-backup", "telegram-incremental", "mailco-token-check"]


def test_production_descriptions_generate_only_the_platform_runs():
    """The checkout's own connectors/ directories have six scheduled runs, all platform parts', so they run on every
    installation: the vault's notes feed (notes-incremental), the memory graph's consolidation (memory-consolidate),
    its sorting of past plans (past-plans) and its scoring of which facts matter (fact-scores),
    and the cards, daily (memory-cards) and the first ones (first-cards);
    the fixture tree is only ever read by tests."""
    cat = r.catalogue(r.Roots())
    assert cat.refused == []
    made = g.jobs(cat, taken=frozenset(jobs.load()), strict=True)      # strict: any refusal fails here
    assert sorted(made) == ["fact-scores", "first-cards", "memory-cards", "memory-consolidate", "notes-incremental", "past-plans"]
    assert made["notes-incremental"].module == "ext:vault" and made["memory-consolidate"].module == "ext:graph"
    assert made["past-plans"].module == made["fact-scores"].module == "ext:graph"
    assert jobs.load_all() == {**jobs.load(), **made}
    assert made["first-cards"].run == [["./memory-cards.sh", "first"]]
    for job in made.values():             # one string per word: "./job.sh first" is a file that is not there
        for command in job.run:
            assert not command[0].startswith("./") or os.access(os.path.join(ROOT, command[0]), os.X_OK), command


def test_connectors_job_runs_one_command():
    assert jobs.load()["connectors"].run == [["python3", "scripts/connectors_run.py", "tick"]]


# ── what the registry and the settings say ───────────────────────────────────────────────────────
def test_registry_state_is_the_catalogue_and_the_extensions_that_are_on(tree):
    state = tree / "custom"                                  # the registry's root holds his own connectors too
    cat, on = jobs.registry_state(root=str(state), roots=_roots(str(tree)))
    assert [e["id"] for e in cat.extensions] == ["chatapp", "skyfeed", "recorder", "mailco", "my-steps", "notebook"]
    assert on == frozenset({"my-steps", "notebook"})        # a platform part is always on
    for cid in ("chatapp", "skyfeed"):
        (state / cid).mkdir()
        (state / cid / "on").touch()
    assert jobs.registry_state(root=str(state), roots=_roots(str(tree)))[1] == \
           frozenset({"chatapp", "skyfeed", "my-steps", "notebook"})


def test_paused_sources_are_those_whose_memory_is_off(tmp_path, monkeypatch):
    d = tmp_path / "sources"
    d.mkdir()
    (d / "settings.json").write_text(json.dumps({"sources": {"telegram": {"memory": False},
                                                             "gmail": {"memory": True, "backup": False}}}))
    monkeypatch.setenv("SUSLIK_SOURCES_DIR", str(d))
    paused = jobs.paused_sources()
    assert "telegram" in paused and "gmail" not in paused and "whatsapp" not in paused


def test_paused_sources_pause_nothing_when_the_settings_cannot_be_read(monkeypatch):
    import sources
    monkeypatch.setattr(sources, "settings", lambda *a: 1 / 0)
    assert jobs.paused_sources() == frozenset()


# ── the readers ──────────────────────────────────────────────────────────────────────────────────
def _scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYBOT_ROOT", ROOT)
    spec = importlib.util.spec_from_file_location(
        "scheduler_under_test", os.path.join(ROOT, "stack", "scheduler", "scheduler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_scheduler_runs_generated_jobs_the_registry_has_on(tmp_path, monkeypatch, fixture_catalogue, migrated):
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(jobs, "registry_state", lambda: (fixture_catalogue, frozenset({"chatapp"})))
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset())
    got = s.current_jobs()
    assert {"telegram-backup", "telegram-incremental", "health-monitor"} <= set(got)
    assert "mailco-token-check" not in got
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset({"chatapp"}))
    assert "telegram-incremental" not in s.current_jobs()


def test_the_scheduler_keeps_working_when_the_registry_cannot_be_read(tmp_path, monkeypatch, capsys):
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(jobs, "registry_state", lambda: 1 / 0)
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset())
    jobs._said.clear()
    first, second = s.current_jobs(), s.current_jobs()
    assert set(first) == set(second) == set(jobs.active(jobs.load(), set(s.settings.get_list("MODULES"))))
    assert capsys.readouterr().err.count("registry cannot be read") == 1
    monkeypatch.setattr(jobs, "registry_state", lambda: (r.Catalogue([], []), frozenset()))
    s.current_jobs()
    s.current_jobs()
    assert capsys.readouterr().err.count("resolved: the extension registry cannot be read") == 1


def test_the_scheduler_can_run_a_generated_job_by_hand(tmp_path, monkeypatch, fixture_catalogue, migrated):
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(jobs, "registry_state", lambda: (fixture_catalogue, frozenset()))
    ran = []
    monkeypatch.setattr(s, "run_job", lambda job: ran.append(job.name) or "success")
    assert s.main(["--once", "telegram-backup"]) == 0 and ran == ["telegram-backup"]


def test_the_health_monitor_checks_generated_jobs(tmp_path, monkeypatch, fixture_catalogue, migrated):
    import healthcheck as hc
    monkeypatch.setattr(jobs, "registry_state", lambda: (fixture_catalogue, frozenset({"chatapp"})))
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset())
    monkeypatch.setattr(hc, "SCHEDULER_STATE", str(tmp_path))
    (tmp_path / "telegram-incremental.json").write_text(json.dumps({"result": "failed", "status": 1}))
    keys = [p.key for p in hc.check_scheduler(0)]
    assert "unit:telegram-incremental" in keys


def test_the_health_monitor_says_when_generated_jobs_are_left_out(tmp_path, monkeypatch, tree, migrated):
    import healthcheck as hc
    monkeypatch.setattr(hc, "SCHEDULER_STATE", str(tmp_path))
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset())
    monkeypatch.setattr(jobs, "registry_state", lambda: 1 / 0)
    found = [p for p in hc.check_scheduler(0) if p.key == "registry:jobs"]
    assert len(found) == 1 and "registry cannot be read" in found[0].msg
    r._warned.clear()
    cat = _add(tree, _description("badclock", [{"id": "copy", "run": ["./copy.sh"],
                                                "schedule": {"cron": ["0 25 * * *"]}}]))
    monkeypatch.setattr(jobs, "registry_state", lambda: (cat, frozenset({"chatapp"})))
    found = [p for p in hc.check_scheduler(0) if p.key == "registry:jobs"]
    assert len(found) == 1 and "catalog/badclock is refused" in found[0].msg
    monkeypatch.setattr(jobs, "registry_state", lambda: (r.catalogue(_roots(TREE)), frozenset({"chatapp"})))
    assert not [p for p in hc.check_scheduler(0) if p.key == "registry:jobs"]


def test_a_failure_while_generating_leaves_the_manifest_and_is_reported(tmp_path, monkeypatch, fixture_catalogue,
                                                                         migrated):
    import healthcheck as hc
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "SCHEDULER_STATE", str(tmp_path))
    monkeypatch.setattr(jobs, "registry_state", lambda: (fixture_catalogue, frozenset({"chatapp"})))
    monkeypatch.setattr(jobs, "paused_sources", lambda: frozenset())
    monkeypatch.setattr(g, "jobs", lambda *a, **k: 1 / 0)
    # the manifest's jobs, and the liveness and memory-import-live jobs, which need no description
    assert set(s.current_jobs()) == set(jobs.active(jobs.load(migrated), set(s.settings.get_list("MODULES")))) \
        | {"liveness", "memory-import-live"}
    found = [p for p in hc.check_scheduler(0) if p.key == "registry:jobs"]
    assert len(found) == 1 and "ZeroDivisionError" in found[0].msg


def test_a_refused_description_is_reported_as_refused(tree, migrated):
    r._warned.clear()
    cat = _add(tree, _description("badclock", [{"id": "copy", "run": ["./copy.sh"],
                                                "schedule": {"cron": ["0 25 * * *"]}}]))
    problems = []
    import unittest.mock as um
    with um.patch.object(jobs, "registry_state", lambda: (cat, frozenset())):
        jobs.running(set(), problems=problems)
    assert [x for x in problems if x.startswith("catalog/badclock is refused")]
    assert not [x for x in problems if "not scheduled" in x]


def test_the_sources_page_knows_generated_jobs(monkeypatch, fixture_catalogue, migrated):
    import sources
    monkeypatch.setattr(jobs, "registry_state", lambda: (fixture_catalogue, frozenset()))
    m = sources.manifest()
    assert m["telegram-backup"].module == "ext:chatapp" and "health-monitor" in m
