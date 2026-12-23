# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/anthropic_failover.py: the state machine (leave only on a confirmed limit, back on one 200, never during a
live call, no flapping) and whole switches on a scratch copy of the bot's files (docker, Anthropic and notifications
faked): order, pins, cooldown, backups, rollback, notifications."""
import datetime as dt
import json
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import anthropic_failover as af  # noqa: E402

SUB, KEY = af.SUBSCRIPTION, af.KEY
T0 = dt.datetime(2026, 11, 25, 18, 30, tzinfo=dt.timezone.utc).timestamp()   # :30 past, in every whole-hour zone
MIN = 60


def at(minute: int, hour: int = 19) -> float:
    return dt.datetime(2026, 11, 25, hour, minute, tzinfo=dt.timezone.utc).timestamp()


# ----------------------------------------------------------------------------- a scratch bot

def make_bot(tmp_path, order=SUB, usage=None):
    oc = tmp_path / "openclaw"
    (oc / "state").mkdir(parents=True)
    (oc / "agents" / "main" / "agent").mkdir(parents=True)
    (oc / "openclaw.json").write_text(json.dumps({
        "agents": {"defaults": {"model": {"primary": "anthropic/claude-sonnet-5"}}},
        "auth": {"profiles": {SUB: {"provider": "anthropic", "mode": "token"}, KEY: {"provider": "anthropic", "mode": "api_key"}},
                 "order": {"anthropic": [order]}}}, indent=2) + "\n")
    sdb = sqlite3.connect(oc / "state" / "openclaw.sqlite")
    sdb.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT, updated_at_ms INTEGER)")
    sdb.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?, 0)", (json.dumps({"version": 1, "profiles": {
        SUB: {"type": "token", "provider": "anthropic", "token": "sk-ant-oat-test"},
        KEY: {"type": "api_key", "provider": "anthropic", "key": "sk-ant-api-test"}}}),))
    sdb.execute("INSERT INTO config_machine_state VALUES ('authProfiles.state', ?, 0)",
                (json.dumps({"version": 1, "usageStats": usage or {SUB: {"errorCount": 0}, KEY: {"errorCount": 0}}}),))
    sdb.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY, name TEXT, job_json TEXT)")
    sdb.commit()
    sdb.close()
    adb = sqlite3.connect(oc / "agents" / "main" / "agent" / "openclaw-agent.sqlite")
    adb.execute("CREATE TABLE auth_profile_state (state_key TEXT PRIMARY KEY, state_json TEXT, updated_at INTEGER)")
    adb.execute("INSERT INTO auth_profile_state VALUES ('primary', ?, 0)", (json.dumps({"version": 1, "order": {"anthropic": [order]}}),))
    adb.execute("CREATE TABLE session_nodes (session_key TEXT PRIMARY KEY, entry_json TEXT)")
    sessions = {
        "auto-sub": {"authProfileOverride": SUB, "authProfileOverrideSource": "auto", "authProfileOverrideCompactionCount": 2},
        "nosource-sub": {"authProfileOverride": SUB},
        "user-sub": {"authProfileOverride": SUB, "authProfileOverrideSource": "user"},
        "auto-key": {"authProfileOverride": KEY, "authProfileOverrideSource": "auto"},
        "user-key": {"authProfileOverride": KEY, "authProfileOverrideSource": "user"},
        "nested-sub": {"x": [{"authProfileOverride": SUB, "authProfileOverrideSource": "auto"}], "label": "keep"},
        "plain": {"label": "no pin"},
    }
    for k, v in sessions.items():
        adb.execute("INSERT INTO session_nodes VALUES (?, ?)", (k, json.dumps(v)))
    adb.commit()
    adb.close()
    return af.Bot(str(oc))


def sessions(bot):
    db = sqlite3.connect(bot.agent_db)
    try:
        return {k: json.loads(v) for k, v in db.execute("SELECT session_key, entry_json FROM session_nodes")}
    finally:
        db.close()


def usage(bot, profile):
    return bot.usage(profile)


class FakeHost(af.Host):
    def __init__(self, bot, hook_file, codes=(), log="", live="clear"):
        super().__init__(bot, hook_file)
        self.codes = list(codes)
        self.log_text = log
        self.live = live
        self.running = True
        self.order_ok = True
        self.probes, self.notes, self.alerts, self.events, self.edits = [], [], [], [], []
        self.broken_jobs, self.broken_edits = set(), set()

    def probe(self, now):
        fake = self.test_code(now)
        code = fake or (self.codes.pop(0) if self.codes else "200")
        self.probes.append(code)
        return code

    def bot_log(self, since):
        text, self.log_text = self.log_text, ""
        return text

    def bot_running(self):
        return self.running

    def live_call(self):
        return self.live

    def stop_bot(self):
        self.events.append("stop")
        return True

    def start_bot(self):
        self.events.append("start")
        return True

    def order_set(self, profile):
        self.events.append(f"order {profile}")
        if not self.order_ok:
            return False, "Error: gateway is running"
        db = sqlite3.connect(self.bot.agent_db)
        db.execute("UPDATE auth_profile_state SET state_json = ? WHERE state_key = 'primary'",
                   (json.dumps({"version": 1, "order": {"anthropic": [profile]}}),))
        db.commit()
        db.close()
        return True, f"Auth profile order override: {profile}"

    def notify(self, title, body, dedupe):
        self.notes.append((title, body))
        return True

    def alert(self, text):
        self.alerts.append(text)
        return True

    def job_edit(self, job_id, model):
        """OpenClaw's `automations edit`: model@profile binds the job to the profile (source user), a plain model or
        --clear-model leaves the binding as it is."""
        self.edits.append((job_id[:8], model))
        if job_id in self.broken_jobs or (job_id, model) in self.broken_edits:
            return False, "Error: automation is blocked"
        db = sqlite3.connect(self.bot.state_db)
        d = json.loads(db.execute("SELECT job_json FROM cron_jobs WHERE job_id = ?", (job_id,)).fetchone()[0])
        if model:
            d["payload"]["model"] = model
            m, _, profile = model.rpartition("@")
            if m and profile:
                d["inferenceBinding"] = {"version": 1, "provider": "anthropic", "profileId": profile, "source": "user"}
        else:
            d["payload"].pop("model", None)
        db.execute("UPDATE cron_jobs SET job_json = ? WHERE job_id = ?", (json.dumps(d), job_id))
        db.commit()
        db.close()
        return True, ""


LIMIT_LOG = ("\x1b[90m2026-11-25T18:29:40.1+00:00\x1b[39m [agent/embedded] embedded run agent end: runId=r1 isError=true "
             "model=claude-sonnet-5 provider=anthropic error=⚠️ API rate limit reached. rawError=429 "
             '{"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed your account\'s rate limit."}}\n')


@pytest.fixture
def rig(tmp_path):
    def make(order=SUB, codes=(), log="", live="clear", usage=None):
        bot = make_bot(tmp_path, order, usage)
        state_dir = tmp_path / "state"
        host = FakeHost(bot, str(state_dir / "anthropic-failover.test-limit"), codes, log, live)
        fo = af.Failover(bot, host, str(state_dir))
        return fo, bot, host
    return make


def on_key(fo, since, last_probe=0.0):
    st = af.State(mode="key", since=since, last_probe=last_probe)
    st.save(fo.state_file)


# ----------------------------------------------------------------------------- the pure state machine

def test_two_429_in_a_row_confirm_the_limit():
    st = af.State(mode="subscription", since=T0)
    assert af.after_probe(st, T0, "429") is None and st.fails == 1
    assert af.after_probe(st, T0 + MIN, "429") == "key"


def test_a_200_between_429s_starts_over():
    st = af.State(mode="subscription", since=T0)
    for code in ("429", "200", "429", "200", "429"):
        assert af.after_probe(st, T0, code) is None
    assert st.fails == 1


def test_an_error_neither_confirms_nor_clears():
    st = af.State(mode="subscription", since=T0)
    af.after_probe(st, T0, "429")
    assert af.after_probe(st, T0, "err") is None and st.fails == 1
    assert af.after_probe(st, T0, "529") is None and st.fails == 1
    assert af.after_probe(st, T0, "429") == "key"


def test_on_the_key_one_200_returns_and_anything_else_drops_the_return():
    st = af.State(mode="key", since=T0)
    assert af.after_probe(st, T0, "429") is None
    assert af.after_probe(st, T0, "200") == "subscription"
    assert af.after_probe(st, T0, "err") is None


def test_subscription_probes_on_a_signal_while_confirming_and_routinely():
    st = af.State(mode="subscription", since=T0, last_probe=T0)
    assert af.probe_reason(st, T0 + MIN, None) is None
    assert af.probe_reason(st, T0 + MIN, "limit error") == "limit error"
    assert af.probe_reason(st, T0 + af.ROUTINE_PROBE, None) == "routine check"
    st.fails = 1
    assert af.probe_reason(st, T0 + MIN, None) == "confirming the limit"


@pytest.mark.parametrize("minute,due", [(59, True), (0, True), (1, True), (2, True), (5, True), (10, True), (55, True),
                                        (3, False), (7, False), (58, False), (31, False)])
def test_key_probe_schedule_every_5_minutes_and_around_the_hour(minute, due):
    since = at(0, 17)
    now = at(minute)
    st = af.State(mode="key", since=since, last_probe=now - MIN)
    assert (af.probe_reason(st, now, None) is not None) == due


def test_no_probe_before_the_minimum_time_on_the_key():
    since = at(55, 18)
    st = af.State(mode="key", since=since)
    for minute in (0, 1, 2, 4):                  # :00 to :04 — scheduled minutes, but under 10 min on the key
        assert af.probe_reason(st, at(minute), None) is None
    assert af.probe_reason(st, at(5), None) == "scheduled"


def test_first_probe_as_soon_as_the_minimum_time_is_over():
    since = at(3, 19) - af.MIN_ON_KEY            # 18:53: the minimum is over at 19:03, an unscheduled minute
    st = af.State(mode="key", since=since, last_probe=since)
    assert af.probe_reason(st, at(3), None) == "minimum time on the key is over"
    st.last_probe = at(3)
    assert af.probe_reason(st, at(4), None) is None


def test_a_pending_switch_probes_every_minute():
    st = af.State(mode="key", since=T0, pending="subscription", last_probe=T0)
    assert af.probe_reason(st, T0 + MIN, None)


# ----------------------------------------------------------------------------- signals

def test_limit_lines_find_anthropic_rate_limits_only():
    text = LIMIT_LOG + (
        "2026-11-25T18:29:41 [gateway] GitHub API rate limit reached. Pull request status may be out of date\n"
        "2026-11-25T18:29:42 [agents/session-maintenance] Optional session maintenance failed\n"
        "2026-11-25T18:29:43 [agent/embedded] embedded run agent end: isError=true provider=anthropic error=overloaded rawError=529\n"
        "2026-11-25T18:29:44 [agent/embedded] embedded run agent end: isError=true provider=openai rawError=429\n"
        "2026-11-25T18:29:45 [agent/embedded] embedded run agent end: isError=true provider=anthropic "
        'error=rate limited {"type":"error","error":{"type":"rate_limit_error"}}\n'
        "2026-11-25T18:29:46 [agent/embedded] embedded run agent end: isError=true provider=anthropic rawError=429\n")
    lines = af.limit_lines(text)
    assert len(lines) == 3
    assert "rate_limit_error" in lines[0] and "\x1b" not in lines[0]
    assert "rawError" not in lines[1]                    # the error type alone is enough
    assert lines[2].endswith("rawError=429")             # and so is the status


def test_usage_stats_signal():
    now = T0
    ms = now * 1000
    assert af.limit_in_usage({"cooldownReason": "rate_limit", "cooldownUntil": ms + 60_000}, now)
    assert not af.limit_in_usage({"cooldownReason": "rate_limit", "cooldownUntil": ms - 1}, now)
    assert not af.limit_in_usage({"cooldownReason": "timeout", "cooldownUntil": ms + 60_000}, now)
    assert af.limit_in_usage({"blockedReason": "subscription_limit", "blockedUntil": ms + 60_000}, now)
    assert af.limit_in_usage({"lastRateLimitAt": ms - 30_000}, now)
    assert not af.limit_in_usage({"lastRateLimitAt": ms - 30 * 60_000}, now)
    assert not af.limit_in_usage({"errorCount": 0}, now)


# ----------------------------------------------------------------------------- whole runs

def test_leaves_the_subscription_after_a_confirmed_limit(rig):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    fo.run(T0)                                           # first run: the log shows a 429, the probe agrees once
    st = fo.run(T0 + MIN)
    assert host.probes == ["429", "429"]
    assert st.mode == "key" and st.since == T0 + MIN and st.fails == 0 and not st.pending
    assert bot.order() == [KEY] and bot.agent_order() == [KEY]
    assert host.events == ["stop", f"order {KEY}", "start"]
    s = sessions(bot)
    assert s["auto-sub"] == {} and s["nosource-sub"] == {}                       # automatic pins gone
    assert s["nested-sub"] == {"x": [{}], "label": "keep"}
    assert s["user-sub"]["authProfileOverride"] == SUB                            # the owner's own pin stays
    assert s["auto-key"]["authProfileOverride"] == KEY and s["plain"] == {"label": "no pin"}
    (title, body), = host.notes
    assert title == "Claude subscription limit hit at 13:31"                      # OWNER_TZ of the fixture: New York
    assert body == f"Claude subscription limit hit at 13:31 — switched to {af.KEY_LABEL}; switching back automatically."
    backups = os.listdir(fo.backups)
    assert len(backups) == 1 and backups[0].endswith("-to-key")
    rows = json.load(open(os.path.join(fo.backups, backups[0], "rows.json")))
    assert {k for k, _ in rows["session_nodes"]} == {"auto-sub", "nosource-sub", "user-sub", "nested-sub"}


def test_one_429_never_leaves(rig):
    fo, bot, host = rig(codes=["429", "200"], log=LIMIT_LOG)
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "subscription" and st.fails == 0 and bot.order() == [SUB] and not host.events and not host.notes


def test_no_signal_no_probe_between_routine_checks(rig):
    fo, bot, host = rig()
    fo.run(T0)                                           # first run: a routine check
    for i in range(1, 10):
        fo.run(T0 + i * MIN)
    assert host.probes == ["200"]


def test_the_bots_cooldown_bookkeeping_is_a_signal(rig):
    ms = (T0 + 3600) * 1000
    fo, bot, host = rig(codes=["429", "429"], usage={SUB: {"cooldownReason": "rate_limit", "cooldownUntil": ms}})
    st = af.State(mode="subscription", since=T0 - 3600, last_probe=T0 - MIN, last_log_check=T0 - MIN)
    st.save(fo.state_file)
    fo.run(T0)
    assert host.probes == ["429"]


def test_held_during_a_live_call_then_switches(rig):
    fo, bot, host = rig(codes=["429", "429", "429", "429"], log=LIMIT_LOG, live="live")
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "subscription" and st.pending == "key" and not host.events and bot.order() == [SUB]
    st = fo.run(T0 + 2 * MIN)                            # still live: the switch waits, the probe repeats
    assert st.pending == "key" and not host.events and len(host.probes) == 3
    log = open(fo.log_file).read()
    assert log.count("held: a live call is in progress") == 1
    host.live = "clear"
    st = fo.run(T0 + 3 * MIN)
    assert st.mode == "key" and bot.order() == [KEY] and len(host.notes) == 1


def test_a_held_switch_is_dropped_when_the_subscription_recovers(rig):
    fo, bot, host = rig(codes=["429", "429", "200"], log=LIMIT_LOG, live="live")
    fo.run(T0)
    fo.run(T0 + MIN)
    host.live = "clear"
    st = fo.run(T0 + 2 * MIN)
    assert st.mode == "subscription" and not st.pending and not host.events


@pytest.mark.parametrize("live", ["unknown"])
def test_an_unknown_live_status_also_holds(rig, live):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG, live=live)
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.pending == "key" and not host.events


def test_never_starts_a_bot_that_is_not_running(rig):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    host.running = False
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.pending == "key" and not host.events and "the bot is not running" in open(fo.log_file).read()


def test_returns_to_the_subscription_on_one_200(rig):
    cooled = {SUB: {"errorCount": 3, "cooldownReason": "rate_limit", "cooldownUntil": (T0 + 86400) * 1000,
                    "failureCounts": {"rate_limit": 3}, "lastFailureAt": 1}, KEY: {"errorCount": 0}}
    fo, bot, host = rig(order=KEY, codes=["429", "200"], usage=cooled)
    on_key(fo, at(40, 18))
    fo.run(at(45, 18))                                   # :45, 5 min on the key: no probe yet
    assert host.probes == []
    fo.run(at(50, 18))                                   # 10 min: probe, still limited
    assert host.probes == ["429"]
    fo.run(at(51, 18))                                   # unscheduled minute
    assert host.probes == ["429"]
    st = fo.run(at(55, 18))
    assert host.probes == ["429", "200"]
    assert st.mode == "subscription" and bot.order() == [SUB] and bot.agent_order() == [SUB]
    assert st.last_log_check == at(55, 18)
    s = sessions(bot)
    assert s["auto-key"] == {} and s["user-key"]["authProfileOverride"] == KEY
    assert s["auto-sub"]["authProfileOverride"] == SUB                            # pins to where it goes are left
    u = usage(bot, SUB)
    assert "cooldownUntil" not in u and u["errorCount"] == 0 and "failureCounts" not in u and u["lastFailureAt"] == 1
    (title, body), = host.notes
    assert title == "Back on your subscription"
    assert body == f"Back on your Claude subscription at 13:55; {af.KEY_LABEL} is off for the bot again."


def test_back_within_two_minutes_of_the_hour(rig):
    fo, bot, host = rig(order=KEY, codes=["429", "429", "200"])
    on_key(fo, at(30, 18), last_probe=at(55, 18))
    for minute in (56, 57, 58):
        fo.run(at(minute, 18))
    assert host.probes == []
    fo.run(at(59, 18))
    fo.run(at(0, 19))
    st = fo.run(at(1, 19))
    assert host.probes == ["429", "429", "200"] and st.mode == "subscription"


def test_no_flapping(rig):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    fo.run(T0)
    fo.run(T0 + MIN)                                     # on the key from T0+1min
    host.codes = ["200"] * 20
    for i in range(2, 11):                               # a 200 is there at once, but 10 minutes on the key first
        st = fo.run(T0 + i * MIN)
        assert st.mode == "key", i
    st = fo.run(T0 + 11 * MIN)
    assert st.mode == "subscription"
    host.codes = ["429", "200"]
    host.log_text = LIMIT_LOG
    st = fo.run(T0 + 12 * MIN)                           # one 429 right after coming back: stays
    st = fo.run(T0 + 13 * MIN)
    assert st.mode == "subscription" and len(host.notes) == 2


def test_a_failed_switch_restores_everything_and_retries_later(rig):
    fo, bot, host = rig(codes=["429"] * 10, log=LIMIT_LOG)
    host.order_ok = False
    before_cfg = open(bot.config).read()
    before = sessions(bot)
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "subscription" and st.attempts == 1 and st.retry_at == T0 + 2 * MIN
    assert open(bot.config).read() == before_cfg and sessions(bot) == before and bot.agent_order() == [SUB]
    assert host.events == ["stop", f"order {KEY}", "start"]
    assert len(host.alerts) == 1 and not host.notes
    fo.run(T0 + 90)                                      # before retry_at: no second attempt
    assert host.events.count("stop") == 1
    host.order_ok = True
    st = fo.run(T0 + 3 * MIN)
    assert st.mode == "key" and st.attempts == 0 and len(host.alerts) == 1


def test_a_failure_after_the_order_is_set_rolls_the_order_back(rig, monkeypatch):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    monkeypatch.setattr(af, "clear_pins", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "subscription" and bot.order() == [SUB] and bot.agent_order() == [SUB]
    assert host.events[-1] == "start"


def test_adopts_an_order_changed_by_hand(rig):
    fo, bot, host = rig(order=KEY)
    af.State(mode="subscription", since=T0 - 3600, last_probe=T0, last_log_check=T0).save(fo.state_file)
    st = fo.run(T0 + MIN)
    assert st.mode == "key" and st.since == T0 + MIN and not host.events


def test_first_run_takes_the_mode_from_the_config(rig):
    fo, bot, host = rig(order=KEY)
    st = fo.run(T0)
    assert st.mode == "key" and st.since == T0 and host.probes == []


def test_without_a_key_profile_it_does_nothing(rig):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    db = sqlite3.connect(bot.state_db)
    db.execute("UPDATE config_machine_state SET value_json = ? WHERE state_key = 'authProfiles.store'",
               (json.dumps({"profiles": {SUB: {"token": "t"}}}),))
    db.commit()
    db.close()
    fo.run(T0)
    fo.run(T0 + MIN)
    assert not host.probes and not os.path.exists(fo.state_file)


def test_the_test_hook_runs_the_whole_cycle_marked_as_a_test(rig):
    fo, bot, host = rig(codes=["200"] * 10)
    os.makedirs(fo.state_dir, exist_ok=True)
    with open(fo.hook_file, "w") as f:
        f.write("429\n")
    os.utime(fo.hook_file, (T0, T0))
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "key" and st.test and host.probes == ["429", "429"]
    assert host.notes[0][0] == "[test] Claude subscription limit hit at 13:31"
    os.remove(fo.hook_file)
    st = fo.run(T0 + 11 * MIN)
    assert st.mode == "subscription" and not st.test
    assert host.notes[1][0] == "[test] Back on your subscription"


def test_a_stale_test_hook_is_ignored_and_removed(rig):
    fo, bot, host = rig()
    os.makedirs(fo.state_dir, exist_ok=True)
    with open(fo.hook_file, "w") as f:
        f.write("429")
    os.utime(fo.hook_file, (T0 - af.TEST_HOOK_MAX_AGE - 1,) * 2)
    fo.run(T0)
    assert host.probes == ["200"] and not os.path.exists(fo.hook_file)


def test_switch_by_hand_respects_the_live_call(rig):
    fo, bot, host = rig(live="live")
    assert fo.switch_by_hand("key", T0) == 1 and bot.order() == [SUB]
    host.live = "clear"
    assert fo.switch_by_hand("key", T0) == 0 and bot.order() == [KEY]
    assert fo.switch_by_hand("key", T0) == 0 and host.events.count("stop") == 1


def test_backups_are_pruned(tmp_path):
    root = tmp_path / "b"
    for i in range(af.KEEP_BACKUPS + 5):
        (root / f"2026112{i:02d}").mkdir(parents=True)
    af.prune_backups(str(root))
    left = sorted(os.listdir(root))
    assert len(left) == af.KEEP_BACKUPS and left[0] == "202611205"


def test_a_limit_in_the_bots_log_triggers_the_probe(rig):
    fo, bot, host = rig(codes=["429"])
    af.State(mode="subscription", since=T0 - 3600, last_probe=T0 - MIN, last_log_check=T0 - MIN).save(fo.state_file)
    fo.run(T0)
    assert host.probes == []                             # quiet log, recent probe: nothing
    host.log_text = LIMIT_LOG
    st = fo.run(T0 + MIN)
    assert host.probes == ["429"] and st.fails == 1
    assert "probe (limit error in the bot's log: " in open(fo.log_file).read()


def test_an_order_set_that_changed_nothing_is_a_failed_switch(rig, monkeypatch):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    monkeypatch.setattr(host, "order_set", lambda profile: (True, "Auth profile order override: (unchanged)"))
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "subscription" and st.attempts == 1 and bot.order() == [SUB]
    assert "after order set" in open(fo.log_file).read()


# ----------------------------------------------------------------------------- automations

def job(jid, model=None, profile=SUB, target="isolated", kind="agentTurn", **extra):
    d = {"id": jid, "name": f"job-{jid}", "agentId": "main", "sessionTarget": target, "payload": {"kind": kind, "message": "x"}}
    if model:
        d["payload"]["model"] = model
    if profile:
        d["inferenceBinding"] = {"version": 1, "provider": extra.pop("provider", "anthropic"), "profileId": profile, "source": "auto"}
    d.update(extra)
    return d


def add_jobs(bot, *jobs):
    db = sqlite3.connect(bot.state_db)
    for d in jobs:
        db.execute("INSERT INTO cron_jobs VALUES (?, ?, ?)", (d["id"], d["name"], json.dumps(d)))
    db.commit()
    db.close()


def jobs_now(bot):
    db = sqlite3.connect(bot.state_db)
    try:
        out = {}
        for jid, raw in db.execute("SELECT job_id, job_json FROM cron_jobs"):
            d = json.loads(raw)
            out[jid] = (d["payload"].get("model"), (d.get("inferenceBinding") or {}).get("profileId"))
        return out
    finally:
        db.close()


def add_session(bot, key, entry):
    db = sqlite3.connect(bot.agent_db)
    db.execute("INSERT INTO session_nodes VALUES (?, ?)", (key, json.dumps(entry)))
    db.commit()
    db.close()


OPUS, SONNET = "anthropic/claude-opus-5-5", "anthropic/claude-sonnet-5"


def J(jid, model=None, profile=SUB):
    return af.Job(jid, f"job-{jid}", model, profile, f"agent:main:cron:{jid}")


def test_plan_to_the_key_keeps_each_jobs_model():
    eff = lambda j: OPUS                                   # noqa: E731
    moves = {m.job.id: (m.want, m.edits) for m in af.plan_moves(
        [J("inherit"), J("plain", SONNET), J("pinned", f"{SONNET}@{SUB}"), J("there", None, KEY)], "key", {}, eff)}
    assert moves == {
        "inherit": (None, [f"{OPUS}@{KEY}", None]),          # pinned only to capture the account, then inherits again
        "plain": (SONNET, [f"{SONNET}@{KEY}", SONNET]),
        "pinned": (SONNET, [f"{SONNET}@{KEY}", SONNET]),
    }                                                       # a job already on the key is left alone


def test_plan_back_restores_the_recorded_model_exactly():
    eff = lambda j: OPUS                                   # noqa: E731
    records = {"inherit": None, "plain": SONNET, "pinned": f"{SONNET}@{SUB}", "done": SONNET, "half": SONNET}
    jobs = [J("inherit", None, KEY), J("plain", SONNET, KEY), J("pinned", SONNET, KEY),
            J("new-inherit", None, KEY), J("new-pinned", f"{OPUS}@{KEY}", KEY),
            J("done", SONNET, SUB), J("half", None, SUB)]
    moves = {m.job.id: (m.want, m.edits) for m in af.plan_moves(jobs, "subscription", records, eff)}
    assert moves == {
        "inherit": (None, [f"{OPUS}@{SUB}", None]),
        "plain": (SONNET, [f"{SONNET}@{SUB}", SONNET]),
        "pinned": (f"{SONNET}@{SUB}", [f"{SONNET}@{SUB}"]),
        "new-inherit": (None, [f"{OPUS}@{SUB}", None]),      # made while on the key: back, its model kept
        "new-pinned": (OPUS, [f"{OPUS}@{SUB}", OPUS]),
        "half": (SONNET, [SONNET]),                          # bound already, its model not restored yet
    }


def test_a_job_with_no_model_to_pin_is_a_failed_move():
    (m,) = af.plan_moves([J("x")], "key", {}, lambda j: "")
    assert m.edits == []


def test_strip_profile():
    assert af.strip_profile(f"{OPUS}@{SUB}") == OPUS
    assert af.strip_profile(OPUS) == OPUS
    assert af.strip_profile("anthropic/claude@x/y") == "anthropic/claude@x/y"


def test_which_jobs_move_and_where_they_run(rig):
    fo, bot, host = rig()
    add_jobs(bot, job("iso"), job("cur", target="current", sessionKey="agent:main:thread:7"),
             job("ses", target="session:agent:main:main:thread:9"),
             job("main", target="main"), job("cmd", kind="command"), job("evt", kind="systemEvent", profile=None),
             job("native", runtimeAuthority={"kind": "codex"}), job("codex", provider="openai-codex"),
             job("unbound", profile=None))
    got = {j.id: j.session for j in bot.jobs()}
    assert got == {"iso": "agent:main:cron:iso", "cur": "agent:main:thread:7", "ses": "agent:main:main:thread:9"}


def test_effective_model_session_override_then_last_run_then_agent_default(rig):
    fo, bot, host = rig()
    add_session(bot, "s-override", {"providerOverride": "anthropic", "modelOverride": "claude-opus-5-5",
                                    "modelProvider": "anthropic", "model": "claude-haiku-5-5"})
    add_session(bot, "s-ran", {"modelProvider": "anthropic", "model": "claude-sonnet-5-5"})
    add_session(bot, "s-other", {"modelProvider": "openai", "model": "gpt-6"})
    e = lambda s: bot.effective_model(af.Job("x", "x", None, SUB, s))      # noqa: E731
    assert e("s-override") == OPUS
    assert e("s-ran") == "anthropic/claude-sonnet-5-5"
    assert e("s-other") == SONNET and e("absent") == SONNET   # the agent default (openclaw.json)
    c = bot.read_config()
    c["agents"]["list"] = [{"id": "main", "model": {"primary": "anthropic/claude-haiku-5-5"}}]
    bot.write_config(c)
    assert e("absent") == "anthropic/claude-haiku-5-5"


def automations_rig(rig):
    fo, bot, host = rig(codes=["429", "429"], log=LIMIT_LOG)
    add_jobs(bot, job("a-inherit"), job("b-plain", SONNET), job("c-pinned", f"{SONNET}@{SUB}"),
             job("d-thread", target="session:agent:main:main:thread:9"), job("e-off", enabled=False),
             job("f-key", OPUS, KEY), job("g-cmd", kind="command", profile=None))
    add_session(bot, "agent:main:cron:a-inherit", {"modelProvider": "anthropic", "model": "claude-opus-5-5"})
    add_session(bot, "agent:main:main:thread:9", {"authProfileOverride": SUB, "authProfileOverrideSource": "auto",
                                                  "modelProvider": "anthropic", "model": "claude-sonnet-5"})
    af.State(mode="subscription", since=T0 - 3600, last_probe=T0 - MIN, jobs_mode="subscription").save(fo.state_file)
    return fo, bot, host


def test_a_switch_moves_every_agent_turn_job_and_back_restores_them_exactly(rig):
    fo, bot, host = automations_rig(rig)
    before = jobs_now(bot)
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "key" and st.jobs_mode == "key"
    now = jobs_now(bot)
    assert now["a-inherit"] == (None, KEY)                  # inherits again, on the key
    assert now["b-plain"] == (SONNET, KEY) and now["c-pinned"] == (SONNET, KEY)
    assert now["d-thread"] == (None, KEY) and now["e-off"] == (None, KEY)
    assert now["f-key"] == (OPUS, KEY) and now["g-cmd"] == before["g-cmd"]
    assert ("a-inheri", f"{OPUS}@{KEY}") in host.edits and ("d-thread", f"{SONNET}@{KEY}") in host.edits
    assert sessions(bot)["agent:main:main:thread:9"].get("authProfileOverride") is None   # its pin was cleared
    assert st.job_models == {"a-inherit": None, "b-plain": SONNET, "c-pinned": f"{SONNET}@{SUB}", "d-thread": None, "e-off": None}
    assert host.notes[0][1] == f"Claude subscription limit hit at 13:31 — switched to {af.KEY_LABEL} (5 automations too); switching back automatically."
    add_jobs(bot, job("h-made-on-key", None, KEY))
    st = fo.run(T0 + 11 * MIN)
    assert st.mode == "subscription" and st.jobs_mode == "subscription" and st.job_models == {}
    after = jobs_now(bot)
    for jid in ("a-inherit", "b-plain", "c-pinned", "d-thread", "e-off"):
        assert after[jid] == before[jid], jid               # exactly as it was, bound to the subscription
    assert after["f-key"] == (OPUS, SUB) and after["h-made-on-key"] == (None, SUB)
    assert host.notes[1][1] == f"Back on your Claude subscription at 13:41 (7 automations too); {af.KEY_LABEL} is off for the bot again."
    n = len(host.edits)
    fo.run(T0 + 12 * MIN)
    assert len(host.edits) == n                               # done: nothing more to edit


def test_a_job_that_cannot_move_is_named_retried_and_finally_alerted(rig):
    fo, bot, host = automations_rig(rig)
    host.broken_jobs = {"b-plain"}
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert st.mode == "key" and st.jobs_mode == "" and st.job_tries == 1
    assert host.notes[0][1].endswith("(4 automations too); switching back automatically. Not moved yet (1): job-b-plain; retrying.")
    assert jobs_now(bot)["a-inherit"] == (None, KEY)
    fo.run(T0 + 2 * MIN)
    assert not host.alerts
    st = fo.run(T0 + 3 * MIN)
    assert st.jobs_mode == "key" and host.alerts == ["1 automations could not be moved to the key: job-b-plain."]
    edits = len(host.edits)
    fo.run(T0 + 4 * MIN)
    assert len(host.edits) == edits                           # given up: no edit every minute


def test_a_retry_that_succeeds_needs_no_alert(rig):
    fo, bot, host = automations_rig(rig)
    host.broken_jobs = {"b-plain"}
    fo.run(T0)
    fo.run(T0 + MIN)
    host.broken_jobs = set()
    st = fo.run(T0 + 2 * MIN)
    assert st.jobs_mode == "key" and jobs_now(bot)["b-plain"] == (SONNET, KEY) and not host.alerts


def test_the_first_run_after_an_update_moves_jobs_left_on_the_other_profile(rig):
    fo, bot, host = rig(order=KEY)
    add_jobs(bot, job("left", None, SUB), job("moved-by-hand", f"{OPUS}@{KEY}", KEY))
    add_session(bot, "agent:main:cron:left", {"modelProvider": "anthropic", "model": "claude-opus-5-5"})
    af.State(mode="key", since=T0 - 3600, last_probe=T0, last_log_check=T0).save(fo.state_file)
    st = fo.run(T0 + MIN)
    assert st.jobs_mode == "key" and jobs_now(bot) == {"left": (None, KEY), "moved-by-hand": (f"{OPUS}@{KEY}", KEY)}
    assert st.job_models == {"left": None} and not host.notes and not host.events


def test_jobs_are_not_moved_while_the_bot_is_down(rig):
    fo, bot, host = rig(order=KEY)
    add_jobs(bot, job("left"))
    host.running = False
    af.State(mode="key", since=T0 - 3600, last_probe=T0, last_log_check=T0).save(fo.state_file)
    st = fo.run(T0 + MIN)
    assert st.jobs_mode == "" and not host.edits


def test_a_deliberate_binding_after_the_move_is_left_alone(rig):
    fo, bot, host = rig(order=KEY)
    af.State(mode="key", since=T0 - 3600, last_probe=T0, last_log_check=T0, jobs_mode="key").save(fo.state_file)
    add_jobs(bot, job("owner-chose-the-subscription", f"{OPUS}@{SUB}"))
    fo.run(T0 + MIN)
    assert not host.edits


def test_records_of_jobs_deleted_on_the_key_are_dropped(rig):
    fo, bot, host = rig(order=KEY, codes=["200"])
    af.State(mode="key", since=T0 - 3600, last_probe=T0 - 3600, jobs_mode="key",
             job_models={"gone": None}).save(fo.state_file)
    st = fo.run(at(0))
    assert st.mode == "subscription" and st.job_models == {}


def test_dry_run_lists_and_changes_nothing(rig, capsys):
    fo, bot, host = automations_rig(rig)
    before = jobs_now(bot)
    st = af.State(mode="key")
    fo.move_jobs(st, T0, dry_run=True)
    out = capsys.readouterr().out
    assert f"job-a-inherit (a-inheri): bound to {SUB}, model inherited -> --model {OPUS}@{KEY} then --clear-model" in out
    assert "5 of 6 agent-turn automations would move to the key" in out
    assert jobs_now(bot) == before and not host.edits and st.job_models == {} and st.jobs_mode == ""


def test_on_the_subscription_jobs_already_there_are_left_exactly_as_they_are(rig):
    fo, bot, host = rig()
    add_jobs(bot, job("pinned", f"{SONNET}@{SUB}"), job("plain", SONNET), job("inherit"), job("on-key", OPUS, KEY))
    af.State(mode="subscription", since=T0 - 3600, last_probe=T0, last_log_check=T0).save(fo.state_file)
    st = fo.run(T0 + MIN)
    assert st.jobs_mode == "subscription" and [e[0] for e in host.edits] == ["on-key", "on-key"]
    assert jobs_now(bot) == {"pinned": (f"{SONNET}@{SUB}", SUB), "plain": (SONNET, SUB), "inherit": (None, SUB),
                             "on-key": (OPUS, SUB)}


def test_a_half_done_move_is_finished_from_the_recorded_model(rig):
    fo, bot, host = automations_rig(rig)
    host.broken_edits = {("c-pinned", SONNET)}               # bound to the key, but its model not put back
    fo.run(T0)
    st = fo.run(T0 + MIN)
    assert jobs_now(bot)["c-pinned"] == (f"{SONNET}@{KEY}", KEY) and st.jobs_mode == ""
    assert host.notes[0][1].endswith("Not moved yet (1): job-c-pinned; retrying.")
    assert st.job_models["c-pinned"] == f"{SONNET}@{SUB}"
    host.broken_edits = set()
    st = fo.run(T0 + 2 * MIN)
    assert jobs_now(bot)["c-pinned"] == (SONNET, KEY) and st.jobs_mode == "key"
    assert st.job_models["c-pinned"] == f"{SONNET}@{SUB}"     # the original, not what the half-done move left
    st = fo.run(T0 + 12 * MIN)
    assert st.mode == "subscription" and jobs_now(bot)["c-pinned"] == (f"{SONNET}@{SUB}", SUB)


def test_a_failed_edit_stops_that_jobs_move(rig):
    fo, bot, host = automations_rig(rig)
    host.broken_edits = {("b-plain", f"{SONNET}@{KEY}")}
    fo.run(T0)
    fo.run(T0 + MIN)
    assert [m for j, m in host.edits if j == "b-plain"] == [f"{SONNET}@{KEY}"]   # no second edit after the first failed


# ----------------------------------------------------------------------------- the key's own health (billing)

BILLING_LOG = ("\x1b[90m2026-11-27T02:19:08.926+00:00\x1b[39m [agent/embedded] auth profile failure state updated: "
               "runId=r2 profile=sha256:154a23a3efe6 provider=anthropic reason=billing window=disabled reused=false\n")


class KeyHost(FakeHost):
    def __init__(self, *a, key_codes=(), **kw):
        super().__init__(*a, **kw)
        self.key_codes = list(key_codes)
        self.key_probes, self.reloads = [], 0

    def probe_key(self, now):
        code = self.key_codes.pop(0) if self.key_codes else "200"
        self.key_probes.append(code)
        detail = "invalid_request_error: Your credit balance is too low" if code == "400" else ""
        return code, detail, "org-1"

    def reload_bot(self):
        self.reloads += 1
        self.events.append("reload")
        return True


@pytest.fixture
def key_rig(tmp_path):
    def make(key_codes=(), log="", live="clear", usage=None):
        bot = make_bot(tmp_path, KEY, usage)
        state_dir = tmp_path / "state"
        host = KeyHost(bot, str(state_dir / "anthropic-failover.test-limit"), (), log, live, key_codes=key_codes)
        fo = af.Failover(bot, host, str(state_dir))
        on_key(fo, at(40, 18), last_probe=at(41, 18))
        return fo, bot, host
    return make


def disabled(until):
    return {SUB: {"errorCount": 0}, KEY: {"errorCount": 1, "disabledUntil": until * 1000, "disabledReason": "billing",
                                          "failureCounts": {"billing": 1}, "lastFailureAt": 7}}


def test_billing_until_reads_openclaws_disable_cooldown_and_block():
    now = T0
    assert af.billing_until({"disabledReason": "billing", "disabledUntil": (now + 600) * 1000}, now) == now + 600
    assert af.billing_until({"cooldownReason": "billing", "cooldownUntil": (now + 60) * 1000}, now) == now + 60
    assert af.billing_until({"disabledReason": "billing", "disabledUntil": (now - 1) * 1000}, now) == 0   # over
    assert af.billing_until({"cooldownReason": "rate_limit", "cooldownUntil": (now + 60) * 1000}, now) == 0
    assert af.billing_until({}, now) == 0


def test_billing_lines_find_anthropic_billing_classifications_only():
    assert len(af.billing_lines(BILLING_LOG)) == 1
    assert af.billing_lines(BILLING_LOG.replace("provider=anthropic", "provider=openai")) == []
    assert af.billing_lines(LIMIT_LOG) == []


def test_no_billing_signal_no_key_probe(key_rig):
    fo, bot, host = key_rig()
    fo.run(at(43, 18))
    assert host.key_probes == [] and not host.alerts


def test_a_working_key_gets_the_bots_billing_block_cleared_and_the_bot_restarted(key_rig):
    fo, bot, host = key_rig(key_codes=["200"], usage=disabled(at(52, 18)))
    st = fo.run(at(43, 18))
    assert host.key_probes == ["200"] and host.reloads == 1 and not host.alerts
    u = usage(bot, KEY)
    assert "disabledUntil" not in u and "disabledReason" not in u and u["errorCount"] == 0 and u["lastFailureAt"] == 7
    assert st.key_reload == at(43, 18) and "billing block on it cleared" in open(fo.log_file).read()
    fo.run(at(44, 18))                                   # nothing left: no more probes
    assert host.key_probes == ["200"]


def test_a_block_about_to_end_is_cleared_without_a_restart(key_rig):
    fo, bot, host = key_rig(key_codes=["200"], usage=disabled(at(43, 18) + 60))
    fo.run(at(43, 18))
    assert host.reloads == 0 and "disabledUntil" not in usage(bot, KEY)


def test_no_restart_during_a_live_call_or_twice_in_half_an_hour(key_rig):
    fo, bot, host = key_rig(key_codes=["200"], usage=disabled(at(55, 18)), live="live")
    fo.run(at(43, 18))
    assert host.reloads == 0 and "disabledUntil" not in usage(bot, KEY)
    st = af.State.load(fo.state_file)
    st.key_reload = at(30, 18)
    st.save(fo.state_file)
    host.live = "clear"
    with sqlite3.connect(bot.state_db) as db:
        db.execute("UPDATE config_machine_state SET value_json = ? WHERE state_key = 'authProfiles.state'",
                   (json.dumps({"version": 1, "usageStats": disabled(at(58, 18))}),))
    fo.run(at(44, 18))
    assert host.reloads == 0 and "less than 30 min ago" in open(fo.log_file).read()


def test_a_refused_key_alerts_the_owner_once_and_the_recovery_once(key_rig):
    fo, bot, host = key_rig(key_codes=["400", "400", "400", "200"], log=BILLING_LOG, usage=disabled(at(53, 18)))
    st = fo.run(at(43, 18))
    assert host.key_probes == ["400"] and st.key_alerted == at(43, 18)
    (alert,) = host.alerts
    assert "HTTP 400" in alert and "credit balance is too low" in alert and "org-1" in alert
    assert "disabledUntil" in usage(bot, KEY)                    # refused: the bot's block stays
    fo.run(at(44, 18))
    fo.run(at(45, 18))
    assert host.key_probes == ["400", "400", "400"] and len(host.alerts) == 1
    st = fo.run(at(46, 18))
    assert host.key_probes[-1] == "200" and st.key_alerted == 0 and "disabledUntil" not in usage(bot, KEY)
    assert len(host.alerts) == 2 and "works again" in host.alerts[1]


def test_a_billing_line_in_the_log_alone_triggers_the_probe(key_rig):
    fo, bot, host = key_rig(key_codes=["200"], log=BILLING_LOG)
    fo.run(at(43, 18))
    assert host.key_probes == ["200"] and host.reloads == 0 and not host.alerts


@pytest.mark.parametrize("code", ["429", "529", "err"])
def test_transient_key_answers_neither_alert_nor_clear(key_rig, code):
    fo, bot, host = key_rig(key_codes=[code], usage=disabled(at(55, 18)))
    fo.run(at(43, 18))
    assert host.key_probes == [code] and not host.alerts and "disabledUntil" in usage(bot, KEY)


def test_the_key_is_not_watched_on_the_subscription(rig):
    fo, bot, host = rig(usage=disabled(T0 + 600))
    host.probe_key = lambda now: pytest.fail("the key was probed on the subscription")
    fo.run(T0)


# ----------------------------------------------------------------------------- opt-in

@pytest.mark.parametrize("value, acts", [("", False), ("off", False), ("1", False), ("on", True), ("ON", True)])
def test_the_timers_run_acts_only_with_anthropic_failover_on(tmp_path, monkeypatch, value, acts):
    """Off by default: an install without both a subscription and a key never has its bot touched."""
    ran = []

    class Probe(af.Failover):
        def __init__(self):
            self.state_dir = str(tmp_path)
            self.lock_file = str(tmp_path / "anthropic-failover.lock")

        def run(self):
            ran.append(True)

    monkeypatch.setattr(af, "Failover", Probe)
    monkeypatch.setattr(af.settings, "get", lambda k, d=None: value if k == "ANTHROPIC_FAILOVER" else d)
    assert af.main(["run"]) == 0
    assert ran == ([True] if acts else [])


@pytest.mark.parametrize("states,expected", [
    (["starting"] * 50 + ["unhealthy"] * 14 + ["healthy"], True),
    (["running"], True),
    (["exited"], False),
    (["dead"], False),
    (["starting"] * 120, False),
    (["unhealthy"] * 120, False),
])
def test_account_switch_waits_for_gateway_startup(monkeypatch, states, expected):
    ticks = [0]
    pending = iter(states)

    def fake_docker(argv, timeout):
        assert argv[0] == "docker"
        if argv[1] == "start":
            return af.subprocess.CompletedProcess(argv, 0)
        assert argv[1] == "inspect"
        return af.subprocess.CompletedProcess(argv, 0, stdout=next(pending))

    monkeypatch.setattr(af, "sh", fake_docker)
    monkeypatch.setattr(af.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(af.time, "sleep", lambda delay: ticks.__setitem__(0, ticks[0] + delay))
    assert af.Host(None, "").start_bot() is expected
    assert not list(pending)
