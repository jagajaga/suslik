# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools embeds the question for its dense re-rank with the graph's embedder (EMBEDDING_*
settings), so query vectors live in the same space as the graph's. No network: a fake OpenAI module."""
from __future__ import annotations

import sys
import types

import pytest

import engine as E

EMBEDDING_VARS = ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS", "EMBEDDING_BASE_URL",
                  "EMBEDDING_API_KEY", "OPENAI_API_KEY")


def test_defaults_are_todays_embedder():
    assert E._embedding_config({"OPENAI_API_KEY": "ok"}) == {
        "client": {"api_key": "ok"}, "request": {"model": "text-embedding-3-small", "dimensions": 1536}}


def test_the_settings_are_followed():
    env = {"OPENAI_API_KEY": "ok", "EMBEDDING_API_KEY": "ek", "EMBEDDING_PROVIDER": "openai-compatible",
           "EMBEDDING_MODEL": "some-embedder", "EMBEDDING_DIMENSIONS": "768",
           "EMBEDDING_BASE_URL": "http://embedder:8080/v1"}
    assert E._embedding_config(env) == {"client": {"api_key": "ek", "base_url": "http://embedder:8080/v1"},
                                        "request": {"model": "some-embedder", "dimensions": 768}}
    assert E._embedding_config({**env, "EMBEDDING_DIMENSIONS": ""})["request"] == {"model": "some-embedder"}
    assert E._embedding_config({"OPENAI_API_KEY": "ok", "EMBEDDING_MODEL": "text-embedding-3-large",
                                "EMBEDDING_DIMENSIONS": "256"})["request"] == {
        "model": "text-embedding-3-large", "dimensions": 256}
    assert E._embedding_config({"OPENAI_API_KEY": "ok", "EMBEDDING_MODEL": "text-embedding-ada-002"})["request"] == {
        "model": "text-embedding-ada-002"}
    assert E._embedding_config({"EMBEDDING_PROVIDER": "openai-compatible", "OPENAI_API_KEY": "ok"})["client"][
        "api_key"] == ""                           # OpenAI's key is not the other endpoint's


@pytest.fixture
def fake_openai(monkeypatch):
    calls = []

    class OpenAI:
        def __init__(self, **kw):
            calls.append(("client", kw))
            self.embeddings = self

        def create(self, **kw):
            calls.append(("create", kw))
            return types.SimpleNamespace(data=[types.SimpleNamespace(embedding=[0.5])])

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=OpenAI))
    for k in EMBEDDING_VARS:
        monkeypatch.delenv(k, raising=False)
    return calls


def test_query_embedding_uses_the_configured_embedder(monkeypatch, fake_openai):
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    assert E._embed_query([], "who is ann") == [0.5]
    assert fake_openai == [("client", {"api_key": "ok"}),
                           ("create", {"model": "text-embedding-3-small", "dimensions": 1536, "input": "who is ann"})]
    fake_openai.clear()
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai-compatible")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://embedder:8080/v1")
    assert E._embed_query(["ann"]) is None and fake_openai == []       # no EMBEDDING_API_KEY: no embedding
    monkeypatch.setenv("EMBEDDING_API_KEY", "ek")
    monkeypatch.setenv("EMBEDDING_MODEL", "some-embedder")
    E._embed_query(["ann"])
    assert fake_openai == [("client", {"api_key": "ek", "base_url": "http://embedder:8080/v1"}),
                           ("create", {"model": "some-embedder", "input": "ann"})]


def test_rerank_needs_the_embedders_key(monkeypatch):
    for k in EMBEDDING_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GRAPH_TOOLS_RERANK", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    assert E._should_rerank()
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai-compatible")
    assert not E._should_rerank()
    monkeypatch.setenv("EMBEDDING_API_KEY", "ek")
    assert E._should_rerank()


def test_the_local_embedder_needs_no_key_and_has_its_own_defaults():
    cfg = E._embedding_config({"EMBEDDING_PROVIDER": "local", "OPENAI_API_KEY": "sk-real"})
    # no key of its own: a placeholder for the client, and never OpenAI's
    assert cfg["client"] == {"api_key": "local", "base_url": "http://embedder:8000/v1"}
    assert cfg["request"] == {"model": "voyage-4-nano", "dimensions": 1024,
                              "extra_body": {"input_type": "query"}}
    cfg = E._embedding_config({"EMBEDDING_PROVIDER": "local", "EMBEDDING_DIMENSIONS": "512",
                               "EMBEDDING_BASE_URL": "http://other:8000/v1", "EMBEDDING_MODEL": "voyage-4-nano"})
    assert cfg["client"]["base_url"] == "http://other:8000/v1" and cfg["request"]["dimensions"] == 512


def test_query_embedding_with_the_local_embedder_asks_for_the_query_prompt(monkeypatch, fake_openai):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    assert E._embed_query([], "who is ann") == [0.5]
    assert fake_openai == [("client", {"api_key": "local", "base_url": "http://embedder:8000/v1"}),
                           ("create", {"model": "voyage-4-nano", "dimensions": 1024,
                                       "extra_body": {"input_type": "query"}, "input": "who is ann"})]


def test_rerank_with_the_local_embedder_needs_no_key(monkeypatch):
    for k in EMBEDDING_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GRAPH_TOOLS_RERANK", "1")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    assert E._should_rerank()
