#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Which senders and folders of the vault prove nothing about the owner, worked out from the vault itself.

An assistant's answers and notes a machine made up from other notes would turn its guesses into evidence for the cards
(scripts/memory_cards.py). One reader sees who writes and what the folders hold, and names them. Asked again when a new
folder or a new busy sender is there. MEMORY_CARDS_SKIP and MEMORY_CARDS_MACHINES name more, by hand.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from functools import partial
from pathlib import Path

import memory_cards as mc

SENDERS, BUSY = 400, 100      # senders shown, by how much they wrote; one who wrote less than BUSY is no reason to ask again
SAMPLES = 4
WEEK = 7 * 86400              # how often the senders are counted; a new folder is seen at once

SORT = """Below are the folders of {owner}'s notes and messages, and who writes in his chats and mails. His assistant works out what is true about his life from them. Name what must not count as evidence:

- "programs": senders whose words are made up by a program: an AI assistant, a chat bot that answers questions, his own assistant under whatever name it has. Not the automatic notices of a bank, shop, airline, calendar or company: those report what happened. Not a person or a company that only sounds like a program.
- "folders": folders in which nothing is first-hand: profiles, summaries or digests a program made from other notes here; templates; the trash; leftovers of an editor or a plugin. Not chats, mail, calendar, diary, notes he wrote, and not transcripts or records of real meetings and calls, also when a program wrote them down.

Look with search and read where the samples do not settle it. In doubt, leave it out of both lists: it then counts. Finish with save_sources.

FOLDERS (files; some of them)
{folders}

SENDERS (messages; some of them)
{senders}"""

SAVE = {"name": "save_sources", "description": "Save the names, exactly as they are listed.",
        "input_schema": mc.obj(dict.fromkeys(("programs", "folders"), {"type": "array", "items": mc.TEXT}))}


def spread(rows: list, n: int) -> list:
    return rows if len(rows) <= n else [rows[i * len(rows) // n] for i in range(n)]


def seen(vault: mc.Vault) -> tuple[dict[str, list], dict[str, list], Counter]:
    """(files by top folder, a few messages by sender, messages by sender)."""
    folders: dict[str, list] = {}
    said: dict[str, list] = {}
    count: Counter = Counter()
    for path in sorted(vault.root.rglob("*.md")):
        rel = str(path.relative_to(vault.root))
        top = rel.split("/")[0]
        if top in vault.skip or "/" not in rel or top.startswith("."):
            continue
        folders.setdefault(top, []).append(rel)
        for _, who, text in vault.messages(rel):
            if who == "(note)" or not text:
                continue
            count[who] += 1
            if count[who] in (1, 2, 20, 200):           # from its first days and from later
                said.setdefault(who, []).append(" ".join(text.split())[:160])
    return folders, said, count


def unknown(names: dict, given: dict) -> list[str]:
    return [f"not listed: {x}" for field, there in names.items() for x in given[field] if x not in there]


def sort(vault: mc.Vault, state_dir: Path, owner: str, send) -> dict:
    """What proves nothing, asked for when something new is there; kept in sources.json."""
    path = state_dir / "sources.json"
    had = json.loads(path.read_text("utf-8")) if path.exists() else {}
    tops = {p.name for p in vault.root.iterdir() if p.is_dir() and not p.name.startswith(".")} - {*vault.skip}
    if had and tops <= {*had["looked"]} and time.time() - path.stat().st_mtime < WEEK:
        return had
    folders, said, count = seen(vault)
    busy = [who for who, n in count.most_common(SENDERS)]
    met = sorted({w for w in busy if count[w] >= BUSY} | {*had.get("met", [])})
    looked = sorted(tops | {*had.get("looked", [])})
    if had and {*folders} <= {*had["looked"]} and met == had["met"]:
        mc.write(path, {**had, "looked": looked})
        return had

    def begin(rel: str) -> str:
        return f"  {rel}: " + " / ".join(" ".join(t.split()) for _, _, t in vault.messages(rel)[:3])[:200]
    shown = "\n".join(f"{top} ({len(rels)})\n" + "\n".join(map(begin, spread(rels, SAMPLES))) for top, rels in folders.items())
    people = "\n".join(f"{who} ({count[who]}): " + " | ".join(said[who]) for who in busy)
    kept = state_dir / "sources.reading.json"
    kept.unlink(missing_ok=True)
    given = mc.run(vault, "", SORT.format(owner=owner, folders=shown, senders=people), send, mc.logger("sources"), kept,
                   tools=[*(t for t in mc.TOOLS if t["name"] != "save_cards"), SAVE],
                   check=partial(unknown, {"programs": count, "folders": folders}))
    kept.unlink(missing_ok=True)
    out = {field: sorted({*given[field], *had.get(field, [])}) for field in given} | {"looked": looked, "met": met}
    mc.write(path, out)
    return out
