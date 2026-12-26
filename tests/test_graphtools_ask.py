# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/ask.py — the one-call life-question evidence pack.

Runs on a temp vault + a temp people registry (real people_registry / people_link code); the graph
engine is a small fake, so no graph database is needed.
"""
from __future__ import annotations

import json
import threading
from datetime import date, timedelta

import pytest

import ask
import lexicon
import people_link as PL
from people_registry import Registry

BOT_CHAT = "Telegram/Мой_Ассистент/"


@pytest.fixture(autouse=True)
def _bot_chat(monkeypatch):
    """The assistant's own chat folder is an instance value (GRAPH_TOOLS_ASK_SKIP_DIRS)."""
    monkeypatch.setattr(ask, "SKIP_DIRS", (BOT_CHAT,))


# ── pure helpers ─────────────────────────────────────────────────────────────────────────────────
# What the owner's own vault statistics would say is filler (lexicon.CorpusStats does this from the
# notes; tests/test_graphtools_lexicon.py checks it does). A fixture of the test questions' words.
FILLER = set("""what who where when how did do is are the a an to with we i my me of about say
кто что где когда как такой такая мне меня у мы с о об сколько ли знаю""".split())


class StubCorpus:
    def common(self, word):
        return word.casefold() in FILLER

    def stem(self, word):
        return word


LEX = ask.Lexicon(corpus=StubCorpus(), months=lexicon.Months(["en", "ru"]))


def test_name_spans_capitalised_runs_not_filler_not_months():
    assert ask.name_spans("Who is Ada Sample?", LEX) == ["Ada Sample"]
    assert ask.name_spans("Как мы решили чинить лодку с Кириллом Ветровым?", LEX) == ["Кириллом Ветровым"]
    # punctuation splits a run; filler and month names never start one
    assert ask.name_spans("What did Ian, Marc say?", LEX) == ["Ian", "Marc"]
    assert ask.name_spans("When did Ian call in September?", LEX) == ["Ian"]


def test_span_forms_cartesian_of_each_words_forms():
    forms = ask.span_forms("Ваней Карповым", lambda t: {"Ваней": ["Ваней", "Ваня"], "Карповым": ["Карповым", "Карпов"]}[t])
    assert "Ваня Карпов" in forms and forms[0] == "Ваней Карповым"


def test_parse_dates_iso_dmy_mdy_in_the_owners_languages():
    today = date(2026, 10, 12)
    days, years = ask.parse_dates("Where did I stay on 26 September 2026?", today, LEX)
    assert days == [date(2026, 9, 26)] and years == [2026]
    assert ask.parse_dates("О чём мы говорили 11 сентября?", today, LEX)[0] == [date(2026, 9, 11)]
    assert ask.parse_dates("on September 20th", today, LEX)[0] == [date(2026, 9, 20)]
    assert ask.parse_dates("on Sept 20", today, LEX)[0] == [date(2026, 9, 20)]
    # a day later than today without a year is last year's
    assert ask.parse_dates("on 3 December", today, LEX)[0] == [date(2025, 12, 3)]
    assert ask.parse_dates("2025-04-21", today, LEX)[0] == [date(2025, 4, 21)]
    # no locale data, no month words: only the digits
    assert ask.parse_dates("11 сентября", today)[0] == []


def test_topic_terms_drop_filler_keep_content():
    t = ask.topic_terms("When did I fly to Santa Cruz?", lex=LEX)
    assert "Cruz" in t and "when" not in [x.lower() for x in t]
    assert "одиночество" in ask.topic_terms("What about loneliness?", extra=["одиночество"], lex=LEX)


def test_is_name_prefix_rejects_places_inside_contact_names():
    assert ask.is_name_prefix("Carl Madeup", "Carl Madeup SF")
    assert ask.is_name_prefix("Примеров", "Примеров Олег Ильич")
    assert not ask.is_name_prefix("Santa Cruz", "Bella Santa Cruz Realtor")


def test_word_hits_needs_a_word_start():
    assert ask.word_hits("Донатом посчитали", ["донат"]) == {"донат"}
    assert ask.word_hits("Adriana wrote", ["Ian"]) == set()


# ── vault fixture ────────────────────────────────────────────────────────────────────────────────
MEETING = """---
date: 2026-10-08
time: "13:01"
place: "Corner Coffee, Santa Cruz"
event: "Ian x Example"
invited: ["ianexample", "Marc"]
speaker_1: "Alex"
speaker_2: "Ian"
---

# Lantern Foundation plans with Quartz

## Summary

Alex met a Quartz compiler engineer about Lantern Foundation priorities.

## Decisions

- Quartz will share its tooling roadmap.

## Action items

- [ ] Connect with Mark on Slack (Alex)

## Transcript
long text here mentioning tooling
"""

GRANDPA = """---
date: 2025-03-08
time: "19:15"
speaker_2: ""
---

# Настольные игры

## Summary

Дед учит всех новой игре.
"""


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "Real Meetings" / "2026-10-08").mkdir(parents=True)
    (v / "Real Meetings" / "2026-10-08" / "13-01 Lantern Foundation plans — Ian.md").write_text(MEETING)
    (v / "Real Meetings" / "2025-03-08").mkdir(parents=True)
    (v / "Real Meetings" / "2025-03-08" / "19-15 Настольные игры — Дед M.md").write_text(GRANDPA)
    (v / "Real Meetings" / "2025-03-08" / "20-30 Шахматы — Дед M.md").write_text(GRANDPA)
    (v / "Calendar" / "2026").mkdir(parents=True)
    (v / "Calendar" / "2026" / "2026-10-03.md").write_text(
        "# 2026-10-03 — Calendar\n\n## all day · Stay at Lighthouse Pier Room\n\n"
        "## 06:40–18:00 · Flight to Santa Cruz (ZZ 82)\n- location: Hilltop Airport\n")
    (v / "Calendar" / "2026" / "2026-09-21.md").write_text(
        "# 2026-09-21\n\n## all day · Stay at Hotel Example\n\n## 22:10–23:55 · Flight Riverton -> Hilltop\n")
    g = v / "Gmail" / "lumen" / "Robin Quill"
    g.mkdir(parents=True)
    (g / "Robin Quill (2026).md").write_text(
        "---\ntags: [gmail]\naccount: alex@lumen.example\nemail: rquill@cinefolio.example\n---\n\n# Robin Quill\n\n"
        "> Gmail · lumen · 2 conversations\n\n## Signed agreement\n_2026-06-15 · 3 msgs_\n\n"
        "**2026-06-01 11:17 · Robin Quill**  \nWe're good to go, signed agreement attached.\n\n"
        "## Deck\n_2026-03-20 · 1 msgs_\n\n**2026-03-20 17:22 · Alex Example**  \nhttps://docsend\n")
    t = v / "Gmail" / "lumen" / "Threads" / "2026"
    t.mkdir(parents=True)
    (t / "Intro.md").write_text(
        "---\ntags: [gmail, group]\nthread_id: abc\nparticipants: \"Marc Demo +1\"\n"
        "participant_emails: [marc@x.com, rquill@cinefolio.example]\n---\n\n# Intro Robin\n\n"
        "**2026-10-06 17:48 · Marc Demo**  \nhi\n\n**2026-10-07 09:00 · Robin Quill**  \nthanks\n")
    c = v / "Telegram" / "Донат"
    c.mkdir(parents=True)
    (c / "Донат-Restored (2015).md").write_text(
        "---\nchat_id: 42\n---\n\n**2015-09-02 10:00 · Донат**  \nпривет\n")
    (c / "Донат.md").write_text(
        "---\nchat_id: 42\n---\n\n**2026-06-19 11:20 · Донат**  \nЭто всё на сарай периметром 12 метров если что\n\n"
        "**2026-10-11 09:00 · Alex Example**  \nок\n")
    a = v / "Telegram" / "Мой_Ассистент"
    a.mkdir(parents=True)
    (a / "Мой_Ассистент.md").write_text("**2026-06-30 08:10 · Alex Example**  \nпериметр сарая Донат?\n")
    (v / "Дневник").mkdir()
    (v / "Дневник" / "19.02.03 22-15.md").write_text("Дочитал роман про одиночество смотрителя маяка.\n")
    (v / "People").mkdir()
    (v / "People" / "Донат.md").write_text(
        "---\nperson_id: PID_DONAT\nlast_contact: 2026-10-11\n---\n<!-- people:start -->\n"
        "- **Telegram:** [[Telegram/Донат/Донат|Telegram chat]] · 2 messages · last 2026-10-11\n"
        "- **Recorded meetings:** 9\n  - 2020 meeting line\n- **Sources:** Telegram\n<!-- people:end -->\n"
        "Сосед, держит пасеку.\n")
    return v


def test_parse_meeting_sections_and_names(vault):
    m = ask.parse_meeting("Real Meetings/2026-10-08/13-01 Lantern Foundation plans — Ian.md",
                          MEETING)
    assert m.date == "2026-10-08" and m.title == "Lantern Foundation plans with Quartz"
    assert "Ian" in m.names and "Marc" in m.names and "Alex" not in m.names
    assert m.decisions == ["- Quartz will share its tooling roadmap."]
    assert m.actions and "Slack" in m.actions[0]
    assert "Transcript" not in m.summary


def test_meetings_with_by_participant_subset(vault):
    items = ask.MeetingIndex(vault).load()
    assert [m.date for m in ask.meetings_with(items, ["Дед"])] == ["2025-03-08", "2025-03-08"]
    assert len(ask.meetings_with(items, ["Ian"])) == 1
    assert ask.meetings_with(items, ["Ivan"]) == []
    assert ask.meetings_with(items, ["Ian Smith"]) == []      # every word must match, not any


def test_meetings_on_topic_needs_two_words_for_long_questions(vault):
    items = ask.MeetingIndex(vault).load()
    assert ask.meetings_on_topic(items, ["Quartz", "Foundation", "random"])[0].date == "2026-10-08"
    assert ask.meetings_on_topic(items, ["Quartz", "zzzz", "yyyy"]) == []


class FakeEmbedder:
    """Vectors by the first word of a text: one trip's entries (Flight…, Stay…) point one way, the
    question about it too, everything else another way. A stand-in for the embedder's meaning."""
    def embed(self, texts, kind="document", timeout=0):
        def v(t):
            w = t.split()[0].lower() if t.split() else ""
            return lexicon.unit_vector([1.0, 0.1, 0.0] if w in ("flight", "stay", "when") else [0.0, 0.1, 1.0])
        return [v(t) for t in texts]


def calendar_index(vault):
    ix = lexicon.CalendarIndex(vault, FakeEmbedder(), cache_file=str(vault / "cal-cache.json"))
    ix._scan()
    ix.vectors = {t: FakeEmbedder().embed([t])[0] for t in ix.entries}
    return ix


def test_calendar_day_and_title_search(vault):
    out = ask.calendar_hits(vault, [], [date(2026, 9, 21)], [])
    assert any("Hotel Example" in x for x in out)
    out = ask.calendar_hits(vault, ["Flight", "Cruz"], [], [2026])
    assert out[0] == "- 2026-10-03 · 06:40–18:00 · Flight to Santa Cruz (ZZ 82)"
    (vault / "Calendar" / "2026" / "2026-10-10.md").write_text("## 10:00–20:00 · Flight to Riverton (ZZ 83)\n## 09:00 · Lunch\n")
    ix = calendar_index(vault)
    out = ask.calendar_hits(vault, ["Cruz"], [], [], cal_index=ix)
    assert "  - 2026-10-10 · 10:00–20:00 · Flight to Riverton (ZZ 83)" in out      # the return leg
    assert "  - 2026-10-03 · all day · Stay at Lighthouse Pier Room" in out
    assert not any("Lunch" in x for x in out) and not any("2026-09-21" in x for x in out)
    # no calendar embeddings yet: the title search still works, the trip is not guessed
    out = ask.calendar_hits(vault, ["Cruz"], [], [])
    assert out == ["- 2026-10-03 · 06:40–18:00 · Flight to Santa Cruz (ZZ 82)"]


def test_calendar_finds_a_title_by_meaning(vault):
    ix = calendar_index(vault)
    q = FakeEmbedder().embed(["When did I travel there"], "query")[0]
    out = ask.calendar_hits(vault, [], [], [2026], cal_index=ix, qvec=q)
    assert "- 2026-10-03 · 06:40–18:00 · Flight to Santa Cruz (ZZ 82)" in out
    assert not any("Lunch" in x for x in out)


def test_gmail_correspondent_and_thread(vault):
    out = ask.gmail_hits(vault, ["rquill@cinefolio.example"], ["Robin Quill"])
    assert any("correspondent rquill@cinefolio.example · 2 conversations" in x and "Signed agreement" in x for x in out)
    assert any("thread «Intro Robin» · 2 msgs · 2026-10-06 → 2026-10-07" in x for x in out)


def test_chat_first_last_and_lines(vault):
    assert ask.chat_first_last(vault, "Telegram/Донат") == ("2015-09-02", "2026-10-11")
    lines = ask.chat_lines(vault, "Telegram/Донат", ["периметр"])
    assert lines == ["    2026-06-19 · Донат: Это всё на сарай периметром 12 метров если что"]


def test_diary_hits_dated(vault):
    out = ask.diary_hits(vault, ["одиночеств"])
    assert out[0].startswith("▸ 2019-02-03")


def test_people_note_card_skips_meetings_keeps_user_text(vault):
    rel, card = ask.people_note(vault, "PID_DONAT")
    assert rel == "People/Донат.md"
    assert "last contact (any channel): 2026-10-11" in card
    assert not any("2020 meeting line" in c for c in card)
    assert any("держит пасеку" in c for c in card)


# ── end to end with a real registry ──────────────────────────────────────────────────────────────
class FakeEngine:
    def __init__(self, pl):
        self.pl = pl
        self.about_calls = []

    def _people(self):
        return self.pl

    def about(self, pid, limit=10):
        self.about_calls.append(pid)
        return f"# About {pid}\n_(registry person {pid})_\n- graph fact about {pid}"

    def _fact_rows(self, terms, limit, past=False):
        return [{"fact": "Alex read about loneliness", "g": "tg_1", "valid": "2019-02-10T00:00:00Z"}]

    def label_ns(self, g):
        return f"ns {g}"


@pytest.fixture
def asker(vault, tmp_path):
    reg = Registry(tmp_path / "people.db")
    me = reg.new_person("Alex Example", "owner", owner=True)
    donat = reg.new_person("Донат", "telegram")
    reg.add_identifier(donat, "tg", "189", "telegram")
    other = reg.new_person("Олег автосервис", "contacts")
    reg.add_alias(other, "Донат", "contacts")
    reg.add_identifier(other, "tg", "777", "telegram")
    robin = reg.new_person("Robin Quill", "contacts")
    reg.add_identifier(robin, "email", "rquill@cinefolio.example", "gmail")
    reg.add_identifier(robin, "phone", "447700900123", "contacts")
    gosha = reg.new_person("Георгий Выдумкин ВУЗ", "contacts")
    reg.add_alias(gosha, "Гоша", "contacts")
    reg.add_identifier(gosha, "tg", "166", "telegram")
    reg.db.commit()
    (vault / "People" / "Донат.md").write_text(
        (vault / "People" / "Донат.md").read_text().replace("PID_DONAT", donat))
    pl = PL.PeopleLink(str(tmp_path / "people.db"))
    eng = FakeEngine(pl)
    a = ask.Asker(str(vault), engine=eng, today=date(2026, 10, 12), lexicon=LEX)
    a.ids = dict(me=me, donat=donat, other=other, robin=robin, gosha=gosha)
    return a


def test_ask_person_in_oblique_case_gets_card_chat_and_topic_lines(asker):
    out = asker.ask("Сколько мы считали периметр сарая с Донатом?")
    assert f"### Донат ({asker.ids['donat']})" in out          # the one whose own name is Донат, with a chat
    assert "Олег автосервис" in out                            # the other record is mentioned, not used
    assert "first message 2015-09-02, last message 2026-10-11" in out
    assert "периметром 12 метров" in out
    assert "[Telegram/Мой_Ассистент" not in out             # the bot's own chat is never evidence


def test_the_facts_nearest_a_question_are_shown_with_a_person_named_too(asker, monkeypatch):
    """The fact asked for is often filed under someone else, and the long sections can fill the pack: it comes before
    them, and one already in the person's own section is not said twice."""
    monkeypatch.setattr(asker, "person_facts", lambda p, vector, past=False: ["    - [undated] They met at school"])
    monkeypatch.setattr(asker, "facts_near", lambda vector, years=(), past=False, guesses=(), own=False: [
        "- undated [ns x] They met at school", "- 2024-05-01 [ns x] The shed is twelve metres round"])
    out = asker.ask("Сколько мы считали периметр сарая с Донатом?")
    assert out.count("They met at school") == 1
    assert out.index("The shed is twelve metres round") < out.index("## People")


def test_a_question_with_no_guesses_gets_one_said_of_the_owner_by_name(asker, monkeypatch):
    """The assistant may leave the guesses out: the search then makes one itself, and says that better ones help."""
    sent = []

    class Emb:
        def embed(self, texts, kind="document", timeout=8.0):
            sent.append((kind, list(texts)))
            return [[0.1]] * len(texts)
    monkeypatch.setattr(asker.lex, "embedder", Emb())
    got = []
    monkeypatch.setattr(asker, "facts_near", lambda v, years=(), past=False, guesses=(), own=False: got.append((len(guesses), own)) or [])
    out = asker.ask("Where is the shed?")
    assert ("document", ["Alex Example: Where is the shed?"]) in sent and got == [(1, True)] and "No `guesses` came" in out
    out = asker.ask("Where is the shed?", guesses=["The shed is by the river.", " ", 5])
    assert ("document", ["The shed is by the river."]) in sent and got[-1] == (1, False) and "No `guesses` came" not in out


def test_a_persons_facts_are_not_cut_off_by_many_meetings(asker, vault, monkeypatch):
    """One person's section has a length limit: someone met every week lost every fact about them to the meetings."""
    many = ask.MeetingIndex(vault).load() * 10
    monkeypatch.setattr(ask, "meetings_with", lambda *a, **k: many)
    monkeypatch.setattr(ask, "format_meeting", lambda m, full=False: ["- a long meeting line " + "x" * 300])
    monkeypatch.setattr(asker, "person_facts", lambda p, vector, past=False: ["    - [undated] They met at school"])
    out = asker.ask("Сколько мы считали периметр сарая с Донатом?")
    assert "a long meeting line" in out and "They met at school" in out


def test_ask_identity_email_phone_and_mail(asker):
    out = asker.ask("What's Robin's email?")                    # possessive: «Robin's» is Robin
    assert f"### Robin Quill ({asker.ids['robin']})" in out
    out = asker.ask("What did Robin Quill sign?")
    assert "rquill@cinefolio.example" in out and "+447700900123" in out
    assert "Signed agreement" in out
    assert asker.engine.about_calls == [asker.ids["robin"]] * 2
    out = asker.ask("What did I send to rquill@cinefolio.example?")      # an email in the question is an identity
    assert f"### Robin Quill ({asker.ids['robin']})" in out
    assert "We're good to go, signed agreement attached." in out   # … and the mail bodies are shown


def test_ask_unknown_capitalised_word_is_a_topic(asker):
    out = asker.ask("When did I fly to Cruz?")            # no such person: search it as a topic
    assert "Flight to Santa Cruz (ZZ 82)" in out


def test_name_variants_come_from_the_registrys_aliases(asker):
    assert "Донат" in asker.name_variants("Донатом")
    assert "Гоша" in asker.name_variants("Гоши")
    assert "Robin" in asker.name_variants("Робином")           # across scripts, in the registry's fold
    assert asker.name_variants("Зинаидой") == ["Зинаидой"]    # nobody is called so: the word itself


def test_ask_person_in_a_lowercase_word(vault, tmp_path):
    reg = Registry(tmp_path / "p5.db")
    reg.new_person("Alex Example", "owner", owner=True)
    ded = reg.new_person("Дед", "telegram")                    # a contact saved under a kinship word
    reg.add_identifier(ded, "tg", "901", "telegram")
    reg.db.commit()
    out = ask.Asker(str(vault), people=PL.PeopleLink(str(tmp_path / "p5.db")), lexicon=LEX).ask(
        "Сколько у меня записей разговоров с дедом?")
    assert f"### Дед ({ded})" in out
    assert "Recorded meetings with them: 2" in out             # the recordings name him «Дед M»


def test_ask_token_union_nickname_alias_plus_surname(vault, tmp_path):
    reg = Registry(tmp_path / "p3.db")
    reg.new_person("Alex Example", "owner", owner=True)
    k = reg.new_person("Kirill Vetrov", "telegram")
    reg.add_alias(k, "Кирыч", "contacts")
    reg.add_identifier(k, "tg", "407", "telegram")
    reg.db.commit()
    out = ask.Asker(str(vault), people=PL.PeopleLink(str(tmp_path / "p3.db")), lexicon=LEX).ask("Кто такой Кирыч Ветров?")
    assert f"### Kirill Vetrov ({k})" in out


def test_ask_token_union_resolves_nickname_plus_surname(asker):
    out = asker.ask("Кто мне Гоша Выдумкин?")
    assert f"Георгий Выдумкин ВУЗ ({asker.ids['gosha']})" in out


def test_ask_unresolved_name_still_finds_meetings_and_counts(asker):
    out = asker.ask("What did we decide with Ian?")
    assert "Recordings with a participant named Ian: 1" in out
    assert "Decision: Quartz will share its tooling roadmap." in out
    out = asker.ask("Сколько у меня записей разговоров с дедом?")
    assert "named Дед: 2" in out


def test_ask_calendar_by_date_and_diary(asker):
    out = asker.ask("Where did I stay on 21 September 2026?")
    assert "Hotel Example" in out
    out = asker.ask("What do my notes say about loneliness?", terms=["одиночество"])
    assert "## Diary & own notes" in out and "2019-02-03" in out
    assert "Alex read about loneliness" in out


def test_ask_fails_open_when_stores_break(vault):
    class Broken:
        def _people(self):
            raise RuntimeError("registry down")

        def _fact_rows(self, *a):
            raise RuntimeError("neo4j down")
    out = ask.Asker(str(vault), engine=Broken(), today=date(2026, 10, 12)).ask("When did I fly to Santa Cruz?")
    assert "Flight to Santa Cruz (ZZ 82)" in out


def test_ask_pack_is_capped(asker, monkeypatch):
    monkeypatch.setattr(ask, "MAX_PACK", 600 + len(ask.BEFORE_ANSWERING))
    out = asker.ask("What did we decide with Ian about Quartz tooling?")
    assert len(out) < 900 + len(ask.BEFORE_ANSWERING)


def test_ask_empty_question():
    assert ask.Asker("/nonexistent").ask("  ") == "ask: pass the user's question."


def test_domain_emails_and_first_bodies(vault):
    g = vault / "Gmail" / "personal" / "Joerg"
    g.mkdir(parents=True)
    (g / "b.md").write_text("---\naccount: x\nemail: joerg.muster@musterhof.example\n---\n\n# B\n\n"
                            "> Gmail · personal · 1 conversations\n\n## Order\n_2025-10-31 · 1 msgs_\n\n"
                            "**2025-10-31 10:00 · Jörg Muster**  \nErika-Mustermann-Weg 10, 99998 Musterhöhe\n")
    assert ask.domain_emails(vault, "MUSTERHOF") == ["joerg.muster@musterhof.example"]
    assert ask.domain_emails(vault, "cinefolio") == ["rquill@cinefolio.example"]
    assert ask.domain_emails(vault, "zz") == []
    body = ask.first_bodies((g / "b.md").read_text())
    assert body == ["2025-10-31 10:00 · Jörg Muster: Erika-Mustermann-Weg 10, 99998 Musterhöhe"]


def test_ask_org_name_finds_its_correspondent_with_bodies(asker, vault):
    g = vault / "Gmail" / "personal" / "Joerg"
    g.mkdir(parents=True)
    (g / "b.md").write_text("---\naccount: x\nemail: joerg.muster@musterhof.example\n---\n\n# B\n\n"
                            "> Gmail · personal · 1 conversations\n\n## Order\n_2025-10-31 · 1 msgs_\n\n"
                            "**2025-10-31 10:00 · Jörg Muster**  \nErika-Mustermann-Weg 10, 99998 Musterhöhe\n")
    out = asker.ask("Who is my contact at MUSTERHOF?")
    assert "## Email correspondents at «MUSTERHOF»" in out and "Erika-Mustermann-Weg 10" in out


def test_ask_prefers_a_case_form_that_has_a_chat(vault, tmp_path):
    reg = Registry(tmp_path / "p4.db")
    reg.new_person("Alex Example", "owner", owner=True)
    mail = reg.new_person("Anna Vydumko", "gmail")
    reg.add_identifier(mail, "email", "a@mail.ru", "gmail")
    chat = reg.new_person("Выдумко Аня", "telegram")
    reg.add_alias(chat, "Аня Выдумко", "telegram")
    reg.add_identifier(chat, "tg", "238", "telegram")
    reg.db.commit()
    out = ask.Asker(str(vault), people=PL.PeopleLink(str(tmp_path / "p4.db")), lexicon=LEX).ask("Что я знаю об Ане Выдумко?")
    assert f"### Выдумко Аня ({chat})" in out and f"Anna Vydumko ({mail})" in out


def test_ask_prefers_the_chat_person_over_a_bare_contact(vault, tmp_path):
    reg = Registry(tmp_path / "p2.db")
    reg.new_person("Alex Example", "owner", owner=True)
    bare = reg.new_person("Adele", "contacts")
    real = reg.new_person("Adele Freiin Von Der Musterau", "telegram")
    reg.add_identifier(real, "tg", "555", "telegram")
    reg.db.commit()
    pl = PL.PeopleLink(str(tmp_path / "p2.db"))
    out = ask.Asker(str(vault), people=pl, today=date(2026, 10, 12), lexicon=LEX).ask("Кто такая Adele?")
    assert f"### Adele Freiin Von Der Musterau ({real})" in out
    assert f"Adele ({bare})" in out                           # the passed-over record is named


def test_ask_person_topic_facts_come_from_trajectory_filtered_by_year(asker):
    calls = []

    def trajectory(pid, kind=None):
        calls.append(kind)
        return ("# Fact trajectory\n- [2023-08-19] [chat] lives in Finland (superseded)\n"
                "- [2024-02-04] [chat] lives on Gotland ← current")
    asker.engine.trajectory = trajectory
    out = asker.ask("Where did Robin Quill live in 2024?")
    assert "lives on Gotland" in out and "Finland" not in out
    assert "live" in calls


def test_ask_company_domain_hub_is_not_an_org_lookup(asker, vault):
    for i in range(7):
        g = vault / "Gmail" / "kestrel" / f"p{i}"
        g.mkdir(parents=True)
        (g / "a.md").write_text(f"---\nemail: p{i}@kestrel.example\n---\n> Gmail · kestrel · 1 conversations\n")
    out = asker.ask("What did we decide about Kestrel?")
    assert "Email correspondents at" not in out


def test_a_given_name_in_another_form_is_learned_from_the_registry(vault, tmp_path):
    """No table of diminutives: the registry's people go by «Ваня» and «Иван» with one surname, so
    «Ваня Карпов» is the «Иван Карпов» the registry knows. Only a first word counts: «X ИТМО» and
    «X Соколов» say nothing about ИТМО and Соколов."""
    reg = Registry(tmp_path / "p6.db")
    reg.new_person("Alex Example", "owner", owner=True)
    for surname in ("Громов", "Лесков"):
        p = reg.new_person(f"Иван {surname}", "contacts")
        reg.add_alias(p, f"Ваня {surname}", "telegram")
    target = reg.new_person("Иван Карпов", "contacts")
    reg.add_identifier(target, "tg", "321", "telegram")
    label = reg.new_person("Гриша Соколов", "contacts")
    reg.add_alias(label, "Гриша ИТМО", "telegram")          # a label after the name, not a surname
    reg.db.commit()
    a = ask.Asker(str(vault), people=PL.PeopleLink(str(tmp_path / "p6.db")), lexicon=LEX)
    assert "Иван" in a.given_names_like("Ваня")
    assert a.given_names_like("Соколов") == [] and a.given_names_like("ИТМО") == []
    out = a.ask("Что я знаю о Ване Карпове?")
    assert f"### Иван Карпов ({target})" in out


def test_ask_fails_open_when_an_index_breaks_mid_question(asker):
    """An index filling in the background must never take the answer down (2026-11-25: the calendar
    index grew while a question read it, and ask() raised)."""
    class Broken:
        entries, vectors, _building = {}, {}, True

        def refresh(self):
            pass

        def similar(self, *a, **k):
            raise RuntimeError("dictionary changed size during iteration")

        def update(self, *a, **k):
            pass

    class Emb:
        def embed(self, texts, kind="document", timeout=0):
            return [lexicon.unit_vector([1.0, 0.0]) for _ in texts]
    asker.lex = ask.Lexicon(corpus=StubCorpus(), months=lexicon.Months(["en", "ru"]), embedder=Emb(),
                            calendar=Broken(), meetings=Broken())
    out = asker.ask("When did I fly to Santa Cruz?")
    assert "Flight to Santa Cruz (ZZ 82)" in out


def test_one_question_has_one_embedding_budget(asker, monkeypatch):
    calls = []

    class Slow:
        def embed(self, texts, kind="document", timeout=0):
            calls.append(timeout)
            return None
    asker.lex = ask.Lexicon(corpus=StubCorpus(), months=lexicon.Months(["en", "ru"]), embedder=Slow())
    asker._deadline = ask.time.monotonic() - 1            # spent
    assert asker.near_forms("Кто-то Никто") == [] and calls == []


def test_what_matters_and_is_due_comes_first(tmp_path):
    import cards
    in_days = lambda n: (date.today() + timedelta(days=n)).isoformat()  # noqa: E731
    made = [("Trifle", 1, ""), ("Old boots", 3, ""), ("Papers", 4, in_days(9)), ("Permit", 5, in_days(40)), ("Passed", 4, in_days(-1)),
            ("Visit", 5, in_days(2)), ("Small thing", 2, in_days(1))]
    (tmp_path / "things.json").write_text(json.dumps({"subject": "things", "cards": [
        {"name": n, "status": "now", "is": "", "matters": m, "next": day} for n, m, day in made]}), "utf-8")
    known = cards.Cards(tmp_path)
    assert [c["name"] for c in known.view()["subjects"][0]["cards"]] == [
        "Visit", "Papers", "Permit", "Passed", "Small thing", "Old boots", "Trifle"]
    assert known.coming() == [f"- Coming up in his life, for when it bears on the question: {in_days(2)} Visit; {in_days(9)} Papers"]

    class Emb:
        def embed(self, texts, kind="document", timeout=8.0):
            return [[0.5, 0.0] if x.startswith(("Trifle", "Permit")) else [0.4, 0.0] if x.startswith("Visit") else [0.0, 1.0] for x in texts]
    near = [ln.split(":")[0] for ln in known.about([1.0, 0.0], [], Emb())]
    assert near[:3] == ["- Permit", "- Trifle", "- Visit"]           # equally near: what matters; nearer still wins
    [visit, *_] = known.about(None, ["visit"])
    assert f"matters to him 5 of 5; next on {in_days(2)}" in visit
    [passed, *_] = known.about(None, ["passed"])
    assert "next on" not in passed


def test_cards_come_first_and_the_machine_made_sentences_are_left_out(asker, monkeypatch, tmp_path):
    """With cards, the question is answered from them and from his records; without, everything is as before."""
    import cards
    shed = {"name": "Round shed", "also_called": ["the Drum", "Барабан"], "status": "now", "is": "His shed by the river.",
            "since": "2021", "until": "", "sure": "certain",
            "evidence": [{"file": "Telegram/x.md", "when": "2021-05-01 10:00", "who": "Alex Example", "quote": "built the Drum"}]}
    boat = {**shed, "name": "Rowing boat", "also_called": [], "status": "ended", "is": "Sold.", "until": "2023"}
    folder = tmp_path / "Cards"
    monkeypatch.setattr(asker, "cards", cards.Cards(folder))
    monkeypatch.setattr(asker, "facts_near", lambda *a, **k: ["- undated [ns x] a sentence"])
    assert "a sentence" in asker.ask("Where is the Drum?") and "## Cards" not in asker.ask("Where is the Drum?")
    folder.mkdir()
    (folder / "things.json").write_text(json.dumps({"cards": [boat, shed], "not_his": [
        {"name": "Blue kayak", "why": "Rented.", "evidence": []}]}), "utf-8")
    out = asker.ask("Where is the Drum?")
    assert "a sentence" not in out and "Graph facts" not in out
    assert "- Round shed (also called the Drum, Барабан): NOW, since 2021; certain. His shed by the river." in out
    assert '[2021-05-01 10:00] Alex Example: "built the Drum" [Telegram/x.md]' in out
    assert "Rowing boat" not in out                          # nothing by meaning without an embedder

    class Emb:
        def embed(self, texts, kind="document", timeout=8.0):
            if len(texts) > 200:
                return None                                  # as the real one does
            return [[1.0, 0.0] if "boat" in x.lower() or "sail" in x else [0.0, 1.0] for x in texts]
    got = asker.cards.about([1.0, 0.0], [], Emb())
    assert got[0].startswith("- Rowing boat: ENDED, 2021 to 2023")
    assert any(ln.startswith("- NOT HIS: Blue kayak. Rented.") for ln in got)
    many = [{**shed, "name": f"Box {n}", "also_called": ["shelf"]} for n in range(300)]
    (folder / "many.json").write_text(json.dumps({"cards": many}), "utf-8")
    asker.cards.about([1.0, 0.0], [], Emb())                 # many are new: this question does not wait for them
    for thread in threading.enumerate():
        if thread.name == "cards":
            thread.join(10)
    assert any(ln.startswith("- Rowing boat") for ln in asker.cards.about([1.0, 0.0], [], Emb()))
    # a card with a word of the question, but far from what it asks, is not put first
    assert "Rowing boat" in asker.cards.about([1.0, 0.0], ["shed"], Emb())[0]
    # one card in two subjects is shown once
    (folder / "more.json").write_text(json.dumps({"cards": [boat]}), "utf-8")
    assert sum(ln.startswith("- Rowing boat") for ln in asker.cards.about([1.0, 0.0], [], Emb())) == 1
    (folder / "more.json").unlink()
    assert asker.cards.about(None, ["shelf", "drum"])[0].startswith("- Round shed")    # the rarer word counts more
    # one card changed: only its text goes to the embedder again
    class Counting(Emb):
        sent = []

        def embed(self, texts, kind="document", timeout=8.0):
            self.sent += texts
            return super().embed(texts, kind, timeout)
    many[7] = {**many[7], "is": "Moved to the loft."}
    (folder / "many.json").write_text(json.dumps({"cards": many}), "utf-8")
    asker.cards.about([1.0, 0.0], [], Counting())
    assert len(Counting.sent) == 1 and "loft" in Counting.sent[0]
    # a question about a subject names all its cards
    (folder / "many.json").write_text(json.dumps({"subject": "boxes", "cards": many[:20]}), "utf-8")
    named = asker.cards.about([0.0, 1.0], [], Emb())
    assert all(any(f"Box {n}" in ln for ln in named) for n in range(20))
    assert any(ln.startswith("- Also under boxes, NOW: ") for ln in named)
    (folder / "many.json").unlink()
    assert len(asker.cards.all()) == 3
    (folder / "things.json").write_text("{", "utf-8")
    assert len(asker.cards.all()) == 3                       # a half-written file leaves the last good set


def test_the_apps_get_the_subjects_under_their_own_titles_in_the_readers_order(tmp_path):
    import cards
    for name, more in {"boats": {"title": "Boats and the sea", "order": 2}, "zebra": {"title": "zebras", "order": 1}, "new": {}}.items():
        (tmp_path / f"{name}.json").write_text(json.dumps({"subject": name, **more, "not_his": [], "cards": [
            {"name": name, "status": "now", "is": ""}]}), "utf-8")
    view = cards.Cards(tmp_path).view()
    assert [(s["id"], s["title"]) for s in view["subjects"]] == [("zebra", "Zebras"), ("boats", "Boats and the sea"), ("new", "New")]


def test_the_apps_get_every_card_by_subject_with_a_link_to_each_message(tmp_path):
    import cards
    import graphs_api
    e = {"file": "Telegram/Bo & Co/Bo.md", "when": "2024-02-02 09:00", "who": "Bo", "quote": "sold it"}
    boat = {"name": "Boat", "also_called": ["Drum"], "status": "ended", "is": "Sold.", "since": "2020", "until": "2024",
            "sure": "certain", "why": "He says so.", "evidence": [e]}
    (tmp_path / "things.json").write_text(json.dumps({"subject": "vehicles", "cards": [
        boat, {**boat, "name": "Bike", "status": "now", "until": ""}],
        "not_his": [{"name": "Tram", "why": "The city's.", "evidence": [
            {"file": "Answers.md", "when": "2024-03-01 10:00", "who": "Alex Example", "quote": "not mine"}]}]}), "utf-8")
    view = cards.Cards(tmp_path, "Memory Summaries/Cards").view()
    [s] = view["subjects"]
    assert (s["title"], s["now"], s["ended"], s["not_his"]) == ("Vehicles", 1, 1, 1)
    assert [c["name"] for c in s["cards"]] == ["Bike", "Boat", "Tram"] and len({c["id"] for c in s["cards"]}) == 3
    assert s["cards"][1]["quotes"] == [{"text": "sold it", "who": "Bo", "when": "2024-02-02 09:00",
                                       "link": "suslik://note/Telegram/Bo%20%26%20Co/Bo.md"}]
    assert (s["cards"][2]["text"], s["cards"][2]["status"], s["cards"][2]["why"]) == ("The city's.", "not_his", "")
    assert s["cards"][2]["quotes"][0]["link"] == "suslik://note/Memory%20Summaries/Cards/Answers.md"   # beside the cards
    assert "cards" in graphs_api.VIEWS and "cards" not in graphs_api.WARM_VIEWS
