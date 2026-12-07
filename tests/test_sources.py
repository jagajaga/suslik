# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/sources.py: the owner's per-source settings (Memory ▸ a source), what the jobs ask of them, the actions he
asks for, and what the apps are shown about each source."""
import datetime as dt
import json
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import sources  # noqa: E402


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.setenv("SUSLIK_SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(sources, "_progress", lambda s: {})
    (tmp_path / "sources").mkdir()
    return tmp_path / "sources"


def put(d, **src):
    (d / "settings.json").write_text(json.dumps({"sources": src}))


def test_defaults_and_bad_values(d):
    put(d, telegram={"memory": "no", "since": "2019-02-30", "priority": "urgent"},
        meetings={"since": "2020-01-01", "priority": "high", "backup": False})
    cfg = sources.settings(d)
    assert cfg["telegram"] == sources.DEFAULTS                       # every bad value is its default
    assert cfg["meetings"]["since"] is None and cfg["meetings"]["priority"] == "normal"   # not offered there
    assert cfg["meetings"]["backup"] is False
    assert set(cfg) == set(sources.static_spec())


def test_allowed_memory_and_backup(d):
    put(d, whatsapp={"memory": False}, telegram={"backup": False})
    assert sources.allowed("memory", "whatsapp", d)[0] is False
    assert "is off: turn it on first" in sources.allowed("memory", "whatsapp", d)[1]
    assert sources.allowed("backup", "whatsapp", d) == (True, "")
    assert sources.allowed("backup", "telegram", d)[0] is False
    assert sources.allowed("memory", "nonesuch", d) == (True, "")     # unknown: never stops a job


def test_priority_waits_only_for_a_higher_source_still_importing(d):
    now = time.time()
    cfg = sources.settings(d)
    cfg["telegram"]["priority"] = "high"
    cfg["whatsapp"]["priority"] = "low"
    busy = {"telegram": {"left": 500, "sent": now - 3600}}
    assert sources.held_back_by("whatsapp", cfg, busy, now) == "telegram"
    assert sources.held_back_by("gmail", cfg, busy, now) == "telegram"      # normal < high
    assert sources.held_back_by("telegram", cfg, busy, now) is None
    stalled = {"telegram": {"left": 500, "sent": now - (sources.PRIORITY_STALL_H + 1) * 3600}}
    assert sources.held_back_by("whatsapp", cfg, stalled, now) is None      # a stuck source holds nobody back
    assert sources.held_back_by("whatsapp", cfg, {"telegram": {"left": 0, "sent": now}}, now) is None
    cfg["telegram"]["memory"] = False
    assert sources.held_back_by("whatsapp", cfg, busy, now) is None         # off: not importing


def test_cli_exit_codes(d, tmp_path):
    put(d, gmail={"memory": False, "backup": True}, whatsapp={"since": "2021-03-01"})
    env = {**os.environ, "SUSLIK_SOURCES_DIR": str(d), "MEMORY_IMPORT_DIR": str(tmp_path / "mi")}
    run = lambda *a: subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "sources.py"), *a],  # noqa: E731
                                    capture_output=True, text=True, env=env, cwd=ROOT)
    off = run("allowed", "memory", "gmail")
    assert off.returncode == 1 and "gmail" in off.stdout
    assert run("allowed", "backup", "gmail").returncode == 0
    assert run("since", "whatsapp").stdout.strip() == "2021-03-01"
    assert run("since", "telegram").stdout.strip() == ""


def test_feeder_guard_source_on(d, tmp_path):
    """The wrappers' bash side: off stops, on and a broken file go on, the start date becomes --since."""
    put(d, telegram={"memory": False, "since": "2018-05-01"})
    env = {**os.environ, "SUSLIK_SOURCES_DIR": str(d), "MEMORY_IMPORT_DIR": str(tmp_path / "mi")}
    script = ('. scripts/feeder-guard.sh; source_on memory telegram && echo ON || echo "OFF $SOURCE_OFF_WHY"; '
              'source_on memory whatsapp && echo ON2; source_since telegram; echo "${SOURCE_SINCE_ARGS[*]}"')
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=ROOT).stdout
    assert "OFF telegram:" in out and "ON2" in out and "--since 2018-05-01" in out
    (d / "settings.json").write_text("{not json")
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=ROOT).stdout
    assert out.splitlines()[0] == "ON"


def test_check_request():
    ok = {"id": "a" * 16, "source": "telegram", "action": "backup-now"}
    assert sources.check_request(ok) is None
    assert sources.check_request({**ok, "id": "../x"})
    assert sources.check_request({**ok, "source": "meetings"})               # no backup job
    assert sources.check_request({**ok, "source": "other", "action": "feed-now"})   # nothing feeds it
    assert sources.check_request({**ok, "source": "slack", "action": "remove"})     # not in memory
    rm = {"id": "b" * 16, "source": "other", "action": "remove"}
    assert sources.check_request(rm)                                         # names nothing
    assert sources.check_request({**rm, "namespaces": ["zz_test"]}) is None
    assert sources.check_request({**rm, "namespaces": ["x' OR 1=1"]})        # not a namespace
    for named in ("tg_123", "tgchat_5", "wa_1", "gmail_x", "meetings", "location", "notes_diary"):
        assert sources.check_request({**rm, "namespaces": [named]}), named   # a named source's: refused here


def test_where_never_writes_an_unchecked_value():
    assert sources.where(("tg_",), ("meetings",)) == "(n.group_id STARTS WITH 'tg_' OR n.group_id IN ['meetings'])"
    with pytest.raises(ValueError):
        sources.where(("x'",), ("y z",))


def test_tick_runs_actions_and_writes_results(d, monkeypatch):
    started = []
    monkeypatch.setattr(sources, "run_now", lambda job, s: (started.append(job) or True, "started"))
    monkeypatch.setattr(sources, "write_status", lambda s=None, d=None: {})
    monkeypatch.setattr(sources, "last_run", lambda name, job, s: None)       # nothing has begun yet
    detached = []
    monkeypatch.setattr(sources, "start_detached", lambda args, unit: detached.append(args))
    put(d, gmail={"backup": False})
    req = d / "requests"
    req.mkdir()
    for rid, body in (("1" * 16, {"source": "telegram", "action": "backup-now"}),
                      ("2" * 16, {"source": "gmail", "action": "backup-now"}),
                      ("3" * 16, {"source": "whatsapp", "action": "feed-now"}),
                      ("4" * 16, {"source": "other", "action": "remove", "namespaces": ["zz_test"]}),
                      ("5" * 16, {"source": "telegram", "action": "explode"})):
        (req / f"{rid}.json").write_text(json.dumps({"id": rid, **body}))
    sources.tick({}, d)
    res = {p.stem: json.loads(p.read_text()) for p in (d / "results").glob("*.json")}
    assert started == ["telegram-backup", "whatsapp-graph"]
    # asked is not done: queued until the job itself runs (the old "done · started" said the opposite of the truth)
    assert res["1" * 16]["state"] == "queued" and res["3" * 16]["state"] == "queued"
    assert {p.stem for p in (d / "following").glob("*.json")} == {"1" * 16, "3" * 16}
    assert res["2" * 16]["state"] == "failed" and "paused" in res["2" * 16]["message"]
    assert res["4" * 16]["state"] == "running" and detached == [["remove", "4" * 16]]
    assert res["5" * 16]["state"] == "failed"
    assert not list(req.glob("*.json"))


def test_remove_switches_feeding_off_then_deletes_and_keeps_the_backup(d, monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "ROOT", tmp_path)
    monkeypatch.setattr(sources, "write_status", lambda s=None, d=None: {})
    calls = []

    def fake_delete(s, prefixes, exact, **kw):
        calls.append(("delete", prefixes, exact, sources.settings(d)["whatsapp"]["memory"]))
        return 1234

    monkeypatch.setattr(sources, "delete_namespaces", fake_delete)
    monkeypatch.setattr(sources, "move_state_aside", lambda s, pats: calls.append(("state", pats)) or ["x.json"])
    rid = "c" * 16
    (d / "running").mkdir()
    (d / "running" / f"{rid}.json").write_text(json.dumps({"id": rid, "source": "whatsapp", "action": "remove", "by": "app:t"}))
    assert sources.remove(rid, {}, d) == 0
    assert calls[0] == ("delete", ("wa_", "wachat_"), (), False)             # off before anything is deleted
    assert calls[1] == ("state", ("whatsapp-feeder-state.json",))
    r = json.loads((d / "results" / f"{rid}.json").read_text())
    assert r["state"] == "done" and "1,234 conversations removed from memory" in r["message"] and "backup is kept" in r["message"] and r["result"] == {"count": 1234, "unit": "conversation"}
    assert not (d / "running" / f"{rid}.json").exists()


def test_delete_namespaces_batches_until_done(monkeypatch):
    answers = iter(['"c"\n"5000"\n', '"c"\n"12"\n', '"c"\n"7"\n', '"c"\n"0"\n', '"c"\n"0"\n'])
    queries = []
    monkeypatch.setattr(sources, "cypher", lambda s, q, timeout=900: queries.append(q) or next(answers))
    assert sources.delete_namespaces({}, (), ("zz_test",), batch=5000) == 5012
    assert all("n.group_id IN ['zz_test']" in q and "DETACH DELETE" in q for q in queries)
    assert [q.split()[1] for q in queries] == ["(n:Episodic)", "(n:Episodic)", "(n:Entity)", "(n:Community)", "(n:Saga)"]


def test_gmail_filter_counts_come_from_the_drop_logs(tmp_path):
    g = tmp_path / "gmail"
    g.mkdir()
    (g / "dropped.a.jsonl").write_text("\n".join(json.dumps({"tid": i, "reason": r}) for i, r in
                                                 enumerate(["calendar", "calendar", "some new reason"])) + "\nnot json\n")
    (g / "dropped.b.jsonl").write_text(json.dumps({"tid": 9, "reason": "calendar"}) + "\n")
    cache = {}
    out = sources.gmail_backup({"DATA_DIR": str(tmp_path), "GMAIL_ACCOUNTS": "a=a@x.org,b=b@y.org"}, cache)
    dropped = next(x for x in out["scope"] if x["id"] == "dropped")
    assert dropped["value"] == "4"
    assert dropped["counts"] == [{"reason": "calendar", "threads": 3}, {"reason": "some new reason", "threads": 1}]
    assert [a["email"] for a in out["accounts"]] == ["a@x.org", "b@y.org"]
    assert not any(x["id"] == "accounts" for x in out["scope"])          # listed once: under the backup
    assert any(x["id"] == "filter" and "kept" in x["rule"].lower() for x in out["scope"])
    again = sources.gmail_backup({"DATA_DIR": str(tmp_path), "GMAIL_ACCOUNTS": ""}, cache)   # cached by size and time
    assert next(x for x in again["scope"] if x["id"] == "dropped")["value"] == "4"


def test_telegram_scope_follows_the_backup_rule(tmp_path):
    home = tmp_path / "tg"
    (home / "config").mkdir(parents=True)
    (home / "data" / "messages" / "1__a").mkdir(parents=True)
    (home / "data" / "messages" / "1__a" / "2026-11-20.json").write_text("{}")
    (home / "config" / "chats-meta.json").write_text(json.dumps([
        {"id": 1, "type": "private", "visible_name": "A"}, {"id": 2, "type": "group", "visible_name": "Small"},
        {"id": 3, "type": "group", "visible_name": "Big"}, {"id": 4, "type": "group", "visible_name": "Kept"},
        {"id": 5, "type": "group", "visible_name": "Unknown"}, {"id": 6, "type": "channel", "visible_name": "News"}]))
    (home / "config" / "group-sizes.json").write_text(json.dumps({"2": {"members": 5}, "3": {"members": 90},
                                                                  "4": {"members": 300}}))
    (home / "config" / "chats.json").write_text(json.dumps({"keep_groups": [{"id": 4}], "picked": [{"id": 6}]}))
    scope, newest = sources.telegram_scope({"TELEGRAM_BACKUP_DIR": str(home)})
    by = {x["id"]: x for x in scope}
    assert by["groups"]["value"] == "1" and by["groups-out"]["value"] == "2"
    assert by["groups-out"]["items"] == ["Big (90)", "Unknown (size unknown)"]
    assert by["groups-kept"]["items"] == ["Kept (300)"] and by["channels"]["items"] == ["News"]
    assert "25" in by["groups"]["rule"] and newest == "2026-11-20"


def test_schedule_text():
    import jobs
    assert sources.schedule_text(jobs._job("a", {"module": "core", "run": ["true"], "cron": ["0 12 * * *"]})) == "daily at 12:00"
    assert sources.schedule_text(jobs._job("b", {"module": "core", "run": ["true"], "every": "15m"})) == "every 15 minutes"
    assert sources.schedule_text(jobs._job("c", {"module": "core", "run": ["true"], "cron": ["0 * * * *"]})) == "hourly"
    two = jobs._job("d", {"module": "core", "run": ["true"], "cron": ["0 7 * * *", "30 16 * * *"]})
    assert sources.schedule_text(two) == "daily at 07:00 and 16:30"


def test_schedule_plan_gives_the_apps_epochs_not_clock_text():
    """The apps show run times in the phone's zone: the host sends epochs (or an interval), never "daily at 12:00"."""
    import jobs
    from zoneinfo import ZoneInfo
    berlin = ZoneInfo("Europe/Berlin")
    now = dt.datetime(2026, 12, 5, 14, 0, tzinfo=berlin).timestamp()
    job = lambda **kw: jobs._job("x", {"module": "core", "run": ["true"], **kw})  # noqa: E731
    at = lambda d, h, m: int(dt.datetime(2026, 12, d, h, m, tzinfo=berlin).timestamp())  # noqa: E731
    assert sources.schedule_plan(job(every="30m"), berlin, now) == {"every": 1800}
    assert sources.schedule_plan(job(cron=["7,37 * * * *"]), berlin, now) == {"every": 1800}
    assert sources.schedule_plan(job(cron=["0 12 * * *"]), berlin, now) == {"daily": [at(6, 12, 0)]}
    assert sources.schedule_plan(job(cron=["0 13 * * *", "0 1,5,17,21 * * *"]), berlin, now) == {
        "daily": [at(5, 17, 0), at(5, 21, 0), at(6, 1, 0), at(6, 5, 0), at(6, 13, 0)]}
    assert sources.schedule_plan(job(cron=["15 9 * * 1"]), berlin, now) is None
    assert sources.schedule_plan(None, berlin, now) is None


def test_changed_start_date_recounts_that_source(d, tmp_path, monkeypatch):
    mi = tmp_path / "mi"
    mi.mkdir()
    (mi / "progress.json").write_text(json.dumps({"telegram": {"done": 1, "left": 9, "counted": 100},
                                                  "whatsapp": {"done": 0, "left": 5, "counted": 100}}))
    monkeypatch.setenv("MEMORY_IMPORT_DIR", str(mi))
    put(d, telegram={"since": "2020-01-01"})
    before = {"sources": {"telegram": {"settings": {"since": None}}, "whatsapp": {"settings": {"since": None}}}}
    sources.recount_changed_since(before, sources.settings(d))
    p = json.loads((mi / "progress.json").read_text())
    assert p["telegram"]["counted"] is None and p["whatsapp"]["counted"] == 100


# ---------------------------------------------------------------------------- the connectors' sources

@pytest.fixture
def reg(d, tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps([
        {"id": "my-weather", "title": "My weather", "on": True, "memory_on": False, "namespace": "cx_my_weather",
         "source": "cx-my-weather", "kind": "custom"},
        {"id": "garmin", "title": "Garmin", "on": True, "memory_on": False, "namespace": "cx_garmin", "source": "garmin",
         "kind": "catalog"}]))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(path))
    return path


def test_the_registry_adds_a_source_per_connector_and_garmin_keeps_its_own(reg):
    sp = sources.spec()
    assert set(sp) - set(sources.static_spec()) == {"cx-my-weather"}
    mem = sp["cx-my-weather"]["memory"]
    assert (mem["job"], mem["namespaces"], mem["state"]) == ("connectors-feed", ("cx_my_weather",),
                                                              ("connectors-feeder-state-my-weather.json",))
    assert sp["garmin"]["backup"]["job"] == "garmin-sync" and sp["garmin"]["memory"]["job"] == "connectors-feed"
    assert sp["cx-my-weather"]["connector"] == {"id": "my-weather", "title": "My weather"}
    assert sources.known_namespace("cx_my_weather") and not sources.known_namespace("cx_nothing")


def test_a_connector_feeds_memory_only_when_the_owner_turns_it_on(d, reg):
    assert sources.allowed("memory", "cx-my-weather", d)[0] is False
    assert sources.allowed("memory", "garmin", d)[0] is False
    assert "Feeding into memory is off" in sources.allowed("memory", "cx-my-weather", d)[1]
    put(d, **{"cx-my-weather": {"memory": True}})
    assert sources.allowed("memory", "cx-my-weather", d) == (True, "")
    assert sources.settings(d)["telegram"]["memory"] is True            # the fixed sources keep theirs
    assert sources.settings(d)["cx-my-weather"]["since"] is None


def test_status_names_the_connectors_for_the_apps(d, reg):
    st = sources.status({}, d, 1_000_000)
    assert st["sources"]["cx-my-weather"]["connector"] == {"id": "my-weather", "title": "My weather"}
    assert st["sources"]["cx-my-weather"]["settings"]["memory"] is False
    assert st["sources"]["cx-my-weather"]["memory"]["job"] == "connectors-feed"
    assert "connector" not in st["sources"]["telegram"]


def test_a_connector_can_be_removed_from_memory_and_only_its_namespace_goes(d, reg, monkeypatch):
    assert sources.check_request({"id": "a" * 16, "source": "cx-my-weather", "action": "remove"}) is None
    assert sources.check_request({"id": "a" * 16, "source": "cx-unknown", "action": "remove"}) == "This source or action is not known here."
    prefixes, exact = sources.namespaces_of("cx-my-weather", {})
    assert prefixes == () and exact == ("cx_my_weather",)
    assert sources.check_request({"id": "a" * 16, "source": "other", "action": "remove",
                                  "namespaces": ["cx_my_weather"]}) == "This belongs to one of your sources: remove it from that source's own page."


def test_forgetting_a_deleted_connector_really_removes_its_memory(d, reg, monkeypatch, tmp_path):
    """connector.delete with data=forget: the registry no longer lists cx-my-gone, so the request carries its
    namespace and its feeder state file, and sources.py removes exactly those."""
    import connectors_registry as R
    monkeypatch.setattr(sources, "ROOT", tmp_path)
    monkeypatch.setattr(sources, "write_status", lambda s=None, d=None: {})
    rid = R.Sources(d).request_remove("cx-my-gone", "connector.delete", ["cx_my_gone"],
                                      ["connectors-feeder-state-my-gone.json"])
    req = json.loads((d / "requests" / f"{rid}.json").read_text())
    assert "cx-my-gone" not in sources.spec()                       # the registry forgot it
    assert sources.check_request(req) is None
    for bad in ({**req, "namespaces": ["cx_oura"]}, {**req, "namespaces": ["cx_my_gone", "wa_1"]},
                {**req, "state": ["gmail-feeder-state.json"]}, {**req, "source": "cx-my-gone-too"},
                {k: v for k, v in req.items() if k != "namespaces"}, {**req, "action": "feed-now"}):
        assert sources.check_request(bad), bad
    calls = []
    monkeypatch.setattr(sources, "delete_namespaces", lambda s, prefixes, exact, **kw: calls.append(("delete", prefixes, exact)) or 7)
    monkeypatch.setattr(sources, "move_state_aside", lambda s, pats: calls.append(("state", pats)) or ["x"])
    (d / "running").mkdir(exist_ok=True)
    (d / "running" / f"{rid}.json").write_text(json.dumps(req))
    assert sources.remove(rid, {}, d) == 0
    assert calls == [("delete", (), ("cx_my_gone",)), ("state", ("connectors-feeder-state-my-gone.json",))]
    res = json.loads((d / "results" / f"{rid}.json").read_text())
    assert res["state"] == "done" and "7 days removed from memory" in res["message"] and "backup is kept" not in res["message"]


FEED_ID = "f" * 16


def _asked_feed(d, monkeypatch, runs, progress):
    """A Feed now for Garmin asked at t=1000; `runs`: the job's last run at each tick; `progress`: memory-import's."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(sources.time, "time", lambda: clock["now"])
    monkeypatch.setattr(sources, "write_status", lambda s=None, d=None: {})
    monkeypatch.setattr(sources, "run_now", lambda job, s: (True, "started"))
    monkeypatch.setattr(sources, "manifest", lambda: {})
    it = iter(runs)
    monkeypatch.setattr(sources, "last_run", lambda name, job, s: next(it))
    monkeypatch.setattr(sources, "_progress", lambda s: progress["now"])
    monkeypatch.setattr(sources, "spec", lambda s=None: {"garmin": {"memory": {"job": "connectors-feed"}}})
    monkeypatch.setattr(sources, "is_connector", lambda source, listed=None: True)
    monkeypatch.setattr(sources, "allowed", lambda kind, source, d=None, now=None: (True, ""))
    (d / "requests").mkdir()
    (d / "requests" / f"{FEED_ID}.json").write_text(json.dumps({"id": FEED_ID, "source": "garmin", "action": "feed-now",
                                                                 "at": 990}))
    return clock


def _line(d):
    return json.loads((d / "results" / f"{FEED_ID}.json").read_text())


def test_feed_now_line_follows_the_real_run_queued_running_done_with_what_it_added(d, monkeypatch):
    progress = {"now": {"garmin": {"done": 4, "sent": 500.0}}}
    before = {"at": 900, "ok": True, "running": False, "started": 880, "ended": 900, "message": ""}
    running = {"at": 1060, "ok": True, "running": True, "started": 1060, "ended": 900, "message": ""}
    ended = {"at": 1200, "ok": True, "running": False, "started": 1060, "ended": 1200, "message": ""}
    clock = _asked_feed(d, monkeypatch, [before, running, ended], progress)
    sources.tick({}, d)
    assert _line(d)["state"] == "queued" and _line(d)["at"] == 990          # asked; the job has not begun
    clock["now"] = 1070
    sources.tick({}, d)
    assert _line(d)["state"] == "running" and _line(d)["since"] == 1060     # "Running since" the job's own start
    progress["now"] = {"garmin": {"done": 16, "sent": 1190.0}}
    clock["now"] = 1260
    sources.tick({}, d)
    line = _line(d)
    assert (line["state"], line["at"], line["since"]) == ("done", 1200, 1060)
    assert line["result"] == {"count": 12, "unit": "day"} and line["message"] == "Added 12 days."
    assert "reason" not in line
    assert not list((d / "following").glob("*.json"))


def test_the_requests_idempotency_key_stays_in_its_line_from_queued_to_done(d, monkeypatch):
    """The app that asked knows its own run by `actions[kind].key` (src/sources.js), so every line the host writes
    keeps the key the server wrote into the request; a request without one gets none."""
    progress = {"now": {"garmin": {"done": 4, "sent": 500.0}}}
    before = {"at": 900, "ok": True, "running": False, "started": 880, "ended": 900, "message": ""}
    running = {"at": 1060, "ok": True, "running": True, "started": 1060, "ended": 900, "message": ""}
    ended = {"at": 1200, "ok": True, "running": False, "started": 1060, "ended": 1200, "message": ""}
    clock = _asked_feed(d, monkeypatch, [before, running, ended], progress)
    key = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    asked = json.loads((d / "requests" / f"{FEED_ID}.json").read_text())
    (d / "requests" / f"{FEED_ID}.json").write_text(json.dumps({**asked, "key": key}))
    seen = []
    for now in (1000, 1070, 1260):
        clock["now"] = now
        sources.tick({}, d)
        seen.append((_line(d)["state"], _line(d).get("key")))
    assert seen == [("queued", key), ("running", key), ("done", key)]
    sources.result(d, {"id": "c" * 16, "source": "garmin", "action": "feed-now"}, "queued", "")
    assert "key" not in json.loads((d / "results" / f"{'c' * 16}.json").read_text())


def test_feed_now_that_sent_nothing_says_so_and_a_failed_run_says_why(d, monkeypatch):
    progress = {"now": {}}
    ended = {"at": 1001, "ok": True, "running": False, "started": 1000, "ended": 1001, "message": ""}
    _asked_feed(d, monkeypatch, [ended], progress)
    sources.tick({}, d)
    line = _line(d)
    assert (line["state"], line["result"], line["message"]) == ("done", {"count": 0, "unit": "day"}, "Nothing new.")


def test_feed_now_failed_run(d, monkeypatch):
    failed = {"at": 1005, "ok": False, "running": False, "started": 1000, "ended": 1005, "message": "ended with exit-code (status 1)"}
    _asked_feed(d, monkeypatch, [failed], {"now": {}})
    sources.tick({}, d)
    assert _line(d)["state"] == "failed" and _line(d)["reason"] == "ended with exit-code (status 1)"


def test_feed_now_whose_job_never_begins_fails_after_the_wait(d, monkeypatch):
    old = {"at": 900, "ok": True, "running": False, "started": 880, "ended": 900, "message": ""}
    clock = _asked_feed(d, monkeypatch, [old, old], {"now": {}})
    sources.tick({}, d)
    assert _line(d)["state"] == "queued"
    clock["now"] = 1000 + sources.FOLLOW_MAX_S + 1
    sources.tick({}, d)
    assert _line(d)["state"] == "failed" and _line(d)["reason"] == "It did not start. Try again."


def test_feed_now_of_a_source_without_its_own_count_reads_the_runs_result_line_else_says_unknown(d, monkeypatch, tmp_path):
    ended = {"at": 1001, "ok": True, "running": False, "started": 1000, "ended": 1001, "message": ""}
    _asked_feed(d, monkeypatch, [ended], {"now": {}})
    monkeypatch.setattr(sources, "fed_count", lambda source, s: None)          # a feeder that books nothing
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    sources.tick({}, d)
    assert _line(d)["result"] == {"count": None, "unit": "day"}               # unknown: never "nothing new"
    logs = tmp_path / "state" / "scheduler" / "logs"
    logs.mkdir(parents=True)
    (logs / "connectors-feed.log").write_text("[a] START connectors-feed\nRESULT 9 item\n[b] END connectors-feed\n")
    (d / "requests").mkdir(exist_ok=True)
    (d / "requests" / f"{FEED_ID}.json").write_text(json.dumps({"id": FEED_ID, "source": "garmin", "action": "feed-now", "at": 990}))
    monkeypatch.setattr(sources, "last_run", lambda name, job, s: ended)
    sources.tick({}, d)
    assert _line(d)["result"] == {"count": 9, "unit": "item"} and _line(d)["message"] == "Added 9 items."


def test_a_feeder_run_prints_what_all_its_passes_sent_and_nothing_when_one_did_not_say(tmp_path):
    guard = os.path.join(ROOT, "scripts", "feeder-guard.sh")
    out = tmp_path / "pass.out"

    def run(lines):
        out.write_text(lines)
        body = (f'cd {tmp_path}; mkdir -p scripts; printf "" > scripts/memory_import.py; . {guard}; feed_result_start day; '
                f'import_settle garmin {out} all; import_settle garmin - all')
        return subprocess.run(["bash", "-c", body], capture_output=True, text=True).stdout

    assert run("done: 12 episode(s) ingested (0 skipped)\n").splitlines()[-1] == "RESULT 12 day"
    assert "RESULT" not in run("it crashed\n")                    # a pass that did not say: the run's count is unknown


@pytest.mark.parametrize("wording", ["64-character", "64-digit"])     # today's import says the first; older logs the second
def test_a_phone_that_needs_its_own_key_is_read_from_the_import_log_in_either_wording(tmp_path, wording):
    (tmp_path / "daily-2026-12-07.log").write_text(
        "Backup: 15550100142 (2026-12-06 03:10)\n"
        f"ℹ️ WhatsApp import: not imported, owner must provide a {wording} backup key for: 15550100143\n")
    got = sources.whatsapp_backup({"WHATSAPP_DATA_DIR": str(tmp_path)}, {})
    assert got["phones"] == [{"phone": "…0142", "backupDate": "2026-12-06", "needsKey": False},
                             {"phone": "…0143", "backupDate": "", "needsKey": True}]


def test_the_import_says_what_the_log_reader_reads():
    text = open(os.path.join(ROOT, "scripts", "whatsapp-import.sh"), encoding="utf-8").read()
    line = next(x for x in text.splitlines() if "backup key for:" in x)
    assert "64-character backup key for:" in line
