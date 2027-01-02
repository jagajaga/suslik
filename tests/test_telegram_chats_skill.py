# SPDX-License-Identifier: AGPL-3.0-only
"""The bot's chat search (openclaw/skills/telegram-chats/tgchats.py), run as the bot runs it."""
import json
import os
import sqlite3
import subprocess
import sys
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
