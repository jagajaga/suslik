# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/rawindex.py: the raw-text index ask's passages come from, on a temp vault of invented notes."""
from __future__ import annotations

import os
import stat
import time

import pytest

import ask
import rawindex as R

CHAT = """---
aliases: ["Ada Sample"]
---
# Ada Sample

**2016-03-04 10:00 · Ada Sample**
Jak poszła przeprowadzka do Brenwala?

**2016-03-04 10:05 · Me**
Przeprowadziliśmy się w Brenwalu w lutym, mieszkanie przy rzece.

**2017-07-01 09:00 · Ada Sample**
Did you get the sailing licence?
"""

DIARY = """---
date: 2015-11-02
---
Postanowione: wiosną się przeprowadzamy. Brenwal, potentially near the river.
"""


@pytest.fixture()
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "Telegram" / "Ada Sample").mkdir(parents=True)
    (v / "Telegram" / "Ada Sample" / "2016.md").write_text(CHAT, encoding="utf-8")
    (v / "Diary").mkdir()
    (v / "Diary" / "2015-11-02.md").write_text(DIARY, encoding="utf-8")
    (v / "Telegram" / "Bot").mkdir()
    (v / "Telegram" / "Bot" / "log.md").write_text("**2016-03-04 10:00 · Bot**\nprzeprowadzka do Brenwala\n", encoding="utf-8")
    (v / ".obsidian").mkdir()
    (v / ".obsidian" / "x.md").write_text("przeprowadzka", encoding="utf-8")
    return v


@pytest.fixture()
def index(vault, tmp_path):
    ix = R.RawIndex(vault, tmp_path / "state" / "raw.sqlite", skip_dirs=("Telegram/Bot/",))
    st = ix.update()
    assert st["done"] and st["added"] == 2
    return ix


def test_stem_comes_from_the_indexs_own_words():
    vocab = ["brenwalu", "brenwal", "brenwala", "przeprowadzili", "przeprowadzka"]
    assert R.stem_in(vocab, "Brenwalem") == "brenwal"        # its siblings share «brenwal»
    assert R.stem_in(vocab, "Ada") == "ada"                  # short: whole
    assert R.stem_in([], "przeprowadzili") == "przeprowadzili"         # no sibling: whole
    assert R.fold("Résidence") == "residence"


def test_a_log_is_one_unit_per_day_with_a_header():
    us = R.units("Telegram/Ada Sample/2016.md", CHAT)
    assert [d for d, _ in us] == ["2016-03-04", "2017-07-01"]
    assert us[0][1].splitlines()[0] == "Telegram · 2016 · 2016-03-04"
    assert "mieszkanie przy rzece" in us[0][1] and "sailing licence" not in us[0][1]


def test_search_matches_other_word_forms_and_ranks_the_asked_year(index):
    hits = index.search(["Brenwalem"])         # neither word form is in the note
    assert hits and hits[0]["path"] == "Telegram/Ada Sample/2016.md" and hits[0]["day"] == "2016-03-04"
    # the diary says it in another form; the year asked puts it first
    hits = index.search(["przeprowadzamy Brenwal"], years={2015})
    assert hits[0]["path"] == "Diary/2015-11-02.md"


def test_skipped_folders_are_never_indexed(index):
    paths = {h["path"] for h in index.search(["przeprowadzka"], limit=50)}
    assert "Telegram/Bot/log.md" not in paths and not any(p.startswith(".obsidian") for p in paths)


def test_update_is_incremental_and_follows_edits_and_removals(index, vault):
    assert index.update()["added"] == 0                        # nothing changed: nothing re-read
    p = vault / "Diary" / "2015-11-02.md"
    p.write_text(DIARY + "\nAlso: bought a bicycle.\n", encoding="utf-8")
    os.utime(p, (time.time() + 5, time.time() + 5))
    st = index.update()
    assert st["changed"] == 1
    assert index.search(["bicycle"])[0]["path"] == "Diary/2015-11-02.md"
    p.unlink()
    assert index.update()["removed"] == 1
    assert index.search(["bicycle"]) == []


def test_query_text_cannot_inject_fts_syntax(index):
    assert index.search(['"; DROP TABLE chunks; --', "NEAR(", "*", "Brenwal OR"]) is not None
    assert index.status()["chunks"] > 0


def test_the_index_file_is_private(index, tmp_path):
    mode = stat.S_IMODE(os.stat(tmp_path / "state" / "raw.sqlite").st_mode)
    assert mode & 0o077 == 0


def test_no_index_means_no_passages(tmp_path):
    ix = R.RawIndex(tmp_path / "v", tmp_path / "none.sqlite")
    assert ix.search(["x"]) == [] and ix.status() == {"ready": False}


def test_ask_puts_passages_first_and_uses_the_callers_terms(index, vault, monkeypatch):
    monkeypatch.setattr(ask, "SKIP_DIRS", ("Telegram/Bot/",))
    monkeypatch.setattr(ask, "DIARY_DIRS", ("Diary",))        # so another section answers too
    a = ask.Asker(str(vault), lexicon=ask.Lexicon(), raw=index)
    pack = a.ask("When did I move to Brenwal?", terms=["przeprowadzka Brenwal", "moved Brenwal"])
    sections = [ln for ln in pack.splitlines() if ln.startswith("## ")]
    assert len(sections) > 1 and sections[0].startswith("## Passages from his own records")
    assert "[Telegram/Ada Sample/2016.md] 2016-03-04" in pack
    assert "mieszkanie przy rzece" in pack


def test_excerpt_keeps_the_header_and_centres_on_the_match():
    body = "Hdr · 2016-01-01\n" + "\n".join(f"line {i}" for i in range(400)) + "\nthe needle here\n"
    ex = R.excerpt(body, ["needle"], 200)
    assert ex.startswith("Hdr · 2016-01-01\n") and "needle" in ex and len(ex) < 300


def test_excerpt_shows_the_part_that_says_the_most_and_who_wrote_it():
    """One word of the question stands early in a long day of messages, the answer further down."""
    talk = [f"**2016-01-01 0{i // 60}:{i % 60:02d} · Ada Sample**\nabout the boat and the weather {i}\n" for i in range(120)]
    talk[90] = "**2016-01-01 01:30 · Ravi**\nthe boat licence costs 400 crowns\n"
    body = "Hdr · 2016-01-01\n" + "\n".join(talk)
    ex = R.excerpt(body, ["boat licence", "crowns"], 300, R.word_weights(["boat licence", "crowns"], [body, "x\nboat"]))
    assert "400 crowns" in ex and "· Ravi**" in ex and len(ex) < 500


def test_a_message_known_from_elsewhere_is_found_in_its_file(index):
    got = index.holding("2016-03-04", ["Przeprowadziliśmy się w Brenwalu w lutym, mieszkanie przy rzece."])
    assert [g["path"] for g in got] == ["Telegram/Ada Sample/2016.md"]
    assert index.holding("2016-03-05", ["Przeprowadziliśmy się w Brenwalu w lutym"]) == [] == index.holding("", ["x"])


class _Graph:
    """An engine whose vector search answers every question with the messages it is given."""
    def __init__(self, rows):
        self.rows, self.driver = rows, self

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, query, **kw):
        return self

    def data(self):
        return self.rows


def test_a_message_that_says_it_in_other_words_is_found_by_meaning(index, vault):
    """No word of the question is in the message: the graph leads there, and what is shown is the message in its
    file, never the graph's own sentence. A message of the bot's own chat is not in the index and is left out."""
    said = "Przeprowadziliśmy się w Brenwalu w lutym, mieszkanie przy rzece."
    rows = [{"u": "1", "text": f"[2016-03-04 10:05] Me (#me): {said}", "g": "tg_1", "at": "2016-03-04T10:05:00Z",
             "fact": "Me changed address", "s": 0.9},
            {"u": "2", "text": "[2016-03-04 10:00] Bot (#9): przeprowadzka do Brenwala", "g": "tg_9",
             "at": "2016-03-04T10:00:00Z", "fact": "Bot said so", "s": 0.8}]
    a = ask.Asker(str(vault), engine=_Graph(rows), lexicon=ask.Lexicon(), raw=index)
    out = "\n".join(a.passages("since when is his address new?", ["address"], [], [], [], vectors=[[0.1]]))
    assert out.startswith("▸ [Telegram/Ada Sample/2016.md] 2016-03-04") and said in out
    assert "changed address" not in out and "Bot" not in out
    assert a.passages("since when is his address new?", ["address"], [], [], []) == []


def test_only_years_keeps_units_of_those_years_alone(index):
    hits = index.search(["przeprowadzka Brenwal", "sailing licence"], only_years={2017}, limit=10)
    assert hits and {h["day"][:4] for h in hits} == {"2017"}
    assert {h["day"][:4] for h in index.search(["przeprowadzka Brenwal", "sailing licence"], limit=10)} >= {"2015", "2016", "2017"}


def test_skip_prefixes_leave_out_a_folder(index, vault):
    (vault / "Memory Summaries").mkdir()
    (vault / "Memory Summaries" / "Timeline.md").write_text("## 2016\n- Przeprowadzka: Brenwal.\n", encoding="utf-8")
    index.update()
    assert any(h["path"].startswith("Memory Summaries/") for h in index.search(["Brenwal"], limit=10))
    hits = index.search(["Brenwal"], limit=10, skip_prefixes=("Memory Summaries/",))
    assert hits and not any(h["path"].startswith("Memory Summaries/") for h in hits)
