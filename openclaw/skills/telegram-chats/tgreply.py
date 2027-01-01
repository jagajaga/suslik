#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Reply in the owner's Telegram chats through his Telegram Business connection, only on his tap.

  tgreply.py connection                       the connection's rights and what to enable (no content)
  tgreply.py draft --chat ID (--text T | --text-file F) [--file PATH]
                                              save a draft; prints the suslik_card to show (Send / Edit / Skip)
                                              --file attaches a document (text = its caption); the card names it
                                              (only from the workspace or received media)
  tgreply.py send --draft D --card C          send draft D, only if the owner answered card C with "Send", or wrote
                                              "send" in that chat after C was shown (C still open)
  tgreply.py skip --draft D                   drop a draft
  tgreply.py mark-read --chat ID              mark the chat read for the owner (only when he asks)

The send gate does not trust the caller: it reads card C from suslik-gateway (the bot can make cards
but cannot answer them) and sends only when C shows exactly D's text and either is answered with option
`send:D`, or is open and the gateway has a message he wrote in its chat after C, in the last hour. If he edited the text in the app before tapping Send, his version goes out (the gateway keeps it on
the answer). One draft is sent at most once. Replies go out as the owner (sendMessage with
business_connection_id) to the draft's chat and nowhere else.
"""
import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tgchats  # noqa: E402  (the owner's own names of his chats)

STATE = os.environ.get("OPENCLAW_STATE_DIR") or "/home/node/.openclaw"
STORE = os.environ.get("SUSLIK_TELEGRAM_BUSINESS_DB") or os.path.join(STATE, "telegram", "business", "messages.sqlite")
DRAFTS = os.environ.get("SUSLIK_TELEGRAM_DRAFTS_DB") or os.path.join(os.path.dirname(STORE), "drafts.sqlite")
GATEWAY = os.environ.get("SUSLIK_CARDS_URL") or "http://suslik-gateway:8002"
GATEWAY_TOKEN_FILE = os.environ.get("SUSLIK_NOTIFY_TOKEN_FILE") or os.path.join(STATE, "credentials", "suslik-notify.token")
TG_API = os.environ.get("TELEGRAM_API_BASE") or "https://api.telegram.org"
TG_TEXT_MAX = 4096    # a Telegram message; the owner's edited draft may be longer than the card's text
CARD_TEXT_MAX = 600   # suslik_card text limit: the whole draft must be visible on the card
TG_CAPTION_MAX = 1024  # a document caption
FILE_MAX = 50 * 1024 * 1024  # Bot API upload limit
# Attachments come only from the agent's own working files and the media it received, never from the rest of the
# state dir (credentials, openclaw.json, the message stores). SUSLIK_TG_FILE_ROOT: os.pathsep-separated override.
FILE_ROOTS = [os.path.realpath(r) for r in (os.environ.get("SUSLIK_TG_FILE_ROOT") or
                                             os.pathsep.join([os.path.join(STATE, "workspace"), os.path.join(STATE, "media")])
                                             ).split(os.pathsep) if r]
SECRET_SUFFIXES = (".env", ".key", ".pem", ".p12", ".pfx", ".token", ".sqlite", ".db", ".kdbx")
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


def _call(req, timeout):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:  # noqa: BLE001
            return {"ok": False, "description": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        return {"ok": False, "description": f"network: {e.reason}"}


def tg(method, **params):
    return _call(urllib.request.Request(f"{TG_API}/bot{bot_token()}/{method}", data=json.dumps(params).encode(),
                                        headers={"content-type": "application/json"}), 20)


def tg_upload(method, field, data, filename, **params):
    """multipart/form-data call (sendDocument) with the file's bytes, already read and checked."""
    boundary = "----tgreply" + secrets.token_hex(12)
    parts = []
    for k, v in params.items():
        if v is None:
            continue
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode())
    safe = filename.replace('"', "'").replace("\r", " ").replace("\n", " ")
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{safe}"\r\n'
                  f"Content-Type: application/octet-stream\r\n\r\n").encode())
    parts.append(data)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return _call(urllib.request.Request(f"{TG_API}/bot{bot_token()}/{method}", data=b"".join(parts),
                                        headers={"content-type": f"multipart/form-data; boundary={boundary}"}), 120)


def allowed_file(path):
    """The real path of `path` if it may be attached, else dies. Symlinks are resolved first, so one that leads
    out of the roots is refused; hidden files/dirs and secret-looking files inside the roots are refused too."""
    real = os.path.realpath(path)
    root = next((r for r in FILE_ROOTS if (real + os.sep).startswith(r + os.sep)), None)
    if root is None or not os.path.isfile(real):
        die(f"--file must be an existing file under {' or '.join(FILE_ROOTS)}")
    rel = os.path.relpath(real, root).split(os.sep)
    if any(c.startswith(".") for c in rel) or real.lower().endswith(SECRET_SUFFIXES):
        die(f"refused: {os.path.basename(real)} is a hidden or secret-looking file; it is never sent")
    name = os.path.basename(real)
    if len(name) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        die("refused: the file name is too long or has control characters; copy it to a plain name first")
    return real


def read_file(path):
    """The file's bytes, read once (no symlink at the last component, regular file, within the size limit)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        die(f"cannot open the file: {e.strerror}")
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            die("not a regular file")
        data = f.read(FILE_MAX + 1)
    if not 0 < len(data) <= FILE_MAX:
        die(f"file is {human_size(len(data))}; Telegram bots can send 1 B to 50 MB")
    return data


def human_size(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def card_text(d):
    """What the card shows: the text, plus the attachment line when the draft has a file."""
    text = d["text"] or ""
    if d["file_name"]:
        line = f"📎 {d['file_name']} ({human_size(d['file_size'])})"
        return f"{text}\n\n{line}" if text else line
    return text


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
    have = {r[1] for r in con.execute("PRAGMA table_info(drafts)")}
    for col, typ in (("file_path", "TEXT"), ("file_name", "TEXT"), ("file_sha256", "TEXT"), ("file_size", "INTEGER")):
        if col not in have:
            con.execute(f"ALTER TABLE drafts ADD COLUMN {col} {typ}")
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
    return last["connection_id"], tgchats.own_names().get(chat_id) or last["chat_name"] or str(chat_id), last_in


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
    fpath = fname = fsha = fsize = None
    if a.file:
        fpath = allowed_file(a.file)
        data = read_file(fpath)
        fsize, fname, fsha = len(data), os.path.basename(fpath), hashlib.sha256(data).hexdigest()
        if len(text) > TG_CAPTION_MAX:
            die(f"caption is {len(text)} chars; Telegram allows {TG_CAPTION_MAX}")
    if not text and not fpath:
        die("empty draft")
    shown = card_text({"text": text, "file_name": fname, "file_size": fsize})
    if len(shown) > CARD_TEXT_MAX:
        die(f"draft is {len(shown)} chars; the card shows at most {CARD_TEXT_MAX}, and the owner must see all of it. Shorten it or split it.")
    chat_id = int(a.chat)
    conn_id, name, last_in = chat_info(chat_id)
    did = "d_" + secrets.token_hex(5)
    now = int(time.time())
    drafts().execute("INSERT INTO drafts (id, chat_id, chat_name, connection_id, text, state, created_at, updated_at, file_path, file_name, file_sha256, file_size)"
                     " VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?)",
                     (did, chat_id, name, conn_id, text, now, now, fpath, fname, fsha, fsize))
    card = {"kind": "buttons", "title": (f"Send file to {name}?" if fpath else f"Reply to {name}?")[:120], "text": shown,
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


def close_card(card_id):
    """He approved in words: the card he did not tap is done, so a later tap on its Send cannot act."""
    try:
        token = open(GATEWAY_TOKEN_FILE, encoding="utf-8").read().strip()
        req = urllib.request.Request(f"{GATEWAY}/internal/cards/{urllib.request.quote(card_id, safe='')}/close", method="POST",
                                     data=json.dumps({"as": "done", "note": "Sent"}).encode(),
                                     headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
        urllib.request.urlopen(req, timeout=15).close()
    except OSError as e:
        print(f"(the card stays open: {e})", file=sys.stderr)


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
    wrote = c.get("ownerWrote") if c.get("state") == "open" else None       # from the gateway's own record of the chat
    if not wrote and (c.get("state") != "answered" or ans.get("action") != "option" or ans.get("option") != want):
        die(f"refused: card {a.card} is not answered with Send for this draft, and he wrote nothing in its chat after it "
            f"was shown (state={c.get('state')}, answer={ans.get('option') or ans.get('action')})", 3)
    if (card.get("text") or "").strip() != card_text(d).strip() or not any(o.get("id") == want for o in card.get("options") or []):
        die(f"refused: card {a.card} did not show this draft's exact text", 3)
    if d["card_id"] and d["card_id"] != a.card:
        die(f"refused: draft {a.draft} belongs to card {d['card_id']}", 3)
    # He may have edited the draft in the Suslik app before tapping Send there: the gateway keeps his version on the
    # answer (`text`, only from the app). It goes out instead of the draft; the card still had to show the draft.
    text = d["text"]
    if ans.get("text") is not None:
        edited = str(ans.get("text")).strip()
        if d["file_path"] and edited.endswith(card_text({"text": "", "file_name": d["file_name"], "file_size": d["file_size"]})):
            edited = edited[: -len(card_text({"text": "", "file_name": d["file_name"], "file_size": d["file_size"]}))].strip()
        limit = TG_CAPTION_MAX if d["file_path"] else TG_TEXT_MAX
        if ans.get("via") != "app" or (not edited and not d["file_path"]) or len(edited) > limit:
            die(f"refused: card {a.card} carries an edited text that did not come from the app or is empty or too long", 3)
        text = edited
    data = None
    if d["file_path"]:
        # The bytes sent are the bytes hashed here: read once, so the file cannot change between check and upload.
        if not os.path.isfile(d["file_path"]) or allowed_file(d["file_path"]) != d["file_path"]:
            die(f"refused: the file {d['file_name']} moved or is gone since the card was shown; make a new draft", 3)
        data = read_file(d["file_path"])
        if hashlib.sha256(data).hexdigest() != d["file_sha256"]:
            die(f"refused: the file {d['file_name']} changed since the card was shown; make a new draft", 3)
    now = int(time.time())
    won = db.execute("UPDATE drafts SET state = 'sending', card_id = ?, updated_at = ? WHERE id = ? AND state IN ('draft', 'failed')", (a.card, now, a.draft)).rowcount
    if not won:
        die(f"draft {a.draft} is already being sent")
    if d["file_path"]:
        r = tg_upload("sendDocument", "document", data, d["file_name"], chat_id=d["chat_id"],
                      business_connection_id=d["connection_id"], caption=text or None)
    else:
        r = tg("sendMessage", chat_id=d["chat_id"], text=text, business_connection_id=d["connection_id"])
    if r.get("ok"):
        db.execute("UPDATE drafts SET state = 'sent', sent_message_id = ?, error = NULL, updated_at = ? WHERE id = ?", (r["result"]["message_id"], int(time.time()), a.draft))
        print(f"sent to {d['chat_name']} as the owner (message {r['result']['message_id']})"
              + (f", on his words: {wrote['text'][:120]!r}" if wrote else ""))
        if wrote:
            close_card(a.card)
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
    s = sub.add_parser("draft"); s.add_argument("--chat", required=True); g = s.add_mutually_exclusive_group(required=False)
    g.add_argument("--text"); g.add_argument("--text-file"); s.add_argument("--file")
    s = sub.add_parser("send"); s.add_argument("--draft", required=True); s.add_argument("--card", required=True)
    s = sub.add_parser("skip"); s.add_argument("--draft", required=True)
    s = sub.add_parser("mark-read"); s.add_argument("--chat", required=True)
    a = p.parse_args()
    {"connection": cmd_connection, "draft": cmd_draft, "send": cmd_send, "skip": cmd_skip, "mark-read": cmd_mark_read}[a.cmd](a)


if __name__ == "__main__":
    main()
