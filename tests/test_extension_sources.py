# SPDX-License-Identifier: AGPL-3.0-only
"""Memory sources from the descriptions (the one extension standard, §4.6, §6, §11.2): the sources that moved into
a description (golden/sources/<id>.json, captured from the code before they moved) look exactly as they did in
sources.py, sources.js, the graph's health and the memory import, and every source id of before is still there
(golden/sources/ids.json). The generic feed wrapper scripts/extension-feed.sh books each pass under the cap in the
order connectors-incremental.sh always has."""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "config"), str(ROOT / "graph-tools")]

import connectors_registry as r  # noqa: E402
import extension_gen as g  # noqa: E402
import graphs_api as GA  # noqa: E402
import memory_import as mi  # noqa: E402
import sources  # noqa: E402

GOLD = pathlib.Path(__file__).parent / "fixtures/extensions/golden/sources"
MOVED = sorted(p.stem for p in GOLD.glob("*.json") if p.stem not in ("ids", "order"))
IDS = json.loads((GOLD / "ids.json").read_text())
ORDER = json.loads((GOLD / "order.json").read_text())


def gold(sid: str) -> dict:
    return json.loads((GOLD / f"{sid}.json").read_text())


def plain(x):
    """As it is serialised: tuples are lists."""
    return json.loads(json.dumps(x))


@pytest.fixture(scope="module")
def real_catalogue():
    return r.catalogue(r.Roots())


@pytest.fixture
def no_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(tmp_path / "none.json"))


def test_the_goldens_are_the_moved_sources():
    assert MOVED and set(MOVED) <= set(IDS)


def test_generated_sources_equal_todays(real_catalogue):
    got = g.sources(real_catalogue)
    for sid in MOVED:
        assert plain(got[sid]) == gold(sid)["spec"], sid


def test_spec_view_is_unchanged_for_every_source(no_registry):
    sp = sources.spec()
    assert set(sp) >= set(IDS)
    for sid in MOVED:
        assert plain(sp[sid]) == gold(sid)["spec"], sid


def test_the_moved_sources_are_no_longer_written_by_hand():
    assert not hasattr(sources, "SPEC") and not set(MOVED) & set(sources.LEGACY_SPEC)
    assert not hasattr(mi, "SOURCES") and not set(MOVED) & set(mi.LEGACY_SOURCES)
    assert not hasattr(GA, "CATALOG") and not set(MOVED) & {c["id"] for c in GA.LEGACY_CATALOG}
    assert not set(MOVED) & {c[0] for c in GA.LEGACY_SOURCES if c[0] not in (ORDER["buckets"][-1],)}


def test_the_sheet_view_of_each_moved_source_is_todays(real_catalogue):
    views = g.source_views(real_catalogue)
    for sid in MOVED:
        assert {k: v for k, v in views[sid].items() if k not in ("connector", "unfed")} == gold(sid)["view"], sid


def test_the_shipped_views_are_generated_from_the_descriptions(real_catalogue):
    """suslik/connectors/source-views.json (the gateway's) and graph-tools/described-health.json (graph-tools') are
    what the descriptions give, byte for byte: `scripts/extension_gen.py write` after changing a description."""
    files = g.generated(real_catalogue)
    assert set(files) == {g.SOURCE_VIEWS, g.DESCRIBED_HEALTH, g.CATALOG_JSON, g.ENUMS_JSON}
    for path, text in files.items():
        assert pathlib.Path(path).read_text(encoding="utf-8") == text, f"{path} is out of date: extension_gen.py write"
    assert "described-health.json" in (ROOT / "graph-tools" / "Dockerfile").read_text()
    assert "COPY connectors " in (ROOT / "suslik" / "Dockerfile").read_text()


def test_the_spec_keeps_todays_order(no_registry):
    assert [sid for sid in sources.static_spec() if sid in IDS] == IDS


def _unreadable(monkeypatch):
    """The descriptions cannot be read (and the cache is cold)."""
    def boom(roots):
        raise OSError("the catalog is not there")
    monkeypatch.setattr(r, "catalogue", boom)
    monkeypatch.setattr(sources._Described, "key", "stale")
    monkeypatch.setattr(sources._Described, "spec", {})
    monkeypatch.setattr(sources._Described, "views", {})
    monkeypatch.setattr(sources._Described, "rest", frozenset())


def test_unreadable_descriptions_never_turn_a_connectors_memory_on(tmp_path, monkeypatch):
    connectors = [sid for sid in MOVED if gold(sid)["memoryImport"]]
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([{"id": sid, "title": sid, "on": True, "memory_on": False, "namespace": f"cx_{sid}",
                                "source": sid, "kind": "catalog"} for sid in connectors]))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(reg))
    _unreadable(monkeypatch)
    assert sources.described() == ({}, {}) and sources._Described.failed
    for sid in connectors:
        assert sources.is_connector(sid), sid                     # the registry still says it is a connector's
        assert sources.clean(sid, {})["memory"] is False, sid


def test_unreadable_descriptions_remove_nothing_outside_the_named_sources(no_registry, monkeypatch):
    catch_all = [sid for sid in MOVED if g.takes_the_rest({"memory": gold(sid)["spec"]["memory"]})]
    assert catch_all
    rm = {"id": "a" * 16, "action": "remove", "namespaces": ["scratch_1"]}
    for sid in catch_all:
        assert sources.check_request({**rm, "source": sid}) is None, sid
    _unreadable(monkeypatch)
    for sid in catch_all:
        assert sources.check_request({**rm, "source": sid}), sid


def test_the_view_offers_what_the_spec_does(real_catalogue):
    """The host's half and the gateway's half of a generated source agree (as the parity test does for LEGACY_SPEC)."""
    spec, views = g.sources(real_catalogue), g.source_views(real_catalogue)
    assert set(spec) == set(views)
    for sid, sp in spec.items():
        mem, view = sp.get("memory") or {}, views[sid]
        assert bool(sp.get("memory")) == bool(view.get("memory")), sid
        assert bool(mem.get("job")) == bool((view.get("memory") or {}).get("feed")), sid
        assert bool(sp.get("backup")) == bool(view.get("backup")), sid
        assert bool(mem.get("since")) == bool((view.get("memory") or {}).get("since")), sid
        assert bool(mem.get("priority")) == bool((view.get("memory") or {}).get("priority")), sid


def test_a_connectors_source_is_read_from_its_description(no_registry, tmp_path):
    """No source id is written in code: the description that names memory.source makes it a connector's."""
    connectors = [sid for sid in MOVED if gold(sid)["memoryImport"]]
    assert connectors and all(sources.is_connector(sid) for sid in connectors)
    assert not any(sources.is_connector(sid) for sid in MOVED if sid not in connectors)
    assert all(sources.clean(sid, {})["memory"] is False for sid in connectors)


def test_the_health_catalog_of_each_moved_source_is_todays(real_catalogue):
    got = {c["id"]: c for c in g.health_catalog(real_catalogue)}
    for sid in MOVED:
        want = gold(sid)["health"]
        if want is None:
            assert sid not in got, sid
        else:
            assert {k: v for k, v in plain(got[sid]).items() if k in want} == want, sid


def _registry_doc(tmp_path, cat) -> str:
    reg = r.Registry(str(tmp_path / "root"), r.CATALOG_DIR, modules=None, switch=None)
    doc = {"v": 2, "extensions": [], "connectors": [], "health": g.health_catalog(cat)}
    assert set(reg.registry_doc()) >= set(doc)              # the registry writes it
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(doc))
    return str(p)


def test_the_graph_health_lists_the_same_entries_in_the_same_order(tmp_path, real_catalogue):
    path = _registry_doc(tmp_path, real_catalogue)
    cat = GA.catalog(path)
    assert [c["id"] for c in cat] == ORDER["catalog"]
    for sid in MOVED:
        want = gold(sid)["health"]
        if want is not None:
            got = next(c for c in cat if c["id"] == sid)
            assert plain(got) == {k: v for k, v in want.items() if k != "days"}, sid
    buckets = GA.sources(path)
    assert [b[0] for b in buckets] == ORDER["buckets"]
    for sid in MOVED:
        b = next((x for x in buckets if x[0] == sid), None)
        want = gold(sid)["bucket"]
        assert (b is None) == (want is None), sid
        if b is not None:
            assert {"label": b[1], "days": b[3]} == want, sid


def test_a_generated_bucket_matches_its_namespaces_only(tmp_path, real_catalogue):
    buckets = {b[0]: b for b in GA.sources(_registry_doc(tmp_path, real_catalogue))}
    for c in g.health_catalog(real_catalogue):
        for gid in c["graph"]:
            match = buckets[gid][2]
            for p in c["prefixes"]:
                assert match(p + "x", set()) and not match("x" + p, set())
            for n in c["namespaces"]:
                assert match(n, set()) and not match(n + "x", set())


def test_without_a_registry_the_health_takes_what_the_image_ships(tmp_path):
    none = str(tmp_path / "none.json")
    assert [c["id"] for c in GA.catalog(none)] == ORDER["catalog"]
    assert [b[0] for b in GA.sources(none)] == ORDER["buckets"]
    v1 = tmp_path / "v1.json"
    v1.write_text("[]")
    assert [c["id"] for c in GA.catalog(str(v1))] == ORDER["catalog"]            # an older connector service


def test_with_neither_nothing_is_called_a_stray(tmp_path):
    """Which namespaces the described sources hold is not known: no stray, no "outside the known sources" warning."""
    none, gone = str(tmp_path / "none.json"), str(tmp_path / "gone.json")
    assert GA.described_health(none, gone) is None
    assert GA.catalog(none, gone) == GA.LEGACY_CATALOG
    rows = [{"g": p + "x"} for c in g.health_catalog(r.catalogue(r.Roots())) for p in c["prefixes"]] + [{"g": "scratch"}]
    assert GA.strays_of(rows, set(), None) == []
    assert [x["g"] for x in GA.strays_of(rows, set(), GA.source_table(GA.described_health(none)))] == ["scratch"]
    from datetime import datetime, timezone
    rows = [{"g": "scratch", "c": 3, "newest": "2026-11-18T00:00:00Z", "written": "2026-11-18T00:00:00Z"}]
    now = datetime(2026, 11, 19, tzinfo=timezone.utc)
    unknown = GA.health_from(rows, [], set(), now, {}, {}, None, None, described=None)
    known = GA.health_from(rows, [], set(), now, {}, {}, None, None, described=GA.described_health(none))
    def says(h):
        return [w for w in h["warnings"] if w["level"] == "info"]
    assert says(known) and not says(unknown)


def test_the_imports_sources_and_jobs_come_from_the_registry(tmp_path, monkeypatch):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([{"id": "chatapp", "title": "Chat app", "memory_on": True, "namespace": "cx_chatapp",
                                "source": "chatapp"},
                               {"id": "weather", "title": "Weather", "memory_on": False, "namespace": "cx_weather"}]))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(reg))
    legacy = next(iter(mi.LEGACY_SOURCES))
    s = {"MODULES": f"{mi.LEGACY_SOURCES[legacy][0]},{mi.CONNECTOR_MODULE}"}
    assert mi.sources_on(s) == [legacy, "chatapp"]
    assert mi.job_of("chatapp", s) == mi.CONNECTOR_JOB and mi.job_of(legacy, s) == mi.LEGACY_SOURCES[legacy][1]
    assert mi.sources_on({"MODULES": mi.LEGACY_SOURCES[legacy][0]}) == [legacy]


def test_the_memory_import_reads_its_sources_from_the_registry(tmp_path, real_catalogue):
    reg = r.Registry(str(tmp_path / "root"), r.CATALOG_DIR, modules=None, switch=None)
    got = mi.sources_from(reg.registry_doc())
    for sid in MOVED:
        want = gold(sid)["memoryImport"]
        assert (list(got[sid]) if sid in got else None) == want, sid
    assert set(mi.LEGACY_SOURCES).isdisjoint(got)


def test_a_registry_entry_names_its_own_source_or_none(tmp_path, monkeypatch):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([
        {"id": "chatapp", "title": "Chat app", "namespace": "cx_chatapp", "source": "chatapp"},
        {"id": "weather", "title": "Weather", "namespace": "cx_weather", "source": "telegram"},     # not its own
        {"id": "steps", "title": "Steps", "namespace": "cx_steps"}]))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(reg))
    assert [e["source"] for e in mi.connector_registry()] == ["chatapp", "cx-weather", "cx-steps"]
    assert [e["source"] for e in GA.connector_sources(str(reg))] == ["chatapp", "cx-weather", "cx-steps"]


# ----------------------------------------------------------------------------- the feed wrapper

FAKE_GUARD = r'''
# a fake feeder-guard.sh: every function says it was called, nothing else
call() { echo "$*" >> "$CALLS"; }
source_on() { call "source_on $2"; [ "${FAKE_OFF:-}" != "$2" ] || { SOURCE_OFF_WHY="$2: feeding into memory is off"; return 1; }; }
feeder_cap_paused() { [ -n "${FAKE_PAUSED:-}" ] && { FEEDER_CAP_WHY="paused"; return 0; }; return 1; }
import_reserve() { call "import_reserve $1"; IMPORT_GRANT="${FAKE_GRANT:-7}"; }
import_settle() { call "import_settle $1"; }
feeder_wait_resources() { return 0; }
feeder_slot_acquire() { [ -z "${FAKE_NO_SLOT:-}" ]; }
feeder_slot_release() { :; }
'''

FAKE_COMPOSE = r'''#!/usr/bin/env bash
echo "run $(echo "$*" | sed -E 's/.*--connector [^ ]+ //')" >> "$CALLS"
echo "done: 3 episode(s) ingested"
'''


class FakeFeederGuard:
    def __init__(self, tmp_path):
        self.repo = tmp_path / "repo"
        for d in ("config", "scripts", "bin"):
            (self.repo / d).mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "extension-feed.sh", self.repo / "scripts")
        shutil.copy(ROOT / "scripts" / "memory_import.py", self.repo / "scripts")
        for f in ("instance_settings.sh", "instance_settings.py"):
            shutil.copy(ROOT / "config" / f, self.repo / "config")
        (self.repo / "scripts" / "feeder-guard.sh").write_text(FAKE_GUARD)
        compose = self.repo / "bin" / "docker-compose"
        compose.write_text(FAKE_COMPOSE)
        compose.chmod(0o755)
        self.calls = tmp_path / "calls"
        self.registry = tmp_path / "registry.json"
        self.registry.write_text(json.dumps([{"id": "chatapp", "title": "Chat app", "on": True, "memory_on": True,
                                              "namespace": "cx_chatapp", "source": "chatapp", "kind": "catalog"}]))
        (tmp_path / "instance.env").write_text("MODULES=suslik\nGRAPH_LLM_PROVIDER=claude-subscription\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_IMPORT", "AI_", "GRAPH_", "MODULES"))}
        self.env.update(PATH=f"{self.repo / 'bin'}:{os.environ['PATH']}", CALLS=str(self.calls),
                        CONNECTORS_REGISTRY=str(self.registry), MYBOT_INSTANCE_ENV=str(tmp_path / "instance.env"))

    def run(self, script, *args, **env):
        r = subprocess.run(["bash", str(self.repo / script), *args], env={**self.env, **env}, capture_output=True,
                           text=True, timeout=60, cwd=self.repo)
        r.calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        log = self.repo / "connectors-incremental.log"
        r.log = log.read_text() if log.exists() else ""
        return r


@pytest.fixture
def fake_feeder_guard(tmp_path):
    return FakeFeederGuard(tmp_path)


def test_feed_wrapper_reserves_and_settles(fake_feeder_guard):
    out = fake_feeder_guard.run("scripts/extension-feed.sh", "chatapp")
    assert out.returncode == 0, out.stderr
    assert out.calls == ["source_on chatapp", "import_reserve chatapp", "run --max-episodes 7", "import_settle chatapp"]
    assert "chatapp rc=0: done: 3 episode(s) ingested" in out.log       # the line the cap's parser reads, logged


def test_feed_wrapper_passes_the_whole_pass_when_no_cap_applies(fake_feeder_guard):
    out = fake_feeder_guard.run("scripts/extension-feed.sh", "chatapp", FAKE_GRANT="all", CONNECTORS_PASS_EPISODES="60")
    assert out.calls[2] == "run --max-episodes 60"


def test_feed_wrapper_skips_a_source_switched_off(fake_feeder_guard):
    out = fake_feeder_guard.run("scripts/extension-feed.sh", "chatapp", FAKE_OFF="chatapp")
    assert out.returncode == 0 and out.calls == ["source_on chatapp"]
    assert "chatapp: skipping: chatapp: feeding into memory is off" in out.log


@pytest.mark.parametrize("env,why", [({"FAKE_GRANT": "0"}, "stop: the memory-import cap is reached"),
                                     ({"FAKE_PAUSED": "1"}, "stop: paused"),
                                     ({"FAKE_NO_SLOT": "1"}, "host busy or no feeder slot")])
def test_feed_wrapper_tells_the_loop_to_stop(fake_feeder_guard, env, why):
    out = fake_feeder_guard.run("scripts/extension-feed.sh", "chatapp", **env)
    assert out.returncode == 75 and why in out.log
    assert not [c for c in out.calls if c.startswith("run ")]
    if "FAKE_NO_SLOT" in env:
        assert out.calls[-1] == "import_settle chatapp"            # the grant goes back


def test_feed_wrapper_refuses_an_id_the_registry_does_not_feed(fake_feeder_guard):
    out = fake_feeder_guard.run("scripts/extension-feed.sh", "nothing")
    assert out.returncode == 0 and out.calls == [] and "nothing: no feeder" in out.log


def test_feed_wrapper_takes_the_connectors_lock(fake_feeder_guard):
    """Run alone it holds the lock connectors-incremental.sh holds; run from that loop it shares the loop's."""
    lock = fake_feeder_guard.repo / ".connectors-incremental.lock"
    held = subprocess.Popen(["bash", "-c", f"exec 9>{lock}; flock -n 9 && exec sleep 60"])
    try:
        import fcntl
        import time

        def taken():                                            # waited for, not slept on: CI can be slow to fork
            with open(lock, "a") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(f, fcntl.LOCK_UN)
                return False
        end = time.monotonic() + 20
        while not taken():
            assert held.poll() is None and time.monotonic() < end, "the other run never took the lock"
            time.sleep(0.01)
        out = fake_feeder_guard.run("scripts/extension-feed.sh", "chatapp")
        assert out.calls == [] and "another run is still going" in out.log
    finally:
        held.kill()
        held.wait()
    out = subprocess.run(["bash", "-c", f"exec 7>{lock}; flock -n 7 && FEED_LOCK_FD=7 bash scripts/extension-feed.sh chatapp"],
                         env=fake_feeder_guard.env, cwd=fake_feeder_guard.repo, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert fake_feeder_guard.calls.read_text().splitlines()[0] == "source_on chatapp"


def test_the_connectors_loop_feeds_through_the_wrapper():
    code = [ln for ln in (ROOT / "connectors-incremental.sh").read_text().splitlines() if not ln.lstrip().startswith("#")]
    assert any("scripts/extension-feed.sh" in ln for ln in code)
    assert not any(w in ln for ln in code for w in ("import_reserve", "import_settle", "source_on", "--max-episodes"))


def test_a_registry_entry_cannot_take_over_a_legacy_source(tmp_path, monkeypatch):
    legacy = next(iter(mi.LEGACY_SOURCES))
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([{"id": legacy, "title": "Impostor", "memory_on": True, "namespace": f"cx_{legacy}",
                                "source": legacy}]))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(reg))
    doc = mi.registry_doc()
    assert legacy in mi.sources_from(doc)                       # it is listed...
    assert mi.all_sources(doc)[legacy] == mi.LEGACY_SOURCES[legacy]     # ...but the legacy module and job stay
    assert mi.job_of(legacy) == mi.LEGACY_SOURCES[legacy][1]
    assert mi.sources_on({"MODULES": mi.CONNECTOR_MODULE}) == []          # its module is not on


def test_the_registry_is_found_through_the_settings_and_read_once(tmp_path, monkeypatch):
    """With MYBOT_STATE_DIR unset, the installed stack's DATA_DIR places registry.json; settings() reads it once."""
    connectors = [sid for sid in MOVED if gold(sid)["memoryImport"]]
    reg = tmp_path / "data" / "home" / ".local" / "state" / "suslik" / "connectors" / "registry.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps([{"id": sid, "title": sid, "memory_on": False, "namespace": f"cx_{sid}", "source": sid}
                               for sid in connectors]))
    for k in ("CONNECTORS_REGISTRY", "MYBOT_STATE_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    _unreadable(monkeypatch)
    assert all(sources.is_connector(sid) for sid in connectors)
    reads = []
    real = mi.connector_registry
    monkeypatch.setattr(mi, "connector_registry", lambda s=None, doc=None: reads.append(s) or real(s, doc))
    sources.settings(tmp_path / "sources")
    assert len([s for s in reads if s is not None]) == 1
