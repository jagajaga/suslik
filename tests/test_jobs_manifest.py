# SPDX-License-Identifier: AGPL-3.0-only
"""The jobs manifest (config/jobs.toml): its parsers, the scheduler's timing decisions, and
the guarantee that the systemd units of a hand-installed host say the same as the manifest."""
import datetime as dt
import importlib.util
import os
import shlex
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import jobs  # noqa: E402


def _scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYBOT_ROOT", ROOT)
    spec = importlib.util.spec_from_file_location(
        "scheduler_under_test", os.path.join(ROOT, "stack", "scheduler", "scheduler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.makedirs(mod.LOG_DIR, exist_ok=True)
    return mod


def _job(**kw):
    raw = {"module": "core", "run": ["true"], "cron": ["0 12 * * *"], **kw}
    if "every" in kw:
        raw.pop("cron")
    return jobs._job("t", raw)


# ----------------------------------------------------------------------------- parsers

def test_parse_span():
    assert jobs.parse_span("30s") == 30
    assert jobs.parse_span("10m") == jobs.parse_span("10min") == 600
    assert jobs.parse_span("8h") == 28800
    assert jobs.parse_span("14400") == 14400
    assert jobs.parse_span("2h 30m") == 9000
    assert jobs.parse_span("infinity") is None and jobs.parse_span(None) is None
    with pytest.raises(jobs.ManifestError):
        jobs.parse_span("5 parsecs")


def test_cron_fields():
    c = jobs.parse_cron("7,37 * * * *")
    assert c.minutes == {7, 37} and c.hours == set(range(24)) and c.dow == set(range(7))
    assert jobs.parse_cron("20 */3 * * *").hours == {0, 3, 6, 9, 12, 15, 18, 21}
    assert jobs.parse_cron("0 9-17/4 * * 1-5").hours == {9, 13, 17}
    assert jobs.parse_cron("0 0 * * 7").dow == {0}          # 7 is Sunday too
    assert jobs.parse_cron("5/20 * * * *").minutes == {5, 25, 45}
    for bad in ("61 * * * *", "0 12 1 * *", "0 12 * 6 *", "0 12 * *", "a * * * *", "*/0 * * * *"):
        with pytest.raises(jobs.ManifestError):
            jobs.parse_cron(bad)


def test_cron_matches_wall_clock():
    monday_915 = dt.datetime(2026, 10, 12, 9, 15)
    c = jobs.parse_cron("15 9 * * 1")
    assert c.matches(monday_915)
    assert not c.matches(monday_915 + dt.timedelta(days=1))
    assert not c.matches(monday_915 + dt.timedelta(minutes=1))


@pytest.mark.parametrize("oncal,cron", [
    ("hourly", "0 * * * *"),
    ("*:0/15", "*/15 * * * *"),
    ("*-*-* 04:30", "30 4 * * *"),
    ("*-*-* *:07,37:00", "7,37 * * * *"),
    ("Mon *-*-* 09:15", "15 9 * * 1"),
    ("*-*-* 11,15,19:00", "0 11,15,19 * * *"),
    ("*-*-* 00/3:20:00", "20 */3 * * *"),
    ("Mon..Fri 08:00", "0 8 * * 1-5"),
    ("Sat,Sun 10:00", "0 10 * * 6,0"),
])
def test_oncalendar_equals_cron(oncal, cron):
    assert jobs.parse_oncalendar(oncal) == jobs.parse_cron(cron)


def test_oncalendar_rejects_what_it_cannot_compare():
    for bad in ("*-*-01 04:30", "*-*-* 04:30:15", "weekly-ish", "2026-01-01 00:00"):
        with pytest.raises(jobs.ManifestError):
            jobs.parse_oncalendar(bad)


# ----------------------------------------------------------------------------- manifest

def test_manifest_loads_and_is_consistent():
    all_jobs = jobs.load()
    assert len(all_jobs) >= 20
    for j in all_jobs.values():
        assert j.run and all(argv for argv in j.run)
        assert os.path.isdir(os.path.join(ROOT, j.cwd)), j.name
        for argv in j.run:                                   # every script the job starts exists
            for a in argv[:2]:
                if "/" in a or a.endswith((".py", ".sh")):
                    assert os.path.exists(os.path.join(ROOT, j.cwd, a)), f"{j.name}: {a}"


def test_every_command_starts_with_something_that_runs():
    """Each element of a job's `run` is one command line (jobs.load shlex-splits each on its own): its first word
    must be a program the scheduler finds on PATH or a file in the checkout it may execute. A list like
    ["python3", "scripts/x.py", "tick"] is three commands, the second a script without its interpreter."""
    import shutil
    for j in jobs.load().values():
        for argv in j.run:
            prog = argv[0]
            if "/" in prog:
                path = os.path.join(ROOT, j.cwd, prog)
                assert os.path.isfile(path) and os.access(path, os.X_OK), f"{j.name}: {shlex.join(argv)} is not executable"
            else:
                assert shutil.which(prog), f"{j.name}: {shlex.join(argv)}: no program {prog!r} on PATH"
                if prog.startswith("python") or prog in ("bash", "sh"):
                    assert len(argv) > 1, f"{j.name}: {prog!r} alone is not a command (one string per command)"


def test_manifest_rejects_bad_entries():
    for raw in ({"module": "core", "run": ["x"]},                                  # no schedule
                {"module": "core", "run": ["x"], "cron": ["0 0 * * *"], "every": "1h"},
                {"module": "core", "cron": ["0 0 * * *"]},                         # no run
                {"module": "core", "run": ["x"], "every": "1h", "colour": "red"},
                {"module": "core", "run": ["x"], "every": "1h", "runner": "moon"},
                {"module": "core", "run": ["x"], "every": "0"}):
        with pytest.raises(jobs.ManifestError):
            jobs._job("bad", raw)


def test_active_filters_by_module_and_runner():
    all_jobs = jobs.load()
    core = jobs.active(all_jobs, set())
    assert "health-monitor" in core and "gmail-incremental" not in core
    assert "gmail-incremental" in jobs.active(all_jobs, {"gmail"})
    # the backup is the scheduler's too: its tools run as the stack's own containers
    assert {"bot-backup", "backup-recover"} <= set(jobs.active(all_jobs, {"backup"}))
    assert not [n for n, j in jobs.active(all_jobs, {"backup"}, runner="host").items() if j.module == "backup"]
    # the core jobs on the host: Maps uploads -> graph reads the bot inbound media and starts a container;
    # bootstrap-budget reads OpenClaw's state and asks both gateways through docker; anthropic-failover restarts the bot
    assert list(jobs.active(all_jobs, set(), runner="host")) == ["bootstrap-budget", "anthropic-failover", "maps-graph"]
    host = {**all_jobs, "x": jobs._job("x", {"module": "core", "run": ["x"], "every": "1h", "runner": "host"})}
    assert "x" not in jobs.active(host, set()) and "x" in jobs.active(host, set(), runner="host")


def test_interval_is_the_widest_gap():
    assert _job(cron=["0 7 * * *", "30 16 * * *"]).interval() == int(14.5 * 3600)
    assert _job(cron=["15 9 * * 1"]).interval() == 7 * 86400
    assert _job(every="10m").interval() == 600


# ----------------------------------------------------------------------------- units vs manifest

NO_UNITS = "this tree has no systemd units: the public tree runs every job from the scheduler"


def test_repo_units_match_the_manifest():
    if not os.path.isdir(jobs.UNIT_DIR):
        pytest.skip(NO_UNITS)
    assert jobs.check_repo_units(jobs.load()) == []


def _units(tmp_path, timer, service):
    (tmp_path / "x.timer").write_text(timer)
    (tmp_path / "x.service").write_text(service)
    return str(tmp_path)


SERVICE = ("[Service]\nWorkingDirectory=%h/suslik\n"
           "ExecStart=/usr/bin/python3 %h/suslik/scripts/x.py --flag\nTimeoutStartSec=10min\n")
TIMER = "[Timer]\nOnCalendar=*-*-* 04:30\nPersistent=true\nRandomizedDelaySec=300\n"
GOOD = {"module": "core", "cron": ["30 4 * * *"], "run": ["python3 scripts/x.py --flag"],
        "timeout": "10m", "jitter": "5m", "catch_up": True, "systemd": "x"}


def test_unit_comparison_accepts_an_equal_pair(tmp_path):
    assert jobs.unit_mismatches(jobs._job("x", GOOD), _units(tmp_path, TIMER, SERVICE)) == []


@pytest.mark.parametrize("change,needle", [
    ({"cron": ["31 4 * * *"]}, "fire at different times"),
    ({"cron": ["30 4 * * 1"]}, "fire at different times"),
    ({"jitter": "1m"}, "jitter"),
    ({"catch_up": False}, "catch_up"),
    ({"run": ["python3 scripts/x.py"]}, "ExecStart"),
    ({"run": ["python3 scripts/y.py --flag"]}, "ExecStart"),
    ({"timeout": "11m"}, "timeout"),
    ({"cwd": "scripts", "run": ["python3 x.py --flag"]}, "cwd"),
    ({"on_failure": "notify"}, "on_failure"),
    ({"keep_going": True}, "keep_going"),
])
def test_unit_comparison_reports_each_kind_of_drift(tmp_path, change, needle):
    found = jobs.unit_mismatches(jobs._job("x", {**GOOD, **change}), _units(tmp_path, TIMER, SERVICE))
    assert any(needle in m for m in found), found


def test_interval_unit_comparison(tmp_path):
    timer = "[Timer]\nOnBootSec=3min\nOnUnitActiveSec=10min\n"
    service = "[Service]\nExecStart=-%h/suslik/scripts/a.sh\nExecStart=-%h/suslik/scripts/b.sh\n"
    raw = {"module": "core", "every": "10m", "run": ["scripts/a.sh", "scripts/b.sh"],
           "keep_going": True, "systemd": "x"}
    d = _units(tmp_path, timer, service)
    assert jobs.unit_mismatches(jobs._job("x", raw), d) == []
    assert jobs.unit_mismatches(jobs._job("x", {**raw, "every": "5m"}), d)
    assert jobs.unit_mismatches(jobs._job("x", {**raw, "run": ["scripts/b.sh", "scripts/a.sh"]}), d)


def test_unlisted_timer_is_reported(tmp_path):
    d = _units(tmp_path, TIMER, SERVICE)
    assert jobs.check_repo_units({}, d, retired_units=[]) == [
        "x.timer: no job in config/jobs.toml (add it, or list it under [retired])"]
    assert jobs.check_repo_units({}, d, retired_units=["x"]) == []


def test_installed_units_comparison(tmp_path):
    repo, user = tmp_path / "repo", tmp_path / "user"
    repo.mkdir()
    (user / "timers.target.wants").mkdir(parents=True)
    d = _units(repo, TIMER, SERVICE)
    job = {"x": jobs._job("x", GOOD)}
    assert jobs.check_installed_units(job, str(user), d, []) == [
        "x.timer is in the manifest but not enabled on this host"]
    (user / "timers.target.wants" / "x.timer").write_text("")
    (user / "x.timer").write_text(TIMER)
    (user / "x.service").write_text(SERVICE + "Nice=5\n")
    assert jobs.check_installed_units(job, str(user), d, []) == [
        "x.service: the installed unit differs from deploy/systemd/"]
    (user / "x.service").write_text(SERVICE)
    assert jobs.check_installed_units(job, str(user), d, []) == []
    assert jobs.check_installed_units({}, str(user), d, ["x"]) == [
        "x.timer is retired in the manifest but enabled on this host"]


def test_installed_units_on_this_host_match_the_manifest():
    """Only on a host whose timers are this repo's units (the first installation)."""
    if not os.path.isdir(jobs.UNIT_DIR):
        pytest.skip(NO_UNITS)
    user_dir = os.path.expanduser("~/.config/systemd/user")
    probe = os.path.join(user_dir, "health-monitor.timer")
    if not os.path.islink(probe) or "/deploy/systemd/" not in os.path.realpath(probe):
        pytest.skip("this host does not run the jobs from systemd units")
    assert jobs.check_installed_units(jobs.load(), user_dir) == []


# ----------------------------------------------------------------------------- scheduler

def test_is_due_calendar_and_interval(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    noon = dt.datetime(2026, 10, 13, 12, 0)
    assert s.is_due(_job(), noon, None, 0)
    assert not s.is_due(_job(), noon + dt.timedelta(minutes=1), None, 0)
    every = _job(every="10m")
    assert s.is_due(every, noon, None, 1000)                 # never ran
    assert not s.is_due(every, noon, 1000, 1000 + 540)       # the ninth tick
    assert s.is_due(every, noon, 1000, 1000 + 599.9)         # the tenth, a hair early
    assert s.is_due(every, noon, 1000, 1000 + 600)


def test_missed_while_down(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    job = _job(catch_up=True)
    now = dt.datetime(2026, 10, 13, 15, 0)
    noon = dt.datetime(2026, 10, 13, 12, 0).timestamp()
    assert not s.missed_while_down(job, now, None)           # never ran: nothing was missed
    assert s.missed_while_down(job, now, noon - 60)          # last start was before today's slot
    assert not s.missed_while_down(job, now, noon + 1)
    assert not s.missed_while_down(_job(), now, None)        # catch_up off
    assert not s.missed_while_down(_job(every="1h", catch_up=True), now, None)


def test_run_job_records_success_and_failure(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(s, "notify", sent.append)
    assert s.run_job(_job(run=["true"])) == "success"
    assert s.read_state("t")["result"] == "success" and s.read_state("t")["running"] is False
    assert s.run_job(_job(run=["false", "true"])) == "failed"
    assert s.read_state("t")["status"] == 1 and sent == []   # reported by the health monitor
    assert s.run_job(_job(run=["false", "true"], keep_going=True)) == "success"
    assert s.run_job(_job(run=["false"], on_failure="notify")) == "failed"
    assert len(sent) == 1 and "job t failed" in sent[0]
    assert s.run_job(_job(run=["/no/such/binary"])) == "failed"
    log = open(os.path.join(s.LOG_DIR, "t.log")).read()
    assert "START t" in log and "result=failed status=127" in log


def test_run_job_keeps_what_the_run_said_about_itself(tmp_path, monkeypatch):
    """A run's `RESULT <n> <unit>`, `partial: <why>` and `skipped: <why>` lines (the last of each kind) are kept in its
    state for the apps' lastRun; a run that failed keeps none of them, and neither does the next run that said nothing."""
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(s, "notify", lambda m: None)
    lines = "echo 'RESULT 2 chat'; echo 'RESULT 5 chat'; echo 'partial: 1 of 3 accounts could not be read.'"
    assert s.run_job(_job(run=[f"bash -c \"{lines}\""])) == "success"
    assert s.read_state("t")["said"] == {"result": {"count": 5, "unit": "chat"},
                                         "partial": "1 of 3 accounts could not be read.", "skipped": None}
    assert s.run_job(_job(run=["bash -c 'echo \"skipped: The backup is paused: resume it first.\"'"])) == "success"
    assert s.read_state("t")["said"] == {"result": None, "partial": None, "skipped": "The backup is paused: resume it first."}
    assert s.run_job(_job(run=["bash -c 'echo RESULT 4 chat; exit 1'"])) == "failed"
    assert s.read_state("t")["said"] == {"result": None, "partial": None, "skipped": None}
    assert s.run_job(_job(run=["true"])) == "success" and s.read_state("t")["said"]["result"] is None
    assert s.said(b"RESULT 1 chat\nnot RESULT 9 chat\nskipped:\nRESULT x chat\n") == {
        "result": {"count": 1, "unit": "chat"}, "partial": None, "skipped": None}


def test_a_run_docker_dropped_under_it_is_interrupted_and_starts_again_soon(tmp_path, monkeypatch):
    """2026-12-02: an update restarted docker-proxy at 12:21 under telegram-backup (exit 125, "error waiting for
    container: unexpected EOF"). That is an interruption to retry in minutes, not a failure to wait a day for."""
    s = _scheduler(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(s, "notify", sent.append)
    cut = _job(run=["bash -c 'echo \"level=error msg=\\\"error waiting for container: unexpected EOF\\\"\"; exit 125'"],
               on_failure="notify")
    t0 = time.time()
    assert s.run_job(cut) == "interrupted"
    st = s.read_state("t")
    assert st["result"] == "interrupted" and st["retries"] == 1 and t0 + s.RETRY_AFTER_S <= st["retry_at"] <= time.time() + s.RETRY_AFTER_S
    assert sent == []                                         # it is retried, nobody is told yet
    assert s.run_job(cut, retry=True) == "interrupted" and s.read_state("t")["retries"] == 2
    assert s.run_job(cut, retry=True) == "interrupted"          # the third in a row: no more retries, and he is told
    assert s.read_state("t")["retry_at"] is None and len(sent) == 1
    assert s.run_job(_job(run=["true"])) == "success"
    assert s.read_state("t")["retries"] == 0 and s.read_state("t")["retry_at"] is None
    # an ordinary failure is a failure
    assert s.run_job(_job(run=["bash -c 'echo nope; exit 1'"])) == "failed" and s.read_state("t")["retry_at"] is None


def test_a_run_a_restart_cut_off_is_interrupted_with_its_end_time_not_left_failed(tmp_path, monkeypatch):
    """2026-12-02: bot-backup, cut off at 04:52 after its backup was done, read "failed 12-01" (the previous end)."""
    s = _scheduler(tmp_path, monkeypatch)
    s.write_state("t", running=True, last_start=time.time() - 600, last_end=time.time() - 86400, result="success")
    job = _job()
    monkeypatch.setattr(s, "current_jobs", lambda: {"t": job})
    started = []
    monkeypatch.setattr(s, "start", lambda j, retry=False: started.append((j.name, retry)))
    import threading
    stop = threading.Event()

    class Stop(Exception):
        pass

    def tick(timeout=None):
        raise Stop
    monkeypatch.setattr(s.threading, "Event", lambda: type("E", (), {"is_set": lambda self: False, "set": stop.set,
                                                                     "wait": lambda self, t=None: tick()})())
    monkeypatch.setattr(s.signal, "signal", lambda *a: None)
    with pytest.raises(Stop):
        s.loop()
    st = s.read_state("t")
    assert st["result"] == "interrupted" and not st["running"] and time.time() - st["last_end"] < 60
    assert st["retry_at"] and st["retry_at"] - time.time() <= s.RESTART_RETRY_S
    s.write_state("t", retry_at=time.time() - 1)                # its retry is due: the next tick starts it
    with pytest.raises(Stop):
        s.loop()
    assert ("t", True) in started and s.read_state("t")["retry_at"] is None


def test_run_job_times_out_and_kills_the_whole_group(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    marker = tmp_path / "survived"
    job = _job(run=[f"bash -c '(sleep 3; touch {marker}) & sleep 30'"], timeout="1s")
    t0 = time.time()
    assert s.run_job(job) == "timeout"
    assert time.time() - t0 < 15
    time.sleep(3.5)
    assert not marker.exists()                                # the grandchild died with it


def test_run_job_refuses_a_second_instance(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    import fcntl
    held = open(os.path.join(s.STATE_DIR, "t.lock"), "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    assert s.run_job(_job(run=["true"])) == "busy"
    fcntl.flock(held, fcntl.LOCK_UN)
    assert s.run_job(_job(run=["true"])) == "success"


def _until(cond, what, timeout=20.0):
    """Waits for cond() instead of sleeping a guess: a loaded CI box can take longer than any short sleep."""
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.01)


def test_two_runs_of_one_job_do_not_overlap(tmp_path, monkeypatch):
    import threading
    s = _scheduler(tmp_path, monkeypatch)
    go = tmp_path / "go"
    # runs until the test lets it end (or fails after 20 s, so an overlapping second run cannot hang the test)
    slow = _job(run=[f"bash -c 'for i in $(seq 400); do [ -e {go} ] && exit 0; sleep 0.05; done; exit 1'"])
    results = []
    first = threading.Thread(target=lambda: results.append(s.run_job(slow)))
    first.start()
    _until(lambda: s.read_state("t").get("running"), "the first run to start")
    assert s.run_job(slow) == "busy"
    go.touch()
    first.join()
    assert results == ["success"]


def test_a_module_switched_on_is_seen_without_a_restart(tmp_path, monkeypatch):
    """./install module add rewrites MODULES while the scheduler runs; its jobs must start."""
    env = tmp_path / "instance.env"
    env.write_text("MODULES=auth\n")
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(env))
    monkeypatch.delenv("MODULES", raising=False)
    s = _scheduler(tmp_path, monkeypatch)
    s.settings.reload()
    before = set(s.current_jobs())
    assert "health-monitor" in before and "people-notes" not in before
    env.write_text("MODULES=auth,people\n")
    after = set(s.current_jobs())
    assert after - before == {"people-digest", "people-notes"}
    s.settings.reload()


def test_a_start_waiting_out_its_delay_does_not_block_a_run_by_hand(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    marker = tmp_path / "ran"
    job = _job(run=[f"bash -c 'echo x >> {marker}'"], jitter="10m")
    delays = iter([1.0, 1.7])
    monkeypatch.setattr(s.random, "uniform", lambda a, b: next(delays))
    # The random delay is waited out on a gate the test opens, not on the clock: with real sleeps a loaded CI box
    # could pass the 1 s delay before the run by hand, or not reach its end in the time the test gave it.
    gate, waited = __import__("threading").Event(), []

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def sleep(self, secs):
            if secs in (1.0, 1.7):
                waited.append(secs)
                assert gate.wait(20), "the gate never opened"
            else:
                time.sleep(secs)
    monkeypatch.setattr(s, "time", Clock())
    s.start(job)
    s.start(job)                                              # a second tick while it waits: one start only
    assert not marker.exists() and s.run_job(job) == "success"      # --once is not "busy"
    assert marker.read_text() == "x\n"
    gate.set()
    _until(lambda: not s._pending, "the delayed start to finish")
    assert marker.read_text() == "x\nx\n" and waited == [1.0]       # the delayed start ran once, not twice
