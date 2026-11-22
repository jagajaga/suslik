#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Reply in the owner's Telegram chats through his Telegram Business connection, only on his tap.

  tgreply.py connection                       the connection's rights and what to enable (no content)
  tgreply.py draft --chat ID (--text T | --text-file F)
                                              save a draft; prints the suslik_card to show (Send / Edit / Skip)
  tgreply.py send --draft D --card C          send draft D, only if the owner answered card C with "Send"
  tgreply.py skip --draft D                   drop a draft
  tgreply.py mark-read --chat ID              mark the chat read for the owner (only when he asks)

The send gate does not trust the caller: it reads card C from suslik-gateway (the bot can make cards
but cannot answer them) and sends only when C is answered with option `send:D` and shows exactly D's
text. If he edited the text in the app before tapping Send, his version goes out (the gateway keeps it on
the answer). One draft is sent at most once. Replies go out as the owner (sendMessage with
business_connection_id) to the draft's chat and nowhere else.
"""
import argparse
import json
import os
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request

STATE = os.environ.get("OPENCLAW_STATE_DIR") or "/home/node/.openclaw"
STORE = os.environ.get("SUSLIK_TELEGRAM_BUSINESS_DB") or os.path.join(STATE, "telegram", "business", "messages.sqlite")
DRAFTS = os.environ.get("SUSLIK_TELEGRAM_DRAFTS_DB") or os.path.join(os.path.dirname(STORE), "drafts.sqlite")
GATEWAY = os.environ.get("SUSLIK_CARDS_URL") or "http://suslik-gateway:8002"
GATEWAY_TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE") or os.path.join(STATE, "credentials", "suslik-notify.token")
TG_API = os.environ.get("TELEGRAM_API_BASE") or "https://api.telegram.org"
TG_TEXT_MAX = 4096    # a Telegram message; the owner's edited draft may be longer than the card's text
CARD_TEXT_MAX = 600   # suslik_card text limit: the whole draft must be visible on the card
REPLY_WINDOW_S = 24 * 3600  # Telegram: can_reply covers chats with an incoming message in the last 24 hours


def die(msg, code=1):
    print(f"tgreply: {msg}", file=sys.stderr)
    sys.exit(code)


def bot_token():
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not tok:
        try:
            env = open("/proc/1/environ", "rb").read().split(b"\0")
            tok = next((e.split(b"=", 1)[1].decode() for e in env if e.startswith(b"TELEGRAM_BOT_TOKEN=")), None)
        except OSError:
            tok = None
    if not tok:
        die("no Telegram bot token in the environment")
    return tok


def tg(method, **params):
    req = urllib.request.Request(f"{TG_API}/bot{bot_token()}/{method}", data=json.dumps(params).encode(),
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = json.load(e)
        except Exception:  # noqa: BLE001
            body = {"ok": False, "description": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        body = {"ok": False, "description": f"network: {e.reason}"}
    return body


def store():
    if not os.path.exists(STORE):
        die("the business store is empty: no business update has arrived yet")
    con = sqlite3.connect(f"file:{STORE}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def drafts():
    os.makedirs(os.path.dirname(DRAFTS), mode=0o700, exist_ok=True)
    con = sqlite3.connect(DRAFTS, timeout=5, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS drafts (
        id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, chat_name TEXT, connection_id TEXT NOT NULL, text TEXT NOT NULL,
        state TEXT NOT NULL, card_id TEXT, sent_message_id INTEGER, error TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
    try:
        os.chmod(DRAFTS, 0o600)
    except OSError:
        pass
    return con


def chat_info(chat_id):
    con = store()
    last = con.execute("""SELECT connection_id, chat_name FROM messages WHERE chat_id = ? AND connection_id != ''
                          ORDER BY date DESC, message_id DESC LIMIT 1""", (chat_id,)).fetchone()
    last_in = con.execute("""SELECT message_id, date FROM messages WHERE chat_id = ? AND direction = 'in' AND deleted_at IS NULL
                             ORDER BY date DESC, message_id DESC LIMIT 1""", (chat_id,)).fetchone()
    con.close()
    if not last:
        die(f"chat {chat_id} is not a Telegram Business chat in the store (no message from it since the bot was connected)")
    return last["connection_id"], last["chat_name"] or str(chat_id), last_in


def cmd_connection(_a):
    con = store()
    ids = [r[0] for r in con.execute("SELECT id FROM connections UNION SELECT DISTINCT connection_id FROM messages WHERE connection_id != ''")]
    con.close()
    if not ids:
        print("No business connection seen yet. The first business message or connection change will record it.")
        return
    for cid in ids:
        r = tg("getBusinessConnection", business_connection_id=cid)
        if not r.get("ok"):
            print(f"connection …{cid[-4:]}: getBusinessConnection failed: {r.get('description')}")
            continue
        c = r["result"]
        rights = c.get("rights") or {}
        user = c.get("user") or {}
        print(f"connection …{cid[-4:]}: owner={user.get('first_name', '')} {user.get('last_name', '')}".rstrip()
              + f" (id {user.get('id')}), enabled={c.get('is_enabled')}, since {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(c.get('date', 0)))}")
        print("  rights: " + (", ".join(sorted(k for k, v in rights.items() if v)) or "none"))
        missing = [k for k in ("can_reply", "can_read_messages") if not rights.get(k)]
        if not c.get("is_enabled"):
            print("  The connection is disabled: Telegram Settings → Business → Chatbots → turn the bot back on.")
        if missing:
            print("  Missing for the reply helper: " + ", ".join(missing)
                  + " → Telegram Settings → Business → Chatbots → this bot → allow it to reply to messages"
                  + (" and mark messages as read" if "can_read_messages" in missing else "") + ".")
        print("  Which chats it manages is set there too (all private chats except excluded ones, or only selected"
              " ones); the Bot API does not report that list.")


def cmd_draft(a):
    text = open(a.text_file, encoding="utf-8").read() if a.text_file else a.text
    text = (text or "").strip()
    if not text:
        die("empty draft")
    if len(text) > CARD_TEXT_MAX:
        die(f"draft is {len(text)} chars; the card shows at most {CARD_TEXT_MAX}, and the owner must see all of it. Shorten it or split it.")
    chat_id = int(a.chat)
    conn_id, name, last_in = chat_info(chat_id)
    did = "d_" + secrets.token_hex(5)
    now = int(time.time())
    drafts().execute("INSERT INTO drafts (id, chat_id, chat_name, connection_id, text, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?)",
                     (did, chat_id, name, conn_id, text, now, now))
    card = {"kind": "buttons", "title": f"Reply to {name}?"[:120], "text": text,
            "options": [{"id": f"send:{did}", "label": "Send", "style": "primary"}, {"id": f"edit:{did}", "label": "Edit"},
                        {"id": f"skip:{did}", "label": "Skip"}]}
    out = {"draft": did, "chat": name, "chat_id": chat_id, "card": card,
           "next": "Show `card` with suslik_card exactly as given. On the answer: send:<draft> → tgreply.py send --draft "
                   f"{did} --card <card id>; edit → ask what to change, make a new draft; skip → tgreply.py skip --draft {did}."}
    if not last_in or now - last_in["date"] > REPLY_WINDOW_S:
        out["warning"] = "No incoming message from this person in the last 24 hours: Telegram will likely refuse a business reply here."
    print(json.dumps(out, ensure_ascii=False, indent=1))


def gateway_card(card_id):
    try:
        token = open(GATEWAY_TOKEN_FILE, encoding="utf-8").read().strip()
    except OSError:
        die("cannot read the suslik-gateway token")
    req = urllib.request.Request(f"{GATEWAY}/internal/cards/{urllib.request.quote(card_id, safe='')}", headers={"authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        die(f"card {card_id}: suslik-gateway answered {e.code}")
    except urllib.error.URLError as e:
        die(f"suslik-gateway unreachable: {e.reason}")


def cmd_send(a):
    db = drafts()
    d = db.execute("SELECT * FROM drafts WHERE id = ?", (a.draft,)).fetchone()
    if not d:
        die(f"no draft {a.draft}")
    if d["state"] not in ("draft", "failed"):
        die(f"draft {a.draft} is {d['state']}; it is sent at most once")
    c = gateway_card(a.card)
    ans = c.get("answer") or {}
    card = c.get("card") or {}
    want = f"send:{a.draft}"
    if c.get("state") != "answered" or ans.get("action") != "option" or ans.get("option") != want:
        die(f"refused: card {a.card} is not answered with Send for this draft (state={c.get('state')}, answer={ans.get('option') or ans.get('action')})", 3)
    if (card.get("text") or "").strip() != d["text"] or not any(o.get("id") == want for o in card.get("options") or []):
        die(f"refused: card {a.card} did not show this draft's exact text", 3)
    if d["card_id"] and d["card_id"] != a.card:
        die(f"refused: draft {a.draft} belongs to card {d['card_id']}", 3)
    # He may have edited the draft in the Suslik app before tapping Send there: the gateway keeps his version on the
    # answer (`text`, only from the app). It goes out instead of the draft; the card still had to show the draft.
    text = d["text"]
    if ans.get("text") is not None:
        edited = str(ans.get("text")).strip()
        if ans.get("via") != "app" or not edited or len(edited) > TG_TEXT_MAX:
            die(f"refused: card {a.card} carries an edited text that did not come from the app or is empty or too long", 3)
        text = edited
    now = int(time.time())
    won = db.execute("UPDATE drafts SET state = 'sending', card_id = ?, updated_at = ? WHERE id = ? AND state IN ('draft', 'failed')", (a.card, now, a.draft)).rowcount
    if not won:
        die(f"draft {a.draft} is already being sent")
    r = tg("sendMessage", chat_id=d["chat_id"], text=text, business_connection_id=d["connection_id"])
    if r.get("ok"):
        db.execute("UPDATE drafts SET state = 'sent', sent_message_id = ?, error = NULL, updated_at = ? WHERE id = ?", (r["result"]["message_id"], int(time.time()), a.draft))
        print(f"sent to {d['chat_name']} as the owner (message {r['result']['message_id']})")
    else:
        db.execute("UPDATE drafts SET state = 'failed', error = ?, updated_at = ? WHERE id = ?", (r.get("description"), int(time.time()), a.draft))
        die(f"Telegram refused the reply: {r.get('description')}", 4)


def cmd_skip(a):
    n = drafts().execute("UPDATE drafts SET state = 'skipped', updated_at = ? WHERE id = ? AND state IN ('draft', 'failed')", (int(time.time()), a.draft)).rowcount
    print("skipped" if n else f"draft {a.draft} not found or already handled")


def cmd_mark_read(a):
    chat_id = int(a.chat)
    conn_id, name, last_in = chat_info(chat_id)
    if not last_in:
        die(f"no incoming message from {name} to mark read")
    r = tg("readBusinessMessage", business_connection_id=conn_id, chat_id=chat_id, message_id=last_in["message_id"])
    if not r.get("ok"):
        die(f"Telegram refused: {r.get('description')} (needs the 'mark messages as read' right; see tgreply.py connection)", 4)
    print(f"marked {name} read up to their last message")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("connection")
    s = sub.add_parser("draft"); s.add_argument("--chat", required=True); g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--text"); g.add_argument("--text-file")
    s = sub.add_parser("send"); s.add_argument("--draft", required=True); s.add_argument("--card", required=True)
    s = sub.add_parser("skip"); s.add_argument("--draft", required=True)
    s = sub.add_parser("mark-read"); s.add_argument("--chat", required=True)
    a = p.parse_args()
    {"connection": cmd_connection, "draft": cmd_draft, "send": cmd_send, "skip": cmd_skip, "mark-read": cmd_mark_read}[a.cmd](a)


if __name__ == "__main__":
    main()
