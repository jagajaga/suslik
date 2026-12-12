# SPDX-License-Identifier: AGPL-3.0-only
"""The people registry's name guard: a name that is another first name, or the owner's own name, never becomes a
person's name on its own. A program's guess (the chat-name guesser, a learned spelling) and the name of a record
merged in become a question for the owner, asked once; a name the owner removed or rejected never comes back;
an identifier shared under two different first names does not merge the two on its own.

All names here are invented. The owner is the fixture identity (tests/fixtures/instance.env: "Alex Example").
"""
import importlib.util
import json
from pathlib import Path

import pytest

import people
import people_digest
import people_match as M
import people_names as N
import people_repair as R
import people_seed as S
from people_registry import Registry

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def reg(tmp_path):
    r = Registry(tmp_path / "people.db")
    owner = r.new_person("Alex Example", "owner", owner=True)
    for a in ("Алекс", "Алекс Экзампл", "Lesha"):
        r.add_alias(owner, a, "owner")
    return r


def aliases(reg, pid):
    return set(reg.card(pid)["aliases"])


def pending(reg):
    return [(q["person_id"], q["text"]) for q in reg.name_questions(100)]


# ---------------------------------------------------------------- comparing names (no word lists)
@pytest.mark.parametrize("name,other", [
    ("Пётр Новак", "Petr Novak"),            # another script
    ("Пётр Новак", "ПЕТРО НОВАК"),           # the Ukrainian form, upper case
    ("Petr Novak", "Pyotr Novak"),           # another romanisation
    ("Пётр Новак", "Пётр"),                  # a part of the name
    ("Пётр Новак", "Novak"),
    ("Пётр Новак", "Пётр Новак Иванович"),   # a longer form
    ("Igor Zhukov", "Igor Jukov"),            # zh / j
    ("Kristina Lund", "Christina Lund"),      # k / ch
    ("Yegor Lund", "Egor Lund"),
    ("Petr Novak", "Petr Lindqvist"),         # same first name, another surname (a maiden name, a label)
])
def test_the_same_name_written_differently_is_no_conflict(name, other):
    assert not N.name_conflict(name, other)


@pytest.mark.parametrize("name,other", [
    ("Пётр Новак", "Эван"),                   # another first name
    ("Пётр Новак", "Эван Новак"),             # another first name with the same surname
    ("Ilya Petrov", "Olya"),                  # looks alike, is not
    ("Sasha", "Masha"),
    ("Anna", "Anton"),
])
def test_another_first_name_is_a_conflict(name, other):
    assert N.name_conflict(name, other)


def test_a_short_form_is_known_only_from_the_registry_or_the_owner():
    assert not N.name_conflict("Пётр Новак", "Петруша")  # a short form that keeps the spelling needs nothing
    assert N.name_conflict("Михаил Новак", "Миша")       # one that does not: nothing says they belong together...
    known = {tuple(sorted((N.fold("Михаил"), N.fold("Миша"))))}
    assert not N.name_conflict("Михаил Новак", "Миша", known)  # ...until the registry has learned it


def test_short_forms_are_learned_from_people_who_go_by_both(reg):
    mikhail = reg.new_person("Михаил Новак", "google-contacts")
    assert not reg.add_alias(mikhail, "Миша", "conversations")      # not known yet: asked
    for i in range(M.GIVEN_SUPPORT):
        p = reg.new_person(f"Михаил Тестов{i}", "google-contacts")
        reg.add_alias(p, "Миша", "telegram")
    other = Registry(reg.path)                                          # the pair is learned from them
    m2 = other.new_person("Михаил Лунд", "google-contacts")
    assert other.add_alias(m2, "Миша", "conversations")
    assert "Миша" in aliases(other, m2)


# ---------------------------------------------------------------- guessed names
def test_a_guessed_other_first_name_becomes_a_question_not_a_name(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    assert not reg.add_alias(peter, "Эван", "conversations")
    assert "Эван" not in aliases(reg, peter)
    assert pending(reg) == [(peter, "Эван")]
    assert not reg.add_alias(peter, "Эван", "conversations")  # asked once, not twice
    assert len(pending(reg)) == 1


def test_a_guessed_name_that_fits_is_added(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    assert reg.add_alias(peter, "Petr Novak", "conversations")
    assert "Petr Novak" in aliases(reg, peter) and not pending(reg)


def test_names_from_the_chat_itself_are_kept(reg):
    """A chat's title or a contact names that very account (the owner's own label for it): it is kept."""
    peter = reg.new_person("Пётр Новак", "google-contacts")
    assert reg.add_alias(peter, "Петя Рига", "telegram")
    assert "Петя Рига" in aliases(reg, peter)


def test_the_owners_answer_decides_for_good(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_alias(peter, "Эван", "conversations")
    reg.add_alias(peter, "Тимо", "conversations")
    q = {t: i for i, t in ((r["id"], r["text"]) for r in reg.name_questions(10))}
    reg.answer_name(q["Тимо"], "same")
    reg.answer_name(q["Эван"], "different")
    assert "Тимо" in aliases(reg, peter) and "Эван" not in aliases(reg, peter)
    assert not pending(reg)
    for source in ("conversations", "telegram", "google-contacts", "spelling"):
        assert not reg.add_alias(peter, "Эван", source)  # no source brings it back
    assert "Эван" not in aliases(reg, peter) and not pending(reg)


def test_the_owners_own_name_is_never_someone_elses(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    for source in ("conversations", "telegram", "spelling"):
        assert not reg.add_alias(peter, "Алекс", source)
        assert not reg.add_alias(peter, "Alex Example", source)
    assert aliases(reg, peter) == {"Пётр Новак"} and not pending(reg)
    namesake = reg.new_person("Alex Novak", "google-contacts")  # another Alex keeps his own first name
    assert reg.add_alias(namesake, "Alex", "conversations")


def test_a_learned_spelling_that_is_another_name_is_not_kept(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    assert reg.remember_spellings([("Эван Новак", peter), ("Alex Example", peter), ("Pyotr Novak", peter)]) == 1
    assert aliases(reg, peter) == {"Пётр Новак", "Pyotr Novak"}
    assert pending(reg) == [(peter, "Эван Новак")]


# ---------------------------------------------------------------- removed names stay removed
def test_a_name_the_owner_removed_is_never_added_again(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_alias(peter, "Петя Рига", "telegram")
    reg.remove_alias(peter, "Петя Рига")
    for source in ("telegram", "google-contacts", "conversations"):
        assert not reg.add_alias(peter, "Петя Рига", source)
    assert "Петя Рига" not in aliases(reg, peter)
    assert reg.add_alias(peter, "Петя Рига", "user")  # the owner can give it back
    assert "Петя Рига" in aliases(reg, peter)


def test_names_removed_before_the_guard_existed_stay_removed(tmp_path):
    reg = Registry(tmp_path / "people.db")
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.db.execute("DELETE FROM alias_question")
    reg.db.execute("DELETE FROM meta WHERE k='removed_names'")  # as on a registry from before
    reg.db.execute("INSERT INTO event(at, op, payload) VALUES (1, 'unalias', ?)",
                   (json.dumps({"person": peter, "text": "Эван"}),))
    reg.db.close()
    reg = Registry(tmp_path / "people.db")
    assert not reg.add_alias(peter, "Эван", "telegram")
    assert "Эван" not in aliases(reg, peter)


# ---------------------------------------------------------------- merges
def test_a_shared_identifier_under_another_first_name_asks_instead_of_merging(reg):
    peter = reg.new_person("Peter Novak", "telegram")
    evan = reg.new_person("Эван", "google-contacts")
    reg.add_identifier(peter, "phone", "+7 900 555-01-23", "telegram")
    assert reg.add_identifier(evan, "phone", "89005550123", "google-contacts") == evan
    assert reg.resolve(peter) != reg.resolve(evan)
    rows = reg.db.execute("SELECT rule FROM candidate WHERE state='pending'").fetchall()
    assert [r["rule"] for r in rows] == ["shared_phone"]
    assert reg.add_identifier(evan, "phone", "89005550123", "user", verified=True) == reg.resolve(peter)  # the owner's word


def test_the_name_of_a_record_merged_in_is_asked_about(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    guessed = reg.new_person("Эван", "telegram")  # a chat once named by a guess
    reg.add_alias(peter, "Petr Novak", "calendar")
    pid = reg.merge(guessed, peter, reason="user")
    assert reg.person(pid)["display_name"] == "Пётр Новак"
    assert "Эван" not in aliases(reg, pid) and "Petr Novak" in aliases(reg, pid)
    assert pending(reg) == [(pid, "Эван")]


def test_a_merged_in_name_that_fits_stays(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    other = reg.new_person("Petr", "telegram")
    pid = reg.merge(other, peter)
    assert "Petr" in aliases(reg, pid) and not pending(reg)


def test_names_the_owner_gave_survive_a_merge(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    other = reg.new_person("Эван", "user")
    pid = reg.merge(other, peter)
    assert "Эван" in aliases(reg, pid) and not pending(reg)


def test_questions_follow_a_merge(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_alias(peter, "Эван", "conversations")
    dup = reg.new_person("Petr Novak", "calendar")
    pid = reg.merge(peter, dup)
    assert [t for _, t in pending(reg)] == ["Эван"] and pending(reg)[0][0] == pid


# ---------------------------------------------------------------- the seed
def _write(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def sources(tmp_path, monkeypatch):
    root, ms = tmp_path / "bot", tmp_path / "ms"
    # chat 111: the guesser heard "your friend Evan" and, unsure, called the partner Evan; the roster made it canonical
    _write(root / "graphiti-feeder" / "roster.json", {
        "111": {"canonical": "Эван", "aliases": ["Peter Novak"]},
        "222": {"canonical": "Пётр Иванов", "aliases": []},
        "333": {"canonical": "Пётр Лунд", "aliases": ["Эвви"]}})  # a sure guess, still another first name
    _write(root / "data" / "conv-names.json", {
        "111": {"real_name": "Эван", "confidence": 0.6, "title": "Peter Novak"},
        "333": {"real_name": "Эвви", "confidence": 0.8, "title": "Пётр Лунд"},
        "222": {"real_name": "Алекс", "confidence": 0.9, "title": "Пётр Иванов"}})  # the owner, addressed
    _write(root / "data" / "aliases-tier2.json", {"results": {}})
    _write(root / "data" / "contacts.json", {"people": []})
    _write(ms / "voices" / "bank.json", {"people": {}})
    monkeypatch.setattr(S, "ROOT", root)
    monkeypatch.setattr(S, "MEETING_SYNC", ms)
    return root


def test_seed_uses_no_unsure_guess_and_never_the_owners_name(reg, sources):
    S.seed(reg)
    peter = reg.by_identifier("tg", "111")
    assert reg.person(peter)["display_name"] == "Peter Novak"
    assert "Эван" not in aliases(reg, peter)
    ivanov = reg.by_identifier("tg", "222")
    assert "Алекс" not in aliases(reg, ivanov)
    lund = reg.by_identifier("tg", "333")
    assert "Эвви" not in aliases(reg, lund)
    assert pending(reg) == [(lund, "Эвви")]


def test_seed_never_brings_back_a_removed_name(reg, sources):
    _write(sources / "data" / "conv-names.json", {"111": {"real_name": "Эван", "confidence": 0.9}})
    S.seed(reg)
    peter = reg.by_identifier("tg", "111")
    assert reg.person(peter)["display_name"] == "Эван"  # a sure guess may name a new chat...
    reg.rename(peter, "Peter Novak")
    reg.remove_alias(peter, "Эван")                         # ...until the owner says otherwise
    S.seed(reg)
    S.seed(reg)
    assert "Эван" not in aliases(reg, peter)


def test_seed_guesses_skip_the_chats_own_title():
    g = S.guesses({"1": {"real_name": "Peter Novak", "confidence": 0.5, "title": "Peter Novak"},
                   "2": {"real_name": "Эван", "confidence": 0.9, "diminutives": ["Эв"]}}, {})
    assert g["1"] == (set(), set())
    assert g["2"] == ({N.key("Эван"), N.key("Эв")}, set())


# ---------------------------------------------------------------- the roster builder
def _build_roster():
    spec = importlib.util.spec_from_file_location("build_roster", ROOT / "scripts" / "build-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_roster_takes_only_sure_guesses_that_are_not_the_owner():
    br = _build_roster()
    owner = br.owner_words()
    assert N.fold("Alex") in owner
    assert br.usable_guess({"real_name": "Эван", "confidence": 0.9}, owner)
    assert not br.usable_guess({"real_name": "Эван", "confidence": 0.6}, owner)
    assert not br.usable_guess({"real_name": "Алекс", "confidence": 0.95}, owner)
    assert not br.usable_guess({"real_name": None, "confidence": 0.95}, owner)


def test_roster_does_not_promote_or_add_an_unsure_guess(tmp_path, monkeypatch):
    br = _build_roster()
    _write(tmp_path / "data" / "aliases-tier2.json", {"results": {
        "Peter Novak": {"partner_id": "111", "real_name": "Эван", "confidence": 0.6},
        "Pete": {"partner_id": "222", "real_name": "Пётр Иванов", "confidence": 0.9}}, "auto_apply": {"Peter Novak": "Эван", "Pete": "Пётр Иванов"}})
    monkeypatch.setattr(br.os.path, "abspath", lambda p: str(tmp_path / "scripts" / "build-roster.py"))
    roster = {"111": {"canonical": "Peter Novak", "aliases": []}, "222": {"canonical": "Pete", "aliases": []}}
    br.fold_detected(roster)
    assert roster["111"]["canonical"] == "Peter Novak" and "Эван" not in roster["111"]["aliases"]
    assert roster["222"]["canonical"] == "Пётр Иванов"


# ---------------------------------------------------------------- the one-off repair
def test_repair_removes_the_owners_name_and_unsure_guesses_and_asks_about_the_rest(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_identifier(peter, "tg", "111", "telegram")
    rows = [("Алекс", "conversations"), ("Эван", "telegram"), ("Петруша", "conversations"), ("Эвви", "conversations"),
            ("Ян Новак", "spelling"), ("Петя Рига", "telegram"), ("Ирма", "user")]
    for text, source in rows:   # as they were before the guard
        reg.db.execute("INSERT INTO alias(person_id, text, norm, source) VALUES (?,?,?,?)", (peter, text, N.key(text), source))
    guessed = {"111": (set(), {N.key("Эван")})}
    before = aliases(reg, peter)
    dry = R.repair(reg, guessed=guessed)
    assert aliases(reg, peter) == before and not pending(reg)  # a dry run changes nothing
    assert dry == {"applied": False, "removed": 2, "removed_people": 1, "owner_name": 1, "asked": 2, "asked_people": 1}
    R.repair(reg, apply=True, guessed=guessed)
    assert aliases(reg, peter) == {"Пётр Новак", "Петруша", "Эвви", "Ян Новак", "Петя Рига", "Ирма"}
    assert sorted(t for _, t in pending(reg)) == ["Эвви", "Ян Новак"]
    assert R.repair(reg, apply=True, guessed=guessed)["removed"] == 0  # once
    for source in ("conversations", "telegram"):
        assert not reg.add_alias(peter, "Эван", source) and not reg.add_alias(peter, "Алекс", source)


def test_repair_leaves_names_the_owner_confirmed(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.db.execute("INSERT INTO alias(person_id, text, norm, source) VALUES (?,?,?,?)", (peter, "Эвви", N.key("Эвви"), "conversations"))
    qid = reg.ask_name(peter, "Эвви", "conversations")
    reg.answer_name(qid, "same")
    assert R.plan(reg, {}) == []


# ---------------------------------------------------------------- asking the owner
def test_the_digest_asks_name_questions_and_the_bot_answers_them(reg, monkeypatch, capsys):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_alias(peter, "Эван", "conversations")
    [q] = reg.name_questions(5)
    text = "\n".join(people_digest.compose_names(reg, [q]))
    assert f"n{q['id']}" in text and "«Эван»" in text and "Пётр Новак" in text
    monkeypatch.setattr(people, "Registry", lambda: reg)
    assert people.main(["answer", f"n{q['id']}", "different"]) == 0
    assert "different" in capsys.readouterr().out
    assert not pending(reg) and not reg.add_alias(peter, "Эван", "telegram")
    assert people.main(["ask-name", peter, "Эван", "facts in their chat filed under this name"]) == 0
    assert pending(reg) == [(peter, "Эван")]  # asked again on purpose, with the evidence
    [q] = reg.name_questions(5)
    assert people.main(["answer", f"n{q['id']}", "same"]) == 0
    assert "Эван" in aliases(reg, peter)


def test_a_name_question_waits_a_week_before_it_is_asked_again(reg):
    peter = reg.new_person("Пётр Новак", "google-contacts")
    reg.add_alias(peter, "Эван", "conversations")
    [q] = reg.name_questions(5)
    reg.db.execute("UPDATE alias_question SET asked_at=? WHERE id=?", (1000.0, q["id"]))
    assert reg.name_questions(5, now=1000.0 + 86400) == []
    assert len(reg.name_questions(5, now=1000.0 + 8 * 86400)) == 1
