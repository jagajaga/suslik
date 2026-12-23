# SPDX-License-Identifier: AGPL-3.0-only
"""The WhatsApp feeder (graphiti-feeder/whatsapp_feeder.py): vault WhatsApp notes -> Graphiti.

- 1:1 chats land in wa_<phone>; the partner is named as in their Telegram chat when the people registry ties the
  phone to a Telegram id in the roster.
- Groups land in wachat_<id>, only with at most 25 members; a bigger group, or one whose size the backup does not
  know, is left out and named in the log (owner).
- Newest month first; --max-episodes / --max-cost cap a run without splitting a day; the rest of a day ingested
  while it was going comes back as a "(cont.)" episode.
"""
import json
import sqlite3

import whatsapp_feeder as W

ME = "Owner Example"
ENV_BASE = {"FEEDER_SELF_NAME": ME}


def _note(root, folder, name, chat_id, kind, blocks):
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(f"**{ts} · {who}**  \n{text}\n\n" for ts, who, text in blocks)
    (d / f"{folder}.md").write_text(
        f'---\ntags: [whatsapp]\naliases: ["{name}"]\nchat_id: {chat_id}\n---\n\n# {name}\n\n'
        f"> WhatsApp · {kind} · {len(blocks)} messages · oldest first\n\n{body}", encoding="utf-8")


META = {
    "groups": {"111-222": {"members": 3, "subject": "Dacha"}, "333-444": {"members": 40, "subject": "Flood"}},
    "phones": {"79990001122": {"name": "Ilya Bobrikov", "tg": "100000776", "person": "p_aaaaaa"},
               "79005550171": {"name": "Anna Petrova", "tg": None, "person": "p_bbbbbb"}},
}


def _setup(tmp_path, meta=META):
    wa = tmp_path / "wa"
    _note(wa, "Ilya", "Илюха", "79990001122", "private", [
        ("2026-10-02 10:00", "Илюха", "встречаемся в субботу на даче"),
        ("2026-10-02 10:05", ME, "да, приеду с детьми к обеду"),
        ("2026-11-05 09:00", "Илюха", "купил новую лодку для рыбалки"),
    ])
    _note(wa, "Dacha", "Dacha", "111-222", "group", [
        ("2026-09-10 12:00", "79005550171", "кто привезёт уголь для мангала"),
        ("2026-09-10 12:30", ME, "я привезу два мешка угля"),
    ])
    _note(wa, "Flood", "Flood", "333-444", "group", [("2026-11-01 08:00", "Someone", "big group chatter here")])
    _note(wa, "Mystery", "Mystery", "555-666", "group", [("2026-11-01 08:00", "Someone", "unknown size group")])
    (tmp_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    env = dict(ENV_BASE, WHATSAPP_DIR=str(wa), WA_STATE_FILE=str(tmp_path / "state.json"),
               WA_META=str(tmp_path / "meta.json"))
    return wa, env


class FakeSink:
    def __init__(self):
        self.calls = []

    def add(self, name, body, source_description, reference_time, group_id):
        self.calls.append({"name": name, "body": body, "sd": source_description, "group_id": group_id})

    def close(self):
        pass


def test_dms_and_small_groups_go_in_their_own_namespaces_and_big_or_unknown_groups_stay_out(tmp_path, capsys):
    _, env = _setup(tmp_path)
    sink = FakeSink()
    assert W.main(["--all"], env=env, sink=sink) == 0
    by_ns = {}
    for c in sink.calls:
        by_ns.setdefault(c["group_id"], []).append(c)
    assert set(by_ns) == {"wa_79990001122", "wachat_111-222"}
    dm = by_ns["wa_79990001122"][0]
    # named as in his Telegram chat (roster via the registry), not the WhatsApp contact name
    assert "Ilya Bobrikov (#100000776): купил" in dm["body"]
    assert "Participants in this 1:1 chat: Ilya Bobrikov (#100000776), Owner Example (#me)" in dm["sd"]
    group = by_ns["wachat_111-222"][0]
    # a member WhatsApp shows only as a number gets the registry's name
    assert "Anna Petrova (#+79005550171): кто привезёт" in group["body"]
    assert f"{ME} (#me): я привезу" in group["body"]
    out = capsys.readouterr().out
    assert "2 group(s) left out (over 25 members or size unknown): Flood (40), Mystery (unknown)" in out


def test_newest_month_goes_first(tmp_path):
    _, env = _setup(tmp_path)
    sink = FakeSink()
    W.main(["--all"], env=env, sink=sink)
    days = [c["name"].rsplit(" · ", 1)[1] for c in sink.calls]
    assert days == ["2026-11-05", "2026-10-02", "2026-09-10"]
    assert sink.calls[0]["name"] == "WhatsApp · Илюха · 2026-11-05"


def test_rerun_sends_nothing_and_a_day_that_grew_sends_only_the_rest(tmp_path):
    wa, env = _setup(tmp_path)
    W.main(["--all"], env=env, sink=FakeSink())
    again = FakeSink()
    W.main(["--all"], env=env, sink=again)
    assert again.calls == []
    note = wa / "Ilya" / "Ilya.md"
    note.write_text(note.read_text(encoding="utf-8") + "**2026-11-05 21:00 · Илюха**  \nпоймал щуку на пять кило\n",
                    encoding="utf-8")
    rest = FakeSink()
    W.main(["--all"], env=env, sink=rest)
    assert [c["name"] for c in rest.calls] == ["WhatsApp · Илюха · 2026-11-05 (cont.)"]
    assert "щуку" in rest.calls[0]["body"] and "лодку" not in rest.calls[0]["body"]


def test_cost_guards_cap_the_run_and_the_next_run_continues(tmp_path, capsys):
    _, env = _setup(tmp_path)
    first = FakeSink()
    assert W.main(["--all", "--max-episodes", "1"], env=env, sink=first) == 0
    assert len(first.calls) == 1 and "cost guard reached" in capsys.readouterr().out
    second = FakeSink()
    assert W.main(["--all", "--max-cost", "0.03"], env=env, sink=second) == 0   # one episode at $0.02
    assert len(second.calls) == 1
    third = FakeSink()
    W.main(["--all"], env=env, sink=third)
    assert len(third.calls) == 1
    assert {c["name"] for c in first.calls + second.calls + third.calls} == {
        "WhatsApp · Илюха · 2026-11-05", "WhatsApp · Илюха · 2026-10-02", "WhatsApp · Dacha · 2026-09-10"}


def test_a_cap_never_sends_half_a_day(tmp_path):
    wa, env = _setup(tmp_path)
    env["FEEDER_MAX_MSGS"] = "1"                      # 2026-10-02 becomes two chunks
    sink = FakeSink()
    W.main(["--all", "--max-episodes", "2"], env=env, sink=sink)
    assert [c["name"] for c in sink.calls] == ["WhatsApp · Илюха · 2026-11-05"]


def test_dry_run_counts_and_prices_and_sends_nothing(tmp_path, capsys):
    _, env = _setup(tmp_path)
    sink = FakeSink()
    assert W.main(["--all", "--dry-run"], env=env, sink=sink) == 0
    out = capsys.readouterr().out
    assert sink.calls == []
    assert "done: 3 episode(s) (dry-run), estimated $0.06 at $0.02/episode" in out
    assert "2026-11: 1 episode(s)" in out and "1:1 chats 2, groups 1" in out


def test_dry_run_says_what_is_in_the_graph_already(tmp_path, capsys):
    _, env = _setup(tmp_path)
    W.main(["--all", "--dry-run"], env=env, sink=FakeSink())
    assert "already: 0 episode(s) in the graph" in capsys.readouterr().out
    W.main(["--all", "--max-episodes", "1"], env=env, sink=FakeSink())
    capsys.readouterr()
    W.main(["--all", "--dry-run"], env=env, sink=FakeSink())
    out = capsys.readouterr().out
    assert "already: 1 episode(s) in the graph" in out and "done: 2 episode(s) (dry-run)" in out


def test_dry_run_prices_only_what_reaches_the_llm(tmp_path, capsys):
    wa, env = _setup(tmp_path)
    _note(wa, "Ok", "Ok", "79990009999", "private", [("2026-11-07 10:00", "Ok", "ok")])
    env["FEEDER_FASTPATH"] = "1"
    W.main(["--all", "--dry-run"], env=env, sink=FakeSink())
    out = capsys.readouterr().out
    # short days (under 8 substantive words) never reach the LLM: 3 of the 4 here
    assert "3 of them low-content (skipped without the LLM): ~$0.02 to the LLM" in out


def test_without_meta_nothing_runs(tmp_path, capsys):
    _, env = _setup(tmp_path)
    env["WA_META"] = str(tmp_path / "missing.json")
    assert W.main(["--all"], env=env, sink=FakeSink()) == 2
    assert "--write-meta" in capsys.readouterr().err


def test_group_sizes_take_the_largest_known_count_and_none_when_unknown(tmp_path):
    db = tmp_path / "msgstore.db"
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE jid (_id INTEGER PRIMARY KEY, user TEXT, server TEXT, raw_string TEXT);
        CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, subject TEXT, group_member_count INTEGER);
        CREATE TABLE group_participant_user (_id INTEGER PRIMARY KEY, group_jid_row_id INTEGER, user_jid_row_id INTEGER);
        CREATE TABLE group_participants (_id INTEGER PRIMARY KEY, gjid TEXT, jid TEXT);
        INSERT INTO jid VALUES (1, '111-222', 'g.us', '111-222@g.us'), (2, '120363', 'g.us', '120363@g.us'),
                               (3, '555', 'g.us', '555@g.us'), (4, '7999', 's.whatsapp.net', '7999@s.whatsapp.net');
        INSERT INTO chat VALUES (1, 1, 'Dacha', -1), (2, 2, 'Big', 40), (3, 3, 'Left', -1), (4, 4, NULL, NULL);
        INSERT INTO group_participant_user (group_jid_row_id, user_jid_row_id) VALUES (1, 4), (1, 5), (1, 6), (2, 4);
        INSERT INTO group_participants (gjid, jid) VALUES ('111-222@g.us', 'a'), ('111-222@g.us', 'b'),
            ('111-222@g.us', 'c'), ('111-222@g.us', 'd'), ('111-222@g.us', 'e');
    """)
    c.commit()
    c.close()
    sizes = W.group_sizes(db)
    assert sizes == {"111-222": {"members": 5, "subject": "Dacha"}, "120363": {"members": 40, "subject": "Big"},
                     "555": {"members": None, "subject": "Left"}}


def test_phone_people_follow_merges_and_prefer_the_roster_name(tmp_path):
    db = tmp_path / "people.db"
    c = sqlite3.connect(db)
    c.executescript("""
        CREATE TABLE person (id TEXT PRIMARY KEY, display_name TEXT, status TEXT, merged_into TEXT);
        CREATE TABLE identifier (kind TEXT, value TEXT, person_id TEXT, PRIMARY KEY (kind, value));
        INSERT INTO person VALUES ('p_1', 'Илья', 'active', NULL), ('p_2', 'Илья старый', 'merged', 'p_1'),
                                  ('p_3', 'Anna Petrova', 'active', NULL);
        INSERT INTO identifier VALUES ('phone', '89990001122', 'p_2'), ('tg', '100000776', 'p_1'),
                                      ('phone', '+7 900 555-01-71', 'p_3');
    """)
    c.commit()
    c.close()
    roster = {"100000776": {"canonical": "Ilya Bobrikov"}}
    assert W.phone_people(db, roster) == {
        "79990001122": {"name": "Ilya Bobrikov", "tg": "100000776", "person": "p_1"},
        "79005550171": {"name": "Anna Petrova", "tg": None, "person": "p_3"},
    }


def test_another_number_keeps_its_own_watermark_names_its_episodes_and_a_shared_group_goes_once(tmp_path):
    wa, env = _setup(tmp_path)
    other = wa / "+15550100143"
    _note(other, "Ilya", "Илюха", "79990001122", "private", [("2026-11-05 12:00", "Илюха", "это с рабочего номера")])
    _note(other, "Dacha", "Dacha", "111-222", "group", [("2026-09-10 12:00", "79005550171", "кто привезёт уголь")])
    sink = FakeSink()
    assert W.main(["--all"], env=env, sink=sink) == 0
    names = [c["name"] for c in sink.calls]
    # same day, same partner: both numbers' chats are sent (separate watermarks), in the partner's one namespace
    assert "WhatsApp · Илюха · 2026-11-05" in names and "WhatsApp +15550100143 · Илюха · 2026-11-05" in names
    assert {c["group_id"] for c in sink.calls if "+15550100143" in c["name"]} == {"wa_79990001122"}
    assert sum(1 for n in names if "Dacha" in n) == 1                    # the group is fed once, from the primary
    again = FakeSink()
    W.main(["--all"], env=env, sink=again)
    assert again.calls == []


# ---------------- group sizes from the daily increments (msgstore-increment-<k>.db next to msgstore.db)
FULL_NEWEST_MS = 1_790_000_000_000          # the full backup's newest message


def _full_db(path):
    c = sqlite3.connect(path)
    c.executescript(f"""
        CREATE TABLE jid (_id INTEGER PRIMARY KEY, user TEXT, server TEXT, raw_string TEXT);
        CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, subject TEXT, group_member_count INTEGER);
        CREATE TABLE group_participant_user (_id INTEGER PRIMARY KEY, group_jid_row_id INTEGER, user_jid_row_id INTEGER);
        CREATE TABLE message (_id INTEGER PRIMARY KEY, timestamp INTEGER);
        INSERT INTO jid VALUES (1, '111-222', 'g.us', '111-222@g.us'), (2, '7999', 's.whatsapp.net', '7999@s.whatsapp.net'),
                               (3, '333-444', 'g.us', '333-444@g.us');
        INSERT INTO chat VALUES (1, 1, 'Dacha', -1), (2, 3, 'Flood', 40);
        INSERT INTO group_participant_user VALUES (10, 1, 2), (11, 1, 4), (12, 1, 5), (13, 3, 2);
        INSERT INTO message VALUES (1, {FULL_NEWEST_MS});
    """)
    c.commit()
    c.close()


def _inc(path, created_ms, jid=(), chat=(), gpu=(), gpu_deleted=()):
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("header.json", json.dumps({"header": {"creation_date": created_ms}}))
        z.writestr("messages.bin", b"")
        z.writestr("jid_modified_1.json", json.dumps({"jid": list(jid)}))
        z.writestr("chat_modified_1.json", json.dumps({"chat": list(chat)}))
        z.writestr("group_participant_user_modified_1.json", json.dumps({"group_participant_user": list(gpu)}))
        if gpu_deleted:
            z.writestr("group_participant_user_deleted_1.json", json.dumps({"deleted_ids": list(gpu_deleted)}))


def _new_group_inc(path, created_ms):
    """A group created after the full backup: its jid, its chat row (size -1: unknown) and its 3 participants."""
    _inc(path, created_ms, jid=[{"_id": 50, "raw_string": "120363000000000009@g.us"}],
         chat=[{"_id": 9, "jid_row_id": 50, "subject": "Trip", "group_member_count": -1}],
         gpu=[{"_id": 60 + i, "group_jid_row_id": 50, "user_jid_row_id": 2 + i} for i in range(3)])


def test_a_group_created_after_the_full_backup_gets_its_size_and_subject_from_the_increments(tmp_path):
    db = tmp_path / "msgstore.db"
    _full_db(db)
    _new_group_inc(tmp_path / "msgstore-increment-1.db", FULL_NEWEST_MS + 3_600_000)
    sizes = W.group_sizes(db)
    assert sizes["120363000000000009"] == {"members": 3, "subject": "Trip"}
    assert sizes["111-222"] == {"members": 3, "subject": "Dacha"}          # untouched groups stay as they were
    assert sizes["333-444"] == {"members": 40, "subject": "Flood"}


def test_increments_apply_oldest_first_and_a_list_never_shrinks_below_the_full_backup(tmp_path):
    db = tmp_path / "msgstore.db"
    _full_db(db)
    # newer (file 1) renames the group and adds two members; older (file 2) added one: applied by creation time
    _inc(tmp_path / "msgstore-increment-1.db", FULL_NEWEST_MS + 7_200_000,
         chat=[{"_id": 1, "jid_row_id": 1, "subject": "Dacha 2026"}],
         gpu=[{"_id": 31, "group_jid_row_id": 1, "user_jid_row_id": 8}, {"_id": 32, "group_jid_row_id": 1, "user_jid_row_id": 9}])
    _inc(tmp_path / "msgstore-increment-2.db", FULL_NEWEST_MS + 3_600_000,
         chat=[{"_id": 1, "jid_row_id": 1, "subject": "Dacha old"}],
         gpu=[{"_id": 30, "group_jid_row_id": 1, "user_jid_row_id": 7}], gpu_deleted=[13])
    sizes = W.group_sizes(db)
    assert sizes["111-222"] == {"members": 6, "subject": "Dacha 2026"}
    assert sizes["333-444"]["members"] == 40      # its one listed member left; the chat's own count (40) stays


def test_an_increment_older_than_the_full_backup_is_a_leftover_and_ignored(tmp_path):
    db = tmp_path / "msgstore.db"
    _full_db(db)
    _new_group_inc(tmp_path / "msgstore-increment-1.db", FULL_NEWEST_MS - 3_600_000)
    assert "120363000000000009" not in W.group_sizes(db)


def test_an_unreadable_increment_fails_the_meta_step_loudly(tmp_path, capsys):
    db = tmp_path / "msgstore.db"
    _full_db(db)
    (tmp_path / "msgstore-increment-1.db").write_bytes(b"PK not really a zip")
    out = tmp_path / "meta.json"
    assert W.main(["--write-meta", str(out), "--msgstore", str(db)]) == 2
    assert "msgstore-increment-1.db" in capsys.readouterr().err and not out.exists()


def test_the_new_group_reaches_the_graph_once_its_size_is_known(tmp_path):
    db = tmp_path / "msgstore.db"
    _full_db(db)
    _new_group_inc(tmp_path / "msgstore-increment-1.db", FULL_NEWEST_MS + 3_600_000)
    meta = tmp_path / "meta.json"
    assert W.main(["--write-meta", str(meta), "--msgstore", str(db)]) == 0
    wa, env = _setup(tmp_path, meta=json.loads(meta.read_text()))
    _note(wa, "Trip", "Trip", "120363000000000009", "group", [("2026-12-01 09:00", "Someone", "the train leaves at ten")])
    sink = FakeSink()
    assert W.main(["--all", "--chats", "Trip"], env=env, sink=sink) == 0
    assert [c["group_id"] for c in sink.calls] == ["wachat_120363000000000009"]


def test_corrupt_phone_does_not_block_others_or_lower_known_group_size(tmp_path, capsys):
    good, bad, meta = tmp_path / "ok.db", tmp_path / "private-number.db", tmp_path / "meta.json"
    _full_db(good)
    bad.write_bytes(b"not sqlite")
    W.write_meta(meta, {"groups": {"111-222": {"members": 35}, "old": {"members": 2}}})
    args = ["--write-meta", str(meta), "--msgstore", str(bad)]
    old = meta.read_bytes()
    assert W.main(args) == 2 and meta.read_bytes() == old
    assert W.main(args + ["--msgstore", str(good)]) == 0
    err = capsys.readouterr().err
    assert "unreadable WhatsApp database" in err and bad.name not in err
    groups = W.load_meta(meta)["groups"]
    assert groups["111-222"]["members"] == 35 and groups["333-444"]["members"] == 40
    assert "old" not in groups
    assert W.main(["--write-meta", str(meta), "--msgstore", str(good)]) == 0
    assert W.load_meta(meta)["groups"]["111-222"]["members"] == 3
