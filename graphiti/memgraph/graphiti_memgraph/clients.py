# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's own defaults for what graphiti-core would otherwise get from OpenAI.

graphiti-core 0.28.2 builds an OpenAI LLM client, embedder and reranker for any Graphiti() not given
one, and all three refuse to start without OPENAI_API_KEY. patch_graphiti.py points those defaults here:

  * local_embedder(): the stack's embedder service (embedder/, voyage-4-nano, 1024 dimensions) over
    OpenAI's /v1/embeddings. It takes no key; OpenAI's client wants one, so it gets a placeholder.
  * PassthroughReranker: the cross-encoder slot. This stack searches with graphiti's RRF recipes,
    which never call a cross-encoder, so it only has to exist; asked anyway, it keeps the order it
    was given (the candidates arrive best first).
  * NoExtractionClient: the LLM slot when no extraction key is set (graphiti-mcp's own factory then
    hands Graphiti none: a local model, or a Claude subscription without the optional OpenAI key). The
    server starts and searches; only extraction (adding to the graph) fails, with one clear error and
    no retry, instead of the whole server restarting forever. GRAPH_STATE says the graph is off then.
"""
from __future__ import annotations

from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.llm_client.client import LLMClient
from graphiti_core.llm_client.config import LLMConfig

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


class ExtractionKeyMissing(RuntimeError):
    """Raised for every extraction call of a graph that has no key for its extraction model."""


NO_KEY = ("the graph has no API key for its extraction model, so it cannot add facts (searching still works): "
          "./install secret OPENAI_API_KEY (or ANTHROPIC_API_KEY, whichever GRAPH_MCP_LLM_PROVIDER names)")


class NoExtractionClient(LLMClient):
    def __init__(self) -> None:
        super().__init__(LLMConfig(api_key=None), cache=False)

    async def _generate_response(self, messages, response_model=None, max_tokens=0, model_size=None):
        raise ExtractionKeyMissing(NO_KEY)
