#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Apply WhatsApp incremental backups (msgstore-increment-N.db) on top of the exporter's result.json.

What an increment is (WhatsApp Android >= 2.25, crypt14/crypt15 alike): since 2025 WhatsApp no
longer re-uploads the whole msgstore.db every day. It uploads a FULL msgstore.db now and then and,
for every daily backup in between, a small msgstore-increment-<N>.db. Decrypted (same key, same
crypt15 container as the full DB) an increment is NOT SQLite but a ZIP of:

  header.json      creation_date (ms) + counts; lists the per-table JSON files below
  messages.bin     new AND changed message rows since the previous backup: varint-length-delimited
                   protobuf chunks, each a WhatsApp-Web `HistorySync` (conversations[].messages[]
                   = {WebMessageInfo message = 1; uint64 msgOrderId = 2}); msgOrderId == the row
                   `_id` in msgstore.db's `message` table (== the exporter's per-chat message key)
  deletedMessages_1.json  {"deleted_ids": [message._id, ...]} rows removed since the previous backup
  <table>_modified_N.json / <table>_deleted_N.json  row-level changes of other tables (jid, jid_map,
                   chat, receipts, call_log, ...)

Each increment is a delta against the PREVIOUS backup, so they are applied oldest -> newest by
header creation_date, and a later state of the same message wins. Increments older than the full
DB are stale leftovers and are skipped. Nothing upstream (wabdd 0.1.7, whatsapp-chat-exporter
0.13.1, wa-crypt-tools) merges them; this module does, stdlib only (own protobuf wire decoder).

Messages are de-duplicated by the stable key (chat jid, message key id). Usage (in the container):
  wa_increments.py RESULT_JSON DECRYPTED_DATABASES_DIR [--media-root DIR] [--status FILE]
"""
import argparse
import hashlib
import json
import os
import struct
import sys
import zipfile
from datetime import datetime, timezone

MEDIA_MISSING = "The media is missing"


# ---------------------------------------------------------------- protobuf wire format
def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        if i >= len(b):
            raise ValueError("truncated varint")
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        s += 7
        if not x & 0x80:
            return r, i


def pb_fields(b: bytes) -> list[tuple[int, int, object]]:
    """Decode one protobuf message into [(field_no, wire_type, value)] (no schema needed)."""
    out, i = [], 0
    while i < len(b):
        key, i = _varint(b, i)
        f, t = key >> 3, key & 7
        if t == 0:
            v, i = _varint(b, i)
        elif t == 2:
            n, i = _varint(b, i)
            if i + n > len(b):
                raise ValueError("truncated field")
            v, i = b[i:i + n], i + n
        elif t == 1:
            v, i = b[i:i + 8], i + 8
        elif t == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError(f"unsupported wire type {t}")
        out.append((f, t, v))
    return out


def _first(fs, no, default=None):
    for f, _, v in fs:
        if f == no:
            return v
    return default


def _all(fs, no):
    return [v for f, _, v in fs if f == no]


def _str(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else ""


def split_chunks(blob: bytes) -> list[bytes]:
    """messages.bin = varint length + HistorySync chunk, repeated."""
    out, i = [], 0
    while i < len(blob):
        n, i = _varint(blob, i)
        if i + n > len(blob):
            raise ValueError("truncated chunk")
        out.append(blob[i:i + n])
        i += n
    return out


# ---------------------------------------------------------------- WhatsApp message decoding
# Message field numbers (WAProto): media kinds carry (mimetype, caption, fileSha256) field numbers.
_MEDIA = {3: ("image", 2, 3, 4), 7: ("document", 2, 20, 4), 8: ("audio", 2, None, 3),
          9: ("video", 2, 7, 3), 26: ("sticker", 5, None, 2), 66: ("video", 2, 7, 3)}
_WRAPPERS = (37, 53, 55, 58, 59)     # viewOnce / ephemeral / edited / viewOnceV2(Ext): {1: Message}
_POLLS = (49, 60, 64)


def _key(b: bytes) -> dict:
    fs = pb_fields(b)
    return {"jid": _str(_first(fs, 1)), "from_me": bool(_first(fs, 2, 0)),
            "id": _str(_first(fs, 3)), "participant": _str(_first(fs, 4))}


def decode_content(b: bytes, depth: int = 0) -> dict:
    """Message proto -> {kind, text, mime, sha256, filename, edit, revoke, reaction}."""
    fs = pb_fields(b)
    for no in _WRAPPERS:
        inner = _first(fs, no)
        if inner is not None and depth < 4:
            inner_msg = _first(pb_fields(inner), 1)
            if inner_msg is not None:
                return decode_content(inner_msg, depth + 1)
    if (v := _first(fs, 1)) is not None:
        return {"kind": "text", "text": _str(v)}
    if (v := _first(fs, 6)) is not None:
        return {"kind": "text", "text": _str(_first(pb_fields(v), 1))}
    for no, (kind, mime_no, cap_no, sha_no) in _MEDIA.items():
        if (v := _first(fs, no)) is not None:
            mf = pb_fields(v)
            sha = _first(mf, sha_no)
            return {"kind": kind, "mime": _str(_first(mf, mime_no)),
                    "text": _str(_first(mf, cap_no)) if cap_no else "",
                    "sha256": sha.hex() if isinstance(sha, bytes) else "",
                    "filename": _str(_first(mf, 8)) if kind == "document" else ""}
    if (v := _first(fs, 4)) is not None:
        mf = pb_fields(v)
        return {"kind": "contact", "text": "👤 " + _str(_first(mf, 1)), "mime": "text/x-vcard"}
    if (v := _first(fs, 5)) is not None:
        mf = pb_fields(v)
        lat, lng = _first(mf, 1), _first(mf, 2)
        parts = [_str(_first(mf, 3)), _str(_first(mf, 4))]
        if isinstance(lat, bytes) and isinstance(lng, bytes) and len(lat) == 8 == len(lng):
            parts.append(f"{struct.unpack('<d', lat)[0]:.6f},{struct.unpack('<d', lng)[0]:.6f}")
        return {"kind": "text", "text": "📍 " + " ".join(p for p in parts if p)}
    for no in _POLLS:
        if (v := _first(fs, no)) is not None:
            return {"kind": "text", "text": "📊 " + _str(_first(pb_fields(v), 2))}
    if (v := _first(fs, 46)) is not None:                           # standalone reaction
        mf = pb_fields(v)
        k = _first(mf, 1)
        return {"kind": "reaction", "target": _key(k) if k else None, "text": _str(_first(mf, 2))}
    if (v := _first(fs, 12)) is not None:                           # protocol: revoke / edit
        mf = pb_fields(v)
        k, typ = _first(mf, 1), _first(mf, 2, 0)
        target = _key(k) if k else None
        if typ == 14 and (em := _first(mf, 14)) is not None:
            return {"kind": "edit", "target": target, "text": decode_content(em, depth + 1).get("text", "")}
        if typ == 0:
            return {"kind": "revoke", "target": target}
        return {"kind": "protocol"}
    return {"kind": "other", "text": ""}


def decode_wmi(b: bytes) -> dict:
    """WebMessageInfo -> flat dict."""
    fs = pb_fields(b)
    k = _first(fs, 1)
    key = _key(k) if k else {"jid": "", "from_me": False, "id": "", "participant": ""}
    msg = _first(fs, 2)
    content = decode_content(msg) if msg is not None else {"kind": "stub", "text": ""}
    reactions = []
    for r in _all(fs, 41):
        rf = pb_fields(r)
        rk = _first(rf, 1)
        reactions.append({"key": _key(rk) if rk else {}, "text": _str(_first(rf, 2))})
    ts = _first(fs, 3, 0)
    return {"key": key, "ts": ts / 1000 if ts > 9_999_999_999 else ts,
            "participant": _str(_first(fs, 5)) or key["participant"],
            "push_name": _str(_first(fs, 19)), "content": content, "reactions": reactions}


def read_increment(path: str) -> dict:
    """Decrypted increment zip -> {created_ms, messages[], deleted_ids[], jid_rows{}, jid_map{}}."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        header = json.loads(z.read("header.json"))
        msgs = []
        if "messages.bin" in names:
            for chunk in split_chunks(z.read("messages.bin")):
                for conv in _all(pb_fields(chunk), 2):
                    cf = pb_fields(conv)
                    cid = _str(_first(cf, 1))
                    for hm in _all(cf, 2):
                        hf = pb_fields(hm)
                        wmi = _first(hf, 1)
                        if wmi is None:
                            continue
                        m = decode_wmi(wmi)
                        m["chat"] = cid or m["key"]["jid"]
                        m["order_id"] = _first(hf, 2)
                        msgs.append(m)
        deleted, jid_rows, jid_map, subjects = [], {}, {}, {}
        for n in sorted(names):
            if n.startswith("deletedMessages_"):
                deleted += json.loads(z.read(n)).get("deleted_ids", [])
            elif n.startswith("jid_modified_"):
                for r in json.loads(z.read(n)).get("jid", []):
                    jid_rows[r["_id"]] = r.get("raw_string")
            elif n.startswith("jid_map_modified_"):
                for r in json.loads(z.read(n)).get("jid_map", []):
                    jid_map[r["lid_row_id"]] = r["jid_row_id"]
            elif n.startswith("chat_modified_"):
                for r in json.loads(z.read(n)).get("chat", []):
                    if r.get("subject") and r.get("jid_row_id") is not None:
                        subjects[r["jid_row_id"]] = r["subject"]
    return {"path": path, "created_ms": int(header.get("header", {}).get("creation_date", 0)),
            "messages": msgs, "deleted_ids": deleted, "jid_rows": jid_rows, "jid_map": jid_map,
            "subjects": subjects}


def lid_map_from_db(db_path: str) -> tuple[dict, dict]:
    """(jid._id -> raw_string, lid row id -> phone row id) from the full msgstore.db."""
    import sqlite3
    if not db_path or not os.path.exists(db_path):
        return {}, {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = dict(con.execute("SELECT _id, raw_string FROM jid"))
        try:
            jm = dict(con.execute("SELECT lid_row_id, jid_row_id FROM jid_map"))
        except sqlite3.OperationalError:
            jm = {}
    finally:
        con.close()
    return rows, jm


# ---------------------------------------------------------------- merge
def newest_ts(result: dict) -> float:
    best = 0.0
    for chat in result.values():
        for m in (chat.get("messages") or {}).values():
            try:
                best = max(best, float(m.get("timestamp") or 0))
            except (TypeError, ValueError):
                pass
    return best / 1000 if best > 9_999_999_999 else best


def index_media(root: str, since: float) -> dict:
    """sha256(plaintext) -> path for media files modified at/after `since` (only new files)."""
    out = {}
    if not root or not os.path.isdir(root):
        return out
    for d, _, files in os.walk(root):
        for f in files:
            if f.endswith((".mcrypt1", "-metadata")):
                continue
            p = os.path.join(d, f)
            try:
                if os.path.getmtime(p) < since:
                    continue
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for blk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(blk)
                out[h.hexdigest()] = p
            except OSError:
                continue
    return out


class Merger:
    def __init__(self, result: dict, jid_rows: dict | None = None, jid_map: dict | None = None,
                 media_index: dict | None = None):
        self.result = result
        self.jid_rows = dict(jid_rows or {})
        self.jid_map = dict(jid_map or {})
        self.media_index = media_index or {}
        self.raw_to_row = {s: r for r, s in self.jid_rows.items()}
        self.index = {}                    # (chat jid, key id) -> (chat jid, msg id)
        self.by_row = {}                   # message _id (str) -> (chat jid, msg id)
        for jid, chat in result.items():
            for mid, m in (chat.get("messages") or {}).items():
                if isinstance(m, dict) and m.get("key_id"):
                    self.index.setdefault((jid, str(m["key_id"])), (jid, mid))
                self.by_row.setdefault(str(mid), (jid, mid))
        self.stats = {"added": 0, "updated": 0, "deleted": 0, "reactions": 0, "edits": 0,
                      "revokes": 0, "skipped": 0, "media_found": 0, "media_missing": 0}

    # jid normalisation: map a LID (privacy id) to the phone jid exactly like the exporter does
    def norm(self, jid: str) -> str:
        if not jid or not jid.endswith("@lid"):
            return jid
        lid_row = self.raw_to_row.get(jid)
        phone_row = self.jid_map.get(lid_row) if lid_row is not None else None
        return self.jid_rows.get(phone_row) or jid

    def _sender_name(self, jid: str) -> str:
        jid = self.norm(jid)
        chat = self.result.get(jid)
        name = chat.get("name") if isinstance(chat, dict) else None
        return name or (jid.split("@", 1)[0] if "@" in jid else jid)

    def _find(self, chat: str, key_id: str):
        return self.index.get((chat, key_id))

    def _chat(self, jid: str) -> dict:
        if jid not in self.result:
            self.result[jid] = {"name": None, "type": "android", "my_avatar": None,
                                "their_avatar": None, "their_avatar_thumb": None, "status": None,
                                "media_base": "", "messages": {}}
        return self.result[jid]

    def _reactions(self, m: dict) -> dict:
        out = {}
        for r in m["reactions"]:
            if not r.get("text"):
                continue
            k = r.get("key") or {}
            who = "You" if k.get("from_me") else self._sender_name(k.get("participant") or k.get("jid") or "")
            out[who or "Unknown"] = r["text"]
        return out

    def _record(self, m: dict, chat: str) -> dict:
        c = m["content"]
        ts = float(m["ts"] or 0)
        is_group = chat.endswith("@g.us")
        rec = {"from_me": m["key"]["from_me"], "timestamp": ts,
               "time": datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M") if ts else "",
               "media": False, "key_id": m["key"]["id"], "meta": False, "data": c.get("text") or None,
               "sender": None, "safe": False, "mime": None, "message_type": None,
               "received_timestamp": None, "read_timestamp": None, "reply": None,
               "quoted_data": None, "caption": None, "thumb": None,
               "sticker": c["kind"] == "sticker", "reactions": self._reactions(m),
               "source": "increment"}
        if is_group and not m["key"]["from_me"]:
            p = m.get("participant") or ""
            rec["sender"] = (self._sender_name(p) if p else None) or m.get("push_name") or None
        if c["kind"] in _MEDIA_KINDS:
            path = self.media_index.get(c.get("sha256") or "")
            self.stats["media_found" if path else "media_missing"] += 1
            rec.update(media=True, meta=True, mime=c.get("mime") or "media",
                       data=path or MEDIA_MISSING, caption=c.get("text") or None)
        return rec

    def apply(self, inc: dict) -> None:
        self.jid_rows.update(inc.get("jid_rows") or {})
        self.raw_to_row.update({s: r for r, s in (inc.get("jid_rows") or {}).items()})
        self.jid_map.update(inc.get("jid_map") or {})
        for rid in inc.get("deleted_ids") or []:
            hit = self.by_row.pop(str(rid), None)
            if hit and hit[1] in self.result.get(hit[0], {}).get("messages", {}):
                old = self.result[hit[0]]["messages"].pop(hit[1])
                self.index.pop((hit[0], str(old.get("key_id"))), None)
                self.stats["deleted"] += 1
        for m in inc["messages"]:
            self.upsert(m)
        # A group's name is its subject (as the exporter names it from a full backup): a group created or
        # renamed since the full backup is named from the increment's chat rows, not left as its bare id.
        for row, subject in (inc.get("subjects") or {}).items():
            jid = self.norm(self.jid_rows.get(row) or "")
            if jid.endswith("@g.us") and jid in self.result:
                self.result[jid]["name"] = subject

    def upsert(self, m: dict) -> None:
        c = m["content"]
        chat = self.norm(m.get("chat") or m["key"]["jid"])
        if c["kind"] in ("reaction", "edit", "revoke"):
            t = c.get("target") or {}
            hit = self._find(self.norm(t.get("jid") or chat), t.get("id", ""))
            if not hit:
                self.stats["skipped"] += 1
                return
            tgt = self.result[hit[0]]["messages"][hit[1]]
            if c["kind"] == "reaction":
                who = "You" if m["key"]["from_me"] else self._sender_name(m.get("participant") or chat)
                tgt.setdefault("reactions", {})
                if c.get("text"):
                    tgt["reactions"][who] = c["text"]
                else:
                    tgt["reactions"].pop(who, None)
                self.stats["reactions"] += 1
            elif c["kind"] == "edit":
                if tgt.get("media"):
                    tgt["caption"] = c.get("text") or tgt.get("caption")
                else:
                    tgt["data"] = c.get("text") or tgt.get("data")
                self.stats["edits"] += 1
            else:
                tgt.update(data=None, caption=None, media=False, meta=True)
                self.stats["revokes"] += 1
            return
        if c["kind"] in ("stub", "protocol", "other") or not m["key"]["id"]:
            self.stats["skipped"] += 1
            return
        new = self._record(m, chat)
        hit = self._find(chat, m["key"]["id"])
        if hit:                                            # newest wins, but never lose media refs
            cur = self.result[hit[0]]["messages"][hit[1]]
            if cur.get("media"):
                if new.get("caption"):
                    cur["caption"] = new["caption"]
                if cur.get("data") == MEDIA_MISSING and new["data"] != MEDIA_MISSING:
                    cur["data"] = new["data"]
            elif new.get("data"):
                cur["data"] = new["data"]
            if new["reactions"]:
                cur["reactions"] = new["reactions"]
            self.stats["updated"] += 1
            return
        mid = str(m.get("order_id") or "")
        msgs = self._chat(chat)["messages"]
        if not mid or mid in msgs or mid in self.by_row:
            mid = f"inc-{m['key']['id']}"
        msgs[mid] = new
        self.index[(chat, m["key"]["id"])] = (chat, mid)
        self.by_row[mid] = (chat, mid)
        self.stats["added"] += 1


_MEDIA_KINDS = {"image", "document", "audio", "video", "sticker"}


def increment_paths(db_dir: str) -> list[str]:
    if not os.path.isdir(db_dir):
        return []
    return [os.path.join(db_dir, f) for f in sorted(os.listdir(db_dir))
            if f.startswith("msgstore-increment-") and f.endswith(".db")]


def merge_increments(result: dict, incs: list[dict], base_db: str = "", media_root: str = "",
                     base_newest: float | None = None) -> dict:
    """Apply increments (oldest->newest) onto result in place. Returns a summary dict."""
    base_newest = newest_ts(result) if base_newest is None else base_newest
    rows, jm = lid_map_from_db(base_db)
    applied, stale = [], []
    fresh = []
    for inc in sorted(incs, key=lambda x: x["created_ms"]):
        # an increment created before the newest message of the full DB predates that full backup
        (stale if inc["created_ms"] / 1000 <= base_newest else fresh).append(inc)
    media_index = index_media(media_root, base_newest - 86400) if fresh and media_root else {}
    mg = Merger(result, rows, jm, media_index)
    for inc in fresh:
        mg.apply(inc)
        applied.append(os.path.basename(inc["path"]))
    return {"base_newest": base_newest, "newest": newest_ts(result), "applied": applied,
            "stale": [os.path.basename(i["path"]) for i in stale],
            "newest_increment_ms": max((i["created_ms"] for i in incs), default=0), **mg.stats}


def undecrypted(db_dir: str, encrypted_dir: str) -> list[str]:
    """Downloaded increments (msgstore-increment-N.db.crypt14/15) with no decrypted msgstore-increment-N.db:
    wabdd reports a file it cannot decrypt and still exits 0, so a missing one would silently be skipped."""
    if not encrypted_dir or not os.path.isdir(encrypted_dir):
        return []
    have = {os.path.basename(p) for p in increment_paths(db_dir)}
    out = []
    for f in sorted(os.listdir(encrypted_dir)):
        base, dot, ext = f.rpartition(".")
        if f.startswith("msgstore-increment-") and dot and ext.startswith("crypt") and base.endswith(".db"):
            if base not in have:
                out.append(f)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("result")
    ap.add_argument("db_dir", help="decrypted Databases/ dir (msgstore.db + msgstore-increment-N.db)")
    ap.add_argument("--media-root", default="")
    ap.add_argument("--status", default="", help="write a JSON summary here")
    ap.add_argument("--encrypted-dir", default="",
                    help="the downloaded Databases/ dir: every increment there must have been decrypted")
    a = ap.parse_args(argv)
    missing = undecrypted(a.db_dir, a.encrypted_dir)
    if missing:
        print(f"  ! not decrypted: {', '.join(missing)} (messages after the last full backup would be missing)",
              file=sys.stderr)
        return 2
    with open(a.result, encoding="utf-8") as f:
        result = json.load(f)
    incs = []
    for p in increment_paths(a.db_dir):
        try:
            incs.append(read_increment(p))
        except (zipfile.BadZipFile, KeyError, ValueError, json.JSONDecodeError) as e:
            print(f"  ! {os.path.basename(p)}: unreadable increment ({e})", file=sys.stderr)
            return 2
    summary = merge_increments(result, incs, os.path.join(a.db_dir, "msgstore.db"), a.media_root)
    if summary["applied"]:
        tmp = a.result + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
        os.replace(tmp, a.result)
    fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%F %T UTC") if t else "-"
    print(f"increments: applied {summary['applied'] or 'none'}; stale skipped {summary['stale'] or 'none'}")
    print(f"  +{summary['added']} new, {summary['updated']} updated, {summary['deleted']} deleted, "
          f"{summary['reactions']} reactions, {summary['edits']} edits, {summary['revokes']} revokes; "
          f"media {summary['media_found']} found / {summary['media_missing']} missing")
    print(f"  newest message: {fmt(summary['base_newest'])} (full DB) -> {fmt(summary['newest'])}")
    if a.status:
        with open(a.status, "w", encoding="utf-8") as f:
            json.dump(summary, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
