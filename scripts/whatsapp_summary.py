# SPDX-License-Identifier: AGPL-3.0-only
"""What one WhatsApp import run did across its phones, in the words the apps, ./install doctor and the health monitor
share. scripts/whatsapp-import.sh leaves each phone's result in .status.<number>.json (state ok | needs_key | signin |
failed | stale); a phone that still waits for its own 64-character key is the owner's to give, not a failed import:

    Imported 2 of 3 phones; +0303 needs its key.

    whatsapp_summary.py [--since EPOCH] [DIR]   print `partial: <that>` (scripts/whatsapp-daily.sh hands it to the
                                                scheduler, which keeps it as the run's own word: scripts/job_view.py)

Nothing is printed when every phone imported, or when one really failed (the run fails then, and says so itself).
Phones are named by their last four digits only."""
from __future__ import annotations

import glob
import json
import os
import re
import sys


def summary(statuses: dict[str, dict]) -> str | None:
    """statuses: number -> {"state", ...} of this run's phones."""
    if not statuses:
        return None
    states = {n: str((st or {}).get("state") or "") for n, st in statuses.items()}
    if any(s not in ("ok", "needs_key") for s in states.values()):
        return None
    keyless = sorted(n for n, s in states.items() if s == "needs_key")
    if not keyless:
        return None
    names = [f"+{n[-4:]}" for n in keyless]
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    total = len(states)
    done = total - len(keyless)
    need = "needs its key" if len(names) == 1 else "need their keys"
    return f"Imported {done} of {total} phone{'s' if total != 1 else ''}; {who} {need}."


def read_statuses(home: str, since: float = 0.0) -> dict[str, dict]:
    out = {}
    for path in glob.glob(os.path.join(home, ".status.*.json")):
        n = os.path.basename(path)[len(".status."):-len(".json")]
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        if re.fullmatch(r"\d{6,15}", n) and isinstance(st, dict) and float(st.get("at") or 0) >= since:
            out[n] = st
    return out


def main(argv: list[str]) -> int:
    since = 0.0
    if argv[:1] == ["--since"] and len(argv) >= 2:
        since, argv = float(argv[1]), argv[2:]
    home = argv[0] if argv else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                             "whatsapp-importer", "data")
    line = summary(read_statuses(home, since))
    if line:
        print(f"partial: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
