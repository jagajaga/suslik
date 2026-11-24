# SPDX-License-Identifier: AGPL-3.0-only
"""fastpath.py — Low-content + near-dup fast-path for feeder.py.

Controlled by FEEDER_FASTPATH env var (default OFF).  When OFF, feeder.py
behaviour is byte-identical to before this file existed.

Public API
----------
should_extract(text, recent_embs, *, dup_threshold, min_tokens) -> (bool, str)
    Pure decision: returns (True, "") to proceed with LLM extraction, or
    (False, reason) to skip.  No I/O — safe to call in tests with fake embs.

embed(texts) -> list[list[float]]
    Thin client of the graph's embedder (the stack's embedder service, embedding.py).
"""

from __future__ import annotations

import re
from typing import Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# voyage-4-nano's cosines run higher than OpenAI's text-embedding-3 (median of unrelated facts 0.48
# against 0.25). 0.94 here makes the same calls 0.93 made with OpenAI's vectors (F1 0.89 on 12.5 M
# pairs of the owner's facts, embedded by both, 2026-11-24).
DEFAULT_DUP_THRESHOLD = 0.94
DEFAULT_MIN_TOKENS = 8

# Minimal English + Russian stopwords.  Intentionally small — we only want
# to filter pure-noise episodes, not anything with real content.
_STOPWORDS: frozenset[str] = frozenset({
    # English
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "was",
    "have", "has", "had", "its", "our", "this", "with", "that", "from",
    "they", "will", "been", "she", "him", "his", "her", "which", "when",
    "what", "who", "how", "get", "got", "did", "let", "yes", "yeah", "ok",
    "okay", "hey", "hm", "hmm", "lol", "haha", "ahh", "wow", "too",
    # Russian
    "это", "что", "как", "тоже", "там", "уже", "или", "нет", "да", "но",
    "вот", "был", "так", "есть", "она", "еще", "ещё", "все", "всё",
    "можно", "надо", "хорошо", "только", "потому", "тут", "где", "когда",
    "спасибо", "привет", "пока", "просто", "меня", "тебя", "него", "них",
    "ним", "его", "ее", "её", "мне", "тебе", "нас", "вас", "мы", "вы",
    "они", "оно", "себя", "сейчас", "потом", "ладно", "ага", "ок",
})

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

def _count_tokens(episode_body: str) -> int:
    """Count substantive words in an episode body (speaker-prefixed lines)."""
    lines: list[str] = []
    for line in episode_body.splitlines():
        # Strip "[YYYY-MM-DD HH:MM] Sender: " prefix
        colon = line.find(": ", 10)
        lines.append(line[colon + 2:] if colon != -1 else line)
    text = _NOISE_RE.sub(" ", " ".join(lines))
    words = re.findall(r"\b[A-Za-zА-Яа-яёЁ]{3,}\b", text)
    return sum(1 for w in words if w.lower() not in _STOPWORDS)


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

    Returns
    -------
    (True, "")        — extract (normal path)
    (False, reason)   — skip; reason is one of "low-content" or "near-dup"
    """
    if _count_tokens(text) < min_tokens:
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
