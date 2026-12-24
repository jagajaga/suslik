#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Daily: the cards about the owner's life (scripts/memory_cards.py), brought up to date with what is new.

What was written since the last run, in every chat, mail, note and meeting, goes to one reader together with all the
cards. It works out what changed, looks at older messages where it needs to, and saves only the cards that change or
are new; code checks every quote. The cards as they were are kept beside the state, so nothing is lost. A run that
stops half-way changes nothing and is made again the next time.

Settings: OWNER_NAME, VAULT_HOST_DIR, MEMORY_SUMMARY_DIR; MEMORY_CARDS_SKIP (top folders that are no evidence) and
MEMORY_CARDS_MACHINES (senders that are programs), comma lists. Last line: `RESULT <n> cards`.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(ROOT / "config"))

import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
import memory_cards as mc  # noqa: E402

NEWS_MAX = 700_000        # characters of new messages for one reader
ROUNDS = 3                # readers a run, when there is more
MESSAGE_MAX = 3_000       # characters of one message

DAILY = """These are all the cards about his life as they stand, by subject, and then every message that is new since they were last looked at. Work out what the new messages change:
- a thing ended, was sold, moved, paid, decided or put off; something new began; a date or an amount is now known; a guess is now certain, or was wrong;
- a plan whose day has come: did it happen? A plan whose day has passed is ended, with what became of it.
Most messages change nothing. Check in the older messages before you change what a card says, and before you make a new one: is it already here under another name? One card can matter to two subjects: change both.

Finish with save_cards: only the cards and "not_his" entries that change or are new, whole, each with its subject and under the name it has now, with the messages that show the change added to its evidence. The rest stays as it is. Nothing changed: save empty lists.

{cards}

New messages:
{news}"""


def get(name: str, default: str = "") -> str:
    return os.environ.get(name) or settings.get(name, default) or default


def names(setting: str) -> list[str]:
    return [x.strip() for x in get(setting).split(",") if x.strip()]


def tools(subjects: list[str]) -> list[dict]:
    """The reader's tools, with the subject on every card and without the questions."""
    out = json.loads(json.dumps(mc.TOOLS))
    schema = next(t for t in out if t["name"] == "save_cards")["input_schema"]
    del schema["properties"]["ask_him"]
    schema["required"].remove("ask_him")
    for kind in ("cards", "not_his"):
        item = schema["properties"][kind]["items"]
        item["properties"]["subject"] = {"type": "string", "enum": subjects}
        item["required"].append("subject")
    return out


def news(vault: mc.Vault, state: dict, limit: int = NEWS_MAX) -> tuple[str, dict, bool]:
    """(the new messages by file, what is then seen of each file, whether there is more). Seen is the last moment read in
    a file and how many messages it holds of that moment: a backup can bring an older chat days later."""
    since, seen, found = state["since"], state["seen"], []
    files = [mc.ANSWERS] if vault.answers else []
    for path in vault.root.rglob("*.md"):
        rel = str(path.relative_to(vault.root))
        if rel.split("/")[0] not in vault.skip and path.stat().st_mtime >= state["ran"] - 3600:
            files.append(rel)
    for rel in files:
        last, had = seen.get(rel, (since, 0))
        at_last = 0
        for when, who, text in vault.messages(rel):
            if when == last:
                at_last += 1
            if text and (when > last or when == last and at_last > had):
                found.append((when, rel, who, text))
    found.sort(key=lambda m: m[0])
    shown, now_seen, told, size = {}, dict(seen), set(), 0
    for n, (when, rel, who, text) in enumerate(found):
        if size > limit:
            return page(shown), now_seen, True
        last, had = now_seen.get(rel, (since, 0))
        now_seen[rel] = (when, had + 1 if when == last else 1)
        if (when, who, text) not in told:             # the same chat can be in two files
            told.add((when, who, text))
            line = f"[{when}] {who}: {text[:MESSAGE_MAX]}"
            shown.setdefault(rel, []).append(line)
            size += len(line)
    return page(shown), now_seen, False


def page(shown: dict) -> str:
    return "\n\n".join(f"## {rel}\n" + "\n".join(lines) for rel, lines in shown.items())


def apply(sets: dict, change: dict) -> dict:
    """The subjects that change, each with its cards after it."""
    out = {}
    for subject, old in sets.items():
        mine = {kind: [{k: v for k, v in c.items() if k != "subject"} for c in change[kind] if c["subject"] == subject]
                for kind in ("cards", "not_his")}
        if any(mine.values()):
            out[subject] = {**mc.merged(old, {**mine, "ask_him": old.get("ask_him", [])}), "made": date.today().isoformat()}
    return out


def update(vault: mc.Vault, folder: Path, state_dir: Path, owner: str, send) -> int:
    """Up to ROUNDS readers over what is new; the number of cards saved."""
    state_file = state_dir / "state.json"
    state = json.loads(state_file.read_text("utf-8"))
    count = 0
    for _ in range(ROUNDS):
        began = time.time()
        text, seen, more = news(vault, state)
        if text:
            files = {f: json.loads(f.read_text("utf-8")) for f in sorted(folder.glob("*.json"))}
            sets = {d["subject"]: d for d in files.values()}
            shown = {s: {k: d[k] for k in ("cards", "not_his")} for s, d in sets.items()}
            about = "his whole life: " + "; ".join(d.get("about") or s for s, d in sets.items())
            kept = state_dir / "reading.json"
            kept.unlink(missing_ok=True)
            change = mc.run(vault, mc.RULES.format(owner=owner, today=date.today().isoformat(), about=about),
                            DAILY.format(cards=json.dumps(shown, ensure_ascii=False), news=text), send,
                            mc.logger("daily"), kept, tools=tools(list(sets)))
            kept.unlink(missing_ok=True)
            changed = apply(sets, change)
            before = state_dir / "before" / datetime.now().strftime("%Y-%m-%d-%H%M%S")
            for path, old in files.items():
                if old["subject"] in changed:
                    mc.write(before / path.name, old)
                    mc.write(path, changed[old["subject"]])
            for c in [*change["cards"], *change["not_his"]]:
                print(f"{c['subject']}: {c['name']}: {c.get('status', 'not his')}")
            count += len(change["cards"]) + len(change["not_his"])
        # what a stopped round read is read again: the state moves only here
        state = {"since": state["since"], "seen": seen, "ran": state["ran"] if more else began}
        mc.write(state_file, state)
        if not more:
            break
    return count


def main() -> int:
    os.umask(0o077)
    root = Path(get("VAULT_HOST_DIR") or "/vault")
    folder = root / (get("MEMORY_SUMMARY_DIR") or "Memory Summaries").strip("/ ") / "Cards"
    base = os.environ.get("MYBOT_STATE_DIR") or os.path.join(os.environ.get("HOME") or "~", ".local", "state", "suslik")
    state_dir = Path(os.path.expanduser(base)) / "memory-cards"
    if not any(folder.glob("*.json")):
        print("no cards yet (scripts/memory_cards.py makes the first ones)\nRESULT 0 cards")
        return 0
    if not (state_dir / "state.json").exists():      # the first run starts from the day the cards were made
        made = min(json.loads(f.read_text("utf-8")).get("made") or "9999" for f in folder.glob("*.json"))
        mc.write(state_dir / "state.json", {"since": min(made, date.today().isoformat()), "seen": {}, "ran": 0})
    vault = mc.Vault(root, skip=[*names("MEMORY_CARDS_SKIP"), folder.parent.relative_to(root).parts[0]],
                     machines=names("MEMORY_CARDS_MACHINES"), answers=folder / mc.ANSWERS)
    n = update(vault, folder, state_dir, get("OWNER_NAME"), mc.sender(ROOT, stop_at=1.0))
    print(f"RESULT {n} cards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
