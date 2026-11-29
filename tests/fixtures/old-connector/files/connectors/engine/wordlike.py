# SPDX-License-Identifier: AGPL-3.0-only
"""What counts as a word, for the no-vocabularies rule (docs/NO_VOCABULARIES.md).

One predicate shared by scripts/check_vocabularies.py (which scans the code) and the connector
definition loader (which refuses a definition that carries a list of words), so "a list of words"
means the same thing in both. Stdlib only: the engine runs in the sandbox image."""
import re

# A collection or a pattern is a vocabulary when it holds at least this many word-like strings.
MIN_WORDS = 4

_WORDLIKE = re.compile(r"^[^\W\d_]+(?:[-'’ ][^\W\d_]+)*$")
_CAMEL = re.compile(r"[a-z][A-Z]")


def wordlike(s: str, caps: bool = False) -> bool:
    """Letters only, any script; a phrase of up to three words (a longer one is a message). Not an
    identifier (camelCase) and, in a collection, not a protocol constant in capitals (GET, EUR,
    HIGH); an alternative of a pattern in capitals (NFT|HR) still counts."""
    s = s.strip()
    return (bool(s) and bool(_WORDLIKE.match(s)) and not _CAMEL.search(s) and len(s.split()) <= 3
            and (caps or not (len(s) > 1 and s.upper() == s)))
