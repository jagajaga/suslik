# SPDX-License-Identifier: AGPL-3.0-only
"""The cards about the owner (scripts/memory_cards.py): one per real thing in his life, each checked against the
original messages. `ask` shows the ones a question is about first. Files: SUMMARY_DIR/Cards/*.json in the vault."""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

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


def shown(card: dict, place: str = "") -> dict:
    """One card for the apps: its words, and each message with the link that opens it."""
    return {"id": hashlib.sha256(f"{card['subject']}\n{card['name']}".encode()).hexdigest()[:16],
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

    def all(self) -> list[dict]:
        """Every card; read again when a file changed. A file that cannot be read leaves the last good set."""
        files = sorted(self.folder.glob("*.json")) if self.folder.is_dir() else []
        stamp = [(f.name, f.stat().st_mtime_ns) for f in files]
        if stamp != self._stamp:
            try:
                cards = [{**c, "subject": d.get("subject", ""), "title": d.get("title") or d.get("subject", ""), "order": d.get("order")} for f in files for d in [json.loads(f.read_text("utf-8"))]
                         for c in (*d["cards"], *d.get("not_his", []))]
            except (OSError, ValueError, KeyError, TypeError):
                return self._cards
            self._stamp, self._cards = stamp, cards
        return self._cards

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
