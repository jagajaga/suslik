# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the rag-query skill client (Phase 3).

External HTTP is fully mocked — no live LightRAG needed. Asserts the verified
LightRAG contract is sent, the response/citations are parsed and formatted, and
every failure path *soft-fails* (clear message, non-zero exit, no traceback)
rather than crashing the agent turn.
"""

import json
import urllib.error

import pytest

import query  # provided by conftest sys.path -> openclaw/skills/rag-query


class FakeResponse:
    """Minimal stand-in for the urlopen() context-manager result."""

    def __init__(self, payload, status=200):
        self._data = (
            payload
            if isinstance(payload, (bytes, bytearray))
            else json.dumps(payload).encode("utf-8")
        )
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


SAMPLE = {
    "response": "You have Misha in Berlin; prioritize him for the conference.",
    "references": [
        {"reference_id": "c1", "file_path": "People/Misha.md", "content": "..."},
        {"reference_id": "c2", "file_path": "Calendar/2026.md", "content": "..."},
        {"reference_id": "c3", "file_path": "People/Misha.md", "content": "..."},  # dup file
    ],
}


# --------------------------- query_rag (request contract) ---------------------------

def test_query_rag_sends_verified_contract(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse(SAMPLE)

    monkeypatch.setattr(query, "urlopen", fake_urlopen)

    data = query.query_rag("hi there", mode="hybrid", url="http://rag:9621", api_key="k", timeout=12)

    assert captured["url"] == "http://rag:9621/query"
    assert captured["method"] == "POST"
    assert captured["headers"]["x-api-key"] == "k"
    assert captured["headers"]["content-type"].startswith("application/json")
    assert captured["body"] == {"query": "hi there", "param": {"mode": "hybrid"}}
    assert captured["timeout"] == 12
    assert data["response"].startswith("You have Misha")


def test_query_rag_strips_trailing_slash_and_passes_top_k(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResponse(SAMPLE)

    monkeypatch.setattr(query, "urlopen", fake_urlopen)
    query.query_rag("q", mode="local", url="http://rag:9621/", api_key="k", top_k=7)

    assert captured["url"] == "http://rag:9621/query"  # no double slash
    assert captured["body"]["param"]["mode"] == "local"
    assert captured["body"]["param"]["top_k"] == 7


def test_query_rag_raises_on_non_json(monkeypatch):
    monkeypatch.setattr(query, "urlopen", lambda req, timeout=None: FakeResponse(b"not json"))
    with pytest.raises(ValueError):
        query.query_rag("q", url="http://rag:9621", api_key="k")


# --------------------------- format_result (citations) ---------------------------

def test_format_result_includes_response_and_deduped_sources():
    out = query.format_result(SAMPLE)
    assert "You have Misha in Berlin" in out
    assert out.count("People/Misha.md") == 1  # duplicate source listed once
    assert "Calendar/2026.md" in out
    assert "Sources:" in out


def test_format_result_handles_no_references():
    out = query.format_result({"response": "answer", "references": []})
    assert "answer" in out
    assert "no sources" in out.lower()


def test_format_result_handles_missing_keys():
    out = query.format_result({})
    assert isinstance(out, str)
    assert "no sources" in out.lower()


# --------------------------- resolve_config ---------------------------

def test_resolve_config_reads_env():
    url, key = query.resolve_config({"LIGHTRAG_URL": "http://x:9621", "LIGHTRAG_API_KEY": "secret"})
    assert url == "http://x:9621"
    assert key == "secret"


def test_resolve_config_defaults_url_when_unset():
    url, key = query.resolve_config({"LIGHTRAG_API_KEY": "secret"})
    assert url == query.DEFAULT_URL
    assert key == "secret"


def test_resolve_config_raises_without_key():
    with pytest.raises(query.RagConfigError):
        query.resolve_config({"LIGHTRAG_URL": "http://x:9621"})


# --------------------------- main (soft-fail behavior) ---------------------------

def test_main_success_prints_answer_and_returns_zero(monkeypatch, capsys):
    monkeypatch.setattr(query, "urlopen", lambda req, timeout=None: FakeResponse(SAMPLE))
    rc = query.main(
        ["--mode", "hybrid", "what about berlin"],
        env={"LIGHTRAG_URL": "http://rag:9621", "LIGHTRAG_API_KEY": "k"},
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "You have Misha in Berlin" in out
    assert "People/Misha.md" in out


def test_main_soft_fails_on_connection_error(monkeypatch, capsys):
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(query, "urlopen", boom)
    rc = query.main(["q"], env={"LIGHTRAG_URL": "http://rag:9621", "LIGHTRAG_API_KEY": "k"})
    combined = capsys.readouterr()
    text = combined.out + combined.err
    assert rc != 0
    assert "rag-query" in text.lower() and "fail" in text.lower()


def test_main_soft_fails_on_http_error(monkeypatch, capsys):
    def http_err(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(query, "urlopen", http_err)
    rc = query.main(["q"], env={"LIGHTRAG_URL": "http://rag:9621", "LIGHTRAG_API_KEY": "k"})
    text = capsys.readouterr().err
    assert rc != 0
    assert "503" in text


def test_main_soft_fails_without_api_key(capsys):
    rc = query.main(["q"], env={"LIGHTRAG_URL": "http://rag:9621"})
    text = capsys.readouterr().err
    assert rc != 0
    assert "LIGHTRAG_API_KEY" in text


def test_main_rejects_invalid_mode(capsys):
    rc = query.main(["--mode", "bogus", "q"], env={"LIGHTRAG_API_KEY": "k"})
    text = capsys.readouterr().err
    assert rc != 0
    assert "mode" in text.lower()
