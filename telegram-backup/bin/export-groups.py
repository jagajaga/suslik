#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Telegram groups the owner is in, with their members, for meeting-sync's speaker matching.

A meeting's people are often all in one Telegram group ("Project A": the calendar invite has their emails and
handles, the group has their real names). For every basic group with messages in the backup in the last 90 days this
writes its members (Telegram id, name, username) and the email addresses each member posted in that group to
<repo>/data/telegram-groups.json, which meeting-sync reads (/bot-data). Members come from Telegram itself
(bin/getchatmembers on the export's session; the export's own "chat users" covers only supergroups/channels), so a
member who never wrote is there too. daily.sh runs it from the data home after the backup, when the session is free.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))
ROOT = os.getcwd()  # the data home (daily.sh runs from it)
OUT = os.environ.get("TELEGRAM_GROUPS_OUT") or os.path.join(os.path.dirname(os.path.dirname(BIN)), "data", "telegram-groups.json")
RECENT_S = 90 * 86400
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def basic_groups():
    for d in sorted(glob.glob(os.path.join(ROOT, "data/messages/*__*"))):
        files = sorted(glob.glob(os.path.join(d, "*.json")))
        if not files or time.time() - os.path.getmtime(files[-1]) > RECENT_S:
            continue
        try:
            msgs = json.load(open(files[-1])).get("messages") or []
        except (OSError, ValueError):
            continue
        peer = next(((m.get("raw") or {}).get("PeerID") or {} for m in msgs if (m.get("raw") or {}).get("PeerID")), {})
        if peer.get("ChatID"):
            yield int(peer["ChatID"]), os.path.basename(d).split("__", 1)[1].replace("_", " "), files


def posted_emails(files):
    out = {}
    for f in files:
        try:
            msgs = json.load(open(f)).get("messages") or []
        except (OSError, ValueError):
            continue
        for m in msgs:
            uid = ((m.get("raw") or {}).get("FromID") or {}).get("UserID")
            for e in EMAIL.findall(m.get("text") or ""):
                if uid:
                    out.setdefault(int(uid), set()).add(e.lower().rstrip("."))
    return out


def main():
    groups = []
    for gid, title, files in basic_groups():
        r = subprocess.run([os.path.join(BIN, "getchatmembers"), "-chat", str(gid), "-storage", os.path.join(ROOT, "config/session")],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"group {gid} {title}: {r.stderr.strip().splitlines()[-1:] or r.returncode}", file=sys.stderr)
            continue
        emails = posted_emails(files)
        members = [{"id": m["id"], "name": " ".join(x for x in (m["first"], m["last"]) if x).strip(), "username": m["username"],
                    "emails": sorted(emails.get(m["id"], ()))} for m in json.loads(r.stdout or "[]") if not m.get("bot")]
        groups.append({"id": gid, "title": title, "members": members})
        time.sleep(1)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"generated": int(time.time()), "groups": groups}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    print(f"telegram groups: {len(groups)} written to {OUT}")


if __name__ == "__main__":
    main()
