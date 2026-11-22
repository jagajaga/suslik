#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Member counts of every Telegram group, for the group-size rule in backup.sh.

Owner, 2026-11-19: "no groups backup where there are more than 25 people". backup.sh reads
config/group-sizes.json and backs up a group only when its member count is known and at most
TELEGRAM_MAX_GROUP_MEMBERS (default 25). Basic groups are counted with bin/getchatmembers,
supergroups with `tdl chat users`. A count is refreshed when missing or older than 7 days, so a
daily run asks Telegram only about new groups and once a week about the rest. Run from the data
home (daily.sh does, before the export, while it holds the session).
"""
import json
import os
import subprocess
import sys
import tempfile
import time

BIN = os.path.dirname(os.path.abspath(__file__))
ROOT = os.getcwd()
META = os.path.join(ROOT, "config", "chats-meta.json")
OUT = os.path.join(ROOT, "config", "group-sizes.json")
STORAGE = f"type=bolt,path={ROOT}/config/session"
MAX_AGE_S = 7 * 86400


def chat_list() -> list:
    r = subprocess.run([os.path.join(BIN, "tdl"), "chat", "ls", "-o", "json", "--storage", STORAGE],
                       capture_output=True, text=True, timeout=300)
    if r.returncode == 0:
        try:
            return json.loads(r.stdout)
        except ValueError:
            pass
    with open(META) as f:  # the copy build-all.sh saved on the previous run
        return json.load(f)


def count(gid: int):
    r = subprocess.run([os.path.join(BIN, "getchatmembers"), "-chat", str(gid),
                        "-storage", os.path.join(ROOT, "config", "session")],
                       capture_output=True, text=True, timeout=120)
    if r.returncode == 0:
        return len(json.loads(r.stdout or "[]")), "basic"
    with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
        r = subprocess.run([os.path.join(BIN, "tdl"), "chat", "users", "-c", str(gid), "-o", tmp.name,
                            "--storage", STORAGE], capture_output=True, text=True, timeout=900)
        if r.returncode == 0:
            with open(tmp.name) as f:
                d = json.load(f)
            users = d.get("users", []) if isinstance(d, dict) else d
            return len(users), "super"
    return None, ((r.stderr or r.stdout).strip().splitlines() or ["unknown error"])[-1][:200]


def main() -> int:
    try:
        with open(OUT) as f:
            sizes = json.load(f)
    except (OSError, ValueError):
        sizes = {}
    now = int(time.time())
    asked = 0
    for c in chat_list():
        if c.get("type") != "group":
            continue
        key = str(c["id"])
        old = sizes.get(key) or {}
        if old.get("members") is not None and now - old.get("checked", 0) < MAX_AGE_S:
            continue
        n, how = count(c["id"])
        sizes[key] = {"name": c.get("visible_name", ""), "members": n, "how": how, "checked": now}
        asked += 1
        time.sleep(0.5)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sizes, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    known = [v for v in sizes.values() if v.get("members") is not None]
    print(f"group sizes: {len(sizes)} groups, {asked} asked now, "
          f"{sum(v['members'] > 25 for v in known)} over 25, {len(sizes) - len(known)} unknown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
