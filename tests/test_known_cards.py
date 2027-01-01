# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/cards.py `known`: the cards a text names, put under what the bot reads. All names are invented."""
from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta

import pytest

import cards
import people_link as PL
from people_registry import Registry


class Corpus:
    """What the owner's records would say: how often a word is written with a capital, and in how many notes it is."""
    built, COMMON_SHARE = 1, 0.04
    PLAIN = {"first": 0.05, "light": 0.05, "third": 0.1, "my": 0.1, "boat": 0.0, "лодка": 0.0, "notes": 0.04, "about": 0.0,
             "прошла": 0.0, "festival": 0.3, "real": 0.05, "folders": 0.05, "зона": 0.0}
    OFTEN = {"kestrel": 0.2}

    def capitalised(self, word):
        return self.PLAIN.get(word.casefold())

    def share(self, word):
        return self.OFTEN.get(word.casefold(), 0.001)


CARDS = [
    ("Переправа, short film after a song", ["Pereprava", "my first film"], "His short film, shot on a river. It won two prizes."),
    ("Ada Sample, friend from school", ["Ада Сампле"], "A friend since school."),
    ("Ada Sample: 300 euros lent", ["Ada Sample"], "Lent in May."),
    ("Ada Brenn, neighbour", [], "Lives next door."),
    ("Boris 'Bo' Vetrov, colleague", ["Борис Ветров"], "Works with him."),
    ("Timur, classmate", [], "A classmate."),
    ("Zelda Marsh fund", ["Zelda"], "A fund."),
    ("First Light, short film (2026)", ["First Light"], "His last film."),
    ("Third, electric motorcycle", ["Third"], "A motorcycle."),
    ("About 35,000 coins", ["About 35"], "Coins."),
    ("Kestrel, his company", ["Kestrel"], "A company."),
    ("Yawl, his boat", ["моя лодка", "my boat"], "A boat on the lake."),
    ("Yawl papers", [], "The papers of the boat."),
    ("Real Folders, his recordings", ["Real Folders"], "Recordings."),
]


@pytest.fixture
def known(tmp_path):
    (tmp_path / "things.json").write_text(json.dumps({"subject": "things", "cards": [
        {"name": n, "also_called": a, "is": i, "status": "now", "matters": 3} for n, a, i in CARDS],
        "not_his": [{"name": "Gullwing car", "also_called": ["Gullwing"], "why": "It is his neighbour's. He only drove it."}]}), "utf-8")
    people = {"ada": {"p1", "p2"}, "timur": {"p3"}, "igor": {"p4"}, "sample": {"p1"}}
    made = cards.Cards(tmp_path)
    return lambda text, **kw: [c["line"][2:].split(":")[0] if not c["line"].startswith("- Ada Sample: 300") else "300"
                               for c in made.known(text, Corpus(), lambda: people, **kw)]


FILM = "Переправа, short film after a song"


def test_a_friend_asks_where_to_watch_his_film(known):
    """What failed: the message stood in a list of chats, and the bot did not know whose film it is."""
    chats = "== chat=Igor (id 7) | 1 message waiting\nС новым годом! Подскажи, где можно посмотреть Переправа? Видел только трейлер"
    assert known(chats) == [FILM]


def test_case_forms_and_both_scripts(known):
    assert known("Мы вчера говорили про Переправу") == [FILM]
    assert known("have you seen Pereprava yet?") == [FILM]
    assert known("встретил Бориса Ветрова") == ["Boris 'Bo' Vetrov, colleague"]
    assert known("met Boris Vetrov and VETROV BORIS") == ["Boris 'Bo' Vetrov, colleague"]
    assert known("писал Аде Сампле") and known("писал Аду Сампле")


def test_a_first_name_two_people_have_is_nobody(known):
    assert known("Ada called") == []
    assert known("Timur called") == ["Timur, classmate"]
    assert known("Timur Nazarov called") == []                        # somebody else
    assert known("Igor Timur called") == []


def test_the_full_name_beats_a_part_and_everything_on_it_is_told(known):
    assert known("Ada Sample called") == ["Ada Sample, friend from school", "300"] or \
        known("Ada Sample called") == ["300", "Ada Sample, friend from school"]
    assert known("Zelda called") == []                                # only the beginning of a longer name
    assert known("Zelda Marsh fund answered") == ["Zelda Marsh fund"]


def test_plain_words_are_no_names(known):
    assert known("the third time I saw the first light, about 35 people, my boat, моя лодка") == []
    assert known("we saw First Light yesterday") == ["First Light, short film (2026)"]
    assert known("the First Light Festival") == []
    assert known("Kestrel again") == []                               # in every other note: it tells nothing
    assert known("yesterday Переправилась") == []


def test_one_word_is_the_card_called_so_whatever_else_is_named_after_it(known):
    assert known("sailing the Yawl") == ["Yawl, his boat"]


def test_numbers_count(known):
    assert known("About 35,000 coins") == [] and known("About 36,000 coins") == []
    assert known("First Light 2") == ["First Light, short film (2026)"]


def test_a_path_or_an_address_is_nothing_said(known):
    assert known("/vault/Real Folders/x.md, https://pereprava.example/Переправа and Chat_Timur_x") == []


def test_what_is_not_his_is_said_so(tmp_path, known):
    made = cards.Cards(tmp_path)
    [card] = made.known("the Gullwing is here", Corpus(), dict)
    assert card["line"] == "- Gullwing car: NOT his. It is his neighbour's."


def test_what_it_has_been_told_or_has_itself_is_not_told_again(tmp_path, known):
    made = cards.Cards(tmp_path)
    [card] = made.known("Pereprava", Corpus(), dict)
    assert re.fullmatch(r"[0-9a-f]{16}", card["id"]) and card["line"].startswith(f"- {FILM}: now. His short film, shot on a river.")
    assert "prizes" not in card["line"]
    assert made.known("Pereprava", Corpus(), dict, skip=[card["id"]]) == []
    assert made.known(f"- {FILM}: NOW, since 2021", Corpus(), dict) == []


def test_a_changed_card_is_read_again_and_people_only_then(tmp_path, known):
    made, asked = cards.Cards(tmp_path), []
    people = lambda: asked.append(1) or {}  # noqa: E731
    made.known("x", Corpus(), people)
    made.known("Ostrov", Corpus(), people)
    assert len(asked) == 1
    (tmp_path / "more.json").write_text(json.dumps({"subject": "more", "cards": [{"name": "Ostrov, a novel", "status": "ended", "until": "2020", "is": "A novel."}]}), "utf-8")
    assert [c["line"] for c in made.known("Ostrov", Corpus(), people)] == ["- Ostrov, a novel: ended 2020. A novel."]
    assert len(asked) == 2


def test_big_texts_are_cut_and_quick(tmp_path, known):
    text = "Слово за словом, and a Word with Other Words. " * 4000
    known("warm")
    t0 = time.perf_counter()
    assert known(text + " Pereprava") == []                           # past what is looked at
    assert time.perf_counter() - t0 < 1.5                            # about 0.1 s; a shared runner is slower
    many = " and ".join(["Pereprava", "Timur", "Yawl"] * 2000)
    assert len(known(many)) == 3


def test_no_cards_or_no_statistics(tmp_path):
    assert cards.Cards(tmp_path / "none").known("Pereprava") == []
    (tmp_path / "a.json").write_text(json.dumps({"subject": "a", "cards": [{"name": "Pereprava, film", "status": "now", "is": "A film."}]}), "utf-8")
    assert len(cards.Cards(tmp_path).known("see Pereprava")) == 1


def day(n):
    return (date.today() + timedelta(days=n)).isoformat()


LIFE = [
    ("Zoya Sample, his partner", ["Зоя", "Зойка", "Zoya"], "His partner since spring. They met at a lake.", 5, "2024-05", ""),
    ("Big loan", [], "A loan.", 5, "2020", day(90)),
    ("Zoya's visit", ["приезд Зои"], "She is with him.", 4, day(-5), day(4)),
    ("Old plan", [], "A plan.", 4, "2021", ""),
    ("Trifle", [], "New.", 3, day(-1), day(1)),
    ("Igor, colleague", [], "A colleague.", 4, "2019", day(6)),
    ("Trip", ["поездка с Зоей"], "A trip.", 3, "2024", ""),
]


@pytest.fixture
def life(tmp_path):
    def write(extra=()):
        (tmp_path / "life.json").write_text(json.dumps({"subject": "life", "cards": [
            {"name": n, "also_called": a, "is": i, "status": "now", "matters": m, "since": s, "next": d} for n, a, i, m, s, d in [*LIFE, *extra]]
            + [{"name": "Old job", "is": "A job.", "status": "ended", "until": "2019", "matters": 5}]}), "utf-8")
    write()
    made = cards.Cards(tmp_path)
    made.write = write
    return made


PEOPLE = {"zoya": {"z1", "z2"}, "sample": {"z1"}, "igor": {"i"}, "ida": {"a"}}


def test_his_life_these_days(life):
    """The people closest to him with their names in the other script, what matters most, and what matters now."""
    now = life.now(lambda: PEOPLE)
    assert [ln[2:].split(":")[0] for ln in now["text"].split("\n")] == [
        "Zoya Sample, his partner (also Зоя, Зойка)", "Big loan", "Zoya's visit (also приезд Зои)", "Igor, colleague"]
    assert now["text"].startswith("- Zoya Sample, his partner (also Зоя, Зойка): His partner since spring. They met at a lake.\n")
    assert f"She is with him. Next: {day(4)}." in now["text"]
    assert len(now["ids"]) == 4 and now["ids"][0] == cards.card_id(life.all()[0])
    assert life.now(None) is now                                     # the same text, and no people asked for again


def test_his_life_these_days_stays_short_and_follows_the_cards(life):
    first = life.now(lambda: PEOPLE)["text"]
    life.write([(f"Matter {i}", [], "Long words about it " * 20, 5, "2020", "") for i in range(200)] + [("Zoya Sample, friend", [], "Again.", 5, "2020", "")])
    now = life.now(lambda: PEOPLE)
    assert cards.NOW - 300 < len(now["text"]) <= cards.NOW and now["text"] != first
    assert now["text"].count("- Zoya Sample") == 1                   # two cards of one person are one line
    assert max(map(len, now["text"].split("\n"))) < 200


def test_no_life_without_cards(tmp_path):
    assert cards.Cards(tmp_path).now() == {"text": "", "ids": []}


def test_a_short_name_of_the_one_closest_to_him(life):
    """Two people of the registry are called so; the one who matters most to him is meant, in any case form."""
    for text in ("вам с Зоей хорошо?", "привет Зое", "что Зоя сказала"):
        assert [c["line"].split(":")[0] for c in life.known(text, Corpus(), lambda: PEOPLE)] == ["- Zoya Sample, his partner"], text
    assert life.known("Зоя Бренн пришла", Corpus(), lambda: PEOPLE) == []      # another Zoya
    assert life.known("мы взяли зонт, Зона, ЗОВ и Ида", Corpus(), lambda: PEOPLE) == []


def test_the_registry_s_name_words(tmp_path):
    reg = Registry(str(tmp_path / "people.db"))
    for name in ("Ada Sample", "Ада Бренн"):
        reg.add_alias(reg.new_person(name, "test"), name, "test")
    reg.db.commit()
    words = PL.PeopleLink(str(tmp_path / "people.db")).name_words(cards.folded)
    assert len(words["ada"]) == 2 and len(words["sample"]) == 1
