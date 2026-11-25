# SPDX-License-Identifier: AGPL-3.0-only
"""Name normalisation for identity resolution: one scheme for every stage.

key(name) is the same for the same name in any script, case, accent or word order:
  "Сергей Иванов", "Ivanov Sergey", "SERGEY IVANOV"  -> "ivanov sergey"
Transliteration is anyascii's (one maintained table for every script), so every stage that
compares names (graph-tools, meeting-sync, the feeders) agrees by using this module or the same
library. Spellings a person really goes by that transliterate differently ("Yulia" for "Юлия",
"Yuliya" by anyascii) are not guessed here: they are the person's aliases in the registry, learned
from the sources and from links already made (people_registry.Registry.remember_spellings), and
spelling candidates are judged by people_spelling.
"""
import re
import unicodedata

from anyascii import anyascii

NORM_SCHEME = "anyascii-1"   # bump when key() changes: the registry recomputes stored norms


def is_cyrillic(s: str) -> bool:
    return any(unicodedata.name(c, "").startswith("CYRILLIC") for c in s or "")


def translit(s: str) -> str:
    return anyascii(s or "").lower()


def fold(token: str) -> str:
    """One script-, case- and accent-insensitive form of a single name token (letters only;
    a doubled letter counts once: "Garry" == "Gary")."""
    t = translit(unicodedata.normalize("NFKC", token.strip()))
    t = "".join(c for c in t if c.isalpha())
    return re.sub(r"(.)\1+", r"\1", t)


def tokens(name: str) -> list[str]:
    """Name words (letters only; initials and noise like '(#123)' or emoji dropped)."""
    name = re.sub(r"\(#?[^)]*\)", " ", name or "")
    return [w for w in re.findall(r"[^\W\d_][^\W\d_'\-]*", name) if len(w) > 1]


def key(name: str) -> str:
    """Order-insensitive folded full name: 'Иванов Сергей' == 'Sergey Ivanov'."""
    return " ".join(sorted(f for f in (fold(t) for t in tokens(name)) if f))


def edits(a: str, b: str) -> int:
    """Levenshtein distance between two strings."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]
