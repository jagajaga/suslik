# SPDX-License-Identifier: AGPL-3.0-only
"""What one WhatsApp import run did across its phones, in the words the apps, ./install doctor and the health monitor
share. scripts/whatsapp-import.sh leaves each phone's result in .status.<number>.json (state ok | needs_key | signin |
uploading | failed | stale); a phone that still waits for its own 64-character key is the owner's to give, and one
whose backup is still uploading the phone's to finish, not a failed import:

    Imported 2 of 3 phones; +0303 needs its own backup key.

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


WAITING = ("needs_key", "uploading")       # a phone the owner's own step brings back, not a failed import


def _names(nums: list[str]) -> str:
    names = [f"+{n[-4:]}" for n in nums]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def waiting_words(statuses: dict[str, dict]) -> list[str]:
    """What each phone that waits for the owner needs, one clause per kind ("+0303 needs its own backup key")."""
    states = {n: str((st or {}).get("state") or "") for n, st in statuses.items()}
    out = []
    keyless = sorted(n for n, s in states.items() if s == "needs_key")
    if keyless:
        out.append(f"{_names(keyless)} {'needs its own backup key' if len(keyless) == 1 else 'need their own backup keys'}")
    uploading = sorted(n for n, s in states.items() if s == "uploading")
    if uploading:
        out.append(f"{_names(uploading)}{chr(39)}s backup is still uploading from the phone" if len(uploading) == 1
                   else f"the backups of {_names(uploading)} are still uploading from the phones")
    return out


def summary(statuses: dict[str, dict]) -> str | None:
    """statuses: number -> {"state", ...} of this run's phones."""
    if not statuses:
        return None
    states = {n: str((st or {}).get("state") or "") for n, st in statuses.items()}
    if any(s not in ("ok",) + WAITING for s in states.values()):
        return None
    waiting = [n for n, s in states.items() if s in WAITING]
    if not waiting:
        return None
    total = len(states)
    done = total - len(waiting)
    return f"Imported {done} of {total} phone{'s' if total != 1 else ''}; {'; '.join(waiting_words(statuses))}."


# why a phone did not import, in the owner's words (the importer's one-word reason: whatsapp-importer/import.sh)
WHY = {
    "not_found": "its backup is not on Google Drive",
    "wrong_backup": "the download did not confirm the requested phone",
    "decrypt_failed": "its own backup key does not open its backup",
    "increments_unread": "its daily backups could not be read",
    "no_account": "it has no Google account set",
    "no_signin": "its Google account needs a sign-in",
    "signin_refused": "its Google account needs a sign-in",
    "bad_setting": "its settings are wrong",
}


def failure(statuses: dict[str, dict]) -> str | None:
    """A run that failed, said for what it is: which phones imported and why each other one did not. None when no
    phone says (the run failed before any phone, or wrote no status)."""
    if not statuses:
        return None
    states = {n: str((st or {}).get("state") or "") for n, st in statuses.items()}
    bad = sorted(n for n, s in states.items() if s not in ("ok",) + WAITING)
    if not bad:
        return None
    parts = []
    for n in bad:
        st, why = states[n], str((statuses[n] or {}).get("why") or "")
        if st == "signin":
            words = WHY["no_signin"]
        elif st == "stale":
            words = "its newest messages are much older than its backup"
        else:
            words = WHY.get(why, "its import failed")
        parts.append(f"+{n[-4:]} did not import: {words}")
    total, done = len(states), sum(1 for s in states.values() if s == "ok")
    return f"Imported {done} of {total} phone{'s' if total != 1 else ''}; " + "; ".join(parts + waiting_words(statuses)) + "."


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
