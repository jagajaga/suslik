# SPDX-License-Identifier: AGPL-3.0-only
"""The public memory eval: an invented person's chats, email, diary and notes (tests/memory_eval/), 50 questions,
run through the real raw index and `ask`. The score is the share of questions whose answer text appears in the
passages `ask` returns. A drop below FLOOR fails CI, so a change to indexing, stemming or ranking is measured.
(The owner's private eval on his own data runs on his server; this one guards the same path with made-up data.)"""
from __future__ import annotations

import pytest

import ask
import rawindex as R
from memory_eval import questions as QS
from memory_eval import vault as V

FLOOR = 0.90           # measured 2026-12-05: 50/50 with passages; the old sections alone found 8/50


@pytest.fixture(scope="module")
def setup(tmp_path_factory):
    root = V.write(tmp_path_factory.mktemp("vault"))
    ix = R.RawIndex(root, tmp_path_factory.mktemp("state") / "raw.sqlite", skip_dirs=("Telegram/Assistant/",))
    assert ix.update()["done"]
    return root, ix


def _passages(pack: str) -> str:
    sec = pack.split("\n## ")
    return next((s for s in sec if s.startswith("Passages from his own records")), "")


def _score(root, ix, monkeypatch):
    monkeypatch.setattr(ask, "SKIP_DIRS", ("Telegram/Assistant/",))
    a = ask.Asker(str(root), lexicon=ask.Lexicon(), raw=ix)
    hits, missed = 0, []
    for q, terms, answer in QS.Q:
        pack = a.ask(q, terms=terms)
        text = _passages(pack) if ix is not None else pack
        assert "You moved to Ostrel in 2014" not in pack          # the assistant's own chat is never evidence
        if answer.casefold() in text.casefold():
            hits += 1
        else:
            missed.append(q)
    return hits, missed


def test_passages_answer_the_invented_persons_questions(setup, monkeypatch):
    root, ix = setup
    hits, missed = _score(root, ix, monkeypatch)
    print(f"memory eval: {hits}/{len(QS.Q)}")
    assert hits / len(QS.Q) >= FLOOR, f"{hits}/{len(QS.Q)}; missed: {missed}"


def test_the_old_sections_alone_score_lower(setup, monkeypatch):
    """The baseline the passages are measured against: ask without the raw index."""
    root, ix = setup
    with_index, _ = _score(root, ix, monkeypatch)
    without, _ = _score(root, None, monkeypatch)
    assert without < with_index
