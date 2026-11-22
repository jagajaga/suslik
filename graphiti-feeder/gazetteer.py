# SPDX-License-Identifier: AGPL-3.0-only
"""Zero-LLM roster gazetteer mention extractor (Move #1).

Port of gbrain's ``by-mention.ts`` maximal-munch algorithm to Python.
Pure module — no I/O, no side effects, no mutation of inputs.

Algorithm:
- ``build_gazetteer``: index every lowercased canonical + alias -> uid.
  Drop names shorter than min_len; drop names in the ignore set.
  Bucket by first token; within each bucket sort longest-first (maximal munch).
- ``find_mentions``: tokenise text with Unicode word-boundary awareness;
  at each token offset pick the longest matching gazetteer entry (longest-match-
  wins); first-mention-per-uid dedup; skip self_uid.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Mention:
    uid: str
    name: str   # display name (canonical or alias that matched)
    start: int  # char offset in original text where match starts
    end: int    # char offset in original text where match ends (exclusive)


class _Entry(NamedTuple):
    uid: str
    name: str          # original form (canonical or alias) for display
    tokens: list[str]  # lowercased token sequence


# Gazetteer: first-token -> list[_Entry] sorted longest-first
Gazetteer = dict[str, list[_Entry]]

# ---------------------------------------------------------------------------
# Tokeniser — Unicode-aware: \w matches Unicode letters + digits + underscore.
# We use \w+ which correctly handles Cyrillic, accented chars, etc.
# Underscore is part of \w but rare in names; harmless for our use-case.
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _tokenize(text: str) -> list[tuple[str, int, int]]:
    """Return [(lowercase_token, start, end), ...] for every word-like run."""
    return [(m.group().lower(), m.start(), m.end()) for m in _TOKEN_RE.finditer(text)]


# ---------------------------------------------------------------------------
# Gazetteer construction
# ---------------------------------------------------------------------------


def build_gazetteer(
    roster: dict,
    *,
    min_len: int = 3,
    ignore: set[str] | None = None,
) -> Gazetteer:
    """Build a first-token-keyed gazetteer from a roster dict.

    Roster shape: {uid: {canonical: str, aliases: list[str], ...}}

    Names shorter than ``min_len`` chars (Unicode length) and names in
    ``ignore`` are excluded.  Aliases resolve to the same uid as their
    canonical entry.  Each bucket is sorted longest-first so maximal-munch
    can stop at the first match.
    """
    ignore_set: set[str] = set() if ignore is None else ignore
    gaz: Gazetteer = {}

    for uid, entry in roster.items():
        names: list[str] = []
        canonical: str = entry.get("canonical") or ""
        if canonical:
            names.append(canonical)
        for alias in entry.get("aliases") or []:
            if alias:
                names.append(alias)

        for name in names:
            if len(name) < min_len:
                continue
            if name in ignore_set:
                continue
            tokens = [t for t, _, _ in _tokenize(name)]
            if not tokens:
                continue
            # Also enforce min_len on the first (and only, for single-word) token.
            if len(tokens) == 1 and len(tokens[0]) < min_len:
                continue

            first = tokens[0]
            gaz.setdefault(first, []).append(_Entry(uid=uid, name=name, tokens=tokens))

    # Sort each bucket longest-first for maximal-munch.
    for bucket in gaz.values():
        bucket.sort(key=lambda e: len(e.tokens), reverse=True)

    return gaz


# ---------------------------------------------------------------------------
# Mention scanner
# ---------------------------------------------------------------------------


def find_mentions(
    text: str,
    gaz: Gazetteer,
    *,
    self_uid: str | None = None,
) -> list[Mention]:
    """Scan ``text`` and return roster mentions using maximal-munch longest-match.

    Rules (ported from gbrain by-mention.ts):
    - Tokenise text with Unicode word boundaries (``\\w+``).
    - At each token offset: look up the first token in the gazetteer bucket;
      try entries longest-first; the first entry whose full token sequence
      matches consecutive body tokens wins (maximal munch).
    - Advance the cursor by the number of matched tokens (consuming them).
    - First-mention-per-uid dedup: once a uid is emitted it is skipped.
    - self_uid entries are always skipped.
    - Non-matching tokens advance the cursor by 1.
    """
    if not text or not gaz:
        return []

    body_tokens = _tokenize(text)  # [(lower, start, end), ...]
    if not body_tokens:
        return []

    out: list[Mention] = []
    seen_uids: set[str] = set()
    i = 0
    n = len(body_tokens)

    while i < n:
        tok_lower, tok_start, _tok_end = body_tokens[i]
        bucket = gaz.get(tok_lower)
        if bucket is None:
            i += 1
            continue

        # Maximal-munch: bucket is pre-sorted longest-first.
        matched_entry: _Entry | None = None
        matched_len = 0

        for entry in bucket:
            entry_len = len(entry.tokens)
            if i + entry_len > n:
                continue  # not enough tokens left in text
            # Check all tokens of the entry against the body sequence.
            if all(
                body_tokens[i + k][0] == entry.tokens[k]
                for k in range(entry_len)
            ):
                matched_entry = entry
                matched_len = entry_len
                break  # longest-first -> first match is the winner

        if matched_entry is None:
            i += 1
            continue

        # Guards: self-link + first-mention dedup.
        if matched_entry.uid == self_uid or matched_entry.uid in seen_uids:
            i += matched_len
            continue

        # Span covers first token start -> last matched token end.
        _last_lower, _last_start, last_end = body_tokens[i + matched_len - 1]
        out.append(Mention(
            uid=matched_entry.uid,
            name=matched_entry.name,
            start=tok_start,
            end=last_end,
        ))
        seen_uids.add(matched_entry.uid)
        i += matched_len

    return out
