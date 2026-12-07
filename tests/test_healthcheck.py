# SPDX-License-Identifier: AGPL-3.0-only
"""Alert logic of scripts/healthcheck.py: dedupe, confirmation, reminders, recovery, quiet hours,
and the pure parsers behind the checks. No I/O: decide()/compose()/… are pure."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import healthcheck as hc  # noqa: E402

P = hc.Problem
T0 = 1_800_000_000.0


def run(state, problems, now, quiet=False):
    return hc.decide(state, problems, now, quiet)


def test_new_problem_needs_two_runs_before_alerting():
    a, r, rec, st = run({}, [P("x", "x broke")], T0)
    assert (a, r, rec) == ([], [], [])
    a, r, rec, st = run(st, [P("x", "x broke")], T0 + 1800)
    assert [p.key for p in a] == ["x"]
    assert st["problems"]["x"]["alerted"] == T0 + 1800


def test_critical_alerts_immediately():
    a, *_ = run({}, [P("d", "disk", "critical")], T0)
    assert [p.key for p in a] == ["d"]


def test_no_repeat_within_a_day_then_daily_reminder():
    st = {}
    for i in range(2):
        a, r, rec, st = run(st, [P("x", "m")], T0 + i * 1800)
    a, r, rec, st = run(st, [P("x", "m")], T0 + 1800 + hc.REMIND_S - 1)
    assert a == [] and r == []
    a, r, rec, st = run(st, [P("x", "m")], T0 + 1800 + hc.REMIND_S)
    assert a == [] and [p.key for p in r] == ["x"]


def test_recovered_once_and_only_if_alerted():
    st = {}
    for i in range(2):
        _, _, _, st = run(st, [P("x", "m")], T0 + i)
    _, _, rec, st = run(st, [], T0 + 10)
    assert rec == [("x", "m")]
    _, _, rec, st = run(st, [], T0 + 20)
    assert rec == []
    # seen once, never alerted -> silent disappearance
    _, _, _, st = run({}, [P("y", "m")], T0)
    _, _, rec, _ = run(st, [], T0 + 1)
    assert rec == []


def test_quiet_hours_hold_noncritical_but_not_critical():
    st = {}
    for i in range(3):
        a, r, rec, st = run(st, [P("x", "m"), P("c", "crit", "critical")], T0 + i, quiet=True)
        assert [p.key for p in a] == (["c"] if i == 0 else [])
    a, *_ = run(st, [P("x", "m"), P("c", "crit", "critical")], T0 + 10, quiet=False)
    assert [p.key for p in a] == ["x"]          # deferred alert goes out after quiet hours


def test_recovery_note_is_held_through_quiet_hours():
    st = {}
    for i in range(2):
        _, _, _, st = run(st, [P("x", "m")], T0 + i)
    _, _, rec, st = run(st, [], T0 + 5, quiet=True)
    assert rec == []
    _, _, rec, st = run(st, [], T0 + 6, quiet=False)
    assert rec == [("x", "m")]


def test_silenced_and_non_alerting_problems_never_alert():
    st = {"silenced": {"x": T0 + 999}}
    for i in range(3):
        a, _, _, st = run(st, [P("x", "m", "critical"), P("g", "tok", alert=False)], T0 + i)
        assert a == []
    # expired silence is dropped and the problem alerts again
    a, _, _, st = run(st, [P("x", "m", "critical")], T0 + 1000)
    assert [p.key for p in a] == ["x"] and "x" not in st["silenced"]


def test_quiet_window_is_the_owners_time():
    owner = hc.TZ   # OWNER_TZ of tests/fixtures/instance.env: America/New_York
    assert hc.is_quiet(dt.datetime(2026, 7, 1, 22, 0, tzinfo=owner))
    assert hc.is_quiet(dt.datetime(2026, 7, 1, 8, 59, tzinfo=owner))
    assert not hc.is_quiet(dt.datetime(2026, 7, 1, 9, 0, tzinfo=owner))
    assert not hc.is_quiet(dt.datetime(2026, 7, 1, 21, 59, tzinfo=owner))
    # 13:30 UTC in summer = 09:30 in New York -> not quiet; 12:30 UTC = 08:30 there -> quiet
    assert not hc.is_quiet(dt.datetime(2026, 7, 1, 13, 30, tzinfo=dt.timezone.utc))
    assert hc.is_quiet(dt.datetime(2026, 7, 1, 12, 30, tzinfo=dt.timezone.utc))


def test_compose_and_truncate():
    assert hc.compose([], [], []) is None
    msg = hc.compose([P("a", "A", "critical")], [P("b", "B")], [("c", "C")])
    assert "‼️ A" in msg and "Still broken" in msg and "Recovered" in msg and "• C" in msg
    assert len(hc.truncate("x" * 10000)) <= 3900


def test_timer_problems_failed_and_stale():
    now = T0
    timers = [
        {"unit": "a.timer", "activates": "a.service", "last": int((now - 3600) * 1e6),
         "next": int((now + 3600) * 1e6)},
        {"unit": "people-notes.timer", "activates": "pn.service",
         "last": int((now - 2 * 3600) * 1e6), "next": int((now + 600) * 1e6)},
        {"unit": "b.timer", "activates": "b.service", "last": int((now - 27 * 3600) * 1e6),
         "next": int((now - 2 * 3600) * 1e6)},
        {"unit": "c.timer", "activates": "c.service", "last": int((now - 27 * 3600) * 1e6),
         "next": int((now - 1800) * 1e6)},
        {"unit": "w.timer", "activates": "w.service", "last": int((now - 8 * 86400) * 1e6),
         "next": int((now + 86400) * 1e6)},
    ]
    services = {"a.service": {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"},
                "b.service": {"Result": "success"}, "c.service": {}, "w.service": {"Result": "success"},
                "pn.service": {"Result": "exit-code", "ActiveState": "activating"}}
    keys = sorted(p.key for p in hc.timer_problems(timers, services, now))
    # a: failed; people-notes: stale (1h limit) but running, so not "failed"; b: overdue by 2h;
    # c: overdue by only 30 min and within 2x its interval -> fine;
    # w: weekly-ish interval (9 days) -> 2x interval allowed -> not stale
    assert keys == ["stale:b.timer", "stale:people-notes.timer", "unit:a.service"]


def test_timer_max_age_defaults():
    assert hc.timer_max_age_s("x.timer", 0, 0) == 26 * hc.H
    assert hc.timer_max_age_s("x.timer", 1, int(10 * 86400 * 1e6)) > 19 * 86400
    assert hc.timer_max_age_s("calendar-export.timer", 1, 2) == 3 * hc.H


def test_link_people_night_gap_is_not_stale():
    # Fires 07:00 and 16:30 (+ up to 5 min each): the last evening run at 16:34:59 is still current at
    # 07:04:59 the next morning, just before that run starts.
    import datetime as dt
    day = dt.datetime(2026, 11, 22, tzinfo=hc.TZ)
    last = (day + dt.timedelta(hours=16, minutes=34, seconds=59)).timestamp()
    nxt = (day + dt.timedelta(days=1, hours=7, minutes=4, seconds=59)).timestamp()
    t = [{"unit": "link-people.timer", "activates": "link-people.service",
          "last": int(last * 1e6), "next": int(nxt * 1e6)}]
    svc = {"link-people.service": {"Result": "success"}}
    assert hc.timer_problems(t, svc, nxt - 1) == []
    # a missed morning run still shows: by 09:00 the timer is overdue
    assert [p.key for p in hc.timer_problems(t, svc, nxt + 2 * hc.H)] == ["stale:link-people.timer"]


def test_container_problems():
    P = hc.PROJECT      # compose project name, from settings
    rows = [(f"{P}-memgraph-1", "Up 2 days (healthy)"),
            (f"{P}-graph-ui-1", "Up 1 day (unhealthy)"),
            ("obsidian-couchdb-1", "Exited (1) 3 hours ago"),
            ("auth-gateway-caddy-1", "Restarting (1) 5 seconds ago")]
    out = {p.key: p.msg for p in hc.container_problems(rows, skip={f"{P}-openclaw-gateway-1"})}
    assert f"container:{P}-memgraph-1" not in out
    assert "unhealthy" in out[f"container:{P}-graph-ui-1"]
    assert "not running" in out["container:obsidian-couchdb-1"]
    assert "not running" in out["container:auth-gateway-caddy-1"]
    assert "missing" in out["container:meeting-sync-meeting-sync-1"]
    assert f"container:{P}-openclaw-gateway-1" not in out


def _ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=hc.TZ).timestamp()


def test_meetings_stuck_and_failed_and_ok():
    now = _ts("2026-10-12 12:00:00")
    stuck = ["[2026-10-12 05:20:00] meetings-incremental START",
             "DONE: 0 ingested, 0 already-done, 229 too recent, 0 failed.",
             "[2026-10-12 05:22:16] meetings-incremental END"]
    assert [p.key for p in hc.meetings_problems(stuck, now)] == ["meetings:stuck"]
    ok = ["[2026-10-12 05:20:00] meetings-incremental START",
          "DONE: 3 ingested, 226 already-done, 0 too recent, 0 failed.",
          "[2026-10-12 05:22:16] meetings-incremental END"]
    assert hc.meetings_problems(ok, now) == []
    failed = ok[:2] + ["[2026-10-12 05:22:00] meetings-feeder exited non-zero (resumes next run)",
                       ok[2]]
    assert [p.key for p in hc.meetings_problems(failed, now)] == ["meetings:failed"]
    # only the LAST run counts: an old failure followed by a clean run is fine
    assert hc.meetings_problems(failed + ok, now) == []
    assert [p.key for p in hc.meetings_problems(ok, now + 27 * 3600)] == ["fresh:meetings"]


def test_backup_problems():
    now = T0
    assert [(p.key, p.severity) for p in hc.backup_problems({}, now)] == [("backup:age", "critical")]
    good = {"last_backup_ok": now - 3600, "last_backup_result": "ok", "consecutive_failures": 0,
            "last_restore_ok": now - 3000, "last_restore_result": "ok"}
    assert hc.backup_problems(good, now) == []
    one_fail = {**good, "last_backup_result": "failed", "consecutive_failures": 1,
                "last_backup_ok": now - 25 * 3600}
    assert [(p.key, p.severity) for p in hc.backup_problems(one_fail, now)] == [("backup:age", "warn")]
    two_fail = {**one_fail, "consecutive_failures": 2}
    assert [(p.key, p.severity) for p in hc.backup_problems(two_fail, now)] == [("backup:age", "critical")]
    old = {**good, "last_backup_ok": now - 51 * 3600}
    assert ("backup:age", "critical") in [(p.key, p.severity) for p in hc.backup_problems(old, now)]
    rfail = {**good, "last_restore_result": "failed", "last_restore_test": {"problems": ["sqlite x"]}}
    assert [p.key for p in hc.backup_problems(rfail, now)] == ["backup:restore"]
    stale_restore = {**good, "last_restore_ok": now - 27 * 3600}
    assert [p.key for p in hc.backup_problems(stale_restore, now)] == ["backup:restore"]
    extras = {**good, "mirror_error": "boom", "graph_dump_skipped": "busy",
              "last_backup_result": "partial", "running_since": now - 9 * 3600}
    assert sorted(p.key for p in hc.backup_problems(extras, now)) == [
        "backup:graph", "backup:mirror", "backup:stuck"]
    copies = {**good, "copies": {"my-copy-dropbox": {"lastRun": {"at": now, "ok": False}, "why": "It didn't finish."},
                                 "my-copy-drive": {"lastRun": {"at": now, "ok": False}, "why": "paused one"},
                                 "my-copy-drive-2": {"lastRun": {"at": now, "ok": True}}}}
    got = hc.backup_problems(copies, now, copies_on_ids={"my-copy-dropbox", "my-copy-drive-2"})
    assert [(p.key, p.msg) for p in got] == [("backup:copy:my-copy-dropbox",
                                              "Copy of the backup my-copy-dropbox was not made: It didn't finish.")]


def test_disk_and_age_thresholds():
    assert hc.disk_problem("/", 91.9) is None
    assert hc.disk_problem("/", 92.0).severity == "warn"
    assert hc.disk_problem("/", 95.0).severity == "critical"
    assert hc.age_problem("calendar", "cal", T0 - 3 * 3600, T0) is None
    assert hc.age_problem("calendar", "cal", T0 - 3 * 3600 - 1, T0).key == "fresh:calendar"
    assert "no data" in hc.age_problem("calendar", "cal", None, T0).msg


def test_log_parsing_helpers():
    assert hc.last_block(["a START", "x", "b START", "y"], "START") == ["b START", "y"]
    assert hc.last_block(["x"], "START") == []
    assert hc.log_time("no stamp") is None
    assert hc.log_time("[2026-10-12 05:22:16] END") == _ts("2026-10-12 05:22:16")
    assert hc.parse_props("Result=success\nExecMainStatus=0\n") == {
        "Result": "success", "ExecMainStatus": "0"}


def test_update_problems_from_update_check_status():
    st = {"checked_at": T0, "security": [
        {"key": "update:security:caddy", "msg": "caddy advisory", "alert": True},
        {"key": "update:security:memgraph", "msg": "memgraph low advisory", "alert": False}]}
    ps = hc.update_problems(st, T0 + 3600)
    assert [(p.key, p.alert) for p in ps] == [("update:security:caddy", True),
                                              ("update:security:memgraph", False)]
    assert hc.update_problems({}, T0) == []


def test_update_status_too_old_is_a_problem():
    ps = hc.update_problems({"checked_at": T0, "security": []}, T0 + 4 * 24 * 3600)
    assert [p.key for p in ps] == ["update:stale"]


def test_summary_carries_the_update_line_only_when_present(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "BACKUP_STATUS", str(tmp_path / "none.json"))
    monkeypatch.setattr(hc, "VOL", "/")
    monkeypatch.setattr(hc, "UPDATE_STATUS", str(tmp_path / "upd.json"))
    assert "Updates" not in hc.summary_text([], {}, T0)
    (tmp_path / "upd.json").write_text('{"weekly_line": "⬆️ Updates: x 1→2 — docs/UPDATES.md"}')
    text = hc.summary_text([], {}, T0)
    assert text.splitlines()[0] == "✅ Weekly check: all systems OK."
    assert text.splitlines()[-1] == "⬆️ Updates: x 1→2 — docs/UPDATES.md"


# ----------------------------------------------------------------------------- scheduler mode

class _J:
    def __init__(self, interval):
        self._i = interval

    def interval(self):
        return self._i


def test_scheduler_problems():
    now = T0
    jobs = {"ok": _J(600), "bad": _J(600), "late": _J(600), "weekly": _J(7 * 86400),
            "people-notes": _J(600), "busy": _J(600), "new": _J(600)}
    states = {
        "ok": {"result": "success", "last_start": now - 600},
        "bad": {"result": "failed", "status": 1, "last_start": now - 600},
        "late": {"result": "success", "last_start": now - 27 * 3600},
        "weekly": {"result": "success", "last_start": now - 8 * 86400},      # under 2x its interval
        "people-notes": {"result": "success", "last_start": now - 2 * 3600},  # its limit is 1 h
        "busy": {"result": "failed", "running": True, "last_start": now - 60},
    }
    keys = sorted(p.key for p in hc.scheduler_problems(jobs, states, now, now - 30))
    assert keys == ["stale:late", "stale:people-notes", "unit:bad"]


def test_an_interrupted_job_waiting_for_its_retry_is_not_news_and_one_that_gave_up_is():
    now = T0
    jobs = {"retrying": _J(86400), "gave-up": _J(86400)}
    states = {"retrying": {"result": "interrupted", "status": 125, "last_start": now - 600, "retry_at": now + 300},
              "gave-up": {"result": "interrupted", "status": 125, "last_start": now - 600, "retry_at": None}}
    assert [p.key for p in hc.scheduler_problems(jobs, states, now, now - 30)] == ["unit:gave-up"]


def test_a_stalled_memory_import_is_alerted_and_a_paused_one_is_not():
    st = {"state": "stalled", "stalled_since": T0 - 6 * 86400, "episodes": {"left": 2297}}
    [p] = hc.memory_import_problems(st, T0)
    assert p.key == "memory-import:stalled" and p.alert and "2297 episodes left" in p.msg
    for state in ("importing", "paused", "done", "waiting", "off"):
        assert hc.memory_import_problems({**st, "state": state}, T0) == []
    assert hc.memory_import_problems({}, T0) == []


def test_scheduler_heartbeat():
    assert [p.key for p in hc.scheduler_problems({}, {}, T0, T0 - 60)] == []
    for beat in (None, T0 - 11 * 60):
        found = hc.scheduler_problems({}, {}, T0, beat)
        assert [(p.key, p.severity) for p in found] == [("scheduler:down", "critical")]


def test_module_filter():
    problems = [P("fresh:telegram", ""), P("telegram:fatal", ""), P("fresh:gmail", ""),
                P("backup:age", ""), P("disk:/", ""), P("container:x", ""), P("gtoken:a", "")]
    keys = lambda mods: [p.key for p in hc.module_filter(problems, mods)]  # noqa: E731
    assert keys(None) == [p.key for p in problems]                # a host without MODULES
    assert keys(set()) == ["disk:/", "container:x"]
    assert keys({"telegram", "calendar"}) == ["fresh:telegram", "telegram:fatal", "disk:/",
                                              "container:x", "gtoken:a"]


def test_container_problems_uses_the_given_list():
    rows = [("p-a-1", "Up 2 days (healthy)"), ("p-b-1", "Exited (1) 3h ago")]
    assert [p.key for p in hc.container_problems(rows, set(), ["p-a-1", "p-b-1", "p-c-1"])] == [
        "container:p-b-1", "container:p-c-1"]
    assert hc.container_problems(rows, set(), ["p-a-1"]) == []


def test_selfadmin_problems():
    assert hc.selfadmin_problems(True, None, False) == []
    assert hc.selfadmin_problems(True, 200, False) == []
    stuck = hc.selfadmin_problems(True, 400, False)
    assert [p.key for p in stuck] == ["selfadmin:stuck"] and stuck[0].alert
    locked = hc.selfadmin_problems(True, None, True)
    assert [p.key for p in locked] == ["selfadmin:locked"] and not locked[0].alert      # summary only
    assert hc.selfadmin_problems(False, 4000, True) == []                               # off: no checks
    assert hc.DISK_WARN <= 94.0 < hc.DISK_CRIT                                          # a setting cannot hide a full disk


def test_importer_homes_follow_the_settings_when_there_is_no_obsidian_dir(tmp_path, monkeypatch):
    """A new install has no OBSIDIAN_DIR: the Telegram and WhatsApp checks looked under "/" and
    reported a working importer as never having run."""
    import importlib.util
    import instance_settings
    env = tmp_path / "instance.env"
    env.write_text("TELEGRAM_BACKUP_DIR=/srv/d/telegram-backup\nWHATSAPP_DATA_DIR=/srv/d/whatsapp\nSTACK_LAYOUT=hardened\n"
                   "DATA_DIR=/srv/d\n")
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(env))
    instance_settings.reload()
    try:
        spec = importlib.util.spec_from_file_location("hc_new_install", hc.__file__)
        new = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(new)
    finally:
        monkeypatch.undo()
        instance_settings.reload()
    assert (new.TELEGRAM_HOME, new.WHATSAPP_HOME) == ("/srv/d/telegram-backup", "/srv/d/whatsapp")
    assert new.GMAIL_LOG == "/srv/d/gmail/incremental.log"       # where gmail-incremental.sh writes it
    assert hc.TELEGRAM_HOME == f"{hc.OBS}/telegram-backup" and hc.WHATSAPP_HOME == f"{hc.OBS}/whatsapp-importer-data"
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "daily-2026-10-13.log").write_text("================ DAILY RUN DONE x\n")
    monkeypatch.setattr(new, "TELEGRAM_HOME", str(tmp_path))
    assert new.check_telegram(os.path.getmtime(logs / "daily-2026-10-13.log") + 60, {}) == []


# ----------------------------------------------------------------------------- Memgraph

def test_graph_times_parse():
    assert hc.parse_graph_time("2026-06-17T14:56Z") == hc.parse_graph_time('"2026-06-17T14:56:00.000000+00:00[Etc/UTC]"')
    assert hc.parse_graph_time("2026-06-17T14:56:00.000000+00:00[Etc/UTC]") == dt.datetime(
        2026, 6, 17, 14, 56, tzinfo=dt.timezone.utc).timestamp()
    assert hc.parse_graph_time("max(e.created_at)") is None


def test_memgraph_sizes_parse():
    assert hc.size_bytes("2.37GiB") == 2.37 * 2**30
    assert hc.size_bytes('"512.00MiB"') == 512 * 2**20
    assert hc.size_bytes("12B") == 12
    assert hc.size_bytes("unlimited") is None


def test_memgraph_memory_alerts_only_near_its_own_limit():
    assert hc.memgraph_memory_problem({"memory_res": "5.00GiB", "allocation_limit": "7.00GiB"}) is None
    p = hc.memgraph_memory_problem({"memory_res": "6.10GiB", "allocation_limit": "7.00GiB"})
    assert p and p.key == "memgraph:memory" and "6.1 of its 7.0 GiB" in p.msg
    assert hc.memgraph_memory_problem({"memory_res": "6.10GiB"}) is None


def test_the_graph_container_is_memgraph_and_the_only_graph_database():
    assert sum(c.endswith("-memgraph-1") for c in hc.EXPECTED_CONTAINERS) == 1
    src = open(hc.__file__, encoding="utf-8").read().lower()
    assert "neo4j" not in src and "cypher-shell" not in src and "graph_backend" not in src


def test_whatsapp_graph_feeder_fresh_failed_and_ok():
    now = _ts("2026-11-20 12:00:00")
    ok = ["[2026-11-19 13:45:00] whatsapp-graph START",
          "[2026-11-19 14:30:00] pass 1 rc=0: done: 60 episode(s) ingested (2 skipped), estimated $1.20",
          "[2026-11-20 10:50:00] whatsapp-graph END (spent ~$9.80)"]
    assert hc.whatsapp_graph_problems(ok, now) == []
    failed = ok[:2] + ["[2026-11-19 15:00:00] pass failed (rc=3); resumes on the next run", ok[2]]
    assert [p.key for p in hc.whatsapp_graph_problems(failed, now)] == ["whatsapp-graph:failed"]
    assert hc.whatsapp_graph_problems(failed + ok, now) == []          # only the last run counts
    assert [p.key for p in hc.whatsapp_graph_problems(ok, now + 49 * 3600)] == ["fresh:whatsapp-graph"]
    assert [p.key for p in hc.whatsapp_graph_problems([], now)] == ["fresh:whatsapp-graph"]
    # an installation without the whatsapp module is not told about it
    assert hc.module_filter(hc.whatsapp_graph_problems(failed, now), {"telegram"}) == []


def test_whatsapp_graph_log_keeps_markers_across_a_long_run(tmp_path):
    # A run in progress writes far more than any byte tail between its START and END lines; the last
    # finished run's END must still count, and a failed pass in that run must still show.
    now = _ts("2026-11-23 09:37:00")
    log = tmp_path / "whatsapp-graph.log"
    chatter = "".join(f"  · WhatsApp · Someone · 2024-04-{i % 28 + 1:02d}\n" for i in range(20_000))
    log.write_text("[2026-11-22 13:45:00] whatsapp-graph START (3 lane(s))\n"
                   "[2026-11-22 14:06:56] whatsapp-graph END (spent ~$3.6)\n"
                   "[2026-11-23 05:32:51] whatsapp-graph START (3 lane(s))\n" + chatter +
                   "aborted: stopped after 0 ingested / 29 skipped (circuit breaker)\n" + chatter)
    assert log.stat().st_size > 1_000_000
    assert [p.key for p in hc.whatsapp_graph_problems(hc.read_marker_lines(str(log)), now)] \
        == ["whatsapp-graph:failed"]
    assert hc.read_marker_lines(str(tmp_path / "none.log")) == []


def test_maps_upload_not_in_the_graph_after_six_hours_and_a_failed_run():
    now = _ts("2026-11-20 12:00:00")
    up = {"path": "/inbound/suslik/2026-11-20/x-Timeline.json", "size": 10, "mtime": now - 7 * 3600}
    seen = {"files": {up["path"]: {"size": 10, "mtime": up["mtime"], "sha": "s"}}, "uploads": {}}
    led = {**seen, "uploads": {"s": {"state": "merged"}}}
    assert [p.key for p in hc.maps_graph_problems([up], led, [], now)] == ["maps-graph:unprocessed"]
    assert "x-Timeline.json" in hc.maps_graph_problems([up], led, [], now)[0].msg
    done = {**seen, "uploads": {"s": {"state": "ingested"}}}
    assert hc.maps_graph_problems([up], done, [], now) == []
    # no age limit: an old export with nothing new uploaded since is fine, however long ago it was
    assert hc.maps_graph_problems([up], done, [], now + 90 * 86400) == []
    fresh = dict(up, mtime=now - 3600)                       # arrived an hour ago: not late yet
    assert hc.maps_graph_problems([fresh], {"files": {}, "uploads": {}}, [], now) == []
    failed = ["[2026-11-20 08:00:00] maps-graph START (1 upload(s) to feed)",
              "[2026-11-20 08:30:00] maps-graph pass FAILED (rc=124); resumes on the next run",
              "[2026-11-20 08:30:01] maps-graph END"]
    assert [p.key for p in hc.maps_graph_problems([], done, failed, now)] == ["maps-graph:failed"]
    ok = ["[2026-11-20 09:00:00] maps-graph START (1 upload(s) to feed)",
          "[2026-11-20 09:20:00] pass rc=0: done: 45 episode(s) ingested into 'location', 0 failed, estimated $0.90",
          "[2026-11-20 09:20:01] caught up", "[2026-11-20 09:20:01] maps-graph END"]
    assert hc.maps_graph_problems([], done, failed + ok, now) == []      # only the last run counts
    assert [p.key for p in hc.maps_graph_problems([], done, ok + ["aborted: 5 episodes failed in a row"], now)] == [
        "maps-graph:failed"]


# ---------------- WhatsApp: one problem per number (scripts/whatsapp-import.sh writes .status.<number>.json)
def test_whatsapp_numbers_report_each_their_own_problem():
    now = 1_800_000_000
    st = {"15550100199": {"state": "ok", "why": "", "at": now - 3600},
          "15550100143": {"state": "needs_key", "why": "crypt14", "at": now - 3600},
          "15550100144": {"state": "needs_key", "why": "no_key", "at": now - 3600},
          "15550100145": {"state": "signin", "why": "no_signin", "at": now - 3600},
          "15550100146": {"state": "ok", "why": "", "at": now - 100 * 3600}}
    numbers = list(st) + ["15550100147"]
    got = {p.key: p.msg for p in hc.whatsapp_number_problems(numbers, st, now)}
    assert set(got) == {"whatsapp:15550100143:needs_key", "whatsapp:15550100144:needs_key",
                        "whatsapp:15550100145:signin", "whatsapp:15550100146:old", "whatsapp:15550100147:never"}
    assert "64-character key" in got["whatsapp:15550100143:needs_key"] and "end-to-end" in got["whatsapp:15550100143:needs_key"]
    assert "./install secret WHATSAPP_DECRYPTION_KEY_15550100144" in got["whatsapp:15550100144:needs_key"]
    assert all("add it in the app: Settings ▸ Secrets" in got[f"whatsapp:{n}:needs_key"] for n in ("15550100143", "15550100144"))
    assert "--number 15550100145" in got["whatsapp:15550100145:signin"]
    assert all(hc.KEY_MODULE[next(k for k in hc.KEY_MODULE if key.startswith(k))] == "whatsapp" for key in got)


def test_unreadable_whatsapp_increments_say_behind_not_failed_or_caught_up():
    now = 1_800_000_000
    st = {"15550100199": {"state": "failed", "why": "increments_unread", "at": now - 3600}}
    (p,) = hc.whatsapp_number_problems(["15550100199"], st, now)
    assert p.key == "whatsapp:15550100199:failed"
    assert "behind" in p.msg and "increment" in p.msg and "last full backup" in p.msg


def test_whatsapp_statuses_read_only_number_files(tmp_path):
    (tmp_path / ".status.15550100199.json").write_text('{"state": "ok", "why": "", "at": 1}')
    (tmp_path / ".status.junk.json").write_text('{"state": "ok"}')
    (tmp_path / ".status.15550100143.json").write_text("not json")
    assert hc.whatsapp_statuses(str(tmp_path)) == {"15550100199": {"state": "ok", "why": "", "at": 1}, "15550100143": {}}


def test_an_empty_graph_is_a_new_installation_not_a_late_one():
    asked = []

    def count(n):
        return lambda: asked.append(n) or n
    assert hc.graph_freshness_problem(None, count(0), T0) is None          # first import has not run yet
    assert "no data" in hc.graph_freshness_problem(None, count(None), T0).msg   # graph could not be asked
    assert "no data" in hc.graph_freshness_problem(None, count(3), T0).msg      # episodes without a time
    assert hc.graph_freshness_problem(T0 - 49 * 3600, count(0), T0).key == "fresh:graph"
    assert hc.graph_freshness_problem(T0 - 3600, count(0), T0) is None
    assert asked == [0, None, 3]                                            # counted only when no newest


def test_patch_problems_red_for_drift_yellow_while_a_change_holds_an_update():
    assert hc.patch_problems({"ok": True, "problems": []}, {"waiting": None}) == []
    drift = hc.patch_problems({"ok": False, "problems": ["1 file(s) differ ...: README"]}, {"waiting": None})
    assert [(p.key, p.severity) for p in drift] == [("patches:drift", "critical")] and "README" in drift[0].msg
    held = hc.patch_problems({"ok": True}, {"waiting": {"release": "v1.4.0", "patch": "02-x", "detail": "conflicts"}})
    assert [(p.key, p.severity) for p in held] == [("patches:waiting", "warn")]
    assert "v1.4.0" in held[0].msg and "02-x" in held[0].msg
    ready = hc.patch_problems({"ok": True}, {"waiting": {"release": "v1.4.0", "patch": "02-x", "detail": "conflicts",
                                                         "rework": {"state": "ready", "at": 1796000000}}})
    assert [p.key for p in ready] == ["patches:waiting"] and "can go ahead" in ready[0].msg
    assert "does not fit" not in ready[0].msg and "conflicts" not in ready[0].msg
    assert hc.check_patches in hc.CHECKS
