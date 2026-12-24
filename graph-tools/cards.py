# SPDX-License-Identifier: AGPL-3.0-only
"""The cards about the owner (scripts/memory_cards.py): one per real thing in his life, each checked against the
original messages. `ask` shows the ones a question is about first. Files: SUMMARY_DIR/Cards/*.json in the vault."""
from __future__ import annotations

import json
from pathlib import Path

NEAREST = 10          # cards shown by meaning
NAMED = 6             # and more that the question names
QUOTES = 2            # messages shown under each


def _text(card: dict) -> str:
    return f"{card['name']} ({', '.join(card.get('also_called') or [])}). {card.get('is') or card.get('why') or ''}"


def line(card: dict) -> list[str]:
    also = f" (also called {', '.join(card['also_called'])})" if card.get("also_called") else ""
    if "status" in card:
        times = f"{card.get('since') or 'start unknown'} to {card.get('until') or 'end unknown'}"
        how = f"NOW, since {card.get('since') or 'unknown'}" if card["status"] == "now" else f"ENDED, {times}"
        out = [f"- {card['name']}{also}: {how}; {card.get('sure', 'unsure')}. {card.get('is', '')}"]
    else:
        out = [f"- NOT HIS: {card['name']}. {card.get('why', '')}"]
    return out + [f"    [{e['when']}] {e['who']}: \"{e['quote'][:200]}\" [{e['file']}]"
                  for e in (card.get("evidence") or [])[-QUOTES:]]


class Cards:
    def __init__(self, folder):
        self.folder = Path(folder)
        self._stamp, self._cards, self._vectors = None, [], []

    def all(self) -> list[dict]:
        """Every card; read again when a file changed. A file that cannot be read leaves the last good set."""
        files = sorted(self.folder.glob("*.json")) if self.folder.is_dir() else []
        stamp = [(f.name, f.stat().st_mtime_ns) for f in files]
        if stamp != self._stamp:
            try:
                cards = [c for f in files for d in [json.loads(f.read_text("utf-8"))]
                         for c in (*d["cards"], *d.get("not_his", []))]
            except (OSError, ValueError, KeyError, TypeError):
                return self._cards
            self._stamp, self._cards, self._vectors = stamp, cards, []
        return self._cards

    def about(self, question_vector, words: list[str], embedder=None) -> list[str]:
        """The lines of the cards nearest the question, those it names first."""
        cards = self.all()
        if not cards:
            return []
        low = [w.casefold() for w in words if len(w) >= 3]
        named = [c for c in cards if any(w in " ".join([c["name"], *(c.get("also_called") or [])]).casefold()
                                         for w in low)][:NAMED]
        near = []
        if embedder is not None and question_vector is not None:
            if len(self._vectors) != len(cards):
                self._vectors = embedder.embed([_text(c) for c in cards], "document", timeout=60) or []
            if len(self._vectors) == len(cards):
                scored = sorted(range(len(cards)), reverse=True,
                                key=lambda i: sum(a * b for a, b in zip(self._vectors[i], question_vector)))
                near = [cards[i] for i in scored[:NEAREST]]
        picked = named + [c for c in near if not any(c is n for n in named)]
        return [ln for c in picked for ln in line(c)]
