# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/connectors_feeder.py and connectors-incremental.sh: the connectors' episodes into memory.

Pinned: nothing is fed while a connector's memory is off; a run stops at the cap's grant and says `done: N`; a key
already fed is skipped, a changed body under the same key is added again; a bad record is skipped and counted; and the
sandbox's output is untrusted: links and non-regular files are refused and the feeder never opens `sealed/` or
`state/`. The wrapper takes each pass from the memory-import cap and books it after."""
import builtins
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
import connectors_feeder as CF  # noqa: E402


class Sink:
    def __init__(self, fail=0, pause=None):
        self.added, self.closed, self.fail, self.pause = [], False, fail, pause

    def add(self, name, body, source_description, reference_time, group_id, source_type="message"):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("the graph is down")
        self.added.append((name, body, source_description, reference_time, group_id, source_type))

    def paused(self):
        return self.pause

    def close(self):
        self.closed = True


def rec(key, body="Sleep score 82", name=None, when="2026-11-20"):
    return {"key": key, "name": name or f"Weather · {key}", "body": body, "when": when}


@pytest.fixture
def world(tmp_path, monkeypatch):
    root, state = tmp_path / "connectors", tmp_path / "state"
    root.mkdir()
    state.mkdir()
    monkeypatch.setattr(CF, "ROOT_DIR", str(root))
    monkeypatch.setattr(CF, "STATE_DIR", str(state))
    made = []
    sink = Sink()

    def make(env):
        made.append(1)
        return sink
    monkeypatch.setattr(CF.F, "_make_sink", make)
    w = type("W", (), {})()
    w.root, w.state, w.sink, w.made = root, state, sink, made

    def registry(*entries):
        (root / "registry.json").write_text(json.dumps(
            [{"id": i, "title": t, "on": True, "memory_on": on, "namespace": "cx_" + i.replace("-", "_"),
              "source": "cx-" + i, "kind": "custom"} for i, t, on in entries]))

    def episodes(cid, name, records):
        d = root / cid / "out" / "episodes"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records))

    w.registry, w.episodes = registry, episodes
    return w


def run(argv, capsys):
    rc = CF.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_nothing_is_written_while_memory_is_off(world, capsys):
    world.registry(("my-weather", "My weather", False))
    world.episodes("my-weather", "a.jsonl", [rec("d1"), rec("d2")])
    rc, out, _ = run([], capsys)
    assert rc == 0 and "done: 0 episode(s) ingested" in out and "memory is off" in out
    assert world.made == [] and world.sink.added == [] and not list(world.state.iterdir())


def test_the_cap_grant_limits_a_run_and_a_rerun_skips_what_is_done(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1", when="2026-11-18"), rec("d2", when="2026-11-19"), rec("d3")])
    rc, out, _ = run(["--max-episodes", "2"], capsys)
    assert rc == 0 and "done: 2 episode(s) ingested (0 skipped); stopped early, more to send" in out
    assert [a[0] for a in world.sink.added] == ["Weather · d1", "Weather · d2"]
    name, body, sd, when, group, kind = world.sink.added[0]
    assert (sd, group, kind) == ("My weather connector", "cx_my_weather", "text") and when.isoformat().startswith("2026-11-18")
    assert world.sink.closed
    state = json.loads((world.state / "connectors-feeder-state-my-weather.json").read_text())
    assert sorted(state["fed"]) == ["d1", "d2"]
    run([], capsys)
    assert [a[0] for a in world.sink.added][2:] == ["Weather · d3"]
    _, out, _ = run([], capsys)
    assert "done: 0 episode(s) ingested" in out and len(world.sink.added) == 3


def test_a_changed_body_under_the_same_key_is_added_as_a_new_version_once(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1", body="Sunny")])
    run([], capsys)
    world.episodes("my-weather", "b.jsonl", [rec("d1", body="Sunny, then rain")])
    run([], capsys)
    run([], capsys)
    assert [a[1] for a in world.sink.added] == ["Sunny", "Sunny, then rain"]


def test_a_bad_record_is_skipped_and_counted(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [
        rec("big", body="x" * 9000), rec("when", when="yesterday"), rec("nul", body="a\0b"),
        rec("name", name="n" * 201), rec("k" * 201), "not json", "[1, 2]", {"key": "only"},
        {**rec("num"), "key": 5}, rec("ok1"), rec("edge", body="y" * 8000, name="n" * 200),
        rec("when-time", when="2026-11-20T08:30:00Z")])
    rc, out, _ = run([], capsys)
    assert rc == 0 and "9 invalid record(s) skipped" in out and "done: 3 episode(s) ingested (9 skipped)" in out
    assert sorted(a[0] for a in world.sink.added) == ["Weather · ok1", "Weather · when-time", "n" * 200]


def test_a_dry_run_counts_the_backlog_and_sends_nothing(world, capsys):
    world.registry(("my-weather", "My weather", True), ("oura", "Oura", False))
    world.episodes("my-weather", "a.jsonl", [rec("d1"), rec("d2")])
    world.episodes("oura", "a.jsonl", [rec("o1")])
    rc, out, _ = run(["--dry-run"], capsys)
    assert rc == 0 and "done: 2 episode(s) (dry-run)" in out and "already: 0 episode(s) in the graph" in out
    assert world.made == [] and not list(world.state.iterdir())
    run(["--connector", "my-weather", "--max-episodes", "1"], capsys)
    _, out, _ = run(["--connector", "my-weather", "--dry-run"], capsys)
    assert "done: 1 episode(s) (dry-run)" in out and "already: 1 episode(s) in the graph" in out


def test_one_connector_can_be_named(world, capsys):
    world.registry(("my-weather", "My weather", True), ("oura", "Oura", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1")])
    world.episodes("oura", "a.jsonl", [rec("o1")])
    run(["--connector", "oura"], capsys)
    assert [a[4] for a in world.sink.added] == ["cx_oura"]


def test_the_feeder_never_opens_sealed_or_state(world, capsys, monkeypatch):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1")])
    base = world.root / "my-weather"
    (base / "sealed").mkdir()
    (base / "sealed" / "token.sealed").write_text("SECRET-BLOB")
    (base / "state").mkdir()
    (base / "state" / "cursor.json").write_text('{"key": "x", "name": "n", "body": "STATE-DATA", "when": "2026-11-01"}')
    (base / "definition.json").write_text("{}")
    (base / "out" / "episodes" / "note.txt").write_text("not jsonl")
    seen = []                       # what was opened: (name, relative to a directory already open?)
    real_open, real_fopen = os.open, builtins.open

    def spy_open(path, *a, **k):
        seen.append((str(path), k.get("dir_fd") is not None))
        return real_open(path, *a, **k)

    def spy_fopen(f, *a, **k):
        seen.append((str(f), False))
        return real_fopen(f, *a, **k)
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(builtins, "open", spy_fopen)
    rc, out, _ = run([], capsys)
    monkeypatch.undo()
    assert rc == 0 and "done: 1 episode(s) ingested" in out
    assert "STATE-DATA" not in json.dumps([a[1] for a in world.sink.added])
    everything = " ".join(n for n, _ in seen)
    for private in ("sealed", "token.sealed", "cursor.json", "definition.json", "note.txt", "my-weather/state"):
        assert private not in everything, private
    # under the connector only its out/episodes and the one file there are ever opened, each from its parent
    under = [n for n, relative in seen if relative]
    assert under == ["registry.json", "my-weather", "out", "episodes", "a.jsonl"], under


def test_links_and_special_files_are_refused(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1")])
    outside = world.root.parent / "outside.jsonl"
    outside.write_text(json.dumps(rec("stolen")) + "\n")
    eps = world.root / "my-weather" / "out" / "episodes"
    os.symlink(outside, eps / "b.jsonl")
    os.mkfifo(eps / "c.jsonl")
    rc, out, err = run([], capsys)
    assert rc == 0 and "done: 1 episode(s) ingested" in out
    assert "refused b.jsonl" in err and "refused c.jsonl" in err
    assert [a[0] for a in world.sink.added] == ["Weather · d1"]


def test_a_linked_directory_on_the_way_is_refused(world, capsys):
    world.registry(("my-weather", "My weather", True))
    elsewhere = world.root.parent / "elsewhere" / "episodes"
    elsewhere.mkdir(parents=True)
    (elsewhere / "a.jsonl").write_text(json.dumps(rec("stolen")) + "\n")
    out_dir = world.root / "my-weather" / "out"
    out_dir.mkdir(parents=True)
    os.symlink(elsewhere, out_dir / "episodes")
    rc, out, _ = run([], capsys)
    assert rc == 0 and "done: 0 episode(s) ingested" in out and world.sink.added == []
    os.unlink(out_dir / "episodes")
    shutil.rmtree(out_dir)
    os.symlink(elsewhere.parent, out_dir)
    assert run([], capsys)[1].count("done: 0") == 1 and world.sink.added == []


def test_a_namespace_outside_cx_is_refused(world):
    (world.root / "registry.json").write_text(json.dumps([
        {"id": "a", "title": "A", "namespace": "telegram_main", "memory_on": True},
        {"id": "b", "title": "B", "namespace": "meetings", "memory_on": True},
        {"id": "c", "title": "C", "namespace": "cx_c", "memory_on": True}]))
    assert [e["id"] for e in CF.load_registry()] == ["c"]


def test_the_v2_registry_is_read_by_its_connectors_list_and_a_bare_list_is_v1(world):
    entries = [{"id": "c", "title": "C", "namespace": "cx_c", "memory_on": True}]
    (world.root / "registry.json").write_text(json.dumps({"v": 2, "extensions": [{"id": "graph"}], "connectors": entries}))
    assert [e["id"] for e in CF.load_registry()] == ["c"]
    (world.root / "registry.json").write_text(json.dumps(entries))
    assert [e["id"] for e in CF.load_registry()] == ["c"]
    (world.root / "registry.json").write_text(json.dumps({"v": 2, "connectors": "junk"}))
    assert CF.load_registry() == []


def test_a_when_before_1970_or_after_tomorrow_is_skipped_and_counted(world, capsys):
    world.registry(("my-weather", "My weather", True))
    future = (time.strftime("%Y-%m-%d", time.gmtime(time.time() + 5 * 86400)))
    world.episodes("my-weather", "a.jsonl", [rec("old", when="1969-12-31"), rec("zero", when="0001-01-01"),
                                              rec("far", when=future), rec("far2", when="9999-12-31T00:00:00Z"),
                                              rec("ok", when="1970-01-02"),
                                              rec("today", when=time.strftime("%Y-%m-%d", time.gmtime()))])
    _, out, _ = run([], capsys)
    assert "4 invalid record(s) skipped" in out and sorted(a[0] for a in world.sink.added) == ["Weather · ok", "Weather · today"]


def test_the_state_is_saved_every_two_sends_so_a_kill_loses_at_most_two(world, capsys, monkeypatch):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec(f"d{i}", when=f"2026-11-0{i + 1}") for i in range(5)])
    saved = []
    real = CF.F.save_state
    monkeypatch.setattr(CF.F, "save_state", lambda path, st, keys=None: (saved.append(len(st["fed"])), real(path, st, keys)))
    run([], capsys)
    assert saved[:2] == [2, 4] and saved[-1] == 5


def test_the_fed_keys_are_capped_keeping_the_newest(world, capsys, monkeypatch):
    monkeypatch.setattr(CF, "FED_MAX", 3)
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec(f"d{i}", when=f"2026-11-0{i + 1}") for i in range(5)])
    run([], capsys)
    state = json.loads((world.state / "connectors-feeder-state-my-weather.json").read_text())
    assert list(state["fed"]) == ["d2", "d3", "d4"]


def test_a_registry_entry_that_is_not_one_is_left_out(world, capsys):
    (world.root / "registry.json").write_text(json.dumps([
        {"id": "../x", "title": "X", "namespace": "cx_x", "memory_on": True},
        {"id": "ok", "title": "Ok", "namespace": "bad ns", "memory_on": True},
        "junk", {"id": "fine", "title": "Fine", "namespace": "cx_fine", "memory_on": True}]))
    assert [e["id"] for e in CF.load_registry()] == ["fine"]


def test_the_subscription_pause_stops_the_run_and_marks_nothing(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec("d1"), rec("d2")])
    world.sink.fail, world.sink.pause = 1, ("the weekly share is used", time.time() + 3600)
    rc, out, err = run([], capsys)
    assert rc == 0 and "paused at" in err and "done: 0 episode(s) ingested" in out and "more to send" in out
    assert not (world.state / "connectors-feeder-state-my-weather.json").exists()


def test_a_sustained_failure_aborts_with_what_was_sent(world, capsys):
    world.registry(("my-weather", "My weather", True))
    world.episodes("my-weather", "a.jsonl", [rec(f"d{i}") for i in range(9)])
    world.sink.fail = 99
    rc, out, err = run([], capsys)
    assert rc == 3 and "aborted: stopped after 0 ingested" in err and world.sink.closed


# ---------------------------------------------------------------------------- the wrapper

_STUBS = r"""
docker-compose() { echo "$*" >> "$CALLS"; echo 'done: 3 episode(s) ingested (0 skipped)'; }
timeout() { shift; "$@"; }
export -f docker-compose timeout
"""


def _wrapper(tmp_path, *, provider="anthropic", settings=None, cap="1/day", registry=None, spent=None, paused=False,
             avail_kb=8_000_000):
    repo = tmp_path / "repo"
    for d in ("config", "scripts", "graphiti-feeder"):
        (repo / d).mkdir(parents=True)
    shutil.copy(os.path.join(ROOT, "connectors-incremental.sh"), repo)
    for f in ("feeder-guard.sh", "memory_import.py", "sources.py", "extension-feed.sh"):
        shutil.copy(os.path.join(ROOT, "scripts", f), repo / "scripts")
    for f in ("instance_settings.sh", "instance_settings.py"):
        shutil.copy(os.path.join(ROOT, "config", f), repo / "config")
    (repo / "graphiti-feeder" / "subscription_cap.py").write_text(
        f"import sys\nprint('paused until the reset')\nsys.exit({2 if paused else 0})\n")
    (tmp_path / "instance.env").write_text(
        f"GRAPH_LLM_PROVIDER={provider}\nGRAPH_LLM_MODEL=claude-haiku-5-5\nAI_PROVIDER={provider}\n"
        f"MEMORY_IMPORT_CAP={cap}\nMODULES=suslik\n")
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "settings.json").write_text(json.dumps({"sources": settings or {}}))
    (tmp_path / "registry.json").write_text(json.dumps(registry if registry is not None else [
        {"id": "oura", "title": "Oura", "on": True, "memory_on": True, "namespace": "cx_oura", "source": "cx-oura", "kind": "catalog"},
        {"id": "my-weather", "title": "My weather", "on": True, "memory_on": False, "namespace": "cx_my_weather",
         "source": "cx-my-weather", "kind": "custom"}]))
    mi = tmp_path / "mi"
    if spent is not None:
        import datetime as dt
        mi.mkdir()
        (mi / "ledger.json").write_text(json.dumps({"windows": {f"day:{dt.date.today():%Y-%m-%d}": {"spent": spent, "reserved": 0}}}))
    proc = tmp_path / "proc"
    (proc / "pressure").mkdir(parents=True)
    (proc / "meminfo").write_text(f"MemAvailable: {avail_kb} kB\n")
    (proc / "vmstat").write_text("pswpin 100\n")
    (proc / "loadavg").write_text("1.00 1.00 1.00 1/100 1\n")
    (proc / "pressure" / "memory").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    calls = tmp_path / "calls"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_IMPORT", "AI_", "GRAPH_", "MODULES"))}
    env.update(MYBOT_INSTANCE_ENV=str(tmp_path / "instance.env"), MEMORY_IMPORT_DIR=str(mi), SUSLIK_SOURCES_DIR=str(sources),
               CONNECTORS_REGISTRY=str(tmp_path / "registry.json"), CALLS=str(calls),
               FEEDER_PROC=str(proc), FEEDER_MAX_LOAD="1000", FEEDER_SWAP_SAMPLE_S="0", CONNECTORS_WAIT_S="1",
               FEEDER_RESOURCES_POLL_S="0.2")
    r = subprocess.run(["bash", "-c", _STUBS + f"bash {repo}/connectors-incremental.sh"], env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    log = repo / "connectors-incremental.log"
    return (log.read_text() if log.exists() else ""), (calls.read_text().splitlines() if calls.exists() else []), mi


def test_the_wrapper_takes_a_host_slot_and_gives_it_back(tmp_path):
    _, calls, _ = _wrapper(tmp_path, settings={"cx-oura": {"memory": True}})
    assert len(calls) == 1 and (tmp_path / "repo" / ".feeder-slots" / "slot-1.lock").exists()
    # the slot is free again after the run: a fresh shell can take every one
    r = subprocess.run(["bash", "-c", "exec 7>.feeder-slots/slot-1.lock; flock -n 7 && echo free"],
                       cwd=tmp_path / "repo", capture_output=True, text=True)
    assert r.stdout.strip() == "free"


def test_a_host_short_of_memory_defers_the_pass_and_gives_its_grant_back(tmp_path):
    log, calls, mi = _wrapper(tmp_path, settings={"cx-oura": {"memory": True}}, avail_kb=1_000_000)
    assert calls == [] and "host busy or no feeder slot (only 976 MB available" in log
    ledger = json.loads((mi / "ledger.json").read_text())["windows"]
    assert all(w["reserved"] == 0 and w["spent"] == 0 for w in ledger.values())    # nothing held, nothing spent


def test_the_wrapper_feeds_a_memory_on_connector_under_the_import_cap(tmp_path):
    log, calls, mi = _wrapper(tmp_path, settings={"cx-oura": {"memory": True}})
    assert len(calls) == 1 and "connectors-feeder --connector oura --max-episodes 20" in calls[0]   # $1 at $0.05
    progress = json.loads((mi / "progress.json").read_text())
    assert progress["cx-oura"]["done"] == 3                 # import_settle booked what the pass sent
    assert json.loads((mi / "status.json").read_text())["spent"] == {"usd": 0.15, "period": "day"}
    assert "oura rc=0: done: 3 episode(s) ingested" in log and "my-weather" not in "".join(calls)


def test_the_wrapper_obeys_the_switch_the_owner_just_turned_off(tmp_path):
    log, calls, _ = _wrapper(tmp_path, settings={"cx-oura": {"memory": False}})   # the registry file still says on
    assert calls == [] and "oura: skipping: cx-oura: feeding into memory is off" in log


def test_nothing_runs_when_no_connector_has_memory_on(tmp_path):
    log, calls, _ = _wrapper(tmp_path, registry=[])
    assert calls == [] and log == ""


def test_a_reached_cap_feeds_nothing(tmp_path):
    log, calls, _ = _wrapper(tmp_path, settings={"cx-oura": {"memory": True}}, spent=1.0)
    assert calls == [] and "stop: the memory-import cap is reached" in log


def test_the_subscription_pause_stops_the_wrapper(tmp_path):
    log, calls, _ = _wrapper(tmp_path, provider="claude-subscription", settings={"cx-oura": {"memory": True}}, paused=True)
    assert calls == [] and "stop: paused until the reset" in log


def test_a_subscription_gives_the_whole_pass(tmp_path):
    log, calls, _ = _wrapper(tmp_path, provider="claude-subscription", settings={"cx-oura": {"memory": True}})
    assert len(calls) == 1 and "--max-episodes 60" in calls[0]          # its own cap stops it, not the import's dollars
