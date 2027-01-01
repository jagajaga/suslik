# SPDX-License-Identifier: AGPL-3.0-only
"""The cards about the owner (scripts/memory_cards.py): one per real thing in his life, each checked against the
original messages. `ask` shows the ones a question is about first; `known` tells which ones a text names, so that the
bot has them without asking. Files: SUMMARY_DIR/Cards/*.json in the vault."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from anyascii import anyascii

NEAREST = 14          # cards shown by meaning
NOT_HIS = 3           # of these, at most so many that only look his
SUBJECT = 4           # so many of the shown cards on one subject: the question is about it, and all its cards are named
NAMED = 6             # and more that the question names
BATCH = 64            # texts the embedder is sent at once: it refuses a few hundred
NAMED_NEAR = 100      # a card the question names is shown only if it is also one of so many nearest: "need" is in "needles"
SOON = 14             # days ahead in which what a card is due for is coming up
COMING, A_DAY = 12, 2 # cards named as coming up, and of one day, of those that matter at least MATTERS
MATTERS = 4
WEIGHT = 0.02         # nearness one step of importance is worth. Measured on ten real questions: at 0.02 what matters
                      # takes the place of trifles that share a word, and a question about skis still gets the skis
QUOTES = 2            # messages shown under each
NOW = 12_000          # characters of "his life now", put at the start of every chat of his
NOW_LINE, NOW_SHORT = 170, 90     # and of what a card in it says: a person's, any other's
NEW, NEAR = 14, 7     # days since something began, and until it is due, that make it part of these days
MOST = 5              # what matters this much is always in it
KNOWN = 24            # cards told for one text: a list of thirty chats names twenty people, and the one thing asked about
SAME_NAME = 3         # and of one name, the others after the first card of every name
KNOWN_TEXT = 100_000  # characters of a text looked at
NAME_SHARE = 0.5      # a word is a name when his own records write it with a capital in at least this share of its uses
SURE_SHARE = 0.85     # and one whose capital does not matter, from here on
SENTENCE = 220        # of a card, in one line
TOKEN = re.compile(r"[^\W_]+")
GAP = re.compile(r"[ \t_'’\"«»„“”-]{1,3}")          # what may stand between the words of one name
HEAD = re.compile(r"[,:;]\s|\s\(|\s[–—-]\s")       # where the name of a card ends and its description begins
START = re.compile(r"(?:^|[.!?…:;\n>*•|\]])[\s\"«„“(]*$")
NICKNAME = re.compile(r"\s['\"«“‘][^'\"»”’]+['\"»”’]\s")   # Ada 'Bee' Sample is Ada Sample too
PATH = ("/", "_", "\\")
ADDRESS = re.compile(r"\S+@\S+|\w+://\S+|\b[\w-]+(?:\.[\w-]+)+\b")
ANSWERS = "Answers.md"   # the owner's own answers, beside the cards (scripts/memory_cards.py names it without its folder)


def _text(card: dict) -> str:
    return f"{card['name']} ({', '.join(card.get('also_called') or [])}). {card.get('is') or card.get('why') or ''}"


def due(card: dict) -> str:
    """The next day something about it must be done or happens, while that is still to come."""
    day = card.get("next") or ""
    return day if day >= date.today().isoformat() else ""


def soon(card: dict) -> bool:
    return "" < due(card) <= (date.today() + timedelta(days=SOON)).isoformat()


def first(card: dict) -> tuple:
    """What comes first: what matters most to him, one step up when it is due soon; then the nearest day."""
    return -(card.get("matters") or 0) - soon(card), due(card) or "9999"


def line(card: dict) -> list[str]:
    also = f" (also called {', '.join(card['also_called'])})" if card.get("also_called") else ""
    if "status" in card:
        times = f"{card.get('since') or 'start unknown'} to {card.get('until') or 'end unknown'}"
        how = f"NOW, since {card.get('since') or 'unknown'}" if card["status"] == "now" else f"ENDED, {times}"
        out = [f"- {card['name']}{also}: {how}; {card.get('sure', 'unsure')}"
               + (f"; matters to him {card['matters']} of 5" if card.get("matters") else "")
               + (f"; next on {due(card)}" if due(card) else "") + f". {card.get('is', '')}"]
    else:
        out = [f"- NOT HIS: {card['name']}. {card.get('why', '')}"]
    return out + [f"    [{e['when']}] {e['who']}: \"{e['quote'][:200]}\" [{e['file']}]"
                  for e in (card.get("evidence") or [])[-QUOTES:]]


def folded(word: str) -> str:
    """A word in one script and case, its letters and digits only."""
    return "".join(c for c in anyascii(word).casefold() if c.isalnum()) or word.casefold()


def plain(word: str) -> str:
    """A word as written, in small letters, without the two dots that Russian leaves to the writer."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", word.casefold()).replace("\u0308", ""))


def card_id(card: dict) -> str:
    return hashlib.sha256(f"{card['subject']}\n{card['name']}".encode()).hexdigest()[:16]


def told(card: dict) -> str:
    """One card in one short line: its name, how it stands, and the first sentence about it."""
    return f"- {card['name']}: {how_it_stands(card)}. {says(card, 1, SENTENCE)}"


def how_it_stands(card: dict) -> str:
    return {"now": "now", "ended": f"ended {card.get('until') or ''}".strip()}.get(card.get("status"), "NOT his")


def says(card: dict, sentences: int, limit: int) -> str:
    """The first sentences about it, as many as fit; the first one cut at a word when it alone does not."""
    first_ones = re.split(r"(?<=[.!?])\s+(?=[^\W\d_a-z])", (card.get("is") or card.get("why") or "").strip())[:sentences]
    while len(first_ones) > 1 and len(" ".join(first_ones)) > limit:
        first_ones.pop()
    said = " ".join(first_ones)
    return said if len(said) <= limit else said[:limit].rsplit(" ", 1)[0] + "…"


class Names:
    """Which cards a text names. Whole names only, in any case form and script; no model and no word list: what is a
    name and what a plain word is read off the owner's own records (`corpus`, lexicon.CorpusStats), and a first name
    counts only when one person has it (`people`: each folded name word of the registry with the people who have it).
    What is in doubt is left out: the bot can still ask, while a wrong card would mislead it."""

    def __init__(self, cards: list[dict], corpus=None, people: dict[str, set] | None = None):
        self.corpus, self.people, self._folded = corpus, people or {}, {}
        self.names: dict[tuple, dict] = {}              # folded words -> {"kind", "raw": {as written}, "cards": {id: card}}
        self.first: dict[str, list[tuple]] = {}         # by the first letters of their first word, longest first
        self.owners: dict[str, set] = {}                # a name word -> the cards named with it
        heads: dict[tuple, set] = {}
        for card in cards:
            head = HEAD.split(card["name"])[0]
            for name in dict.fromkeys((head, NICKNAME.sub(" ", head), *(card.get("also_called") or []))):
                words = TOKEN.findall(name)
                key = tuple(map(self._key, words))
                for word in key:
                    self.owners.setdefault(word, set()).add(card["name"])
                if not words or not (kind := self._kind(words)) or \
                        card.get("matters") != MOST and self._first_of(words, TOKEN.findall(head)):
                    continue
                written = tuple(map(plain, words))
                for k, raw in {key: written, **({key[::-1]: written[::-1]} if len(key) == 2 and kind == "names" else {})}.items():
                    entry = self.names.setdefault(k, {"kind": kind, "raw": set(), "cards": {}})
                    entry["cards"][card_id(card)] = card
                    entry["raw"].add(raw)
                    if name == head:
                        heads.setdefault(k, set()).add(card_id(card))
        for key in list(self.names):
            if len(key) == 1 and not self._single(key[0], self.names[key], heads.get(key, set())):
                del self.names[key]
        for key in sorted(self.names, key=len, reverse=True):
            self.first.setdefault(key[0][:2], []).append(key)

    def _key(self, word: str) -> str:
        if word not in self._folded:
            self._folded[word] = folded(word)
        return self._folded[word]

    def _share(self, word: str) -> float | None:
        return self.corpus.capitalised(word) if self.corpus is not None else None

    def _is_name(self, word: str) -> bool:
        """Written with a capital on the card, and not a plain word in his records."""
        share = self._share(word)
        return word[:1].isupper() and len(word) > 2 and (share is None or share >= NAME_SHARE)

    def _kind(self, words: list[str]) -> str:
        """How sure a name is in a text: `names` however it is written; `name` when its one telling word has a
        capital; `title`, of plain words, only as the card writes it; "" never."""
        telling = sum(map(self._is_name, words))
        if telling > 1:
            return "names"
        if telling:
            return "name"
        letters = [w for w in words if w[:1].isalpha()]
        return "title" if len(letters) > 1 and all(w[:1].isupper() for w in letters) else ""

    def _first_of(self, words: list[str], head: list[str]) -> bool:
        """One word that only begins the card's longer name («Ada» of «Ada Sample») is somebody else's as well."""
        return len(words) == 1 and len(head) > 1 and any(map(self._is_name, head[1:])) and \
            len(os.path.commonprefix([self._key(words[0]), self._key(head[0])])) >= max(3, len(self._key(words[0])) - 1)

    def _single(self, word: str, entry: dict, heads: set) -> bool:
        """One word names a card only if it can mean nothing else: not a word of every other note, one person's first
        name, and one card's."""
        said = [w for w, k in self._folded.items() if k == word]
        if len(word) < 3 or any(self.corpus.share(w) >= self.corpus.COMMON_SHARE for w in said if self.corpus is not None):
            return False
        if word in self.people:
            if len(self.people[word]) == 1 and len(self.owners[word]) == 1:
                return True
            closest = {i: c for i, c in entry["cards"].items() if c.get("matters") == MOST}
            entry["cards"] = closest or entry["cards"]      # of everyone called so, the one closest to him
            return len(closest) == 1
        if len(heads) == 1:                             # «Ark, his boat» is Ark, whatever else is called after it
            entry["cards"] = {i: c for i, c in entry["cards"].items() if i in heads}
        return len(entry["cards"]) == 1

    def _same(self, word: str, base: str, written: str, raws: set[str], alone: bool) -> bool:
        """`word` is `base` or a case form of it, in one script (`written`, `raws`) or across two. Digits count as they
        are, and a form that is a name of its own is that name."""
        if word == base:
            return True
        if word[:1].isdigit() or base[:1].isdigit() or word in self.people or (word,) in self.names:
            return False
        for raw in raws if base in self.people and len(base) <= 5 and written[1:].islower() else ():
            small = plain(written)
            # «Zoey» is a form of Zoya: somebody's short name changes its last letter only; capitals (ZOV) are no form of it
            if 3 <= len(raw) <= 4 and len(os.path.commonprefix([small, raw])) == len(raw) - 1 and \
                    len(raw) <= len(small) <= len(raw) + 1 and ((share := self._share(small)) is None or share >= NAME_SHARE):
                return True
        if word in self.owners:
            return False
        same = len(os.path.commonprefix([word, base]))
        return (len(base) >= (5 if alone else 4) and same >= (4 if alone else 3)
                and len(base) - same <= 1 and 1 <= len(word) - same <= (2 if alone else 3))

    def find(self, text: str) -> list[dict]:
        """The cards `text` names: one of every name before a second, longer names before shorter ones."""
        text = ADDRESS.sub(lambda m: " " * len(m[0]), text[:KNOWN_TEXT])
        tokens = list(TOKEN.finditer(text))
        words = [m[0] for m in tokens]
        seen = {w: self._folded.get(w) or folded(w) for w in set(words)}     # not kept: every text has new words
        keys = [seen[w] for w in words]
        joined = [bool(GAP.fullmatch(text, a.end(), b.start())) for a, b in zip(tokens, tokens[1:])] + [False]
        found: dict[str, tuple] = {}

        def same(key, j, i):
            return self._same(keys[i], key[j], words[i], {r[j] for r in self.names[key]["raw"]}, len(key) == 1)
        begins: dict[str, list] = {}                    # a word -> the names it can begin: a text repeats its words
        i = 0
        while i < len(tokens):
            if words[i] not in begins:
                begins[words[i]] = [key for key in self.first.get(keys[i][:2], ()) if same(key, 0, i)]
            for key in begins[words[i]]:
                n = len(key)
                if (i + n <= len(tokens) and all(joined[i:i + n - 1]) and all(same(key, j, i + j) for j in range(1, n))
                        and self._meant(key, text, tokens, words, keys, joined, i)):
                    entry = self.names[key]["cards"]
                    for place, card in enumerate(sorted(entry.values(), key=first)[:SAME_NAME]):
                        found.setdefault(card_id(card), (place, -n, first(card), card))
                    i += n
                    break
            else:
                i += 1
        return [card for *_, card in sorted(found.values(), key=lambda f: f[:3])]

    def _meant(self, key, text, tokens, words, keys, joined, i) -> bool:
        kind, n = self.names[key]["kind"], len(key)
        if kind == "names":
            return True
        if text[max(0, tokens[i].start() - 1):tokens[i].start()] in PATH or text[tokens[i + n - 1].end():][:1] in PATH:
            return False                                # a folder or a file, not something said
        capitals = [w[:1].isupper() for w in words[i:i + n]]
        if kind == "title" and not all(c or w[:1].isdigit() for c, w in zip(capitals, words[i:i + n])):
            return False
        if kind == "name" and not any(capitals) and not (n == 1 and (self._share(words[i]) or 0) >= SURE_SHARE):
            return False
        # a part of someone's or something's longer name is not it
        if joined[i + n - 1] and words[i + n][:1].isupper():
            return False
        before = i and joined[i - 1] and words[i - 1][:1].isupper()
        if not before:
            return True
        at = tokens[i - 1].start()                      # «My Ark»: that capital only begins the sentence
        return keys[i - 1] not in self.people and bool(START.search(text, max(0, at - 8), at))


def shown(card: dict, place: str = "") -> dict:
    """One card for the apps: its words, and each message with the link that opens it."""
    return {"id": card_id(card),
            "name": card["name"], "also": card.get("also_called") or [],
            "status": card["status"] if "status" in card else "not_his",
            "text": card.get("is") or card.get("why") or "", "since": card.get("since") or "",
            "until": card.get("until") or "", "sure": card.get("sure") or "",
            "matters": card.get("matters") or 0, "next": due(card),
            "why": card.get("why") or "" if "status" in card else "",
            "quotes": [{"text": e["quote"], "who": e["who"], "when": e["when"],
                        "link": "suslik://note/" + quote((f"{place}/" if e["file"] == ANSWERS else "")
                                                         + e["file"].removesuffix(".md") + ".md")}
                       for e in card.get("evidence") or []]}


class Cards:
    def __init__(self, folder, place: str = ""):
        self.folder, self.place = Path(folder), place       # place: the same folder, as a path in the vault
        self._stamp, self._cards, self._vectors = None, [], {}       # vectors by a card's text
        self._reading = threading.Lock()
        self._names, self._names_of = None, None
        self._now, self._now_of = None, None

    def all(self) -> list[dict]:
        """Every card; read again when a file changed. A file that cannot be read leaves the last good set."""
        files = sorted(self.folder.glob("*.json")) if self.folder.is_dir() else []
        stamp = [(f.name, s.st_mtime_ns, s.st_size) for f in files for s in [f.stat()]]
        if stamp != self._stamp:
            try:
                cards = [{**c, "subject": d.get("subject", ""), "title": d.get("title") or d.get("subject", ""), "order": d.get("order")} for f in files for d in [json.loads(f.read_text("utf-8"))]
                         for c in (*d["cards"], *d.get("not_his", []))]
            except (OSError, ValueError, KeyError, TypeError):
                return self._cards
            self._stamp, self._cards = stamp, cards
        return self._cards

    def known(self, text: str, corpus=None, people=None, skip=()) -> list[dict]:
        """The cards `text` names, each as its id and one line, without those in `skip` and those the text has itself
        (an answer of `ask` does). `people` is called only when the names are read again: when a card changed."""
        cards = list({c["name"].casefold(): c for c in self.all()}.values())
        if not cards or not text:
            return []
        stamp = (self._stamp, getattr(corpus, "built", 0))
        if self._names is None or self._names_of != stamp:
            self._names, self._names_of = Names(cards, corpus, people() if people else None), stamp
        low, skip = text[:KNOWN_TEXT].casefold(), set(skip)
        return [{"id": card_id(c), "line": told(c)} for c in self._names.find(text)
                if card_id(c) not in skip and (not HEAD.search(c["name"]) or c["name"].casefold() not in low)][:KNOWN]

    def now(self, people=None) -> dict:
        """His life these days, for the start of every chat: what matters most to him, and what matters that began lately
        or is due soon. The people first, then these days, then the rest. The same text all day unless a card changes, so
        that the model's prompt cache holds. → {text, ids}."""
        today = date.today()
        cards = {c["name"].casefold(): c for c in self.all() if c.get("status") == "now"}.values()
        if self._now is None or self._now_of != (self._stamp, today):
            words = people() if people else {}
            new, near = (today - timedelta(days=NEW)).isoformat(), (today + timedelta(days=NEAR)).isoformat()

            def lately(card):
                return new <= (card.get("since") or "") <= today.isoformat() or "" < due(card) <= near

            def someone(card):                          # every word of the card's name is in a name of the registry
                name = [folded(w) for w in TOKEN.findall(HEAD.split(card["name"])[0])]
                return bool(name) and all(w in words for w in name)

            def place(card):
                top = card["matters"] == MOST
                return not (top and someone(card)), not (top and lately(card)), not top, first(card), card["name"]
            lines, ids, size, had = [], [], 0, set()
            for card in sorted((c for c in cards if (m := c.get("matters") or 0) >= MOST or m == MOST - 1 and lately(c)), key=place):
                also = [a for a in card.get("also_called") or [] if a.casefold() not in card["name"].casefold()]
                ids.append(card_id(card))
                if (head := HEAD.split(card["name"])[0].casefold()) in had:
                    continue                            # one person can have a card in two subjects
                had.add(head)
                person = someone(card)
                other = sorted(also, key=lambda a: a.isascii() == card["name"].isascii())[:3 if person else 1]     # the other script first
                line = (f"- {card['name']}" + (f" (also {', '.join(other)})" if other else "")
                        + f": {says(card, 2 if person else 1, NOW_LINE if person else NOW_SHORT)}" + (f" Next: {due(card)}." if due(card) else ""))
                if size + len(line) + 1 > NOW:
                    ids.pop()
                    break
                lines.append(line)
                size += len(line) + 1
            self._now, self._now_of = {"text": "\n".join(lines), "ids": ids}, (self._stamp, today)
        return self._now

    def view(self) -> dict:
        """Every card by subject, for the apps' Memory page: what holds now, then what ended, then what is not his;
        in each, what matters most first."""
        order = ("now", "ended", "not_his")
        subjects: dict[str, list] = {}
        titles, last = {}, len(self.all())
        for card in sorted(self.all(), key=lambda c: (c["order"] or last, first(c))):       # one opened later has no place yet
            titles[card["subject"]] = card["title"]
            subjects.setdefault(card["subject"], []).append(shown(card, self.place))
        return {"view": "cards", "subjects": [
            {"id": name, "title": titles[name][:1].upper() + titles[name][1:], **{s: sum(c["status"] == s for c in cards) for s in order},
             "cards": sorted(cards, key=lambda c: order.index(c["status"]))} for name, cards in subjects.items()]}

    def warm(self, embedder, timeout: float = 120) -> None:
        """Embed the cards that have no vector yet; one at a time does it, the rest go on without."""
        if embedder is None or not self._reading.acquire(blocking=False):
            return
        try:
            texts = dict.fromkeys(_text(c) for c in self.all())
            new = [t for t in texts if t not in self._vectors]                      # a changed card, not all of them
            for i in range(0, len(new), BATCH):
                got = embedder.embed(new[i:i + BATCH], "document", timeout=timeout)
                if not got:
                    return
                self._vectors = {**self._vectors, **dict(zip(new[i:i + BATCH], got))}
            self._vectors = {t: v for t, v in self._vectors.items() if t in texts}
        finally:
            self._reading.release()

    def coming(self) -> list[str]:
        """One line on what is due soon and matters, whatever the question."""
        cards = {c["name"].casefold(): c for c in self.all() if (c.get("matters") or 0) >= MATTERS and soon(c)}.values()
        days: dict[str, list] = {}
        for card in sorted(cards, key=first):                       # one event can be on several cards
            days.setdefault(due(card), []).append(card["name"])
        names = [f"{day} {name}" for day in sorted(days) for name in days[day][:A_DAY]][:COMING]
        return [f"- Coming up in his life, for when it bears on the question: {'; '.join(names)}"] if names else []

    def about(self, question_vector, words: list[str], embedder=None) -> list[str]:
        """The lines of the cards nearest the question, those it names first."""
        cards = list({(c["name"].casefold(), "status" in c): c for c in self.all()}.values())     # one can be in two subjects
        if not cards:
            return []
        low = {w.casefold() for w in words if len(w) >= 3}
        names = [" ".join([c["name"], *(c.get("also_called") or [])]).casefold() for c in cards]
        # a word few cards carry says more than one that many do
        weight = {w: 1 / n for w in low if (n := sum(w in name for name in names))}
        score = [sum(weight[w] for w in weight if w in name) for name in names]
        named = [i for i in sorted(range(len(cards)), key=lambda i: -score[i]) if score[i]]
        near = []
        if embedder is not None and question_vector is not None:
            texts = [_text(c) for c in cards]
            missing = sum(t not in self._vectors for t in texts)
            if missing > BATCH:                                     # after a start: the question does not wait for them all
                threading.Thread(target=self.warm, args=(embedder,), name="cards", daemon=True).start()
            elif missing:
                self.warm(embedder, timeout=30)
            vectors = self._vectors
            scored = sorted((i for i in range(len(cards)) if texts[i] in vectors), reverse=True,
                            key=lambda i: sum(a * b for a, b in zip(vectors[texts[i]], question_vector))
                            + WEIGHT * (cards[i].get("matters") or 1))
            if len(scored) == len(cards):
                about = set(scored[:NAMED_NEAR])
                named = [i for i in named if i in about]
            other = [i for i in scored if "status" not in cards[i]][NOT_HIS:]
            near = [cards[i] for i in scored if i not in set(other)][:NEAREST]
        named = [cards[i] for i in named[:NAMED]]
        picked = named + [c for c in near if not any(c is n for n in named)]
        out = [ln for c in picked for ln in line(c)]
        for subject in dict.fromkeys(c["subject"] for c in picked):
            if sum(c["subject"] == subject for c in picked) >= SUBJECT:
                for status, label in (("now", "NOW"), ("ended", "ENDED")):
                    title = next(c["title"] for c in picked if c["subject"] == subject)
                    more = [c["name"] for c in cards if c["subject"] == subject and c.get("status") == status
                            and not any(c is p for p in picked)]
                    if more:
                        out.append(f"- Also under {title}, {label}: {'; '.join(more)}")
        return out + self.coming()
