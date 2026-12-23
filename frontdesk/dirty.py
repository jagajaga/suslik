# SPDX-License-Identifier: AGPL-3.0-only
"""desk-dirty (docs/CIRCLES.md §7.4): the 1-minute trigger. Standard library only, so the scheduler runs it on the
host. It never parses the logs: it compares the heads file desk-core publishes (an untrusted trigger only) with a
reader's marks, and the reader's last run with its period.

    python3 frontdesk/dirty.py CIRCLES_DIR READER HEADS_FILE PERIOD_S     exit 0: a run is due; 3: not yet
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
WANTS = os.path.join("desk-open", "wants")                # frontdesk/wants.py DIR (proto.OPEN_DIR)


def wants_due(circles_dir: str) -> bool:
    """desk-export is due at once for an open question whose facts its last run did not pick: a want (desk-core's,
    frontdesk/wants.py) its person's manifest does not list in `asked` at that time. Read as a trigger only: desk-core
    checks the signed manifest. The time from a question to its draft is then the scheduler's minute, desk-export's run
    and desk-core's next look (core_desk.WANT_LOOK_MS), about one to two minutes."""
    d = os.path.join(circles_dir, WANTS)
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    except OSError:
        return False
    for name in names:
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                w = json.load(f)
            person, ask, at = w["person"], w["ask"], w["at"]
            if not isinstance(person, str) or "/" in person or person.startswith("."):
                continue
            with open(os.path.join(circles_dir, "release", person, "manifest.json"), encoding="utf-8") as f:
                asked = json.load(f)["obj"].get("asked") or {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return True
        if asked.get(ask) != at:
            return True
    return False


def main(argv: list[str]) -> int:
    now = int(time.time() * 1000)
    circles, reader, heads, period = argv[0], argv[1], argv[2], int(argv[3])
    if reader not in HEAD_OF:
        return 2
    go = set_up(circles) and (due(circles, reader, heads, HEAD_OF[reader], period * 1000, now)
                              or reader == "desk-export" and wants_due(circles))
    return 0 if go and not held_after_restore(circles, reader, heads, now) else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
