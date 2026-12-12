#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Daily: refresh the registry from all sources, then ask the owner up to N "same person?" questions and up to N
"is this their name?" questions (names a source gave someone that do not fit their name) on Telegram.
Runs on the host (systemd user timer). Replies are handled by the bot's people-registry skill (people.py answer)."""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import people_match as M
import people_seed
from people import label
from people_registry import Registry

PER_DAY = int(os.environ.get("PEOPLE_QUESTIONS_PER_DAY", "5"))


def secrets() -> dict:
    out = {}
    for line in (people_seed.ROOT / "secrets.env").read_text().splitlines():
        m = re.match(r"^([A-Z_]+)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def compose_names(reg, names) -> list[str]:
    """The "is this their name?" part: one line per question, n<id>."""
    lines = ["🏷 Is this their name?", ""]
    for q in names:
        why = f" · {q['why']}" if q["why"] else ""
        lines.append(f"n{q['id']}  «{q['text']}» for {label(reg, q['person_id'])}  (from {q['source'] or '?'}{why})")
    return lines + ["", "Reply e.g. «n7 same, n8 different» (different: it is someone else's name and will not be added again)."]


def compose(reg, qs: list[dict], exact: int) -> str:
    if not qs:
        return ""
    lines = ["👥 Same person?", ""]
    for g in qs:
        lines.append(f"q{g['id']}  ({g['rule'].replace('_', ' ')})")
        for i, m in enumerate(g["members"]):
            lines.append(f"   {chr(97 + i)}) {label(reg, m)}")
    lines += ["", "Reply e.g. «q12 same, q13 different, q14 skip», or «q12 a c same» if only some are one person."]
    if exact > 1:
        lines.append(f"{exact} more pairs share exactly the same full name — «accept all exact names» merges them at once.")
    lines.append("ref: people-queue")
    return "\n".join(lines)


def main() -> int:
    reg = Registry()
    seeded = people_seed.seed(reg)
    added = M.suggest(reg)
    dry = "--dry-run" in sys.argv
    qs = M.groups(reg, PER_DAY) if dry else M.ask(reg, PER_DAY)
    names = reg.name_questions(PER_DAY)
    print(json.dumps({"seeded": seeded, "new_candidates": added, "asking": len(qs), "asking_names": len(names), **reg.stats()}))
    if dry:
        for i, g in enumerate(qs):
            g["id"] = f"?{i}"
        print("\n\n".join(t for t in (compose(reg, qs, 0), "\n".join(compose_names(reg, names)) if names else "") if t))
        return 0
    if not qs and not names:
        return 0
    exact = reg.db.execute("SELECT COUNT(*) FROM candidate WHERE state='pending' AND rule='full_name' AND asked_at IS NULL").fetchone()[0]
    text = "\n\n".join(t for t in (compose(reg, qs, exact), "\n".join(compose_names(reg, names)) if names else "") if t)
    reg.db.executemany("UPDATE alias_question SET asked_at=? WHERE id=?", [(time.time(), q["id"]) for q in names])
    body = urllib.parse.urlencode({"chat_id": people_seed.OWNER_TG, "text": text}).encode()
    api = (people_seed.settings.get("TELEGRAM_API_ROOT") or "https://api.telegram.org").rstrip("/")
    urllib.request.urlopen(f"{api}/bot{secrets()['TELEGRAM_BOT_TOKEN']}/sendMessage",
                           data=body, timeout=30).read()
    return 0


if __name__ == "__main__":
    sys.exit(main())
