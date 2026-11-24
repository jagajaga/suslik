# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's embedder, as config/instance.env's EMBEDDING_* settings describe it.

One place for the feeders (feeder.py's Graphiti sink and fastpath.py's near-duplicate check); the
graph-tools image and the Memgraph adapter read the same settings with their own small copies, since
they ship in other images. Defaults are OpenAI text-embedding-3-small at 1536 dimensions.

    EMBEDDING_PROVIDER    openai (key OPENAI_API_KEY) | openai-compatible (key EMBEDDING_API_KEY) |
                          local (the stack's own embedder service, voyage-4-nano; no key)
    EMBEDDING_MODEL       model name                   (FEEDER_EMBED_MODEL, if set, wins)
    EMBEDDING_DIMENSIONS  vector length, default 1536, local 1024  (FEEDER_EMBED_DIM, if set, wins)
    EMBEDDING_BASE_URL    the endpoint's /v1 address; empty = OpenAI's, or the embedder service's

The feeders embed documents (facts, names, episode bodies): they send no input_type, and the
local embedder's default is its document prompt.
"""
from __future__ import annotations

import os

DEFAULT_MODEL = "text-embedding-3-small"
DEFAULT_DIMENSIONS = 1536
KEYS = {"openai": "OPENAI_API_KEY", "openai-compatible": "EMBEDDING_API_KEY", "local": None}
# The local embedder (embedder/, compose service `embedder`) takes no key; OpenAI's client wants one,
# so it gets this placeholder (never OpenAI's key).
LOCAL = {"model": "voyage-4-nano", "dimensions": 1024, "base_url": "http://embedder:8000/v1", "api_key": "local"}


def embedding_config(env=None) -> dict:
    env = os.environ if env is None else env
    provider = (env.get("EMBEDDING_PROVIDER") or "openai").strip().lower()
    if provider not in KEYS:
        raise ValueError(f"EMBEDDING_PROVIDER={provider!r}: must be one of {', '.join(KEYS)}")
    dims = (env.get("FEEDER_EMBED_DIM") or env.get("EMBEDDING_DIMENSIONS") or "").strip()
    if provider == "local":
        return {"provider": provider, "model": env.get("FEEDER_EMBED_MODEL") or env.get("EMBEDDING_MODEL") or LOCAL["model"],
                "dimensions": int(dims or LOCAL["dimensions"]),
                "base_url": env.get("EMBEDDING_BASE_URL") or LOCAL["base_url"], "api_key": LOCAL["api_key"],
                "send_dimensions": True}
    model = env.get("FEEDER_EMBED_MODEL") or env.get("EMBEDDING_MODEL") or DEFAULT_MODEL
    return {
        "provider": provider, "model": model, "dimensions": int(dims or DEFAULT_DIMENSIONS),
        "base_url": env.get("EMBEDDING_BASE_URL") or "", "api_key": env.get(KEYS[provider]) or "",
        # OpenAI's text-embedding-3 models shorten on request; another endpoint gets the size only
        # when it was set, as not every server accepts the parameter
        "send_dimensions": model.startswith("text-embedding-3") if provider == "openai" else bool(dims),
    }


def request_args(cfg: dict) -> dict:
    """The model (and size, where the model takes one) for an embeddings.create call."""
    return {"model": cfg["model"], **({"dimensions": cfg["dimensions"]} if cfg["send_dimensions"] else {})}


def client_args(cfg: dict) -> dict:
    """Arguments for an OpenAI client pointed at the configured endpoint."""
    return {"api_key": cfg["api_key"], **({"base_url": cfg["base_url"]} if cfg["base_url"] else {})}
