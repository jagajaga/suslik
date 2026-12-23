# SPDX-License-Identifier: AGPL-3.0-only
"""What an open question wants from his memory: desk-core -> desk-export (desk-open/wants/<ask>.json, never backed up).

desk-core writes one for each open ask it would draft (the person placed and confirmed, some part of theirs ticked):
{v, ask, person, words, text, at}, `text` the question as it was asked (its first TEXT letters: desk-export searches
by its meaning, on the graph's own embedder, nothing leaves the machine), `words` the question's own and its translations', casefolded, at most WORDS, none under
MIN_LEN letters, the language packs' helper words out (lang/*.json `helper_words`: "where", "know", "find"), which
would rank facts that merely hold them above the ones about the question's subject. desk-export also leaves out the
words too common in his own memory to pick anything (export.py DF_COMMON). desk-export picks that person's part rows by them (export.py compute_parts), says in
the person's manifest which wants it looked at (`asked`: ask -> at), and desk-core drafts only once it has. The file
goes when the ask closes.
"""
from __future__ import annotations

import functools
import glob
import json
import os
import re

import chains as CH
import proto as P

DIR = os.path.join(P.OPEN_DIR, "wants")
WORDS = 24
TEXT = 600
MIN_LEN = 4                        # shorter ones are mostly the joining words of a language and match inside others
STEM_FROM = 6                      # a word this long matches by its first letters, so endings do not hide a fact
_TOKEN = re.compile(r"[^\W_]+")
_ASK = re.compile(r"^(?:ak_[A-Z2-7]{16}|[0-9a-f]{32})$")        # a link ask, or a peer's frame id
_PERSON = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SENTENCE_END = re.compile(r"[.!?\u2026\n]\W*$")
HERE = os.path.dirname(os.path.abspath(__file__))


@functools.lru_cache(maxsize=1)
def helper_words() -> frozenset:
    """Every language pack's helper words, casefolded: a question's translations come in other languages than its own.
    A pack that cannot be read is an error (the image ships them all; a silent gap would bring the junk back)."""
    out = set()
    for path in sorted(glob.glob(os.path.join(HERE, "lang", "*.json"))):
        with open(path, encoding="utf-8") as f:
            out.update(w.casefold() for w in json.load(f).get("helper_words", []))
    return frozenset(out)


def words_of(texts) -> list:
    """The words a question is matched by: its own and its translations', casefolded, each once in the order they come,
    words of under MIN_LEN letters out, and helper words, except one written with a capital inside a sentence (a name:
    "did Will call"), at most WORDS. A question of helper words alone has none: it is matched by its meaning only (a fact
    that shares "have" with it says nothing)."""
    helpers = helper_words()
    out, seen = [], set()
    for text in texts:
        text = text if isinstance(text, str) else ""
        for m in _TOKEN.finditer(text):
            t = m.group()
            w = t.casefold()[:40]
            if len(w) < MIN_LEN or w in seen:
                continue
            seen.add(w)
            name = t[0].isupper() and text[:m.start()].strip() != "" and not _SENTENCE_END.search(text[:m.start()])
            if w not in helpers or name:
                out.append(w)
    return out[:WORDS]


def stem(w: str) -> str:
    """What a word matches a fact by: a word of STEM_FROM letters or more by its first ones (at least five), so
    "booking" finds "booked" and an inflected word finds its other endings."""
    return w[:max(5, len(w) - 3)] if len(w) >= STEM_FROM else w


def path(circles_dir: str, ask: str) -> str:
    return os.path.join(circles_dir, DIR, f"{ask}.json")


def write(circles_dir: str, ask: str, person: str, words: list, at: int, text: str = "") -> dict:
    """The ask's want, written atomically; one already there with the same words and text is kept as it is (its `at` stands,
    so a run that covered it still does). Returns the want as it is now."""
    old, text = read(circles_dir, ask), " ".join(text.split())[:TEXT]
    if old is not None and old["person"] == person and old["words"] == words and old["text"] == text:
        return old
    want = {"v": 2, "ask": ask, "person": person, "words": list(words), "text": text, "at": int(at)}
    CH.write_atomic(path(circles_dir, ask), json.dumps(want, ensure_ascii=False).encode(), mode=0o600)
    return want


def drop(circles_dir: str, ask: str) -> None:
    try:
        os.unlink(path(circles_dir, ask))
    except (FileNotFoundError, ValueError):
        pass


def _ok(w) -> bool:
    # exactly what write() makes: six fields, each checked below
    return isinstance(w, dict) and len(w) == 6 and w.get("v") == 2 and "at" in w \
        and isinstance(w.get("text"), str) and len(w["text"]) <= TEXT \
        and isinstance(w["ask"], str) and _ASK.match(w["ask"]) is not None \
        and isinstance(w["person"], str) and _PERSON.match(w["person"]) is not None \
        and isinstance(w["words"], list) and len(w["words"]) <= WORDS \
        and all(isinstance(x, str) and 1 < len(x) <= 40 for x in w["words"]) \
        and isinstance(w["at"], int) and not isinstance(w["at"], bool)


def read(circles_dir: str, ask: str) -> dict | None:
    """The ask's want, or None (none, or not of its shape)."""
    if not _ASK.match(ask or ""):
        return None
    try:
        with open(path(circles_dir, ask), encoding="utf-8") as f:
            w = json.load(f)
    except (OSError, ValueError):
        return None
    return w if _ok(w) and w["ask"] == ask else None


def read_all(circles_dir: str) -> list:
    """Every want of its shape, by ask."""
    d = os.path.join(circles_dir, DIR)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    out = []
    for name in names:
        if name.endswith(".json"):
            w = read(circles_dir, name[:-5])
            if w is not None:
                out.append(w)
    return out


def asks(circles_dir: str) -> list:
    """The asks that have a want file (desk-core's sweep of closed ones)."""
    d = os.path.join(circles_dir, DIR)
    try:
        return sorted(n[:-5] for n in os.listdir(d) if n.endswith(".json"))
    except OSError:
        return []
