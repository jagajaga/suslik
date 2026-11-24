# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools embeds the question for its dense re-rank with the graph's embedder (the stack's own
voyage-4-nano service, with its query prompt), so query vectors live in the same space as the graph's.
No network: a fake OpenAI module."""
from __future__ import annotations

import sys
import types

import pytest

import engine as E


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
    return calls


def test_the_embedder_is_the_local_service_and_never_gets_openais_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real")
    for k, v in (("EMBEDDING_PROVIDER", "openai"), ("EMBEDDING_MODEL", "text-embedding-3-small"),
                 ("EMBEDDING_DIMENSIONS", "1536"), ("EMBEDDING_BASE_URL", "https://api.openai.com/v1")):
        monkeypatch.setenv(k, v)                    # leftovers of the old settings change nothing
    assert E._embedding_config() == {
        "client": {"api_key": "local", "base_url": "http://embedder:8000/v1"},
        "request": {"model": "voyage-4-nano", "dimensions": 1024, "extra_body": {"input_type": "query"}}}


def test_query_embedding_asks_the_embedder_for_the_query_prompt(fake_openai):
    assert E._embed_query([], "who is ann") == [0.5]
    assert fake_openai == [("client", {"api_key": "local", "base_url": "http://embedder:8000/v1"}),
                           ("create", {"model": "voyage-4-nano", "dimensions": 1024,
                                       "extra_body": {"input_type": "query"}, "input": "who is ann"})]
    fake_openai.clear()
    assert E._embed_query(["ann", "", "bob"]) == [0.5] and fake_openai[1][1]["input"] == "ann bob"
    fake_openai.clear()
    assert E._embed_query([], "  ") is None and fake_openai == []


def test_rerank_follows_its_switch_only(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GRAPH_TOOLS_RERANK", "1")
    assert E._should_rerank()                        # no key needed
    monkeypatch.setenv("GRAPH_TOOLS_RERANK", "0")
    assert not E._should_rerank()
