# SPDX-License-Identifier: AGPL-3.0-only
"""The backup plan from the descriptions (docs: the one extension standard, §9.1, §9.2, B0): what scripts/backup.py
backs up, leaves out, reads back in the restore test, scans for SQLite and waits for is generated from every
description's `backup` block, plus the instance's host extras (config/rules/backup-extra.json, D35) and, until each
service has its description, backup.py's LEGACY_PARTS. B0 changes nothing: the plan equals today's two lists,
captured from the code before it (tests/fixtures/extensions/golden/backup)."""
import ast
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
from contextlib import redirect_stdout

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup as b  # noqa: E402
import extension_guards as G  # noqa: E402
import connectors_registry as cr  # noqa: E402
import connectors_run as orch  # noqa: E402
import extension_gen as g  # noqa: E402
import instance_settings  # noqa: E402
from connectors.engine import definition  # noqa: E402

GOLD = pathlib.Path(__file__).parent / "fixtures/extensions/golden/backup"
HOME = "/home/example"
MEETINGS = "/home/example/meetings/data"       # invented: the legacy golden's meetings folder is this setting's


@pytest.fixture
def real_catalogue():
    return cr.catalogue(cr.Roots(custom_root=None))


@pytest.fixture
def fixture_settings():
    def make(layout: str) -> dict:
        values = dict(instance_settings.parse((ROOT / "tests/fixtures/instance.env").read_text()))
        return b.plan_settings({**values, "STACK_LAYOUT": layout, "HOME": HOME, "MEETING_SYNC_DATA": MEETINGS})
    return make


# ── B0: the plan is today's lists ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("layout", ["legacy", "hardened"])
def test_plan_equals_todays_lists(layout, real_catalogue, fixture_settings):
    """No host extras: everything today's lists hold is Suslik's own (descriptions and LEGACY_PARTS)."""
    want = json.loads((GOLD / f"{layout}.json").read_text())
    plan = g.backup_plan(real_catalogue, layout=layout, settings=fixture_settings(layout),
                         extra=None).merged_with_legacy(layout, b.LEGACY_PARTS)
    assert sorted(plan.sources) == sorted(want["sources"])
    assert sorted(plan.excludes) == sorted(want["excludes"])
    assert sorted(map(tuple, plan.samples)) == sorted(map(tuple, want["samples"]))
    assert sorted(plan.sqlite_roots) == sorted(want["sqlite_roots"])
    assert sorted(plan.writer_jobs) == sorted(want["writer_jobs"])
    assert sorted(plan.writer_units) == sorted(want["writer_units"])


@pytest.mark.parametrize("layout", ["legacy", "hardened"])
def test_the_lists_need_no_extras_file_and_have_no_problem(layout, real_catalogue, fixture_settings, tmp_path):
    want = json.loads((GOLD / f"{layout}.json").read_text())
    lists = b.lists(fixture_settings(layout), HOME, real_catalogue, str(tmp_path))
    assert lists["problems"] == [] and sorted(lists["sources"]) == sorted(want["sources"])


def test_the_hardened_sources_keep_todays_order(real_catalogue, fixture_settings):
    want = json.loads((GOLD / "hardened.json").read_text())
    plan = g.backup_plan(real_catalogue, layout="hardened", settings=fixture_settings("hardened"),
                         extra=None).merged_with_legacy("hardened", b.LEGACY_PARTS)
    assert plan.sources == want["sources"] and plan.sqlite_roots == want["sqlite_roots"]


def test_the_backup_module_uses_the_plan():
    """backup.py's old names are the plan's lists: its tests and the rest of the module read them unchanged."""
    lists = b.lists(b.plan_settings(), b.HOME, cr.catalogue(cr.Roots(custom_root=None)), b.rules_dir())
    assert b.SOURCES == lists["sources"] and b.EXCLUDES == lists["excludes"]
    assert b.RESTORE_SAMPLES == lists["samples"] and b.SQLITE_SCAN_ROOTS == lists["sqlite_roots"]
    assert b.GRAPH_WRITER_JOBS == tuple(lists["writer_jobs"]) and b.GRAPH_WRITER_UNITS == tuple(lists["writer_units"])
    assert b.PLAN_PROBLEMS == lists["problems"] == []
    # the meetings folder comes from its setting, not from a folder name in code
    assert instance_settings.get("MEETING_SYNC_DATA") in b.SOURCES


def test_no_tracked_file_names_the_owners_meetings_folder():
    tracked = subprocess.run(["git", "grep", "-l", "meeting-sync-" + "deploy"], cwd=ROOT, capture_output=True, text=True)
    assert tracked.stdout == ""


def test_the_plan_command_prints_the_lists():
    out = io.StringIO()
    with redirect_stdout(out):
        assert b.main(["plan"]) == 0
    shown = json.loads(out.getvalue())
    assert shown["sources"] == b.SOURCES and [tuple(s) for s in shown["samples"]] == b.RESTORE_SAMPLES


# ── the settings the plan reads ──────────────────────────────────────────────────────────────────
def test_the_plan_settings_drop_trailing_slashes_and_name_the_meetings_folder():
    v = b.plan_settings({"DATA_DIR": "/srv/example/data/", "MEETING_SYNC_DATA": "/home/example/meetings/data/",
                         "BACKUP_REMOTE": "backup:bucket/", "HOME": "/home/example"})
    assert v["DATA_DIR"] == "/srv/example/data" and v["MEETING_SYNC_DATA"] == "/home/example/meetings/data"
    assert v["MEETING_SYNC_FOLDER"] == "/home/example/meetings" and v["BACKUP_REMOTE"] == "backup:bucket/"
    assert "MEETING_SYNC_FOLDER" not in b.plan_settings({"HOME": "/home/example"})


def test_an_unset_setting_of_a_legacy_part_fails_the_plan(real_catalogue, fixture_settings, tmp_path):
    """The legacy layout never backs up "/.env": a legacy part whose setting is not set is left out and named."""
    values = {k: v for k, v in fixture_settings("legacy").items() if not k.startswith("MEETING_SYNC")}
    lists = b.lists(values, HOME, real_catalogue, str(tmp_path))
    assert any("MEETING_SYNC_DATA" in p for p in lists["problems"]), lists["problems"]
    every = lists["sources"] + lists["excludes"] + [p for p, _ in lists["samples"]] + lists["sqlite_roots"]
    assert not any(p.startswith(("/.env", "/keystore", "/voices", "/incoming")) for p in every)
    # the hardened layout's lists are today's whatever is unset (its parts name no setting a host may lack)
    assert b.lists({**values, "STACK_LAYOUT": "hardened"}, HOME, real_catalogue, str(tmp_path))["problems"] == []


# ── the host extras (config/rules/backup-extra.json, D35) ────────────────────────────────────────
def test_a_missing_extras_file_is_no_extras_and_no_problem(tmp_path):
    assert b.read_extra(str(tmp_path), HOME) == (None, None)
    # the example documents the format but is never read as the instance's
    (tmp_path / "backup-extra.example.json").write_text((ROOT / "config/rules/backup-extra.example.json").read_text())
    assert b.read_extra(str(tmp_path), HOME) == (None, None)


def test_the_example_extras_file_is_valid_and_invented():
    extra, problem = b.read_extra(str(ROOT / "config" / "rules"), HOME, name="backup-extra.example.json")
    assert problem is None, problem
    paths = extra["sources"] + extra["exclude"] + [c[0] for c in extra["check"]] + extra["sqlite"]
    assert paths and all(p.startswith(HOME + "/") for p in paths)


def test_an_extras_file_is_one_more_part_of_the_legacy_lists(real_catalogue, fixture_settings, tmp_path):
    (tmp_path / "backup-extra.json").write_text(json.dumps({"sources": ["~/apps/notes"], "exclude": ["~/apps/notes/tmp"]}))
    lists = b.lists(fixture_settings("legacy"), HOME, real_catalogue, str(tmp_path))
    assert "/home/example/apps/notes" in lists["sources"] and "/home/example/apps/notes/tmp" in lists["excludes"]
    assert lists["problems"] == []


@pytest.mark.parametrize("text, why", [
    ('{"sources": ["relative/dir"]}', "absolute"),
    ('{"sources": ["/a/../etc"]}', ".."),
    ('{"places": ["/a"]}', "places"),
    ('{"check": [{"path": "/a/x", "is": "yaml"}]}', "yaml"),
    ('not json', "JSON"),
])
def test_an_extras_file_that_cannot_be_read_is_a_problem(tmp_path, real_catalogue, fixture_settings, text, why):
    (tmp_path / "backup-extra.json").write_text(text)
    extra, problem = b.read_extra(str(tmp_path), HOME)
    assert extra is None and why in problem, problem
    assert b.lists(fixture_settings("legacy"), HOME, real_catalogue, str(tmp_path))["problems"] == [problem]


def test_a_plan_problem_still_backs_up_what_resolves_and_fails_the_run(tmp_path, monkeypatch):
    """A plan problem never stops the backup: every part that resolves is backed up and restore-tested, and the run
    is recorded as failed with the problem, so the monitor alerts at once."""
    monkeypatch.setattr(b, "PLAN_PROBLEMS", ["the description platform/suslik is refused"])
    monkeypatch.setattr(b, "BUCKET", "backup:example")
    monkeypatch.setattr(b, "HARDENED", False)
    monkeypatch.setattr(b, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(b, "STATUS_FILE", str(tmp_path / "backup-status.json"))
    monkeypatch.setattr(b, "LOCK_FILE", str(tmp_path / "backup.lock"))
    ran = []
    monkeypatch.setattr(b, "do_backup", lambda st, weekday, manual=False: ran.append("backup") or {"snapshot_id": "abc"})
    monkeypatch.setattr(b, "do_restore_test", lambda: ran.append("restore") or {"problems": []})
    assert b.cmd_run() == 1
    assert ran == ["backup", "restore"]
    st = json.loads((tmp_path / "backup-status.json").read_text())
    assert st["last_backup_result"] == "failed" and "platform/suslik" in st["plan_error"]
    assert st["consecutive_failures"] == 1 and st["last_backup_stats"] == {"snapshot_id": "abc"}
    assert "platform/suslik" in st["last_backup_error"] and st["last_restore_result"] == "ok"
    import healthcheck as hc
    assert ("backup:plan", "critical") in [(p.key, p.severity) for p in hc.backup_problems(st, 1e12)]
    # the next run without a problem clears the mark
    monkeypatch.setattr(b, "PLAN_PROBLEMS", [])
    assert b.cmd_run() == 0
    st = json.loads((tmp_path / "backup-status.json").read_text())
    assert "plan_error" not in st and st["last_backup_result"] == "ok" and st["consecutive_failures"] == 0


def test_a_refused_description_with_a_backup_block_is_a_problem(tmp_path):
    platform = tmp_path / "platform"
    shutil.copytree(ROOT / "connectors" / "platform", platform)
    roots = cr.Roots(catalog=str(ROOT / "connectors" / "catalog"), platform=str(platform), destinations=None)
    assert b.refused_problems(cr.catalogue(roots)) == []
    # mutant: the suslik part's description no longer validates
    (platform / "suslik" / "connector.json").write_text('{"id": "suslik", "kind": "platform"}')
    problems = b.refused_problems(cr.catalogue(roots))
    assert len(problems) == 1 and "platform/suslik" in problems[0]
    # a refused catalog description without a backup block is not the backup's problem; one with it is
    catalog = tmp_path / "catalog"
    (catalog / "notes").mkdir(parents=True)
    (catalog / "notes" / "connector.json").write_text('{"id": "notes", "version": 1}')
    (catalog / "kept").mkdir()
    (catalog / "kept" / "connector.json").write_text('{"id": "kept", "backup": {"stores": ["x"]}}')
    roots = cr.Roots(catalog=str(catalog), platform=str(ROOT / "connectors" / "platform"), destinations=None)
    problems = b.refused_problems(cr.catalogue(roots))
    assert len(problems) == 1 and "catalog/kept" in problems[0], problems
    # a catalog description that only repeats a platform id is read from its own file, not from the kept one's
    (catalog / "graph").mkdir()
    (catalog / "graph" / "connector.json").write_text(json.dumps(
        {"id": "graph", "version": 1, "title": "Graph", "blurb": "A copy.", "runs": [{"id": "a", "run": ["./a.sh"]}]}))
    cat = cr.catalogue(roots)
    dup = next(r for r in cat.refusals if r.name == "graph")
    assert dup.place == "catalog" and dup.path == str(catalog / "graph" / "connector.json")
    assert [p for p in b.refused_problems(cat) if "graph" in p] == []


# ── LEGACY_PARTS: keyed by what is not described yet ─────────────────────────────────────────────
def test_every_legacy_part_is_a_description_or_a_service_but_the_whole_tree(real_catalogue):
    services = {p.stem for p in (ROOT / "docs" / "modules").glob("*.md")}
    described = {d["id"] for d in real_catalogue.extensions}
    assert [k for k in b.LEGACY_PARTS if k not in described | services] == ["whole-tree"]


# ── how the plan reads a description ─────────────────────────────────────────────────────────────
def _cat(*descriptions):
    return cr.Catalogue(extensions=[{"place": "catalog", **d} for d in descriptions], destinations=[])


SETTINGS = {"PROJECT_ROOT": "/opt/example", "DATA_DIR": "/srv/example/data", "VAULT_HOST_DIR": "/srv/example/vault"}


# ── the keyring's directories (docs/CIRCLES.md §11, §4's directory table; connectors/platform/keyring) ─────────────
KEYRING_KEPT = ("circles/keyring/keyring.db", "circles/keyring/escrow.json",
                "circles/keyring/escrow.0f3a0f3a0f3a0f3a.json", "circles/sealed/sealed.db",
                "circles/pub/keyring/key.pub",
                # the recovery codes' blobs: without a code's blob, the code opens no escrow
                "circles/anchor/recovery-blob.cbor", "circles/desk/recovery/0f3a.cbor")
KEYRING_LEFT_OUT = ("circles/keyring/master.key", "circles/keyring/master.key.tmp",
                    "circles/keyring/master.key.next", "circles/keyring/master.key.lock",
                    "circles/keyring-sock/graph-tools/sock", "circles/keyring-sock/graph-tools/token",
                    "circles/keys/keyring/key.pem", "circles/marks/keyring/release.json")


def _keyring_backup(cat, settings) -> tuple[list[str], list[str]]:
    """(kept, left out) of the keyring's files, as the hardened backup decides them: kept is under a source and not
    excluded (the same matcher find_sqlite uses: absolute paths, their subtrees and globs)."""
    plan = g.backup_plan(cat, layout="hardened", settings=settings, extra=None).merged_with_legacy(
        "hardened", b.LEGACY_PARTS)
    data = settings["DATA_DIR"]

    def kept(rel):
        p = f"{data}/{rel}"
        return any(p.startswith(s + "/") for s in plan.sources) and not b.is_excluded_dir(p, plan.excludes)
    every = KEYRING_KEPT + KEYRING_LEFT_OUT
    return [r for r in every if kept(r)], [r for r in every if not kept(r)]


def test_the_keyring_is_backed_up_without_its_master_key_sockets_signing_key_or_marks(real_catalogue,
                                                                                      fixture_settings):
    """The sealed keys, grants and the escrow (keyring.db, escrow.json) and the sealed items go into the backup; the
    master key never does in clear (keyring/krstore.py: only its escrow, sealed to the recovery key), nor the
    sockets and per-start tokens, the component key or the marks (§4: keys/<component>/ and marks/<reader>/ are
    not backed up)."""
    settings = fixture_settings("hardened")
    assert _keyring_backup(real_catalogue, settings) == (list(KEYRING_KEPT), list(KEYRING_LEFT_OUT))

    def mutated(change):
        ext = [json.loads(json.dumps(d)) for d in real_catalogue.extensions]
        change(next(d for d in ext if d["id"] == "keyring"))
        return cr.Catalogue(extensions=ext, destinations=list(real_catalogue.destinations))

    # mutant: the master key's exclude is dropped, and it is backed up next to the keys it opens
    cat = mutated(lambda d: d["backup"].update(exclude=[x for x in d["backup"]["exclude"] if x.get("glob") != "master.key*"]))
    assert "circles/keyring/master.key" in _keyring_backup(cat, settings)[0]
    # mutant: the sockets are named a store to back up
    cat = mutated(lambda d: d["backup"].update(stores=[*d["backup"]["stores"], "sockets"],
                                               exclude=[x for x in d["backup"]["exclude"] if x["store"] != "sockets"]))
    assert "circles/keyring-sock/graph-tools/token" in _keyring_backup(cat, settings)[0]
    # mutant: no keyring description (the circles store alone): the master key in clear and the sockets' tokens are
    # kept, while the keyring's signing key and marks stay out by the circles description's own `keys` and `marks`
    cat = cr.Catalogue(extensions=[d for d in real_catalogue.extensions if d["id"] != "keyring"],
                       destinations=list(real_catalogue.destinations))
    kept, left_out = _keyring_backup(cat, settings)
    assert {"circles/keyring/master.key", "circles/keyring-sock/graph-tools/token"} <= set(kept)
    assert left_out == ["circles/keys/keyring/key.pem", "circles/marks/keyring/release.json"]


# ── connected Susliks (docs/CIRCLES.md §10.10, §4; connectors/platform/federation and circles) ────────────────────
FEDERATION_KEPT = ("federation/mls-durable/state.db", "federation/root-sealed/root.sealed", "circles/desk/peers.db",
                   "circles/log/askers/0000000001.cbor")
FEDERATION_LEFT_OUT = ("federation/mls-secrets/state.db", "federation/mls-secrets/state.db-wal", "federation/tip/tip.json",
                       "federation/marks/restored.json", "circles/marks/federation/restored.json",
                       "circles/desk-open/peers/open.db", "circles/keys/federation-local/bearer",
                       "circles/keys/desk-egress-federation/bearer")


def test_connected_susliks_are_backed_up_without_the_mls_secrets_the_tip_the_marks_or_the_bearers(real_catalogue,
                                                                                                  fixture_settings):
    """A restore brings back who is paired, the sealed root key and desk-core's peers.db. It never brings back MLS
    secrets, nor the tip and marks that tell federation it was restored; the open words of asks and the bearers
    (stack-init makes them again) are left out too. Databases that are kept are copied with SQLite's own backup."""
    settings = fixture_settings("hardened")
    data = settings["DATA_DIR"]

    def decided(cat):
        plan = g.backup_plan(cat, layout="hardened", settings=settings, extra=None).merged_with_legacy(
            "hardened", b.LEGACY_PARTS)
        kept = [r for r in FEDERATION_KEPT + FEDERATION_LEFT_OUT
                if any(f"{data}/{r}".startswith(s + "/") for s in plan.sources)
                and not b.is_excluded_dir(f"{data}/{r}", plan.excludes)]
        return kept, plan
    kept, plan = decided(real_catalogue)
    assert kept == list(FEDERATION_KEPT)
    for db in (r for r in FEDERATION_KEPT if r.endswith(".db")):
        assert any(f"{data}/{db}".startswith(root.rstrip("/") + "/") for root in plan.sqlite_roots), db

    # mutants: each of federation's own excludes dropped, and what it guards would be backed up
    for glob in ("mls-secrets", "tip", "marks"):
        ext = [json.loads(json.dumps(d)) for d in real_catalogue.extensions]
        rule = next(d for d in ext if d["id"] == "federation")["backup"]
        rule["exclude"] = [x for x in rule["exclude"] if x["glob"] != glob]
        more = decided(cr.Catalogue(extensions=ext, destinations=list(real_catalogue.destinations)))[0]
        assert [r for r in more if r not in kept] == [r for r in FEDERATION_LEFT_OUT if r.startswith(f"federation/{glob}/")]


# ── the front desk's directories (docs/CIRCLES.md §4's directory table; connectors/platform/circles) ──────────────
# The code's paths: the spec's core/ is desk-core's desk/ (frontdesk/core_desk.py), and core/ and defs/ are the
# gateway's own store and definitions (suslik/src/contours.js); llm-proxy/ is desk-llm-proxy's
CIRCLES_KEPT = ("circles/anchor/genesis.cbor", "circles/log/approvers/0000000001.cbor", "circles/log/content/ab.cbor",
                "circles/desk/circles.db", "circles/day-signer/ledger.db", "circles/desk-export/seq.json",
                "circles/devices/device.json", "circles/pub/desk-core/key.pub", "circles/pub/desk-llm-proxy/key.pub",
                "circles/labels/labels.db", "circles/core/store.json", "circles/defs/defs.json",
                "circles/log/askers/0000000001.cbor", "circles/log/release/0000000001.cbor",
                "circles/log/changes/0000000001.cbor")
CIRCLES_LEFT_OUT = ("circles/desk-open/ask.json", "circles/desk-open/out/x", "circles/desk-open/peer-out/x",
                    "circles/enrol/x", "circles/enrol-in/x", "circles/enrol-app/x", "circles/check-in/flags/x",
                    "circles/check-in/auto/x", "circles/check-out/x", "circles/release/x", "circles/release-head/x",
                    "circles/days/x", "circles/days-head/x", "circles/calendar/events.jsonl",
                    "circles/trips-found/candidates.json",
                    "circles/registry/names.json", "circles/jobs/desk-dirty.json", "circles/queue/x", "circles/log/names/x",
                    "circles/digest/export/x", "circles/digest/horizon/x",
                    "circles/llm-proxy/hashes.db", "circles/marks/desk-core/restored.json",
                    "circles/keys/desk-core/key.pem", "circles/keys/desk-core-desk-llm/bearer",
                    "circles/keys/desk-llm-proxy/key.pem", "circles/bearer/token")


def _kept(cat, settings, files) -> list[str]:
    """Those of `files` (under DATA_DIR) the hardened backup keeps."""
    plan = g.backup_plan(cat, layout="hardened", settings=settings, extra=None).merged_with_legacy(
        "hardened", b.LEGACY_PARTS)
    paths = {r: f"{settings['DATA_DIR']}/{r}" for r in files}
    return [r for r, p in paths.items()
            if any(p.startswith(s + "/") for s in plan.sources) and not b.is_excluded_dir(p, plan.excludes)]


def _circles_backup(cat, settings) -> tuple[list[str], list[str]]:
    every = CIRCLES_KEPT + CIRCLES_LEFT_OUT
    kept = _kept(cat, settings, every)
    return kept, [r for r in every if r not in kept]


def test_the_front_desk_is_backed_up_as_its_directory_table_says(real_catalogue, fixture_settings):
    """§4: the chains, desk-core's database, the day signer's and desk-export's sequences (they must never go
    backwards), the devices, the published keys and the labels are backed up; open asks' clear text, the check-ins
    and check-outs, what is rebuilt (releases, days, the digests), the calendar and registry copies, the proxy's
    hashes, the marks (a restore relies on their absence) and the component keys and pair bearers are not."""
    settings = fixture_settings("hardened")
    assert _circles_backup(real_catalogue, settings) == (list(CIRCLES_KEPT), list(CIRCLES_LEFT_OUT))
    # and every key and bearer stack-init makes, not only the two above
    tree = ast.parse((ROOT / "scripts" / "stack-init.py").read_text(encoding="utf-8"))
    made = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
            and ast.unparse(n.targets[0]) in ("CIRCLES_COMPONENTS", "CIRCLES_BEARERS")}
    keys = [f"circles/keys/{c}/key.pem" for c in made["CIRCLES_COMPONENTS"]] \
        + [f"circles/keys/{p}/bearer" for p in made["CIRCLES_BEARERS"]]
    assert len(keys) >= 12 and _kept(real_catalogue, settings, keys) == []

    def mutated(change):
        ext = [json.loads(json.dumps(d)) for d in real_catalogue.extensions]
        change(next(d for d in ext if d["id"] == "circles"))
        return cr.Catalogue(extensions=ext, destinations=list(real_catalogue.destinations))

    def without(glob):
        return mutated(lambda d: d["backup"].update(exclude=[x for x in d["backup"]["exclude"] if x["glob"] != glob]))
    # mutants: the component keys, graph-tools' bearer, the marks, the proxy's hashes or the check-ins are backed up
    assert "circles/bearer/token" in _circles_backup(without("bearer"), settings)[0]
    assert "circles/keys/desk-core/key.pem" in _circles_backup(without("keys"), settings)[0]
    assert "circles/marks/desk-core/restored.json" in _circles_backup(without("marks"), settings)[0]
    assert "circles/llm-proxy/hashes.db" in _circles_backup(without("llm-proxy"), settings)[0]
    assert "circles/check-in/flags/x" in _circles_backup(without("check-in"), settings)[0]
    assert "circles/queue/x" in _circles_backup(without("queue"), settings)[0]
    assert "circles/log/names/x" in _circles_backup(without("log/names"), settings)[0]
    # mutants: desk-export's sequences are left out, and could go backwards after a restore; so are the owner's
    # contours, or the releases' chain (as `release/` is)
    for glob, lost in (("desk-export", "circles/desk-export/seq.json"), ("core", "circles/core/store.json"),
                       ("defs", "circles/defs/defs.json"), ("log/release", "circles/log/release/0000000001.cbor")):
        cat = mutated(lambda d, glob=glob: d["backup"]["exclude"].append({"store": "circles", "glob": glob}))
        assert lost in _circles_backup(cat, settings)[1], glob


def test_a_store_the_backup_does_not_name_is_left_out():
    d = {"id": "notes", "stores": [{"name": "kept", "what": "x", "at": "data:notes/kept"},
                                   {"name": "cache", "what": "x", "at": "data:notes/cache"}],
         "backup": {"stores": ["kept"], "consistency": "plain",
                    "exclude": [{"store": "kept", "glob": "tmp*"}],
                    "check": [{"store": "kept", "path": "a.json", "is": "json"}]}}
    plan = g.backup_plan(_cat(d), layout="hardened", settings=SETTINGS, extra=None)
    assert plan.sources == ["/srv/example/data/notes/kept"]
    assert set(plan.excludes) >= {"/srv/example/data/notes/cache", "/srv/example/data/notes/kept/tmp*"}
    assert plan.samples == [("/srv/example/data/notes/kept/a.json", "json")] and plan.sqlite_roots == []
    # mutant: the cache named too is backed up, and no longer left out
    d["backup"]["stores"].append("cache")
    plan = g.backup_plan(_cat(d), layout="hardened", settings=SETTINGS, extra=None)
    assert "/srv/example/data/notes/cache" in plan.sources and "/srv/example/data/notes/cache" not in plan.excludes


def test_a_snapshot_is_backed_up_through_its_copy_and_waits_for_the_writers():
    graph = {"id": "graph", "stores": [{"name": "memgraph", "what": "x", "at": "data:memgraph"}],
             "backup": {"stores": ["memgraph"], "consistency": "snapshot",
                        "quiesce": {"jobs": ["chat-incremental"], "units": ["chat-incremental.service"]},
                        "check": [{"store": "memgraph", "path": "memgraph.snapshot", "is": "counts"}]}}
    feeder = {"id": "chat", "runs": [{"id": "feed", "role": "memory", "run": ["./feed.sh"],
                                      "legacy": {"systemd": "chat-feed"}},
                                     {"id": "copy", "run": ["./copy.sh"], "feeds": True},
                                     {"id": "other", "run": ["./other.sh"]}]}
    plan = g.backup_plan(_cat(graph, feeder), layout="hardened", settings=SETTINGS, extra=None)
    assert plan.sources == [] and "/srv/example/data/memgraph" in plan.excludes and plan.samples == []
    assert plan.writer_jobs == ["chat-feed", "chat-copy", "chat-incremental"]
    assert plan.writer_units == ["chat-feed.service", "chat-incremental.service"]
    # mutant: without quiesce nothing is waited for
    del graph["backup"]["quiesce"]
    plan = g.backup_plan(_cat(graph, feeder), layout="hardened", settings=SETTINGS, extra=None)
    assert plan.writer_jobs == [] and plan.writer_units == []


def test_a_directory_inside_another_is_backed_up_through_it_unless_a_setting_names_it():
    """A data: store inside a whole tree is not listed again; a place a path setting names is, as today (the vault
    under DATA_DIR stays its own source)."""
    vault = {"id": "vault", "stores": [{"name": "vault", "what": "x", "at": {"setting": "VAULT_HOST_DIR", "default": "data:vault"}}],
             "backup": {"stores": ["vault"], "consistency": "plain"}}
    media = {"id": "media", "stores": [{"name": "media", "what": "x", "at": "data:media"}],
             "backup": {"stores": ["media"], "consistency": "sqlite"}}
    nested = {**SETTINGS, "VAULT_HOST_DIR": "/srv/example/data/notes"}
    parts = {"whole-tree": {"hardened": {"sources": ["{DATA_DIR}"], "sqlite": ["{DATA_DIR}"]}}}
    plan = g.backup_plan(_cat(vault, media), layout="hardened", settings=nested, extra=None).merged_with_legacy(
        "hardened", parts)
    assert plan.sources == ["/srv/example/data/notes", "/srv/example/data"]
    assert plan.sqlite_roots == ["/srv/example/data"]


def test_a_setting_that_names_its_default_is_not_a_place_of_its_own():
    """OPENCLAW_CONFIG_DIR set to the checkout's own openclaw directory is that default: inside the checkout, it is
    backed up through it; set elsewhere, it is listed."""
    oc = {"id": "assistant", "stores": [{"name": "state", "what": "x",
                                         "at": {"setting": "OPENCLAW_CONFIG_DIR", "default": "checkout:openclaw"}}],
          "backup": {"stores": ["state"], "consistency": "plain"}}
    repo = {"id": "suslik", "stores": [{"name": "checkout", "what": "x", "at": "checkout"}],
            "backup": {"stores": ["checkout"], "consistency": "plain"}}
    same = {**SETTINGS, "OPENCLAW_CONFIG_DIR": "/opt/example/openclaw"}
    assert g.backup_plan(_cat(oc, repo), layout="hardened", settings=same, extra=None).sources == ["/opt/example"]
    elsewhere = {**SETTINGS, "OPENCLAW_CONFIG_DIR": "/opt/example/assistant"}
    assert g.backup_plan(_cat(oc, repo), layout="hardened", settings=elsewhere, extra=None).sources == \
        ["/opt/example/assistant", "/opt/example"]


def test_a_vault_at_its_own_default_inside_the_data_directory_stays_its_own_source(real_catalogue, fixture_settings):
    """Today's hardened list names the vault whatever its path: VAULT_HOST_DIR equal to DATA_DIR/vault (the vault's
    own default, data:vault) keeps the three sources, so restic's snapshot paths do not change."""
    values = {**fixture_settings("hardened"), "VAULT_HOST_DIR": "/srv/bot/data/vault"}
    plan = g.backup_plan(real_catalogue, layout="hardened", settings=values, extra=None).merged_with_legacy(
        "hardened", b.LEGACY_PARTS)
    assert plan.sources == ["/opt/suslik", "/srv/bot/data/vault", "/srv/bot/data"]


def test_a_legacy_part_stands_in_for_a_described_part_and_adds_an_undescribed_one():
    media = {"id": "media", "stores": [{"name": "media", "what": "x", "at": "data:media"}],
             "backup": {"stores": ["media"], "consistency": "plain",
                        "check": [{"store": "media", "path": "key", "is": "nonempty"}]}}
    parts = {"media": {"legacy": {"check": [["{DATA_DIR}/old/key", "nonempty"]]}},
             "chat": {"legacy": {"sources": ["{DATA_DIR}/chat"]}, "hardened": {}}}
    legacy = g.backup_plan(_cat(media), layout="legacy", settings=SETTINGS, extra=None).merged_with_legacy("legacy", parts)
    assert legacy.samples == [("/srv/example/data/old/key", "nonempty")] and legacy.sources == ["/srv/example/data/chat"]
    hardened = g.backup_plan(_cat(media), layout="hardened", settings=SETTINGS, extra=None).merged_with_legacy(
        "hardened", parts)
    assert hardened.samples == [("/srv/example/data/media/key", "nonempty")]
    assert hardened.sources == ["/srv/example/data/media"]


def test_the_extras_are_one_more_part():
    extra = {"sources": ["/home/example/app"], "exclude": ["/home/example/app/cache"],
             "check": [["/home/example/app/a.json", "json"]], "sqlite": ["/home/example/app"]}
    plan = g.backup_plan(_cat(), layout="legacy", settings=SETTINGS, extra=extra)
    assert plan.sources == ["/home/example/app"] and "/home/example/app/cache" in plan.excludes
    assert plan.samples == [("/home/example/app/a.json", "json")] and plan.sqlite_roots == ["/home/example/app"]


# ── the checkout as a location ───────────────────────────────────────────────────────────────────
def test_the_checkout_and_the_vault_resolve_through_the_paths():
    p = orch.Paths(root="/s/connectors", engine="", schema="", catalog="", repo="/opt/example",
                   environ={"VAULT_HOST_DIR": "/srv/example/vault"})
    assert p.place("checkout") == "/opt/example" and p.place("checkout:openclaw") == "/opt/example/openclaw"
    assert p.place({"setting": "OPENCLAW_CONFIG_DIR", "default": "checkout:openclaw"}) == "/opt/example/openclaw"
    assert p.place("vault:Notes") == "/srv/example/vault/Notes"
    assert orch.Paths(root="", engine="", schema="", catalog="", repo="").place("checkout") is None


def test_the_platform_names_the_checkout_and_says_how_the_graph_is_checked(real_catalogue):
    suslik, assistant, graph = (real_catalogue.get(i) for i in ("suslik", "assistant", "graph"))
    assert next(s for s in suslik["stores"] if s["name"] == "checkout")["at"] == "checkout"
    assert assistant["stores"][0]["at"] == {"setting": "OPENCLAW_CONFIG_DIR", "default": "checkout:openclaw"}
    assert graph["backup"]["consistency"] == "snapshot" and graph["backup"]["quiesce"]
    assert [c["is"] for c in graph["backup"]["check"]] == ["counts"]
    every = json.dumps([d.get("stores", []) for d in real_catalogue.extensions])
    assert "suslik-checkout" not in every and "data:openclaw" not in every


@pytest.mark.parametrize("at, ok", [("checkout", True), ("checkout:openclaw", True), ("checkout:../etc", False),
                                    ("checkout:", False)])
def test_a_checkout_location_is_a_form_both_validators_know(at, ok):
    d = {"id": "assistant", "kind": "platform", "version": 1, "title": "Assistant", "blurb": "Its state.",
         "stores": [{"name": "state", "what": "Its state", "at": at}],
         "backup": {"stores": ["state"], "consistency": "plain", "schedule": "daily"}}
    text = json.dumps(d)
    if ok:
        definition.load(text, custom=False, place="platform")
    else:
        with pytest.raises(definition.Invalid):
            definition.load(text, custom=False, place="platform")


# ── LEGACY_PARTS only shrinks (§11.2: keys may go, never come; tests/extension_guards.py shrink_only) ─────────
grown = G.legacy_parts_grown


def test_legacy_parts_only_shrink(capsys):
    found = [f for f in G.shrink_only(ROOT) if G.BACKUP_TABLE in f or f == G.SKIPPED]
    skipped = [f for f in found if f.startswith(G.SKIPPED_PREFIX)]
    assert [f for f in found if f not in skipped] == []
    if skipped:
        with capsys.disabled():
            print("; ".join(skipped))
        pytest.skip("; ".join(skipped))


def test_a_grown_legacy_part_is_found():
    base = {"chat": {"legacy": {"exclude": ["{DATA_DIR}/a"]}}}
    assert grown(base, base) == [] and grown(base, {}) == []
    assert grown(base, {**base, "mail": {"legacy": {}}}) == ["mail"]
    assert grown(base, {"chat": {"legacy": {"exclude": ["{DATA_DIR}/a", "{DATA_DIR}/b"]}}}) == \
        ['chat/legacy/exclude: "{DATA_DIR}/b"']
    assert grown(base, {"chat": {"legacy": {}, "hardened": {}}}) == ["chat/hardened"]


def test_a_failed_run_without_a_plan_problem_clears_a_stale_plan_error(tmp_path, monkeypatch):
    (tmp_path / "backup-status.json").write_text(json.dumps({"plan_error": "an earlier problem"}))
    monkeypatch.setattr(b, "PLAN_PROBLEMS", [])
    monkeypatch.setattr(b, "BUCKET", "backup:example")
    monkeypatch.setattr(b, "HARDENED", False)
    monkeypatch.setattr(b, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(b, "STATUS_FILE", str(tmp_path / "backup-status.json"))
    monkeypatch.setattr(b, "LOCK_FILE", str(tmp_path / "backup.lock"))

    def boom(st, weekday, manual=False):
        raise RuntimeError("the repository is unreachable")
    monkeypatch.setattr(b, "do_backup", boom)
    assert b.cmd_run() == 1
    st = json.loads((tmp_path / "backup-status.json").read_text())
    assert st["last_backup_result"] == "failed" and "plan_error" not in st
