# SPDX-License-Identifier: AGPL-3.0-only
"""desk-dirty (docs/CIRCLES.md §7.4): the 1-minute trigger. Standard library only, so the scheduler runs it on the
host. It never parses the logs: it compares the heads file desk-core publishes (an untrusted trigger only) with a
reader's marks, and the reader's last run with its period.

    python3 frontdesk/dirty.py CIRCLES_DIR READER HEADS_FILE PERIOD_S     exit 0: a run is due; 3: not yet
    python3 frontdesk/dirty.py CIRCLES_DIR READER --look                  exit 0: its marks are missing; 3: they are
                                                                          there; 5: it waits for the owner's signature
"""
from __future__ import annotations

import json
import os
import sys
import time


def set_up(circles_dir: str) -> bool:
    """There is a genesis: before one no reader has anything to read, so none is started."""
    return os.path.exists(os.path.join(circles_dir, "anchor", "genesis.cbor"))


def due(circles_dir: str, reader: str, heads_file: str, head_file: str, period_ms: int, now_ms: int) -> bool:
    try:
        with open(os.path.join(circles_dir, head_file), encoding="utf-8") as f:
            at = int(json.load(f)["obj"]["at"])
        if now_ms - at >= period_ms:
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return True
    try:
        with open(heads_file, encoding="utf-8") as f:
            heads = json.load(f).get("heads") or {}
    except (OSError, ValueError, AttributeError):
        return False
    for chain, head in sorted(heads.items()):
        if not isinstance(chain, str) or not chain.isalpha():
            continue
        try:
            with open(os.path.join(circles_dir, "marks", reader, f"{chain}.json"), encoding="utf-8") as f:
                if json.load(f).get("head") != head:
                    return True
        except (OSError, ValueError, AttributeError):
            return True
    return False


CHAINS = ("approvers", "askers", "release", "changes")      # proto.CHAINS; this file imports nothing of the desk


def never_looked(circles_dir: str, reader: str) -> bool:
    """There is a genesis and a mark of this reader is missing: it has not taken the logs yet."""
    return set_up(circles_dir) and not all(
        os.path.exists(os.path.join(circles_dir, "marks", reader, f"{c}.json")) for c in CHAINS)


WAIT_S = 600


def held_after_restore(circles_dir: str, reader: str, heads_file: str, now_ms: int) -> bool:
    """After a restore (marks/<reader>/restored.json, a mark still missing) the reader waits for the owner to sign the
    current heads, which may take days: while desk-core's published heads stay as they were at the last start, it is
    looked at again every 10 minutes, not every minute. Notes the heads of the start it allows."""
    marks = os.path.join(circles_dir, "marks", reader)
    if not os.path.exists(os.path.join(marks, "restored.json")) \
            or all(os.path.exists(os.path.join(marks, f"{c}.json")) for c in CHAINS):
        return False
    try:
        with open(heads_file, encoding="utf-8") as f:
            heads = json.load(f)["heads"]
    except (OSError, ValueError, KeyError, TypeError):
        heads = None
    note = os.path.join(circles_dir, "jobs", f".{reader}.restored")
    try:
        with open(note, encoding="utf-8") as f:
            last = json.load(f)
        if last["heads"] == heads and 0 <= now_ms - last["at"] < WAIT_S * 1000:
            return True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        with open(note, "w", encoding="utf-8") as f:
            json.dump({"heads": heads, "at": now_ms}, f)
    except OSError:
        pass                                    # no note, no pause
    return False


HEAD_OF = {"desk-export": os.path.join("release-head", "head.json"), "day-signer": os.path.join("days", "head.json")}


def main(argv: list[str]) -> int:
    now = int(time.time() * 1000)
    if argv[2:] == ["--look"]:
        heads = os.path.join(argv[0], "desk", "heads.json")
        if not never_looked(argv[0], argv[1]):
            return 3
        return 5 if held_after_restore(argv[0], argv[1], heads, now) else 0
    circles, reader, heads, period = argv[0], argv[1], argv[2], int(argv[3])
    if reader not in HEAD_OF:
        return 2
    go = set_up(circles) and due(circles, reader, heads, HEAD_OF[reader], period * 1000, now)
    return 0 if go and not held_after_restore(circles, reader, heads, now) else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
