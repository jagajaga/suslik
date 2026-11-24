# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's embedder: the stack's own embedder service (embedder/, compose service `embedder`),
voyage-4-nano on the CPU at 1024 dimensions. It is the only one: every vector in the graph and every
query vector must come from the same model.

One place for the feeders (feeder.py's Graphiti sink and fastpath.py's near-duplicate check); the
graph-tools image, graphiti/config.yaml and the Memgraph adapter (graphiti_memgraph/clients.py) carry
the same three values, since they ship in other images.

The feeders embed documents (facts, names, episode bodies): they send no input_type, and the
embedder's default is its document prompt.
"""
from __future__ import annotations

MODEL = "voyage-4-nano"
DIMENSIONS = 1024
BASE_URL = "http://embedder:8000/v1"
# The service takes no key; OpenAI's client wants one, so it gets this placeholder (never OpenAI's key).
API_KEY = "local"


def embedding_config(env=None) -> dict:
    """The embedder, as the consumers' clients need it (env is accepted for the callers' symmetry
    and ignored: nothing about the embedder is a setting any more)."""
    return {"model": MODEL, "dimensions": DIMENSIONS, "base_url": BASE_URL, "api_key": API_KEY}


def request_args(cfg: dict) -> dict:
    """The model and size for an embeddings.create call."""
    return {"model": cfg["model"], "dimensions": cfg["dimensions"]}


def client_args(cfg: dict) -> dict:
    """Arguments for an OpenAI client pointed at the embedder."""
    return {"api_key": cfg["api_key"], "base_url": cfg["base_url"]}
