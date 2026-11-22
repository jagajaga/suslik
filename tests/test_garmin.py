# SPDX-License-Identifier: AGPL-3.0-only
"""The `garmin` skill (the owner's Garmin bot moved into the assistant, 2026-11-15)."""
import json
import os
import re
import sqlite3
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "openclaw", "skills", "garmin")
sys.path.insert(0, SKILL)
import garmin_monitor as gm  # noqa: E402


@pytest.fixture
def data(tmp_path):
    db = tmp_path / "garmin.sqlite"
    gm.init_db(str(db))
    c = sqlite3.connect(db)
    for i, (d, steps, score) in enumerate([("2026-11-09", 9000, 80), ("2026-11-10", 4000, 70), ("2026-11-11", 12000, 88)]):
        c.execute("INSERT INTO daily_summary (date, total_steps) VALUES (?, ?)", (d, steps))
        c.execute("INSERT INTO sleep_data (date, sleep_score, total_sleep_min) VALUES (?, ?, ?)", (d, score, 420 + i))
    c.commit()
    (tmp_path / "settings.json").write_text(json.dumps({"goal_text": "10 km under 50 min", "goal_days": "2,4,6", "ai_days": "3,7"}))
    return tmp_path


def run(data, *args):
    r = subprocess.run([sys.executable, os.path.join(SKILL, "garmin.py"), *args], capture_output=True, text=True,
                       env={**os.environ, "GARMIN_DATA_DIR": str(data)})
    return r.returncode, r.stdout + r.stderr


def test_no_credentials_or_senders_in_the_skill():
    for f in os.listdir(SKILL):
        if f.endswith(".py"):
            t = open(os.path.join(SKILL, f)).read()
            assert "api.telegram.org" not in t and "ANTHROPIC_API_KEY" not in t and "TELEGRAM_TOKEN" not in t, f
            assert not re.search(r"sk-ant-|\d{8,10}:AA[\w-]{30,}", t), f


def test_history_day_and_bad_columns(data):
    code, out = run(data, "history", "sleep_data.sleep_score", "--days", "4000")
    assert code == 0 and "2026-11-11  88" in out and "n=3" in out
    code, out = run(data, "history", "sleep_data.nope")
    assert code == 1 and "sleep_score" in out
    code, out = run(data, "history", "users.password")
    assert code == 1
    code, out = run(data, "day", "2026-11-10")
    assert json.loads(out)["daily_summary"]["total_steps"] == 4000


@pytest.mark.parametrize("date,ai,goal", [("2026-11-11", "YES", "no"), ("2026-11-10", "no", "YES"), ("2026-11-09", "no", "no")])
def test_the_report_says_which_ai_parts_are_due_on_his_days(data, date, ai, goal):
    code, out = run(data, "report", "--date", date)
    assert code == 0, out
    assert f"AI analysis {ai}; goal coaching {goal}" in out
    assert ("BRIEF: AI HEALTH ANALYSIS" in out) == (ai == "YES")
    assert ("10 km under 50 min" in out) == (goal == "YES")
    # The old bot's report in markdown bold, or, on a day with gaps, the raw numbers instead (never nothing).
    assert "**GARMIN DAILY HEALTH REPORT**" in out or ("could not be built" in out and "total_steps" in out)


def test_telegram_bold_becomes_markdown_bold():
    import garmin
    assert garmin.suslik_md("🏋️ *REPORT*\n🌊 *Deep sleep low* (0.6h). 2*3 x*y") == "🏋️ **REPORT**\n🌊 **Deep sleep low** (0.6h). 2*3 x*y"


def test_all_forces_both_parts(data):
    out = run(data, "report", "--date", "2026-11-09", "--all")[1]
    assert "AI analysis YES; goal coaching YES" in out


def test_settings_and_notes(data):
    assert run(data, "settings", "--time", "25:00")[0] == 1
    out = run(data, "settings", "--ai-days", "1,9,7", "--time", "09:30")[1]
    s = json.loads(out.splitlines()[-1])
    assert s["ai_days"] == "1,7" and s["message_time"] == "09:30" and s["goal_text"] == "10 km under 50 min"
    out = run(data, "notes", "add", "no", "peanuts")[1]
    assert "no peanuts" in out
    nid = out.split()[0]
    assert "no peanuts" not in run(data, "notes", "del", nid)[1]


def test_save_report_feeds_the_next_context(data, tmp_path):
    f = tmp_path / "r.md"
    f.write_text("Rule-based part.\n\n**🤖 AI HEALTH ANALYSIS**\nYesterday: sleep was short.")
    assert run(data, "save-report", "--text-file", str(f), "--date", "2026-11-10")[0] == 0
    assert "Yesterday: sleep was short." in run(data, "context", "--date", "2026-11-11")[1]
