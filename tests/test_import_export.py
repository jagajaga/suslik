# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/import-export.py: standard chat exports -> vault notes the feeder reads.

Every round-trip assertion goes through the feeder's own parser (graphiti-feeder/feeder.py
parse_chat_md / parse_chat), so the adapter is checked against what will actually read its output.
Fixtures under tests/fixtures/exports/ are synthetic: owner "Alex Example" (shown in the exports
under another display name), contacts "Bella Fictional" and "Carl Madeup".
"""
import importlib.util
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

import feeder

_ROOT = Path(__file__).resolve().parent.parent
FIX = _ROOT / "tests" / "fixtures" / "exports"
OWNER = "Alex Example"
BELLA = "Bella Fictional"


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, _ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ie = _load("scripts/import-export.py", "import_export_mod")
wr = _load("scripts/whatsapp-render.py", "whatsapp_render_for_import")


@pytest.fixture(autouse=True)
def synthetic_owner(monkeypatch):
    """The owner is the synthetic one, whatever the settings fixture says."""
    monkeypatch.setenv("OWNER_NAME", OWNER)
    monkeypatch.setenv("OWNER_FIRST_NAME", "Alex")
    monkeypatch.setenv("OWNER_TZ", "UTC")
    monkeypatch.setenv("VAULT_HOST_DIR", "")
    monkeypatch.setenv("TELEGRAM_EXPORT_SELF_ID", "")
    monkeypatch.setenv("TELEGRAM_OWNER_ID", "")


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    return v


def run(*argv):
    return ie.main([str(a) for a in argv])


def utc(y, mo, d, hh, mm):
    return datetime(y, mo, d, hh, mm, tzinfo=timezone.utc)


def triples(doc):
    return [(m.dt, m.sender, m.text) for m in doc.messages]


def snapshot(vault):
    return {p.relative_to(vault).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(vault.rglob("*")) if p.is_file()}


# ----------------------------------------------------------------------------- Telegram JSON
def test_telegram_json_chat_round_trips_through_the_feeder_parser(vault):
    assert run("telegram", FIX / "telegram-json-chat", "--vault", vault) == 0
    note = vault / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md"
    doc = feeder.parse_chat_md(note)
    assert (doc.name, doc.chat_id, doc.kind) == (BELLA, 100000002, "private")
    assert triples(doc) == [
        (utc(2023, 12, 31, 22, 15), BELLA, "Happy new year! See you at the lake house?"),
        # the export shows the owner as "Alex E."; attribution is by id, the name is the setting's
        (utc(2023, 12, 31, 22, 16), OWNER, "Yes, details: https://example.com/lake"),
        (utc(2024, 1, 1, 9, 0), BELLA, "The view"),                    # photo label dropped, caption kept
        # 09:01 voice message (owner): label only -> the feeder has no text to keep
        (utc(2024, 1, 1, 9, 2), BELLA, "ok"),
        (utc(2024, 1, 1, 9, 2), BELLA, "ok"),
        (utc(2024, 1, 1, 9, 3), BELLA,
         "quoting you: \\**2024-01-01 08:00 · Alex Example** not a real header"),
        (utc(2024, 1, 1, 9, 5), OWNER, "Trip plan"),   # the missing-file label line is dropped, the caption kept
    ]
    text = note.read_text(encoding="utf-8")
    assert "**2024-01-01 09:01 · Alex Example**  \n🎤 Voice message · 0:18 _(missing)_\n" in text
    assert "> Telegram · private · 8 messages · oldest first" in text      # 9 items - 1 service line
    assert "phone_call" not in text


def test_telegram_json_owner_is_taken_from_the_settings_id_in_a_group(vault, tmp_path, monkeypatch):
    """A one-chat group export has no personal_information: the settings' id decides."""
    import json
    acc = json.loads((FIX / "telegram-json-account" / "result.json").read_text(encoding="utf-8"))
    group = next(c for c in acc["chats"]["list"] if c["name"] == "Lake House Crew")
    exp = tmp_path / "exp"
    exp.mkdir()
    (exp / "result.json").write_text(json.dumps(group), encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_OWNER_ID", "100000001")
    assert run("telegram", exp, "--vault", vault) == 0
    doc = feeder.parse_chat_md(vault / "Telegram" / "Lake_House_Crew" / "Lake_House_Crew.md")
    assert [m.sender for m in doc.messages] == ["Carl Madeup", OWNER, BELLA, "Deleted Account"]


def test_telegram_account_export_imports_private_and_group_and_skips_channels(vault, monkeypatch):
    monkeypatch.setenv("TELEGRAM_EXPORT_SELF_ID", "999")      # stale setting: the export's own id wins
    assert run("telegram", FIX / "telegram-json-account", "--vault", vault) == 0
    tg = vault / "Telegram"
    assert sorted(p.name for p in tg.iterdir()) == ["Bella_Fictional", "Lake_House_Crew", "Saved_Messages"]
    group = feeder.parse_chat_md(tg / "Lake_House_Crew" / "Lake_House_Crew.md")
    assert (group.kind, group.chat_id) == ("group", 200000001)
    assert [(m.sender, m.text) for m in group.messages] == [
        ("Carl Madeup", "Who brings the boat?"), (OWNER, "I do"), (BELLA, "I bring food"),
        ("Deleted Account", "old member here")]
    private = feeder.parse_chat_md(tg / "Bella_Fictional" / "Bella_Fictional.md")
    assert [m.sender for m in private.messages].count(OWNER) == 2
    saved = feeder.parse_chat_md(tg / "Saved_Messages" / "Saved_Messages.md")
    assert [(m.sender, m.text) for m in saved.messages] == [(OWNER, "Buy rope")]
    # the feeder discovers every folder the adapter made
    assert [r.dir_name for r in feeder.discover_chats(tg)] == ["Bella_Fictional", "Lake_House_Crew", "Saved_Messages"]


def test_telegram_channels_on_request(vault):
    assert run("telegram", FIX / "telegram-json-account", "--vault", vault, "--types", "channel") == 0
    doc = feeder.parse_chat_md(vault / "Telegram" / "Lake_Weather" / "Lake_Weather.md")
    assert (doc.kind, [(m.sender, m.text) for m in doc.messages]) == ("channel", [("Lake Weather", "Sunny")])


# ----------------------------------------------------------------------------- Telegram HTML
def test_telegram_html_round_trips_through_the_feeder_parser(vault):
    assert run("telegram", FIX / "telegram-html", "--vault", vault, "--chat-id", "100000002") == 0
    doc = feeder.parse_chat_md(vault / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md")
    assert (doc.name, doc.chat_id, doc.kind) == (BELLA, 100000002, "private")
    assert triples(doc) == [
        (utc(2023, 12, 31, 22, 15), BELLA, "Happy new year! See you at the lake house?"),   # UTC+01:00 -> UTC
        (utc(2023, 12, 31, 22, 16), OWNER, "Yes, details: https://example.com/lake & more"),
        (utc(2023, 12, 31, 22, 16), OWNER, "Bringing the boat"),           # "joined": inherits the sender
        (utc(2023, 12, 31, 22, 17), OWNER, "Boat is fuelled"),             # forwarded: not the original author
        (utc(2024, 1, 1, 9, 0), BELLA, "The view"),
        (utc(2024, 1, 1, 9, 1), BELLA, "Wish you were here"),              # "joined" after the partner
    ]


def test_telegram_html_without_chat_id_has_no_chat_id_line(vault):
    assert run("telegram", FIX / "telegram-html", "--vault", vault) == 0
    note = vault / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md"
    assert "chat_id" not in note.read_text(encoding="utf-8")
    assert feeder.parse_chat_md(note).chat_id is None


# ----------------------------------------------------------------------------- WhatsApp
ANDROID = FIX / "whatsapp-android" / "WhatsApp Chat with Bella Fictional.txt"


def test_whatsapp_android_export_round_trips_through_the_feeder_parser(vault):
    assert run("whatsapp", ANDROID, "--vault", vault, "--tz", "Europe/Berlin") == 0
    note = vault / "WhatsApp" / "Bella_Fictional" / "Bella_Fictional.md"
    doc = feeder.parse_chat_md(note)
    assert doc.name == BELLA
    assert triples(doc) == [
        # 31/12/2023 = day first; 22:15 Berlin = 21:15 UTC; the second line belongs to the message
        (utc(2023, 12, 31, 21, 15), BELLA, "Happy new year! See you at the lake house?"),
        (utc(2023, 12, 31, 21, 16), OWNER, "Yes, details: https://example.com/lake"),   # "Alex" = the owner
        (utc(2024, 1, 1, 8, 0), BELLA, "The view"),                      # caption of the attached photo
        # 08:01 "<Media omitted>" (owner): label only -> the feeder has no text to keep
        # 08:02 Android writes a deleted message like any other text: nothing in its shape says
        # otherwise, so it is kept (reading the words would need a list of them in every language)
        (utc(2024, 1, 1, 8, 2), BELLA, "This message was deleted"),
        (utc(2024, 1, 1, 8, 3), BELLA, "ok"),
        (utc(2024, 1, 1, 8, 3), BELLA, "ok"),
    ]
    text = note.read_text(encoding="utf-8")
    assert "end-to-end encrypted" not in text                            # WhatsApp's own line
    assert "**2024-01-01 08:00 · Bella Fictional**  \n🖼 Photo _(missing)_\n\nThe view\n" in text
    assert "**2024-01-01 08:01 · Alex Example**  \n📎 Media _(missing)_\n" in text
    assert "tags: [whatsapp]" in text and "> WhatsApp · private · 7 messages · oldest first" in text


def test_whatsapp_ios_group_zip_round_trips_through_the_feeder_parser(vault, tmp_path):
    z = tmp_path / "WhatsApp Chat - Lake House Crew.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(FIX / "whatsapp-ios-group" / "_chat.txt", "_chat.txt")
        zf.writestr("00000012-PHOTO-2024-01-01-09-00-00.jpg", b"not an image")
    assert run("whatsapp", z, "--vault", vault) == 0
    note = vault / "WhatsApp" / "Lake_House_Crew" / "Lake_House_Crew.md"
    doc = feeder.parse_chat_md(note)
    assert doc.name == "Lake House Crew"
    assert triples(doc) == [
        # [12/31/23, 10:15:02 PM] = month first, 12-hour clock
        (utc(2023, 12, 31, 22, 15), BELLA, "Happy new year! See you at the lake house?"),
        (utc(2023, 12, 31, 22, 16), OWNER, "Yes"),
        (utc(2024, 1, 1, 0, 5), BELLA, "midnight note"),                 # 12:05 AM
        (utc(2024, 1, 1, 9, 1), "Carl Madeup", "The view"),              # "<This message was edited>" removed
        # 09:00 photo: a label marked missing, which the feeder drops (docs/VAULT_FORMAT.md,
        # "Media lines"). 09:02 "audio omitted" is the export's only marked notice, so
        # nothing tells it from a deleted-message notice: it is dropped (wa_media_notices).
    ]
    text = note.read_text(encoding="utf-8")
    assert "> WhatsApp · group · 5 messages · oldest first" in text
    assert "**2024-01-01 09:00 · Carl Madeup**  \n🖼 Photo _(missing)_\n" in text
    assert "09:02" not in text
    assert "added Carl" not in text and "encrypted" not in text and "was edited" not in text
    assert [p.suffix for p in (vault / "WhatsApp").rglob("*") if p.is_file()] == [".md"]   # no media in the vault


def test_whatsapp_note_has_the_layout_whatsapp_render_writes(vault, tmp_path, monkeypatch):
    """Same bytes as scripts/whatsapp-render.py for the same messages, apart from the source line."""
    assert run("whatsapp", ANDROID, "--vault", vault) == 0
    ours = (vault / "WhatsApp" / "Bella_Fictional" / "Bella_Fictional.md").read_text(encoding="utf-8")
    doc = ie.wa_chat(ANDROID, owner_name=OWNER, me_names={"alex"}, tz=timezone.utc,
                     media_label=wr.media_label, slugify=wr.slugify)
    recs = [{"ts": int(m.ts.timestamp()), "sender": m.sender, "text": m.text, "media": bool(m.label),
             "label": m.label, "media_url": "", "media_ext": ""} for m in doc.messages]
    ref = tmp_path / "ref.md"
    wr.write_note(str(ref), BELLA, BELLA, "private", "100000002", recs)
    expected = ref.read_text(encoding="utf-8").replace("chat_id: 100000002\n", "source: whatsapp-chat-export\n")
    assert ours == expected


@pytest.mark.parametrize("lines, order", [
    (["31/12/2023, 22:15 - A: x"], "dmy"),
    (["12/31/23, 10:15 PM - A: x"], "mdy"),
    (["2023-12-31, 22:15 - A: x"], "ymd"),
    (["[31.12.23, 22:15:02] A: x"], "dmy"),
    # no day above 12: 12 Jan -> 1 Feb is in order, 1 Dec -> 2 Jan of one year is not
    (["12/01/2024, 10:00 - A: x", "01/02/2024, 10:00 - A: y"], "dmy"),
    (["01/12/2024, 10:00 - A: x", "02/01/2024, 10:00 - A: y"], "mdy"),
])
def test_whatsapp_date_order_is_detected(lines, order):
    assert ie.wa_date_order([e[0] for e in ie.wa_lines("\n".join(lines))]) == order


def test_whatsapp_undecidable_date_order_stops_and_the_flag_decides(vault, tmp_path, capsys):
    f = tmp_path / "WhatsApp Chat with Bella Fictional.txt"
    f.write_text("03/04/2024, 10:00 - Bella Fictional: hello\n03/04/2024, 10:01 - Alex: hi\n", encoding="utf-8")
    assert run("whatsapp", f, "--vault", vault) == 2
    assert "--date-order" in capsys.readouterr().err
    assert not (vault / "WhatsApp").exists()
    assert run("whatsapp", f, "--vault", vault, "--date-order", "mdy") == 0
    doc = feeder.parse_chat_md(vault / "WhatsApp" / "Bella_Fictional" / "Bella_Fictional.md")
    assert doc.messages[0].dt == utc(2024, 3, 4, 10, 0)


def test_whatsapp_chat_name_comes_from_the_file_name_or_is_reported_as_guessed(vault, capsys):
    assert ie.wa_chat_name(Path("x/WhatsApp Chat with Bella Fictional.txt")) == "Bella Fictional"
    assert ie.wa_chat_name(Path("x/WhatsApp Chat - Lake House Crew.zip")) == "Lake House Crew"
    assert ie.wa_chat_name(Path("x/WhatsApp Chat - Lake House Crew/_chat.txt")) == "Lake House Crew"
    assert ie.wa_chat_name(Path("x/export/_chat.txt")) == ""
    # the template in another language: by its shape, by a sender, by what sibling exports share
    assert ie.wa_chat_name(Path("x/Чат WhatsApp с Белла.txt")) == "Белла"
    assert ie.wa_chat_name(Path("x/WhatsApp Chat mit Lake House Crew.txt")) == "Lake House Crew"
    assert ie.wa_chat_name(Path("x/Foo Bar Bella Fictional.txt"), names={"Bella Fictional", "Alex"}) == "Bella Fictional"
    sib = [Path("x/WhatsApp ZZ QQ Lake House Crew.txt"), Path("x/WhatsApp ZZ QQ Bella.txt")]
    assert ie.wa_chat_name(sib[0], siblings=sib) == "Lake House Crew"
    assert run("whatsapp", FIX / "whatsapp-ios-group", "--vault", vault, "--dry-run") == 0
    assert "--chat-name" in capsys.readouterr().err


def test_whatsapp_system_lines_are_told_by_their_shape():
    label = lambda *_: "📎 x"
    # Android: no "Name: " part, or a quoted subject cut at its own ": "
    assert ie.wa_message("Bella added Carl", False, label) is None
    assert ie.wa_message('Bella changed the subject to "Trip: day one"', False, label) is None
    assert ie.wa_message('Ivan "Vanya" Petrov: hi', False, label) == ('Ivan "Vanya" Petrov', "hi", "")
    # a whole body in angle brackets is Android's placeholder, in whatever language
    assert ie.wa_message("Bella: <Медиафайлы пропущены>", False, label) == ("Bella", "", "📎 Media")
    assert ie.wa_message("Bella: null", False, label) is None               # view-once media
    # iOS: marked notices; media ones share their last word, their first words differ
    entries = ie.wa_lines("\n".join([
        "[1/1/24, 9:00:00 AM] Bella: \u200eimage omitted", "[1/1/24, 9:01:00 AM] Bella: \u200esticker omitted",
        "[1/1/24, 9:02:00 AM] Bella: \u200eMissed voice call", "[1/1/24, 9:03:00 AM] Bella: \u200eMissed video call",
        "[1/1/24, 9:04:00 AM] Bella: \u200eThis message was deleted."]))
    notices = ie.wa_media_notices(entries)
    assert notices == {"image omitted", "sticker omitted"}
    got = [ie.wa_message(e[2], e[3], label, notices) for e in entries]
    assert got == [("Bella", "", "📎 Media"), ("Bella", "", "📎 Media"), None, None, None]


def test_whatsapp_unknown_owner_stops_with_the_senders_listed(vault, tmp_path, capsys):
    f = tmp_path / "WhatsApp Chat with Lake House Crew.txt"
    f.write_text("31/12/2023, 22:15 - Bella Fictional: a\n31/12/2023, 22:16 - Carl Madeup: b\n"
                 "31/12/2023, 22:17 - Lexie: c\n", encoding="utf-8")
    assert run("whatsapp", f, "--vault", vault) == 2
    err = capsys.readouterr().err
    assert "--me" in err and "Lexie" in err
    assert run("whatsapp", f, "--vault", vault, "--me", "Lexie") == 0
    doc = feeder.parse_chat_md(vault / "WhatsApp" / "Lake_House_Crew" / "Lake_House_Crew.md")
    assert [m.sender for m in doc.messages] == [BELLA, "Carl Madeup", OWNER]


# ----------------------------------------------------------------------------- re-runs
@pytest.mark.parametrize("argv", [
    ("telegram", FIX / "telegram-json-chat"),
    ("telegram", FIX / "telegram-json-account"),
    ("telegram", FIX / "telegram-html"),
    ("whatsapp", ANDROID),
    ("whatsapp", FIX / "whatsapp-ios-group", "--chat-name", "Lake House Crew"),
])
def test_rerun_changes_nothing(vault, argv, capsys):
    assert run(*argv, "--vault", vault) == 0
    before = snapshot(vault)
    assert before
    capsys.readouterr()
    assert run(*argv, "--vault", vault) == 0
    assert snapshot(vault) == before                    # same bytes, files not even rewritten
    out = capsys.readouterr().out
    assert "unchanged" in out and "created" not in out and "updated" not in out


@pytest.mark.parametrize("source, first, later, folder, expect", [
    ("telegram", FIX / "telegram-json-chat", FIX / "telegram-json-chat-later", "Telegram", 9),
    ("whatsapp", ANDROID, FIX / "whatsapp-android-later" / ANDROID.name, "WhatsApp", 8),
])
def test_overlapping_later_export_adds_only_what_is_new(vault, source, first, later, folder, expect):
    assert run(source, first, "--vault", vault) == 0
    note = vault / folder / "Bella_Fictional" / "Bella_Fictional.md"
    n_before = len(ie.split_note(note.read_text(encoding="utf-8"))[1])
    assert run(source, later, "--vault", vault) == 0
    text = note.read_text(encoding="utf-8")
    blocks = ie.split_note(text)[1]
    assert len(blocks) == n_before + 1 == expect        # nothing lost, nothing doubled, one added
    assert f"· {expect} messages ·" in text
    assert blocks[-1].endswith("Back home safe\n")
    assert sum(1 for b in blocks if b.endswith("**  \nok\n")) == 2      # two identical messages stay two
    assert run(source, first, "--vault", vault) == 0    # the older export again: still nothing to add
    assert note.read_text(encoding="utf-8") == text


def test_import_order_does_not_matter(vault, tmp_path):
    """Newer export first, older one second: the note ends up chronological and identical."""
    other = tmp_path / "other"
    other.mkdir()
    for v, order in ((vault, ("telegram-json-chat", "telegram-json-chat-later")),
                     (other, ("telegram-json-chat-later", "telegram-json-chat"))):
        for name in order:
            assert run("telegram", FIX / name, "--vault", v) == 0
    rel = Path("Telegram") / "Bella_Fictional" / "Bella_Fictional.md"
    assert (other / rel).read_text(encoding="utf-8") == (vault / rel).read_text(encoding="utf-8")
    stamps = [m.dt for m in feeder.parse_chat_md(other / rel).messages]
    assert stamps == sorted(stamps)


def test_a_note_the_tool_did_not_write_is_left_alone(vault):
    """A live backup's note keeps its bytes; the import lands beside it and the feeder merges both."""
    d = vault / "Telegram" / "Bella_Fictional"
    d.mkdir(parents=True)
    live = ('---\ntags: [telegram]\naliases: ["Bella Fictional"]\nchat_id: 100000002\n---\n\n# Bella Fictional\n'
            "\n> Telegram · private · 2 messages · oldest first\n\n"
            "**2023-12-31 22:15 · Bella Fictional**  \nHappy new year!\nSee you at the lake house?\n\n"
            "**2024-02-01 10:00 · Bella Fictional**  \nonly in the live backup\n")
    (d / "Bella_Fictional.md").write_text(live, encoding="utf-8")
    assert run("telegram", FIX / "telegram-json-chat", "--vault", vault) == 0
    assert (d / "Bella_Fictional.md").read_text(encoding="utf-8") == live
    assert sorted(p.name for p in d.iterdir()) == ["Bella_Fictional-Import.md", "Bella_Fictional.md"]
    ref = next(r for r in feeder.discover_chats(vault / "Telegram") if r.dir_name == "Bella_Fictional")
    doc = feeder.parse_chat(ref)
    texts = [m.text for m in doc.messages]
    assert texts.count("Happy new year! See you at the lake house?") == 1    # in both files, fed once
    assert "only in the live backup" in texts and "Trip plan" in " ".join(texts)
    assert doc.chat_id == 100000002


def test_dry_run_writes_nothing(vault, capsys):
    assert run("telegram", FIX / "telegram-json-account", "--vault", vault, "--dry-run") == 0
    assert run("whatsapp", ANDROID, "--vault", vault, "--dry-run") == 0
    assert list(vault.iterdir()) == []
    out = capsys.readouterr().out
    assert "would be created: Telegram/Bella_Fictional/Bella_Fictional.md" in out
    assert "would be created: WhatsApp/Bella_Fictional/Bella_Fictional.md" in out


def test_vault_defaults_to_the_setting_and_a_missing_vault_is_not_created(tmp_path, monkeypatch, capsys):
    v = tmp_path / "from-settings"
    monkeypatch.setenv("VAULT_HOST_DIR", str(v))
    assert run("telegram", FIX / "telegram-json-chat") == 2
    assert "does not exist" in capsys.readouterr().err and not v.exists()
    v.mkdir()
    assert run("telegram", FIX / "telegram-json-chat") == 0
    assert (v / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md").is_file()


def test_same_name_different_chat_gets_its_own_folder(vault, tmp_path):
    import json
    assert run("telegram", FIX / "telegram-json-chat", "--vault", vault) == 0
    other = json.loads((FIX / "telegram-json-chat" / "result.json").read_text(encoding="utf-8"))
    other["id"] = 100000077
    other["messages"] = [dict(m, from_id="user100000077") if m.get("from") == BELLA else m
                         for m in other["messages"]][:3]
    exp = tmp_path / "exp"
    exp.mkdir()
    (exp / "result.json").write_text(json.dumps(other), encoding="utf-8")
    first = (vault / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md").read_bytes()
    assert run("telegram", exp, "--vault", vault) == 0
    assert (vault / "Telegram" / "Bella_Fictional" / "Bella_Fictional.md").read_bytes() == first
    assert feeder.parse_chat_md(vault / "Telegram" / "Bella_Fictional_100000077"
                                / "Bella_Fictional_100000077.md").chat_id == 100000077


def test_big_new_chat_is_split_by_year_and_stays_split(vault):
    assert run("telegram", FIX / "telegram-json-chat", "--vault", vault, "--split-threshold", "3") == 0
    d = vault / "Telegram" / "Bella_Fictional"
    assert sorted(p.name for p in d.iterdir()) == ["Bella_Fictional (2023).md", "Bella_Fictional (2024).md"]
    ref = feeder.discover_chats(vault / "Telegram")[0]
    # 8 blocks; the feeder keeps 6: the voice message has no text, and parse_chat() feeds two
    # identical messages of one minute once (it de-duplicates on time + sender + text)
    assert len(feeder.parse_chat(ref).messages) == 6
    assert run("telegram", FIX / "telegram-json-chat-later", "--vault", vault) == 0     # default threshold
    assert sorted(p.name for p in d.iterdir()) == ["Bella_Fictional (2023).md", "Bella_Fictional (2024).md"]
    assert "Back home safe" in (d / "Bella_Fictional (2024).md").read_text(encoding="utf-8")


def test_fixtures_are_text_only():
    assert {p.suffix for p in FIX.rglob("*") if p.is_file()} <= {".json", ".html", ".txt"}
