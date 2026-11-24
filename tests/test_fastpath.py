# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for graphiti-feeder/fastpath.py.

All tests use FAKE embeddings — no network / OpenAI calls.
The decision function (should_extract) is pure, so these are fast unit tests.
"""

import math
import sys
import os

import pytest

# graphiti-feeder is on sys.path via conftest.py
from fastpath import should_extract, _count_tokens, _cosine

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def unit_vec(dims: int, nonzero_idx: int) -> list[float]:
    """Return a unit vector with 1.0 at *nonzero_idx* and 0.0 elsewhere."""
    v = [0.0] * dims
    v[nonzero_idx] = 1.0
    return v


def scaled_vec(base: list[float], scale: float) -> list[float]:
    return [x * scale for x in base]


def near_vec(v: list[float], noise: float = 0.01) -> list[float]:
    """Return a vector very close to v (cosine ~ 1) by adding tiny noise."""
    w = [x + noise for x in v]
    # re-normalise
    mag = math.sqrt(sum(x * x for x in w))
    return [x / mag for x in w]


# ---------------------------------------------------------------------------
# _cosine helpers
# ---------------------------------------------------------------------------

def test_cosine_orthogonal():
    a = unit_vec(3, 0)
    b = unit_vec(3, 1)
    assert _cosine(a, b) == pytest.approx(0.0)


def test_cosine_identical():
    a = [1.0, 2.0, 3.0]
    assert _cosine(a, a) == pytest.approx(1.0)


def test_cosine_near_identical():
    a = [1.0, 0.0, 0.0]
    b = near_vec(a, noise=0.001)
    assert _cosine(a, b) > 0.999


# ---------------------------------------------------------------------------
# _count_tokens
# ---------------------------------------------------------------------------

def test_count_tokens_empty():
    assert _count_tokens("") == 0


def test_count_tokens_only_stopwords():
    body = "[2024-01-01 10:00] Alice: yes okay the and"
    assert _count_tokens(body) == 0


def test_count_tokens_substantive():
    body = "[2024-01-01 10:00] Alice: meeting tomorrow office project presentation"
    count = _count_tokens(body)
    assert count >= 4  # meeting, tomorrow, office, project, presentation


def test_count_tokens_strips_url():
    body = "[2024-01-01 10:00] Alice: check https://example.com for details"
    # "check" (5 chars, ok), "for" (3 chars but stopword-ish? not in list), "details"
    count = _count_tokens(body)
    assert count >= 2  # "check", "details" at minimum


# ---------------------------------------------------------------------------
# should_extract — low-content
# ---------------------------------------------------------------------------

def test_low_content_skips():
    """An episode with fewer than min_tokens substantive words is skipped."""
    body = "[2024-01-01 10:00] Alice: ok\n[2024-01-01 10:01] Bob: yes"
    extract, reason = should_extract(body, [], min_tokens=8)
    assert not extract
    assert reason == "low-content"


def test_low_content_boundary_extracts():
    """An episode with exactly min_tokens words is NOT low-content."""
    # 8 distinct 4-letter words that are not stopwords
    words = "cats dogs fish tree home road lamp desk"  # 8 tokens
    body = f"[2024-01-01 10:00] Alice: {words}"
    extract, reason = should_extract(body, [], min_tokens=8)
    assert extract
    assert reason == ""


def test_substantive_novel_extracts():
    """A rich episode with no near-dups should always extract."""
    body = (
        "[2024-01-01 10:00] Alice: We discussed the product roadmap for next quarter.\n"
        "[2024-01-01 10:05] Bob: Agreed, the infrastructure migration needs to be prioritized first."
    )
    extract, reason = should_extract(body, [], min_tokens=8)
    assert extract
    assert reason == ""


# ---------------------------------------------------------------------------
# should_extract — near-dup
# ---------------------------------------------------------------------------

def test_near_dup_skips():
    """An episode whose embedding is cosine-similar to a prior one is skipped."""
    dims = 16
    prior_emb = unit_vec(dims, 0)
    # candidate embedding very close to prior (cosine ~ 1.0 > 0.93)
    candidate_emb = near_vec(prior_emb, noise=0.001)

    # Build a substantive body so it passes low-content check
    body = (
        "[2024-01-01 10:00] Alice: We discussed the quarterly product roadmap and infrastructure plans.\n"
        "[2024-01-01 10:05] Bob: Agreed, the migration should be prioritized before the feature work."
    )
    # recent_embs = [prior, candidate] — candidate is the LAST element (the one being tested)
    recent_embs = [prior_emb, candidate_emb]
    extract, reason = should_extract(body, recent_embs, dup_threshold=0.93, min_tokens=8)
    assert not extract
    assert reason == "near-dup"


def test_orthogonal_episode_extracts():
    """An episode semantically distant from prior episodes should extract."""
    dims = 16
    prior_emb = unit_vec(dims, 0)
    candidate_emb = unit_vec(dims, 1)  # orthogonal — cosine = 0.0

    body = (
        "[2024-01-01 10:00] Alice: Completely different topic — birthday party planning for Saturday.\n"
        "[2024-01-01 10:05] Bob: Great, the venue booking is confirmed and the catering looks wonderful."
    )
    recent_embs = [prior_emb, candidate_emb]
    extract, reason = should_extract(body, recent_embs, dup_threshold=0.93, min_tokens=8)
    assert extract
    assert reason == ""


def test_first_episode_in_namespace_extracts():
    """With no prior embeddings, any substantive episode must extract."""
    body = (
        "[2024-01-01 10:00] Alice: Planning meeting for the new product launch next month.\n"
        "[2024-01-01 10:05] Bob: Budget approved, timeline confirmed, team assigned."
    )
    extract, reason = should_extract(body, [], min_tokens=8)
    assert extract
    assert reason == ""


def test_low_content_takes_precedence_over_dup():
    """Low-content check runs first; a trivial near-dup episode reports low-content."""
    dims = 16
    prior_emb = unit_vec(dims, 0)
    candidate_emb = near_vec(prior_emb)
    body = "[2024-01-01 10:00] Alice: ok"  # trivial
    recent_embs = [prior_emb, candidate_emb]
    extract, reason = should_extract(body, recent_embs, dup_threshold=0.93, min_tokens=8)
    assert not extract
    assert reason == "low-content"


# ---------------------------------------------------------------------------
# Threshold boundary
# ---------------------------------------------------------------------------

def test_dup_threshold_boundary():
    """Cosine exactly AT threshold is a dup; just below is not."""
    dims = 1024
    # Two vectors with cosine exactly 0.93: v2 = 0.93*v1 + sqrt(1-0.93^2)*v_perp
    v1 = unit_vec(dims, 0)
    v_perp = unit_vec(dims, 1)
    cos_val = 0.93
    sin_val = math.sqrt(1 - cos_val ** 2)
    v_at = [cos_val * v1[i] + sin_val * v_perp[i] for i in range(dims)]

    body = (
        "[2024-01-01 10:00] Alice: Detailed discussion about the project timeline and team allocation "
        "covering multiple departments and quarterly goals in the organization."
    )

    # at threshold => dup
    recent_at = [v1, v_at]
    extract_at, reason_at = should_extract(body, recent_at, dup_threshold=0.93, min_tokens=8)
    assert not extract_at
    assert reason_at == "near-dup"

    # just below threshold (cos = 0.92) => not dup
    cos_low = 0.92
    sin_low = math.sqrt(1 - cos_low ** 2)
    v_below = [cos_low * v1[i] + sin_low * v_perp[i] for i in range(dims)]
    recent_below = [v1, v_below]
    extract_below, _ = should_extract(body, recent_below, dup_threshold=0.93, min_tokens=8)
    assert extract_below


# ---------------------------------------------------------------------------
# The embedder follows the EMBEDDING_* settings (no network: a fake OpenAI module)
# ---------------------------------------------------------------------------

import types

import embedding


def test_embedding_config_defaults_are_todays_embedder():
    c = embedding.embedding_config({"OPENAI_API_KEY": "ok"})
    assert c == {"provider": "openai", "model": "text-embedding-3-small", "dimensions": 1536, "base_url": "",
                 "api_key": "ok", "send_dimensions": True}
    assert embedding.request_args(c) == {"model": "text-embedding-3-small", "dimensions": 1536}


def test_embedding_config_follows_the_settings():
    env = {"OPENAI_API_KEY": "ok", "EMBEDDING_API_KEY": "ek", "EMBEDDING_PROVIDER": "openai-compatible",
           "EMBEDDING_MODEL": "some-embedder", "EMBEDDING_DIMENSIONS": "768",
           "EMBEDDING_BASE_URL": "http://embedder:8080/v1"}
    c = embedding.embedding_config(env)
    assert (c["provider"], c["model"], c["dimensions"], c["base_url"], c["api_key"]) == (
        "openai-compatible", "some-embedder", 768, "http://embedder:8080/v1", "ek")
    assert embedding.request_args(c) == {"model": "some-embedder", "dimensions": 768}
    # openai-compatible: dimensions go to the endpoint only when set explicitly
    implicit = embedding.embedding_config({**env, "EMBEDDING_DIMENSIONS": ""})
    assert implicit["dimensions"] == 1536 and embedding.request_args(implicit) == {"model": "some-embedder"}
    # openai: only text-embedding-3-* take dimensions
    ada = embedding.embedding_config({"EMBEDDING_MODEL": "text-embedding-ada-002"})
    assert embedding.request_args(ada) == {"model": "text-embedding-ada-002"}
    large = embedding.embedding_config({"EMBEDDING_MODEL": "text-embedding-3-large", "EMBEDDING_DIMENSIONS": "3072"})
    assert embedding.request_args(large) == {"model": "text-embedding-3-large", "dimensions": 3072}
    with pytest.raises(ValueError):
        embedding.embedding_config({"EMBEDDING_PROVIDER": "voyage"})


def test_old_feeder_embed_overrides_still_win():
    c = embedding.embedding_config({"EMBEDDING_MODEL": "text-embedding-3-small", "EMBEDDING_DIMENSIONS": "1536",
                                    "FEEDER_EMBED_MODEL": "text-embedding-3-large", "FEEDER_EMBED_DIM": "3072"})
    assert (c["model"], c["dimensions"]) == ("text-embedding-3-large", 3072)


def _fake_openai(monkeypatch, calls):
    class _Embeddings:
        def create(self, **kw):
            calls.append(("create", kw))
            return types.SimpleNamespace(data=[types.SimpleNamespace(index=i, embedding=[float(i)])
                                               for i in range(len(kw["input"]))])

    class OpenAI:
        def __init__(self, **kw):
            calls.append(("client", kw))
            self.embeddings = _Embeddings()

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=OpenAI))


def test_fastpath_embed_uses_the_configured_embedder(monkeypatch):
    import fastpath
    calls = []
    _fake_openai(monkeypatch, calls)
    for k in ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS", "EMBEDDING_BASE_URL",
              "FEEDER_EMBED_MODEL", "FEEDER_EMBED_DIM"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    assert fastpath.embed(["a", "b"]) == [[0.0], [1.0]]
    assert calls == [("client", {"api_key": "ok"}),
                     ("create", {"model": "text-embedding-3-small", "input": ["a", "b"], "dimensions": 1536})]
    calls.clear()
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai-compatible")
    monkeypatch.setenv("EMBEDDING_API_KEY", "ek")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://embedder:8080/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "some-embedder")
    fastpath.embed(["a"])
    assert calls == [("client", {"api_key": "ek", "base_url": "http://embedder:8080/v1"}),
                     ("create", {"model": "some-embedder", "input": ["a"]})]


def test_embedding_config_for_the_local_embedder():
    c = embedding.embedding_config({"EMBEDDING_PROVIDER": "local", "OPENAI_API_KEY": "sk-real"})
    assert c == {"provider": "local", "model": "voyage-4-nano", "dimensions": 1024,
                 "base_url": "http://embedder:8000/v1", "api_key": "local", "send_dimensions": True}
    assert embedding.client_args(c) == {"api_key": "local", "base_url": "http://embedder:8000/v1"}
    # ingestion embeds documents: no input_type (the server's default is the document prompt)
    assert embedding.request_args(c) == {"model": "voyage-4-nano", "dimensions": 1024}
    c = embedding.embedding_config({"EMBEDDING_PROVIDER": "local", "EMBEDDING_DIMENSIONS": "256"})
    assert c["dimensions"] == 256 and embedding.request_args(c)["dimensions"] == 256
