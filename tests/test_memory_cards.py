# SPDX-License-Identifier: AGPL-3.0-only
"""Cards from the original messages (scripts/memory_cards.py): what the reader may see, and that no card is kept on a
quote nobody wrote. Invented data only."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import memory_cards as mc  # noqa: E402

CHAT = """---
tags: [telegram]
---

# Bo Example

**2020-05-21 14:14 · Bo Example**
My old Volvo is **sold** [link](https://example.org/x)

**2020-05-21 14:16 · Ann Owner**
I named mine Badger

**2024-02-02 09:00 · Ann Owner**
Badger is gone,
money received

**2024-02-03 09:00 · Helper Bot**
You still have Badger
"""


@pytest.fixture
def vault(tmp_path):
    for rel, text in {"Telegram/Bo/Bo.md": CHAT, "Telegram/Bo/Bo-copy.md": CHAT,
                      "Memory Summaries/Timeline.md": "**2024-02-02 09:00 · Ann Owner**\nBadger, a summary\n",
                      "Diary/2021-03-04.md": "Washed Badger today.\n\nRain."}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
    return mc.Vault(tmp_path, skip=["Memory Summaries"], machines=["Helper Bot"])


def quote(words, who="Ann Owner", when="2020-05-21 14:16", file="Telegram/Bo/Bo.md"):
    return {"file": file, "when": when, "who": who, "quote": words}


def test_search_reads_every_chat_once_and_nothing_a_machine_wrote(vault):
    found = vault.search("BADGER")
    assert found.startswith("3 messages match")            # the copy of the chat adds nothing
    assert "Washed Badger" in found
    assert "summary" not in found and "You still have" not in found


def test_search_narrows_by_sender_and_day(vault):
    assert vault.search("volvo|badger", who="bo ex").startswith("1 messages match")
    assert vault.search("badger", since="2022-01-01").startswith("1 messages match")
    assert vault.search("badger", until="2020-05-21").startswith("1 messages match")
    assert vault.search("submarine") == "No message matches."


def test_read_shows_who_said_what_around_a_moment(vault):
    shown = vault.read("Telegram/Bo/Bo.md", "2020-05-21 14:16", before=1, after=1)
    assert shown.splitlines() == ["[2020-05-21 14:14] Bo Example: My old Volvo is **sold** [link]",
                                  "[2020-05-21 14:16] Ann Owner: I named mine Badger"]


@pytest.mark.parametrize("file", ["../secret.md", "Memory Summaries/Timeline.md", "Telegram/Bo/Bo.txt"])
def test_read_stays_inside_the_messages(vault, file):
    with pytest.raises((ValueError, OSError)):
        vault.read(file, "2020")


def test_a_quote_counts_only_as_its_sender_wrote_it_that_day(vault):
    assert vault.has(quote("i named mine  badger"))
    assert vault.has(quote("Badger is gone, money received", when="2024-02-02"))
    assert not vault.has(quote("I named mine Badger", who="Bo Example"))
    assert not vault.has(quote("I named mine Badger", when="2020-05-22 14:16"))
    assert not vault.has(quote("I named my Volvo Badger"))
    assert not vault.has(quote("", when="2020-05-21"))


def card(*evidence):
    return {"name": "Badger, a car", "also_called": [], "status": "ended", "is": "", "since": "", "until": "2024-02",
            "sure": "certain", "why": "", "evidence": list(evidence)}


def reader(*answers):
    """A model that gives these saves one after another; what it was sent is kept."""
    sent, left = [], list(answers)

    def send(body):
        sent.append([dict(m) for m in body["messages"]])
        content = left.pop(0)
        return {"stop_reason": "tool_use", "usage": {}, "content": content}
    return send, sent


def save(*cards):
    return [{"type": "tool_use", "id": "t", "name": "save_cards",
             "input": {"cards": list(cards), "not_his": [], "ask_him": []}}]


def test_a_card_on_a_quote_nobody_wrote_is_sent_back(vault, tmp_path):
    good = card(quote("I named mine Badger"))
    send, sent = reader(save(card(quote("My Badger is a Volvo"))), save(card()), save(good))
    kept = mc.run(vault, "", "go", send, lambda *_: None, tmp_path / "kept.json")
    assert kept["cards"] == [good]
    assert sent[1][-1]["content"][0]["is_error"] and "not found" in sent[1][-1]["content"][0]["content"]
    assert "no evidence" in sent[2][-1]["content"][0]["content"]


def test_a_broken_search_is_told_to_the_reader_and_a_stopped_run_goes_on(vault, tmp_path):
    kept = tmp_path / "kept.json"
    send, sent = reader([{"type": "tool_use", "id": "a", "name": "search", "input": {"pattern": "(("}}])
    with pytest.raises(IndexError):                         # the connection is lost after the first answer
        mc.run(vault, "", "go", send, lambda *_: None, kept)
    assert sent[1][-1]["content"][0]["is_error"]
    send, sent = reader(save(card(quote("I named mine Badger"))))
    assert mc.run(vault, "", "go", send, lambda *_: None, kept)["cards"]
    assert len(sent[0]) == 3


def test_the_owners_answer_is_a_message_that_can_be_quoted(vault, tmp_path):
    answers = tmp_path / "said.md"
    answers.write_text("**2026-01-05 10:00 · Ann Owner**\nWas Badger ever yours?\nHis first, then mine\n", "utf-8")
    vault = mc.Vault(vault.root, answers=answers)
    assert "Answers.md" in vault.search("then mine")
    assert vault.has(quote("His first, then mine", when="2026-01-05", file="Answers.md"))


def test_an_update_changes_only_what_it_saved():
    old = {"subject": "cars", "cards": [{"name": "Volvo"}, {"name": "Saab", "status": "now"}],
           "not_his": [{"name": "Badger"}, {"name": "Tram"}], "ask_him": ["Badger?"]}
    new = mc.merged(old, {"cards": [{"name": "Saab", "status": "ended"}, {"name": "Badger"}], "not_his": [], "ask_him": []})
    assert new == {"subject": "cars", "cards": [{"name": "Volvo"}, {"name": "Saab", "status": "ended"}, {"name": "Badger"}],
                   "not_his": [{"name": "Tram"}], "ask_him": []}
