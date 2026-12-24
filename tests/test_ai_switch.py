# SPDX-License-Identifier: AGPL-3.0-only
"""Global selection, owner isolation, actual Unix socket and offline rollback."""
import json
from pathlib import Path
import socketserver
import sqlite3
import sys
import tempfile
import threading
from unittest.mock import Mock

import pytest

from test_anthropic_failover import FakeHost, make_bot, sessions, KEY, SUB

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "graphiti-feeder"))
import ai_route
import ai_switch as ai
import ai_worker


@pytest.fixture
def tmp_path():
    """Short: a Unix socket's path holds 107 bytes, and a CI runner's own temporary directory can be longer."""
    with tempfile.TemporaryDirectory(prefix="ai", dir="/tmp") as d:
        yield Path(d)


@pytest.mark.parametrize("mode,provider,kind,runtime", [
    ("codex", "openai", "oauth", "codex"), ("claude", "anthropic", "token", "openclaw"),
    ("codex-key", "openai", "api_key", "openclaw"), ("claude-key", "anthropic", "api_key", "openclaw"),
])
def test_one_account_everywhere(mode, provider, kind, runtime):
    profiles = {f"{p}:{k}": {"provider": p, "type": k} for p in ("openai", "anthropic")
                for k in ("oauth", "token", "api_key")}
    profile = ai.choose_profile(profiles, mode)
    assert profile == provider + ":" + kind
    original = json.loads((ROOT / "openclaw/openclaw.template.json").read_text())
    original["agents"]["entries"]["main"]["model"] = "old"
    cfg = ai.configure(original, mode, profile)
    settings = ai.settings_for(mode)
    model = settings["BOT_MODEL"]
    assert cfg["auth"]["order"][provider] == [profile]
    defaults = cfg["agents"]["defaults"]
    assert defaults["models"][model]["agentRuntime"]["id"] == runtime
    assert defaults["model"] == {"primary": model, "fallbacks": []}
    assert defaults["subagents"]["model"] == defaults["utilityModel"] == model
    assert all(agent["model"] == model for agent in cfg["agents"]["entries"].values())
    assert original["agents"]["entries"]["main"]["model"] == "old"
    assert settings["ANTHROPIC_FAILOVER"] == "off"
    # the memory's feeders: on the subscription the cheap Claude model, whatever the assistant answers with
    for key in ("GRAPH_LLM_MODEL", "GRAPH_MCP_LLM_MODEL", "INC_LLM_MODEL"):
        assert settings[key] == (ai.installer.GRAPH_ANTHROPIC_MODEL if mode == "claude" else model.split("/")[1])
    for key in ("MEMORY_CONSOLIDATE_MODEL", "PAST_PLANS_MODEL", "PROACTIVE_MODEL", "SUSLIK_NAMING_MODEL"):
        assert settings[key] == model.split("/")[1]
    assert settings["GRAPH_LLM_PROVIDER"] == ("claude-subscription" if mode == "claude" else "gateway")
    assert not ai.installer.ai_plan(settings["AI_PROVIDER"], {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"},
                                    settings)["settings"].get("BOT_MODEL")


def test_astra_uses_subscription_transport_without_changing_api_key_route():
    other = {"id": "gpt-5.5", "name": "API", "api": "openai-responses"}
    original = {"agents": {"defaults": {}}, "plugins": {"entries": {}},
                "models": {"providers": {"openai": {"models": [other]}}}}
    switched = ai.configure(original, "codex", "openai:subscription")
    repeated = ai.configure(switched, "codex", "openai:subscription")
    provider = repeated["models"]["providers"]["openai"]
    assert provider.keys() == {"models"}
    key, astra = provider["models"]
    assert key == other
    assert astra["id"] == "gpt-6.3-astra"
    assert astra["api"] == "openai-chatgpt-responses"
    assert astra["baseUrl"] == "https://chatgpt.com/backend-api/codex"
    assert original["models"]["providers"]["openai"]["models"] == [other]
    restored = ai.configure(repeated, "codex-key", "openai:key")
    assert restored["agents"]["defaults"]["model"]["primary"] == "openai/gpt-5.5"
    assert restored["models"] == repeated["models"]


def test_modern_codex_uses_native_catalog_and_checks_the_profile(monkeypatch):
    cfg = ai.configure({"agents": {"defaults": {}}, "meta": {"lastTouchedVersion": "2026.12.18"}}, "codex", "openai:subscription")
    assert "providers" not in cfg.get("models", {})
    route = ai.worker_route("codex", "openai:subscription")
    assert cfg["agents"]["defaults"]["models"][route["model"]]["agentRuntime"]["id"] == "codex"
    assert route["runtime"] == "openclaw"
    result = dict(text="READY", model=route["model"], runtime="openclaw", profileHash=route["profileHash"])
    process = Mock(stdout=json.dumps(result))
    monkeypatch.setattr(ai_worker.subprocess, "run", Mock(return_value=process))
    answer = ai_worker.call("gateway", route, "prompt")
    assert answer["text"] == "READY" and "profileHash" not in answer
    for changes in (dict(profileHash=None), dict(profileHash=ai.worker_route("codex", "other")["profileHash"]),
                    dict(runtime="codex"), dict(model="openai/gpt-5.5")):
        process.stdout = json.dumps({**result, **changes})
        with pytest.raises(ValueError):
            ai_worker.call("gateway", route, "prompt")


def test_wrong_or_ambiguous_account():
    profiles = {"a": {"provider": "openai", "type": "api_key"}}
    assert ai.choose_profile(profiles, "codex") is None
    profiles["b"] = profiles["a"]
    with pytest.raises(ValueError):
        ai.choose_profile(profiles, "codex-key")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)
    cfg = bot.read_config()
    cfg["agents"]["entries"] = {"main": {"model": "anthropic/claude-sonnet-5"}}
    bot.write_config(cfg)
    with sqlite3.connect(bot.state_db) as db:
        doc = {"id": "job", "payload": {"kind": "agentTurn"}, "inferenceBinding": {"profileId": SUB}}
        db.execute("INSERT INTO cron_jobs VALUES ('job','example',?)", (json.dumps(doc),))
    fake = FakeHost(bot, "")
    monkeypatch.setattr(ai.host, "Bot", lambda: bot)
    monkeypatch.setattr(ai.host, "Host", lambda *args: fake)
    monkeypatch.setattr(ai.host.settings, "get", lambda *a: "")
    monkeypatch.setattr(ai, "SETTINGS", tmp_path / "instance.env")
    monkeypatch.setattr(ai, "BACKUPS", tmp_path / "backups")
    monkeypatch.setattr(ai, "SELECTION", tmp_path / "selected-ai.json")
    ai.SETTINGS.write_text("OTHER=keep\n")
    for name in ("active_services", "check_services", "check_worker", "reload_services", "offline"):
        monkeypatch.setattr(ai, name, Mock(return_value=[]))
    ai.offline.side_effect = lambda *a: fake.order_set(a[-1]) if "order" in a else None
    monkeypatch.setattr(ai_worker, "call", Mock(return_value={"text": "SUSLIK_READY"}))
    return bot, fake


def test_switch_including_inherited_jobs(rig):
    bot, fake = rig
    ai.switch("claude-key")
    assert list(ai.jobs(bot)) == [("job", ai.plan("claude-key")["model"] + "@" + KEY, KEY)]
    assert "Override" not in json.dumps(sessions(bot))
    assert sessions(bot)["nested-sub"]["label"] == "keep"
    assert "OTHER=keep" in ai.SETTINGS.read_text()
    assert json.loads(ai.SELECTION.read_text())["mode"] == "claude-key"
    assert fake.events == ["stop", "order " + KEY, "start"]


@pytest.mark.parametrize("point", ["register", "account", "probe", "reload"])
def test_failed_switch_restores_settings_and_jobs(rig, monkeypatch, point):
    bot, fake = rig
    before = sessions(bot), bot.read_config(), list(ai.jobs(bot))
    ai.SELECTION.write_text('{"mode":"claude"}')
    if point == "register":
        monkeypatch.setattr(ai, "register", Mock(side_effect=RuntimeError("login")))
    elif point == "account":
        ai.offline.side_effect = None
    elif point == "probe":
        ai_worker.call.return_value = {"text": "not ready"}
    else:
        ai.reload_services.side_effect = [RuntimeError("reload"), None]
    with pytest.raises(RuntimeError):
        ai.switch("claude-key")
    assert (sessions(bot), bot.read_config(), list(ai.jobs(bot))) == before
    assert ai.SETTINGS.read_text() == "OTHER=keep\n"
    assert json.loads(ai.SELECTION.read_text())["mode"] == "claude"
    assert fake.events[-1] == "start"


def test_readiness_checked_before_downtime(rig):
    _, fake = rig
    fake.live = "live"
    with pytest.raises(RuntimeError):
        ai.switch("codex")
    assert not fake.events


def test_private_socket_rejects_stale_request(tmp_path, monkeypatch):
    state = tmp_path
    tmp_path = state / "selected-ai"
    tmp_path.mkdir()
    monkeypatch.setattr(ai, "STATE", tmp_path)
    route = dict(ai.plan("codex"), generation="new")
    path = tmp_path / "selected-ai.json"
    path.write_text(json.dumps(route))
    handler = Mock(return_value=dict(route, text='{"ok":true}'))
    monkeypatch.setattr(ai_worker, "call", handler)
    with socketserver.ThreadingUnixStreamServer(str(tmp_path / "selected-ai.sock"), ai_worker.Worker) as server:
        server.container, server.paused_until = "gateway", 0
        server.lock_path, server.route = tmp_path / "lock", path
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            ai.check_worker()
            assert ai_route.complete(state, "return JSON", "sample")["text"] == '{"ok":true}'
            server.route = tmp_path / "changed"
            server.route.write_text(json.dumps(dict(route, generation="next")))
            with pytest.raises(RuntimeError):
                ai_route.complete(state, "return JSON", "sample")
            handler.assert_called_once()
        finally:
            server.shutdown()
            thread.join()


def test_existing_codex_signin_reused(monkeypatch):
    bot = Mock()
    bot.profiles.return_value = {"openai:existing": {"provider": "openai", "type": "oauth"}}
    run = Mock()
    monkeypatch.setattr(ai.subprocess, "run", run)
    assert ai.register(bot, "codex") == "openai:existing"
    run.assert_not_called()


def test_refuse_an_old_image_before_stopping(rig):
    _, fake = rig
    ai.check_services.side_effect = RuntimeError("old build")
    with pytest.raises(RuntimeError, match="old build"):
        ai.switch("claude-key")
    assert not fake.events


def test_job_with_no_restorable_binding_blocks_switch(rig):
    bot, fake = rig
    with sqlite3.connect(bot.state_db) as db:
        doc = {"id": "job", "payload": {"kind": "agentTurn"}}
        db.execute("UPDATE cron_jobs SET job_json=?", (json.dumps(doc),))
    with pytest.raises(ValueError, match="restorable"):
        ai.switch("claude-key")
    assert not fake.events


def test_scheduled_job_in_flight(rig):
    bot, fake = rig
    with sqlite3.connect(bot.state_db) as db:
        db.execute("""UPDATE cron_jobs SET job_json=json_set(job_json,'$.state.runningAtMs',123)""")
    with pytest.raises(RuntimeError, match="scheduled"):
        ai.switch("claude")
    ai.offline.assert_not_called()


def test_control_tickets_isolate_signin_and_serialize_switches(monkeypatch):
    import ai_control as control
    api = control.Control()
    def open_session():
        key = api.request(dict(action="issue"))["ticket"]
        ticket = api.request(dict(action="open", ticket=key))["ticket"]
        assert api.request(dict(action="open", ticket=key))["error"] == "expired"
        assert api.request(dict(action="status", ticket=key))["error"] == "expired"
        return ticket

    first, second = open_session(), open_session()
    monkeypatch.setattr(control, "accounts", lambda: dict(ready=["claude"], selected=None))
    change = Mock()
    monkeypatch.setattr(control, "select", change)
    started, finish = threading.Event(), threading.Event()

    def pair(publish):
        publish("TEST-CODE")
        started.set()
        finish.wait(3)
    monkeypatch.setattr(control, "pair", pair)
    assert api.request(dict(action="use", ticket=first, mode="codex"))["error"] == "unavailable"
    assert api.request(dict(action="connect", ticket=first))["busy"] == "connect"
    assert started.wait(2)
    assert api.request(dict(action="status", ticket=first))["code"] == "TEST-CODE"
    assert api.request(dict(action="use", ticket=second, mode="claude")) == dict(busy="connect", code=None)
    finish.set()
    for _ in range(100):
        if not api.busy:
            break
        threading.Event().wait(.01)
    assert api.request(dict(action="status", ticket=first))["result"] == "connected"
    change.assert_not_called()
    api.sessions[first]["until"] = 0
    assert api.request(dict(action="use", ticket=first, mode="claude"))["error"] == "expired"


def test_circle_opt_in_order_skip_and_wrap(tmp_path, monkeypatch):
    import ai_circle as c
    monkeypatch.setattr(c, "FILE", tmp_path / "rule.json")
    assert not c.read()["enabled"]
    state = dict(ready=list(ai.MODES), selected="claude")
    rule = dict(order=["codex", "claude", "codex-key"], enabled=True, limits=True, outages=False, paid=False)
    assert not c.save(rule, state)
    rule["paid"] = True
    assert c.save(rule, state)
    assert c.read() == rule
    for changes in (dict(order=["claude", "claude"]), dict(order=["codex", "codex-key"]),
                    dict(order=["claude", "fake"]), dict(enabled=1), dict(limits=False)):
        assert not c.save(dict(rule, **changes), state)
    now = 1800000000
    limit = dict(cooldownReason="rate_limit", cooldownUntil=(now + 10)*1000)
    unavailable = dict(disabledReason="billing", disabledUntil=(now + 10)*1000)
    usage = {"claude": limit}
    assert c.next_mode(rule, state, usage, now) == "codex-key"
    assert c.next_mode(rule, state, usage, now+11) is None
    assert c.next_mode(dict(rule, enabled=False), state, usage, now) is None
    usage["codex-key"] = unavailable
    assert c.next_mode(rule, state, usage, now) == "codex"
    usage["codex"] = limit
    assert c.next_mode(rule, state, usage, now) is None
    assert c.next_mode(rule, state, {"claude": unavailable}, now) is None
    outage = {"claude": dict(limit, cooldownReason="overloaded")}
    assert c.next_mode(rule, state, outage, now) is None
    assert c.next_mode(dict(rule, outages=True), state, outage, now) == "codex-key"
    last = dict(state, selected="codex-key")
    assert c.next_mode(rule, last, {"codex-key": limit}, now) == "codex"
    assert c.next_mode(rule, dict(last, ready=["claude"]), {"codex-key": limit}, now) == "claude"


def test_circle_stale_switch_cannot_override_new_choice(rig, monkeypatch):
    ai.SELECTION.write_text(json.dumps(dict(generation="new")))
    monkeypatch.setattr(ai, "STATE", ai.BACKUPS.parent)
    monkeypatch.setattr(sys, "argv", ["ai_switch", "use", "codex", "--from-generation", "old"])
    with pytest.raises(RuntimeError, match="Account changed"):
        ai.main()
    ai.offline.assert_not_called()


def test_circle_watcher_respects_active_switch_and_generation(tmp_path, monkeypatch):
    import ai_circle as c
    import ai_control as control
    api = control.Control()
    monkeypatch.setattr(c, "FILE", tmp_path / "rule.json")
    monkeypatch.setattr(ai, "SELECTION", tmp_path / "selected.json")
    status = dict(ready=["codex", "claude"], selected="claude")
    ai.SELECTION.write_text(json.dumps(dict(mode="claude", generation="active")))
    monkeypatch.setattr(control, "accounts", lambda: status)
    assert c.save(dict(enabled=True, limits=True, outages=False, paid=False, order=["claude", "codex"]), status)
    monkeypatch.setattr(c, "target", lambda *args: "codex")
    started = threading.Event()
    calls = []

    def select(mode, generation):
        calls.append((mode, generation))
        started.set()

    monkeypatch.setattr(control, "select", select)
    api.busy = "connect"
    api.tick()
    assert not calls
    api.busy = None
    api.tick()
    assert started.wait(2)
    api.tick()
    assert calls == [("codex", "active")]


def test_connect_after_another_device_keeps_circle(tmp_path, monkeypatch):
    import ai_control as control
    api = control.Control()
    owner = api.request(dict(action="issue"))["ticket"]
    ticket = api.request(dict(action="open", ticket=owner))["ticket"]
    status = dict(ready=["claude", "codex"], selected="claude")
    rule = dict(enabled=True, limits=True, outages=False, paid=False, order=["claude", "codex"])
    monkeypatch.setattr(control, "accounts", lambda: status)
    monkeypatch.setattr(control.ai_circle, "FILE", tmp_path / "circle.json")
    assert control.ai_circle.save(rule, status)
    reply = api.request(dict(action="connect", ticket=ticket))
    assert reply == dict(**status, circle=rule, result="connected")
    assert api.request(dict(action="status", ticket=ticket)) == reply
    assert api.busy is None


def test_circle_skips_ambiguous_account(monkeypatch):
    import ai_circle as c
    bot = Mock()
    bot.profiles.return_value = {
        "one": dict(type="api_key", provider="openai"),
        "two": dict(type="api_key", provider="openai"),
        "active": dict(type="token", provider="anthropic"),
        "next": dict(type="oauth", provider="openai"),
    }
    bot.usage.side_effect = lambda profile: (
        dict(cooldownUntil=(c.time.time()+60)*1000, cooldownReason="rate_limit")
        if profile == "active" else {})
    monkeypatch.setattr(c.ai.host, "Bot", lambda: bot)
    rule = dict(enabled=True, limits=True, outages=False, paid=True, order=["claude", "codex-key", "codex"])
    assert c.target(rule, dict(selected="claude", ready=["claude", "codex"])) == "codex"


def test_missing_codex_tool_host_is_not_reported_as_a_subscription_error(monkeypatch):
    monkeypatch.setattr(ai.subprocess, "run", Mock(return_value=Mock(returncode=2)))
    with pytest.raises(RuntimeError, match="tool helper"):
        ai.check_codex_model("subscription", "openai/gpt-6.3-astra")


def test_codex_preflight_before_downtime(rig, monkeypatch):
    bot, fake = rig
    monkeypatch.setattr(bot, "profiles", lambda: {"subscription": dict(type="oauth", provider="openai")})
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(ai.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Astra"):
        ai.switch("codex")
    assert run.call_args.args[0][-3:] == [ai.CODEX_COMMAND, "subscription", "gpt-6.3-astra"]
    assert not fake.events
    assert not ai.SELECTION.exists()
    assert ai.SETTINGS.read_text() == "OTHER=keep\n"
    cfg = ai.configure(bot.read_config(), "codex", "subscription")
    assert cfg["plugins"]["entries"]["codex"]["config"]["appServer"]["command"] == ai.CODEX_COMMAND
    assert cfg["agents"]["defaults"]["model"]["primary"] == "openai/gpt-6.3-astra"


def test_switch_shows_last_confirmed_account_and_target_to_all_devices(monkeypatch):
    import ai_control as control
    api = control.Control()
    def open_session():
        key = api.request(dict(action="issue"))["ticket"]
        return api.request(dict(action="open", ticket=key))["ticket"]

    first, second = open_session(), open_session()
    current = dict(ready=["claude", "codex"], chat="claude", selected="claude")
    monkeypatch.setattr(control, "accounts", lambda: dict(current))
    monkeypatch.setattr(control.ai_circle, "read", lambda: {})
    finish = threading.Event()
    monkeypatch.setattr(control, "select", lambda *args: finish.wait(3))
    pending = dict(**current, busy="use", target="codex", circle={})
    try:
        assert api.request(dict(action="use", ticket=first, mode="codex")) == pending
        current.update(chat=None, selected="codex")
        assert api.request(dict(action="status", ticket=second)) == pending
        assert api.request(dict(action="use", ticket=second, mode="claude")) == pending
    finally:
        finish.set()
    for _ in range(100):
        if not api.busy:
            break
        threading.Event().wait(.01)
    assert api.request(dict(action="status", ticket=first)) == dict(**current, circle={}, result="switched")
    assert api.switching is None


def test_switch_invalidates_stale_chat_runtime_without_touching_history(rig):
    bot, _ = rig
    last = {"modelProvider": "openai", "model": "gpt-6.3-astra", "contextTokens": 999,
            "contextTokensSource": "runtime", "contextBudgetStatus": {}, "promptCacheExpiresAt": 5}
    history = {"sessionId": "keep", "updatedAt": 123, "lastRunId": "keep", "status": "done",
               "nested": {"model": "historical"}}
    original = {
        "agent:main:main": {**history, **last},
        "agent:main:main:thread:1": {**history, **last, "modelOverride": "old"},
        "agent:main:cron:job:run:1": last,
        "locked": {**last, "modelSelectionLocked": True, "providerOverride": "openai"},
        "fallback": {**last, "fallbackNotice": {"selectedModel": ai.plan("claude-key")["model"]}},
        "same": {"modelProvider": "anthropic", "model": "claude-opus-5-5", "contextTokens": 50},
    }
    with sqlite3.connect(bot.agent_db) as db:
        db.executemany("INSERT INTO session_nodes VALUES (?, ?)", [(k, json.dumps(v)) for k, v in original.items()])
    ai.switch("claude-key")
    after = sessions(bot)
    for k, v in original.items():
        assert after[k] == (history if k.startswith("agent:main:main") else v)
    backup = next(ai.BACKUPS.glob("switch-*"))
    ai.host.restore(bot, str(backup))
    assert all(sessions(bot)[k] == v for k, v in original.items())


def test_reselect_no_restart_but_changed_order_repaired(rig):
    bot, fake = rig
    ai.switch("claude-key")
    before = ai.SELECTION.read_text()
    fake.events.clear()
    ai.switch("claude-key")
    assert not fake.events
    assert ai.SELECTION.read_text() == before
    assert ai_worker.call.call_count == 1
    fake.order_set(SUB)
    fake.events.clear()
    ai.switch("claude-key")
    assert fake.events == ["stop", "order " + KEY, "start"]
    ai.verify_account(bot, "anthropic", KEY)


def test_switch_only_restarts_static_services(rig):
    bot, fake = rig
    ai.active_services.return_value = ["graph-ui", "meeting-sync", "graphiti-mcp"]
    ai.check_services.return_value = {"graph-ui"}
    ai.switch("claude-key")
    ai.reload_services.assert_called_once_with(ai.active_services.return_value)
    ai.reload_services.reset_mock()
    ai.switch("claude")
    ai.reload_services.assert_called_once_with(["meeting-sync", "graphiti-mcp"])
    ai.verify_account(bot, "anthropic", SUB)


def test_reuse_verified_order_on_real_switch(rig):
    bot, fake = rig
    ai.switch("claude")
    assert fake.events == ["stop", "start"]
    ai.verify_account(bot, "anthropic", SUB)
    ai_worker.call.assert_called_once()
