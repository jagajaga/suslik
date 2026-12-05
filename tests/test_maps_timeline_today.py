# SPDX-License-Identifier: AGPL-3.0-only
"""How Maps Timeline works today, before it moves to the shared service standard: its job, the script's settings
and checks, where an import writes, the backup lists and the health keys. Temporary folders and invented values only:
no network, Docker, real account or real HOME. The script runs in a copy with stub helpers and never reaches Docker."""
import gzip
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup as b  # noqa: E402
import connectors_registry as cr  # noqa: E402
import healthcheck as hc  # noqa: E402
import instance_settings  # noqa: E402
import jobs  # noqa: E402
import maps_upload as MU  # noqa: E402
import sources  # noqa: E402

SCRIPT = ROOT / "maps-graph-incremental.sh"
SETTINGS = {"PROJECT_ROOT": "/opt/suslik", "VAULT_HOST_DIR": "/srv/bot/vault", "DATA_DIR": "/srv/bot/data"}
NOW = 1_800_000_000.0
LL = "48.8606111°, 2.337644°"            # invented: the 0.1° cell 48.9,2.3


def _export(day="2026-06-27", place="p1"):
    return {"semanticSegments": [
        {"startTime": f"{day}T10:00:00.000+02:00", "endTime": f"{day}T18:00:00.000+02:00",
         "startTimeTimezoneUtcOffsetMinutes": 120, "endTimeTimezoneUtcOffsetMinutes": 120,
         "visit": {"topCandidate": {"placeId": place, "placeLocation": {"latLng": LL}}}}]}


def _tree(folder):
    """{relative path: (bytes, mode, mtime)} of every file under `folder`."""
    out = {}
    for p in sorted(pathlib.Path(folder).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(folder))] = (p.read_bytes(), stat.S_IMODE(p.stat().st_mode), p.stat().st_mtime_ns)
    return out


def _upload(folder, name="Timeline.json", export=None, mtime=NOW - 3600):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text(json.dumps(export or _export()))
    os.utime(p, (mtime, mtime))
    return p


def _code():
    """The script's lines without comments: whole-line ones dropped, trailing ones cut."""
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    return [re.sub(r"\s+#\s.*$", "", line) for line in lines if not line.lstrip().startswith("#")]


def _no_network(*a, **k):
    pytest.fail("nothing here asks Nominatim")


# ── the job ──────────────────────────────────────────────────────────────────────────────
def test_the_job_keeps_its_name_schedule_and_runner():
    job = jobs.load()["maps-graph"]
    assert (job.module, job.run, job.cwd, job.every, job.cron, job.calendars) == \
        ("core", [["./maps-graph-incremental.sh"]], ".", 900, [], [])
    assert (job.timeout, job.jitter, job.catch_up, job.keep_going, job.on_failure) == (None, 0, False, False, "health")
    assert (job.runner, job.systemd) == ("host", "maps-graph")


def test_the_job_runs_on_the_host_whatever_modules_are_on():
    made = jobs.load()
    for modules in (set(), {"whatsapp", "suslik"}):
        assert "maps-graph" in jobs.active(made, modules, runner="host")
        assert "maps-graph" not in jobs.active(made, modules)            # never the scheduler container's
    assert not [n for n in made if n != "maps-graph" and "maps" in n]   # the only Maps job


def test_the_location_source_settings():
    mine = sources.static_spec()["location"]
    assert mine == {"unit": "trip", "memory": {"job": "maps-graph", "lock": ".maps-graph.lock", "namespaces": ("location",),
                               "state": ("maps-feeder-state.json",)}}
    assert "backup" not in mine


# ── the script's settings and checks ─────────────────────────────────────────────────────
def test_the_script_keeps_its_defaults_and_files():
    text = SCRIPT.read_text(encoding="utf-8")
    defaults = dict(re.findall(r'^[A-Z_]+="\$\{([A-Z_]+):-([^}]*)\}"$', text, re.M))
    assert defaults == {"MAPS_GRAPH_DAILY_MAX_COST": "5", "MAPS_GRAPH_STOP_AT": "11:00",
                        "MAPS_GRAPH_RESUME_AT": "13:05", "MAPS_GRAPH_LOCK_WAIT_H": "20",
                        "GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "deepseek-v4-flash",
                        "GRAPH_LLM_BASE_URL": "https://api.deepseek.com"}
    for line in ("LOG=maps-graph.log", "STATUS=data/maps-graph/status.json", "SPENT=data/maps-graph/spent.json",
                 "exec 7>./.maps-graph.lock", "flock -n 7 || exit 0", "if ! source_on memory location; then",
                 "for other in .gmail-incremental.lock .meetings-incremental.lock; do",
                 "timeout 5400 scripts/stack --profile feeder run --rm --no-deps \\",
                 "  maps-feeder --ingest ${cost_args[@]+\"${cost_args[@]}\"} >/tmp/maps-graph-pass.out 2>&1 </dev/null",
                 ". config/instance_settings.sh || exit 1", ". scripts/feeder-guard.sh || exit 1"):
        assert line in _code(), line


def test_the_scripts_checks_come_in_this_order():
    text = "\n".join(_code())
    steps = ["flock -n 7", "scan || exit 1", '[ "${pending:-0}" -gt 0 ] || exit 0', "source_on memory location",
             "feeder_wait_resources 600 && feeder_slot_acquire 600", ".gmail-incremental.lock",
             "feeder_dollar_capped", "scripts/stack --profile feeder run", "maps_upload.py ingested"]
    at = [text.index(s) for s in steps]
    assert at == sorted(at)


def _sandbox(tmp_path, scan_out, allowed="", allowed_rc=0):
    """A copy of the script beside stub helpers: maps_upload.py prints `scan_out`; source_on answers `allowed_rc`."""
    box = tmp_path / "box"
    (box / "config").mkdir(parents=True)
    (box / "scripts").mkdir()
    shutil.copy(SCRIPT, box / SCRIPT.name)
    (box / "config" / "instance_settings.sh").write_text("")
    (box / "scripts" / "feeder-guard.sh").write_text(
        f"source_on() {{ echo \"$*\" >> calls; SOURCE_OFF_WHY={allowed!r}; return {allowed_rc}; }}\n"
        "feeder_wait_resources() { echo wait >> calls; return 1; }\n"
        "feeder_slot_acquire() { echo slot >> calls; return 1; }\n")
    (box / "scripts" / "maps_upload.py").write_text(
        "import sys\nopen('calls', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"print({scan_out!r})\n")
    return box


def _run(box, tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "LANG": "C"}
    return subprocess.run(["bash", str(box / SCRIPT.name)], env=env, capture_output=True, text=True, timeout=60)


def test_with_nothing_new_the_script_scans_once_and_stays_quiet(tmp_path):
    box = _sandbox(tmp_path, "settling: 0\npending-ingest: 0")
    done = _run(box, tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (box / "calls").read_text() == "scan --status data/maps-graph/status.json\n"
    assert (box / "maps-graph.log").read_text() == ""             # created by the scan's filter, left empty
    assert sorted(str(p.relative_to(box)) for p in box.rglob("*")) == [
        ".maps-graph.lock", "calls", "config", "config/instance_settings.sh", "data", "data/maps-graph",
        SCRIPT.name, "maps-graph.log", "scripts", "scripts/feeder-guard.sh", "scripts/maps_upload.py"]


def test_a_paused_location_source_waits_and_logs_one_line(tmp_path):
    box = _sandbox(tmp_path, "merged x.json\nsettling: 0\npending-ingest: 2", allowed="paused in the apps",
                   allowed_rc=1)
    for _ in range(2):
        assert _run(box, tmp_path).returncode == 0
    assert (box / "calls").read_text().splitlines() == ["scan --status data/maps-graph/status.json",
                                                         "memory location"] * 2
    log = (box / "maps-graph.log").read_text().splitlines()
    assert [re.sub(r"^\[[^]]+\] ", "", line) for line in log] == [
        "merged x.json", "maps-graph: 2 upload(s) wait: paused in the apps", "merged x.json"]


def test_a_running_pass_holds_the_lock_and_a_second_run_does_nothing(tmp_path):
    box = _sandbox(tmp_path, "settling: 0\npending-ingest: 0")
    (box / ".maps-graph.lock").touch()
    with open(box / ".maps-graph.lock") as held:
        import fcntl
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _run(box, tmp_path).returncode == 0
    assert not (box / "calls").exists()


# ── where the import writes ──────────────────────────────────────────────────────────────
@pytest.fixture
def live(tmp_path, monkeypatch):
    """DATA_DIR and PROJECT_ROOT in temporary folders; no instance file, no extra upload folders."""
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(tmp_path / "no-instance.env"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path / "live"))
    for key in ("MAPS_UPLOAD_DIRS", "MAPS_GEOCODE_CACHE"):
        monkeypatch.delenv(key, raising=False)
    instance_settings.reload()
    monkeypatch.setattr(MU.urllib.request, "urlopen", _no_network)
    yield tmp_path
    instance_settings.reload()


def test_the_import_reads_and_writes_under_today_s_folders(live):
    assert MU.base_dir() == str(live / "data" / "maps-takeout")
    assert MU.upload_dirs() == [str(live / "live" / "openclaw" / "media" / "inbound"),
                                str(live / "data" / "maps-takeout" / "inbox")]
    assert MU.bot_geocode_cache() == str(live / "live" / "openclaw" / "workspace" / "maps_geocode_cache.json")
    assert (MU.UNPROCESSED_H, MU.SETTLE_S, MU.GEOCODE_BUDGET) == (6, 120, 300)
    assert [MU.is_candidate(n) for n in ("Timeline.json", "my-timeline.JSON", "Timeline.zip", "places.json")] == \
        [True, True, False, False]


def test_upload_folders_from_the_setting_replace_both(live, monkeypatch):
    monkeypatch.setenv("MAPS_UPLOAD_DIRS", "/srv/drop-a, /srv/drop-b")
    assert MU.upload_dirs() == ["/srv/drop-a", "/srv/drop-b"]


def test_a_scan_writes_these_files_and_leaves_the_upload_alone(live):
    base = live / "data" / "maps-takeout"
    up = _upload(live / "live" / "openclaw" / "media" / "inbound" / "telegram")
    before = _tree(up.parent)
    cache = live / "live" / "openclaw" / "workspace" / "maps_geocode_cache.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"3:48.9,2.3": {"address": {"country": "France"}}}))
    status = live / "live" / "data" / "maps-graph" / "status.json"
    lines = []
    assert MU.scan(MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status), now=NOW, log=lines.append,
                   geocode=_no_network) == (1, 0)
    assert _tree(up.parent) == before
    sha = MU.sha256(str(up))
    assert sorted(_tree(base)) == ["countries.json", f"device-exports/2026-06-27_2026-06-27-{sha[:8]}.json.gz",
                                   "merged-timeline.json", "uploads.json"]
    assert json.loads((base / "countries.json").read_text()) == {"48.9,2.3": "France"}
    with gzip.open(base / "device-exports" / f"2026-06-27_2026-06-27-{sha[:8]}.json.gz") as f:
        assert f.read() == up.read_bytes()
    led = json.loads((base / "uploads.json").read_text())
    assert led["files"] == {str(up): {"size": up.stat().st_size, "mtime": NOW - 3600, "sha": sha}}
    assert led["uploads"][sha]["state"] == "merged"
    assert json.loads(status.read_text())["pending"] == [{"name": "Timeline.json", "at": "2027-01-15T07:00:00Z"}]
    assert [line.split(" ")[0] for line in lines] == ["merged", "wrote", "countries:"]


def test_a_second_scan_rewrites_only_the_ledger_and_status(live):
    base, status = live / "data" / "maps-takeout", live / "status.json"
    _upload(base / "inbox")
    args = (MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status))
    MU.scan(*args, now=NOW, log=lambda s: None, geocode=None)
    first = _tree(base)
    assert MU.scan(*args, now=NOW + 60, log=lambda s: None, geocode=None) == (1, 0)
    after = _tree(base)
    assert sorted(after) == sorted(first)                                  # no .bak, no new archive
    # only the ledger and the countries file may be rewritten; whether their bytes change depends on the clock
    assert {k for k in after if after[k] != first[k]} <= {"uploads.json", "countries.json"}
    assert json.loads((base / "countries.json").read_text()) == {"_missing": ["48.9,2.3"]}


def test_a_new_export_keeps_a_copy_of_the_old_merged_file(live):
    base, status = live / "data" / "maps-takeout", live / "status.json"
    args = (MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status))
    _upload(base / "inbox")
    MU.scan(*args, now=NOW, log=lambda s: None, geocode=None)
    old = (base / "merged-timeline.json").read_bytes()
    _upload(base / "inbox", "Timeline-2.json", _export("2026-07-01", "p2"), mtime=NOW)
    assert MU.scan(*args, now=NOW + 3600, log=lambda s: None, geocode=None) == (2, 0)
    baks = sorted(p.name for p in base.iterdir() if ".bak-" in p.name)
    assert len(baks) == 1 and (base / baks[0]).read_bytes() == old
    assert len(list((base / "device-exports").iterdir())) == 2
    assert json.loads((base / "countries.json").read_text()) == {"_missing": ["48.9,2.3"]}


def test_a_dry_run_and_a_settling_file_write_nothing(live):
    base, status = live / "data" / "maps-takeout", live / "status.json"
    _upload(base / "inbox", mtime=NOW - 10)                                 # still being written
    assert MU.scan(MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status), now=NOW,
                   log=lambda s: None, geocode=None) == (0, 1)
    assert sorted(_tree(base)) == ["inbox/Timeline.json", "uploads.json"] and status.exists()
    (base / "uploads.json").unlink()
    status.unlink()
    before = _tree(live)
    assert MU.scan(MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status), now=NOW + 600,
                   dry=True, log=lambda s: None, geocode=None) == (1, 0)
    assert _tree(live) == before


def test_a_file_that_is_not_an_export_is_rejected_and_not_merged(live):
    base = live / "data" / "maps-takeout"
    _upload(base / "inbox", "timeline-notes.json", {"note": "invented"})
    lines = []
    assert MU.scan(MU.upload_dirs(), str(base), str(base / "uploads.json"), "", now=NOW, log=lines.append,
                   geocode=None) == (0, 0)
    assert sorted(_tree(base)) == ["inbox/timeline-notes.json", "uploads.json"]
    assert [r["state"] for r in json.loads((base / "uploads.json").read_text())["uploads"].values()] == ["rejected"]
    assert lines[0].startswith("REJECTED ")


def test_marking_ingested_changes_only_the_ledger_and_status(live):
    base, status = live / "data" / "maps-takeout", live / "status.json"
    _upload(base / "inbox")
    MU.scan(MU.upload_dirs(), str(base), str(base / "uploads.json"), str(status), now=NOW, log=lambda s: None,
            geocode=None)
    before = _tree(base)
    assert MU.mark_ingested(str(base / "uploads.json"), str(status), str(base / "merged-timeline.json"),
                            now=NOW + 60) == 1
    after = _tree(base)
    assert {k for k in after if after.get(k) != before.get(k)} == {"uploads.json"}
    assert json.loads(status.read_text())["pending"] == []
    assert json.loads(status.read_text())["lastIngest"] == "2027-01-15T08:01:00Z"


def test_the_command_line_reads_and_writes_these_files(live, capsys, monkeypatch):
    base = live / "data" / "maps-takeout"
    status = live / "s.json"
    assert MU.main(["scan", "--status", str(status)]) == 0
    assert capsys.readouterr().out == "settling: 0\npending-ingest: 0\n"
    assert sorted(_tree(base)) == ["uploads.json"] and status.exists()
    assert MU.main(["ingested", "--status", str(status)]) == 0
    assert capsys.readouterr().out == "marked 0 upload(s) as in the graph\n"
    seen = []
    monkeypatch.setattr(MU, "scan", lambda *a, **k: seen.append((a, k)) or (0, 0))
    assert MU.main(["scan", "--dry-run"]) == 0
    assert seen == [((MU.upload_dirs(), str(base), str(base / "uploads.json"),
                      os.path.join(MU.ROOT, "data", "maps-graph", "status.json")), {"dry": True})]


# ── the backup ───────────────────────────────────────────────────────────────────────────
def _lists(layout, tmp_path):
    values = {**instance_settings.parse((ROOT / "tests/fixtures/instance.env").read_text(encoding="utf-8")),
              **SETTINGS, "STACK_LAYOUT": layout, "HOME": "/home/example"}
    return b.lists(values, "/home/example", cr.catalogue(cr.Roots(custom_root=None)), str(tmp_path))


def _covered(path, trees):
    return any(path == t or path.startswith(t.rstrip("/") + "/") for t in trees)


MAPS_PATHS = ["/srv/bot/data/maps-takeout/merged-timeline.json", "/srv/bot/data/maps-takeout/uploads.json",
              "/srv/bot/data/maps-takeout/countries.json", "/srv/bot/data/maps-takeout/device-exports/a.json.gz",
              "/srv/bot/data/maps-takeout/inbox/Timeline.json", "/opt/suslik/data/maps-graph/status.json",
              "/opt/suslik/data/maps-graph/spent.json", "/opt/suslik/maps-graph.log",
              "/opt/suslik/openclaw/media/inbound/telegram/Timeline.json"]


@pytest.mark.parametrize("layout", ["hardened", "legacy"])
def test_the_maps_files_are_backed_up_by_their_parent_folders(layout, tmp_path):
    """Checks path lists only. Excludes aren't applied as patterns, and no backup runs."""
    lists = _lists(layout, tmp_path)
    assert lists["problems"] == []
    for path in MAPS_PATHS:
        assert _covered(path, lists["sources"]), path
        assert not _covered(path, lists["excludes"]), path
    assert not [s for s in lists["sources"] + lists["excludes"] if "maps" in s.lower()]   # nothing names Maps


@pytest.mark.parametrize("layout", ["hardened", "legacy"])
def test_the_backup_does_not_wait_for_the_maps_job(layout, tmp_path):
    lists = _lists(layout, tmp_path)
    assert "maps-graph" not in lists["writer_jobs"]
    assert not [u for u in lists["writer_units"] if u.startswith("maps")]


# ── health ───────────────────────────────────────────────────────────────────────────────
def test_the_health_keys():
    up = {"path": "/x/Timeline.json", "size": 1, "mtime": NOW - 7 * 3600}
    empty = {"files": {}, "uploads": {}}
    failed = ["[2026-11-20 08:00:00] maps-graph START (1 upload(s) to feed)",
              "[2026-11-20 08:30:00] maps-graph pass FAILED (rc=124); resumes on the next run"]
    got = hc.maps_graph_problems([up], empty, failed, NOW)
    assert [p.key for p in got] == ["maps-graph:unprocessed", "maps-graph:failed"]
    assert got[0].msg == "Google Maps timeline upload not in the graph 7h after it arrived: Timeline.json " \
                         "(maps-graph.log)"
    fresh = dict(up, mtime=NOW - 5 * 3600)
    assert hc.maps_graph_problems([fresh], empty, [], NOW) == []
    assert hc.maps_graph_problems([], empty, [], NOW + 365 * 86400) == []          # no age limit


def test_the_health_check_reads_today_s_places():
    text = (ROOT / "scripts" / "healthcheck.py").read_text(encoding="utf-8")
    assert "out += maps_graph_problems(maps_upload.find_uploads(maps_upload.upload_dirs()),\n" \
           "                               maps_upload.load_ledger(os.path.join(maps_upload.base_dir(), " \
           "\"uploads.json\")),\n" \
           "                               read_lines(f\"{LIVE}/maps-graph.log\"), now)" in text
