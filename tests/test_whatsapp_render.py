# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the WhatsApp renderer (scripts/whatsapp-render.py) — now matching the Telegram vault
format: WhatsApp/<slug>/<slug>.md (or <slug> (YYYY).md when split), oldest-first, YAML frontmatter,
`**date · sender**` blocks, ![label](url) media embeds. No network/DB — synthetic exporter JSON."""
import errno
import glob
import importlib.util
import json
import os
from datetime import datetime, timezone

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wr = _load("scripts/whatsapp-render.py", "whatsapp_render_mod")
TS = 1584010800            # 2020-03-12 11:00:00 UTC
S3 = "https://bucket.example.com/abc123/WhatsApp/media"


@pytest.fixture(autouse=True)
def _vault_in_tmp(tmp_path, monkeypatch):
    """Notes and the ledger of notes this job wrote stay in the test's folder (tests may point them deeper)."""
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(tmp_path))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "data" / "wa.jsonl"))


# ---------------- slug / text / media helpers ----------------
def test_slugify_matches_telegram_style():
    assert wr.slugify("Nadia LA") == "Nadia_LA"
    assert wr.slugify("Мира Пример ИП") == "Мира_Пример_ИП"
    assert wr.slugify(" Hostel  Brno ") == "Hostel_Brno"
    assert wr.slugify("a/b:c?d") == "a_b_c_d"
    assert wr.slugify("04.05") == "04.05"
    assert wr.slugify("") == "unknown"


def test_msg_ts_seconds_ms_garbage():
    assert wr.msg_ts({"timestamp": TS}) == TS
    assert wr.msg_ts({"timestamp": TS * 1000}) == TS
    assert wr.msg_ts({"timestamp": str(TS)}) == TS
    assert wr.msg_ts({}) == 0


def test_split_media_text_media_missing_vcard():
    assert wr.split_media({"data": "hi <br> there", "mime": None}) == ("hi there", "", "")
    assert wr.split_media(
        {"media": True, "data": "/x/Media/WhatsApp Images/IMG.jpg", "caption": "look", "mime": "image/jpeg"}
    ) == ("look", "/x/Media/WhatsApp Images/IMG.jpg", "image/jpeg")
    assert wr.split_media(
        {"media": True, "data": wr.MEDIA_MISSING, "caption": "cap", "mime": "media"}) == ("cap", "", "media")
    txt, path, _ = wr.split_media(
        {"media": True, "mime": "text/x-vcard", "data": 'x:<br><a href="WhatsApp/vCards/X.vcf">Илья</a>'})
    assert path == "" and "Илья" in txt and "<" not in txt


def test_media_url_and_label():
    assert wr.media_url("/a/Media/WhatsApp Images/IMG.jpg", S3) == S3 + "/WhatsApp%20Images/IMG.jpg"
    assert wr.media_url("Media/x.jpg", "") == ""
    assert wr.media_label("image/jpeg", "jpg", "x.jpg") == "🖼 Photo"
    assert wr.media_label("video/mp4", "mp4", "v.mp4") == "🎬 Video"
    assert wr.media_label("audio/ogg", "opus", "a.opus") == "🎤 Voice message"
    assert wr.media_label("", "webp", "s.webp") == "🩷 Sticker"


def test_enrich_phone_to_name():
    c = {"by_digits": {"79005550101": "Миша"}, "by_last10": {"9005550101": "Миша"}}
    assert wr.enrich("79005550101", c) == "Миша"
    assert wr.enrich("89005550101", c) == "Миша"
    assert wr.enrich("Berlin trip", c) == "Berlin trip"
    assert wr.enrich("Ola", {}) == "Ola"


def test_sender_self_and_group():
    assert wr.msg_sender({"from_me": True}, "Chat", False, {}) == wr.SELF_NAME
    assert wr.msg_sender({}, "Misha", False, {}) == "Misha"
    c = {"by_digits": {"79005550101": "Миша"}, "by_last10": {}}
    assert wr.msg_sender({"sender": "79005550101"}, "G", True, c) == "Миша"


# ---------------- block + note format ----------------
def _rec(**kw):
    base = dict(jid="49170@s.whatsapp.net", chat="Misha", chat_type="private", msg_id="1",
                ts=TS, from_me=False, sender="Misha", text="Privet", media=False, mime="",
                media_url="", media_ext="", label="")
    base.update(kw)
    return base


def test_block_text_and_media_embed():
    b = wr.block(_rec(text="Privet", sender="Misha"))
    assert b.startswith("**2020-03-12 ") and "· Misha**  \n" in b and b.endswith("Privet\n")
    mb = wr.block(_rec(media=True, media_url=S3 + "/WhatsApp%20Images/IMG.jpg",
                       mime="image/jpeg", media_ext="jpg", label="🖼 Photo", text="view", sender="Ola"))
    assert f"![🖼 Photo]({S3}/WhatsApp%20Images/IMG.jpg)\n" in mb and mb.endswith("\nview\n")
    # document (non-inline ext) -> plain link; missing media -> _(missing)_
    doc = wr.block(_rec(media=True, media_url=S3 + "/Docs/f.pdf", mime="application/pdf",
                        media_ext="pdf", label="📎 f.pdf", text=""))
    assert doc.endswith("[📎 f.pdf](" + S3 + "/Docs/f.pdf)\n")
    miss = wr.block(_rec(media=True, media_url="", label="🖼 Photo", text="cap"))
    assert "🖼 Photo _(missing)_\n" in miss and miss.endswith("\ncap\n")


def test_write_note_frontmatter_and_order(tmp_path):
    p = tmp_path / "Misha.md"
    msgs = [_rec(ts=TS, text="older"), _rec(ts=TS + 60, text="newer")]
    wr.write_note(str(p), "Misha", "Misha", "private", "49170", msgs)
    txt = p.read_text()
    assert txt.startswith("---\ntags: [whatsapp]\naliases: [\"Misha\"]\nchat_id: 49170\n---\n")
    assert "# Misha\n" in txt and "> WhatsApp · private · 2 messages · oldest first" in txt
    assert txt.index("older") < txt.index("newer")        # oldest first


# ---------------- end-to-end chat structure ----------------
def _sample():
    return {
        "49170@s.whatsapp.net": {"name": "Misha", "messages": {
            "1": {"from_me": False, "timestamp": TS, "data": "Privet"},
            "2": {"from_me": True, "timestamp": TS + 60, "data": "Hi"}}},
        "999@g.us": {"name": "Berlin trip", "type": "group", "messages": {
            "3": {"from_me": False, "timestamp": TS + 120, "sender": "Ola", "media": True,
                  "data": "Media/WhatsApp Images/IMG.jpg", "caption": "v", "mime": "image/jpeg"}}},
    }


def test_end_to_end_structure(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(tmp_path / "WhatsApp"))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    src = tmp_path / "result.json"
    src.write_text(json.dumps(_sample()), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(src), "--media-base-url", S3])
    wr.main()
    wa = tmp_path / "WhatsApp"
    assert (wa / "Misha" / "Misha.md").exists()            # folder per chat, file = slug.md
    assert (wa / "Berlin_trip" / "Berlin_trip.md").exists()  # spaces -> underscores
    grp = (wa / "Berlin_trip" / "Berlin_trip.md").read_text()
    assert f"![🖼 Photo]({S3}/WhatsApp%20Images/IMG.jpg)" in grp and "· Ola**" in grp
    assert len((tmp_path / "wa.jsonl").read_text().splitlines()) == 3


def test_year_split_by_year(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(tmp_path / "WhatsApp"))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    monkeypatch.setattr(wr, "SPLIT_THRESHOLD", 2)          # force split with few messages
    year_ts = {2020: TS, 2021: TS + 365 * 86400, 2022: TS + 730 * 86400}
    msgs = {str(i): {"from_me": False, "timestamp": t + i, "data": f"m{i}"}
            for i, (_, t) in enumerate(year_ts.items())}
    msgs.update({str(10 + i): {"from_me": True, "timestamp": t, "data": "x"}
                 for i, t in enumerate(year_ts.values())})
    src = tmp_path / "result.json"
    src.write_text(json.dumps({"7@s.whatsapp.net": {"name": "Донат", "messages": msgs}}), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(src)])
    wr.main()
    folder = tmp_path / "WhatsApp" / "Донат"
    files = sorted(f.name for f in folder.iterdir())
    assert files == ["Донат (2020).md", "Донат (2021).md", "Донат (2022).md"]   # per-year, like Донат
    assert "Донат (2021)" in (folder / "Донат (2021).md").read_text()           # title has year


def test_prune_orphans_safely(tmp_path, monkeypatch):
    wa = tmp_path / "WhatsApp"
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(wa))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    # set up first: a stale number-folder (only .md), and a non-note folder (must be kept)
    (wa / "79005550101").mkdir(parents=True)
    wr.write_note(str(wa / "79005550101" / "79005550101.md"), "79005550101", "79005550101", "private",
                  "79005550101", [_rec(text="old")])
    (wa / "_attachments").mkdir()
    (wa / "_attachments" / "pic.png").write_bytes(b"x")
    src = tmp_path / "result.json"
    src.write_text(json.dumps(_sample()), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(src), "--prune"])
    wr.main()
    assert not (wa / "79005550101").exists()               # orphan note-folder pruned
    assert (wa / "_attachments" / "pic.png").exists()       # non-note folder untouched
    assert (wa / "Misha").exists() and (wa / "Berlin_trip").exists()
    # safety: empty kept-set never prunes
    assert wr.prune_orphans(set()) == 0


def test_rerun_idempotent_and_reslug(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(tmp_path / "WhatsApp"))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    src = tmp_path / "result.json"
    src.write_text(json.dumps(_sample()), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(src)])
    wr.main()
    note = tmp_path / "WhatsApp" / "Misha" / "Misha.md"
    mtime = note.stat().st_mtime_ns
    wr.main()
    assert note.stat().st_mtime_ns == mtime                # unchanged content -> not rewritten


# ---------------- multi-account (result.<number>.json per WhatsApp account)
def test_accounts_primary_paths_stable_others_in_plus_folder(tmp_path, monkeypatch):
    wa = tmp_path / "WhatsApp"
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(wa))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    same = {"from_me": False, "timestamp": TS, "data": "hi", "key_id": "K1"}
    ru = tmp_path / "result.79005550101.json"
    us = tmp_path / "result.12025550143.json"
    ru.write_text(json.dumps({"1@s.whatsapp.net": {"name": "Misha", "messages": {"1": same}}}))
    us.write_text(json.dumps({"1@s.whatsapp.net": {"name": "Misha", "messages": {"1": dict(same, data="yo")}}}))
    monkeypatch.setattr("sys.argv", ["x", str(ru), str(us), "--prune"])
    wr.main()
    assert "hi" in (wa / "Misha" / "Misha.md").read_text()                     # primary unchanged
    assert "yo" in (wa / "+12025550143" / "Misha" / "Misha.md").read_text()   # other account apart
    assert "yo" not in (wa / "Misha" / "Misha.md").read_text()
    rows = [json.loads(x) for x in (tmp_path / "wa.jsonl").read_text().splitlines()]
    assert sorted(r["account"] for r in rows) == ["12025550143", "79005550101"]


def test_primary_flag_overrides_input_order(tmp_path, monkeypatch):
    wa = tmp_path / "WhatsApp"
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(wa))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    us = tmp_path / "result.12025550143.json"
    us.write_text(json.dumps({"1@s.whatsapp.net": {"name": "Ann", "messages": {
        "1": {"from_me": False, "timestamp": TS, "data": "x", "key_id": "A"}}}}))
    monkeypatch.setattr("sys.argv", ["x", str(us), "--primary", "79005550101"])
    wr.main()
    assert (wa / "+12025550143" / "Ann" / "Ann.md").exists() and not (wa / "Ann").exists()


def test_duplicate_keys_rendered_once(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(tmp_path / "WhatsApp"))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    m = {"from_me": False, "timestamp": TS, "data": "once", "key_id": "K"}
    src = tmp_path / "result.79005550101.json"
    src.write_text(json.dumps({"1@s.whatsapp.net": {"name": "Z", "messages": {"1": m, "inc-K": m}}}))
    monkeypatch.setattr("sys.argv", ["x", str(src), str(src)])
    wr.main()
    assert len((tmp_path / "wa.jsonl").read_text().splitlines()) == 1


def test_prune_inside_account_folder_and_guard(tmp_path, monkeypatch, capsys):
    wa = tmp_path / "WhatsApp"
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(wa))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    (wa / "+12025550143" / "Gone").mkdir(parents=True)
    wr.write_note(str(wa / "+12025550143" / "Gone" / "Gone.md"), "Gone", "Gone", "private", "49171",
                  [_rec(text="old")])
    ru = tmp_path / "result.79005550101.json"
    us = tmp_path / "result.12025550143.json"
    ru.write_text(json.dumps(_sample()))
    us.write_text(json.dumps({"1@s.whatsapp.net": {"name": "Ann", "messages": {
        "1": {"from_me": False, "timestamp": TS, "data": "x", "key_id": "A"}}}}))
    monkeypatch.setattr("sys.argv", ["x", str(ru), str(us), "--prune"])
    wr.main()
    assert not (wa / "+12025550143" / "Gone").exists()
    assert "+12025550143" not in capsys.readouterr().err      # account folder is kept, not flagged
    assert (wa / "+12025550143" / "Ann" / "Ann.md").exists() and (wa / "Misha").exists()
    (tmp_path / "elsewhere" / "X").mkdir(parents=True)
    (tmp_path / "elsewhere" / "X" / "X.md").write_text("keep")
    assert wr.prune_orphans({"Y"}, str(tmp_path / "elsewhere")) == 0          # outside WhatsApp/
    assert (tmp_path / "elsewhere" / "X").exists()


# ---------------- cleanup only deletes files that start like a note of this job ----------------
# Notes come from the real writer; every path is under tmp_path. Unless a test says otherwise, the tests that
# keep a file fail on a renderer that looks only at names, because it deletes a note, link or folder.
OTHER = "+12025550143"
STALE = "Misha/Misha (2019).md"                           # what a re-split of a current chat leaves
ORPHANS = ["Old/Old.md", f"{OTHER}/Old/Old.md"]           # a folder this run does not write, in both bases
ie = _load("scripts/import-export.py", "import_export_for_cleanup")


@pytest.fixture
def wa(tmp_path, monkeypatch):
    folder = tmp_path / "WhatsApp"
    folder.mkdir()
    monkeypatch.setattr(wr, "OUT_MD_DIR", str(folder))
    monkeypatch.setattr(wr, "OUT_JSONL", str(tmp_path / "wa.jsonl"))
    return folder


def _render(wa, monkeypatch, *flags, chats=None):
    """The renderer's main() over two made-up accounts; the first one is the primary."""
    ann = {"2@s.whatsapp.net": {"name": "Ann", "messages": {
        "1": {"from_me": False, "timestamp": TS, "data": "x", "key_id": "A"}}}}
    first, second = wa.parent / "result.79005550101.json", wa.parent / f"result.{OTHER[1:]}.json"
    first.write_text(json.dumps(_sample() if chats is None else chats), encoding="utf-8")
    second.write_text(json.dumps(ann), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", str(first), str(second), *flags])
    wr.main()


def _job_note(path, name="Old chat", chat_id="12025550199", text="Privet"):
    """A note this job wrote (recorded in its ledger) when `path` is in the vault; else just its bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.relpath(path, wr.OUT_MD_DIR).startswith(".."):
        path.write_bytes(wr.note_bytes(name, name, "private", chat_id, [_rec(text=text)]))
    else:
        assert wr.write_note(str(path), name, name, "private", chat_id, [_rec(text=text)]) == "written"
        wr.notes().save()
    return path


def _text(tmp_path):
    return _job_note(tmp_path / "made" / "note.md").read_bytes().decode()


def _tree(folder):
    """Every entry under `folder`: a link's target, a file's bytes, None for anything else."""
    return {p.relative_to(folder).as_posix():
            os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in sorted(folder.rglob("*"))}


NOT_OURS = {                                              # each one changes a complete note's text
    "plain text": lambda s: "my trip plan\n",
    "empty": lambda s: "",
    "no header": lambda s: s.split("oldest first\n", 1)[1],
    "byte order mark": lambda s: "\ufeff" + s,
    "blank line first": lambda s: "\n" + s,
    "text first": lambda s: "my text\n" + s,
    "extra property": lambda s: s.replace("\n---\n\n#", "\nmine: yes\n---\n\n#"),
    "property before the id": lambda s: s.replace("chat_id:", "mine: yes\nchat_id:"),
    "reordered": lambda s: s.replace('aliases: ["Old chat"]\nchat_id: 12025550199',
                                     'chat_id: 12025550199\naliases: ["Old chat"]'),
    "tag list": lambda s: s.replace("tags: [whatsapp]", "tags:\n  - whatsapp"),
    "more tags": lambda s: s.replace("[whatsapp]", "[whatsapp, mine]"),
    "alias list": lambda s: s.replace('aliases: ["Old chat"]', "aliases:\n  - Old chat"),
    "no id": lambda s: s.replace("chat_id: 12025550199\n", ""),
    "quoted id": lambda s: s.replace("12025550199", '"12025550199"'),
    "single-quoted id": lambda s: s.replace("12025550199", "'12025550199'"),
    "id list": lambda s: s.replace("12025550199", "[12025550199]"),
    "id with a space": lambda s: s.replace("12025550199", "1202 5550199"),
    "id with a domain": lambda s: s.replace("12025550199", "12025550199@g.us"),
    "other title": lambda s: s.replace("# Old chat", "# My title"),
    "other alias": lambda s: s.replace('["Old chat"]', '["My alias"]'),
    "leading zero in the year": lambda s: s.replace("# Old chat", "# Old chat (02020)"),
    "other kind": lambda s: s.replace("· private ·", "· channel ·"),
    "no messages": lambda s: s.replace("· 1 messages", "· 0 messages"),
    "other digits": lambda s: s.replace("· 1 messages", "· \u0661 messages"),
    "text before the first message": lambda s: s.replace("oldest first\n\n", "oldest first\n\nmy text\n\n"),
    "cut in the front matter": lambda s: s[:s.index("chat_id")],
    "cut in the title": lambda s: s[:s.index("# Old chat") + 5],
    "cut in the header line": lambda s: s[:s.index("oldest first")],
    "cut before the first message": lambda s: s[:s.index("**")],
    "cut in the first message's mark": lambda s: s[:s.index("**") + 1],
}


@pytest.mark.parametrize("kind", NOT_OURS)
@pytest.mark.parametrize("where", [STALE, *ORPHANS])
def test_cleanup_keeps_a_file_that_does_not_start_like_a_job_note(wa, tmp_path, monkeypatch, kind, where):
    original = _text(tmp_path)
    data = NOT_OURS[kind](original).encode()
    assert data != original.encode()
    mine = wa / where
    mine.parent.mkdir(parents=True)
    mine.write_bytes(data)
    _render(wa, monkeypatch, "--prune")
    assert mine.exists() and mine.read_bytes() == data


@pytest.mark.parametrize("where", [STALE, *ORPHANS])
@pytest.mark.parametrize("chat_id", ["", "100000002"])
@pytest.mark.parametrize("source, tag", [("WhatsApp", ie.SOURCE_WHATSAPP), ("Telegram", ie.SOURCE_TELEGRAM)])
def test_cleanup_keeps_notes_of_the_export_adapter(wa, monkeypatch, source, tag, chat_id, where):
    """Its own note_text() writes them; a `source:` line always follows the id, or the alias."""
    msg = ie.Msg(datetime(2023, 12, 31, 22, 15, tzinfo=timezone.utc), "Bella Fictional", "hello")
    chat = ie.Chat(source, "Bella Fictional", "private", chat_id, [msg])
    note = wa / where
    note.parent.mkdir(parents=True)
    note.write_text(ie.note_text(chat, tag, chat.name, [ie.render_block(msg)]), encoding="utf-8")
    before = note.read_bytes()
    _render(wa, monkeypatch, "--prune")
    assert note.exists() and note.read_bytes() == before


def _my_note(folder, outside):
    (folder / "plan.md").write_text("my plan")


def _hidden_note(folder, outside):
    (folder / ".draft.md").write_text("my draft")


def _import_note(folder, outside):
    (folder / "Old-Import.md").write_text("---\ntags: [whatsapp]\nsource: whatsapp-chat-export\n---\n")


def _subfolder(folder, outside):
    (folder / "trip.md" / "more").mkdir(parents=True)
    (folder / "trip.md" / "photo.jpg").write_bytes(b"photo")
    _job_note(folder / "trip.md" / "more" / "note.md")


def _link(folder, outside):
    (folder / "link.md").symlink_to(_job_note(outside / "target.md"))


def _broken_link(folder, outside):
    (folder / "link.md").symlink_to(outside / "missing.md")


def _linked_folder_inside(folder, outside):
    _job_note(outside / "target" / "note.md")
    (folder / "link.md").symlink_to(outside / "target", target_is_directory=True)


def _pipe(folder, outside):
    os.mkfifo(folder / "pipe.md")


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a job note"])
@pytest.mark.parametrize("account", ["", OTHER])
@pytest.mark.parametrize("make", [_my_note, _hidden_note, _import_note, _subfolder, _link, _broken_link,
                                  _linked_folder_inside, _pipe])
def test_prune_keeps_the_whole_folder_and_logs_no_names(wa, tmp_path, monkeypatch, capsys, make, account, beside):
    """A job note beside a user's file stays with it, so its old text stays too."""
    folder, outside = wa / account / "Private Folder", tmp_path / "outside"
    folder.mkdir(parents=True)
    outside.mkdir()
    make(folder, outside)
    if beside:
        _job_note(folder / "Family chat.md")
    before, before_outside = _tree(folder), _tree(outside)
    _render(wa, monkeypatch, "--prune")
    assert folder.exists() and _tree(folder) == before
    assert _tree(outside) == before_outside
    log = "".join(capsys.readouterr())
    assert "prune: kept 1 folder(s)" in log
    assert not [n for n in ("Private", "Family", *(p.name for p in folder.iterdir())) if n in log]


def test_prune_keeps_my_folder_when_the_primary_has_no_input(wa, monkeypatch):
    (wa / "My notes").mkdir()
    (wa / "My notes" / "plan.md").write_text("my plan")
    _render(wa, monkeypatch, "--primary", "79005550101", "--prune", chats={})
    assert (wa / "My notes" / "plan.md").exists()
    assert (wa / OTHER / "Ann" / "Ann.md").exists()


@pytest.mark.parametrize("make", ["link", "broken link", "link to a folder", "pipe"])
def test_stale_cleanup_keeps_links_and_pipes(wa, tmp_path, monkeypatch, make):
    entry, target = wa / STALE, tmp_path / "outside" / "note.md"
    entry.parent.mkdir()
    if make == "pipe":
        os.mkfifo(entry)
    else:
        if make != "broken link":
            _job_note(target)
        entry.symlink_to(target.parent if make == "link to a folder" else target)
    before = _tree(tmp_path / "outside") if target.exists() else None
    _render(wa, monkeypatch)
    assert os.path.lexists(entry) and (make == "pipe" or entry.is_symlink())
    assert (_tree(tmp_path / "outside") if target.exists() else None) == before


@pytest.mark.parametrize("where", [STALE, ORPHANS[0]])
@pytest.mark.parametrize("fails", ["open", "details"])
def test_a_file_that_cannot_be_read_is_kept_and_the_run_goes_on(wa, monkeypatch, where, fails):
    note, later = _job_note(wa / where), _job_note(wa / "Other old" / "Other old.md")
    real_open, real_fstat, fds = os.open, os.fstat, set()

    def no_open(path, *a, **kw):
        if os.path.basename(os.fspath(path)) != note.name:
            return real_open(path, *a, **kw)
        if fails == "open":
            raise PermissionError(errno.EACCES, "made-up error")
        fd = real_open(path, *a, **kw)
        fds.add(fd)
        return fd

    def no_stat(fd):
        if fd in fds:
            fds.discard(fd)
            raise OSError(errno.EIO, "made-up error")
        return real_fstat(fd)
    monkeypatch.setattr(wr.os, "open", no_open)
    monkeypatch.setattr(wr.os, "fstat", no_stat)
    _render(wa, monkeypatch, "--prune")
    assert note.exists()
    assert not later.exists()


@pytest.mark.parametrize("change", ["edit", "add below", "new file"])
@pytest.mark.parametrize("where", [STALE, *ORPHANS])
def test_a_file_that_changes_during_its_check_is_kept(wa, monkeypatch, where, change):
    note = _job_note(wa / where)
    real, text = getattr(wr, "JOB_NOTE", None), note.read_text()
    changed = "my edit" if change == "edit" else text + "my edit\n"

    class Changes:
        def match(self, data):
            if change == "new file":
                note.with_suffix(".tmp").write_text(changed)
                os.replace(note.with_suffix(".tmp"), note)
            elif note.read_text() != changed:
                note.write_text(changed)
            return real.match(data)
    monkeypatch.setattr(wr, "JOB_NOTE", Changes(), raising=False)
    _render(wa, monkeypatch, "--prune")
    assert note.exists() and note.read_text() == changed


def _after_todays_listing(monkeypatch, folder, change):
    """Run `change` once, right after prune_orphans() has looked at the folder's names."""
    real, done = os.listdir, []

    def listing(path="."):
        found = real(path)
        if not done and isinstance(path, str) and os.path.basename(path) == folder.name:
            done.append(change())
        return found
    monkeypatch.setattr(wr.os, "listdir", listing)


def test_prune_lists_the_folder_again(wa, monkeypatch):
    note = _job_note(wa / "Old" / "Old.md")
    plan = note.with_name("plan.md")
    _after_todays_listing(monkeypatch, note.parent, lambda: plan.write_text("my plan"))
    _render(wa, monkeypatch, "--prune")
    assert plan.exists() and note.exists()


def test_prune_never_opens_a_folder_swapped_for_a_link(wa, tmp_path, monkeypatch):
    """Not a deletion on a name-only renderer: rmtree() also stops at the link."""
    note, target = _job_note(wa / "Old" / "Old.md"), _job_note(tmp_path / "target" / "Old.md")

    def swap():
        os.rename(note.parent, tmp_path / "moved")
        note.parent.symlink_to(target.parent, target_is_directory=True)
    _after_todays_listing(monkeypatch, note.parent, swap)
    with pytest.raises(OSError):
        _render(wa, monkeypatch, "--prune")
    assert target.exists() and (tmp_path / "moved" / "Old.md").exists()


def _after_checking_all(monkeypatch, count, change):
    """Run `change` once, when prune has checked all `count` notes and is about to check the first again."""
    real, calls = getattr(wr, "is_job_note", None), []

    def check(*a, **kw):
        calls.append(real(*a, **kw))
        if len(calls) == count:
            change()
        return calls[-1]
    monkeypatch.setattr(wr, "is_job_note", check, raising=False)


@pytest.mark.parametrize("change", ["edit", "replace"])
def test_prune_checks_each_note_again_before_its_delete(wa, monkeypatch, change):
    notes = [_job_note(wa / "Old" / f"{n}.md") for n in "ab"]

    def changes():
        for n in notes:
            if change == "replace":
                n.unlink()
            n.write_text("my edit")
    _after_checking_all(monkeypatch, 2, changes)
    _render(wa, monkeypatch, "--prune")
    assert [n.exists() and n.read_text() for n in notes] == ["my edit", "my edit"]


def _after_delete(monkeypatch, number, change):
    """Run `change` once, after os.unlink() has deleted `number` files."""
    real, calls = os.unlink, []

    def unlink(*a, **kw):
        real(*a, **kw)
        calls.append(a)
        if len(calls) == number:
            change()
    monkeypatch.setattr(wr.os, "unlink", unlink)


def test_prune_keeps_the_rest_when_a_later_check_fails(wa, monkeypatch):
    notes = [_job_note(wa / "Old" / f"{n}.md") for n in "abc"]
    _after_delete(monkeypatch, 1, lambda: [n.write_text("my edit") for n in notes if n.exists()])
    _render(wa, monkeypatch, "--prune")
    assert [n.read_text() for n in notes if n.exists()] == ["my edit", "my edit"]


# The next tests check the new steps only. A name-only renderer never calls these hooks, or its rmtree() stops
# in another way, so they don't show a deletion there.
def test_new_code_keeps_a_file_added_after_the_check(wa, monkeypatch):
    for n in "ab":
        _job_note(wa / "Old" / f"{n}.md")
    plan = wa / "Old" / "plan.md"
    _after_checking_all(monkeypatch, 2, lambda: plan.write_text("my plan"))
    _render(wa, monkeypatch, "--prune")
    assert _tree(wa / "Old") == {"plan.md": b"my plan"}


@pytest.mark.parametrize("error", [None, errno.EACCES])
def test_new_code_only_goes_on_after_rmdir_when_the_folder_is_not_empty(wa, monkeypatch, error):
    note = _job_note(wa / "Old" / "Old.md")
    plan, real = note.with_name("plan.md"), os.rmdir

    def rmdir(path, *a, **kw):
        if error:
            raise OSError(error, "made-up error")
        plan.write_text("my plan")
        return real(path, *a, **kw)
    monkeypatch.setattr(wr.os, "rmdir", rmdir)
    if error:
        with pytest.raises(OSError, match="made-up error"):
            _render(wa, monkeypatch, "--prune")
        assert note.parent.exists()
    else:
        _render(wa, monkeypatch, "--prune")
        assert plan.read_text() == "my plan"


def test_new_code_deletes_only_in_the_folder_it_opened(wa, tmp_path, monkeypatch):
    """Swapped for a link after the check: the link's target keeps the same names with the same text."""
    names = ["a.md", "b.md"]
    old, target, moved = wa / "Old", tmp_path / "target", tmp_path / "moved"
    for n in names:
        _job_note(old / n)
        _job_note(target / n)

    def swap():
        os.rename(old, moved)
        old.symlink_to(target, target_is_directory=True)
    _after_checking_all(monkeypatch, 2, swap)
    _render(wa, monkeypatch, "--prune")
    assert sorted(os.listdir(target)) == names and old.is_symlink()


def test_new_code_does_not_remove_another_folder_at_the_same_path(wa, tmp_path, monkeypatch):
    old = _job_note(wa / "Old" / "Old.md").parent

    def swap():
        os.rename(old, tmp_path / "moved")
        old.mkdir()
    _after_delete(monkeypatch, 1, swap)
    _render(wa, monkeypatch, "--prune")
    assert old.is_dir() and (tmp_path / "moved").is_dir()


@pytest.mark.parametrize("outcome", ["deleted", "swapped", "kept", "error"])
def test_new_code_always_closes_the_folder(wa, tmp_path, monkeypatch, outcome):
    old = _job_note(wa / "Old" / "Old.md").parent
    real_open, real_close, opened, closed = os.open, os.close, [], []

    def track_open(path, *a, **kw):
        fd = real_open(path, *a, **kw)
        if os.path.basename(os.fspath(path)) == "Old":
            opened.append(fd)
            closed.clear()
        return fd

    def track_close(fd):
        closed.append(fd)
        return real_close(fd)

    def no_unlink(*a, **kw):
        raise PermissionError(errno.EACCES, "made-up error")

    def swap():
        os.rename(old, tmp_path / "moved")
        old.mkdir()
    if outcome == "kept":
        (old / "plan.md").write_text("my plan")
    if outcome == "swapped":
        _after_delete(monkeypatch, 1, swap)
    monkeypatch.setattr(wr.os, "open", track_open)
    monkeypatch.setattr(wr.os, "close", track_close)
    if outcome == "error":
        monkeypatch.setattr(wr.os, "unlink", no_unlink)
    result = None
    try:
        result = wr.prune_folder(str(old))
    except PermissionError:
        assert outcome == "error"
    assert result is {"deleted": True, "swapped": False, "kept": False, "error": None}[outcome]
    assert len(opened) == 1 and opened[0] in closed


@pytest.mark.parametrize("call, where", [("remove", STALE), ("unlink", ORPHANS[0])])
@pytest.mark.parametrize("error", [errno.EACCES, errno.ENOENT])
def test_new_code_stops_the_run_on_a_real_delete_error(wa, monkeypatch, call, where, error):
    """A made-up error of the delete itself, after the note has passed (ENOENT: it has just disappeared)."""
    note = _job_note(wa / where)

    def fail(path, *a, **kw):
        raise OSError(error, "made-up error", os.fspath(path))
    monkeypatch.setattr(wr.os, call, fail)
    with pytest.raises(OSError, match="made-up error"):
        _render(wa, monkeypatch, "--prune")
    assert note.exists()


def test_new_code_goes_on_when_a_stale_file_disappears_before_its_check(wa, monkeypatch):
    note, later = _job_note(wa / STALE), _job_note(wa / "Old" / "Old.md")
    real = glob.glob

    def gone(pattern, *a, **kw):
        found = real(pattern, *a, **kw)
        if str(note) in found:
            note.unlink()
        return found
    monkeypatch.setattr(glob, "glob", gone)
    _render(wa, monkeypatch, "--prune")
    assert not later.exists()


# Known limits: these tests pin what is NOT protected. They don't show that it is safe.
def test_limit_after_keeping_a_stale_file_the_run_reaches_prune(wa, monkeypatch):
    """The made-up error stands for a file that can't be deleted. It is kept, so its delete is never tried;
    a renderer that tries it stops there. The later note still has to pass."""
    mine, later = wa / STALE, _job_note(wa / "Old" / "Old.md")
    mine.parent.mkdir()
    mine.write_text("my plan")
    real = os.remove

    def remove(path, *a, **kw):
        if os.path.basename(os.fspath(path)) == mine.name:
            raise PermissionError(errno.EPERM, "made-up error")
        return real(path, *a, **kw)
    monkeypatch.setattr(wr.os, "remove", remove)
    _render(wa, monkeypatch, "--prune")
    assert mine.read_text() == "my plan" and not later.exists()


def test_limit_after_keeping_a_folder_prune_reaches_the_next_one(wa, monkeypatch):
    """As above, for something inside a kept folder that can't be deleted. The folder order is fixed here."""
    photo, later = wa / "My notes" / "trip.md" / "photo.jpg", _job_note(wa / "Old" / "Old.md")
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"photo")
    real_unlink, real_listdir = os.unlink, os.listdir

    def unlink(path, *a, **kw):
        if os.path.basename(os.fspath(path)) == photo.name:
            raise PermissionError(errno.EPERM, "made-up error")
        return real_unlink(path, *a, **kw)
    monkeypatch.setattr(wr.os, "unlink", unlink)
    monkeypatch.setattr(wr.os, "listdir", lambda path=".": sorted(real_listdir(path)))
    _render(wa, monkeypatch, "--prune")
    assert photo.read_bytes() == b"photo" and not later.exists()


def test_limit_a_kept_job_note_can_go_once_my_file_has_moved(wa, tmp_path, monkeypatch):
    note = _job_note(wa / "Old" / "Old.md")
    plan = note.with_name("plan.md")
    plan.write_text("my plan")
    _render(wa, monkeypatch, "--prune")
    assert note.exists() and plan.exists()
    os.rename(plan, tmp_path / "plan.md")
    _render(wa, monkeypatch, "--prune")
    assert not note.parent.exists() and (tmp_path / "plan.md").read_text() == "my plan"


@pytest.mark.parametrize("call, where", [("remove", STALE), ("unlink", ORPHANS[0])])
def test_limit_a_change_after_the_last_check_is_lost(wa, monkeypatch, call, where):
    note = _job_note(wa / where)
    real = getattr(os, call)

    def change_then_delete(path, *a, **kw):
        if os.path.basename(os.fspath(path)) == note.name:
            note.write_text("my edit")
        return real(path, *a, **kw)
    monkeypatch.setattr(wr.os, call, change_then_delete)
    _render(wa, monkeypatch, "--prune")
    assert not note.exists()


@pytest.mark.parametrize("where", [STALE, *ORPHANS])
@pytest.mark.parametrize("change", ["below", "below, like a message", "name"])
def test_edits_that_leave_the_start_matching_are_kept(wa, monkeypatch, where, change):
    """The header check alone let these go; the recorded hash no longer matches, so they stay."""
    note = _job_note(wa / where)
    s = note.read_text()
    note.write_text({"below": s + "\nmy text\n",
                     "below, like a message": s.replace("oldest first\n\n", "oldest first\n\n**my text**\n\n"),
                     "name": s.replace("Old chat", "My name")}[change])
    edited = note.read_bytes()
    _render(wa, monkeypatch, "--prune")
    assert note.read_bytes() == edited


# These stop the run or clean up exactly as before, so they also pass on a name-only renderer.
@pytest.mark.parametrize("content", ["photo", "nothing"])
def test_a_folder_named_like_a_stale_note_still_stops_the_run(wa, monkeypatch, content):
    folder, later = wa / "Misha" / "Misha (trip).md", _job_note(wa / "Old" / "Old.md")
    folder.mkdir(parents=True)
    if content == "photo":
        (folder / "photo.jpg").write_bytes(b"photo")
    before = _tree(folder)
    with pytest.raises(IsADirectoryError):
        _render(wa, monkeypatch, "--prune")
    assert folder.is_dir() and _tree(folder) == before and later.exists()


@pytest.mark.parametrize("account", ["", OTHER])
def test_prune_still_stops_at_a_linked_chat_folder(wa, tmp_path, monkeypatch, account):
    target = _job_note(tmp_path / "outside" / "note.md")
    (wa / account).mkdir(exist_ok=True)
    link = wa / account / "Linked"
    link.symlink_to(target.parent, target_is_directory=True)
    with pytest.raises(OSError, match="symbolic link"):
        _render(wa, monkeypatch, "--prune")
    assert link.is_symlink() and target.exists()


def test_a_link_above_the_notes_is_used_but_not_a_linked_chat_folder(wa, tmp_path, monkeypatch):
    """WhatsApp/ itself may be a link (a vault on another disk). A chat folder that is a link points outside
    the job's own folder, so nothing is written or deleted through it."""
    real, chat = tmp_path / "real" / "WhatsApp", tmp_path / "chat"
    real.mkdir(parents=True)
    wa.rmdir()
    wa.symlink_to(real, target_is_directory=True)
    old = _job_note(wa / "Old" / "Old.md")
    stale = _job_note(chat / "Misha (2019).md")
    (real / "Misha").symlink_to(chat, target_is_directory=True)
    before = _tree(chat)
    _render(wa, monkeypatch, "--prune")
    assert not (real / "Old").exists()
    assert stale.exists() and _tree(chat) == before


def test_a_hard_link_only_loses_the_name_in_the_notes(wa, tmp_path, monkeypatch):
    note = _job_note(wa / "Old" / "Old.md")
    before = note.read_bytes()
    os.link(note, tmp_path / "copy.md")
    _render(wa, monkeypatch, "--prune")
    assert not note.exists() and (tmp_path / "copy.md").read_bytes() == before


@pytest.mark.parametrize("where", [STALE, *ORPHANS])
@pytest.mark.parametrize("change", [
    lambda b: b.replace(b"\n", b"\r\n"),
    lambda b: b.replace(b"\n", b"\r"),
    lambda b: b[:-3],                                     # cut in the middle of the last character
], ids=["CRLF", "CR", "cut later"])
def test_line_endings_and_later_bytes_changed_keep_the_note(wa, monkeypatch, change, where):
    note = _job_note(wa / where, text="Привет 🌳")
    note.write_bytes(change(note.read_bytes()))
    changed = note.read_bytes()
    _render(wa, monkeypatch, "--prune")
    assert note.read_bytes() == changed


# Every kind of id and name the writer puts in as it is; None: the chat has no name.
CHATS = {
    "number": ("12025550199@s.whatsapp.net", None),
    "old group id": ("111-222@g.us", "Old group"),
    "status": ("status@broadcast", None),
    "privacy id": ("999888777@lid", "Lid"),
    "empty id": ("@g.us", "No id"),
    "no domain": ("odd-id", "Odd"),
    "quotes": ("5@s.whatsapp.net", 'The "best" [chat]'),
    "end of the alias": ("5@s.whatsapp.net", 'x"] y'),
    "backslashes": ("5@s.whatsapp.net", "a\\b\\1\\n"),
    "line break": ("5@g.us", "Two\nlines"),
    "Windows line break": ("5@g.us", "Two\r\nlines"),
    "old Mac line break": ("5@g.us", "Two\rlines"),
    "line separator": ("5@g.us", "Two\u2028lines"),
    "next line": ("5@g.us", "Two\u0085lines"),
    "like the header": ("5@g.us", 'x"]\nchat_id: 1\n---\n\n# x'),
    "like a pattern": ("5@g.us", "a.*(b)+?{2} #"),
    "other script": ("5@s.whatsapp.net", "Нина · Сад 🌳"),
    "ends like a year": ("5@g.us", "Trip (2020)"),
    "long": ("5@g.us", "long name " * 7000),
}


@pytest.mark.parametrize("split", [False, True], ids=["one note", "yearly notes"])
@pytest.mark.parametrize("chat", CHATS)
def test_every_kind_of_note_the_renderer_writes_is_still_pruned(wa, monkeypatch, chat, split):
    jid, name = CHATS[chat]
    monkeypatch.setattr(wr, "SPLIT_THRESHOLD", 1 if split else 10000)
    messages = {str(i): {"from_me": False, "timestamp": ts, "sender": "Ola",
                         "data": "**2020-01-01 10:00 · Ola** looks like a header"}
                for i, ts in enumerate((0, TS, TS + 365 * 86400))}
    _render(wa, monkeypatch, chats={jid: {"name": name, "messages": messages}})
    folder = wa / wr.slugify(name or jid.split("@", 1)[0])
    assert len(list(folder.iterdir())) == (3 if split else 1)             # with years: 0, 2020 and 2021
    before = {p: p.stat().st_mtime_ns for p in folder.iterdir()}
    if "\r" not in (name or ""):                                          # a quiet note is not written again
        _render(wa, monkeypatch, chats={jid: {"name": name, "messages": messages}})
        assert {p: p.stat().st_mtime_ns for p in folder.iterdir()} == before
    _render(wa, monkeypatch, "--prune")
    assert not folder.exists()
    assert (wa / "Misha").is_dir() and (wa / OTHER / "Ann" / "Ann.md").exists()


def _chat(name, *days):
    return {"name": name, "messages": {
        str(i): {"from_me": False, "timestamp": TS + d * 86400, "data": f"m{i}"} for i, d in enumerate(days)}}


def test_a_renamed_chat_and_a_merged_one_are_still_cleaned_up(wa, monkeypatch):
    one, two = "12025550199@s.whatsapp.net", "12025550188@s.whatsapp.net"
    _render(wa, monkeypatch, "--prune", chats={one: _chat(None, 0), two: _chat(None, 1)})
    assert (wa / "12025550199" / "12025550199.md").exists() and (wa / "12025550188").exists()
    _render(wa, monkeypatch, "--prune", chats={one: _chat("Alex Example", 0), two: _chat("Alex Example", 1)})
    assert not (wa / "12025550199").exists() and not (wa / "12025550188").exists()
    assert "2 messages" in (wa / "Alex_Example" / "Alex_Example.md").read_text()
    _render(wa, monkeypatch, "--prune")
    assert not (wa / "Alex_Example").exists()


def test_stale_split_notes_are_still_cleaned_up(wa, monkeypatch):
    def names(limit):
        monkeypatch.setattr(wr, "SPLIT_THRESHOLD", limit)
        _render(wa, monkeypatch, chats={"5@s.whatsapp.net": _chat("Alex", 0, 365)})
        return sorted(p.name for p in (wa / "Alex").iterdir())
    assert names(10) == ["Alex.md"]
    assert names(1) == ["Alex (2020).md", "Alex (2021).md"]
    assert names(10) == ["Alex.md"]


def test_folders_that_differ_only_in_case_are_separate_on_this_disk(wa, monkeypatch):
    """On a disk that ignores case, the old and new names are one folder; that case is not fixed or tested."""
    old = _job_note(wa / "misha" / "misha.md")
    if (wa / "MISHA").exists():
        pytest.skip("this disk ignores case")
    _render(wa, monkeypatch, "--prune")
    assert not old.parent.exists() and (wa / "Misha" / "Misha.md").exists()


def test_the_import_still_prunes_once_and_checks_for_other_files():
    with open(os.path.join(_ROOT, "scripts", "whatsapp-import.sh"), encoding="utf-8") as f:
        text = f.read()
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert sum("scripts/whatsapp-render.py" in line and " --prune " in line for line in code) == 1
    assert """NON_MD="$(find "$VAULT_WA" -type f ! -name '*.md' 2>/dev/null | head -5)\"""" in text


def test_another_numbers_media_links_carry_its_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "PROXY_MODE", False)
    path = "/wa/backups/1/Media/WhatsApp Images/IMG-20200312-WA0000.jpg"
    assert wr.media_url(path, S3) == S3 + "/WhatsApp%20Images/IMG-20200312-WA0000.jpg"          # the primary: unchanged
    assert wr.media_url(path, S3, "+12025550143") == S3 + "/%2B12025550143/WhatsApp%20Images/IMG-20200312-WA0000.jpg"
    m = {"from_me": False, "timestamp": TS, "media": True, "data": path, "mime": "image/jpeg", "key_id": "M"}
    obj = {"1@s.whatsapp.net": {"name": "Ann", "messages": {"1": m}}}
    mine = next(wr.records_from(obj, S3, {}, "79005550101", "79005550101"))
    other = next(wr.records_from(obj, S3, {}, "12025550143", "79005550101"))
    assert "%2B" not in mine["media_url"] and "/%2B12025550143/" in other["media_url"]


def test_the_import_uploads_another_numbers_media_to_its_folder():
    with open(os.path.join(_ROOT, "scripts", "whatsapp-import.sh"), encoding="utf-8") as f:
        src = f.read()
    assert 'DEST="$S3_MEDIA"; [ "$N" = "$PRIMARY" ] || DEST="$S3_MEDIA/+$N"' in src
    assert src.count('"$MD" "$DEST"') == 2 and '"$MD" "$S3_MEDIA"' not in src
