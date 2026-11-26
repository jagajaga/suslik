#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""garmin-sync: the owner's Garmin Connect data into the `garmin` skill's store, host side.

The Garmin login (email, password) and its session tokens stay on the host
(~/.local/state/suslik/garmin/, not mounted into the assistant). The assistant only reads the
store, openclaw/garmin/garmin.sqlite. Runs every 30 minutes (garmin-sync.timer): fills any missing
day of the last year, then refreshes yesterday and today.

    sync.py            one run
    sync.py --days N   backfill window (default 365)
"""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "openclaw" / "skills" / "garmin"))
import garmin_monitor as gm  # noqa: E402
from garminconnect import Garmin  # noqa: E402

STATE = Path(os.environ.get("GARMIN_STATE_DIR", Path.home() / ".local/state/suslik/garmin"))
DATA = Path(os.environ.get("GARMIN_DATA_DIR", REPO / "openclaw" / "garmin"))
DB = DATA / "garmin.sqlite"
STATUS = DATA / "sync-status.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("garmin-sync")


def write_status(result: str, ok: bool) -> None:
    prev = {}
    try:
        prev = json.loads(STATUS.read_text())
    except (OSError, ValueError):
        pass
    now = datetime.now().isoformat(timespec="seconds")
    st = {"at": now, "result": result, "last_ok": now if ok else prev.get("last_ok")}
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, STATUS)


def client() -> Garmin:
    creds = json.loads((STATE / "credentials.json").read_text())
    tokens = STATE / "tokens"
    tokens.mkdir(mode=0o700, exist_ok=True)
    c = Garmin(email=creds["email"], password=creds["password"])
    c.login(str(tokens))   # the saved session first; the password only when it has expired
    return c


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=365)
    a = p.parse_args()
    DATA.mkdir(exist_ok=True)
    lock = open(STATE / "sync.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("another sync is running")
        return 0
    try:
        gm.init_db(str(DB))
        con = sqlite3.connect(str(DB), timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        c = client()
        gm.backfill(c, con, days=a.days)
        today = datetime.now()
        for d in ((today - timedelta(days=1)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")):
            for fetch in (gm.fetch_daily_summary, gm.fetch_body_composition, gm.fetch_sleep, gm.fetch_activities,
                          gm.fetch_heart_rate, gm.fetch_hrv, gm.fetch_training_metrics):
                fetch(c, d, con)
            gm.reconcile_daily_with_activities(con, d)
        n = con.execute("SELECT count(*) FROM daily_summary").fetchone()[0]
        con.close()
        write_status(f"ok, {n} days stored", True)
        log.info("synced; %d days stored", n)
        return 0
    except Exception as e:  # noqa: BLE001 — recorded for the assistant, never the credentials
        msg = f"{type(e).__name__}: {str(e)[:200]}"
        log.error("sync failed: %s", msg)
        write_status("failed: " + msg, False)
        return 1


def _paused_in_app(source: str) -> bool:
    """The owner paused this sync in the apps (Memory ▸ garmin; scripts/sources.py)."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../scripts"))
        import sources
        ok, why = sources.allowed("backup", source)
    except Exception:  # noqa: BLE001 - a broken settings file is no reason to stop
        return False
    if not ok:
        print(f"skipped: {why}")
    return not ok


if __name__ == "__main__":
    sys.exit(0 if _paused_in_app("garmin") else main())
