# SPDX-License-Identifier: AGPL-3.0-only
"""The memory import's cap and status (scripts/memory_import.py) and the feeders' use of it (feeder-guard.sh)."""
import datetime as dt
import json
import os
import subprocess
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
import memory_import as mi  # noqa: E402

KEY = {"AI_PROVIDER": "anthropic-key", "GRAPH_LLM_PROVIDER": "anthropic", "GRAPH_LLM_MODEL": "claude-haiku-5-5",
       "MODULES": "suslik,telegram,gmail"}
SUB = {"AI_PROVIDER": "claude-subscription", "GRAPH_LLM_PROVIDER": "claude-subscription",
       "GRAPH_LLM_MODEL": "claude-haiku-5-5", "MODULES": "suslik,telegram"}
NOON = dt.datetime(2026, 11, 25, 12, 0).timestamp()          # local time, like the feeders' day


def test_the_cap_reads_dollars_a_day_or_month_and_a_share_of_the_week():
    assert mi.parse_cap("5/day") == {"usd": 5, "period": "day"}
    assert mi.parse_cap("40/month") == {"usd": 40, "period": "month"}
    assert mi.parse_cap("20%") == {"share": 0.2}
    for bad in ("", "0/day", "5/week", "5", "100%", "0%", "5.5/day", "$5/day", "1234567/day"):
        assert mi.parse_cap(bad) is None, bad


def test_the_cap_in_force_follows_the_kind_of_ai():
    assert mi.cap_of(KEY) == mi.DEFAULT_CAP
    assert mi.cap_of({**KEY, "MEMORY_IMPORT_CAP": "40/month"}) == {"usd": 40, "period": "month"}
    assert mi.cap_of({**KEY, "MEMORY_IMPORT_CAP": "20%"}) == mi.DEFAULT_CAP          # a share is not a key's cap
    assert mi.cap_of(SUB) == {"share": 0.2}
    assert mi.cap_of({**SUB, "MEMORY_IMPORT_CAP": "35%"}) == {"share": 0.35}
    assert mi.cap_of({**SUB, "SUBSCRIPTION_FEEDER_SHARE_7D": "0.1"}) == {"share": 0.1}


def test_the_monthly_limit_bounds_the_import_less_what_the_assistant_spent():
    wins = mi.windows({**KEY, "MEMORY_IMPORT_CAP": "5/day", "AI_MONTHLY_LIMIT_USD": "50"}, NOON, assistant_usd=30)
    assert wins == [("day:2026-11-25", 5.0, "cap"), ("month:2026-11", 10.0, "monthly-limit")]
    assert mi.windows({**KEY, "AI_MONTHLY_LIMIT_USD": "50"}, NOON, assistant_usd=45)[1][1] == 0.0
    assert mi.windows(SUB, NOON) == []                       # the subscription's own cap stops the feeders


def test_lanes_together_never_reserve_past_any_window(tmp_path):
    wins = [("day:2026-11-25", 1.0, "cap"), ("month:2026-11", 0.6, "monthly-limit")]
    grants = []

    def take():
        grants.append(mi.reserve(tmp_path, wins, 0.25)[0])
    threads = [threading.Thread(target=take) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert round(sum(grants), 4) == 0.6 and sorted(g for g in grants if g) == [0.1, 0.25, 0.25]
    assert mi.reserve(tmp_path, wins, 0.25) == (0.0, "monthly-limit")
    mi.settle(tmp_path, wins, 0.25, 0.05)                    # a pass spent less than it reserved: the rest is back
    assert mi.reserve(tmp_path, wins, 0.25)[0] == 0.2


def test_a_new_day_starts_from_zero_and_drops_the_old_one(tmp_path):
    mi.reserve(tmp_path, [("day:2026-11-24", 1.0, "cap")], 1.0)
    assert mi.reserve(tmp_path, [("day:2026-11-25", 1.0, "cap")], 0.5) == (0.5, None)
    assert set(json.loads((tmp_path / "ledger.json").read_text())["windows"]) == {"day:2026-11-25"}


def _progress(d, **sources):
    """done sent so far, then a count of what is left."""
    for src, (done, left) in sources.items():
        if done:
            mi.record(d, src, done=done, now=NOON - 3600)
        mi.record(d, src, left=left, now=NOON - 60)


def test_status_while_importing_on_an_api_key(tmp_path):
    _progress(tmp_path, telegram=(400, 1600), gmail=(0, 1000))
    s = mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON)
    assert s["state"] == "importing" and s["ai"] == "api-key" and s["cap"] == {"usd": 5, "period": "day"}
    assert s["sources"] == [{"id": "telegram", "total": 2000, "done": 400}, {"id": "gmail", "total": 1000, "done": 0}]
    assert s["episodes"] == {"total": 3000, "done": 400, "left": 2600}
    assert s["estimate"]["usd"] == 130.0                       # 2,600 x $0.05 (Claude Haiku's estimate)
    assert s["estimate"]["seconds"] == 26 * 86400              # $5 a day = 100 episodes a day
    assert s["paused_until"] is None and s["spent"] == {"usd": 0.0, "period": "day"}


def test_a_spent_cap_pauses_until_the_first_import_run_of_the_next_day(tmp_path):
    _progress(tmp_path, telegram=(100, 900))
    wins = mi.windows({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, NOON)
    mi.settle(tmp_path, wins, 5.0, 5.0)
    s = mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON)
    assert s["state"] == "paused" and s["paused_reason"] == "cap" and s["spent"]["usd"] == 5.0
    # tomorrow at 01:00, telegram-incremental's first run of the new day (config/jobs.toml), not at midnight
    assert s["paused_until"] == int(dt.datetime(2026, 11, 26, 1, 0).timestamp())


def test_the_monthly_limit_pauses_until_next_month(tmp_path):
    _progress(tmp_path, telegram=(100, 900))
    s_ = {**KEY, "MEMORY_IMPORT_CAP": "5/day", "AI_MONTHLY_LIMIT_USD": "10"}
    mi.settle(tmp_path, mi.windows(s_, NOON), 1.0, 1.0)
    s = mi.status(s_, tmp_path, NOON, assistant_usd=7.0)       # 0.8 x 10 - 7 = 1 left, all of it spent
    assert s["state"] == "paused" and s["paused_reason"] == "monthly-limit"
    assert dt.datetime.fromtimestamp(s["paused_until"]) >= dt.datetime(2026, 12, 1)


def test_a_subscription_says_no_time_until_it_has_measured_its_rate(tmp_path):
    _progress(tmp_path, telegram=(0, 5000))
    window = NOON + 3 * 86400
    s = mi.status(SUB, tmp_path, NOON, subcap={"window": window, "share": 0.01, "episodes": 5, "total": 0.3})
    assert s["state"] == "importing" and s["ai"] == "subscription" and s["cap"] == {"share": 0.2}
    assert s["estimate"] == {"seconds": None, "usd": None} and s["spent"] == {"share": 0.01}
    s = mi.status(SUB, tmp_path, NOON, subcap={"window": window, "share": 0.05, "episodes": 500, "total": 0.3})
    # 10,000 episodes a week, 20% of it = 2,000 a week: 5,000 take 2.5 weeks
    assert s["estimate"]["seconds"] == int(5000 / (2000 / 7) * 86400)


def test_a_subscription_at_its_share_is_paused_until_the_run_after_the_weekly_reset(tmp_path):
    _progress(tmp_path, telegram=(900, 4100))
    window = dt.datetime(2026, 11, 27, 19, 0).timestamp()
    s = mi.status(SUB, tmp_path, NOON, subcap={"window": window, "share": 0.2, "episodes": 900, "total": 0.5})
    assert s["state"] == "paused" and s["paused_reason"] == "subscription"
    # the reset is at 19:00; the feeders' next run after it is the 21:00 catch-up, not the next day's 13:00
    assert s["paused_until"] == int(dt.datetime(2026, 11, 27, 21, 0).timestamp())


def test_waiting_done_and_off(tmp_path):
    assert mi.status(KEY, tmp_path, NOON)["state"] == "waiting"              # nothing counted yet
    assert mi.status({**KEY, "MODULES": "suslik"}, tmp_path, NOON)["sources"] == []
    _progress(tmp_path, telegram=(2000, 0))
    s = mi.status(KEY, tmp_path, NOON)
    assert s["state"] == "done" and s["estimate"]["seconds"] == 0 and s["paused_until"] is None
    assert mi.status({**KEY, "GRAPH_STATE": "off-small-machine"}, tmp_path, NOON)["state"] == "off"


def test_sends_count_down_what_is_left_and_a_recount_replaces_it(tmp_path):
    mi.record(tmp_path, "telegram", left=100, now=NOON)
    e = mi.record(tmp_path, "telegram", done=30, now=NOON)
    assert (e["done"], e["left"]) == (30, 70)
    e = mi.record(tmp_path, "telegram", left=90, now=NOON)     # new days arrived meanwhile
    assert (e["done"], e["left"]) == (30, 90)


def test_a_count_says_what_is_in_the_graph_already_so_done_is_the_whole_history(tmp_path):
    # 26 Nov: a source fed before the import's books began showed "0 of 1,500" (and one with nothing left to send,
    # 0 of 0, read as "Counting…"): done counted only this import's sends, never what the graph already held.
    mi.record(tmp_path, "whatsapp", left=1500, in_graph=20000, now=NOON)
    mi.record(tmp_path, "telegram", left=0, in_graph=50000, now=NOON)
    s = mi.status({**SUB, "MODULES": "telegram,whatsapp"}, tmp_path, NOON)
    assert s["sources"] == [{"id": "telegram", "total": 50000, "done": 50000},
                            {"id": "whatsapp", "total": 21500, "done": 20000}]
    assert s["episodes"] == {"total": 71500, "done": 70000, "left": 1500} and s["state"] == "importing"
    e = mi.record(tmp_path, "whatsapp", done=52, now=NOON + 60)              # a pass: the bar moves at once
    assert (e["done"], e["left"]) == (20052, 1448)
    e = mi.record(tmp_path, "whatsapp", left=1470, in_graph=20060, now=NOON + 120)  # the recount after it wins
    assert (e["done"], e["left"], e["in_graph"]) == (20060, 1470, True)
    e = mi.record(tmp_path, "whatsapp", left=1400, now=NOON + 180)          # a count that does not say keeps done
    assert (e["done"], e["left"]) == (20060, 1400)


# ---------------------------------------------------------------------------- the wrappers' side

def _env(tmp_path, settings):
    (tmp_path / "instance.env").write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MEMORY_IMPORT", "AI_", "GRAPH_", "MODULES"))}
    return {**env, "MYBOT_INSTANCE_ENV": str(tmp_path / "instance.env"), "MEMORY_IMPORT_DIR": str(tmp_path / "mi"),
            "LOG": str(tmp_path / "log")}


def _guard(script, env):
    return subprocess.run(["bash", "-c", f". scripts/feeder-guard.sh\n{script}"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_a_pass_takes_whole_episodes_from_the_cap_and_books_what_it_sent(tmp_path):
    env = _env(tmp_path, {**KEY, "MEMORY_IMPORT_CAP": "1/day"})            # $1 at $0.05 = 20 episodes
    out = tmp_path / "pass.out"
    out.write_text("→ scan x\ndone: 12 episode(s) ingested (3 skipped)\n")
    r = _guard(f'import_reserve telegram 60; echo "got $IMPORT_GRANT"; import_settle telegram {out} "$IMPORT_GRANT"; '
               'import_reserve telegram 60; echo "then $IMPORT_GRANT"', env)
    assert r.stdout.split("\n")[:2] == ["got 20", "then 8"], r.stdout + r.stderr
    progress = json.loads((tmp_path / "mi" / "progress.json").read_text())
    assert progress["telegram"]["done"] == 12
    status = json.loads((tmp_path / "mi" / "status.json").read_text())
    assert status["spent"] == {"usd": 0.6, "period": "day"}


def test_a_pass_that_never_ran_gives_its_grant_back(tmp_path):
    env = _env(tmp_path, {**KEY, "MEMORY_IMPORT_CAP": "1/day"})
    r = _guard('import_reserve gmail 20; import_settle gmail - "$IMPORT_GRANT"; import_reserve gmail 20; '
               'echo "again $IMPORT_GRANT"', env)
    assert r.stdout.strip() == "again 20", r.stdout + r.stderr


def test_a_reached_cap_grants_nothing_and_says_why(tmp_path):
    env = _env(tmp_path, {**KEY, "MEMORY_IMPORT_CAP": "1/day"})
    r = _guard('import_reserve telegram 20; import_reserve telegram 20; echo "now $IMPORT_GRANT"', env)
    assert r.stdout.strip() == "now 0"
    assert "your import cap is reached" in (tmp_path / "log").read_text()


def test_a_subscription_or_a_broken_ledger_never_stops_the_feeders(tmp_path):
    r = _guard('import_reserve telegram 60; echo "$IMPORT_GRANT"', _env(tmp_path, SUB))
    assert r.stdout.strip() == "all"
    env = _env(tmp_path, {**KEY, "MEMORY_IMPORT_CAP": "1/day"})
    (tmp_path / "file").write_text("")
    env["MEMORY_IMPORT_DIR"] = str(tmp_path / "file" / "mi")            # cannot be made: the books fail
    r = _guard('import_reserve telegram 60; echo "$IMPORT_GRANT"', env)
    assert r.stdout.strip() == "all", r.stdout + r.stderr


@pytest.mark.parametrize("line,sent", [
    ("done: 17 episode(s) ingested (3 skipped)", 17),
    ("done: 0 episode(s) ingested (0 skipped); 1 chat(s) busy in another feeder", 0),
    ("aborted: stopped after 9 ingested / 1 skipped (sustained-failure circuit breaker)", 9),
])
def test_settle_reads_every_kind_of_end_line(tmp_path, line, sent):
    env = _env(tmp_path, {**KEY, "MEMORY_IMPORT_CAP": "100/day"})
    (tmp_path / "out").write_text(line + "\n")
    _guard(f'import_reserve telegram 40; import_settle telegram {tmp_path / "out"} "$IMPORT_GRANT"', env)
    progress = json.loads((tmp_path / "mi" / "progress.json").read_text())
    assert progress["telegram"]["done"] == sent
    spent = json.loads((tmp_path / "mi" / "ledger.json").read_text())["windows"]
    assert round(sum(w["spent"] for w in spent.values()), 4) == round(sent * 0.05, 4)


def test_the_owners_cap_from_the_app_wins_over_the_setups_and_is_read_every_time(tmp_path, monkeypatch):
    f = tmp_path / "owner-cap.json"
    monkeypatch.setenv("MEMORY_IMPORT_OWNER_CAP", str(f))
    assert mi.cap_of({**KEY, "MEMORY_IMPORT_CAP": "5/day"}) == {"usd": 5, "period": "day"}       # none set: the setup's
    f.write_text('{"cap": "40/month", "at": 1, "by": "app:Mac"}')
    assert mi.cap_of({**KEY, "MEMORY_IMPORT_CAP": "5/day"}) == {"usd": 40, "period": "month"}
    f.write_text('{"cap": "35%"}')
    assert mi.cap_of({**SUB, "MEMORY_IMPORT_CAP": "20%", "SUBSCRIPTION_FEEDER_SHARE_7D": "0.20"}) == {"share": 0.35}
    f.write_text("not json")
    assert mi.cap_of({**SUB, "MEMORY_IMPORT_CAP": "20%"}) == {"share": 0.2}                      # a broken file: the setup's


# ---------------------------------------------------------------------------- the connectors' episodes

def _registry(tmp_path, monkeypatch, entries):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(entries))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(path))


def _entry(cid, on, ns=None):
    return {"id": cid, "title": cid.title(), "on": True, "memory_on": on, "namespace": ns or "cx_" + cid.replace("-", "_"),
            "source": cid if cid == "garmin" else "cx-" + cid, "kind": "catalog"}


def test_connectors_with_memory_on_are_sources_of_the_import(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, [_entry("oura", True), _entry("my-weather", False), _entry("garmin", True),
                                      {"id": "../x", "title": "X", "namespace": "cx_x", "memory_on": True}, "junk"])
    s = {**KEY, "MODULES": "suslik,telegram"}
    assert mi.sources_on(s) == ["telegram", "cx-oura", "garmin"]          # off ones and bad entries are not sources
    assert mi.sources_on({**KEY, "MODULES": "telegram"}) == ["telegram"]   # the connectors come with the suslik module
    mi.record(tmp_path, "cx-oura", left=40, in_graph=10, now=NOON)
    mi.record(tmp_path, "cx-my-weather", left=99, now=NOON)               # counted before it was switched off: not shown
    st = mi.status(s, tmp_path, NOON)
    assert st["sources"] == [{"id": "cx-oura", "total": 50, "done": 10}]
    assert st["episodes"] == {"total": 50, "done": 10, "left": 40} and st["state"] == "importing"
    assert mi.job_of("cx-oura") == "connectors-feed" and mi.job_of("telegram") == "telegram-incremental"


def test_the_v2_registry_is_read_by_its_connectors_list_and_a_bare_list_is_v1(tmp_path, monkeypatch):
    """registry.json v2 is {v, extensions, connectors}; a server not yet updated still writes the bare v1 list."""
    entries = [_entry("oura", True), _entry("my-weather", False)]
    _registry(tmp_path, monkeypatch, {"v": 2, "extensions": [{"id": "graph", "on": True}], "connectors": entries})
    assert [e["id"] for e in mi.connector_registry()] == ["oura", "my-weather"]
    _registry(tmp_path, monkeypatch, entries)
    assert [e["id"] for e in mi.connector_registry()] == ["oura", "my-weather"]
    _registry(tmp_path, monkeypatch, {"v": 2, "connectors": "junk"})
    assert mi.connector_registry() == []


def test_a_connector_counts_toward_the_same_cap_and_pauses_with_it(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, [_entry("oura", True)])
    s = {**KEY, "MODULES": "suslik", "MEMORY_IMPORT_CAP": "1/day"}
    mi.record(tmp_path, "cx-oura", left=500, now=NOON)
    wins = mi.windows(s, NOON)
    assert mi.reserve(tmp_path, wins, 1.0)[0] == 1.0                      # the whole day's dollar taken...
    mi.settle(tmp_path, wins, 1.0, 1.0)                                   # ...and spent on connector episodes
    st = mi.status(s, tmp_path, NOON)
    assert st["state"] == "paused" and st["paused_reason"] == "cap" and st["sources"][0]["id"] == "cx-oura"


def test_the_connectors_command_lists_only_those_with_memory_on(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, [_entry("oura", True), _entry("my-weather", False), _entry("garmin", True)])
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "memory_import.py"), "connectors"],
                       capture_output=True, text=True, env=dict(os.environ, CONNECTORS_REGISTRY=str(tmp_path / "registry.json")))
    assert r.stdout.split("\n")[:-1] == ["oura cx-oura", "garmin garmin"], r.stderr


# ----------------------------------------------------------------------------- stalled, and the live view

def test_nothing_sent_for_a_day_with_work_left_and_no_pause_is_stalled_not_time_left(tmp_path):
    """2026-11-26 to 12-02 nothing went in while the apps said "about 2 days left"."""
    _progress(tmp_path, telegram=(400, 1600))                  # the last send: NOON - 1 h
    s = mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON + 23 * 3600)
    assert s["state"] == "importing" and s["stalled_since"] is None
    s = mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON + 25 * 3600)
    assert s["state"] == "stalled" and s["stalled_since"] == int(NOON - 3600)
    assert s["estimate"]["seconds"] is None and s["last_episode_at"] == int(NOON - 3600)
    # a pass sending right now is not a stall, whatever the ledger says
    live = {"sending": [{"source": "telegram", "passes": 1, "episodes": 3, "day": "2026-11-20"}],
            "last_episode_at": None}
    assert mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON + 25 * 3600, live_now=live)["state"] == "importing"


def test_a_pause_is_a_pause_not_a_stall(tmp_path):
    _progress(tmp_path, telegram=(900, 4100))
    window = NOON + 5 * 86400
    s = mi.status(SUB, tmp_path, NOON + 3 * 86400, subcap={"window": window, "share": 0.2, "episodes": 900, "total": 0.5})
    assert s["state"] == "paused" and s["stalled_since"] is None


def _lane(d, run, lines, mtime):
    f = d / "live" / run / "lane1.out"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes("".join(lines).encode())
    os.utime(f, (mtime, mtime))
    return f


def test_live_says_what_is_being_sent_with_counts_and_days_only(tmp_path):
    def ep(day):
        return f"  Someone (chat): ingested 1 (watermark -> 1 days)\n  · Telegram · Someone Private · {day}\n"

    f = _lane(tmp_path, "telegram.abc", ["→ scan Someone_Private\n", ep("2026-11-20")], NOON - 30)
    first = mi.live({}, tmp_path, NOON)                       # the first call takes the baseline
    assert first["per_hour"] == {"last_hour": 0, "last_day": 0.0}
    assert first["sending"] == [{"source": "telegram", "passes": 1, "episodes": 1, "day": "2026-11-20"}]
    f.write_bytes(f.read_bytes() + (ep("2026-11-21") + ep("2026-11-22")).encode())
    os.utime(f, (NOON + 50, NOON + 50))
    v = mi.live({}, tmp_path, NOON + 60)
    assert v["sending"] == [{"source": "telegram", "passes": 1, "episodes": 3, "day": "2026-11-22"}]
    assert v["per_hour"]["last_hour"] == 2 and v["last_episode_at"] == int(NOON + 50)
    assert "Someone" not in json.dumps(v) and "Someone" not in json.dumps(mi._load_json(tmp_path / "live.json"))
    # an hour later the pass ended: nothing is being sent, the day's rate stays
    later = mi.live({}, tmp_path, NOON + 2 * 3600)
    assert later["sending"] == [] and later["per_hour"] == {"last_hour": 0, "last_day": round(2 / 24, 1)}


def test_live_counts_confirmed_writes_only_and_drops_finished_shards(tmp_path):
    settings = {"DATA_DIR": str(tmp_path)}
    shard = tmp_path / "gmail" / "feed-shard-1.log"
    shard.parent.mkdir()
    attempt = "    · Gmail · Someone Private · 2026-11-20\n"

    def snapshot(text, t):
        shard.write_text(text)
        os.utime(shard, (t, t))
        return mi.live(settings, tmp_path, t)

    pending = snapshot(attempt, NOON)
    assert pending["sending"][0]["episodes"] == 0 and pending["last_episode_at"] is None
    failed = attempt + "    ! failed Someone Private: Timeout\n"
    stopped = snapshot(failed, NOON + 1)
    assert stopped["sending"] == [] and stopped["last_episode_at"] is None
    done = snapshot(failed + attempt + "done: 1 episode(s) ingested (1 skipped)\n", NOON + 2)
    assert done["sending"] == [] and done["per_hour"]["last_hour"] == 1
    assert done["last_episode_at"] == NOON + 2
    assert mi.live(settings, tmp_path, NOON + 3)["sending"] == []
    assert "Someone" not in (tmp_path / "live.json").read_text()


def test_live_aborted_pass_does_not_double_count_batches_or_refresh_last_write(tmp_path):
    batch = "  2026-11 Someone (chat, gid): ingested 2 of 3\n"
    _lane(tmp_path, "whatsapp.abc", [batch], NOON)
    mi.live({}, tmp_path, NOON)
    _lane(tmp_path, "whatsapp.abc", [batch, "  · Someone\n", "aborted: stopped after 2 ingested / 1 skipped\n"], NOON + 1)
    stopped = mi.live({}, tmp_path, NOON + 1)
    assert stopped["sending"] == [] and stopped["last_episode_at"] == NOON
    assert stopped["per_hour"]["last_hour"] == 0


def test_the_status_carries_the_live_view_and_the_next_run(tmp_path):
    _progress(tmp_path, telegram=(400, 1600))
    _lane(tmp_path, "telegram.abc", ["  · Telegram · X · 2026-11-20\n"], NOON - 30)
    mi.live({}, tmp_path, NOON)
    s = mi.status({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, NOON, live_now=mi.live_view(tmp_path, NOON))
    assert s["live"]["sending"][0]["source"] == "telegram"
    assert s["next_run"] == int(dt.datetime(2026, 11, 25, 13, 0).timestamp())
    assert mi.live_view(tmp_path, NOON + 600) is None           # the live job is not running: no live view


def test_a_run_left_behind_is_cleared_and_a_running_one_is_not(tmp_path):
    old = _lane(tmp_path, "telegram.old", ["  · Telegram · X · 2026-11-01\n"], NOON - 3 * 86400)
    os.utime(old.parent, (NOON - 3 * 86400, NOON - 3 * 86400))
    long_run = _lane(tmp_path, "whatsapp.long", ["  · WhatsApp · X · 2026-11-01\n"], NOON - 60)
    os.utime(long_run.parent, (NOON - 3 * 86400, NOON - 3 * 86400))    # started days ago, still writing
    mi.live({}, tmp_path, NOON)
    assert not old.parent.exists() and long_run.exists()


# ----------------------------------------------------------------------------- nonstop while there is backlog

def test_backlog_and_room_under_the_cap_go_on_at_once(tmp_path):
    """The owner: "why next run at 16? can't we run nonstop?"."""
    _progress(tmp_path, telegram=(400, 1600))
    d = mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=60,
                     subcap={"window": NOON + 3 * 86400, "share": 0.05, "total": 0.3})
    assert d["action"] == "continue" and d["until"] is None
    d = mi.next_pass({**KEY, "MEMORY_IMPORT_CAP": "5/day"}, tmp_path, "telegram", NOON, sent=None)
    assert d["action"] == "continue"                          # unknown count, the cap leaves room


def test_a_used_share_or_a_429_waits_until_the_cap_allows_not_a_fixed_time(tmp_path):
    _progress(tmp_path, telegram=(400, 1600))
    window = dt.datetime(2026, 11, 27, 19, 0).timestamp()
    d = mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=0, subcap={"window": window, "share": 0.2, "total": 0.5})
    assert d == {"action": "wait", "until": int(window), "why": "the feeders used 0.20 of the week (cap 0.20)"}
    d = mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=12,
                     subcap={"window": window, "share": 0.05, "total": 0.3, "backoff_until": NOON + 1800})
    assert d["action"] == "wait" and d["until"] == int(NOON + 1800) and "429" in d["why"]
    s_ = {**KEY, "MEMORY_IMPORT_CAP": "5/day"}
    mi.settle(tmp_path, mi.windows(s_, NOON), 5.0, 5.0)
    d = mi.next_pass(s_, tmp_path, "telegram", NOON, sent=100)
    assert d["action"] == "wait" and d["until"] == int(dt.datetime(2026, 11, 26).timestamp())


def test_caught_up_nothing_sent_off_or_held_ends_the_loop(tmp_path):
    room = {"window": NOON + 3 * 86400, "share": 0.05, "total": 0.3}
    _progress(tmp_path, telegram=(2000, 0))
    assert mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=5, subcap=room) == {
        "action": "idle", "until": None, "why": "caught up"}
    _progress(tmp_path, telegram=(400, 1600))
    assert mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=0, subcap=room)["action"] == "idle"
    assert mi.next_pass(SUB, tmp_path, "gmail", NOON, sent=5, subcap=room)["action"] == "idle"     # module off
    held = mi.next_pass(SUB, tmp_path, "telegram", NOON, sent=5, subcap=room, held="paused in the app")
    assert held == {"action": "idle", "until": None, "why": "paused in the app"}


def test_the_status_says_continuous_while_a_loop_goes_on_and_when_a_waiting_one_starts(tmp_path):
    _progress(tmp_path, telegram=(400, 1600))
    s_ = {**KEY, "MEMORY_IMPORT_CAP": "5/day"}
    mi.record_loop(tmp_path, "telegram", {"action": "continue", "until": None}, NOON - 60)
    s = mi.status(s_, tmp_path, NOON)
    assert s["continuous"] is True and s["next_run"] is None and s["state"] == "importing"
    # a loop that died hours ago is not "continuous": the fixed time comes back
    s = mi.status(s_, tmp_path, NOON + 4 * 3600)
    assert s["continuous"] is False and s["next_run"] == int(dt.datetime(2026, 11, 25, 17, 0).timestamp())
    # waiting for the cap: the next start is the moment it allows, not the next fixed time after it
    window = dt.datetime(2026, 11, 27, 19, 0).timestamp()
    mi.record_loop(tmp_path, "telegram", {"action": "wait", "until": int(window)}, NOON)
    s = mi.status(SUB, tmp_path, NOON, subcap={"window": window, "share": 0.2, "episodes": 900, "total": 0.5})
    assert s["state"] == "paused" and s["continuous"] is False
    assert s["paused_until"] == int(window) and s["next_run"] == int(window)
    resumed = mi.status(SUB, tmp_path, NOON, subcap={"window": window, "share": 0, "total": 0.1})
    assert resumed["state"] == "importing" and resumed["next_run"] == int(mi.next_run(SUB, NOON))
    mi.record_loop(tmp_path, "telegram", {"action": "idle", "until": None}, NOON)
    assert mi._load_json(tmp_path / "loop.json") == {}


def _again(tmp_path, answers, sent="7"):
    """feeder_again against a memory_import.py that answers `answers` in turn."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "answers").write_text("\n".join(answers) + "\n")
    (root / "scripts" / "memory_import.py").write_text(
        "import sys\nlines = open('answers').read().splitlines()\nprint(lines[0])\n"
        "open('answers', 'w').write('\\n'.join(lines[1:]) + '\\n')\nopen('asked', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")
    import shutil
    shutil.copy(os.path.join(ROOT, "scripts", "feeder-guard.sh"), root / "scripts")
    r = subprocess.run(["bash", "-c", ". scripts/feeder-guard.sh\nfeeder_again telegram " + sent +
                        ' && echo GO || echo "END $FEEDER_AGAIN_WHY"'], cwd=root, capture_output=True, text=True,
                       env=dict(os.environ, FEEDER_AGAIN_PAUSE_S="0", FEEDER_WAIT_POLL_S="0.1"), timeout=30)
    return r.stdout.strip(), (root / "asked").read_text().splitlines()


def test_the_loop_goes_on_waits_for_the_cap_or_ends(tmp_path):
    assert _again(tmp_path / "a", ["continue"])[0] == "GO"
    out, asked = _again(tmp_path / "b", ["wait 1 the subscription answered 429", "continue"])
    assert out == "GO" and asked == ["next --source telegram --sent 7", "next --source telegram --sent "]
    assert _again(tmp_path / "c", ["idle caught up"])[0] == "END caught up"
    out = _again(tmp_path / "d", ["garbage"])[0]
    assert out.startswith("END")


def test_feeder_sent_adds_up_what_the_passes_said(tmp_path):
    a, b, c = tmp_path / "a.out", tmp_path / "b.out", tmp_path / "c.out"
    a.write_text("x\ndone: 12 episode(s) ingested (3 skipped)\n")
    b.write_text("aborted: stopped after 5 ingested (circuit breaker)\n")
    c.write_text("no end line\n")
    r = _guard(f"feeder_sent {a} {b} {c}; echo; feeder_sent {c}; echo '|'", dict(os.environ))
    assert r.stdout.splitlines() == ["17", "|"]
