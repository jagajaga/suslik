# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/ai_models.py: the model orders come from config/models.json (a local file may change them), and
the choice is the first candidate the key may call, never one it is refused."""
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ai_models_t", os.path.join(ROOT, "scripts", "ai_models.py"))
am = importlib.util.module_from_spec(spec)
spec.loader.exec_module(am)


def test_the_orders_are_config_and_a_local_file_replaces_only_what_it_names(tmp_path):
    prefs = am.load_preferences()
    assert set(prefs) == {"openai", "anthropic"} and all(set(p) == {"chat", "title"} for p in prefs.values())
    # an id OpenClaw rewrites to another (openai/gpt-5.6 -> gpt-5.6-sol) would put a model in the config
    # that setup never checked
    assert "gpt-5.6" not in prefs["openai"]["chat"] + prefs["openai"]["title"]
    local = tmp_path / "models.local.json"
    local.write_text(json.dumps({"openai": {"chat": ["gpt-5.5"]}}))
    mine = am.load_preferences(local=str(local))
    assert mine["openai"] == {"chat": ["gpt-5.5"], "title": prefs["openai"]["title"]}
    assert mine["anthropic"] == prefs["anthropic"]
    local.write_text(json.dumps({"openai": {"chat": []}}))
    with pytest.raises(ValueError, match="openai.chat"):
        am.load_preferences(local=str(local))


PREFS = {"openai": {"chat": ["a", "b", "c"], "title": ["t", "b"]}, "anthropic": {"chat": ["x"], "title": ["y"]}}


def http_for(listed, answers, calls=None):
    def http(method, url, headers, body):
        if calls is not None:
            calls.append(body["model"] if body else method)
        if method == "GET":
            return (200, {"data": [{"id": m} for m in listed]}) if isinstance(listed, list) else (listed, None)
        return answers.get(body["model"], 200), None
    return http


def test_the_first_model_that_answers_is_the_assistant_s_the_next_its_fallback():
    calls = []
    got = am.choose("openai-key", "k", PREFS, http_for(["a", "b", "c", "t"], {"a": 403}, calls))
    assert got == {"BOT_MODEL": "openai/b", "BOT_FALLBACK_MODELS": "openai/c", "BOT_UTILITY_MODEL": "openai/t",
                   "SUSLIK_NAMING_FALLBACK_MODEL": "t"}
    assert calls == ["GET", "a", "b", "c", "t"]
    # a rate limit or a bad request still means the key may call it; only 401/403/404 do not
    assert am.choose("openai-key", "k", PREFS, http_for(["a", "t"], {"a": 429}))["BOT_MODEL"] == "openai/a"


def test_no_fallback_and_the_title_falls_back_to_the_chat_model():
    got = am.choose("openai-key", "k", PREFS, http_for(["b", "t"], {"t": 404}))
    assert got["BOT_FALLBACK_MODELS"] == "" and got["BOT_UTILITY_MODEL"] == "openai/b"


def test_no_usable_model_is_an_error_that_names_the_candidates_not_the_key():
    with pytest.raises(am.NoModel) as e:
        am.choose("openai-key", "sk-secret", PREFS, http_for(["a", "b"], {"a": 403, "b": 403}))
    assert "(a, b, c)" in str(e.value) and "sk-secret" not in str(e.value)


def test_an_unanswered_or_refused_listing_decides_nothing():
    assert am.choose("anthropic-key", "k", PREFS, http_for(0, {})) is None
    assert am.choose("anthropic-key", "k", PREFS, http_for(401, {})) is None      # the key check says it
    calls = []
    def flaky(method, url, headers, body):
        calls.append(method)
        return (200, {"data": [{"id": "a"}, {"id": "b"}]}) if method == "GET" else (0, None)
    assert am.choose("openai-key", "k", PREFS, flaky) is None and calls == ["GET", "POST"]


def test_the_requests_are_the_smallest_and_carry_the_key_only_in_its_header():
    seen = []
    def http(method, url, headers, body):
        seen.append((method, url, headers, body))
        return (200, {"data": [{"id": "x"}, {"id": "y"}]}) if method == "GET" else (200, None)
    got = am.choose("anthropic-key", "sk-ant-k", PREFS, http)
    assert got["SUSLIK_NAMING_MODEL"] == "y" and got["BOT_MODEL"] == "anthropic/x"
    assert seen[0][1].startswith("https://api.anthropic.com/v1/models")
    assert seen[1] == ("POST", "https://api.anthropic.com/v1/messages",
                       {"x-api-key": "sk-ant-k", "anthropic-version": "2023-06-01"},
                       {"model": "x", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]})
    assert all("sk-ant-k" not in json.dumps(b) for _, _, _, b in seen)
