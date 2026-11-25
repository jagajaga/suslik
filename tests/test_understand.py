# SPDX-License-Identifier: AGPL-3.0-only
"""The host's own reading of the owner's words (selfadmin/understand.py): whichever provider has a key,
the other when the first refuses, and nothing at all (Unavailable) when no answer can be trusted."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from selfadmin import store, understand  # noqa: E402

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["decision"],
          "properties": {"decision": {"type": "string", "enum": ["approve", "decline"]}}}


@pytest.fixture
def keys(monkeypatch, tmp_path):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    os.makedirs(store.state_dir(), exist_ok=True)
    monkeypatch.setattr(store, "ROOT", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    calls = []
    return calls


def answer(calls, name, text=None, error=None):
    def call(key, system, user, schema, max_tokens):
        calls.append(name)
        if error:
            raise understand.Unavailable(error)
        return text
    return call


def test_the_other_provider_answers_when_the_first_refuses(keys, monkeypatch):
    monkeypatch.setattr(understand, "CALL", {"anthropic": answer(keys, "anthropic", error="HTTP 400"),
                                             "openai": answer(keys, "openai", json.dumps({"decision": "approve"}))})
    assert understand.ask("t", "s", "u1", SCHEMA) == {"decision": "approve"}
    assert keys == ["anthropic", "openai"]
    assert understand.ask("t", "s", "u1", SCHEMA) == {"decision": "approve"} and len(keys) == 2   # cached


def test_the_configured_provider_goes_first(keys, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "openai")
    monkeypatch.setattr(understand, "CALL", {"anthropic": answer(keys, "anthropic", json.dumps({"decision": "decline"})),
                                             "openai": answer(keys, "openai", json.dumps({"decision": "approve"}))})
    assert understand.ask("t", "s", "u2", SCHEMA)["decision"] == "approve" and keys == ["openai"]


@pytest.mark.parametrize("text", ['{"decision": "yes"}', '{"decision": "approve", "extra": 1}', "{}", "not json",
                                  '["approve"]'])
def test_an_answer_outside_the_schema_is_no_answer(keys, monkeypatch, text):
    monkeypatch.setattr(understand, "CALL", {"anthropic": answer(keys, "anthropic", text),
                                             "openai": answer(keys, "openai", text)})
    with pytest.raises(understand.Unavailable):
        understand.ask("t", "s", "u3" + text, SCHEMA)


def test_no_key_no_answer(keys, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(understand.Unavailable):
        understand.ask("t", "s", "u4", SCHEMA)
