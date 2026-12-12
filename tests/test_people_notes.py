# SPDX-License-Identifier: AGPL-3.0-only
"""People notes: registry <-> Obsidian People/<Name>.md two-way sync."""
import json
import os
import sqlite3

import pytest

import people_match as M
import people_notes as P
from people_registry import Registry

TODAY = "2026-10-10"


# ---------------------------------------------------------------- fixtures
class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.vault = tmp_path / "vault"
        (self.vault / "People").mkdir(parents=True)
        chat = self.vault / "Telegram" / "Ivan_P"
        chat.mkdir(parents=True)
        (chat / "Ivan_P.md").write_text(
            '---\ntags: [telegram]\naliases: ["Ivan P"]\nchat_id: 111\n---\n\n# Ivan P\n\n'
            "> Telegram · private · 12 messages · oldest first\n\n**2026-09-01 10:00 · Ivan**  \nhi\n\n"
            "**2026-09-03 11:00 · Alex Example**  \nyo\n", encoding="utf-8")
        (chat / "Ivan_P-Restored.md").write_text("---\nchat_id: 111\n---\n", encoding="utf-8")
        meet = self.vault / "Real Meetings" / "2026-10-01"
        meet.mkdir(parents=True)
        (meet / "10-00 Planning call — Maria.md").write_text(
            '---\ndate: 2026-10-01\nmeeting_id: m1\nspeaker_1: "Alex"\nspeaker_2: "Maria"\n---\n\n# Planning call\n', encoding="utf-8")
        (meet / "18-00 Dinner — Olga Smirnova.md").write_text(
            '---\ndate: 2026-10-01\nmeeting_id: m2\nspeaker_1: "Alex"\nspeaker_2: "Olga Smirnova"\n---\n', encoding="utf-8")
        self.msync = tmp_path / "ms"
        (self.msync / "voices").mkdir(parents=True)
        (self.msync / "jobs" / "m1").mkdir(parents=True)
        (self.msync / "voices" / "bank.json").write_text(json.dumps(
            {"people": {"voice-0002": {"name": "Maria Lopez", "samples": []}}, "redirects": {"voice-0001": "voice-0002"}}))
        (self.msync / "jobs" / "m1" / "voices.json").write_text(json.dumps(
            {"speakers": {"1": {"person": "owner"}, "2": {"person": "voice-0001"}}}))
        self.root = tmp_path / "bot"
        (self.root / "data").mkdir(parents=True)
        events = [
            {"account": "a", "start": "2026-09-20T10:00:00-07:00", "summary": "Sync with Ivan", "attendees": ["me@x.io", "ivan@x.io"]},
            {"account": "b", "start": "2026-09-20T10:00:00-07:00", "summary": "Sync with Ivan", "attendees": ["me@x.io", "ivan@x.io"]},
            {"start": "2027-01-05", "summary": "Future [[plan]]", "attendees": ["me@x.io", "ivan@x.io"]},
            {"start": "2026-09-21", "summary": "Solo", "attendees": ["carl@x.io"]},
            {"start": "2026-08-01T09:00:00Z", "summary": "Intro", "attendees": ["me@x.io", "carl@x.io"]},
        ]
        (self.root / "data" / "calendar-events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
        self.reg = Registry(tmp_path / "people.db")
        r = self.reg
        self.owner = r.new_person("Alex Example", "owner", owner=True)
        r.add_identifier(self.owner, "voice", "owner", "meeting-sync")
        r.add_identifier(self.owner, "email", "me@x.io", "calendar")
        self.ivan = r.new_person("Ivan Petrov", "telegram")
        r.add_identifier(self.ivan, "tg", "111", "telegram")
        r.add_identifier(self.ivan, "email", "ivan@x.io", "google-contacts")
        r.add_identifier(self.ivan, "phone", "+7 911 000-00-01", "google-contacts")
        r.add_alias(self.ivan, "Ваня", "telegram")
        self.maria = r.new_person("Maria Lopez", "voice")
        r.add_identifier(self.maria, "voice", "voice-0002", "meeting-sync")
        self.olga = r.new_person("Olga Smirnova", "telegram")
        r.add_identifier(self.olga, "tg", "333", "telegram")
        self.carl = r.new_person("Carl Calendar", "calendar")
        r.add_identifier(self.carl, "email", "carl@x.io", "calendar")
        self.phonebook = r.new_person("Pavel Phonebook", "google-contacts")
        r.add_identifier(self.phonebook, "phone", "+7 911 000-00-09", "google-contacts")
        self.service = r.new_person("Telegram", "telegram")
        r.add_identifier(self.service, "tg", "777000", "telegram")
        self.t = 1_800_000_000.0

    def world(self):
        return P.World(self.vault, self.root, self.msync, today=TODAY)

    def run(self, dry=False):
        self.t += 600
        s = P.Sync(self.reg, self.vault, self.world(), dry=dry, now=self.t)
        s.run()
        return s.s

    def path(self, name):
        return self.vault / "People" / (name + ".md")

    def read(self, name):
        with open(self.path(name), encoding="utf-8", newline="") as f:
            return f.read()

    def write(self, name, text):
        self.path(name).write_text(text, encoding="utf-8")

    def edit(self, name, old, new):
        text = self.read(name)
        assert old in text, (old, text)
        self.write(name, text.replace(old, new, 1))

    def values(self, name):
        return P.Note(self.vault, "People/" + name + ".md", self.read(name)).values()

    def mtimes(self):
        return {p.name: p.stat().st_mtime_ns for p in (self.vault / "People").glob("*.md")}


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ---------------------------------------------------------------- frontmatter subset
def test_frontmatter_reader_reads_what_obsidian_and_the_bot_write():
    fm = ('name: Артем\naliases: [Артем Сосед, "Artem F", \'@f_x\']\ncity: Saint Petersburg\n'
          'tags:\n  - person\n  - "neighbor"\nconfidence: derived        # if mostly inferred\n'
          'same_as: [[Ivan Petrov]]\nnot_same:\n  - "[[Olga Smirnova|Olga]]"\n  - Carl Calendar\nempty:\ntime: "13:01"\n')
    e = P.parse_fm(fm)
    assert P.fm_get(e, "aliases") == ["Артем Сосед", "Artem F", "@f_x"]
    assert P.fm_get(e, "tags") == ["person", "neighbor"]
    assert P.fm_get(e, "confidence") == "derived"
    assert P.fm_get(e, "time") == "13:01"
    assert P.fm_get(e, "empty") is None
    assert P.refs(e, "same_as") == ["Ivan Petrov"]
    assert P.refs(e, "not_same") == ["Olga Smirnova"]
    assert P.fm_get(e, "same_as") == ["[[Ivan Petrov]]"]
    assert "".join(lines for _, ls in e for lines in ls) == fm   # raw lines kept for verbatim re-emission


def test_plain_names_in_same_as_and_a_hash_inside_a_link_are_not_comments():
    e = P.parse_fm("same_as:\n  - Ivan Petrov\nnot_same: [\"[[Olga#Work]]\"]\n")
    assert P.refs(e, "same_as") == ["Ivan Petrov"]
    assert P.refs(e, "not_same") == ["Olga"]


@pytest.mark.parametrize("v", ["Ivan Petrov", "@nick", "+79110000001", "ivan@x.io", "123", "yes", "a: b", "x #y",
                               "[[Link]]", "Ivan ", "-dash", "O'Neil", 'say "hi"', "2026-10-01"])
def test_emitted_values_read_back_unchanged(v):
    e = P.parse_fm(P.emit("k", v) + P.emit("l", [v, "Second"]))
    assert P.fm_get(e, "k") == v
    assert P.fm_get(e, "l") == [v, "Second"]


def test_plain_scalars_stay_unquoted_and_odd_ones_are_quoted():
    assert P.q("Ivan Petrov") == "Ivan Petrov"
    assert P.q("2026-10-01") == "2026-10-01"
    assert P.q("+79110000001") == '"+79110000001"'
    assert P.q("no") == '"no"'


# ---------------------------------------------------------------- who gets a note
def test_people_with_real_interaction_get_notes_and_phone_book_contacts_do_not(env):
    s = env.run()
    names = sorted(p.stem for p in (env.vault / "People").glob("*.md"))
    assert names == ["Alex Example", "Carl Calendar", "Ivan Petrov", "Maria Lopez", "Olga Smirnova"]
    assert s["created"] == 5 and s["eligible"] == 5


def test_a_phone_book_contact_the_user_touched_gets_a_note(env):
    env.reg.add_alias(env.phonebook, "Паша с работы", "user")
    env.run()
    assert env.path("Pavel Phonebook").exists()


def test_note_content(env):
    env.run()
    text = env.read("Ivan Petrov")
    v = env.values("Ivan Petrov")
    assert P.fm_get(P.parse_fm(P.split_note(text)[0]), "person_id") == env.ivan
    assert v["aliases"] == ["Ваня"] and v["telegram"] == ["111"]
    assert v["emails"] == ["ivan@x.io"] and v["phones"] == ["+79110000001"]
    assert v["tags"] == ["person"] and v["same_as"] == [] and v["not_same"] == []
    assert v["last_contact"] == "2026-09-20"            # past calendar event beats the chat's last message
    assert "[[Telegram/Ivan_P/Ivan_P|Telegram chat]] · 12 messages · last 2026-09-03" in text
    assert "- **Calendar:** 2 events · next 2027-01-05 Future plan\n" in text   # deduped across calendars
    assert "  - 2026-09-20 Sync with Ivan" in text
    assert "Solo" not in env.read("Carl Calendar")      # events nobody else attends don't count
    maria = env.read("Maria Lopez")                     # voice id through a redirect in the voice bank
    assert "[[Real Meetings/2026-10-01/10-00 Planning call — Maria|Planning call]]" in maria
    assert "Dinner" in env.read("Olga Smirnova")        # a unique full speaker name
    assert "Dinner" not in maria


def test_meeting_speaker_names_only_count_when_unique(env):
    other = env.reg.new_person("Olga Smirnova", "voice")
    env.reg.add_identifier(other, "tg", "444", "telegram")
    env.run()
    assert "Dinner" not in env.read("Olga Smirnova") and "Dinner" not in env.read("Olga Smirnova (2)")


# ---------------------------------------------------------------- idempotency & preservation
def test_second_run_writes_nothing(env):
    env.run()
    before = env.mtimes()
    s = env.run()
    assert s["created"] == s["updated"] == 0 and s["unchanged"] == 5
    assert env.mtimes() == before
    assert env.reg.db.execute("SELECT COUNT(*) FROM event WHERE op LIKE 'note%'").fetchone()[0] == 0


def test_user_content_and_unknown_keys_survive_byte_for_byte(env):
    env.run()
    text = env.read("Ivan Petrov")
    text = text.replace("tags:\n  - person\n", "city: Berlin   # moved 2025\ntags:\n  - person\n  - friend\n")
    text = text.replace("<!-- people:start -->", "# Ivan\n\nTop note.\r\n\n<!-- people:start -->")
    text += "\n## Facts\n- likes chess\n"
    env.write("Ivan Petrov", text)
    env.reg.add_identifier(env.ivan, "email", "ivan@work.io", "google-contacts")
    s = env.run()
    assert s["updated"] == 1
    out = env.read("Ivan Petrov")
    assert "city: Berlin   # moved 2025\n" in out
    assert env.values("Ivan Petrov")["tags"] == ["person", "friend"]
    assert out.split("<!-- people:start -->")[0].split("---\n", 2)[2] == "# Ivan\n\nTop note.\r\n\n"
    assert out.endswith("<!-- people:end -->\n\n## Facts\n- likes chess\n")
    assert "ivan@work.io" in env.values("Ivan Petrov")["emails"]


# ---------------------------------------------------------------- read-back
def test_aliases_added_and_removed_in_obsidian(env):
    env.run()
    env.edit("Ivan Petrov", "aliases:\n  - Ваня\n", "aliases:\n  - Jonny P\n  - \"@ivan_tg\"\n")
    s = env.run()
    aliases = {r[0]: r[1] for r in env.reg.db.execute("SELECT text, source FROM alias WHERE person_id=?", (env.ivan,))}
    assert aliases.get("Jonny P") == "user" and "Ваня" not in aliases
    assert s["applied_edits"] == 2
    assert env.values("Ivan Petrov")["aliases"] == ["Jonny P", "@ivan_tg"]   # "@nick" kept as an Obsidian-only alias
    assert env.run()["updated"] == 0
    env.edit("Ivan Petrov", '  - "@ivan_tg"\n', "")
    env.run()
    assert env.values("Ivan Petrov")["aliases"] == ["Jonny P"]


def test_a_rewrite_that_drops_the_aliases_key_removes_nothing(env):
    env.run()
    env.edit("Ivan Petrov", "aliases:\n  - Ваня\n", "")
    env.edit("Ivan Petrov", "emails:\n  - \"ivan@x.io\"\n", "")
    env.run()
    assert "Ваня" in env.reg.card(env.ivan)["aliases"]
    assert env.values("Ivan Petrov")["aliases"] == ["Ваня"]
    assert "Removing" not in env.read("Ivan Petrov")


def test_email_and_phone_added_in_obsidian(env):
    env.run()
    env.edit("Ivan Petrov", "phones:\n", 'phones:\n  - "8 (911) 000-00-02"\n')
    env.edit("Ivan Petrov", "emails:\n", "emails:\n  - New@Mail.io\n  - not-an-email\n")
    env.run()
    assert env.reg.by_identifier("email", "new@mail.io") == env.ivan
    assert env.reg.by_identifier("phone", "79110000002") == env.ivan
    row = env.reg.db.execute("SELECT source, verified FROM identifier WHERE value='new@mail.io'").fetchone()
    assert tuple(row) == ("user", 1)
    text = env.read("Ivan Petrov")
    assert "> [!warning]" in text and "not-an-email" in text.split("<!-- people:start -->")[1]
    assert "not-an-email" not in env.values("Ivan Petrov")["emails"]


def test_an_email_another_person_has_merges_them_and_their_notes(env):
    env.run()
    env.write("Olga Smirnova", env.read("Olga Smirnova") + "\nOlga's own notes.\n")
    env.reg.add_identifier(env.olga, "email", "olga@x.io", "google-contacts")
    env.edit("Ivan Petrov", "emails:\n", "emails:\n  - olga@x.io\n")
    s = env.run()
    assert env.reg.resolve(env.olga) == env.reg.resolve(env.ivan)
    assert s["merged_notes"] == 1
    survivor = env.reg.resolve(env.ivan)
    files = [p.stem for p in (env.vault / "People").glob("*.md")]
    assert ("Ivan Petrov" in files) != ("Olga Smirnova" in files)
    text = env.read("Ivan Petrov" if "Ivan Petrov" in files else "Olga Smirnova")
    assert P.fm_get(P.parse_fm(P.split_note(text)[0]), "person_id") == survivor
    assert "Olga's own notes." in text


def test_removing_an_email_is_logged_not_applied(env):
    env.run()
    env.edit("Ivan Petrov", 'emails:\n  - "ivan@x.io"\n', "emails: []\n")
    env.run()
    assert env.reg.by_identifier("email", "ivan@x.io") == env.ivan
    assert env.values("Ivan Petrov")["emails"] == ["ivan@x.io"]
    assert "> [!warning]" in env.read("Ivan Petrov") and "isn't Ivan Petrov's" in env.read("Ivan Petrov")
    assert env.reg.db.execute("SELECT COUNT(*) FROM event WHERE op='note_identifier_removed'").fetchone()[0] == 1
    assert env.run()["updated"] == 0                    # the warning stays put, no churn


def test_warnings_expire(env):
    env.run()
    env.edit("Ivan Petrov", 'emails:\n  - "ivan@x.io"\n', "emails: []\n")
    env.run()
    env.t += 8 * 86400
    assert env.run()["updated"] == 1
    assert "[!warning]" not in env.read("Ivan Petrov")


def test_read_only_keys_are_restored_with_a_warning(env):
    env.run()
    env.edit("Ivan Petrov", 'telegram:\n  - "111"\n', 'telegram:\n  - "999"\n')
    env.edit("Ivan Petrov", "last_contact: 2026-09-20", "last_contact: 2020-01-01")
    env.run()
    assert env.values("Ivan Petrov")["telegram"] == ["111"]
    assert env.values("Ivan Petrov")["last_contact"] == "2026-09-20"
    text = env.read("Ivan Petrov")
    assert "`telegram` is filled from Telegram" in text and "`last_contact` is computed" in text


def test_a_changed_person_id_is_restored(env):
    env.run()
    env.edit("Ivan Petrov", "person_id: " + env.ivan, "person_id: p_bogus")
    env.run()
    assert env.values("Ivan Petrov") and env.ivan in env.read("Ivan Petrov")
    assert "`person_id` is managed" in env.read("Ivan Petrov")


def test_same_as_merges_and_folds_the_other_note_in(env):
    env.run()
    env.write("Olga Smirnova", env.read("Olga Smirnova").replace("---\n<!--", "---\nOlga intro.\n\n<!--")
              .replace("tags:\n", "city: Paris\ntags:\n") + "\n## Facts\n- olga fact\n")
    env.edit("Ivan Petrov", "same_as: []", 'same_as:\n  - "[[Olga Smirnova]]"')
    s = env.run()
    assert env.reg.resolve(env.olga) == env.ivan
    assert not env.path("Olga Smirnova").exists()
    text = env.read("Ivan Petrov")
    assert "## Merged from Olga Smirnova\n\nOlga intro.\n\n## Facts\n- olga fact\n" in text
    assert "city: Paris" in text
    assert env.values("Ivan Petrov")["same_as"] == []
    # the merged-in record's name is another first name: the owner is asked before it becomes his
    assert "Olga Smirnova" not in env.values("Ivan Petrov")["aliases"]
    assert [q["text"] for q in env.reg.name_questions(10)] == ["Olga Smirnova"]
    assert s["merged_notes"] == 1
    assert env.run()["updated"] == 0


def test_same_as_by_unique_registry_name_without_a_note(env):
    lone = env.reg.new_person("Boris Noteless", "google-contacts")
    env.run()
    env.edit("Ivan Petrov", "same_as: []", "same_as: [[Boris Noteless]]")
    env.run()
    assert env.reg.resolve(lone) == env.ivan


def test_unresolvable_same_as_warns_and_clears(env):
    env.run()
    env.edit("Ivan Petrov", "same_as: []", 'same_as: ["[[Nobody Atall]]"]')
    env.run()
    assert env.values("Ivan Petrov")["same_as"] == []
    assert "couldn't tell who «Nobody Atall» is" in env.read("Ivan Petrov")


def test_not_same_with_oneself_is_flagged(env):
    env.run()
    env.edit("Ivan Petrov", "not_same: []", "not_same: [[Ivan Petrov]]")
    env.run()
    assert "«Ivan Petrov» is this same person" in env.read("Ivan Petrov")


def test_not_same(env):
    env.run()
    env.edit("Ivan Petrov", "not_same: []", "not_same:\n  - \"[[Olga Smirnova]]\"")
    env.run()
    assert env.reg.is_not_same(env.ivan, env.olga)
    assert env.values("Ivan Petrov")["not_same"] == []
    assert env.path("Olga Smirnova").exists()


def test_a_note_merged_by_the_bot_is_folded_too(env):
    env.run()
    M.answer_members(env.reg, [env.carl, env.maria], "same")
    s = env.run()
    assert s["merged_notes"] == 1
    assert len(list((env.vault / "People").glob("*.md"))) == 4


def test_renaming_the_file_renames_the_person(env):
    env.run()
    os.rename(env.path("Ivan Petrov"), env.path("Ivan the Great"))
    s = env.run()
    assert env.reg.person(env.ivan)["display_name"] == "Ivan the Great"
    assert s["renamed_people"] == 1 and env.path("Ivan the Great").exists() and not env.path("Ivan Petrov").exists()
    assert "Ivan Petrov" in env.values("Ivan the Great")["aliases"]
    assert env.run()["updated"] == 0


def test_moving_into_a_subfolder_keeps_the_name(env):
    env.run()
    (env.vault / "People" / "Work").mkdir()
    os.rename(env.path("Ivan Petrov"), env.vault / "People" / "Work" / "Ivan Petrov.md")
    s = env.run()
    assert s["renamed_people"] == 0 and s["created"] == 0
    assert not env.path("Ivan Petrov").exists()


def test_a_rename_in_the_registry_moves_the_file(env):
    env.run()
    env.write("Ivan Petrov", env.read("Ivan Petrov") + "mine\n")
    env.reg.rename(env.ivan, "Ivan Sergeevich Petrov")
    s = env.run()
    assert s["moved_files"] == 1 and not env.path("Ivan Petrov").exists()
    assert env.read("Ivan Sergeevich Petrov").endswith("mine\n")


def test_a_deleted_note_stays_deleted_until_new_user_input(env):
    env.run()
    env.path("Ivan Petrov").unlink()
    s = env.run()
    assert s["deleted_by_user"] == 1 and not env.path("Ivan Petrov").exists()
    assert env.run()["created"] == 0 and not env.path("Ivan Petrov").exists()
    env.reg.add_identifier(env.ivan, "email", "ivan@new.io", "telegram")   # not user input
    env.run()
    assert not env.path("Ivan Petrov").exists()
    env.reg.add_alias(env.ivan, "Иван Петрович", "user")
    assert env.run()["created"] == 1 and env.path("Ivan Petrov").exists()
    env.path("Ivan Petrov").unlink()
    env.run()
    assert not env.path("Ivan Petrov").exists()


# ---------------------------------------------------------------- adoption
ARTEM = ("---\nname: Артем Артемов\naliases: [Артем Сосед, \"@f_artemov\"]\ncity: Saint Petersburg\n"
         "tags: [person, neighbor]\nconfidence: derived\n---\n\n# Артем Артемов\n\n## Known (current)\n- **Phone:** x\n")


def test_a_hand_written_note_is_adopted(env):
    artem = env.reg.new_person("Artem Artemov", "telegram")
    env.reg.add_identifier(artem, "tg", "555", "telegram")
    env.reg.add_alias(artem, "Тёма", "telegram")
    env.write("Артем Артемов", ARTEM)
    s = env.run()
    assert "Тёма" in env.reg.card(artem)["aliases"]     # names the note never listed are not removals
    assert s["adopted"] == 1 and not env.path("Artem Artemov").exists()
    text = env.read("Артем Артемов")
    assert text.startswith("---\nname: Артем Артемов\n")
    assert "city: Saint Petersburg\n" in text and "confidence: derived\n" in text
    assert text.split("---\n", 2)[2] == ("\n# Артем Артемов\n\n" + text.split("# Артем Артемов\n\n", 1)[1].split("<!-- people:end -->")[0]
                                         + "<!-- people:end -->\n\n## Known (current)\n- **Phone:** x\n")
    assert "# Артем Артемов\n\n<!-- people:start -->" in text
    v = env.values("Артем Артемов")
    assert v["tags"] == ["person", "neighbor"]
    assert {"Артем Сосед", "@f_artemov", "Артем Артемов"} <= set(v["aliases"])
    assert {"Артем Сосед", "Артем Артемов"} <= set(env.reg.card(artem)["aliases"])
    assert P.fm_get(P.parse_fm(P.split_note(text)[0]), "person_id") == artem
    assert env.run()["updated"] == 0


def test_an_ambiguous_note_is_left_alone_and_blocks_duplicates(env):
    a = env.reg.new_person("Artem Artemov", "telegram")
    env.reg.add_identifier(a, "tg", "555", "telegram")
    b = env.reg.new_person("Артем Артемов", "calendar")
    env.reg.add_identifier(b, "tg", "556", "telegram")
    env.write("Артем Артемов", ARTEM)
    s = env.run()
    assert s["adopted"] == 0 and sorted(s["ambiguous"][0]["candidates"]) == sorted([a, b])
    assert env.read("Артем Артемов") == ARTEM
    assert not env.path("Artem Artemov").exists() and not env.path("Артем Артемов (2)").exists()
    M.answer_members(env.reg, [a, b], "same")
    assert env.run()["adopted"] == 1


def test_adoption_by_identifier_beats_names(env):
    env.write("Somebody", "---\nname: Olga Smirnova\nemails: [ivan@x.io]\n---\nhi\n")
    s = env.run()
    assert s["adopted"] == 1 and not env.path("Ivan Petrov").exists()
    assert env.read("Somebody").endswith("<!-- people:end -->\n\nhi\n")


def test_a_note_without_a_match_is_untouched(env):
    env.write("Random Thought", "just text\n")
    env.write("Ваня", "a first name alone identifies nobody\n")   # "Ваня" is a unique alias of Ivan
    s = env.run()
    assert s["unmanaged"] == 2 and env.read("Random Thought") == "just text\n"
    assert env.read("Ваня") == "a first name alone identifies nobody\n"


# ---------------------------------------------------------------- file names
def test_same_names_get_stable_numbered_files(env):
    twin = env.reg.new_person("Ivan Petrov", "telegram")
    env.reg.add_identifier(twin, "tg", "112", "telegram")
    env.run()
    assert P.fm_get(P.parse_fm(P.split_note(env.read("Ivan Petrov (2)"))[0]), "person_id") == twin
    third = env.reg.new_person("ivan petrov", "telegram")        # case-insensitive file systems on phones
    env.reg.add_identifier(third, "tg", "113", "telegram")
    env.run()
    assert P.fm_get(P.parse_fm(P.split_note(env.read("ivan petrov (3)"))[0]), "person_id") == third
    assert P.fm_get(P.parse_fm(P.split_note(env.read("Ivan Petrov"))[0]), "person_id") == env.ivan


def test_illegal_and_long_names(env):
    odd = env.reg.new_person('Ann/Bee: "Q"? #1 [x]', "telegram")
    env.reg.add_identifier(odd, "tg", "600", "telegram")
    long = env.reg.new_person("Очень " * 40 + "Длинное Имя", "telegram")
    env.reg.add_identifier(long, "tg", "601", "telegram")
    env.run()
    names = [p.name for p in (env.vault / "People").glob("*.md")]
    assert "Ann Bee Q 1 x.md" in names
    longest = max(names, key=len)
    assert longest.startswith("Очень Очень") and len(longest.encode()) <= 124
    assert env.run()["updated"] == 0
    assert env.reg.person(odd)["display_name"] == 'Ann/Bee: "Q"? #1 [x]'   # a sanitized name is not a user rename


def test_safe_stem_falls_back_to_the_id():
    assert P.safe_stem("///", "p_1") == "p_1"
    assert P.safe_stem("..hidden", "p_1") == "hidden"


# ---------------------------------------------------------------- dry run / CLI
def test_dry_run_changes_nothing(env, monkeypatch, capsys):
    env.run()
    env.edit("Ivan Petrov", "same_as: []", 'same_as: ["[[Olga Smirnova]]"]')
    env.path("Maria Lopez").unlink()
    before = {p.name: p.read_bytes() for p in (env.vault / "People").glob("*.md")}
    db_before = env.reg.db.execute("SELECT COUNT(*) FROM event").fetchone()[0]
    monkeypatch.setenv("PEOPLE_DB", str(env.tmp / "people.db"))
    monkeypatch.setenv("BOT_ROOT", str(env.root))
    monkeypatch.setenv("MEETING_SYNC_DATA", str(env.msync))
    assert P.main(["--dry-run", "--vault", str(env.vault)]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["dry_run"] and out["applied_edits"] == 1 and out["deleted_by_user"] == 1 and out["merged_notes"] == 1
    assert {p.name: p.read_bytes() for p in (env.vault / "People").glob("*.md")} == before
    db = sqlite3.connect(str(env.tmp / "people.db"))
    assert db.execute("SELECT COUNT(*) FROM event").fetchone()[0] == db_before
    assert db.execute("SELECT COUNT(*) FROM note_state WHERE deleted_at IS NOT NULL").fetchone()[0] == 0
    assert env.reg.resolve(env.olga) == env.olga


def test_cli_writes(env, monkeypatch, capsys):
    monkeypatch.setenv("PEOPLE_DB", str(env.tmp / "people.db"))
    monkeypatch.setenv("BOT_ROOT", str(env.root))
    monkeypatch.setenv("MEETING_SYNC_DATA", str(env.msync))
    monkeypatch.setenv("PEOPLE_VAULT", str(env.vault))
    assert P.main([]) == 0
    assert json.loads(capsys.readouterr().out)["created"] == 5
