# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for whatsapp-importer/wa_increments.py: decoding msgstore-increment-N.db (zip of header.json +
protobuf messages.bin) and merging it onto the exporter's result.json. Synthetic data only."""
import importlib.util
import json
import os
import zipfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "wa_increments", os.path.join(_ROOT, "whatsapp-importer", "wa_increments.py"))
wi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wi)

BASE_TS = 1791500000          # newest message of the "full" backup
PHONE = "15550001111@s.whatsapp.net"
GROUP = "120363000000000001@g.us"


# ---------------- tiny protobuf encoder (mirror of the decoder's wire format)
def _v(n: int) -> bytes:
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def f_int(no, n):
    return _v(no << 3) + _v(n)


def f_bytes(no, b):
    if isinstance(b, str):
        b = b.encode()
    return _v(no << 3 | 2) + _v(len(b)) + b


def key(jid, kid, from_me=False, participant=""):
    k = f_bytes(1, jid) + f_int(2, int(from_me)) + f_bytes(3, kid)
    return k + (f_bytes(4, participant) if participant else b"")


def wmi(jid, kid, ts, message=b"", from_me=False, participant="", reactions=()):
    out = f_bytes(1, key(jid, kid, from_me)) + f_int(3, ts)
    if message:
        out += f_bytes(2, message)
    if participant:
        out += f_bytes(5, participant)
    for r in reactions:
        out += f_bytes(41, r)
    return out


def text(t):
    return f_bytes(1, t)


def image(sha: bytes, caption=""):
    return f_bytes(3, f_bytes(2, "image/jpeg") + (f_bytes(3, caption) if caption else b"") + f_bytes(4, sha))


def conv(cid, *msgs):
    """msgs: (wmi_bytes, order_id)"""
    out = f_bytes(1, cid)
    for w, order in msgs:
        out += f_bytes(2, f_bytes(1, w) + f_int(2, order))
    return out


def messages_bin(*chunks):
    out = b""
    for convs in chunks:
        c = f_int(1, 2) + b"".join(f_bytes(2, x) for x in convs)
        out += _v(len(c)) + c
    return out


def make_inc(path, created_s, chunks=(), deleted=(), jid_rows=None, jid_map=None, chats=()):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("header.json", json.dumps({"header": {"creation_date": created_s * 1000}}))
        z.writestr("messages.bin", messages_bin(*chunks))
        if deleted:
            z.writestr("deletedMessages_1.json", json.dumps({"deleted_ids": list(deleted)}))
        if jid_rows:
            z.writestr("jid_modified_1.json", json.dumps(
                {"jid": [{"_id": k, "raw_string": v} for k, v in jid_rows.items()]}))
        if jid_map:
            z.writestr("jid_map_modified_1.json", json.dumps(
                {"jid_map": [{"lid_row_id": k, "jid_row_id": v} for k, v in jid_map.items()]}))
        if chats:
            z.writestr("chat_modified_1.json", json.dumps({"chat": list(chats)}))
    return wi.read_increment(str(path))


def base_result():
    def m(kid, ts, data, media=False):
        return {"from_me": False, "timestamp": ts, "key_id": kid, "data": data, "media": media,
                "caption": None, "mime": "media" if media else None, "reactions": {}, "sender": None}
    return {
        PHONE: {"name": None, "type": "android", "messages": {
            "10": m("K10", BASE_TS - 100, "hello"),
            "11": m("K11", BASE_TS, "/wa/Media/IMG-1.jpg", media=True)}},
        GROUP: {"name": "Team", "type": "android", "messages": {"12": m("K12", BASE_TS - 50, "hi all")}},
    }


def all_keys(res):
    return [(j, m["key_id"]) for j, c in res.items() for m in c["messages"].values()]


# ---------------- decoding
def test_decode_text_media_and_chunks(tmp_path):
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 10, chunks=[
        [conv(PHONE, (wmi(PHONE, "A", BASE_TS + 1, text("one")), 20))],
        [conv(PHONE, (wmi(PHONE, "B", BASE_TS + 2_000, image(b"\x01" * 32, "cap")), 21))]])
    a, b = inc["messages"]
    assert (a["key"]["id"], a["content"]["text"], a["order_id"], a["chat"]) == ("A", "one", 20, PHONE)
    assert b["content"]["kind"] == "image" and b["content"]["text"] == "cap"
    assert b["content"]["sha256"] == "01" * 32 and b["content"]["mime"] == "image/jpeg"
    assert inc["created_ms"] == (BASE_TS + 10) * 1000


def test_millisecond_timestamps_normalised(tmp_path):
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 10,
                   chunks=[[conv(PHONE, (wmi(PHONE, "A", (BASE_TS + 5) * 1000, text("x")), 20))]])
    assert inc["messages"][0]["ts"] == BASE_TS + 5


# ---------------- merge semantics
def test_new_messages_added_and_newest_advances(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 3600, chunks=[[
        conv(PHONE, (wmi(PHONE, "N1", BASE_TS + 60, text("new")), 30))]])
    s = wi.merge_increments(res, [inc])
    assert s["added"] == 1 and s["applied"] == ["msgstore-increment-1.db"]
    assert res[PHONE]["messages"]["30"]["data"] == "new"
    assert res[PHONE]["messages"]["30"]["key_id"] == "N1"
    assert s["newest"] == BASE_TS + 60 and s["base_newest"] == BASE_TS


def test_dedupe_by_chat_and_key_id_newest_increment_wins(tmp_path):
    res = base_result()
    older = make_inc(tmp_path / "msgstore-increment-2.db", BASE_TS + 100, chunks=[[
        conv(PHONE, (wmi(PHONE, "N1", BASE_TS + 60, text("v1")), 30),
             (wmi(PHONE, "K10", BASE_TS - 100, text("hello (edited)")), 10))]])
    newer = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 200, chunks=[[
        conv(PHONE, (wmi(PHONE, "N1", BASE_TS + 60, text("v2")), 30))]])
    s = wi.merge_increments(res, [newer, older])       # file order must not matter
    keys = all_keys(res)
    assert len(keys) == len(set(keys)) == 4
    assert res[PHONE]["messages"]["30"]["data"] == "v2"
    assert res[PHONE]["messages"]["10"]["data"] == "hello (edited)"
    assert s["applied"] == ["msgstore-increment-2.db", "msgstore-increment-1.db"]
    assert (s["added"], s["updated"]) == (1, 2)


def test_same_key_id_in_other_chat_is_a_different_message(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(GROUP, (wmi(GROUP, "K10", BASE_TS + 5, text("same id, other chat"), participant=PHONE), 40))]])
    wi.merge_increments(res, [inc])
    assert res[GROUP]["messages"]["40"]["data"] == "same id, other chat"
    assert res[PHONE]["messages"]["10"]["data"] == "hello"


def test_stale_increment_older_than_full_db_is_skipped(tmp_path):
    res = base_result()
    stale = make_inc(tmp_path / "msgstore-increment-6.db", BASE_TS - 3600, chunks=[[
        conv(PHONE, (wmi(PHONE, "K10", BASE_TS - 100, text("OLD STATE")), 10),
             (wmi(PHONE, "S1", BASE_TS - 4000, text("old")), 9))]], deleted=[11])
    s = wi.merge_increments(res, [stale])
    assert s["stale"] == ["msgstore-increment-6.db"] and s["applied"] == []
    assert res[PHONE]["messages"]["10"]["data"] == "hello" and "11" in res[PHONE]["messages"]


def test_existing_media_path_is_never_lost(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(PHONE, (wmi(PHONE, "K11", BASE_TS, image(b"\x02" * 32, "late caption")), 11))]])
    wi.merge_increments(res, [inc])
    m = res[PHONE]["messages"]["11"]
    assert m["data"] == "/wa/Media/IMG-1.jpg" and m["media"] and m["caption"] == "late caption"


def test_new_media_resolved_by_sha256(tmp_path):
    media = tmp_path / "Media" / "WhatsApp Images"
    media.mkdir(parents=True)
    (media / "IMG-new.jpg").write_bytes(b"jpegbytes")
    import hashlib
    sha = hashlib.sha256(b"jpegbytes").digest()
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(PHONE, (wmi(PHONE, "M1", BASE_TS + 5, image(sha)), 31),
             (wmi(PHONE, "M2", BASE_TS + 6, image(b"\x09" * 32)), 32))]])
    s = wi.merge_increments(res, [inc], media_root=str(tmp_path / "Media"))
    assert res[PHONE]["messages"]["31"]["data"].endswith("IMG-new.jpg")
    assert res[PHONE]["messages"]["32"]["data"] == wi.MEDIA_MISSING and res[PHONE]["messages"]["32"]["media"]
    assert (s["media_found"], s["media_missing"]) == (1, 1)


def test_deleted_ids_remove_rows(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, deleted=[12])
    s = wi.merge_increments(res, [inc])
    assert "12" not in res[GROUP]["messages"] and s["deleted"] == 1


def test_lid_chat_maps_to_phone_jid(tmp_path):
    res = base_result()
    lid = "99999@lid"
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100,
                   chunks=[[conv(lid, (wmi(lid, "L1", BASE_TS + 9, text("via lid")), 33))]],
                   jid_rows={7: lid, 8: PHONE}, jid_map={7: 8})
    wi.merge_increments(res, [inc])
    assert lid not in res and res[PHONE]["messages"]["33"]["data"] == "via lid"


def test_reaction_edit_and_revoke_target_existing(tmp_path):
    res = base_result()
    react = f_bytes(46, f_bytes(1, key(PHONE, "K10", True)) + f_bytes(2, "👍"))
    edit = f_bytes(12, f_bytes(1, key(GROUP, "K12")) + f_int(2, 14) + f_bytes(14, text("hi all!")))
    revoke = f_bytes(12, f_bytes(1, key(PHONE, "K11")) + f_int(2, 0))
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(PHONE, (wmi(PHONE, "R1", BASE_TS + 1, react, from_me=True), 50),
             (wmi(PHONE, "R2", BASE_TS + 2, revoke), 52)),
        conv(GROUP, (wmi(GROUP, "E1", BASE_TS + 3, edit), 51))]])
    s = wi.merge_increments(res, [inc])
    assert res[PHONE]["messages"]["10"]["reactions"] == {"You": "👍"}
    assert res[GROUP]["messages"]["12"]["data"] == "hi all!"
    assert res[PHONE]["messages"]["11"]["data"] is None and not res[PHONE]["messages"]["11"]["media"]
    assert len(all_keys(res)) == 3                      # protocol rows are not messages
    assert (s["reactions"], s["edits"], s["revokes"]) == (1, 1, 1)


def test_group_sender_uses_chat_name_or_digits(tmp_path):
    res = base_result()
    res["15550002222@s.whatsapp.net"] = {"name": "Bob", "messages": {}}
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(GROUP, (wmi(GROUP, "G1", BASE_TS + 1, text("a"), participant="15550002222@s.whatsapp.net"), 60),
             (wmi(GROUP, "G2", BASE_TS + 2, text("b"), participant="15550003333@s.whatsapp.net"), 61))]])
    wi.merge_increments(res, [inc])
    assert res[GROUP]["messages"]["60"]["sender"] == "Bob"
    assert res[GROUP]["messages"]["61"]["sender"] == "15550003333"


def test_cli_rewrites_result_and_writes_status(tmp_path):
    db = tmp_path / "Databases"
    db.mkdir()
    make_inc(db / "msgstore-increment-1.db", BASE_TS + 100,
             chunks=[[conv(PHONE, (wmi(PHONE, "C1", BASE_TS + 7, text("cli")), 70))]])
    rp = tmp_path / "result.json"
    rp.write_text(json.dumps(base_result()))
    st = tmp_path / "st.json"
    assert wi.main([str(rp), str(db), "--status", str(st)]) == 0
    assert json.loads(rp.read_text())[PHONE]["messages"]["70"]["data"] == "cli"
    assert json.loads(st.read_text())["newest"] == BASE_TS + 7


def test_cli_fails_on_corrupt_increment(tmp_path):
    db = tmp_path / "Databases"
    db.mkdir()
    (db / "msgstore-increment-1.db").write_bytes(b"not a zip")
    rp = tmp_path / "result.json"
    rp.write_text(json.dumps(base_result()))
    assert wi.main([str(rp), str(db)]) != 0


def test_stub_and_unknown_rows_are_not_added(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100, chunks=[[
        conv(PHONE, (wmi(PHONE, "S1", BASE_TS + 1), 80),                      # system stub, no body
             (wmi(PHONE, "U1", BASE_TS + 2, f_bytes(2, b"\x08\x01")), 81))]])  # unknown type
    s = wi.merge_increments(res, [inc])
    assert len(all_keys(res)) == 3 and s["skipped"] == 2


# ---------------- groups and downloads since the full backup
NEW_GROUP = "120363000000000002@g.us"


def test_a_group_created_since_the_full_backup_is_named_by_its_subject(tmp_path):
    res = base_result()
    inc = make_inc(tmp_path / "msgstore-increment-1.db", BASE_TS + 100,
                   chunks=[[conv(NEW_GROUP, (wmi(NEW_GROUP, "N1", BASE_TS + 5, text("first"),
                                                  participant="15550002222@s.whatsapp.net"), 90))]],
                   jid_rows={21: NEW_GROUP, 22: GROUP},
                   chats=[{"_id": 5, "jid_row_id": 21, "subject": "Trip"},
                          {"_id": 6, "jid_row_id": 22, "subject": "Team (renamed)"},
                          {"_id": 7, "jid_row_id": 21, "subject": None}])
    wi.merge_increments(res, [inc])
    assert res[NEW_GROUP]["name"] == "Trip" and res[NEW_GROUP]["messages"]["90"]["data"] == "first"
    assert res[GROUP]["name"] == "Team (renamed)"                       # a rename since the full backup, too
    assert res[PHONE]["name"] is None


def test_cli_fails_when_a_downloaded_increment_was_not_decrypted(tmp_path, capsys):
    enc, db = tmp_path / "Databases", tmp_path / "Decrypted"
    enc.mkdir()
    db.mkdir()
    for k in (1, 2):
        (enc / f"msgstore-increment-{k}.db.crypt15").write_bytes(b"ciphertext")
    make_inc(db / "msgstore-increment-1.db", BASE_TS + 100,
             chunks=[[conv(PHONE, (wmi(PHONE, "C1", BASE_TS + 7, text("cli")), 70))]])
    rp = tmp_path / "result.json"
    rp.write_text(json.dumps(base_result()))
    assert wi.main([str(rp), str(db), "--encrypted-dir", str(enc)]) == 2
    assert "msgstore-increment-2.db.crypt15" in capsys.readouterr().err
    assert json.loads(rp.read_text()) == base_result()                   # nothing half-applied
    make_inc(db / "msgstore-increment-2.db", BASE_TS + 200)
    assert wi.main([str(rp), str(db), "--encrypted-dir", str(enc)]) == 0


def test_import_replaces_the_result_only_after_the_increments_applied():
    """import.sh: the exporter's output and the increments go to a new file that replaces result.<N>.json only
    when both succeeded. Otherwise the render would cut the notes back to the last full backup, and the number
    reports why (health: "increments_unread")."""
    with open(os.path.join(_ROOT, "whatsapp-importer", "import.sh"), encoding="utf-8") as f:
        sh = f.read()
    export = sh.index('--json "$NEW"')
    apply = sh.index('wa_increments.py "$NEW" "$DEC/Databases" --encrypted-dir "$OUT/Databases"')
    fail = sh.index("because increments_unread", apply)
    replace = sh.index('mv -f "$NEW" "$WA/result.$N.json"')
    assert export < apply < fail < replace
    assert sh.count('"$WA/result.$N.json"') == 1                          # nothing else writes the result
