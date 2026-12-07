#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Synthetic data for the module checks of the install test. Invented people only.

    seed_modules.py people    --root CHECKOUT --vault VAULT --today YYYY-MM-DD
    seed_modules.py proactive --root CHECKOUT --vault VAULT --meetings DIR --today YYYY-MM-DD
    seed_modules.py timeline  --data DATA_DIR
    seed_modules.py telegram  --home TELEGRAM_BACKUP_DIR --today YYYY-MM-DD
    seed_modules.py whatsapp  --wa WHATSAPP_DATA_DIR --number N --today YYYY-MM-DD

Each command writes what the matching source would have left behind (a roster, a contacts
export, a calendar export, a finished meeting, a location export, a chat export), so the
module's own job can be run on an installation that never met the real service. Stdlib only.
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import struct
import sys
import zipfile
import zlib

OWNER_ID = "100000001"
OWNER = "Alex Example"
JORDAN_TG = "200000002"
JORDAN_MAIL = "jordan.rivera@example.org"
SAM_MAIL = "sam.okafor@example.org"


def write(path: str, text) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(text, bytes) else "w"
    with open(path, mode, **({} if isinstance(text, bytes) else {"encoding": "utf-8"})) as f:
        f.write(text)


def dump(path: str, obj) -> None:
    write(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


# ----------------------------------------------------------------------------- people

def people(root: str, vault: str, today: dt.date) -> None:
    """A roster entry and a contact with the same full name and no shared identifier: the
    registry must keep them apart and ask "same person?". A second contact stands alone."""
    sys.path.insert(0, os.path.join(root, "config"))
    import instance_settings                                  # where this installation keeps its roster
    dump(instance_settings.roster_file(root), {
        JORDAN_TG: {"canonical": "Jordan Rivera", "aliases": ["Jordan"], "is_group": False},
        "-1000000000001": {"canonical": "Climbing group", "aliases": [], "is_group": True},
    })
    dump(os.path.join(root, "data", "contacts.json"), {"people": [
        {"id": "people/c1001", "name": "Jordan Rivera", "emails": [JORDAN_MAIL], "phones": ["15550100101"],
         "nicknames": ["Jo"], "other_names": []},
        {"id": "people/c1002", "name": "Sam Okafor", "emails": [SAM_MAIL], "phones": [], "nicknames": [],
         "other_names": []},
    ]})
    day = (today - dt.timedelta(days=1)).isoformat()
    write(os.path.join(vault, "Telegram", "Jordan_Rivera", "Jordan_Rivera.md"), f"""---
chat_id: {JORDAN_TG}
aliases: ["Jordan Rivera"]
---
> Telegram · private · 3 messages · oldest first

**{day} 09:00 · Jordan Rivera**
Could you share the route plan for Saturday?

**{day} 09:05 · {OWNER}**
I'll send you the route plan tonight.

**{day} 09:06 · Jordan Rivera**
Thanks!
""")


# ----------------------------------------------------------------------------- proactive

def proactive(root: str, vault: str, meetings: str, today: dt.date) -> None:
    """A calendar with one meeting today (a known and an unknown guest) and one finished
    recorded meeting with the known guest."""
    def event(day: dt.date, hour: int, title: str, guests: dict) -> dict:
        start = dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=dt.timezone.utc)
        return {"id": f"e2e-{day}-{hour}", "calendar": "personal", "summary": title,
                "start": start.isoformat().replace("+00:00", "Z"),
                "end": (start + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                "all_day": False, "attendees": ["alex@example.org", *guests], "attendee_names": guests,
                "self_email": "alex@example.org", "self_response": "accepted", "organizer_name": OWNER,
                "location": "Room 4", "time_zone": "Europe/London"}
    upcoming = [event(today, 15, "Route planning", {JORDAN_MAIL: "Jordan Rivera", "dana@example.org": "Dana Whitfield"})]
    past = [event(today - dt.timedelta(days=20), 14, "Kick-off", {JORDAN_MAIL: "Jordan Rivera"})]
    for name, rows in (("calendar-upcoming.jsonl", upcoming), ("calendar-events.jsonl", past)):
        write(os.path.join(root, "data", name), "".join(json.dumps(r) + "\n" for r in rows))
    held = today - dt.timedelta(days=3)
    job = os.path.join(meetings, "jobs", "e2e-meeting-1")
    dump(os.path.join(job, "meta.json"), {
        "id": "e2e-meeting-1", "status": "done", "sha256": "e2e", "received_at": 1,
        "meeting_start": f"{held.isoformat()}T10:00:00+00:00",
        "calendar": {"title": "Gear check", "attendees": [{"email": JORDAN_MAIL}]},
        "result": {"title": "Gear check", "note": os.path.join(vault, "Real Meetings", "gear-check.md")}})
    dump(os.path.join(job, "summary.json"), {
        "title": "Gear check", "description": "Went through the rope and anchor list for Saturday.",
        "decisions": ["Take the 60 m rope"],
        "action_items": [{"task": "Send Jordan the anchor list", "owner": "Alex", "due": ""}],
        "speakers": [{"speaker": 0, "name": "Alex", "role": "organiser"}, {"speaker": 1, "name": "Jordan", "role": "guest"}]})
    dump(os.path.join(job, "voices.json"), {"speakers": {"0": {"person": "owner"}}})


# ----------------------------------------------------------------------------- timeline

def timeline(data: str) -> None:
    """Both export formats, with two countries and one flight between them."""
    base = os.path.join(data, "maps-takeout")

    def e7(x: float) -> int:
        return int(x * 1e7)
    old = {"timelineObjects": [
        {"placeVisit": {"location": {"latitudeE7": e7(51.5007), "longitudeE7": e7(-0.1246), "name": "Clock Tower Cafe",
                                     "address": "1 Bridge St, London, UK", "placeId": "e2e-place-1"},
                        "duration": {"startTimestamp": "2021-03-02T09:00:00Z", "endTimestamp": "2021-03-02T10:30:00Z"}}},
        {"activitySegment": {"startLocation": {"latitudeE7": e7(51.47), "longitudeE7": e7(-0.4543)},
                             "endLocation": {"latitudeE7": e7(48.3538), "longitudeE7": e7(11.7861)},
                             "duration": {"startTimestamp": "2021-03-03T07:00:00Z", "endTimestamp": "2021-03-03T09:00:00Z"},
                             "distance": 940000, "activityType": "FLYING"}},
        {"placeVisit": {"location": {"latitudeE7": e7(48.1374), "longitudeE7": e7(11.5755), "name": "Old Town Hall",
                                     "address": "Marienplatz 15, 80331 München, Germany", "placeId": "e2e-place-2"},
                        "duration": {"startTimestamp": "2021-03-03T11:00:00Z", "endTimestamp": "2021-03-03T13:00:00Z"}}},
    ]}
    dump(os.path.join(base, "extracted", "Takeout", "Location History (Timeline)", "Semantic Location History",
                      "2021", "2021_MARCH.json"), old)
    new = {"semanticSegments": [
        {"startTime": "2025-06-10T08:00:00.000+01:00", "endTime": "2025-06-10T09:00:00.000+01:00",
         "visit": {"probability": 0.9, "topCandidate": {"placeId": "e2e-place-1", "semanticType": "UNKNOWN",
                                                        "placeLocation": {"latLng": "51.5007°, -0.1246°"}}}},
        {"startTime": "2025-06-10T09:00:00.000+01:00", "endTime": "2025-06-10T09:40:00.000+01:00",
         "activity": {"start": {"latLng": "51.5007°, -0.1246°"}, "end": {"latLng": "51.5310°, -0.1260°"},
                      "distanceMeters": 3400.0, "topCandidate": {"type": "CYCLING", "probability": 0.8}}},
        {"startTime": "2025-06-10T09:40:00.000+01:00", "endTime": "2025-06-10T12:00:00.000+01:00",
         "timelinePath": [{"point": "51.5310°, -0.1260°", "time": "2025-06-10T09:45:00.000+01:00"},
                          {"point": "51.5320°, -0.1270°", "time": "2025-06-10T10:45:00.000+01:00"}]},
    ]}
    new["rawSignals"] = [{"position": {"LatLng": f"{51.5310 + i / 1000:.4f}°, {-0.1260 - i / 1000:.4f}°",
                                       "timestamp": f"2025-06-10T09:{45 + i}:00.000+01:00"}} for i in range(4)]
    dump(os.path.join(base, "Timeline.json"), new)
    dump(os.path.join(base, "extracted", "Takeout", "Location History (Timeline)", "Records.json"), {"locations": [
        {"timestamp": f"2021-03-02T09:{10 * i:02d}:00Z", "latitudeE7": e7(51.5007 + i / 500),
         "longitudeE7": e7(-0.1246 + i / 400)} for i in range(5)]})


# ----------------------------------------------------------------------------- telegram

PNG = (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
       + struct.pack(">I", zlib.crc32(b"IHDR" + struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)))
       + struct.pack(">I", 12) + b"IDAT" + zlib.compress(b"\x00\xff\x00\x00")[:12].ljust(12, b"\0") + b"\0\0\0\0"
       + struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND")))


def telegram(home: str, today: dt.date) -> None:
    """What `tdl chat export --raw --with-content` and `tdl download` leave in the data home
    for one private chat: two text messages and one photo."""
    slug = f"{JORDAN_TG}__Jordan_Rivera"
    ts = int(dt.datetime(today.year, today.month, today.day, 9, 0, tzinfo=dt.timezone.utc).timestamp())

    def msg(i: int, text: str, out: bool, file: str = "") -> dict:
        raw = {"ID": i, "Out": out, "Date": ts + i * 60, "Message": text,
               "FromID": {"UserID": int(OWNER_ID if out else JORDAN_TG)}, "PeerID": {"UserID": int(JORDAN_TG)}}
        if file:
            raw["Media"] = {"Photo": {"ID": 9000 + i}}
        return {"id": i, "type": "message", "file": file, "date": ts + i * 60, "text": text, "raw": raw}
    photo = f"{JORDAN_TG}_3_e2e-photo.png"
    dump(os.path.join(home, "data", "messages", slug, f"{today.isoformat()}.json"), {
        "id": int(JORDAN_TG),
        "messages": [msg(1, "Morning! E2E-TG-HELLO", False), msg(2, "E2E-TG-REPLY from the owner", True),
                     msg(3, "the topo", False, photo)]})
    write(os.path.join(home, "data", "media", slug, photo), PNG)
    for sub in ("config", "logs", "vault"):
        os.makedirs(os.path.join(home, sub), exist_ok=True)


# ----------------------------------------------------------------------------- whatsapp

def varint(n: int) -> bytes:
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def field(num: int, value) -> bytes:
    """One protobuf field: bytes/str -> length-delimited, int -> varint."""
    if isinstance(value, int):
        return varint(num << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(num << 3 | 2) + varint(len(value)) + value


MSGSTORE_SCHEMA = """
CREATE TABLE jid (_id INTEGER PRIMARY KEY, user TEXT, server TEXT, raw_string TEXT, type INTEGER);
CREATE TABLE jid_map (lid_row_id INTEGER PRIMARY KEY, jid_row_id INTEGER);
CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, subject TEXT, hidden INTEGER DEFAULT 0);
CREATE TABLE message (_id INTEGER PRIMARY KEY, chat_row_id INTEGER, from_me INTEGER, key_id TEXT,
  sender_jid_row_id INTEGER DEFAULT 0, status INTEGER DEFAULT 0, broadcast INTEGER DEFAULT 0, timestamp INTEGER,
  received_timestamp INTEGER, message_type INTEGER DEFAULT 0, text_data TEXT);
CREATE TABLE message_quoted (message_row_id INTEGER PRIMARY KEY, key_id TEXT, text_data TEXT);
CREATE TABLE message_location (message_row_id INTEGER PRIMARY KEY, latitude REAL, longitude REAL);
CREATE TABLE message_media (message_row_id INTEGER PRIMARY KEY, file_path TEXT, message_url TEXT, mime_type TEXT,
  media_key BLOB, file_hash TEXT, media_caption TEXT, raw_transcription_text TEXT);
CREATE TABLE message_thumbnail (message_row_id INTEGER PRIMARY KEY, thumbnail BLOB);
CREATE TABLE media_hash_thumbnail (media_hash TEXT PRIMARY KEY, thumbnail BLOB);
CREATE TABLE message_future (message_row_id INTEGER PRIMARY KEY, version INTEGER);
CREATE TABLE missed_call_logs (_id INTEGER PRIMARY KEY, message_row_id INTEGER, video_call INTEGER);
CREATE TABLE message_system (message_row_id INTEGER PRIMARY KEY, action_type INTEGER);
CREATE TABLE message_system_group (message_row_id INTEGER PRIMARY KEY, is_me_joined INTEGER);
CREATE TABLE message_system_number_change (message_row_id INTEGER PRIMARY KEY, old_jid_row_id INTEGER, new_jid_row_id INTEGER);
CREATE TABLE receipt_user (_id INTEGER PRIMARY KEY, message_row_id INTEGER, receipt_timestamp INTEGER,
  read_timestamp INTEGER, played_timestamp INTEGER);
CREATE TABLE message_add_on (_id INTEGER PRIMARY KEY, parent_message_row_id INTEGER, from_me INTEGER,
  sender_jid_row_id INTEGER, chat_row_id INTEGER);
CREATE TABLE message_add_on_reaction (message_add_on_row_id INTEGER PRIMARY KEY, reaction TEXT, sender_timestamp INTEGER);
CREATE TABLE message_vcard (_id INTEGER PRIMARY KEY, message_row_id INTEGER, vcard TEXT);
CREATE TABLE call_log (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, from_me INTEGER, call_id TEXT, timestamp INTEGER,
  video_call INTEGER, duration INTEGER, call_result INTEGER, bytes_transferred INTEGER);
"""
WA_JID = "15550100101@s.whatsapp.net"


def whatsapp(wa: str, number: str, today: dt.date) -> None:
    """A WhatsApp backup in clear, as the phone holds it before encrypting: the full message
    database (two messages, one of them a photo), the contacts database, one daily increment
    newer than the full database (a text and a photo, as protobuf chunks in a ZIP), and the two
    media files. The install test encrypts the databases into crypt15 with a 64-character key."""
    import hashlib
    out = os.path.join(wa, "e2e-plain", number)
    t0 = int(dt.datetime(today.year, today.month, today.day, 8, 0, tzinfo=dt.timezone.utc).timestamp()) - 3 * 86400
    os.makedirs(os.path.join(out, "Databases"), exist_ok=True)
    full_photo, inc_photo = b"E2E-WA-PHOTO-FULL " + os.urandom(48), b"E2E-WA-PHOTO-INCREMENT " + os.urandom(48)
    write(os.path.join(out, "Media", "WhatsApp Images", "IMG-E2E-0001.jpg"), full_photo)
    write(os.path.join(out, "Media", "WhatsApp Images", "IMG-E2E-0002.jpg"), inc_photo)

    db = os.path.join(out, "Databases", "msgstore.db")
    if os.path.exists(db):
        os.unlink(db)
    con = sqlite3.connect(db)
    con.executescript(MSGSTORE_SCHEMA)
    con.execute("INSERT INTO jid VALUES (1, '15550100101', 's.whatsapp.net', ?, 0)", (WA_JID,))
    con.execute("INSERT INTO chat VALUES (1, 1, NULL, 0)")
    con.execute("INSERT INTO message (_id, chat_row_id, from_me, key_id, timestamp, received_timestamp, message_type, text_data)"
                " VALUES (1, 1, 0, 'E2EKEY0001', ?, ?, 0, 'E2E-WA-FULL hello from the full database')",
                (t0 * 1000, t0 * 1000))
    con.execute("INSERT INTO message (_id, chat_row_id, from_me, key_id, timestamp, received_timestamp, message_type, text_data)"
                " VALUES (2, 1, 1, 'E2EKEY0002', ?, ?, 1, 'the first photo')", ((t0 + 60) * 1000, (t0 + 60) * 1000))
    con.execute("INSERT INTO message_media (message_row_id, file_path, mime_type, file_hash, media_caption) VALUES "
                "(2, 'Media/WhatsApp Images/IMG-E2E-0001.jpg', 'image/jpeg', ?, 'the first photo')",
                (hashlib.sha256(full_photo).hexdigest(),))
    # The exporter (0.13.0) drops the first media row it reads; rows come ordered by chat id, so
    # a second chat that sorts first carries the row that gets dropped.
    con.execute("INSERT INTO jid VALUES (2, '15550100001', 's.whatsapp.net', '15550100001@s.whatsapp.net', 0)")
    con.execute("INSERT INTO chat VALUES (2, 2, NULL, 0)")
    con.execute("INSERT INTO message (_id, chat_row_id, from_me, key_id, timestamp, received_timestamp, message_type, text_data)"
                " VALUES (3, 2, 0, 'E2EKEY0009', ?, ?, 1, 'E2E-WA-OTHER-CHAT')", ((t0 - 600) * 1000, (t0 - 600) * 1000))
    con.execute("INSERT INTO message_media (message_row_id, file_path, mime_type, file_hash) VALUES "
                "(3, 'Media/WhatsApp Images/IMG-E2E-0000.jpg', 'image/jpeg', 'none')")
    con.commit()
    con.close()

    contacts = os.path.join(out, "Databases", "wa.db")
    if os.path.exists(contacts):
        os.unlink(contacts)
    con = sqlite3.connect(contacts)
    con.execute("CREATE TABLE wa_contacts (jid TEXT, display_name TEXT, wa_name TEXT, status TEXT)")
    con.execute("INSERT INTO wa_contacts VALUES (?, 'Jordan Rivera', 'Jo', NULL)", (WA_JID,))
    con.commit()
    con.close()

    def message(kid: str, me: bool, ts: int, body: bytes) -> bytes:
        key = field(1, WA_JID) + field(2, int(me)) + field(3, kid)
        return field(1, key) + field(3, ts) + field(2, body)                 # WebMessageInfo
    text = message("E2EKEY0003", False, t0 + 86400, field(1, "E2E-WA-INCREMENT from the daily delta"))
    image = message("E2EKEY0004", True, t0 + 86400 + 60,
                    field(3, field(2, "image/jpeg") + field(3, "the second photo")
                          + field(4, hashlib.sha256(inc_photo).digest())))
    conversation = field(1, WA_JID) + field(2, field(1, text) + field(2, 3)) + field(2, field(1, image) + field(2, 4))
    chunk = field(1, 2) + field(2, conversation)                             # HistorySync
    with zipfile.ZipFile(os.path.join(out, "Databases", "msgstore-increment-1.db"), "w") as z:
        z.writestr("header.json", json.dumps({"header": {"creation_date": (t0 + 2 * 86400) * 1000}}))
        z.writestr("messages.bin", varint(len(chunk)) + chunk)
        z.writestr("deletedMessages_1.json", json.dumps({"deleted_ids": []}))
    # The phone's side, run inside the importer's image (it ships the reference crypt15 tool):
    # encrypt the databases with the key the container was given, lay the files out the way the
    # Drive download does, and remove the clear copies.
    write(os.path.join(wa, "e2e-plain", "encrypt.sh"), """#!/bin/bash
set -euo pipefail
N="$1"; P=/wa/e2e-plain/$N; O=/wa/backups/$N
: "${WHATSAPP_DECRYPTION_KEY:?the importer container did not receive the key}"
mkdir -p "$O/Databases" "$O/Backups" "$O/Media"
waencrypt "$WHATSAPP_DECRYPTION_KEY" "$P/Databases/msgstore.db" "$O/Databases/msgstore.db.crypt15"
waencrypt "$WHATSAPP_DECRYPTION_KEY" "$P/Databases/msgstore-increment-1.db" "$O/Databases/msgstore-increment-1.db.crypt15"
waencrypt "$WHATSAPP_DECRYPTION_KEY" "$P/Databases/wa.db" "$O/Backups/wa.db.crypt15"
cp -r "$P/Media/." "$O/Media/"
rm -rf /wa/e2e-plain
""")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("people", "proactive", "timeline", "telegram", "whatsapp"))
    for name in ("root", "vault", "meetings", "data", "home", "wa", "number"):
        ap.add_argument(f"--{name}", default="")
    ap.add_argument("--today", default=dt.date.today().isoformat())
    a = ap.parse_args(argv)
    today = dt.date.fromisoformat(a.today)
    if a.what == "people":
        people(a.root, a.vault, today)
    elif a.what == "proactive":
        proactive(a.root, a.vault, a.meetings, today)
    elif a.what == "timeline":
        timeline(a.data)
    elif a.what == "telegram":
        telegram(a.home, today)
    else:
        whatsapp(a.wa, a.number, today)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
