# SPDX-License-Identifier: AGPL-3.0-only
"""desk-dirty (docs/CIRCLES.md §7.4): the 1-minute trigger. Standard library only, so the scheduler runs it on the
host. It never parses the logs: it compares the heads file desk-core publishes (an untrusted trigger only) with a
reader's marks, and the reader's last run with its period.

    python3 frontdesk/dirty.py CIRCLES_DIR READER HEADS_FILE PERIOD_S     exit 0: a run is due; 3: not yet
    python3 frontdesk/dirty.py CIRCLES_DIR READER --look                  exit 0: its marks are missing
"""
from __future__ import annotations

import json
import os
import sys
import time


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
    return os.path.exists(os.path.join(circles_dir, "anchor", "genesis.cbor")) and not all(
        os.path.exists(os.path.join(circles_dir, "marks", reader, f"{c}.json")) for c in CHAINS)


HEAD_OF = {"desk-export": os.path.join("release-head", "head.json"), "day-signer": os.path.join("days", "head.json")}


def main(argv: list[str]) -> int:
    if argv[2:] == ["--look"]:
        return 0 if never_looked(argv[0], argv[1]) else 3
    circles, reader, heads, period = argv[0], argv[1], argv[2], int(argv[3])
    if reader not in HEAD_OF:
        return 2
    return 0 if due(circles, reader, heads, HEAD_OF[reader], period * 1000, int(time.time() * 1000)) else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
