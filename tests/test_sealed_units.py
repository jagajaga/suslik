# SPDX-License-Identifier: AGPL-3.0-only
"""Raw-text units of the owner's locked-away contours (docs/CIRCLES.md §5.2, §5.3, §11): contour-label labels them as
graph-tools/rawindex.py cuts them, contour-seal seals them, and a read-only copy (the experimental instance) neither
indexes nor serves them: not from the raw-text index (rawindex.Withheld), not from any other reader of the vault
(vault_search.View). One test per rule, on invented notes. The same through graph-tools' real app and tools over a
scratch Memgraph: tests/test_sealed_units_routes.py."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import time

import pytest

import ask
import contour_label as L
import contour_seal
import contours as C
import rawindex as R
import sealed_copy as SC
import sealed_store as S
import vault_search as VS
from test_contour_label import FakeGraph, FakeModel
from test_contour_seal import setup  # noqa: F401  (a fixture: the real keyring over its sockets)
from test_graphtools_ask import asker, calendar_index, vault  # noqa: F401  (fixtures)

CHAT_PATH = "Telegram/Ada Sample/Ada Sample.md"
# Two days, the first in two places: unit 0 is 2026-03-01 (both of its messages), unit 1 is 2026-03-02.
CHAT = """---
chat_id: 7
---
# Ada Sample

> Telegram · private · 3 messages

**2026-03-01 10:00 · Ada Sample**
Shall we take the brindle ferry on Saturday?

**2026-03-02 09:00 · Ada Sample**
The vexlorn scan results came back, call me.

**2026-03-01 18:00 · Alex Example**
Yes, the brindle ferry at nine.
"""
DIARY_PATH = "Diary/2026-03-05.md"
DIARY = "# 2026-03-05\n\nWalked to the old quarry; the vexlorn worry is back.\n"
OPEN_WORDS, LOCKED_WORDS = ("brindle ferry",), ("vexlorn",)


def write(v, rel, text):
    p = v / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def notes(tmp_path):
    v = tmp_path / "vault"
    write(v, CHAT_PATH, CHAT)
    write(v, DIARY_PATH, DIARY)
    return v


def unit(path, n, text):
    got = [u for u in R.note_units(path, text) if u.n == n]
    assert len(got) == 1, f"{path} has no unit {n}"
    return got[0]


def stored_key(path, n, text):
    """A unit's key in the sealed store: its note and the hash of its text."""
    return f"{path}#{R.text_sha(unit(path, n, text).text)}"


def withheld_of(v, *keys) -> R.Withheld:
    """The sealed store's units, as contour-seal leaves them, for label keys (`path#number`)."""
    split = [key.rpartition("#") for key in keys]
    return SC.withheld({("unit", stored_key(path, int(n), R.read_note(v / path))): {} for path, _, n in split})


def locked_chat(v):
    return withheld_of(v, f"{CHAT_PATH}#1", f"{DIARY_PATH}#0")


# ── cutting: the index's own code, and where each unit is ─────────────────────────────────────────────────────────
def test_a_unit_knows_its_number_and_every_place_its_text_comes_from():
    us = R.note_units(CHAT_PATH, CHAT)
    assert [(u.n, u.day) for u in us] == [(0, "2026-03-01"), (1, "2026-03-02"), (R.TOP, "")]
    assert R.units(CHAT_PATH, CHAT) == [(u.day, u.body) for u in us[:2]]     # the index leaves out what is before them
    for u in us:                                      # its text, after its header line, is exactly those places
        here = "".join(CHAT[a:b] for a, b in u.at)
        assert (here.replace("· 3 messages", "·  messages") if u.n == R.TOP else here) == u.text == u.body.partition("\n")[2]
    assert us[2].text.startswith("---\nchat_id: 7")
    assert len(us[0].at) == 2                         # one day in two places
    lines = CHAT.split("\n")
    assert {lines[i - 1] for i in R.lines_of(CHAT, us[1].at)} == {
        "**2026-03-02 09:00 · Ada Sample**", "The vexlorn scan results came back, call me."}


def test_a_long_day_is_cut_in_pieces_each_with_its_places():
    msgs = "".join(f"**2026-04-01 10:{i:02d} · Ada**\n{'word ' * 120}\n\n" for i in range(20))
    us = R.note_units("Telegram/x/x.md", msgs)
    assert len(us) > 1 and [u.n for u in us] == list(range(len(us)))
    for u in us:
        assert "".join(msgs[a:b] for a, b in u.at) == u.body.partition("\n")[2]


def test_a_logs_own_count_of_its_messages_is_no_part_of_its_text():
    """Every import changes it: what the log says before its first message would be new text each time, and a chat where
    that is sealed would be withheld whole until it is labelled again."""
    for line in ("> Telegram · private · {} messages · oldest first", "> Gmail · lumen · {} conversations"):
        was, now = (R.note_units(CHAT_PATH, CHAT.replace("> Telegram · private · 3 messages", line.format(n)))[-1]
                    for n in (3, 41))
        assert was.n == R.TOP and was.text == now.text and was.at != now.at
    other = R.note_units(CHAT_PATH, CHAT.replace("# Ada Sample", "# Ada Sample · 7 lanes"))[-1]
    assert "7 lanes" in other.text and "chat_id: 7" in other.text            # nothing else that is a number


MAIL_PATH = "Gmail/lumen/Cleo Vance/Cleo Vance (2026).md"
MAIL = """---
tags: [gmail]
email: cleo@vance.example
---

# Cleo Vance

> Gmail · lumen · 2 conversations

## Ferry tickets
_2026-03-01 · 1 msgs_

**2026-03-01 10:00 · Cleo Vance**
Shall we take the brindle ferry?

## Vexlorn clinic, your results
_2026-03-02 · 1 msgs_

**2026-03-02 09:00 · Cleo Vance**
Please call me.

"""


def test_a_mail_conversations_subject_is_in_its_own_unit():
    us = R.note_units(MAIL_PATH, MAIL)
    assert [u.text.split("\n")[0] for u in us] == ["## Ferry tickets", "## Vexlorn clinic, your results", "---"]
    assert "Vexlorn" not in us[0].body
    said = "**2026-03-01 10:00 · Ada**\nMy notes\n\n## Not a subject\n\n**2026-03-02 09:00 · Ada**\nHi\n"
    assert "## Not a subject" in R.note_units(CHAT_PATH, said)[0].text      # a message's own heading stays in it


@pytest.mark.parametrize("path, text", [(CHAT_PATH, CHAT), (MAIL_PATH, MAIL), (DIARY_PATH, DIARY),
                                        ("a.md", "\n\n  x\n" + "long words " * 900 + "\n\nend"), ("b.md", ""),
                                        (CHAT_PATH, "Lead\n" + CHAT.replace("ferry", "ferry " * 900))])
def test_every_word_of_a_note_is_in_some_unit(path, text):
    """So that any of it can be locked away: nothing a note says is out of the labeller's reach."""
    taken = [False] * len(text)
    for u in R.note_units(path, text):
        for a, b in u.at:
            taken[a:b] = [True] * (b - a)
    assert not "".join(c for c, t in zip(text, taken) if not t).strip()


# ── the raw-text index on a read-only copy ────────────────────────────────────────────────────────────────────────
class Store:
    """What the sealed store withholds now, changed by the test."""

    def __init__(self, w=None):
        self.w, self.down = w or R.Withheld({}), False

    def __call__(self):
        if self.down:
            raise SC.NotClean("the sealed store cannot be read")
        return self.w


def index(tmp_path, v, store):
    ix = R.RawIndex(v, tmp_path / "state" / "raw.sqlite", withheld=store)
    assert ix.update()["done"]
    return ix


def bodies(ix, *queries):
    return "\n".join(h["body"] for h in ix.search(list(queries), limit=20))


def test_the_index_never_stores_a_withheld_unit(tmp_path, notes):
    ix = index(tmp_path, notes, Store(locked_chat(notes)))
    con = sqlite3.connect(tmp_path / "state" / "raw.sqlite")
    stored = "\n".join(b for (b,) in con.execute("SELECT body FROM chunks"))
    assert "vexlorn" not in stored and "brindle ferry" in stored and "chat_id" not in stored
    assert ix.held() == 0
    assert "brindle ferry" in bodies(ix, "brindle ferry") and bodies(ix, "vexlorn") == ""


def test_a_unit_sealed_later_leaves_at_the_next_update_though_its_note_did_not_change(tmp_path, notes):
    store = Store()
    ix = index(tmp_path, notes, store)
    assert "vexlorn" in bodies(ix, "vexlorn")
    store.w = locked_chat(notes)
    assert ix.behind()
    st = ix.update()
    assert st["withheld"] == 2 and st["changed"] == 2 and not ix.behind()
    assert bodies(ix, "vexlorn") == "" and "brindle ferry" in bodies(ix, "brindle ferry")
    store.w = R.Withheld({})                          # undone: back at the next update
    ix.update()
    assert "vexlorn" in bodies(ix, "vexlorn")


def test_a_sealed_unit_does_not_come_back_when_its_note_grows_or_a_day_is_put_before_it(tmp_path, notes):
    ix = index(tmp_path, notes, Store(locked_chat(notes)))
    p = notes / CHAT_PATH
    write(notes, CHAT_PATH, CHAT + "\n**2026-03-03 08:00 · Ada Sample**\nAnd the brindle ferry tickets?\n")
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert ix.update()["changed"] == 1
    assert bodies(ix, "vexlorn") == "" and "tickets" in bodies(ix, "tickets")
    # a day before it: the sealed day is unit 2 now, found by its text's hash
    before = CHAT.replace("**2026-03-01 10:00", "**2026-02-27 08:00 · Ada Sample**\nEarly brindle note.\n\n**2026-03-01 10:00", 1)
    write(notes, CHAT_PATH, before)
    os.utime(p, (time.time() + 10, time.time() + 10))
    assert [u.day for u in R.note_units(CHAT_PATH, before)] == ["2026-02-27", "2026-03-01", "2026-03-02", ""]
    ix.update()
    assert bodies(ix, "vexlorn") == "" and "Early brindle" in bodies(ix, "Early brindle")


def later(p, n=5):
    os.utime(p, (time.time() + n, time.time() + n))


def every_reader(v, ix, w):
    """What the copy would serve now: the index's passages and every line of the vault's notes."""
    ix.update()
    view = VS.View(str(v), lambda: w)
    return bodies(ix, "vexlorn", "brindle ferry", "quarry") + "\n".join(view.read(p) for p in sorted(v.rglob("*")) if p.suffix == ".md")


def test_a_sealed_text_is_withheld_in_whatever_note_it_is_now(tmp_path, notes):
    w = locked_chat(notes)
    ix = index(tmp_path, notes, Store(w))
    assert "vexlorn" not in every_reader(notes, ix, w)
    write(notes, "Telegram/Ada Renamed/Ada Renamed.md", CHAT)                  # copied, under another name
    write(notes, "Notes/Pasted.md", DIARY)
    got = every_reader(notes, ix, w)
    assert "vexlorn" not in got and "brindle ferry" in got
    (notes / CHAT_PATH).unlink()                                                # now a rename
    got = every_reader(notes, ix, w)
    assert "vexlorn" not in got and "brindle ferry" in got


def test_a_note_whose_sealed_text_is_gone_is_withheld_whole(tmp_path, notes):
    """Moved and changed at once, its number and its text are both new: nobody has judged where it went."""
    w = locked_chat(notes)
    ix = index(tmp_path, notes, Store(w))
    p = write(notes, CHAT_PATH, CHAT.replace("**2026-03-01 10:00", "**2026-02-27 08:00 · Ada Sample**\nEarly.\n\n"
                                             "**2026-03-01 10:00", 1).replace("came back, call me", "came back: call"))
    later(p)
    got = every_reader(notes, ix, w)
    assert "vexlorn" not in got and "brindle ferry" not in got and "Early." not in got
    assert ix.held() == 0


def test_the_index_serves_nothing_while_it_holds_a_withheld_unit_or_cannot_tell(tmp_path, notes):
    store = Store()
    ix = index(tmp_path, notes, store)
    store.w = locked_chat(notes)                      # sealed; the index has not caught up yet
    assert ix.held() == 2
    assert ix.search(["brindle ferry"]) == [] and ix.search(["vexlorn"]) == []
    ix.update()
    assert ix.search(["brindle ferry"])
    store.down = True
    assert ix.search(["brindle ferry"]) == []
    assert ix.update().get("error")                   # and nothing is written while it cannot tell
    store.down = False
    assert ix.search(["brindle ferry"])


def test_without_withheld_the_index_serves_every_unit(tmp_path, notes):
    ix = R.RawIndex(notes, tmp_path / "raw.sqlite")
    ix.update()
    assert "vexlorn" in bodies(ix, "vexlorn") and not ix.behind() and ix.held() == 0


def test_an_index_of_the_older_layout_is_rebuilt(tmp_path, notes):
    db = tmp_path / "state" / "raw.sqlite"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES ('schema', '2');"
                      "CREATE TABLE chunks(id INTEGER PRIMARY KEY, path TEXT, day TEXT, body TEXT, keys TEXT);"
                      "INSERT INTO chunks(path, day, body) VALUES ('Diary/2026-03-05.md', '', 'old vexlorn row');")
    con.commit()
    con.close()
    ix = index(tmp_path, notes, Store(locked_chat(notes)))
    assert bodies(ix, "vexlorn") == "" and ix.held() == 0


# ── every other reader of the vault on a read-only copy ───────────────────────────────────────────────────────────
@pytest.fixture
def view(notes, monkeypatch):
    store = Store(locked_chat(notes))
    v = VS.View(str(notes), store)
    monkeypatch.setattr(VS, "VIEW", v)
    v.store = store
    return v


def test_the_view_blanks_the_lines_of_withheld_units_and_keeps_the_rest(notes, view):
    text = VS.read(notes / CHAT_PATH)
    assert "vexlorn" not in text and text.count("brindle ferry") == 2
    assert text.count("\n") == CHAT.count("\n")       # the lines are where they were: blank
    assert "**2026-03-02" not in text
    assert VS.read(notes / DIARY_PATH).strip() == ""


def test_the_view_serves_a_grep_match_only_on_an_open_line_the_note_still_holds(notes, view):
    lines = CHAT.split("\n")
    at = {ln: i for i, ln in enumerate(lines, 1)}
    locked = "The vexlorn scan results came back, call me."
    opened = "Shall we take the brindle ferry on Saturday?"
    p = str(notes / CHAT_PATH)
    assert list(view.served([(p, at[locked], locked), (p, at[opened], opened)])) == [(p, at[opened], opened)]
    assert list(view.served([(p, at[opened], opened + "\r")])) == [(p, at[opened], opened + "\r")]
    assert list(view.served([(p, at[opened], "a line the note no longer holds there")])) == []
    other = write(notes, "Notes/plain.md", "vexlorn is only a word here\n")
    assert list(view.served([(str(other), 1, "vexlorn is only a word here")])) == [(str(other), 1, "vexlorn is only a word here")]


def test_the_view_serves_nothing_of_a_note_when_it_cannot_tell(notes, view):
    p = notes / CHAT_PATH
    opened = "Shall we take the brindle ferry on Saturday?"
    view.store.down = True
    assert VS.read(p) == "" and list(view.served([(str(p), 8, opened)])) == []
    view.store.down = False
    p.write_bytes(CHAT.replace("\n\n", "\r\n\n", 1).encode())         # its units hold the same texts
    assert "brindle" in VS.read(p)
    p.write_bytes(CHAT.replace("> Telegram", "> \rTelegram").encode())   # grep would count its lines otherwise
    assert VS.read(p) == "" and list(view.served([(str(p), 8, opened)])) == []
    p.write_text(CHAT, encoding="utf-8")
    link = notes / "Telegram" / "Ada Sample" / "copy.md"
    link.symlink_to(p)                                            # the same note under a second name
    assert "vexlorn" not in VS.read(link) and "brindle" in VS.read(link)


def test_a_broad_search_holds_only_what_it_may_serve(notes, view, monkeypatch):
    """On a copy grep has no limit of its own on a note's matches: they are read one by one, and a note's kept up to
    the cap."""
    write(notes, "Notes/long.md", "The ferry again.\n" * 5000)
    held = []
    real = VS.View.served

    def served(self, matches):
        assert not isinstance(matches, (list, tuple))
        for m in real(self, matches):
            held.append(m)
            yield m
    monkeypatch.setattr(VS.View, "served", served)
    for got in (VS._grep_matches(notes, ["ferry"], 20), ask._grep(notes, ["ferry"])):
        assert sum(p.endswith("long.md") for p, _, _ in got) == VS._PER_FILE_CAP
    assert len(held) > 10000


def test_a_grep_out_of_time_gives_nothing(notes):
    out, rc = VS.grep_served(["sh", "-c", "printf 'a.md\\0001:x\\n'; exec sleep 30"], 0.3)
    assert rc < 0 and out == [("a.md", 1, "x")]             # a part of the matches, and that it is a part
    assert VS.grep_served(["sh", "-c", "exit 2"], 5) == ([], 2)


def test_a_link_out_of_the_vault_is_not_labelled_indexed_or_served_on_a_copy(tmp_path, notes, view):
    """contour-seal reads no such note, so it could never be locked away."""
    out = tmp_path / "outside.md"
    out.write_text("The zephyr ledger.\n", encoding="utf-8")
    links = [notes / "Notes" / n for n in ("out.md", "dangling.md")]
    links[0].parent.mkdir()
    links[0].symlink_to(out)
    links[1].symlink_to(notes / "Notes" / "nowhere.md")
    inside = notes / "Notes" / "inside.md"
    inside.symlink_to(notes / DIARY_PATH)
    assert VS.read(links[0]) == "" and "zephyr" not in VS.search(str(notes), ["zephyr"])
    assert set(R.own_files(notes)) == {CHAT_PATH, DIARY_PATH, "Notes/inside.md"}
    ix = index(tmp_path, notes, lambda: R.Withheld({}))
    assert ix.update()["done"] and not bodies(ix, "zephyr")
    assert set(contour_seal.find_texts(str(notes), {R.text_sha("x")})) == set()


def test_a_file_name_that_is_not_utf8_is_left_out_everywhere(tmp_path, notes, view):
    name = os.fsencode(notes / "Diary") + b"/caf\xe9.md"
    with open(name, "wb") as f:
        f.write(b"The zephyr ledger.\n")
    assert set(R.vault_files(notes)) == {CHAT_PATH, DIARY_PATH}
    assert VS.read(os.fsdecode(name)) == ""
    write_defs(tmp_path, {"telegram": [], "notes": []})
    label_job(tmp_path, notes).run()
    assert {k.rpartition("#")[0] for _, k in published(tmp_path)} == {DIARY_PATH}


GROUP_PATH = "Telegram/support/support.md"
GROUP = """---
tags: [telegram]
aliases: ["Vexlorn support group"]
chat_id: -42
---

# Vexlorn support group

> Telegram · group · 2 messages · oldest first

**2026-03-01 10:00 · Ada Sample**
Welcome all.

**2026-03-02 09:00 · Cleo Vance**
Thank you.
"""


def test_the_graphs_readers_of_the_vault_go_through_the_view(notes, view):
    """/graphs names a group by its note, says who wrote there, how close a mail domain's people are, and which
    recording a meeting is: none of it from a locked unit, and not from before a seal either."""
    import graphs_api as G
    write(notes, GROUP_PATH, GROUP)
    write(notes, "Gmail/lumen/group/t.md",
          "---\nparticipant_emails: [ada@vexlorn.example, cleo@vexlorn.example]\n---\n\n# Plans\n\n**2026-03-01 10:00 · Ada**\nHi.\n")
    meet = "Real Meetings/2026-03-01/10-00 Plans.md"
    write(notes, meet, "---\nmeeting_id: m1\ndate: 2026-03-01\ntime: 10:00\n---\n# Vexlorn plans\n\nAll of it.\n")
    titles, senders, mail = G.TelegramTitles(str(notes)), G.TelegramSenders(str(notes)), G.MailThreads(str(notes))
    graphs = G.Graphs.__new__(G.Graphs)
    graphs.vault_dir, graphs._meeting_ids = str(notes), None
    view.store.w = R.Withheld({}, "none")
    assert titles.get("42") == "Vexlorn support group"
    assert senders.all() == {"42": {"Ada Sample", "Cleo Vance"}} and senders.titles == {"42": "Vexlorn support group"}
    assert mail.pairs() == {"vexlorn.example": 1.0}
    assert graphs.meeting_ids() == {("2026-03-01", "10:00"): [("Vexlorn plans", "m1")]}
    view.store.w = R.Withheld(withheld_of(notes, f"{GROUP_PATH}#1").notes, "a day of it")
    assert titles.get("42") == "Vexlorn support group" and senders.all() == {"42": {"Ada Sample"}}
    view.store.w = R.Withheld(withheld_of(notes, f"{GROUP_PATH}#-1", "Gmail/lumen/group/t.md#-1", f"{meet}#0").notes, "tops")
    assert titles.get("42") is None
    assert senders.all() == {} and senders.titles == {}
    assert mail.pairs() == {}
    graphs._meeting_ids = None                        # as Graphs._cached drops it at a copy's new pass
    assert graphs.meeting_ids() == {}
    view.store.down = True
    assert titles.get("42") is None and senders.chats() == {} and mail.pairs() == {}


def test_lexicon_is_a_file_of_its_own(tmp_path):
    """draft-check's image takes lexicon.py without the rest of graph-tools, and does without its counts in silence when
    it cannot be imported (frontdesk/draftcheck.py, _stats)."""
    import shutil
    import subprocess
    import sys

    import lexicon
    shutil.copy(lexicon.__file__, tmp_path / "lexicon.py")
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(tmp_path)!r}); import lexicon"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_the_words_the_notes_use_are_counted_through_the_view(notes, view, monkeypatch):
    import lexicon
    view.store.w = R.Withheld({}, "none")
    for name in ("Embedder", "CalendarIndex", "TextIndex", "Graph"):          # server.py's lexicon, without its network
        monkeypatch.setattr(lexicon, name, lambda *a, **k: type("Off", (), {"refresh": lambda self: None})())
    assert ask.default_lexicon(str(notes)).corpus.reader is VS
    cs = ask.Asker(str(notes)).lex.corpus
    cs.build()
    assert "vexlorn" in cs.df and "brindle" in cs.df
    view.store.w = locked_chat(notes)
    assert cs.ensure() and _until(lambda: "vexlorn" not in cs.df)        # counted again after a seal
    assert "brindle" in cs.df


def _until(cond, seconds=10):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    return cond()


def test_the_view_serves_nothing_the_labeller_never_reads(notes, view, tmp_path):
    for rel in (".trash/old.md", "_trash/old.md", ".obsidian/x.md", "Gmail/_filtered/ad.md", "Notes/scan.txt"):
        p = write(notes, rel, "A quarry line nobody labelled.\n")
        assert VS.read(p) == "" and list(view.served([(str(p), 1, "A quarry line nobody labelled.")])) == [], rel
    assert "nobody labelled" not in VS.search(str(notes), ["quarry"])
    out = tmp_path / "outside.md"
    out.write_text("not in the vault\n")
    assert VS.read(out) == ""


def test_what_a_note_says_before_its_first_message_is_locked_by_its_own_label(notes, view):
    write(notes, MAIL_PATH, MAIL)
    view.store.w = withheld_of(notes, f"{MAIL_PATH}#1")
    text = VS.read(notes / MAIL_PATH)
    assert "Vexlorn clinic" not in text and "## Ferry tickets" in text and "cleo@vance.example" in text
    view.store.w = withheld_of(notes, f"{MAIL_PATH}#-1")
    text = VS.read(notes / MAIL_PATH)
    assert "cleo@vance.example" not in text and "# Cleo Vance" not in text and "## Ferry tickets" in text


def test_withheld_lines_do_not_use_up_a_notes_share_of_the_matches(notes, view, monkeypatch):
    many = "**2026-03-02 09:00 · Ada Sample**\n" + "vexlorn and the ferry\n" * 40
    write(notes, CHAT_PATH, many + "\n**2026-03-03 09:00 · Ada Sample**\n" + "The open ferry line.\n" * 40)
    view.store.w = withheld_of(notes, f"{CHAT_PATH}#0")
    got = VS._grep_matches(notes, ["ferry"], 20)
    assert len(got) == VS._PER_FILE_CAP and {t for _, _, t in got} == {"The open ferry line."}
    assert len(ask._grep(notes, ["ferry"])) == VS._PER_FILE_CAP
    monkeypatch.setattr(VS, "VIEW", None)
    assert len(VS._grep_matches(notes, ["ferry"], 20)) == VS._PER_FILE_CAP


def test_vault_search_bridge_and_ground_check_serve_no_withheld_line(notes, view, monkeypatch):
    out = VS.search(str(notes), ["vexlorn", "brindle"])
    assert "vexlorn" not in out and "brindle ferry" in out
    assert "Diary" not in out
    assert "appears in no note" in VS.bridge(str(notes), "vexlorn")
    assert "UNSUPPORTED" in VS.ground_check(str(notes), ["vexlorn scan"])
    assert "SUPPORTED — «brindle ferry»" in VS.ground_check(str(notes), ["brindle ferry"])
    monkeypatch.setattr(VS.shutil, "which", lambda _: None)      # no grep: the Python reader, through the view too
    out = VS.search(str(notes), ["vexlorn", "brindle"])
    assert "vexlorn" not in out and "brindle ferry" in out


def test_without_a_view_the_vault_is_read_as_it_is(notes, monkeypatch):
    monkeypatch.setattr(VS, "VIEW", None)
    assert "vexlorn" in VS.search(str(notes), ["vexlorn"]) and "vexlorn" in VS.read(notes / CHAT_PATH)


# ── ask: the raw-text index and every one of its readers of the vault ────────────────────────────────────────────
# One unit of each kind of note ask reads directly (tests/test_graphtools_ask.py's vault), locked: the question that
# reaches it, its text no answer may then hold, and what of the vault stays in the answer.
ASK_CASES = {
    "chat_lines": ("Telegram/Донат/Донат.md#0", "Сколько мы считали периметр сарая с Донатом?", None,
                   ["периметром 12 метров"], ["first message 2015-09-02"]),
    "gmail_hits": ("Gmail/lumen/Robin Quill/Robin Quill (2026).md#0", "What did I send to rquill@cinefolio.example?",
                   None, ["good to go", "Signed agreement"], ["Deck", "Intro Robin"]),
    "diary_hits": ("Дневник/19.02.03 22-15.md#0", "What about loneliness?", ["одиночество смотрителя"],
                   ["смотрителя маяка"], []),
    "calendar_hits": ("Calendar/2026/2026-10-03.md#0", "When did I fly to Cruz?", ["Lighthouse Pier", "Hotel Example"],
                      ["Lighthouse Pier", "Santa Cruz (ZZ 82)"], ["Hotel Example"]),
    "meetings": ("Real Meetings/2026-10-08/13-01 Lantern Foundation plans — Ian.md#0",
                 "What did Quartz decide about tooling?", ["Quartz", "tooling roadmap", "Настольные"],
                 ["tooling roadmap"], ["Настольные игры"]),
    "people_note": ("People/Донат.md#0", "Сколько мы считали периметр сарая с Донатом?", None,
                    ["держит пасеку", "[People/Донат.md]"], ["периметром 12 метров"]),
}


@pytest.mark.parametrize("case", sorted(ASK_CASES))
def test_ask_serves_no_withheld_unit_from_any_of_its_readers(asker, vault, monkeypatch, tmp_path, case):
    key, question, terms, locked, opened = ASK_CASES[case]
    monkeypatch.setattr(ask, "DIARY_DIRS", ("Дневник",))
    asker.raw = R.RawIndex(vault, tmp_path / "raw.sqlite")
    asker.raw.update()
    before = asker.ask(question, terms=terms)
    for words in locked + opened:                     # the vault as it is: the reader finds the text
        assert words in before, words
    w = withheld_of(vault, key)
    monkeypatch.setattr(VS, "VIEW", VS.View(str(vault), lambda: w))
    asker.raw = R.RawIndex(vault, tmp_path / "copy-raw.sqlite", withheld=lambda: w)
    asker.raw.update()
    after = asker.ask(question, terms=terms)
    for words in locked:
        assert words not in after, words
    for words in opened:
        assert words in after, words


def test_a_calendar_title_known_to_the_embeddings_is_served_only_while_its_note_shows_it(vault, monkeypatch):
    ix = calendar_index(vault)
    q = ix.embedder.embed(["When did I travel there"], "query")[0]
    assert any("Lighthouse Pier" in x for x in ask.calendar_hits(vault, [], [], [2026], cal_index=ix, qvec=q))
    w = withheld_of(vault, "Calendar/2026/2026-10-03.md#0")
    monkeypatch.setattr(VS, "VIEW", VS.View(str(vault), lambda: w))
    out = ask.calendar_hits(vault, [], [], [2026], cal_index=ix, qvec=q)
    assert not any("Lighthouse Pier" in x or "Santa Cruz" in x for x in out)


def test_the_meetings_read_before_a_seal_are_read_again_after_it(vault, monkeypatch):
    store = Store()
    monkeypatch.setattr(VS, "VIEW", VS.View(str(vault), store))
    mi = ask.MeetingIndex(vault)
    assert any(m.title.startswith("Lantern") for m in mi.load())
    store.w = withheld_of(vault, "Real Meetings/2026-10-08/13-01 Lantern Foundation plans — Ian.md#0")
    assert not any("roadmap" in " ".join(m.decisions) for m in mi.load())
    store.down = True
    assert mi.load() == []


@pytest.mark.parametrize("transcript", [False, True])
def test_a_meeting_whose_title_is_locked_is_not_listed_by_its_files_name(vault, monkeypatch, transcript):
    """Nor when the rest of it, a long transcript, is open."""
    rel = "Real Meetings/2026-10-08/13-01 Lantern Foundation plans — Ian.md"
    if transcript:
        write(vault, rel, R.read_note(vault / rel) + "\n" + "And so on about the weather.\n\n" * 300)
    us = R.note_units(rel, R.read_note(vault / rel))
    assert (len(us) > 1) is transcript
    w = withheld_of(vault, f"{rel}#0")
    mi = ask.MeetingIndex(vault)
    assert any(m.path == rel for m in mi.load())
    monkeypatch.setattr(VS, "VIEW", VS.View(str(vault), lambda: w))
    assert mi.load() and not any("Lantern" in m.title or "Lantern" in m.path for m in mi.load())


def test_a_meeting_with_an_open_title_is_listed_without_its_locked_decisions(vault, monkeypatch):
    rel = "Real Meetings/2026-10-08/13-01 Lantern Foundation plans — Ian.md"
    head, mark, rest = R.read_note(vault / rel).partition("## Decisions")
    assert mark
    write(vault, rel, head + "And so on about the weather.\n\n" * 300 + mark + rest)
    us = R.note_units(rel, R.read_note(vault / rel))
    n = next(u.n for u in us if mark in u.text)
    assert n > 0
    w = withheld_of(vault, f"{rel}#{n}")
    mi = ask.MeetingIndex(vault)
    assert next(m for m in mi.load() if m.path == rel).decisions
    monkeypatch.setattr(VS, "VIEW", VS.View(str(vault), lambda: w))
    assert next(m for m in mi.load() if m.path == rel).decisions == []


def test_the_memory_evidence_reads_no_withheld_unit_on_a_copy(tmp_path, notes, monkeypatch):
    """Its own reader of the index, beside graph-tools' one (memory-consolidate.sh)."""
    import engine
    import memory_evidence
    import people_link
    w = S.Writer(str(tmp_path / "circles" / "sealed"))
    key = stored_key(CHAT_PATH, 1, CHAT)
    w.put("unit", key, key.rpartition("#")[2], "p", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.publish()
    R.RawIndex(notes, tmp_path / "raw.sqlite").update()                 # an index from before the seal
    for k, v in {"VAULT_DIR": notes, "RAW_INDEX_DB": tmp_path / "raw.sqlite", "CIRCLES_DIR": tmp_path / "circles",
                 "GRAPH_READ_ONLY_COPY": "1"}.items():
        monkeypatch.setenv(k, str(v))
    got = []
    monkeypatch.setattr(engine, "from_env", lambda: type("E", (), {"driver": None}))
    monkeypatch.setattr(people_link, "from_env", lambda: None)
    monkeypatch.setattr(memory_evidence, "run", lambda d, raw, *a, **k: got.append(raw.search(["vexlorn"])) or {})
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert memory_evidence.main([]) == 0 and got == [[]]
    monkeypatch.setenv("GRAPH_READ_ONLY_COPY", "0")                     # the main instance: as before
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert memory_evidence.main([]) == 0 and got[1]


# ── the sealed store's units, as the copy withholds them ─────────────────────────────────────────────────────────
def test_the_gate_withholds_the_sealed_stores_units_by_their_text(tmp_path):
    d = tmp_path / "sealed"
    a, b, c = (R.text_sha(x) for x in "abc")
    w = S.Writer(str(d))
    w.put("unit", f"{CHAT_PATH}#{b}", b, "p", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.put("edge", "f-lock", "a", "b", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.publish()
    gate = SC.Gate(str(d), None)
    got = gate.units()
    assert got.notes == {CHAT_PATH: frozenset({b})}
    assert got.locked(CHAT_PATH, [(0, a), (1, b)]) == {1}
    assert got.locked(CHAT_PATH, [(0, a), (1, c), (2, b)]) == {2}        # moved down: where its text is
    assert got.locked(CHAT_PATH, [(0, a), (1, c), (-1, a)]) == {0, 1, -1}  # changed: the whole note
    assert got.locked(DIARY_PATH, [(0, a), (4, b)]) == {4}               # in another note
    w = S.Writer(str(d))
    w.drop("unit", f"{CHAT_PATH}#{b}")
    w.put("unit", f"{CHAT_PATH}#{c}", c, "p", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.publish()
    assert gate.units().digest != got.digest                              # one text for another is a change
    with pytest.raises(SC.NotClean):
        SC.Gate(str(tmp_path / "unmounted"), None).units()


def test_a_unit_changed_in_place_stays_withheld_in_the_index_and_the_view(tmp_path, notes, monkeypatch):
    w = locked_chat(notes)
    ix = index(tmp_path, notes, Store(w))
    write(notes, CHAT_PATH, CHAT.replace("The vexlorn scan results", "The vexlorn scan results, all of them,"))
    os.utime(notes / CHAT_PATH, (time.time() + 5, time.time() + 5))
    ix.update()
    assert bodies(ix, "vexlorn") == ""
    monkeypatch.setattr(VS, "VIEW", VS.View(str(notes), lambda: w))
    assert VS.read(notes / CHAT_PATH) == ""


def test_a_units_keyring_name_is_a_hash_of_its_key():
    ref = S.ref("unit", "People/" + "Very Long Name " * 30 + ".md#3")
    assert ref.startswith("unit:") and len(ref) == 69 and "People" not in ref
    assert S.ref("edge", "f-1") == "edge:f-1"


# ── contour-label: units, cut as the index cuts them ──────────────────────────────────────────────────────────────
A, LOCK = "ct_aaaaaaaa", "ct_lock0000"


def write_defs(tmp, floors):
    d = tmp / "circles" / "defs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "defs.json").write_text(json.dumps({"seq": 5, "floors": floors, "contours": [
        {"id": A, "name": "Errands", "version": 1, "created_seq": 1, "origin": "proposal"},
        {"id": LOCK, "name": "Clinic", "version": 1, "created_seq": 2, "origin": "proposal", "separate_storage": True}]}))


def label_sources():
    table = [("telegram", "Chats", lambda g, a: g.startswith("tg_"), 2),
             ("groups", "Groups", lambda g, a: g.startswith("tgchat_"), 2),
             ("notes", "Notes", lambda g, a: g.startswith("notes_"), None),
             ("other", "Everything else", lambda g, a: True, None)]
    catalog = [{"id": "telegram", "graph": ("telegram", "groups"), "vault": "Telegram", "how": "Backed up daily."},
               {"id": "calendar", "graph": (), "vault": "Calendar", "how": "Copied hourly."}]
    return L.Sources(table, catalog, set(), assistant_dirs=["Telegram/Bot"])


def label_job(tmp, notes, model=None, vault=True, episodes=()):
    return L.Job(FakeGraph(list(episodes), []), model or FakeModel(), label_sources(), circles=tmp / "circles",
                 state=tmp / "state", owner="Alex", workers=1, vault=notes if vault else None)


def published(tmp):
    con = C.open_snapshot(str(tmp / "circles" / "labels" / "labels.db"))
    return {(r["kind"], r["key"]): C.row_from(r) for r in con.execute("SELECT * FROM label")}


def test_contour_label_labels_units_as_the_index_cuts_them(tmp_path, notes):
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    m = FakeModel()
    label_job(tmp_path, notes, m).run()
    rows = published(tmp_path)
    want = {("unit", f"{rel}#{u.n}"): C.sha256(u.body) for rel in R.vault_files(notes)
            for u in R.note_units(rel, R.read_note(notes / rel))}
    assert {k: r.sha256 for k, r in rows.items()} == want
    assert rows[("unit", f"{CHAT_PATH}#1")].source == "groups+telegram"
    assert rows[("unit", f"{DIARY_PATH}#0")].source == "notes"
    sent = [r["user"] for r in m.requests if "<item>" in r["user"]]
    assert len(sent) == 4 and all(s.count("<item>") == 1 for s in sent)
    assert any("vexlorn scan" in s and "brindle" not in s for s in sent)     # one unit per call, as cut


def test_a_unit_of_several_sources_waits_for_every_floor_and_carries_them_all(tmp_path, notes):
    write_defs(tmp_path, {"telegram": [A], "notes": []})                      # groups: not confirmed
    m = FakeModel()
    label_job(tmp_path, notes, m).run()
    assert not any("brindle" in r["user"] for r in m.requests), "a Telegram unit is sent before every floor is there"
    assert set(published(tmp_path)) == {("unit", f"{DIARY_PATH}#0")}
    d = C.load_defs(str(tmp_path / "circles" / "defs" / "defs.json"))
    assert d.floor("groups+telegram") == (False, frozenset())
    write_defs(tmp_path, {"telegram": [A], "groups": [LOCK], "notes": []})
    d = C.load_defs(str(tmp_path / "circles" / "defs" / "defs.json"))
    assert d.floor("groups+telegram") == (True, frozenset({A, LOCK}))


def test_the_folder_says_a_notes_source():
    s = label_sources()
    assert s.of_path("Telegram/Bot/log.md") == "assistant"
    assert s.of_path("Telegram/Ada/Ada.md") == "groups+telegram"
    assert s.of_path("Calendar/2026/2026-01-01.md") == "calendar"
    assert s.of_path("Diary/x.md") == "notes" and s.of_path("Telegramme.md") == "notes"
    assert s.label("groups+telegram") == "Groups + Chats"


def test_floors_are_suggested_for_each_source_of_a_shared_folder(tmp_path, notes):
    write_defs(tmp_path, {})
    m = FakeModel()
    label_job(tmp_path, notes, m).run()
    req = [r["user"] for r in m.requests if "<sources>" in r["user"]][0]
    assert "- groups:" in req and "- telegram:" in req and "groups+telegram" not in req
    status = json.loads((tmp_path / "circles" / "labels" / "status.json").read_text())
    assert status["sources"]["telegram"]["units"] == 3 and "groups+telegram" not in status["sources"]


def test_an_unchanged_note_is_not_read_again_and_a_changed_one_is(tmp_path, notes, monkeypatch):
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    label_job(tmp_path, notes).run()
    read = []
    real = R.read_note
    monkeypatch.setattr(R, "read_note", lambda p: read.append(str(p)) or real(p))
    assert label_job(tmp_path, notes).run(force=True) is not None and read == []
    p = write(notes, DIARY_PATH, DIARY + "More about the brindle ferry.\n")
    os.utime(p, (time.time() + 5, time.time() + 5))
    m = FakeModel()
    label_job(tmp_path, notes, m).run()
    assert read == [str(p)] and any("More about" in r["user"] for r in m.requests)


class Failing(FakeModel):
    """A model that fails on every item with a word."""

    def __init__(self, word):
        super().__init__()
        self.word = word

    def call(self, system, user, schema, *a, **k):
        if "<item>" in user and self.word in user:
            raise RuntimeError("no answer")
        return super().call(system, user, schema, *a, **k)


def test_a_changed_unit_whose_label_failed_is_labelled_by_the_next_pass(tmp_path, notes):
    """Its old label is of its old text: the note is not skipped as one with nothing to do."""
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    label_job(tmp_path, notes).run()
    later(write(notes, DIARY_PATH, DIARY + "The zorbel quay.\n"))
    assert label_job(tmp_path, notes, Failing("zorbel")).run() is not None
    work = sqlite3.connect(tmp_path / "state" / "work.db")
    assert json.loads(work.execute("SELECT v FROM meta WHERE k = 'last_run'").fetchone()[0])["left"] == 1
    m = FakeModel()
    label_job(tmp_path, notes, m).run()
    assert any("zorbel" in r["user"] for r in m.requests)
    text = R.read_note(notes / DIARY_PATH)
    assert published(tmp_path)[("unit", f"{DIARY_PATH}#0")].sha256 == C.sha256(unit(DIARY_PATH, 0, text).body)


def test_a_renamed_note_is_a_change_for_the_quiet_check(tmp_path, notes):
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    label_job(tmp_path, notes).run()
    assert label_job(tmp_path, notes).run() is None
    (notes / DIARY_PATH).rename(notes / "Diary" / "renamed.md")
    assert label_job(tmp_path, notes).run() is not None
    assert ("unit", "Diary/renamed.md#0") in published(tmp_path)


def test_no_vault_mounted_keeps_the_units_labels(tmp_path, notes):
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    ep = [{"key": "e1", "g": "tg_101", "text": "Talked about errands for the weekend", "at": "2026-11-01T10:00:00Z"}]
    label_job(tmp_path, notes, episodes=ep).run()
    units = {k for k in published(tmp_path) if k[0] == "unit"}
    assert len(units) == 4 and ("episode", "e1") in published(tmp_path)
    label_job(tmp_path, notes, vault=False, episodes=ep).run(force=True)    # the pass drops what it did not see
    assert {k for k in published(tmp_path) if k[0] == "unit"} == units


# ── contour-seal: units of separate contours, sealed like any item ────────────────────────────────────────────────
def test_contour_seal_seals_the_units_of_a_separate_contour(setup, notes):  # noqa: F811
    cdir = setup["cdir"]
    from test_contour_seal import H, W
    us = R.note_units(CHAT_PATH, CHAT)
    con = sqlite3.connect(os.path.join(cdir, "labels", "labels.db"))
    for u, c in ((us[0], W), (us[1], H)):
        con.execute("INSERT INTO label VALUES ('unit', ?, ?, ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', '[]', 0, 1)",
                    (f"{CHAT_PATH}#{u.n}", C.sha256(u.body), json.dumps([[c, 0.9]]), json.dumps({H: 1, W: 1, "ct_money00": 1})))
    con.commit()
    con.close()
    s = contour_seal.Sealer(cdir, setup["graph"], setup["seal"], vault=str(notes))
    stats = s.run(delete=True)
    assert stats["sealed"] == 5 and stats["checked"] == 5
    rows = S.Reader(os.path.join(cdir, "sealed")).rows()
    key = stored_key(CHAT_PATH, 1, CHAT)
    assert [k for k in rows if k[0] == "unit"] == [("unit", key)]
    assert rows[("unit", key)]["sha256"] == R.text_sha(us[1].text)
    assert rows[("unit", key)]["state"] == "sealed"                   # never deleted: the vault is not changed
    raw = open(os.path.join(cdir, "sealed", "sealed.db"), "rb").read()
    assert b"vexlorn" not in raw
    opened = setup["export"].open([(S.ref("unit", key), rows[("unit", key)]["envelope"])])
    doc = json.loads(opened[S.ref("unit", key)])
    assert doc["text"] == us[1].body and doc["path"] == CHAT_PATH and doc["unit"] == 1 and doc["kind"] == "unit"
    assert (notes / CHAT_PATH).read_text(encoding="utf-8") == CHAT
    assert s.run()["kept"] == 1                                          # the unit (the rest left the graph)
    assert s.run(rewrap=True)["rewrapped"] == 5                          # its keyring name maps back to it


def test_a_unit_whose_text_changed_since_it_was_labelled_waits_for_the_labeller(setup, notes):  # noqa: F811
    cdir = setup["cdir"]
    from test_contour_seal import H
    con = sqlite3.connect(os.path.join(cdir, "labels", "labels.db"))
    con.execute("INSERT INTO label VALUES ('unit', ?, 'not-its-hash', ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', '[]', 0, 1)",
                (f"{CHAT_PATH}#1", json.dumps([[H, 0.9]]), json.dumps({H: 1})))
    con.execute("INSERT INTO label VALUES ('unit', ?, 'x', ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', '[]', 0, 1)",
                (f"{CHAT_PATH}#9", json.dumps([[H, 0.9]]), json.dumps({H: 1})))
    con.commit()
    con.close()
    stats = contour_seal.Sealer(cdir, setup["graph"], setup["seal"], vault=str(notes)).run()
    assert stats["sealed"] == 4 and stats["gone"] == 1
    assert not [k for k in S.Reader(os.path.join(cdir, "sealed")).rows() if k[0] == "unit"]


def _unit_label(cdir, key, text, contour):
    from test_contour_seal import H, W
    con = sqlite3.connect(os.path.join(cdir, "labels", "labels.db"))
    con.execute("INSERT OR REPLACE INTO label VALUES ('unit', ?, ?, ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', '[]', 0, 1)",
                (key, C.sha256(text), json.dumps([[contour, 0.9]]), json.dumps({H: 1, W: 1, "ct_money00": 1})))
    con.commit()
    con.close()


def _label_note(cdir, path, text, contours):
    for u in R.note_units(path, text):
        _unit_label(cdir, f"{path}#{u.n}", u.body, contours[u.n])


@pytest.fixture
def sealer(setup, notes):  # noqa: F811
    """contour-seal over the notes, the chat's second day sealed."""
    from test_contour_seal import H, W
    cdir = setup["cdir"]
    _label_note(cdir, CHAT_PATH, CHAT, {0: W, 1: H, R.TOP: W})
    s = contour_seal.Sealer(cdir, setup["graph"], setup["seal"], vault=str(notes))
    s.run()
    s.cdir = cdir
    s.units = lambda: {k[1]: r["contours"] for k, r in S.Reader(os.path.join(cdir, "sealed")).rows().items() if k[0] == "unit"}
    return s                                          # the chat's second day is sealed (test_contour_seal_seals_…)


def test_a_sealed_unit_whose_text_is_gone_is_released_once_its_whole_note_is_labelled(sealer, setup, notes):  # noqa: F811
    from test_contour_seal import W
    was = sealer.units()
    # the owner rewrote that day: its sealed text is in no unit now, and the labeller has not seen the new one
    changed = CHAT.replace("The vexlorn scan results came back, call me.", "Lunch on the pier?")
    write(notes, CHAT_PATH, changed)
    assert sealer.run()["released"] == 0 and sealer.units() == was
    gone = contour_seal.Sealer(sealer.cdir, setup["graph"], setup["seal"], vault=str(notes / "none"))
    assert gone.run()["released"] == 0 and sealer.units() == was
    _label_note(sealer.cdir, CHAT_PATH, changed, {0: W, 1: W, R.TOP: W})
    assert sealer.run()["released"] == 1 and sealer.units() == {}


def test_sealing_a_new_unit_keeps_the_seal_of_the_one_that_had_its_number(sealer, notes):
    """A day put before it: the sealed day is number 2 now, not labelled there yet, and number 1 is separate too."""
    from test_contour_seal import H, W
    grown = CHAT.replace("**2026-03-02 09:00", "**2026-03-01 23:00 · Ada Sample**\nOne more.\n\n**2026-03-02 09:00", 1)
    grown = grown.replace("**2026-03-01 10:00", "**2026-02-27 08:00 · Ada Sample**\nEarly.\n\n**2026-03-01 10:00", 1)
    write(notes, CHAT_PATH, grown)
    assert "vexlorn" in unit(CHAT_PATH, 2, grown).text
    _unit_label(sealer.cdir, f"{CHAT_PATH}#0", unit(CHAT_PATH, 0, grown).body, W)
    _unit_label(sealer.cdir, f"{CHAT_PATH}#1", unit(CHAT_PATH, 1, grown).body, H)
    sealer.run()
    assert set(sealer.units()) == {stored_key(CHAT_PATH, 1, grown), stored_key(CHAT_PATH, 2, grown)}
    w = SC.Gate(os.path.join(sealer.cdir, "sealed"), None).units()
    assert "vexlorn" not in VS.View(str(notes), lambda: w).read(notes / CHAT_PATH)


def test_a_sealed_text_moved_to_another_note_stays_sealed_there(sealer, notes):
    """Cut from the chat and pasted into a note, under whatever label it gets there; the chat is then served again."""
    from test_contour_seal import H, W
    moved = unit(CHAT_PATH, 1, CHAT).text
    rest = CHAT.replace(moved, "")
    write(notes, CHAT_PATH, rest)
    to = "Notes/Clip.md"
    write(notes, to, moved + "\n")
    assert sealer.run()["released"] == 0                                # the chat is not labelled as it is now
    _label_note(sealer.cdir, CHAT_PATH, rest, {0: W, R.TOP: W})
    _label_note(sealer.cdir, to, moved, {0: W})                         # the labeller is of another mind this time
    stats = sealer.run()
    assert stats["released"] == 1 and stats["sealed"] == stats["checked"] == 1
    assert sealer.units() == {stored_key(to, 0, moved): [H]}
    assert sealer.run()["sealed"] == 0 and set(sealer.units()) == {stored_key(to, 0, moved)}
    w = SC.Gate(os.path.join(sealer.cdir, "sealed"), None).units()
    v = VS.View(str(notes), lambda: w)
    assert v.read(notes / to).strip() == "" and "brindle ferry" in v.read(notes / CHAT_PATH)


def test_a_note_that_is_gone_keeps_its_sealed_units_unless_their_text_is_elsewhere(sealer, notes):
    was = sealer.units()
    (notes / CHAT_PATH).unlink()
    assert sealer.run()["released"] == 0 and sealer.units() == was
    to = "Telegram/Ada Renamed/Ada Renamed.md"
    write(notes, to, CHAT)
    assert sealer.run()["released"] == 1 and set(sealer.units()) == {stored_key(to, 1, CHAT)}


def test_a_note_that_could_not_be_read_for_a_moment_keeps_its_sealed_units(sealer, notes, monkeypatch):
    """A sync that deletes a note and makes it again while the pass runs: the text is found where it always was."""
    real, calls = contour_seal.note_units, []

    def units(v, p):
        calls.append(p)
        return None if p == CHAT_PATH and calls.count(p) <= 2 else real(v, p)
    was = sealer.units()
    monkeypatch.setattr(contour_seal, "note_units", units)
    assert sealer.run()["released"] == 0 and calls.count(CHAT_PATH) > 2
    assert sealer.units() == was == {stored_key(CHAT_PATH, 1, CHAT): was[stored_key(CHAT_PATH, 1, CHAT)]}


def test_an_emptied_note_keeps_its_sealed_units(sealer, notes):
    """It may be being written: the text comes back a moment later."""
    was = sealer.units()
    write(notes, CHAT_PATH, "")
    assert sealer.run()["released"] == 0 and sealer.units() == was != {}


def test_a_link_to_nothing_does_not_keep_a_sealed_unit_for_good(sealer, notes):
    from test_contour_seal import W
    (notes / "Notes").mkdir()
    (notes / "Notes" / "dangling.md").symlink_to(notes / "Notes" / "nowhere.md")
    changed = CHAT.replace("The vexlorn scan results came back, call me.", "Lunch on the pier?")
    write(notes, CHAT_PATH, changed)
    _label_note(sealer.cdir, CHAT_PATH, changed, {0: W, 1: W, R.TOP: W})
    assert sealer.run()["released"] == 1 and sealer.units() == {}


def test_a_moved_text_whose_contour_is_not_separate_any_more_is_let_go_once_it_is_labelled_there(sealer, notes):
    from test_contour_seal import W
    moved = unit(CHAT_PATH, 1, CHAT).text
    rest = CHAT.replace(moved, "")
    to = "Notes/Clip.md"
    write(notes, CHAT_PATH, rest)
    write(notes, to, moved + "\n")
    defs = os.path.join(sealer.cdir, "defs", "defs.json")
    with open(defs, encoding="utf-8") as f:
        d = json.load(f)
    for c in d["contours"]:
        c["separate_storage"] = False
    with open(defs, "w", encoding="utf-8") as f:
        json.dump(d, f)
    _label_note(sealer.cdir, CHAT_PATH, rest, {0: W, R.TOP: W})
    was = sealer.units()
    assert sealer.run()["released"] == 0 and sealer.units() == was                # nobody has judged it there yet
    _label_note(sealer.cdir, to, moved + "\n", {u.n: W for u in R.note_units(to, moved + "\n")})
    assert sealer.run()["released"] == 1 and sealer.units() == {}                  # else the chat stays blank for good


def test_nothing_is_released_while_a_note_cannot_be_read(sealer, notes, monkeypatch):
    from test_contour_seal import W
    changed = CHAT.replace("The vexlorn scan results came back, call me.", "Lunch on the pier?")
    write(notes, CHAT_PATH, changed)
    _label_note(sealer.cdir, CHAT_PATH, changed, {0: W, 1: W, R.TOP: W})
    real = contour_seal.note_units
    monkeypatch.setattr(contour_seal, "note_units", lambda v, p: None if p == DIARY_PATH else real(v, p))
    assert sealer.run()["released"] == 0 and sealer.units()


def test_the_owners_review_counts_no_unit(tmp_path, notes):
    """He can read and correct facts and conversations there; a unit would be an item he never sees."""
    import circles_api
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    label_job(tmp_path, notes, episodes=[{"key": "e1", "g": "tg_101", "text": "Errands", "at": "2026-11-01T10:00:00Z"}]).run()
    assert any(k[0] == "unit" for k in published(tmp_path))
    api = circles_api.CirclesApi(str(tmp_path / "circles"), None)
    assert set(api.rows()) == {("episode", "e1")}


def test_units_are_read_from_the_vault_only():
    assert contour_seal.fetch_units("/nonexistent", ["../../etc/passwd#0"]) == {}
    assert contour_seal.fetch_units(None, ["a.md#0"]) == {}
