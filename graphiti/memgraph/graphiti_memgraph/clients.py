# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's own defaults for what graphiti-core would otherwise get from OpenAI.

graphiti-core 0.28.2 builds an OpenAI embedder and an OpenAI reranker for any Graphiti() not given
one, and both refuse to start without OPENAI_API_KEY. patch_graphiti.py points those defaults here:

  * local_embedder(): the stack's embedder service (embedder/, voyage-4-nano, 1024 dimensions) over
    OpenAI's /v1/embeddings. It takes no key; OpenAI's client wants one, so it gets a placeholder.
  * PassthroughReranker: the cross-encoder slot. This stack searches with graphiti's RRF recipes,
    which never call a cross-encoder, so it only has to exist; asked anyway, it keeps the order it
    was given (the candidates arrive best first).
"""
from __future__ import annotations

from graphiti_core.cross_encoder.client import CrossEncoderClient

EMBEDDER_URL = "http://embedder:8000/v1"
EMBEDDER_MODEL = "voyage-4-nano"
DIMENSIONS = 1024


def local_embedder():
    from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
    return OpenAIEmbedder(config=OpenAIEmbedderConfig(api_key="local", base_url=EMBEDDER_URL,
                                                      embedding_model=EMBEDDER_MODEL, embedding_dim=DIMENSIONS))


class PassthroughReranker(CrossEncoderClient):
    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        n = len(passages)
        return [(p, 1.0 - i / n) for i, p in enumerate(passages)]
