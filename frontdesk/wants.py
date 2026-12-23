# SPDX-License-Identifier: AGPL-3.0-only
"""What an open question wants from his memory: desk-core -> desk-export (desk-open/wants/<ask>.json, never backed up).

desk-core writes one for each open ask it would draft (the person placed and confirmed, some part of theirs ticked):
{v, ask, person, words, at}, `words` the question's own and its translations', casefolded, common words out, at most
WORDS. desk-export picks that person's part rows by them (export.py compute_parts), says in the person's manifest which wants
it looked at (`asked`: ask -> at), and desk-core drafts only once it has. The file goes when the ask closes.
"""
from __future__ import annotations

import json
import os
import re

import chains as CH
import proto as P

DIR = os.path.join(P.OPEN_DIR, "wants")
WORDS = 24
STEM_FROM = 6                      # a word this long matches by its first letters, so endings do not hide a fact
_TOKEN = re.compile(r"[^\W_]+")
_ASK = re.compile(r"^(?:ak_[A-Z2-7]{16}|[0-9a-f]{32})$")        # a link ask, or a peer's frame id
_PERSON = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
STOP = frozenset("""
a an and are as at be but by can could did do does for from had has have he her his how i if in is it its me my no
not of on or our she so that the their them then there they this to was we were what when where which who whom why
will with would you your yours about any been just know tell than too very also all some into out up down over
и в во не что он она они оно на я с со как а то все так его её ее но да ты к у же вы за бы по только мне было вот
от меня ещё еще нет о из ему теперь когда даже ну ли если уже или ни быть был была были него до вас нибудь опять уж
вам ведь там потом себя ничего ей может тут где есть надо ней для мы тебя их чем сам чтобы без будто чего раз тоже
себе под будет ж тогда кто этот того потому этого какой совсем ним здесь этом один почти мой тем чтоб нее сейчас
куда зачем всех никогда можно при наконец два об другой хоть после над больше тот через эти нас про всего них какая
много разве три эту моя впрочем хорошо свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно
всю между ты твой твоя знаешь знаете скажи скажите
""".split())


def words_of(texts) -> list:
    """The words a question is matched by: its own and its translations', casefolded, each once in the order they come,
    common words and single letters out, at most WORDS."""
    out, seen = [], set()
    for text in texts:
        for t in _TOKEN.findall(text if isinstance(text, str) else ""):
            w = t.casefold()[:40]
            if len(w) < 2 or w in STOP or w in seen:
                continue
            seen.add(w)
            out.append(w)
            if len(out) >= WORDS:
                return out
    return out


def stem(w: str) -> str:
    """What a word matches a fact by: a word of STEM_FROM letters or more by its first ones (at least five), so
    "tennis" finds "tenniscourt" and "клубе" and "клуба" both find "клуб…"."""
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
    return isinstance(w, dict) and set(w) == {"v", "ask", "person", "words", "at"} and w["v"] == 1 \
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
