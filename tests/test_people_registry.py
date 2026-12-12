# SPDX-License-Identifier: AGPL-3.0-only
"""People registry: name folding, identifier-based auto-merge, user decisions, candidates, seeding."""
import json

import pytest

import people_match as M
import people_names as N
import people_seed as S
from people_registry import Registry, norm_identifier


@pytest.fixture
def reg(tmp_path):
    return Registry(tmp_path / "people.db")


# ---------------------------------------------------------------- names
@pytest.mark.parametrize("a,b", [("Виталий", "Vitaliy"), ("Юлия Соколова", "Yuliya Sokolova"),
                                 ("Сергей Иванов", "Ivanov Sergey"), ("Tomaž Novak", "Tomaz Novak"),
                                 ("SERGEY IVANOV", "sergey ivanov"), ("Barry Nolanson", "Bary Nolanson")])
def test_same_name_in_any_script_case_or_order_has_one_key(a, b):
    assert N.key(a) == N.key(b)


def test_different_names_keep_different_keys():
    assert N.key("Ivan Petrov") != N.key("Ivan Popov")
    assert N.key("Anna") != N.key("Anton")
    assert N.key("Aleksandr Ivanov") != N.key("Aleksandra Ivanova")


def test_other_romanisations_are_not_guessed():
    # anyascii writes "Yuliya": "Yulia" resolves only once the registry knows it as an alias
    assert N.key("Yulia") != N.key("Юлия") and N.key("Alexander") != N.key("Александр")


def test_the_key_needs_no_language_table():
    import inspect
    src = inspect.getsource(N)
    assert "anyascii" in src and "_CYR_TO_LAT" not in src and "_FAMILIES" not in src and "_FOLDS" not in src


def test_tokens_drop_noise():
    assert N.tokens("Ivan P. (#2) 🎉") == ["Ivan"]


def test_phone_and_email_normalisation():
    assert norm_identifier("phone", "+7 (900) 555-01-23") == norm_identifier("phone", "89005550123") == "79005550123"
    assert norm_identifier("email", " Ivan@X.io ") == "ivan@x.io"


# ---------------------------------------------------------------- registry
def test_shared_identifier_merges_automatically(reg):
    a = reg.new_person("Ivan Petrov", "telegram")
    b = reg.new_person("Иван", "google-contacts")
    reg.add_identifier(a, "phone", "+7 900 555-01-23", "telegram")
    pid = reg.add_identifier(b, "phone", "89005550123", "google-contacts")
    assert reg.resolve(a) == reg.resolve(b) == pid
    assert reg.stats()["people"] == 1
    assert {"Ivan Petrov", "Иван"} <= set(reg.card(pid)["aliases"])


def test_not_same_blocks_the_identifier_merge(reg):
    a = reg.new_person("Ivan Petrov", "telegram")
    b = reg.new_person("Ivan Popov", "google-contacts")
    reg.add_identifier(a, "email", "shared@x.io", "telegram")
    reg.mark_not_same(a, b)
    reg.add_identifier(b, "email", "shared@x.io", "google-contacts")
    assert reg.resolve(a) != reg.resolve(b)
    assert reg.by_identifier("email", "shared@x.io") == a


def test_owner_survives_a_merge(reg):
    me = reg.new_person("Alex Example", "owner", owner=True)
    other = reg.new_person("Лёша Экзампл", "telegram")
    assert reg.merge(me, other) == me
    assert reg.resolve(other) == me
    assert reg.card(me)["owner"]


def test_merge_moves_identifiers_and_follows_chains(reg):
    a, b, c = (reg.new_person(n, "t") for n in ("A One", "B Two", "C Three"))
    reg.add_identifier(a, "tg", "1", "t")
    reg.merge(a, b)
    reg.merge(b, c)
    assert reg.resolve(a) == c
    assert reg.by_identifier("tg", "1") == c


def test_split_identifier_creates_a_person_that_stays_apart(reg):
    a = reg.new_person("Sasha", "t")
    reg.add_identifier(a, "email", "s@x.io", "t")
    new = reg.split_identifier("email", "s@x.io", "Sasha Kim")
    assert new != a and reg.by_identifier("email", "s@x.io") == new
    assert reg.is_not_same(a, new)


def test_emails_are_not_names(reg):
    a = reg.new_person("Ann Lee", "t")
    reg.add_alias(a, "ann@x.io", "google-contacts")
    assert reg.card(a)["aliases"] == ["Ann Lee"]


def test_find_by_name_in_another_script_and_by_identifier(reg):
    a = reg.new_person("Сергей Иванов", "t")
    reg.add_identifier(a, "email", "sergey@x.io", "t")
    assert [r["id"] for r in reg.find("Ivanov Sergey")] == [a]
    assert [r["id"] for r in reg.find("SERGEY@x.io")] == [a]


def test_reopening_keeps_data(tmp_path):
    r = Registry(tmp_path / "p.db")
    pid = r.new_person("Ann Lee", "t")
    assert Registry(tmp_path / "p.db").card(pid)["name"] == "Ann Lee"


# ---------------------------------------------------------------- candidates
def test_full_name_match_becomes_a_candidate_not_a_merge(reg):
    a = reg.new_person("Юлия Соколова", "telegram")
    b = reg.new_person("Sokolova Yuliya", "google-contacts")
    assert M.suggest(reg) == 1
    (q,) = M.next_questions(reg, 5)
    assert {q["a"], q["b"]} == {a, b} and q["rule"] == "full_name"
    assert reg.resolve(a) != reg.resolve(b)
    assert M.suggest(reg) == 0  # idempotent


def test_first_name_alone_is_not_a_candidate(reg):
    reg.new_person("Ivan", "t")
    reg.new_person("Ivan", "g")
    assert M.suggest(reg) == 0


def test_given_names_are_learned_from_people_who_go_by_both(reg):
    for surname in ("Orlov", "Belov"):                 # two people the registry knows by both names
        p = reg.new_person(f"Alexander {surname}", "t")
        reg.add_alias(p, "Sasha", "t")
    a = reg.new_person("Sasha Petrov", "t")
    b = reg.new_person("Alexander Petrov", "g")
    reg.new_person("Ivan Petrov", "g")
    M.suggest(reg)
    pairs = {frozenset((q["a"], q["b"])): q["rule"] for q in M.next_questions(reg, 10)}
    assert pairs == {frozenset((a, b)): "given_name"}


def test_one_person_going_by_two_names_teaches_nothing(reg):
    p = reg.new_person("Alexander Orlov", "t")
    reg.add_alias(p, "Sasha", "t")
    reg.new_person("Sasha Petrov", "t")
    reg.new_person("Alexander Petrov", "g")
    M.suggest(reg)
    assert M.next_questions(reg, 10) == []


def test_spelling_rule_asks_about_a_letter_or_two(reg):
    a = reg.new_person("Yulia Sokolova", "telegram")
    b = reg.new_person("Julia Sokolova", "google-contacts")
    reg.new_person("Julia Lisitsyn", "google-contacts")       # another word ending: a letter too, but asked as well
    reg.new_person("Maria Sokolova", "google-contacts")
    M.suggest(reg)
    pairs = {frozenset((q["a"], q["b"])): q["rule"] for q in M.next_questions(reg, 10)}
    assert pairs[frozenset((a, b))] == "spelling"
    assert all(q["rule"] != "spelling" or "Maria Sokolova" not in (reg.card(q["a"])["name"], reg.card(q["b"])["name"])
               for q in M.next_questions(reg, 10))


def test_decisions(reg):
    a, b = reg.new_person("Ira Polevaya", "t"), reg.new_person("Ира Полевая", "g")
    c, d = reg.new_person("Oleg Ivanov", "t"), reg.new_person("Олег Иванов", "g")
    M.suggest(reg)
    qs = {frozenset((q["a"], q["b"])): q for q in M.next_questions(reg, 5)}
    q1, q2 = qs[frozenset((a, b))], qs[frozenset((c, d))]
    assert M.decide(reg, q1["id"], "same") in (a, b) and reg.resolve(a) == reg.resolve(b)
    M.decide(reg, q2["id"], "different")
    assert reg.is_not_same(c, d) and M.next_questions(reg, 5) == []
    assert M.suggest(reg) == 0  # a "different" answer is never asked again


def test_queue_drops_pairs_merged_another_way(reg):
    a, b = reg.new_person("Ira Polevaya", "t"), reg.new_person("Ира Полевая", "g")
    M.suggest(reg)
    reg.add_identifier(a, "email", "ira@x.io", "t")
    reg.add_identifier(b, "email", "ira@x.io", "g")
    assert M.next_questions(reg, 5) == []


def test_accept_rule_merges_only_that_rule(reg):
    reg.new_person("Ira Polevaya", "t"); reg.new_person("Ира Полевая", "g")
    reg.new_person("Yulia Petrova", "t"); reg.new_person("Julia Petrova", "g")
    M.suggest(reg)
    assert M.accept_rule(reg, "full_name") == 1
    assert reg.stats()["people"] == 3 and reg.stats()["pending"] == 1


# ---------------------------------------------------------------- questions
def _triangle(reg):
    a = reg.new_person("Ilya Kolosov", "telegram")
    b = reg.new_person("Ilya Kolosov", "google-contacts")
    c = reg.new_person("Илья Колосов", "calendar")
    other = reg.new_person("Oleg Ivanov", "t"), reg.new_person("Олег Иванов", "g")
    M.suggest(reg)
    return a, b, c, other


def test_overlapping_pairs_are_one_question(reg):
    a, b, c, (d, e) = _triangle(reg)
    qs = M.groups(reg, 5)
    assert sorted(map(sorted, (g["members"] for g in qs))) == sorted([sorted([a, b, c]), sorted([d, e])])
    assert len(M.groups(reg, 1)) == 1


def test_asked_questions_wait_a_week(reg):
    _triangle(reg)
    assert len(M.ask(reg, 1, now=1000.0)) == 1
    assert len(M.groups(reg, 5, now=1000.0)) == 1          # only the unasked one
    assert len(M.groups(reg, 5, now=1000.0 + 8 * 86400)) == 2


def test_answer_same_merges_the_whole_group(reg):
    a, b, c, _ = _triangle(reg)
    q = next(g for g in M.ask(reg, 5) if a in g["members"])
    M.answer(reg, q["id"], "same")
    assert reg.resolve(a) == reg.resolve(b) == reg.resolve(c)
    assert all(a not in g["members"] for g in M.groups(reg, 5, now=9e12))


def test_answer_same_for_some_keeps_the_rest_apart(reg):
    a, b, c, _ = _triangle(reg)
    q = next(g for g in M.ask(reg, 5) if a in g["members"])
    m = q["members"]
    M.answer(reg, q["id"], "same", [0, 2])
    assert reg.resolve(m[0]) == reg.resolve(m[2]) != reg.resolve(m[1])
    assert reg.is_not_same(m[1], m[0])
    M.suggest(reg)
    assert all(m[1] not in g["members"] for g in M.groups(reg, 5, now=9e12))


def test_answer_different_and_skip(reg):
    a, b, c, (d, e) = _triangle(reg)
    qs = {frozenset(g["members"]): g for g in M.ask(reg, 5)}
    M.answer(reg, qs[frozenset((a, b, c))]["id"], "different")
    M.answer(reg, qs[frozenset((d, e))]["id"], "skip")
    assert reg.is_not_same(a, b) and reg.is_not_same(b, c) and reg.is_not_same(a, c)
    assert reg.resolve(d) != reg.resolve(e)
    assert M.suggest(reg) == 0 and M.groups(reg, 5, now=9e12) == []


def test_unknown_question_is_an_error(reg):
    with pytest.raises(KeyError):
        M.answer(reg, 99, "same")


def test_cli_answer_with_letters(reg, monkeypatch, capsys, tmp_path):
    import people
    a, b, c, _ = _triangle(reg)
    q = next(g for g in M.ask(reg, 5) if a in g["members"])
    monkeypatch.setattr(people, "Registry", lambda: reg)
    assert people.main(["answer", f"q{q['id']}", "same", "a", "c"]) == 0
    m = q["members"]
    assert reg.resolve(m[0]) == reg.resolve(m[2]) != reg.resolve(m[1])
    assert "one person now" in capsys.readouterr().out


# ---------------------------------------------------------------- seeding
def _write(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj, encoding="utf-8")


@pytest.fixture
def sources(tmp_path, monkeypatch):
    root, ms = tmp_path / "bot", tmp_path / "ms"
    _write(root / "graphiti-feeder" / "roster.json", {
        "111": {"canonical": "Ivan Petrov", "aliases": ["Ваня"]},
        "222": {"canonical": "Some Group", "is_group": True},
        "100000001": {"canonical": "Me"}})
    _write(root / "data" / "conv-names.json", {"111": {"real_name": "Иван Петров", "confidence": 0.9}})
    _write(root / "data" / "aliases-tier2.json", {"results": {
        "Alex E": {"partner_id": "100000001", "real_name": "Dmitrii Testenko", "confidence": 0.75},
        "Ivan P": {"partner_id": "111", "real_name": "Vanya Petrov", "confidence": 0.8}}})
    _write(root / "data" / "contacts.json", {"people": [
        {"id": "a/people/c1", "name": "Иван Петров", "emails": ["ivan@x.io"], "phones": ["79110000001"], "nicknames": []},
        {"id": "a/people/c2", "name": "Ира Полевая", "emails": [], "phones": [], "nicknames": ["Ирка"]},
        {"id": "a/people/c3", "name": "Ира Полевая", "emails": [], "phones": [], "nicknames": []},
        {"id": "a/people/c4", "name": "Л.А./M", "emails": [], "phones": [], "nicknames": []}]})
    _write(root / "whatsapp-importer" / "data" / "google-contacts.json",
           {"by_digits": {"79110000001": "Ваня Петров", "79110000002": "Pavel"}})
    _write(root / "data" / "calendar-events.jsonl", "\n".join(json.dumps(e) for e in [
        {"self_email": "me@x.io", "attendee_names": {"ivan@x.io": "Ivan P", "me@x.io": "Me"}},
        {"self_email": "me@x.io", "attendee_names": {"ann@x.io": "Ann Lee"}}]))
    _write(ms / "voices" / "bank.json", {"people": {"owner": {"name": "Me"}, "voice-0007": {"name": "Ann Lee"}}})
    monkeypatch.setattr(S, "ROOT", root)
    monkeypatch.setattr(S, "MEETING_SYNC", ms)


def test_seed_links_sources_by_identifier(reg, sources):
    S.seed(reg)
    ivan = reg.by_identifier("email", "ivan@x.io")
    # the calendar email reaches the same person as the Google contact; roster joins only via a decision
    assert reg.by_identifier("phone", "79110000001") == ivan
    assert reg.by_identifier("gcontact", "a/people/c1") == ivan
    owner = reg.by_identifier("tg", "100000001")
    assert reg.card(owner)["owner"] and reg.by_identifier("email", "me@x.io") == owner
    assert reg.by_identifier("tg", "222") is None
    assert reg.by_identifier("phone", "79110000002") is not None
    assert reg.by_identifier("voice", "voice-0007") is not None
    assert "Dmitrii Testenko" not in reg.card(owner)["aliases"]  # a chat guess about the owner
    # a guessed name with another first name is not added: the owner is asked about it
    tg = reg.by_identifier("tg", "111")
    assert "Vanya Petrov" not in reg.card(tg)["aliases"]
    assert [q["text"] for q in reg.name_questions(10)] == ["Vanya Petrov"]
    assert reg.by_identifier("gcontact", "a/people/c4") is None  # no name, no contact details
    assert "Me" not in reg.card(owner)["aliases"]  # the owner's own calendar entry is not a name for them
    assert "Ваня Петров" not in reg.card(ivan)["aliases"]  # numbers already known skip the older phone map
    assert reg.stats()["merged"] == 0  # nothing was created only to be merged away


def test_seed_is_idempotent(reg, sources):
    S.seed(reg)
    first = reg.stats()
    S.seed(reg)
    assert reg.stats() == first


def test_seed_keeps_same_named_contacts_apart_and_asks(reg, sources):
    S.seed(reg)
    assert reg.by_identifier("gcontact", "a/people/c2") != reg.by_identifier("gcontact", "a/people/c3")
    M.suggest(reg)
    rules = {(reg.card(q["a"])["name"], reg.card(q["b"])["name"]) for q in M.next_questions(reg, 20)}
    assert ("Ира Полевая", "Ира Полевая") in rules
    assert any({"Ivan Petrov", "Иван Петров"} == {x, y} for x, y in rules)


# ---------------------------------------------------------------- shared helpers (app, notes, voices)
def test_answer_members_without_a_question(reg):
    a, b, c, (d, e) = _triangle(reg)
    assert M.answer_members(reg, [a, b], "same") == reg.resolve(a) == reg.resolve(b)
    M.answer_members(reg, [d, e], "skip")
    assert reg.db.execute("SELECT state FROM candidate WHERE a IN (?,?) AND b IN (?,?)", (d, e, d, e)).fetchone()[0] == "skipped"
    with pytest.raises(ValueError):
        M.answer_members(reg, [a, c], "maybe")
    M.answer_members(reg, [d, a], "skip")  # no pair between them: nothing else is touched
    assert reg.db.execute("SELECT COUNT(*) FROM candidate WHERE state='pending'").fetchone()[0] >= 1


def test_remove_alias_keeps_display_name(reg):
    a = reg.new_person("Ann Lee", "t")
    reg.add_alias(a, "Annie", "t")
    reg.remove_alias(a, "Annie")
    reg.remove_alias(a, "Ann Lee")
    assert reg.card(a)["aliases"] == ["Ann Lee"]


def test_link_voice_to_the_one_person_with_that_full_name(reg):
    ann = reg.new_person("Ann Lee", "telegram")
    assert reg.link_voice("voice-0001", "Ann Lee") == ann
    assert reg.by_identifier("voice", "voice-0001") == ann


def test_link_voice_first_name_only_makes_a_new_person(reg):
    reg.new_person("Ian Smith", "telegram")
    tg_ian = reg.new_person("Ian", "telegram")  # a bare first name is too weak to claim a voice
    pid = reg.link_voice("voice-0002", "Ian")
    assert pid != tg_ian
    assert reg.card(pid)["name"] == "Ian" and reg.by_identifier("voice", "voice-0002") == pid


def test_link_voice_rename_and_move(reg):
    pid = reg.link_voice("voice-0003", "Ian")
    assert reg.link_voice("voice-0003", "Ian") == pid
    assert reg.link_voice("voice-0003", "Oleg") == pid and reg.card(pid)["name"] == "Oleg"  # voice-only: renamed
    bob = reg.new_person("Bob Ray", "telegram")
    assert reg.link_voice("voice-0003", "Bob Ray") == bob   # now someone else's voice
    assert reg.by_identifier("voice", "voice-0003") == bob and reg.resolve(pid) != bob


# ---------------------------------------------------------------- learned spellings
def test_stored_norms_follow_the_key_scheme(tmp_path):
    r = Registry(tmp_path / "p.db")
    pid = r.new_person("Юлия Соколова", "t")
    r.db.execute("UPDATE alias SET norm='iulia lisitsina'")              # a norm from an older scheme
    r.db.execute("UPDATE meta SET v='old' WHERE k='norm_scheme'")
    r2 = Registry(tmp_path / "p.db")
    assert r2.db.execute("SELECT norm FROM alias WHERE person_id=?", (pid,)).fetchone()[0] == N.key("Yuliya Sokolova")


def test_remember_spellings_keeps_links_and_never_steals_a_name(reg):
    a = reg.new_person("Алексей Смирнов", "t")
    b = reg.new_person("Ivan Petrov", "t")
    assert reg.remember_spellings([("Aleksei Smirnov", a), ("Ivan Petrov", a), ("Aleksei", a), ("Aleksei Smirnov", a)]) == 1
    assert [p["id"] for p in reg.find("Aleksei Smirnov")] == [a]
    assert reg.card(b)["aliases"] == ["Ivan Petrov"]
    src = reg.db.execute("SELECT source FROM alias WHERE text='Aleksei Smirnov'").fetchone()[0]
    assert src == "spelling"
    reg.add_alias(a, "Aleksei Smirnov", "user")                            # the owner names them so: a real alias
    assert reg.db.execute("SELECT source FROM alias WHERE text='Aleksei Smirnov'").fetchone()[0] == "user"


def test_spelling_candidates_and_learning(reg):
    a = reg.new_person("Artyom Barsukov", "t")
    reg.new_person("Ivan Popov", "t")
    cands = reg.spelling_candidates(["Артём Барсуков", "Ivan Popkov", "Artyom Barsukov", "Совсем Другой", "Барсуков"])
    assert {(c["name"], c["alias"]) for c in cands} == {("Артём Барсуков", "Artyom Barsukov"), ("Ivan Popkov", "Ivan Popov")}
    verdicts = [{**c, "same": c["alias"] == "Artyom Barsukov"} for c in cands]
    assert reg.learn_spellings(verdicts, judge="test") == 1
    assert [p["id"] for p in reg.find("Артём Барсуков")] == [a]
    assert reg.spelling_candidates(["Ivan Popkov"]) == []                 # judged once, never asked again


def test_no_verdict_learns_nothing_and_asks_again(reg):
    reg.new_person("Artyom Barsukov", "t")
    cands = reg.spelling_candidates(["Артём Барсуков"])
    assert reg.learn_spellings([{**c, "same": None} for c in cands]) == 0
    assert reg.spelling_candidates(["Артём Барсуков"]) == cands


def test_the_spelling_judge_fails_safe(monkeypatch):
    import people_spelling as PS

    def refuse(cfg, batch):
        raise OSError("HTTP 400 usage limit")
    monkeypatch.setattr(PS, "_ask", refuse)
    out = PS.judge([{"name": "Артём Барсуков", "alias": "Artyom Barsukov", "person_id": "p"}],
                   {"provider": "openai", "model": "m", "key": "k", "url": "http://x"}, log=open("/dev/null", "w"))
    assert out[0]["same"] is None
    out = PS.judge([{"name": "a b", "alias": "c d", "person_id": "p"}],
                   {"provider": "openai", "model": "", "key": "", "url": "http://x"}, log=open("/dev/null", "w"))
    assert out[0]["same"] is None


def test_the_spelling_step_creates_no_registry(tmp_path, monkeypatch):
    import io
    import people_spelling as PS
    db = tmp_path / "people.db"
    monkeypatch.setenv("PEOPLE_DB", str(db))
    monkeypatch.setattr("sys.stdin", io.StringIO("Artem Barsukov\n"))
    assert PS.main([]) == 0 and not db.exists()


# ---------------------------------------------------------------- not a person
def test_not_a_person_leaves_every_people_query_and_comes_back_unmarked(reg):
    bot = reg.new_person("Backup Sync", "telegram")
    reg.add_identifier(bot, "tg", "500", "telegram")
    twin = reg.new_person("Backup Sync", "google-contacts")
    reg.db.execute("INSERT INTO candidate(a, b, score, rule) VALUES (?,?,1,'full_name')", (bot, twin))
    assert reg.mark_not_person(bot, "bot") == bot
    assert [r["id"] for r in reg.find("Backup Sync")] == [twin]          # not one of his people any more
    assert not reg.is_person(bot) and reg.is_not_person(bot) and reg.is_person(twin)
    assert reg.card(bot)["not_person"] == "bot" and reg.card(twin)["not_person"] is None
    assert reg.by_identifier("tg", "500") == bot                         # its identifiers still find it
    assert reg.stats()["not_people"] == 1 and reg.stats()["pending"] == 0
    assert [(r["id"], r["what"]) for r in reg.not_people()] == [(bot, "bot")]
    assert [r["id"] for r in reg.find_not_person("Backup Sync")] == [bot] == [r["id"] for r in reg.find_not_person("500")]
    assert M.suggest(reg) == 0                                           # never asked "same person?" about it
    reg.unmark_not_person(bot)
    assert reg.is_person(bot) and reg.not_people() == [] and reg.card(bot)["not_person"] is None
    assert {r["id"] for r in reg.find("Backup Sync")} == {bot, twin}


def test_not_a_person_needs_a_known_kind_and_never_the_owner(reg):
    me = reg.new_person("Robin Rivera", "owner", owner=True)
    with pytest.raises(ValueError):
        reg.mark_not_person(me, "bot")
    with pytest.raises(ValueError):
        reg.mark_not_person(reg.new_person("X Y", "telegram"), "robot")
    with pytest.raises(KeyError):
        reg.mark_not_person("p_0000000000")


def test_a_marked_record_is_never_merged_into_a_person(reg):
    import people_registry as R
    bot = reg.new_person("Pink Noise", "telegram")
    reg.add_identifier(bot, "tg", "600", "telegram")
    reg.mark_not_person(bot, "channel")
    ann = reg.new_person("Ann Lee", "calendar")
    assert reg.add_identifier(ann, "tg", "600", "user") == ann          # a shared identifier does not merge them
    assert reg.by_identifier("tg", "600") == bot and reg.is_not_person(bot) and reg.is_person(ann)
    with pytest.raises(R.NotAPerson):
        reg.merge(ann, bot)
    with pytest.raises(R.NotAPerson):
        reg.merge(bot, ann)


def test_reseeding_never_brings_a_marked_record_back(reg, sources, tmp_path):
    S.seed(reg)
    pavel, ivan_tg = reg.by_identifier("phone", "79110000002"), reg.by_identifier("tg", "111")
    reg.mark_not_person(pavel, "junk")
    reg.mark_not_person(ivan_tg, "bot")
    before = reg.stats()
    phones = tmp_path / "bot" / "whatsapp-importer" / "data" / "google-contacts.json"
    _write(phones, {"by_digits": {"79110000001": "Ваня Петров", "79110000002": "Pavel", "79110000003": "Pavel"}})
    S.seed(reg)
    assert reg.by_identifier("phone", "79110000003") == pavel            # a new number of the same contact: still marked
    assert reg.is_not_person(pavel) and reg.is_not_person(ivan_tg)
    assert reg.stats()["people"] == before["people"] and reg.find("Pavel") == []
    assert ivan_tg not in {r["id"] for r in reg.find("Ivan Petrov")}     # the Google contact of that name stays a person
    other = reg.new_person("Pavel", "google-contacts")                   # a namesake: still no new "Pavel" from the map
    _write(phones, {"by_digits": {"79110000002": "Pavel", "79110000004": "Pavel"}})
    S.seed(reg)
    assert reg.by_identifier("phone", "79110000004") == pavel and [r["id"] for r in reg.find("Pavel")] == [other]


def test_cli_not_person_lists_and_undoes(reg, monkeypatch, capsys):
    import people
    monkeypatch.setattr(people, "Registry", lambda: reg)
    bot = reg.new_person("BotFather", "telegram")
    assert people.main(["not-person", "BotFather", "bot"]) == 0
    assert reg.is_not_person(bot) and "not a person (bot)" in capsys.readouterr().out
    assert people.main(["not-person", "BotFather", "channel"]) == 0    # already marked: what it is changes
    assert reg.card(bot)["not_person"] == "channel"
    assert people.main(["not-people"]) == 0 and f"BotFather (channel) = {bot}" in capsys.readouterr().out
    assert people.main(["person", "BotFather"]) == 0 and reg.is_person(bot)
    with pytest.raises(SystemExit):
        people.main(["person", "BotFather"])                             # nothing marked by that name now
