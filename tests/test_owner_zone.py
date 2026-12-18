# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's current time zone (scripts/owner_zone.py) and the jobs that follow it (zone = "owner" in
config/jobs.toml, stack/scheduler/scheduler.py): which zone wins, and that a change of zone (a flight west or
east) or a daylight-saving change neither runs a morning job twice on one local date nor skips a date.
Synthetic zones only."""
import datetime as dt
import importlib.util
import json
import os
import sys
from zoneinfo import ZoneInfo

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import jobs  # noqa: E402
import owner_zone as OZ  # noqa: E402

UTC = dt.timezone.utc
DAY = 86400
NOW = 1_800_000_000.0


# ----------------------------------------------------------------------------- which zone

def dev(zone, since, at=None, name="Phone"):
    return {"zone": zone, "since": since, "at": since if at is None else at, "name": name}


def test_a_fresh_device_report_wins_over_the_calendar():
    d = OZ.decide({"devices": {"3": dev("Asia/Tokyo", NOW - 3600)}}, "America/Denver", {}, "Europe/Lisbon", NOW)
    assert (d["zone"], d["source"], d["device"]) == ("Asia/Tokyo", "device", {"id": 3, "name": "Phone"})


def test_among_devices_the_one_that_moved_last_wins_not_the_one_seen_last():
    reports = {"devices": {"1": dev("Asia/Tokyo", NOW - 5 * DAY, at=NOW - 60, name="Desk"),     # left at home
                           "2": dev("America/Denver", NOW - DAY, at=NOW - 3600)}}               # flew with him
    assert OZ.decide(reports, None, {}, "UTC", NOW)["zone"] == "America/Denver"


def test_a_report_older_than_three_days_gives_way_to_the_calendar_then_the_last_known_then_the_server():
    old = {"devices": {"1": dev("Asia/Tokyo", NOW - 10 * DAY, at=NOW - 3 * DAY - 60)}}
    assert OZ.decide(old, "America/Denver", {}, "UTC", NOW)["source"] == "calendar"
    last = {"zone": "Pacific/Auckland", "source": "device"}
    assert (OZ.decide(old, None, last, "Europe/Lisbon", NOW)["zone"], OZ.decide(old, None, last, "UTC", NOW)["source"]) \
        == ("Pacific/Auckland", "last")
    d = OZ.decide(old, None, {}, "Europe/Lisbon", NOW)
    assert (d["zone"], d["source"]) == ("Europe/Lisbon", "server")
    assert OZ.decide({"devices": {"1": dev("Asia/Tokyo", NOW, at=NOW - 3 * DAY + 60)}}, None, {}, "UTC", NOW)["source"] \
        == "device", "just under three days still counts"


def test_his_override_wins_and_the_automatic_zone_is_kept_beside_it():
    reports = {"devices": {"1": dev("Asia/Tokyo", NOW)}, "override": {"zone": "America/Denver", "at": NOW, "by": "app:1"}}
    d = OZ.decide(reports, None, {}, "UTC", NOW)
    assert (d["zone"], d["source"], d["automatic"]["zone"], d["automatic"]["source"]) == \
        ("America/Denver", "manual", "Asia/Tokyo", "device")


@pytest.mark.parametrize("zone", ["UTC", "Etc/GMT+5", "Mars/Olympus", "../../etc/passwd", "", None, 5])
def test_zones_that_say_nothing_are_ignored(zone):
    d = OZ.decide({"devices": {"1": dev(zone, NOW)}, "override": {"zone": zone}}, None, {}, "America/Denver", NOW)
    assert (d["zone"], d["source"]) == ("America/Denver", "server")


def test_the_calendar_zone_is_the_named_account_else_the_most_calendars_and_utc_says_nothing():
    cal = {"time_zones": {"a": "UTC", "b": "Asia/Tokyo", "c": "Asia/Tokyo", "d": "America/Denver", "e": "UTC"}}
    assert OZ.calendar_zone(cal) == "Asia/Tokyo"
    assert OZ.calendar_zone(cal, "d") == "America/Denver"
    assert OZ.calendar_zone({"time_zones": {"z": "America/Denver", "y": "Asia/Tokyo"}}) == "Asia/Tokyo", "a tie: first by name"
    assert OZ.calendar_zone({"time_zones": {"a": "UTC"}}) is None


def test_current_writes_its_decision_for_the_server_and_remembers_it_as_last_known(tmp_path, monkeypatch):
    monkeypatch.setenv("SUSLIK_OWNER_ZONE_DIR", str(tmp_path))
    (tmp_path / "reports.json").write_text(json.dumps({"devices": {"4": dev("Asia/Tokyo", NOW)}}))
    cal = tmp_path / "cal.json"
    cal.write_text(json.dumps({"time_zones": {"x": "America/Denver"}}))
    assert OZ.current(now=NOW, calendar_path=cal)["source"] == "device"
    assert json.loads((tmp_path / "current.json").read_text())["zone"] == "Asia/Tokyo"
    cal.unlink()
    d = OZ.current(now=NOW + 4 * DAY, calendar_path=cal)               # the report went stale, no calendar
    assert (d["zone"], d["source"]) == ("Asia/Tokyo", "last")


# ----------------------------------------------------------------------------- the scheduler follows it

def _scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYBOT_ROOT", ROOT)
    monkeypatch.setenv("SUSLIK_OWNER_ZONE_DIR", str(tmp_path / "owner-zone"))
    spec = importlib.util.spec_from_file_location(
        "scheduler_owner_zone", os.path.join(ROOT, "stack", "scheduler", "scheduler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.makedirs(mod.LOG_DIR, exist_ok=True)
    return mod


def morning(cron="30 8 * * *", **kw):
    return jobs._job("morning", {"module": "core", "run": ["true"], "cron": [cron], "zone": "owner", **kw})


def simulate(mod, monkeypatch, job, start, end, zone_at, *, prev=None):
    """Tick every minute from start to end (UTC); zone_at(utc) is his zone then. Returns the runs as
    (local date-and-time, zone, utc)."""
    runs = []
    monkeypatch.setattr(mod, "start", lambda j, retry=False: runs.append(now_info))
    t = start
    while t <= end:
        z = zone_at(t)
        local = t.astimezone(ZoneInfo(z)).replace(tzinfo=None)
        now_info = (local.strftime("%Y-%m-%d %H:%M"), z, t.strftime("%m-%d %H:%M"))
        mod.run_owner_jobs({job.name: job}, prev, local, z)
        prev = local
        t += dt.timedelta(minutes=1)
    return runs


def u(*a):
    return dt.datetime(*a, tzinfo=UTC)


def test_a_jump_west_does_not_run_the_same_morning_twice_and_skips_no_date(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    # In Tokyo (UTC+9) until 02:00 UTC on the 10th (11:00 there, the morning done); then Denver (UTC-7), where it is
    # still the evening of the 9th, and the morning of the 10th comes round again.
    runs = simulate(s, monkeypatch, morning(), u(2026, 12, 9, 12), u(2026, 12, 12, 0),
                    lambda t: "Asia/Tokyo" if t < u(2026, 12, 10, 2) else "America/Denver")
    assert runs == [("2026-12-10 08:30", "Asia/Tokyo", "12-09 23:30"),
                    ("2026-12-11 08:30", "America/Denver", "12-11 15:30")]


def test_a_jump_west_before_the_morning_still_runs_that_date_in_the_new_zone(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    # Tokyo until 20:00 UTC on the 9th (05:00 on the 10th, before the morning); Denver from then (13:00 on the 9th).
    runs = simulate(s, monkeypatch, morning(), u(2026, 12, 9, 12), u(2026, 12, 11, 0),
                    lambda t: "Asia/Tokyo" if t < u(2026, 12, 9, 20) else "America/Denver")
    assert [r[0] for r in runs] == ["2026-12-10 08:30"] and runs[0][1] == "America/Denver"


def test_a_jump_east_runs_at_the_next_morning_and_one_over_the_morning_runs_once_on_arrival(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    # Denver; at 20:00 UTC on the 10th (13:00 there) to Tokyo, 05:00 on the 11th: the next morning there.
    runs = simulate(s, monkeypatch, morning(), u(2026, 12, 10, 12), u(2026, 12, 12, 12),
                    lambda t: "America/Denver" if t < u(2026, 12, 10, 20) else "Asia/Tokyo")
    assert runs == [("2026-12-10 08:30", "America/Denver", "12-10 15:30"),
                    ("2026-12-11 08:30", "Asia/Tokyo", "12-10 23:30"),
                    ("2026-12-12 08:30", "Asia/Tokyo", "12-11 23:30")]

    s2 = _scheduler(tmp_path / "b", monkeypatch)
    # Denver; at 02:00 UTC on the 11th (19:00 on the 10th) to Tokyo, 11:00 on the 11th: its morning was jumped over.
    runs = simulate(s2, monkeypatch, morning(), u(2026, 12, 10, 12), u(2026, 12, 12, 12),
                    lambda t: "America/Denver" if t < u(2026, 12, 11, 2) else "Asia/Tokyo")
    assert runs == [("2026-12-10 08:30", "America/Denver", "12-10 15:30"),
                    ("2026-12-11 11:00", "Asia/Tokyo", "12-11 02:00"),       # once, on arrival: the 11th not skipped
                    ("2026-12-12 08:30", "Asia/Tokyo", "12-11 23:30")]


def test_a_long_jump_over_several_times_runs_only_the_latest_once(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    job = morning(cron="0 8,15,19 * * *")
    # Honolulu (UTC-10) to Auckland (UTC+13) at 00:00 UTC on the 11th: 14:00 on the 10th becomes 13:00 on the 11th.
    runs = simulate(s, monkeypatch, job, u(2026, 12, 10, 23), u(2026, 12, 11, 1),
                    lambda t: "Pacific/Honolulu" if t < u(2026, 12, 11, 0) else "Pacific/Auckland")
    assert runs == [("2026-12-11 13:00", "Pacific/Auckland", "12-11 00:00")]
    assert s.read_state("morning")["owner_slots"] == ["2026-12-11 08:00"], "the latest time jumped over"


def test_daylight_saving_changes_run_each_local_time_once(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    denver = lambda t: "America/Denver"  # noqa: E731
    # spring forward (2027-03-14, 02:00 -> 03:00): 02:30 never happens; it runs once at 03:00
    runs = simulate(s, monkeypatch, morning(cron="30 2 * * *"), u(2027, 3, 13, 12), u(2027, 3, 15, 12), denver)
    assert [r[0] for r in runs] == ["2027-03-14 03:00", "2027-03-15 02:30"]
    # fall back (2026-11-01, 02:00 -> 01:00): 01:30 happens twice; it runs once
    s2 = _scheduler(tmp_path / "b", monkeypatch)
    runs = simulate(s2, monkeypatch, morning(cron="30 1 * * *"), u(2026, 10, 31, 12), u(2026, 11, 2, 12), denver)
    assert [r[0] for r in runs] == ["2026-11-01 01:30", "2026-11-02 01:30"]
    # and the 08:30 morning stays at 08:30 on both sides of the change
    s3 = _scheduler(tmp_path / "c", monkeypatch)
    runs = simulate(s3, monkeypatch, morning(), u(2027, 3, 13, 0), u(2027, 3, 16, 0), denver)
    assert [r[0] for r in runs] == ["2027-03-13 08:30", "2027-03-14 08:30", "2027-03-15 08:30"]


def test_after_downtime_only_a_catching_up_job_runs_its_missed_morning_once(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    runs = []
    monkeypatch.setattr(s, "start", lambda j, retry=False: runs.append(j.name))
    before, after = dt.datetime(2026, 12, 10, 7, 0), dt.datetime(2026, 12, 10, 11, 0)
    s.run_owner_jobs({"a": morning(catch_up=True)}, before, after, "Asia/Tokyo", starting=True)
    s.run_owner_jobs({"b": jobs._job("b", {"module": "core", "run": ["true"], "cron": ["30 8 * * *"], "zone": "owner"})},
                     before, after, "Asia/Tokyo", starting=True)
    assert runs == ["morning"]


def test_server_zone_jobs_and_owner_zone_jobs_do_not_cross(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    assert not s.is_due(morning(), dt.datetime(2026, 12, 10, 8, 30), None, 0), "the minute loop leaves owner jobs alone"
    server = jobs._job("s", {"module": "core", "run": ["true"], "cron": ["30 8 * * *"]})
    assert s.is_due(server, dt.datetime(2026, 12, 10, 8, 30), None, 0)
    runs = []
    monkeypatch.setattr(s, "start", lambda j, retry=False: runs.append(j.name))
    s.run_owner_jobs({"s": server}, dt.datetime(2026, 12, 10, 8, 29), dt.datetime(2026, 12, 10, 8, 30), "Asia/Tokyo")
    assert runs == []


@pytest.mark.parametrize("raw", [{"every": "1h", "zone": "owner"}, {"runner": "host", "zone": "owner"}, {"zone": "his"}])
def test_the_manifest_refuses_an_owner_zone_it_cannot_honour(raw):
    base = {"module": "core", "run": ["true"], "cron": ["30 8 * * *"], **raw}
    if "every" in raw:
        base.pop("cron")
    with pytest.raises(jobs.ManifestError):
        jobs._job("x", base)


def test_the_jobs_that_reach_him_in_his_day_follow_his_zone_and_maintenance_keeps_the_servers():
    m = jobs.load()
    assert {n for n, j in m.items() if j.zone == "owner"} == {"people-digest", "health-summary"}
    assert m["people-digest"].due(dt.datetime(2026, 12, 10, 8, 30))
