# SPDX-License-Identifier: AGPL-3.0-only
"""Raw-text units of the owner's locked-away contours (docs/CIRCLES.md §5.2, §5.3, §11): contour-label labels them as
graph-tools/rawindex.py cuts them, contour-seal seals them, and a read-only copy (the experimental instance) neither
indexes nor serves them: not from the raw-text index (rawindex.Withheld), not from any other reader of the vault
(vault_search.View). One test per rule, on invented notes. The same through graph-tools' real app and tools over a
scratch Memgraph: tests/test_sealed_units_routes.py."""
from __future__ import annotations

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


def withheld_of(v, *keys) -> R.Withheld:
    """The sealed store's units, as contour-seal leaves them: each key with the hash of its text then."""
    rows = {}
    for key in keys:
        path, _, n = key.rpartition("#")
        u = R.note_units(path, R.read_note(v / path))[int(n)]
        rows[("unit", key)] = {"sha256": C.sha256(u.body)}
    return SC.withheld(rows)


def locked_chat(v):
    return withheld_of(v, f"{CHAT_PATH}#1", f"{DIARY_PATH}#0")


# ── cutting: the index's own code, and where each unit is ─────────────────────────────────────────────────────────
def test_a_unit_knows_its_number_and_every_place_its_text_comes_from():
    us = R.note_units(CHAT_PATH, CHAT)
    assert [(u.n, u.day) for u in us] == [(0, "2026-03-01"), (1, "2026-03-02")]
    assert R.units(CHAT_PATH, CHAT) == [(u.day, u.body) for u in us]
    for u in us:                                      # its text, after its header line, is exactly those places
        assert "".join(CHAT[a:b] for a, b in u.at) == u.body.partition("\n")[2]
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
    assert "vexlorn" not in stored and "brindle ferry" in stored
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
    assert [u.day for u in R.note_units(CHAT_PATH, before)] == ["2026-02-27", "2026-03-01", "2026-03-02"]
    ix.update()
    assert bodies(ix, "vexlorn") == "" and "Early brindle" in bodies(ix, "Early brindle")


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
    assert view.served([(p, at[locked], locked), (p, at[opened], opened)]) == [(p, at[opened], opened)]
    assert view.served([(p, at[opened], opened + "\r")]) == [(p, at[opened], opened + "\r")]
    assert view.served([(p, at[opened], "a line the note no longer holds there")]) == []
    other = write(notes, "Notes/plain.md", "vexlorn is only a word here\n")
    assert view.served([(str(other), 1, "vexlorn is only a word here")]) == [(str(other), 1, "vexlorn is only a word here")]


def test_the_view_serves_nothing_of_a_note_when_it_cannot_tell(notes, view):
    p = notes / CHAT_PATH
    opened = "Shall we take the brindle ferry on Saturday?"
    view.store.down = True
    assert VS.read(p) == "" and view.served([(str(p), 8, opened)]) == []
    view.store.down = False
    p.write_bytes(CHAT.replace("\n", "\r", 3).encode())          # grep would count its lines otherwise
    assert VS.read(p) == "" and view.served([(str(p), 8, opened)]) == []
    p.write_text(CHAT, encoding="utf-8")
    link = notes / "Telegram" / "Ada Sample" / "copy.md"
    link.symlink_to(p)                                            # the same note under a second name
    assert VS.read(link) == "" and "brindle" in VS.read(p)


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
                   None, ["good to go"], ["Signed agreement", "Intro Robin"]),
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


# ── the sealed store's units, as the copy withholds them ─────────────────────────────────────────────────────────
def test_the_gate_withholds_the_sealed_stores_units_by_their_text_else_their_number(tmp_path):
    d = tmp_path / "sealed"
    w = S.Writer(str(d))
    w.put("unit", f"{CHAT_PATH}#1", "sha-of-it", "p", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.put("edge", "f-lock", "a", "b", ["ct_lock"], {}, b"{}", "sealed", 1)
    w.publish()
    got = SC.Gate(str(d), None).units()
    assert got.notes == {CHAT_PATH: frozenset({(1, "sha-of-it")})}
    assert got.locked(CHAT_PATH, [(0, "a"), (1, "b")]) == {1}                     # changed in place: its number
    assert got.locked(CHAT_PATH, [(0, "a"), (1, "b"), (2, "sha-of-it")]) == {2}   # moved down: its text
    assert got.locked(DIARY_PATH, [(1, "sha-of-it")]) == set()
    with pytest.raises(SC.NotClean):
        SC.Gate(str(tmp_path / "unmounted"), None).units()


def test_a_unit_changed_in_place_stays_withheld_in_the_index_and_the_view(tmp_path, notes, monkeypatch):
    w = locked_chat(notes)
    ix = index(tmp_path, notes, Store(w))
    write(notes, CHAT_PATH, CHAT.replace("The vexlorn scan results", "The vexlorn scan results, all of them,"))
    os.utime(notes / CHAT_PATH, (time.time() + 5, time.time() + 5))
    ix.update()
    assert bodies(ix, "vexlorn") == "" and "brindle ferry" in bodies(ix, "brindle ferry")
    monkeypatch.setattr(VS, "VIEW", VS.View(str(notes), lambda: w))
    assert "vexlorn" not in VS.read(notes / CHAT_PATH) and "brindle ferry" in VS.read(notes / CHAT_PATH)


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
    assert len(sent) == 3 and all(s.count("<item>") == 1 for s in sent)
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
    assert status["sources"]["telegram"]["units"] == 2 and "groups+telegram" not in status["sources"]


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


def test_no_vault_mounted_keeps_the_units_labels(tmp_path, notes):
    write_defs(tmp_path, {"telegram": [], "groups": [], "notes": []})
    ep = [{"key": "e1", "g": "tg_101", "text": "Talked about errands for the weekend", "at": "2026-11-01T10:00:00Z"}]
    label_job(tmp_path, notes, episodes=ep).run()
    units = {k for k in published(tmp_path) if k[0] == "unit"}
    assert len(units) == 3 and ("episode", "e1") in published(tmp_path)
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
    assert rows[("unit", f"{CHAT_PATH}#1")]["sha256"] == C.sha256(us[1].body)
    assert rows[("unit", f"{CHAT_PATH}#1")]["state"] == "sealed"      # never deleted: the vault is not changed
    assert ("unit", f"{CHAT_PATH}#0") not in rows
    raw = open(os.path.join(cdir, "sealed", "sealed.db"), "rb").read()
    assert b"vexlorn" not in raw
    opened = setup["export"].open([(S.ref("unit", f"{CHAT_PATH}#1"), rows[("unit", f"{CHAT_PATH}#1")]["envelope"])])
    doc = json.loads(opened[S.ref("unit", f"{CHAT_PATH}#1")])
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


def test_a_sealed_unit_whose_text_is_gone_is_released_once_its_number_is_labelled_open(setup, notes):  # noqa: F811
    from test_contour_seal import H, W
    cdir, key = setup["cdir"], f"{CHAT_PATH}#1"
    _unit_label(cdir, key, R.note_units(CHAT_PATH, CHAT)[1].body, H)
    s = contour_seal.Sealer(cdir, setup["graph"], setup["seal"], vault=str(notes))
    s.run()
    units = lambda: {k for k in S.Reader(os.path.join(cdir, "sealed")).rows() if k[0] == "unit"}   # noqa: E731
    assert units() == {("unit", key)}
    # the owner rewrote that day: its sealed text is in no unit now, and the labeller has not seen the new one
    changed = CHAT.replace("The vexlorn scan results came back, call me.", "Lunch on the pier?")
    write(notes, CHAT_PATH, changed)
    assert s.run()["released"] == 0 and units() == {("unit", key)}
    assert contour_seal.Sealer(cdir, setup["graph"], setup["seal"], vault=str(notes / "none")).run()["released"] == 0
    _unit_label(cdir, key, R.note_units(CHAT_PATH, CHAT)[1].body, W)   # the old text open: says nothing of the new
    assert s.run()["released"] == 0 and units() == {("unit", key)}
    _unit_label(cdir, key, R.note_units(CHAT_PATH, changed)[1].body, W)        # labelled: open
    assert s.run()["released"] == 1 and units() == set()


def test_units_are_read_from_the_vault_only():
    assert contour_seal.fetch_units("/nonexistent", ["../../etc/passwd#0"]) == {}
    assert contour_seal.fetch_units(None, ["a.md#0"]) == {}
