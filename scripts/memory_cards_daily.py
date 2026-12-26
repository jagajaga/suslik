#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Daily: the cards about the owner's life (scripts/memory_cards.py), brought up to date with what is new.

What was written since the last run, in every chat, mail, note and meeting, goes to one reader together with all the
cards. It works out what changed, looks at older messages where it needs to, and saves only the cards that change or
are new; code checks every quote. Each card says how much it matters to him and the next day it is due. What changed is
then checked by another reader (scripts/memory_check.py). The cards as they were are kept beside the state, so nothing
is lost. A run that stops half-way changes nothing and is made again the next time.

Settings: OWNER_NAME, VAULT_HOST_DIR, MEMORY_SUMMARY_DIR; MEMORY_CARDS_SKIP (top folders that are no evidence) and
MEMORY_CARDS_MACHINES (senders that are programs), comma lists, on top of what scripts/memory_sources.py finds. Last line: `RESULT <n> cards`.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(ROOT / "config"))

import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
import memory_cards as mc  # noqa: E402
import memory_check  # noqa: E402
import memory_sources  # noqa: E402

NEWS_MAX = 700_000        # characters of new messages for one reader
ROUNDS = 3                # readers a run, when there is more
MESSAGE_MAX = 3_000       # characters of one message

DAILY = """These are all the cards about his life as they stand, by subject, and then every message that is new since they were last looked at. Work out what the new messages change:
- a thing ended, was sold, moved, paid, decided or put off; something new began; a date or an amount is now known; a guess is now certain, or was wrong;
- a plan whose day has come: did it happen? A plan whose day has passed is ended, with what became of it.
Most messages change nothing. Check in the older messages before you change what a card says, and before you make a new one: is it already here under another name? One card can matter to two subjects: change both.

Finish with save_cards: only the cards and "not_his" entries that change or are new, whole, each with its subject and under the name it has now. Its "evidence" is only the messages that show the change: those a card has already are not shown here, and stay with it. "matters" is on the scale of the cards here, and "next" goes with what is now known. The rest stays as it is. Nothing changed: save empty lists.

A thing that belongs to none of the subjects opens a new one, in "new_subjects": when something real has started in his life, not for a passing matter.

The subjects:
{subjects}

{cards}

New messages:
{news}"""


WEIGH = """These are all the cards about {owner}'s life, numbered. Today is {today}. Say how much each one matters to him now, from 5 to 1.

Weigh them against each other, by what the cards show of him and not by what usually matters to people: what he gives his time, money and worry to, who is close to him, what it would cost him if his assistant did not know it or had it wrong, and whether that could still be put right. Something that ended matters by what still follows from it.
5: he cannot afford to get it wrong. About one card in twenty.
4: it shapes his days, or a good deal hangs on it. About one in seven.
3: worth knowing. 2: now and then of use. 1: a trifle. About half of all cards are a 2 or a 1.

In "next", give the cards with a known day still to come on which something must be done, runs out or happens, each with the nearest such day.

Finish with save_weights: every number once.

{cards}"""

LEVELS = {level: f"matters_{level}" for level in (5, 4, 3, 2, 1)}
WHOLE = {"type": "integer"}
NEXT = {**mc.TEXT, "description": "the nearest day still to come on which something about it must be done, runs out or happens, "
                                  "YYYY-MM-DD; empty when none is known"}


def get(name: str, default: str = "") -> str:
    return os.environ.get(name) or settings.get(name, default) or default


def names(setting: str) -> list[str]:
    return [x.strip() for x in get(setting).split(",") if x.strip()]


def tools() -> list[dict]:
    """The reader's tools, with the subject on every card, room for new subjects, and without the questions."""
    out = json.loads(json.dumps(mc.TOOLS))
    schema = next(t for t in out if t["name"] == "save_cards")["input_schema"]
    del schema["properties"]["ask_him"]
    schema["required"].remove("ask_him")
    for kind in ("cards", "not_his"):
        item = schema["properties"][kind]["items"]
        item["properties"]["subject"] = {**mc.TEXT, "description": "the id of a subject there is, or of a new one"}
        item["required"].append("subject")
    item = schema["properties"]["cards"]["items"]
    item["properties"] |= {"matters": {**WHOLE, "enum": [*LEVELS], "description": "5: matters most to him"},
                           "next": NEXT}
    item["required"] += ["matters", "next"]
    schema["properties"]["new_subjects"] = {"type": "array", "items": mc.SUBJECT}
    schema["required"].append("new_subjects")
    return out


def not_a_day(text: str) -> bool:
    try:
        return date.fromisoformat(text).isoformat() != text
    except ValueError:
        return True


def bad_change(known, change: dict) -> list[str]:
    return no_subject(known, change) + [f"{c['name']}: next is not a day: {c['next']}"
                                        for c in change["cards"] if c.get("next") and not_a_day(c["next"])]


def weigh(vault: mc.Vault, folder: Path, state_dir: Path, owner: str, send) -> int:
    """How much each card matters, all of them against each other in one reading, when some card has no weight yet
    (made by scripts/memory_subjects.py); from then on the daily reader weighs what it changes."""
    files = {f: json.loads(f.read_text("utf-8")) for f in sorted(folder.glob("*.json"))}
    cards = [c for d in files.values() for c in d["cards"]]
    if all("matters" in c for c in cards):
        return 0
    numbers = {"type": "array", "items": WHOLE}
    save = {"name": "save_weights", "description": "Save the weight of every card.", "input_schema": mc.obj({
        **{word: numbers for word in LEVELS.values()},
        "next": {"type": "array", "items": mc.obj({"n": WHOLE, "day": NEXT})}})}

    def wrong(given: dict) -> list[str]:
        said = [n for word in LEVELS.values() for n in given[word]]
        out = [f"{n}: {said.count(n)} times" for n in range(1, len(cards) + 1) if said.count(n) != 1]
        return out[:60] + [f"no card {n}" for n in {*said, *(x["n"] for x in given["next"])} if not 1 <= n <= len(cards)] \
            + [f"{x['n']}: not a day: {x['day']}" for x in given["next"] if not_a_day(x["day"])]
    n, listed = 0, []
    for d in files.values():
        listed.append(f"## {d.get('title') or d['subject']}")
        for c in d["cards"]:
            n += 1
            listed.append(f"{n}. {c['name']} ({c['status']}, {c.get('since') or '?'} to {c.get('until') or 'now'}). {c['is']}")
    kept = state_dir / "weighing.json"
    kept.unlink(missing_ok=True)
    given = mc.run(vault, "You weigh the parts of one man's life for his assistant.",
                   WEIGH.format(owner=owner, today=date.today().isoformat(), cards="\n".join(listed)), send,
                   mc.logger("weigh"), kept, tools=[save], check=wrong)
    kept.unlink(missing_ok=True)
    level = {n: value for value, word in LEVELS.items() for n in given[word]}
    day = {x["n"]: x["day"] for x in given["next"]}
    for n, card in enumerate(cards, 1):
        card.update(matters=level[n], next=day.get(n, ""))
    for path, d in files.items():
        mc.write(path, d)
    return len(cards)


def no_subject(known, change: dict) -> list[str]:
    """What is wrong with the subjects a reader named."""
    new = change.get("new_subjects") or []
    ids = {*known, *(s["id"] for s in new)}
    return mc.bad_subjects(new, known) + [f"{c['name']}: there is no subject {c['subject']}"
                                          for kind in ("cards", "not_his") for c in change[kind] if c["subject"] not in ids]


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


def evidence(sets: dict) -> dict[str, list]:
    """The messages each card has, by its squashed name; a card in two subjects has those of both."""
    had: dict[str, list] = {}
    for card in (c for d in sets.values() for kind in ("cards", "not_his") for c in d[kind]):
        for quote in card.get("evidence") or []:
            mine = had.setdefault(mc.squash(card["name"]), [])
            if quote not in mine:
                mine.append(quote)
    return had


def with_old(had: dict[str, list], card: dict) -> list:
    old = had.get(mc.squash(card["name"]), [])
    return [*old, *(e for e in card.get("evidence") or [] if e not in old)]


def apply(sets: dict, change: dict) -> dict:
    """The subjects that change, each with its cards after it; a new one is there when a card is in it."""
    out, had = {}, evidence(sets)
    new = {s["id"]: {"subject": s["id"], "title": s["title"], "about": s["about"], "cards": [], "not_his": []}
           for s in change.get("new_subjects") or []}
    for subject, old in {**new, **sets}.items():
        mine = {kind: [{**{k: v for k, v in c.items() if k != "subject"}, "evidence": with_old(had, c)}
                       for c in change[kind] if c["subject"] == subject]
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
            shown = {s: {kind: [{k: v for k, v in c.items() if k not in ("evidence", "checked")} for c in d[kind]]
                         for kind in ("cards", "not_his")} for s, d in sets.items()}
            subjects = "\n".join(f"- {s}: {d.get('title') or s}. {d.get('about') or ''}" for s, d in sets.items())
            kept = state_dir / "reading.json"
            kept.unlink(missing_ok=True)
            change = mc.run(vault, mc.RULES.format(owner=owner, today=date.today().isoformat(),
                                                   about="his whole life"),
                            DAILY.format(cards=json.dumps(shown, ensure_ascii=False), subjects=subjects, news=text), send,
                            mc.logger("daily"), kept, tools=tools(), check=partial(bad_change, sets), known=evidence(sets))
            kept.unlink(missing_ok=True)
            changed = apply(sets, change)
            before = state_dir / "before" / datetime.now().strftime("%Y-%m-%d-%H%M%S")
            paths = {old["subject"]: path for path, old in files.items()}
            for subject, cards in changed.items():
                if subject in paths:
                    mc.write(before / paths[subject].name, sets[subject])
                mc.write(paths.get(subject) or folder / f"{subject}.json", cards)
            for c in [*change["cards"], *change["not_his"]]:
                print(f"{c['subject']}: {c['name']}: {c.get('status', 'not his')}")
            count += len(change["cards"]) + len(change["not_his"])
        # what a stopped round read is read again: the state moves only here
        state = {"since": state["since"], "seen": seen, "ran": state["ran"] if more else began}
        mc.write(state_file, state)
        if not more:
            break
    return count


def places() -> tuple[mc.Vault, Path, Path]:
    """The vault as a reader sees it, the folder of the cards in it, and where a run keeps its state."""
    root = Path(get("VAULT_HOST_DIR") or "/vault")
    folder = root / (get("MEMORY_SUMMARY_DIR") or "Memory Summaries").strip("/ ") / "Cards"
    base = os.environ.get("MYBOT_STATE_DIR") or os.path.join(os.environ.get("HOME") or "~", ".local", "state", "suslik")
    state_dir = Path(os.path.expanduser(base)) / "memory-cards"
    try:
        found = json.loads((state_dir / "sources.json").read_text("utf-8"))
    except OSError:
        found = {"folders": [], "programs": []}
    vault = mc.Vault(root, skip=[*names("MEMORY_CARDS_SKIP"), *found["folders"], folder.parent.relative_to(root).parts[0]],
                     machines=[*names("MEMORY_CARDS_MACHINES"), *found["programs"]], answers=folder / mc.ANSWERS, owner=get("OWNER_NAME"))
    return vault, folder, state_dir


def main() -> int:
    os.umask(0o077)
    vault, folder, state_dir = places()
    if not any(folder.glob("*.json")):
        print("no cards yet: they are made when no more messages are coming in (memory-cards.sh first)\nRESULT 0 cards")
        return 0
    if not (state_dir / "state.json").exists():      # the first run starts from the day the cards were made
        made = min(json.loads(f.read_text("utf-8")).get("made") or "9999" for f in folder.glob("*.json"))
        mc.write(state_dir / "state.json", {"since": min(made, date.today().isoformat()), "seen": {}, "ran": 0})
    send = mc.sender(ROOT, stop_at=1.0)
    memory_sources.sort(vault, state_dir, get("OWNER_NAME"), send)
    vault = places()[0]
    n = update(vault, folder, state_dir, get("OWNER_NAME"), send)
    if weighed := weigh(vault, folder, state_dir, get("OWNER_NAME"), send):
        print(f"weighed {weighed} cards")
    checked, right, left = memory_check.bring(folder, state_dir, memory_check.alone)
    print(f"checked {checked} cards, put {right} right, {left} wait for the next run")
    print(f"RESULT {n} cards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
