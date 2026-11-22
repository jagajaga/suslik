# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the WhatsApp renderer (scripts/whatsapp-render.py) — now matching the Telegram vault
format: WhatsApp/<slug>/<slug>.md (or <slug> (YYYY).md when split), oldest-first, YAML frontmatter,
`**date · sender**` blocks, ![label](url) media embeds. No network/DB — synthetic exporter JSON."""
import importlib.util
import json
import os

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
    (wa / "79005550101" / "79005550101.md").write_text("old")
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
    (wa / "+12025550143" / "Gone" / "Gone.md").write_text("old")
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
