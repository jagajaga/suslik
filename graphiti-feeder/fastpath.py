# SPDX-License-Identifier: AGPL-3.0-only
"""fastpath.py — Low-content + near-dup fast-path for feeder.py.

Controlled by FEEDER_FASTPATH env var (default OFF).  When OFF, feeder.py
behaviour is byte-identical to before this file existed.

Public API
----------
should_extract(text, recent_embs, *, dup_threshold, min_tokens, common) -> (bool, str)
    Pure decision: returns (True, "") to proceed with LLM extraction, or
    (False, reason) to skip.  No I/O — safe to call in tests with fake embs.

common_words(documents, share) -> frozenset[str]
    The words that occur in a large share of the documents: the owner's own filler words.

embed(texts) -> list[list[float]]
    Thin client of the graph's embedder (the stack's embedder service, embedding.py).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# voyage-4-nano's cosines run higher than OpenAI's text-embedding-3 (median of unrelated facts 0.48
# against 0.25). 0.94 here makes the same calls 0.93 made with OpenAI's vectors (F1 0.89 on 12.5 M
# pairs of the owner's facts, embedded by both, 2026-11-24).
DEFAULT_DUP_THRESHOLD = 0.94
DEFAULT_MIN_TOKENS = 8

# Words too common to count as content are not listed: they are measured. A word that occurs in
# at least COMMON_SHARE of the owner's chat-days (any language) is filler for this owner. 0.2
# keeps about twenty words on a large archive of chat-days and skips fewer episodes than the hand-written
# list it replaced did (a scratch measurement).
COMMON_SHARE = 0.2
_WORD_RE = re.compile(r"[^\W\d_]{3,}")

# Strip URLs, emoji, @mentions/hashtags
_NOISE_RE = re.compile(
    r"https?://\S+|www\.\S+"        # URLs
    r"|[\U0001F300-\U0001FFFF]"     # emoji block
    r"|[@#]\w+",                    # mentions / hashtags
    re.UNICODE,
)


# ---------------------------------------------------------------------------
# Decision logic (pure — no I/O)
# ---------------------------------------------------------------------------

def words(episode_body: str) -> list[str]:
    """Lower-cased words (3+ letters, any script) of an episode body's message texts."""
    lines: list[str] = []
    for line in episode_body.splitlines():
        # Strip "[YYYY-MM-DD HH:MM] Sender: " prefix
        colon = line.find(": ", 10)
        lines.append(line[colon + 2:] if colon != -1 else line)
    text = _NOISE_RE.sub(" ", " ".join(lines))
    return [w.lower() for w in _WORD_RE.findall(text)]


def common_words(documents: Iterable[Iterable[str]], share: float = COMMON_SHARE) -> frozenset[str]:
    """Words found in at least `share` of the documents (each an iterable of words)."""
    df: Counter[str] = Counter()
    n = 0
    for doc in documents:
        n += 1
        df.update(set(doc))
    return frozenset(w for w, k in df.items() if n and k / n >= share)


def _count_tokens(episode_body: str, common: frozenset[str] = frozenset()) -> int:
    """Count substantive words in an episode body: those not in `common`."""
    return sum(1 for w in words(episode_body) if w not in common)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity between two equal-length float vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def should_extract(
    text: str,
    recent_embs: Sequence[Sequence[float]],
    *,
    dup_threshold: float = DEFAULT_DUP_THRESHOLD,
    min_tokens: int = DEFAULT_MIN_TOKENS,
    common: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """Decide whether the episode warrants LLM extraction.

    Parameters
    ----------
    text:
        The episode body (speaker-prefixed lines as built by build_episodes).
    recent_embs:
        Embeddings of earlier episodes in the SAME namespace (per-chat window).
        Can be empty (first episode in a namespace always extracts).
    dup_threshold:
        Cosine similarity cutoff for near-dup detection (default 0.94).
    min_tokens:
        Minimum substantive-token count below which the episode is low-content
        (default 8).
    common:
        Words that do not count as content (common_words() over the owner's chats).

    Returns
    -------
    (True, "")        — extract (normal path)
    (False, reason)   — skip; reason is one of "low-content" or "near-dup"
    """
    if _count_tokens(text, common) < min_tokens:
        return False, "low-content"

    if recent_embs:
        # We need the embedding of text to compare — caller passes it via
        # recent_embs only after they have embedded it.  The integration in
        # feeder.py embeds FIRST, then calls should_extract with that embedding
        # already appended to recent_embs (or it passes a candidate_emb).
        # Actually the API is simpler: the CALLER passes the *candidate* embedding
        # as the LAST element of recent_embs so this function stays pure.
        # See feeder.py integration for usage.
        candidate = recent_embs[-1]
        prior = recent_embs[:-1]
        if prior:
            max_cos = max(_cosine(candidate, p) for p in prior)
            if max_cos >= dup_threshold:
                return False, "near-dup"

    return True, ""


# ---------------------------------------------------------------------------
# Embedding helper (thin client of the graph's embedder)
# ---------------------------------------------------------------------------

def embed(texts: list[str]) -> list[list[float]]:
    """Embed *texts* with the graph's embedder (embedding.py)."""
    from openai import OpenAI  # lazy import — keeps tests fast
    import embedding

    cfg = embedding.embedding_config()
    client = OpenAI(**embedding.client_args(cfg))
    resp = client.embeddings.create(**embedding.request_args(cfg), input=texts)
    ordered = sorted(resp.data, key=lambda x: x.index)
    return [item.embedding for item in ordered]
