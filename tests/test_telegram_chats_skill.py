# SPDX-License-Identifier: AGPL-3.0-only
"""The bot's chat search (openclaw/skills/telegram-chats/tgchats.py), run as the bot runs it."""
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "openclaw" / "skills" / "telegram-chats" / "tgchats.py"


def test_an_edited_photo_with_no_caption_does_not_stop_the_search(tmp_path):
    """One message whose earlier version had no text made every search of the chats fail."""
    db = tmp_path / "messages.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (connection_id, chat_id, message_id, chat_name, chat_username, sender_name, sender_id, "
                "direction, date, text, media_json, edit_count, deleted_at)")
    con.execute("CREATE TABLE message_versions (connection_id, chat_id, message_id, text, replaced_at)")
    now = int(time.time())
    con.executemany("INSERT INTO messages VALUES ('c', 7, ?, 'Robin', NULL, 'Robin', 7, 'in', ?, ?, NULL, ?, NULL)",
                    [(1, now - 60, "the Volta is ready", 1), (2, now - 50, "see you", 0), (3, now - 40, "at noon", 1)])
    con.executemany("INSERT INTO message_versions VALUES ('c', 7, ?, ?, ?)", [(1, None, now - 55), (3, "the Volta at ten", now - 35)])
    con.commit()
    con.close()
    env = {**os.environ, "SUSLIK_TELEGRAM_BUSINESS_DB": str(db), "SUSLIK_TELEGRAM_VAULT_DIR": str(tmp_path / "none"),
           "MYBOT_CONFIG_DIR": str(ROOT / "config")}
    r = subprocess.run([sys.executable, str(TOOL), "search", "--text", "volta", "--since", "1d", "--json"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-600:]
    assert {m["message_id"] for m in json.loads(r.stdout)["results"]} == {1, 3}         # 3 by what it said before


def test_a_chat_has_the_name_the_owner_gave_it(tmp_path):
    """A friend who calls himself "." was listed as "." and the owner had to ask who that was."""
    db, vault = tmp_path / "messages.sqlite", tmp_path / "Telegram"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (connection_id, chat_id, message_id, chat_name, chat_username, sender_name, sender_id, "
                "direction, date, text, media_json, edit_count, deleted_at)")
    con.execute("CREATE TABLE message_versions (connection_id, chat_id, message_id, text, replaced_at)")
    now = int(time.time())
    con.executemany("INSERT INTO messages VALUES ('c', ?, 1, ?, NULL, ?, ?, 'in', ?, 'hello', NULL, 0, NULL)",
                    [(7, ".", ".", 7, now - 60), (8, "Mina", "Mina", 8, now - 50)])
    con.commit()
    con.close()
    (vault / "Robin_Film").mkdir(parents=True)
    (vault / "Robin_Film" / "Robin_Film.md").write_text('---\ntags: [telegram]\naliases: ["Robin Film"]\nchat_id: 7\n---\n\n# Robin Film\n', "utf-8")
    env = {**os.environ, "SUSLIK_TELEGRAM_BUSINESS_DB": str(db), "SUSLIK_TELEGRAM_VAULT_DIR": str(vault),
           "MYBOT_CONFIG_DIR": str(ROOT / "config")}

    def run(*args):
        r = subprocess.run([sys.executable, str(TOOL), *args], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr[-600:]
        return r.stdout
    listed = run("waiting")
    assert 'chat=Robin Film (id 7, on Telegram ".")' in listed and "from=Robin Film |" in listed
    assert "chat=Mina (id 8) |" in listed                                       # no name of his own: theirs
    assert json.loads(run("search", "--chat", "robin", "--source", "live", "--json"))["count"] == 1
    assert json.loads(run("search", "--who", ".", "--chat", "7", "--source", "live", "--json"))["count"] == 1


def _send(tmp_path, card):
    """tgreply.py send for a draft "On my way" with the gateway's `card`: (exit code, what Telegram got, card closed)."""
    db = tmp_path / "drafts.sqlite"
    tg, closed = [], []

    class Fake(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _json(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._json(card)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
            if self.path.endswith("/close"):
                closed.append(json.loads(body))
                return self._json({"ok": True})
            tg.append(body)
            return self._json({"ok": True, "result": {"message_id": 5}})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    (tmp_path / "token").write_text("t")
    env = {**os.environ, "SUSLIK_TELEGRAM_BUSINESS_DB": str(tmp_path / "messages.sqlite"), "SUSLIK_TELEGRAM_DRAFTS_DB": str(db),
           "SUSLIK_TELEGRAM_VAULT_DIR": str(tmp_path / "none"), "TELEGRAM_BOT_TOKEN": "T", "TELEGRAM_API_BASE": base,
           "SUSLIK_CARDS_URL": base, "SUSLIK_NOTIFY_TOKEN_FILE": str(tmp_path / "token"), "MYBOT_CONFIG_DIR": str(ROOT / "config")}
    tool = [sys.executable, str(TOOL.with_name("tgreply.py"))]
    subprocess.run([*tool, "skip", "--draft", "d_0"], env=env, check=True, capture_output=True, timeout=60)     # makes the store
    con = sqlite3.connect(db)
    con.execute("DELETE FROM drafts")
    con.execute("INSERT INTO drafts (id, chat_id, chat_name, connection_id, text, state, created_at, updated_at) "
                "VALUES ('d_1', 7, 'Robin', 'c', 'On my way', 'draft', 1, 1)")
    con.commit()
    con.close()
    r = subprocess.run([*tool, "send", "--draft", "d_1", "--card", "c_1"], env=env, capture_output=True, text=True, timeout=60)
    srv.shutdown()
    return r.returncode, tg, closed


def test_his_written_send_counts_and_nothing_less_does(tmp_path):
    """He wrote "send them all" and was told to tap twelve buttons."""
    options = [{"id": "send:d_1", "label": "Send"}, {"id": "skip:d_1", "label": "Skip"}]
    shown = {"state": "open", "answer": None, "card": {"text": "On my way", "options": options}}
    wrote = {"id": 9, "text": "send them all", "at": 1}
    cases = {"wrote": ({**shown, "ownerWrote": wrote}, True), "silent": ({**shown, "ownerWrote": None}, False),
             "closed": ({**shown, "state": "replaced", "ownerWrote": wrote}, False),
             "other text": ({**shown, "card": {"text": "Not coming", "options": options}, "ownerWrote": wrote}, False),
             "tapped": ({**shown, "state": "answered", "answer": {"action": "option", "option": "send:d_1"}}, True)}
    for name, (card, goes) in cases.items():
        folder = tmp_path / name.replace(" ", "_")
        folder.mkdir()
        code, tg, closed = _send(folder, card)
        assert (code == 0, len(tg)) == (goes, int(goes)), name
        assert bool(closed) == (name == "wrote"), name
