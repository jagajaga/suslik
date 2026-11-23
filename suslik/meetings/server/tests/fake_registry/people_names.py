# SPDX-License-Identifier: AGPL-3.0-only
"""Test stand-in for the bot's people_names: lowercase folding only (no transliteration)."""
import re


def tokens(name: str) -> list[str]:
    return [w for w in re.findall(r"[^\W\d_][^\W\d_'\-]*", name or "") if len(w) > 1]


def fold(token: str) -> str:
    return token.strip().lower()


def key(name: str) -> str:
    return " ".join(sorted(fold(t) for t in tokens(name)))
