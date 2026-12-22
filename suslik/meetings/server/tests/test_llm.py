# SPDX-License-Identifier: AGPL-3.0-only
"""llm.py: the Claude subscription (OpenClaw's token) first, ANTHROPIC_API_KEY only without a token or on 429/401."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from app import llm, match, pipeline, summarize

from helpers import SUMMARY, settings

TOKEN = "sk-ant-oat01-subscription"


def openclaw_db(path, token=TOKEN, expires=None, profile="anthropic:manual"):
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
    profiles = {"anthropic:default": {"type": "api_key", "provider": "anthropic", "key": "sk-ant-api-other"}}
    if token is not None:
        profiles[profile] = {"type": "token", "provider": "anthropic", "token": token,
                             "expires": expires if expires is not None else int((time.time() + 86400) * 1000)}
    con.execute("INSERT INTO config_machine_state VALUES (?, ?)",
                ("authProfiles.store", json.dumps({"version": 1, "profiles": profiles})))
    con.commit()
    con.close()
    return path


def api_error(cls, status):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(f"Error code: {status}", response=httpx.Response(status, request=req), body=None)


class Factory:
    """Stands in for anthropic.Anthropic: records each client's credentials and requests; `fail` maps the kind of
    credentials ("subscription"/"api-key") to the exception its requests raise."""

    def __init__(self, fail=None, text=json.dumps(SUMMARY)):
        self.fail = fail or {}
        self.text = text
        self.clients = []

    def __call__(self, **cred):
        kind = "subscription" if cred.get("auth_token") else "api-key"
        rec = {"kind": kind, "cred": cred, "calls": []}
        self.clients.append(rec)
        msg = SimpleNamespace(stop_reason="end_turn", stop_details=None,
                              content=[SimpleNamespace(type="text", text=self.text)])

        def create(_how="create", **kw):
            rec["calls"].append({**kw, "_how": _how})
            if kind in self.fail:
                raise self.fail[kind]
            return msg

        @contextmanager
        def stream(**kw):
            create("stream", **kw)
            yield SimpleNamespace(get_final_message=lambda: msg)

        return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create, stream=stream)))

    @property
    def used(self):
        return [c["kind"] for c in self.clients]


def ask(claude, **kw):
    return claude.message(model="claude-sonnet-5", max_tokens=10, system="Real instructions.",
                          messages=[{"role": "user", "content": "hi"}], **kw)


def test_token_present_uses_the_subscription_with_identity_and_oauth_beta(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-capped")
    f = Factory()
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-capped", f, user_id=llm.OWNER_USER_ID)
    with caplog.at_level("INFO", logger="suslik.meetings.llm"):
        ask(claude, betas=["server-side-fallback-2026-07-01"])
    assert f.used == ["subscription"]
    cred = f.clients[0]["cred"]
    assert cred == {"auth_token": TOKEN, "default_headers": {"anthropic-beta": "oauth-2025-04-20"}, "max_retries": 0}
    kw = f.clients[0]["calls"][0]
    assert kw["system"] == [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
                            {"type": "text", "text": "Real instructions."}]
    assert kw["betas"] == ["server-side-fallback-2026-07-01", "oauth-2025-04-20"]
    assert "via subscription" in caplog.text


def test_real_sdk_client_for_the_subscription_never_sends_the_api_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-capped")
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-capped")
    client = claude.client(claude.auths()[0])
    assert client.api_key is None and client.auth_token == TOKEN
    assert client.auth_headers == {"Authorization": f"Bearer {TOKEN}"}
    assert client.default_headers["anthropic-beta"] == "oauth-2025-04-20"


def test_real_sdk_subscription_client_never_waits_out_a_retry_after(tmp_path):
    """A limited subscription answers 429 with Retry-After of days; the SDK must not sleep on it before we fall back.

    2026-11-26: the summary call slept 507851 s ("Retrying request ... in 507851 seconds") and blocked the queue."""
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-capped", user_id=1)
    auths = claude.auths()
    assert claude.client(auths[0]).max_retries == 0
    assert claude.client(auths[1]).max_retries > 0  # the API key keeps the SDK's normal retries


@pytest.mark.parametrize("db", ["missing-file", "no-profile", "expired"])
def test_token_missing_uses_the_api_key(tmp_path, db, caplog):
    path = tmp_path / "openclaw.sqlite"
    if db == "no-profile":
        openclaw_db(path, token=None)
    elif db == "expired":
        openclaw_db(path, expires=int((time.time() - 60) * 1000))
    f = Factory()
    claude = llm.Claude(llm.TokenStore(path), "sk-ant-api-key", f, user_id=llm.OWNER_USER_ID)
    with caplog.at_level("INFO", logger="suslik.meetings.llm"):
        ask(claude)
    assert f.used == ["api-key"]
    assert f.clients[0]["cred"] == {"api_key": "sk-ant-api-key"}
    assert f.clients[0]["calls"][0]["system"] == "Real instructions."  # the API key gets the request as written
    assert "via api-key" in caplog.text


def test_no_token_setting_and_no_key_is_a_clear_error():
    with pytest.raises(RuntimeError, match="no Anthropic credentials"):
        ask(llm.Claude(llm.TokenStore(None), None, Factory()))


@pytest.mark.parametrize("exc", [api_error(anthropic.RateLimitError, 429),
                                 api_error(anthropic.AuthenticationError, 401)])
def test_subscription_429_or_401_falls_back_to_the_api_key(tmp_path, exc, caplog):
    f = Factory(fail={"subscription": exc})
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-key", f, user_id=llm.OWNER_USER_ID)
    with caplog.at_level("INFO", logger="suslik.meetings.llm"):
        out = summarize.summarize("[00:00:00] Speaker 1: hi", meeting_start="", duration="", claude=claude)
    assert out == SUMMARY
    assert f.used == ["subscription", "api-key"]
    assert [c["calls"][0]["_how"] for c in f.clients] == ["stream", "stream"]  # a long summary is streamed
    assert "falling back to the API key" in caplog.text and "via api-key" in caplog.text


@pytest.mark.parametrize("exc", [api_error(anthropic.BadRequestError, 400),
                                 api_error(anthropic.InternalServerError, 500)])
def test_other_subscription_errors_do_not_spend_the_api_key(tmp_path, exc):
    f = Factory(fail={"subscription": exc})
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-key", f, user_id=llm.OWNER_USER_ID)
    with pytest.raises(type(exc)):
        ask(claude)
    assert f.used == ["subscription"]


def test_subscription_429_without_an_api_key_raises(tmp_path):
    f = Factory(fail={"subscription": api_error(anthropic.RateLimitError, 429)})
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), None, f)
    with pytest.raises(anthropic.RateLimitError):
        ask(claude)


def test_token_is_read_again_when_the_database_changes(tmp_path):
    path = openclaw_db(tmp_path / "openclaw.sqlite", token="sk-ant-oat01-first")
    store = llm.TokenStore(path)
    assert store.token() == "sk-ant-oat01-first"
    openclaw_db(path, token="sk-ant-oat01-second")
    os.utime(path, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    assert store.token() == "sk-ant-oat01-second"


def test_token_is_read_read_only(tmp_path):
    path = openclaw_db(tmp_path / "openclaw.sqlite")
    path.chmod(0o444)
    tmp_path.chmod(0o555)  # like the container's :ro mount: nothing may be created next to it
    try:
        assert llm.TokenStore(path).token() == TOKEN
    finally:
        tmp_path.chmod(0o755)


def test_every_call_site_goes_through_the_subscription(tmp_path, monkeypatch):
    """The pipeline's summary and speaker-matching calls both use llm.Claude built from OPENCLAW_DB."""
    f = Factory(text=json.dumps({"matches": []}))
    db = openclaw_db(tmp_path / "openclaw.sqlite")
    built = []

    def from_env(path, user_id=None):
        built.append((path, user_id))
        return llm.Claude(llm.TokenStore(path), "sk-ant-api-key", f, user_id=user_id)
    monkeypatch.setattr(llm.Claude, "from_env", staticmethod(from_env))
    s = settings(tmp_path, openclaw_db=db, voice_model_dir=tmp_path / "no-models", bot_data_dir=None,
                 timeline_dir=None, roster_path=None, people_code_dir=None)
    d = pipeline.default_deps(s)
    assert built == [(db, llm.OWNER_USER_ID)]  # the meetings service is the owner's alone
    assert d.match_call("Match these.", "speakers", {"type": "object"}) == {"matches": []}
    f.text = json.dumps(SUMMARY)
    assert d.summarize("[00:00:00] Speaker 1: hi", meeting_start="", duration="") == SUMMARY
    assert f.used == ["subscription", "subscription"]
    assert all(c["calls"][0]["system"][0]["text"] == llm.IDENTITY for c in f.clients)


def test_speaker_matching_falls_back_on_429(tmp_path):
    f = Factory(fail={"subscription": api_error(anthropic.RateLimitError, 429)}, text=json.dumps({"matches": []}))
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-key", f, user_id=llm.OWNER_USER_ID)
    assert match.anthropic_call("claude-sonnet-5", claude)("sys", "user", {}) == {"matches": []}
    assert f.used == ["subscription", "api-key"]


# --- the API key is the owner's alone (owner: "only for me")

NOT_OWNER = [None, 2, 7, 0]


@pytest.mark.parametrize("user_id", NOT_OWNER)
def test_without_a_token_other_accounts_get_a_clear_error_not_the_key(tmp_path, user_id):
    f = Factory()
    claude = llm.Claude(llm.TokenStore(None), "sk-ant-api-key", f, user_id=user_id)
    assert not claude.key_allowed and claude.auths() == []
    with pytest.raises(RuntimeError, match=f"API key is only for the owner's account \\(not user {user_id}\\)"):
        ask(claude)
    assert f.used == []


@pytest.mark.parametrize("user_id", NOT_OWNER)
@pytest.mark.parametrize("exc", [api_error(anthropic.RateLimitError, 429),
                                 api_error(anthropic.AuthenticationError, 401)])
def test_a_limited_subscription_does_not_fall_back_for_other_accounts(tmp_path, exc, user_id, caplog):
    f = Factory(fail={"subscription": exc})
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-key", f, user_id=user_id)
    with caplog.at_level("INFO", logger="suslik.meetings.llm"), \
            pytest.raises(RuntimeError, match=f"subscription answered {exc.status_code}; the API key is only for the owner"):
        ask(claude)
    assert f.used == ["subscription"]
    assert f"no API key fallback for user {user_id}" in caplog.text


def test_the_owner_still_falls_back(tmp_path):
    f = Factory(fail={"subscription": api_error(anthropic.RateLimitError, 429)})
    claude = llm.Claude(llm.TokenStore(openclaw_db(tmp_path / "openclaw.sqlite")), "sk-ant-api-key", f,
                        user_id=llm.OWNER_USER_ID)
    ask(claude)
    assert llm.OWNER_USER_ID == 1 and f.used == ["subscription", "api-key"]


def test_from_env_binds_the_user(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-key")
    assert llm.Claude.from_env(None).key_allowed is False
    assert llm.Claude.from_env(None, user_id=2).key_allowed is False
    assert llm.Claude.from_env(None, user_id=llm.OWNER_USER_ID).key_allowed is True


def test_global_model_skips_local_credentials(monkeypatch):
    import sys
    calls = []

    def complete(path, system, messages, schema):
        calls.append((path, system, schema))
        return {"text": "answer", "model": "openai/gpt-5.5"}

    monkeypatch.setitem(sys.modules, "ai_route", SimpleNamespace(state_dir=lambda env: "/state", complete=complete))
    monkeypatch.setenv("SUSLIK_GLOBAL_AI_MODE", "codex")
    kwargs = dict(system="summarize", messages=[{"role": "user", "content": "text"}],
                  output_config={"format": {"schema": {"type": "object"}}})
    with pytest.raises(RuntimeError, match="owner-only"):
        llm.Claude(None, "unused", user_id=llm.OWNER_USER_ID + 1).message(**kwargs)
    result = llm.Claude(None, "unused", user_id=llm.OWNER_USER_ID).message(**kwargs)
    assert result.content[0].text == "answer"
    assert calls == [("/state", "summarize", {"type": "object"})]
