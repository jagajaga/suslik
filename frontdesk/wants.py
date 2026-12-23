# SPDX-License-Identifier: AGPL-3.0-only
"""What an open question wants from his memory: desk-core -> desk-export (desk-open/wants/<ask>.json, never backed up).

desk-core writes one for each open ask it would draft (the person placed and confirmed, some part of theirs ticked):
{v, ask, person, words, at}, `words` the question's own and its translations', casefolded, at most WORDS, none under
MIN_LEN letters. No word list of any language: desk-export leaves out the words too common in his own memory to pick
anything (export.py DF_COMMON). desk-export picks that person's part rows by them (export.py compute_parts), says in
the person's manifest which wants it looked at (`asked`: ask -> at), and desk-core drafts only once it has. The file
goes when the ask closes.
"""
from __future__ import annotations

import json
import os
import re

import chains as CH
import proto as P

DIR = os.path.join(P.OPEN_DIR, "wants")
WORDS = 24
MIN_LEN = 4                        # shorter ones are mostly the joining words of a language and match inside others
STEM_FROM = 6                      # a word this long matches by its first letters, so endings do not hide a fact
_TOKEN = re.compile(r"[^\W_]+")
_ASK = re.compile(r"^(?:ak_[A-Z2-7]{16}|[0-9a-f]{32})$")        # a link ask, or a peer's frame id
_PERSON = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


def words_of(texts) -> list:
    """The words a question is matched by: its own and its translations', casefolded, each once in the order they come,
    words of under MIN_LEN letters out, at most WORDS."""
    out, seen = [], set()
    for text in texts:
        for t in _TOKEN.findall(text if isinstance(text, str) else ""):
            w = t.casefold()[:40]
            if len(w) < MIN_LEN or w in seen:
                continue
            seen.add(w)
            out.append(w)
            if len(out) >= WORDS:
                return out
    return out


def stem(w: str) -> str:
    """What a word matches a fact by: a word of STEM_FROM letters or more by its first ones (at least five), so
    "booking" finds "booked" and an inflected word finds its other endings."""
    return w[:max(5, len(w) - 3)] if len(w) >= STEM_FROM else w


def path(circles_dir: str, ask: str) -> str:
    return os.path.join(circles_dir, DIR, f"{ask}.json")


def write(circles_dir: str, ask: str, person: str, words: list, at: int) -> dict:
    """The ask's want, written atomically; one already there with the same words is kept as it is (its `at` stands,
    so a run that covered it still does). Returns the want as it is now."""
    old = read(circles_dir, ask)
    if old is not None and old["person"] == person and old["words"] == words:
        return old
    want = {"v": 1, "ask": ask, "person": person, "words": list(words), "at": int(at)}
    CH.write_atomic(path(circles_dir, ask), json.dumps(want, ensure_ascii=False).encode(), mode=0o600)
    return want


def drop(circles_dir: str, ask: str) -> None:
    try:
        os.unlink(path(circles_dir, ask))
    except (FileNotFoundError, ValueError):
        pass


def _ok(w) -> bool:
    # exactly what write() makes: five fields, each checked below
    return isinstance(w, dict) and len(w) == 5 and w.get("v") == 1 and "at" in w \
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
