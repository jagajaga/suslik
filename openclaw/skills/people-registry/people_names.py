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
import difflib
import re
import unicodedata

from anyascii import anyascii

NORM_SCHEME = "anyascii-1"   # bump when key() changes: the registry recomputes stored norms
# The least confidence at which a name guessed from a conversation (scripts/infer-aliases.py, scripts/name-from-conversations.py) is
# taken as the other person's name; below it the guess is used nowhere.
GUESS_MIN_CONFIDENCE = 0.7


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


def same_word(a: str, b: str) -> bool:
    """Two folded name words that are one name spelt differently ("pavel" / "pavlo", "dmitry" / "dmitrii",
    "zhirkov" / "jirkov") or one cut short ("nik" / "nikita", "yegor" / "egor"). Short names that look alike
    keep apart by their first letter ("ilya" / "olya", "sasha" / "masha"). Forms that share no spelling (a
    diminutive such as "pasha" for "pavel") are not guessed here: the registry learns them from people who go by
    both (people_match.given_pairs)."""
    if a == b:
        return True
    if not a or not b:
        return False
    short = min(len(a), len(b))
    if short >= 3 and a[0] == b[0] and (a.startswith(b) or b.startswith(a)):
        return True
    if short >= 4 and (a.endswith(b) or b.endswith(a)) and abs(len(a) - len(b)) <= 1:
        return True
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    if a[0] == b[0]:
        return edits(a, b) <= max(2, short // 3) and ratio >= 0.6
    return short >= 6 and edits(a, b) <= 2 and ratio >= 0.75


def name_conflict(name: str, other: str, known=frozenset()) -> bool:
    """True when `other` is not clearly a name of the person called `name`: no word of it is a word of the name, or
    both keep a word the other lacks after pairing equal words while their first words differ (another first name
    with the same surname: "Evan Smith" for "Peter Smith"; "Peter Jones" for "Peter Smith" is a surname, a label or
    a maiden name, no conflict of first names).
    A part of the name ("Pavel" for "Pavel Petrov"), a longer form ("Pavel Petrov Ivanovich") and spellings
    (same_word) are no conflict. `known`: sorted pairs of folded words already known to be one name (learned from
    the registry, or confirmed by the owner)."""
    a = [w for w in (fold(t) for t in tokens(name)) if w]
    b = [w for w in (fold(t) for t in tokens(other)) if w]
    if not a or not b:
        return False

    def one(x, y):
        return same_word(x, y) or tuple(sorted((x, y))) in known

    left = list(a)
    extra = []
    for w in b:
        hit = next((x for x in left if one(w, x)), None)
        if hit is None:
            extra.append(w)
        else:
            left.remove(hit)
    if len(extra) == len(b):
        return True
    return bool(left) and bool(extra) and not one(a[0], b[0])


def edits(a: str, b: str) -> int:
    """Levenshtein distance between two strings."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]
