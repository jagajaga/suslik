#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Send the owner a notification in the Suslik app (its Inbox plus a phone notification).

Usage:
  notify.py --title "..." [--body "markdown" | --body-file F] [--kind info] [--priority normal|high]
            [--target suslik://meeting/<id>|suslik://person/<id>|suslik://note/<path>|suslik://chat/<id>|https://...]
            [--action id=Label ...] [--dedupe KEY] [--expires-in-min N]
            [--card '<suslik_card JSON>' | --card-file F] [--open-chat [--chat-title "..."] [--chat-emoji 📥]]

--card: an interactive card (the suslik_card shape) under the notification in its chat.
--open-chat: make that chat now (listed on his devices at once), not when he taps the notification.

Prints one line: "✅ sent (id …)", "✅ already sent (id …)" for a duplicate dedupe key, or "⚠️ …"; with a chat,
"… chat <id> session <key>" (post follow-up cards there: suslik_card is for your own chat; a job uses
POST /internal/cards {chatId, card}).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ.get("SUSLIK_NOTIFY_URL", "http://suslik-gateway:8002/internal/notify")
TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE", os.path.expanduser("~/.openclaw/credentials/suslik-notify.token"))


def main(argv):
    p = argparse.ArgumentParser(prog="notify.py")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--body-file")
    p.add_argument("--kind", default="info")
    p.add_argument("--priority", choices=["normal", "high"], default="normal")
    p.add_argument("--target")
    p.add_argument("--action", action="append", default=[], help="id=Label (up to 3)")
    p.add_argument("--dedupe")
    p.add_argument("--expires-in-min", type=int)
    p.add_argument("--card", help="suslik_card JSON")
    p.add_argument("--card-file", help="file with the suslik_card JSON")
    p.add_argument("--open-chat", action="store_true", help="make its chat now, not on his tap")
    p.add_argument("--chat-title")
    p.add_argument("--chat-emoji")
    a = p.parse_args(argv)
    text = a.body
    if a.body_file:
        try:
            with open(a.body_file, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            print(f"⚠️ cannot read --body-file ({e.strerror})")
            return 2
    body = {"title": a.title, "body": text, "kind": a.kind, "priority": a.priority}
    if a.card or a.card_file:
        try:
            raw = a.card
            if a.card_file:
                with open(a.card_file, encoding="utf-8") as f:
                    raw = f.read()
            body["card"] = json.loads(raw)
        except (OSError, ValueError) as e:
            print(f"⚠️ bad card: {e}")
            return 2
    if a.open_chat:
        if a.target:
            print("⚠️ --open-chat is for notifications without --target")
            return 2
        chat = {"open": True}
        if a.chat_title:
            chat["title"] = a.chat_title
        if a.chat_emoji:
            chat["emoji"] = a.chat_emoji
        body["chat"] = chat
    if a.target:
        body["target"] = a.target
    if a.action:
        acts = []
        for s in a.action:
            if "=" not in s:
                print(f"⚠️ bad --action {s!r}: use id=Label")
                return 2
            i, label = s.split("=", 1)
            acts.append({"id": i.strip(), "label": label.strip()})
        body["actions"] = acts
    if a.dedupe:
        body["dedupeKey"] = a.dedupe
    if a.expires_in_min:
        body["expiresAt"] = int(time.time()) + 60 * a.expires_in_min
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            token = f.read().strip()
    except OSError:
        print("⚠️ Suslik is not set up here (no notify token); reply in the chat instead")
        return 1
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"content-type": "application/json", "authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            why = json.load(e).get("error", "")
        except Exception:
            why = ""
        print(f"⚠️ Suslik refused the notification ({e.code}{': ' + why if why else ''})")
        return 1
    except Exception as e:
        print(f"⚠️ Suslik is unreachable ({type(e).__name__})")
        return 1
    line = ("✅ sent" if out.get("created") else "✅ already sent") + f" (id {out.get('id')})"
    if out.get("chatId"):
        line += f" chat {out['chatId']} session {out.get('sessionKey')}"
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
