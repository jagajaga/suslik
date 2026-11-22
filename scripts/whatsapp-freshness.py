#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fail when a WhatsApp backup is much newer than the newest message we parsed from it.

The importer writes, per number, `.backup-time.<N>` (Drive's updateTime of the backup) and
`.increments.<N>.json` (newest parsed message after applying msgstore-increment-*.db). If the backup
is more than --hours newer than that message, something is not being imported (e.g. a new
increment format) — exit 1 so the daily job's failure alert fires. Stdlib only.

  whatsapp-freshness.py <number> <data-dir> [--hours 48]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone


def parse_drive_time(s: str) -> float:
    s = s.strip().rstrip("Z")
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if "." in s else "%Y-%m-%dT%H:%M:%S"
    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp()


def check(number: str, data_dir: str, hours: float) -> tuple[bool, str]:
    bt_path = os.path.join(data_dir, f".backup-time.{number}")
    st_path = os.path.join(data_dir, f".increments.{number}.json")
    try:
        with open(bt_path, encoding="utf-8") as f:
            backup = parse_drive_time(f.read())
        with open(st_path, encoding="utf-8") as f:
            newest = float(json.load(f)["newest"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        return False, f"[{number}] freshness unknown ({e.__class__.__name__}: {e})"
    fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%F %H:%M UTC")
    lag = (backup - newest) / 3600
    msg = f"[{number}] backup {fmt(backup)}, newest parsed message {fmt(newest)} (lag {lag:.0f} h)"
    if hours > 0 and lag > hours:
        return False, msg + f" > {hours:g} h: newer messages in the backup are NOT being imported"
    return True, msg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("number")
    ap.add_argument("data_dir")
    ap.add_argument("--hours", type=float, default=48.0, help="0 disables the check")
    a = ap.parse_args(argv)
    ok, msg = check(a.number, a.data_dir, a.hours)
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
