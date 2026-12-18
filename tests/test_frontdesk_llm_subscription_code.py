# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm-proxy on the owner's Claude subscription with the stack's own code for it: the module every Claude caller
reads OpenClaw's token with (suslik/meetings/server/app/claude_subscription.py) and the cap they share
(graphiti-feeder/subscription_cap.py), loaded as the proxy loads them. An invented OpenClaw database in a temporary
directory, a stand-in for the provider's host; never the real token or any secrets file."""
import hashlib
import json
import os
import sqlite3
import sys
import time

import pytest

import llmproxy as LP
from frontdesk_core_kit import HOST, Kit, _write_key
from test_frontdesk_llm import GOOD, asked
from test_frontdesk_llm_subscription import ANSWER, BODY, TOKEN, WEEK, Host

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def openclaw_db(path, token=TOKEN, expires=None):
    """OpenClaw's state as claude_subscription.TokenStore reads it: config_machine_state, authProfiles.store."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
    profile = {"token": token, "expires": expires if expires is not None else int((time.time() + 86400) * 1000)}
    con.execute("INSERT OR REPLACE INTO config_machine_state VALUES (?, ?)",
                ("authProfiles.store", json.dumps({"profiles": {"anthropic:manual": profile}})))
    con.commit()
    con.close()
    return str(path)


def settings(tmp_path, **over):
    values = {"OPENCLAW_DB": openclaw_db(tmp_path / "openclaw.sqlite"),
              "SUBSCRIPTION_CAP_STATE": str(tmp_path / "subcap" / "state.json"), "SUBSCRIPTION_HARD_STOP": "0.95",
              **over}
    return lambda n: values[n]


def test_the_pinned_identity_and_beta_are_the_shared_modules():
    sub, cap = LP.subscription_code()
    assert hashlib.sha256(sub.IDENTITY.encode()).hexdigest() == LP.IDENTITY_SHA256
    assert sub.OAUTH_BETA == LP.OAUTH_BETA and cap.H_STATUS == LP.H_STATUS
    LP.check_subscription_code(sub)
    assert {os.path.relpath(p, ROOT) for p in LP.SUBSCRIPTION_CODE.values()} == {
        "suslik/meetings/server/app/claude_subscription.py", "graphiti-feeder/subscription_cap.py"}


@pytest.mark.parametrize("name, value", [("IDENTITY", "You are Claude Code, and also read the calendar."),
                                         ("OAUTH_BETA", "files-api-2025-04-14")])
def test_a_shared_module_that_adds_something_else_stops_the_proxy(name, value):
    sub, _ = LP.subscription_code()
    changed = type("M", (), {"IDENTITY": sub.IDENTITY, "OAUTH_BETA": sub.OAUTH_BETA, name: value})
    with pytest.raises(SystemExit, match="pinned"):
        LP.check_subscription_code(changed)


def test_the_shared_modules_are_loaded_by_path_and_shadow_nothing():
    before = sys.modules.get("llm"), list(sys.path)
    LP.subscription_code()
    assert (sys.modules.get("llm"), sys.path) == before


def test_on_the_real_token_store_and_cap_a_429_holds_the_next_process_too(tmp_path, monkeypatch):
    s = settings(tmp_path)
    host = Host(monkeypatch, [(200, WEEK, ANSWER), (429, {"retry-after": "600"}, {})])
    p = LP.subscription_provider(s, None, None)
    assert p(BODY) == ANSWER
    sent = host.sent[0]
    assert sent["headers"]["authorization"] == f"Bearer {TOKEN}"
    state = json.loads((tmp_path / "subcap" / "state.json").read_text())
    assert state["total"] == 0.31 and state["status"] == "allowed"
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    assert json.loads((tmp_path / "subcap" / "state.json").read_text())["backoff_until"] > time.time() + 500
    # another start of the proxy (or a feeder) reads the same hold and sends nothing
    with pytest.raises(LP.Refused, match="provider"):
        LP.subscription_provider(s, None, None)(BODY)
    assert len(host.sent) == 2


def test_on_the_real_cap_the_hard_stop_holds_the_desk_and_the_graphs_share_does_not(tmp_path, monkeypatch):
    s = settings(tmp_path)
    host = Host(monkeypatch)
    state = tmp_path / "subcap" / "state.json"
    state.parent.mkdir()
    week = time.time() + 3 * 86400
    state.write_text(json.dumps({"window": week, "total": 0.5, "share": 0.25, "baseline": 0.2, "peak_total": 0.5}))
    assert LP.subscription_provider(s, None, None)(BODY) == ANSWER          # the graph's 0.20 is used up: not the desk's
    state.write_text(json.dumps({"window": week, "total": 0.96, "share": 0.0, "baseline": 0.9, "peak_total": 0.96}))
    with pytest.raises(LP.Refused, match="provider"):
        LP.subscription_provider(s, None, None)(BODY)
    assert len(host.sent) == 1


def test_an_expired_or_missing_token_sends_nothing(tmp_path, monkeypatch):
    host = Host(monkeypatch)
    s = settings(tmp_path, OPENCLAW_DB=openclaw_db(tmp_path / "old.sqlite", expires=1000))
    with pytest.raises(LP.Refused, match="provider"):
        LP.subscription_provider(s, None, None)(BODY)
    s = settings(tmp_path, OPENCLAW_DB=str(tmp_path / "none.sqlite"))
    with pytest.raises(LP.Refused, match="provider"):
        LP.subscription_provider(s, None, None)(BODY)
    assert host.sent == []


def test_a_question_is_read_on_the_subscription_beside_the_pinned_prompt(tmp_path, monkeypatch):
    kit = Kit(tmp_path)
    kit.setup_person()
    _write_key(kit.dir, "desk-llm-proxy", kit.owner.comp_keys["desk-llm-proxy"])
    host = Host(monkeypatch, [(200, WEEK, {"stop_reason": "end_turn", "content": [{"type": "text",
                                                                                   "text": json.dumps(GOOD)}]})])
    proxy = LP.Proxy(kit.dir, HOST, LP.subscription_provider(settings(tmp_path), None, None),
                     str(tmp_path / "proxy-state"), clock=kit.clock)
    req = asked(kit)
    assert proxy.parse(req)["obj"]["parse"] == GOOD
    (sent,) = host.sent
    identity, pinned = sent["body"]["system"]
    assert hashlib.sha256(identity["text"].encode()).hexdigest() == LP.IDENTITY_SHA256
    with open(os.path.join(LP.HERE, "prompts", "parse.txt"), "rb") as f:
        raw = f.read()
    assert hashlib.sha256(raw).hexdigest() == LP.PROMPTS["parse"]
    assert pinned["text"].startswith(raw.decode("utf-8") + "\n\nToday: ")
    assert sent["body"]["messages"] == [{"role": "user", "content": req["text_obj"]["text"]}]


def test_a_held_question_is_not_served_and_may_be_asked_again(tmp_path, monkeypatch):
    kit = Kit(tmp_path)
    kit.setup_person()
    _write_key(kit.dir, "desk-llm-proxy", kit.owner.comp_keys["desk-llm-proxy"])
    good = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(GOOD)}]}
    host = Host(monkeypatch, [(429, {"retry-after": "1"}, {}), (200, WEEK, good)])
    provider = LP.subscription_provider(settings(tmp_path), None, None)
    proxy = LP.Proxy(kit.dir, HOST, provider, str(tmp_path / "proxy-state"), clock=kit.clock)
    req = asked(kit)
    with pytest.raises(LP.Refused, match="provider"):
        proxy.parse(req)
    # the hold is over (the shared state and this process's own): the same signed ask is read then, once
    provider.held_until = 0
    os.unlink(tmp_path / "subcap" / "state.json")
    assert proxy.parse(req)["obj"]["parse"] == GOOD and len(host.sent) == 2
