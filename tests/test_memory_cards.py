# SPDX-License-Identifier: AGPL-3.0-only
"""Cards from the original messages (scripts/memory_cards.py): what the reader may see, and that no card is kept on a
quote nobody wrote. Invented data only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import memory_cards as mc  # noqa: E402
import memory_cards_daily as daily  # noqa: E402
import memory_check as check  # noqa: E402
import memory_sources as sources  # noqa: E402
import memory_subjects as ms  # noqa: E402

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


def test_a_recording_is_read_around_the_words_of_a_line_since_all_its_lines_have_one_date(vault):
    lines = [f"**[00:{i:02d}:00] Bo:** remark {i}" for i in range(50)]
    (vault.root / "Diary" / "2024-05-05 call.md").write_text("\n\n".join(lines), "utf-8")
    got = vault.read("Diary/2024-05-05 call.md", "2024-05-05", before=1, after=2, around="Bo:** remark 40")
    assert "remark 39" in got and "remark 41" in got and "remark 5\n" not in got


def test_the_assistants_own_chat_is_searched_only_when_it_is_named(vault):
    path = vault.root / "Telegram" / "Helper" / "Helper.md"
    path.parent.mkdir()
    path.write_text("**2024-03-03 10:00 · Helper**\nI sold Badger for you\n", "utf-8")
    mine = mc.Vault(vault.root, only_asked=("Telegram/Helper/",))
    found = mine.search("badger")
    assert "for you" not in found and '1 more in your own chat with him' in found and 'folder "Telegram/Helper"' in found
    assert "for you" in mine.search("badger", folder="Telegram/Helper")
    assert "for you" in vault.search("badger")


def test_what_he_agreed_to_with_an_assistant_can_be_read_with_what_he_answered(vault):
    """The program's words are no evidence and are not searched, but "Badger is gone" alone would not say what it answers."""
    around = vault.read("Telegram/Bo/Bo.md", "2024-02-02")
    assert "Helper Bot (a program): You still have Badger" in around
    assert "1 more were written by programs" in vault.search("still have badger")
    assert "You still have" in vault.search("badger", who="Helper Bot")
    assert not vault.has(quote("You still have Badger", who="Helper Bot", when="2024-02-03 09:00"))


def test_what_he_wrote_in_the_app_is_his_though_the_bot_copied_it(vault):
    path = vault.root / "Telegram" / "Helper" / "Helper.md"
    path.parent.mkdir()
    path.write_text("**2024-03-03 10:00 · Helper Bot**\nAccept the free permit?\n\n"
                    "**2024-03-03 10:01 · Helper Bot**\n📱 Accept the permit\n", "utf-8")
    his = mc.Vault(vault.root, machines=["Helper Bot"], owner="Ann Owner")
    assert his.has(quote("Accept the permit", when="2024-03-03 10:01", file="Telegram/Helper/Helper.md"))
    assert his.search("permit").startswith("1 messages match")
    assert "Helper Bot (a program): Accept the free" in his.read("Telegram/Helper/Helper.md", "2024-03-03")


def test_a_file_that_changed_is_read_again_and_one_outside_the_days_is_not_shown(vault):
    path = vault.root / "Telegram" / "Bo" / "Bo.md"
    assert "Kestrel" not in vault.read("Telegram/Bo/Bo.md", "2024-02-02")
    path.write_text(CHAT + "\n**2024-02-04 09:00 · Ann Owner**\nNow a Kestrel\n", "utf-8")
    import os
    os.utime(path, (2_000_000_000, 2_000_000_000))
    assert "Kestrel" in vault.read("Telegram/Bo/Bo.md", "2024-02-02")
    assert vault.search("badger", since="2021-01-01", until="2021-12-31").startswith("1 messages match")


def quote(words, who="Ann Owner", when="2020-05-21 14:16", file="Telegram/Bo/Bo.md"):
    return {"file": file, "when": when, "who": who, "quote": words}


def test_search_reads_every_chat_once_and_nothing_a_machine_wrote(vault):
    found = vault.search("BADGER")
    assert found.startswith("3 messages match")            # the copy of the chat adds nothing
    assert "Washed Badger" in found
    assert "summary" not in found and "You still have" not in found


@pytest.mark.parametrize("name", ["Bo\x85Fictional", "Bo\nFictional"])
def test_a_chat_whose_name_holds_a_line_break_is_searched_like_any_other(vault, name):
    chat = vault.root / "Instagram" / name / f"{name}.md"
    chat.parent.mkdir(parents=True)
    chat.write_text("**2024-02-03 10:00 · Bo**  \nthe zeppelin is booked\n", "utf-8")
    assert "the zeppelin is booked" in vault.search("zeppelin")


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
    kept = tmp_path / "not made yet" / "kept.json"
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


def test_what_is_new_is_told_once_and_late_backups_are_not_missed(vault):
    state = {"since": "2024-01-01", "seen": {}, "ran": 0}
    text, seen, more = daily.news(vault, state)
    assert text.count("Badger is gone") == 1 and "Volvo" not in text and "still have" not in text and not more
    state["seen"] = json.loads(json.dumps(seen))
    assert daily.news(vault, state)[0] == ""
    chat = vault.root / "Telegram/Bo/Bo.md"
    chat.write_text(CHAT + "\n**2024-02-02 09:00 · Bo Example**\nsame minute\n", "utf-8")
    late = vault.root / "WhatsApp/Cy.md"
    late.parent.mkdir()
    late.write_text("**2024-01-15 10:00 · Cy**\nan older chat, backed up late\n", "utf-8")
    text = daily.news(vault, state)[0]
    assert "same minute" in text and "backed up late" in text and "Badger is gone" not in text


def test_more_than_one_reader_can_hold_waits_for_the_next(vault):
    state = {"since": "2020-01-01", "seen": {}, "ran": 0}
    told = []
    for _ in range(9):
        text, state["seen"], more = daily.news(vault, state, limit=10)
        told.append(text)
        if not more:
            break
    assert "Volvo" in told[0] and "Badger is gone" not in told[0]
    assert "\n".join(told).count("Badger is gone") <= 2 and "Badger is gone" in "\n".join(told)


def test_the_daily_run_changes_only_the_cards_it_saved_and_keeps_the_old_ones(vault, tmp_path):
    folder, state_dir = tmp_path / "Memory Summaries" / "Cards", tmp_path / "state"
    old = {"subject": "cars", "about": "cars", "ask_him": ["?"], "not_his": [],
           "cards": [{**card(quote("I named mine Badger")), "status": "now"}, {**card(quote("I named mine Badger")), "name": "Saab"}]}
    mc.write(folder / "cars.json", old)
    mc.write(folder / "homes.json", {"subject": "homes", "cards": [], "not_his": []})
    mc.write(state_dir / "state.json", {"since": "2024-01-01", "seen": {}, "ran": 0})
    gone = {**card(quote("Badger is gone", when="2024-02-02 09:00")), "subject": "cars"}

    def lost(body):
        raise RuntimeError("no connection")
    with pytest.raises(RuntimeError):
        daily.update(vault, folder, state_dir, "Ann Owner", lost)
    assert json.loads((state_dir / "state.json").read_text())["seen"] == {}         # read again next time
    send, sent = reader([{"type": "tool_use", "id": "t", "name": "save_cards", "input": {"cards": [gone], "not_his": [], "new_subjects": []}}])
    assert daily.update(vault, folder, state_dir, "Ann Owner", send) == 1
    assert "Badger is gone" in sent[0][0]["content"]
    assert "I named mine Badger" not in sent[0][0]["content"].split("Badger is gone")[0]     # old quotes are not sent
    now = json.loads((folder / "cars.json").read_text())
    assert [(c["name"], c["status"]) for c in now["cards"]] == [("Saab", "ended"), ("Badger, a car", "ended")]
    assert [e["quote"] for e in now["cards"][1]["evidence"]] == ["I named mine Badger", "Badger is gone"]    # and not lost
    assert "subject" not in now["cards"][1] and now["ask_him"] == ["?"]
    [kept] = (state_dir / "before").glob("*/*.json")
    assert json.loads(kept.read_text()) == old
    assert daily.update(vault, folder, state_dir, "Ann Owner", lost) == 0           # nothing new: nobody is asked


def test_a_card_that_has_quotes_needs_no_new_one_and_a_new_card_does(vault, tmp_path):
    good = quote("I named mine Badger")
    sets = {"cars": {"cards": [card(good)], "not_his": []}, "names": {"cards": [card(quote("Badger is gone"))], "not_his": []}}
    had = daily.evidence(sets)
    assert len(had[mc.squash("Badger, a car")]) == 2                # one card in two subjects
    send, sent = reader(save({**card(), "name": "Saab"}), save(card()))
    assert mc.run(vault, "", "go", send, lambda *_: None, tmp_path / "kept.json", known=had)["cards"] == [card()]
    assert "Saab: no evidence" in sent[1][-1]["content"][0]["content"]


def call(name, **given):
    return [{"type": "tool_use", "id": "t", "name": name, "input": given}]


def test_the_daily_reader_can_open_a_subject_but_not_use_one_nobody_named(vault, tmp_path):
    folder, state_dir = tmp_path / "Memory Summaries" / "Cards", tmp_path / "state"
    mc.write(folder / "cars.json", {"subject": "cars", "title": "Cars", "about": "cars", "cards": [], "not_his": []})
    mc.write(state_dir / "state.json", {"since": "2024-01-01", "seen": {}, "ran": 0})
    boat = {**card(quote("I named mine Badger")), "name": "Boat", "subject": "sailing", "matters": 4, "next": "2030-05-01"}
    new = {"id": "sailing", "title": "Sailing", "about": "His boat."}
    send, sent = reader(call("save_cards", cards=[boat], not_his=[], new_subjects=[]),
                        call("save_cards", cards=[boat], not_his=[], new_subjects=[{**new, "id": "cars"}]),
                        call("save_cards", cards=[boat], not_his=[], new_subjects=[new]))
    assert daily.update(vault, folder, state_dir, "Ann Owner", send) == 1
    assert "no subject sailing" in sent[1][-1]["content"][0]["content"] and "that id is taken" in sent[2][-1]["content"][0]["content"]
    made = json.loads((folder / "sailing.json").read_text())
    assert (made["title"], [c["name"] for c in made["cards"]]) == ("Sailing", ["Boat"])
    assert "ask_him" not in daily.tools()[2]["input_schema"]["properties"] and "ask_him" in mc.TOOLS[2]["input_schema"]["properties"]


def test_the_daily_reader_says_what_matters_and_when(vault):
    item = daily.tools()[2]["input_schema"]["properties"]["cards"]["items"]
    assert {"matters", "next"} <= set(item["required"]) and "matters" not in mc.TOOLS[2]["input_schema"]["properties"]["cards"]["items"]["properties"]
    change = {"cards": [{"name": "Boat", "subject": "cars", "next": "in May"}, {"name": "Saab", "subject": "cars", "next": ""}], "not_his": []}
    assert daily.bad_change({"cars"}, change) == ["Boat: next is not a day: in May"]


def test_all_cards_are_weighed_against_each_other_once(vault, tmp_path):
    folder = tmp_path / "Cards"
    mc.write(folder / "cars.json", {"subject": "cars", "cards": [card(), {**card(), "name": "Saab"}], "not_his": [{"name": "Tram"}]})
    mc.write(folder / "homes.json", {"subject": "homes", "cards": [{**card(), "name": "Flat"}], "not_his": []})
    given = {"matters_5": [3], "matters_4": [], "matters_3": [], "matters_2": [1], "matters_1": [], "next": [{"n": 3, "day": "2030-05-01"}]}
    send, sent = reader(call("save_weights", **given), call("save_weights", **{**given, "matters_1": [2, 9]}),
                        call("save_weights", **{**given, "matters_1": [2], "next": [{"n": 3, "day": "soon"}]}),
                        call("save_weights", **{**given, "matters_1": [2]}))
    assert daily.weigh(vault, folder, tmp_path / "state", "Ann Owner", send) == 3
    said = [m[-1]["content"][0]["content"] for m in sent[1:]]
    assert "2: 0 times" in said[0] and "no card 9" in said[1] and "not a day: soon" in said[2]
    assert "3. Flat (ended" in sent[0][0]["content"]
    cars, homes = (json.loads((folder / f).read_text()) for f in ("cars.json", "homes.json"))
    assert [(c["matters"], c["next"]) for c in cars["cards"] + homes["cards"]] == [(2, ""), (1, ""), (5, "2030-05-01")]
    assert cars["not_his"] == [{"name": "Tram"}]
    assert daily.weigh(vault, folder, tmp_path / "state", "Ann Owner", send) == 0        # nobody is asked again


def test_the_subject_finder_sees_where_he_writes_and_what_he_said(vault):
    chats, said = ms.life(vault, "Ann Owner")
    assert "Telegram/Bo: 6, 4, 0, 2020-05 to 2024-02" in chats and "Memory Summaries" not in chats
    assert said == ""                                       # nothing long enough to show
    (vault.root / "Diary/2022-01-01.md").write_text("A long day at the harbour, painting the boat with Bo again.", "utf-8")
    assert "[2022-01-01] Diary: A long day at the harbour" in ms.life(vault, "Ann Owner")[1]


def test_every_card_gets_exactly_one_subject():
    s = {"id": "cars", "title": "Cars", "about": ""}
    ok = {"subjects": [s], "places": [{"card": 1, "subject": "cars"}, {"card": 2, "subject": "cars"}]}
    assert ms.misplaced(2, ok) == []
    assert ms.misplaced(3, ok) == ["card 3: no place"]
    assert ms.misplaced(1, ok) == ["there is no card 2"]
    assert "card 1: more than one place" in ms.misplaced(2, {**ok, "places": ok["places"] + ok["places"][:1]})
    assert "card 1: there is no subject homes" in ms.misplaced(1, {**ok, "places": [{"card": 1, "subject": "homes"}]})
    assert ms.misplaced(0, {"subjects": [s, s, {**s, "id": "His Cars"}], "places": []}) == ["not an id: His Cars", "cars: that id is taken"]


def test_a_dropped_card_must_live_on_in_another():
    old = {"cards": [{"name": "Volvo"}, {"name": "Badger"}], "not_his": []}
    change = {"cards": [], "not_his": [], "ask_him": [], "drop": [{"name": "Badger", "same_as": "volvo"}]}
    assert ms.lost(old, change) == [] and mc.merged(old, change)["cards"] == [{"name": "Volvo"}]
    for same_as in ("Saab", "Badger"):
        assert ms.lost(old, {**change, "drop": [{"name": "Badger", "same_as": same_as}]})


def test_subjects_are_worked_out_filled_and_put_in_place(vault, tmp_path):
    folder, out, state_dir = tmp_path / "Cards", tmp_path / "out", tmp_path / "state"
    old = {"subject": "things", "cards": [card(quote("I named mine Badger")), {**card(quote("I named mine Badger")), "name": "Boat"}],
           "not_his": []}
    mc.write(folder / "things.json", old)
    found = [{"id": "cars", "title": "Cars", "about": "What he drives."}, {"id": "sea", "title": "The sea", "about": "Boats."}]
    nothing = {"cards": [], "not_his": [], "ask_him": [], "drop": []}
    asked = []

    def send(body):
        task = body["messages"][0]["content"]
        asked.append(task)
        if "save_subjects" in task:
            content = call("save_subjects", subjects=found, places=[{"card": 1, "subject": "cars"}, {"card": 2, "subject": "sea"}])
        elif "Badger, a car" in task:
            content = call("save_cards", **{**nothing, "cards": [{**card(quote("I named mine Badger")), "name": "Volvo"}]})
        else:
            content = call("save_cards", **nothing)
        return {"stop_reason": "tool_use", "usage": {}, "content": content}
    with pytest.raises(RuntimeError, match="cars, sea"):    # the readers stopped: what is found stays
        ms.work_out(vault, folder, out, "Ann Owner", send, lambda name: None)
    done = ms.work_out(vault, folder, out, "Ann Owner", None, lambda name: ms.one(vault, out, "Ann Owner", send, name))
    assert [(d["title"], [c["name"] for c in d["cards"]], [c["name"] for c in d["not_his"]]) for d in done] == [
        ("Cars", ["Badger, a car", "Volvo"], []), ("The sea", ["Boat"], [])]
    assert len(asked) == 3
    assert json.loads((folder / "things.json").read_text()) == old, "nothing is in place yet"
    ms.work_out(vault, folder, out, "Ann Owner", None, None)      # done: nobody is asked again
    assert ms.install(folder, out, state_dir) == 2
    assert {f.name: json.loads(f.read_text())["order"] for f in folder.glob("*.json")} == {"cars.json": 1, "sea.json": 2}
    [kept] = (state_dir / "before").glob("*/things.json")
    assert json.loads(kept.read_text()) == old


def full(name, says, **more):
    return {**card(quote("I named mine Badger")), "name": name, "is": says, "also_called": [], "why": "his words", **more}


def verdict(n, word, true="", *quotes):
    return {"n": n, "verdict": word, "what_is_true": true, "evidence": list(quotes)}


def test_cards_are_checked_blind_put_right_and_not_asked_about_again(vault, tmp_path):
    folder, state_dir, asked = tmp_path / "Cards", tmp_path / "state", []
    done = full("Boat", "A boat.", checked="2024-01-01", matters=2, next="")
    old = {"subject": "cars", "title": "Cars", "about": "", "ask_him": [], "cards": [
        full("Badger", "Still his.", matters=5, next=""), done], "not_his": [{"name": "Volvo", "why": "Bo's.", "evidence": []}]}
    mc.write(folder / "cars.json", old)
    gone = quote("Badger is gone", when="2024-02-02 09:00")
    fix = {**{k: v for k, v in full("Badger", "Sold in 2024.").items()}, "n": 1, "decision": "correct", "reason": "sold",
           "kind": "cards", "status": "ended", "until": "2024-02-02", "evidence": [gone]}

    def send(body):
        task = body["messages"][0]["content"]
        asked.append(task)
        if len(body["messages"]) > 1:                      # the first time its quote was nobody's
            return {"stop_reason": "tool_use", "usage": {}, "content": call("save_corrections", corrections=[fix])}
        if "The statements" in task:
            content = call("save_verdicts", verdicts=[verdict(1, "wrong", "It was sold.", gone), verdict(2, "right")])
        else:
            content = call("save_corrections", corrections=[{**fix, "evidence": [quote("Badger flew away")]}])
        return {"stop_reason": "tool_use", "usage": {}, "content": content}
    assert check.bring(folder, state_dir, lambda path: None) == (0, 0, 2), "the readers stopped: all of it waits"
    assert json.loads((folder / "cars.json").read_text()) == old
    each = lambda path: check.job(vault, "Ann Owner", send, path)  # noqa: E731
    assert check.bring(folder, state_dir, each) == (2, 1, 0)
    assert "his words" not in asked[0] and "I named mine" not in asked[0] and "Boat" not in asked[0]
    new = json.loads((folder / "cars.json").read_text())
    assert [(c["name"], c["is"], c["matters"]) for c in new["cards"]] == [("Badger", "Sold in 2024.", 5), ("Boat", "A boat.", 2)]
    assert new["cards"][0]["evidence"] == [gone] and all(c["checked"] for k in check.KINDS for c in new[k])
    assert json.loads(next((state_dir / "before").glob("*-check/cars.json")).read_text()) == old
    assert check.bring(folder, state_dir, None) == (0, 0, 0) and not (state_dir / "checking").exists()


def test_a_verdict_is_kept_until_its_card_is_done(vault, tmp_path):
    folder, state_dir, jobs = tmp_path / "Cards", tmp_path / "state", []
    mc.write(folder / "cars.json", {"subject": "cars", "cards": [full("Badger", "Still his.")], "not_his": []})

    def each(path):
        jobs.append(path.stem.split("-")[0])
        if jobs[-1] == "check":
            mc.write(path.with_suffix(".done"), {"verdicts": [verdict(1, "cannot_tell", "Nobody says.")]})
        elif len(jobs) > 2:
            mc.write(path.with_suffix(".done"), {"corrections": [{"n": 1, "decision": "keep", "reason": "it is there"}]})
    assert check.bring(folder, state_dir, each) == (0, 0, 1)
    assert check.bring(folder, state_dir, each) == (1, 0, 0)
    assert jobs == ["check", "fix", "fix"]


def test_what_is_wrong_with_corrections(vault):
    cards = [("cards", full("Badger", "His.")), ("cards", full("Boat", "His."))]
    good = {**full("Badger", "Sold."), "n": 1, "decision": "correct", "reason": "", "kind": "cards"}
    bad = lambda *given: check.bad_corrections(vault, cards, {1}, {"corrections": list(given)})  # noqa: E731
    assert bad(good) == [] and bad({"n": 1, "decision": "keep", "reason": ""}) == []
    assert bad() == ["no single entry for 1"] and bad({**good, "n": 7}) == ["no single entry for 1", "7: no such card"]
    assert bad({**good, "name": "BOAT"}) == ["1: another card has that name"]
    assert bad({**good, "since": "last May"}) == ["1: not a date: last May"]
    moved = check.corrected({"cards": [c for _, c in cards], "not_his": []}, {"corrections": [
        {"n": 2, "decision": "correct", "kind": "not_his", "name": "Boat", "why": "Bo's", "evidence": []}]}, "2024-03-01")
    assert moved["not_his"] == [{"name": "Boat", "why": "Bo's", "evidence": [], "checked": "2024-03-01"}]


def test_a_changed_card_is_checked_again():
    sets = {"cars": {"subject": "cars", "cards": [{**full("Badger", "His."), "checked": "2024-01-01"}], "not_his": []}}
    after = daily.apply(sets, {"cards": [{**full("Badger", "Sold."), "subject": "cars"}], "not_his": [], "new_subjects": []})
    assert "checked" not in after["cars"]["cards"][0]


def test_who_and_what_proves_nothing_is_worked_out_once(tmp_path):
    for rel, text in {"Telegram/Bo.md": CHAT, "Digest/week.md": "Ann seems to own a Volvo."}.items():
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_text(text, "utf-8")
    vault, state_dir, asked = mc.Vault(tmp_path, skip=["Memory Summaries"]), tmp_path / "state", []

    def send(body):
        asked.append(body["messages"][0]["content"])
        wrong = len(body["messages"]) == 1
        return {"stop_reason": "tool_use", "usage": {}, "content": call(
            "save_sources", programs=["Nobody" if wrong else "Helper Bot"], folders=["Digest"])}
    (state_dir / "x").mkdir(parents=True)
    vault.skip += ("state",)
    found = sources.sort(vault, state_dir, "Ann Owner", send)
    assert found["programs"] == ["Helper Bot"] and found["folders"] == ["Digest"] and len(asked) == 2
    assert "Digest/week.md: Ann seems to own a Volvo." in asked[0] and "Helper Bot (1): You still have Badger" in asked[0]
    assert sources.sort(vault, state_dir, "Ann Owner", None) == found, "nothing new: nobody is asked"
    (tmp_path / "Gmail").mkdir()
    (tmp_path / "Gmail/a.md").write_text(CHAT, "utf-8")
    assert sources.sort(vault, state_dir, "Ann Owner", send)["looked"] == ["Digest", "Gmail", "Telegram"]


def test_the_first_cards_are_made_when_the_imports_have_ended(tmp_path):
    vault, folder, state_dir = mc.Vault(tmp_path / "vault"), tmp_path / "Cards", tmp_path / "state"
    chat, hour = tmp_path / "vault/Telegram/Bo.md", 3600
    chat.parent.mkdir(parents=True)

    def due(size, now):
        chat.write_text("x" * size, "utf-8")
        return ms.due(vault, folder, state_dir, now)
    assert not due(ms.LITTLE - 1, 99 * hour), "too little to work out a life"
    assert not due(1_000_000, 100 * hour) and not due(2_000_000, 102 * hour), "still coming in"
    assert not due(2_000_100, 104 * hour) and due(2_000_200, 105 * hour)
    (state_dir / "subjects").mkdir()
    assert due(9_000_000, 105 * hour), "a stopped run goes on"
    (state_dir / "subjects").rmdir()
    mc.write(folder / "cars.json", {})
    assert not due(2_000_000, 106 * hour) and not due(2_900_000, 200 * hour), "the daily run brings these up to date"
    assert not due(3_100_000, 300 * hour) and due(3_100_000, 303 * hour), "another source came"
