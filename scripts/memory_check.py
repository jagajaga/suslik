#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Every new or changed card (scripts/memory_cards.py) is checked against the original messages, and put right.

A reader who is shown only what a card says, not why or on which messages, looks it up for itself. What it finds fault
with goes to a second reader, who has the card, the finding and the messages of both, decides who is right, and corrects
the card. Code checks every quote. A card that passed carries the day in "checked"; whoever changes a card saves it
without, so it is checked again.

    memory_check.py             check every card that is not checked yet
    memory_check.py --job FILE  one reader (each runs in a process of its own: a search is heavy work)

A stopped run loses nothing: verdicts are kept until their card is done, and what is left waits for the next run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import memory_cards as mc  # noqa: E402

AT_ONCE = 6                                    # cards one reader looks up
READERS = min(6, os.cpu_count() or 2)          # about 100 MB each
KINDS = ("cards", "not_his")
OURS = ("checked", "matters", "next")          # what is not a statement about his life
A_DATE = re.compile(r"\d{4}(-\d\d){0,2}")

CHECK = """You check statements about {owner}'s life against his original messages. Today is {today}. Somebody else wrote the statements; any of them, or a part of one, may be wrong.

For each statement, find out for yourself what is true, with the search and read tools, before you judge it. Do not assume it is right because it is detailed, and do not call it wrong because it is new to you.
- Check every part: what it is, whose it is, whether it still holds, each date, amount, name and place. "Status: holds now" means it began and nothing shows it ended; silence is not an end. "NOT HIS" says a thing that looks his is not.
- Search in every language and spelling his circle uses. Read around what you find: who is speaking, and about whose thing.
- What an AI assistant or bot wrote proves nothing by itself. His own short word to it ("yes", "accept it") is clear with what it answers, so read around it; what the assistant then reports as done for him on that word did happen, unless something later says otherwise. Answers.md holds what he answered when asked, and settles what it is about.
- "right": the messages show it, all parts. "detail": the main thing is right, but a part (a date, an amount, a name, a place) is wrong. "wrong": the main thing is wrong: it is not his, never happened, has ended or has not, is another thing, or its point is false. "cannot_tell": the messages do not settle it.
For "detail" and "wrong", say what is true, and quote the messages that prove it. For "right", quote the one or two that show it. Finish with save_verdicts, one for each number."""

FIX = """You correct cards about {owner}'s life. Today is {today}. Each card says how one thing stands, with the messages that show it. A checker who did not see how the cards were made has looked some of them up in the original messages and found fault with them.

For each card with a finding:
- Read the messages it and the finding quote, and what was said around them, and decide for yourself which is right. The checker can be mistaken too. Then "keep" the card as it is and say why.
- Otherwise correct it: change what is wrong, keep everything that is right, in the same plain style, one or two short sentences. Do not write about the checking or about what the card said before.
- "evidence" is the full new list: the quotes that show the card as it now reads. Leave out those that only supported the mistake.
- If the messages do not settle a part, leave that part out or say that it is not known, and set "sure" to match.
- When the thing turns out to be his, or not his, change "kind". When the name itself is wrong, change the name.
If another card here has the same mistake, correct that one as well. Leave out number plates, document and account numbers, passwords and street addresses.
Finish with save_corrections, with an entry for each card that has a finding."""

NUMBER = {"type": "integer"}
LOOK = [t for t in mc.TOOLS if t["name"] != "save_cards"]
A_CARD = next(t for t in mc.TOOLS if t["name"] == "save_cards")["input_schema"]["properties"]["cards"]["items"]["properties"]


def one_of(*words: str) -> dict:
    return {"type": "string", "enum": [*words]}


SAVE_VERDICTS = {
    "name": "save_verdicts", "description": "Save one verdict for each statement. Every quote is checked against the file.",
    "input_schema": mc.obj({"verdicts": {"type": "array", "items": mc.obj(dict(
        n=NUMBER, verdict=one_of("right", "detail", "wrong", "cannot_tell"),
        what_is_true={**mc.TEXT, "description": "unless it is right: what is wrong or missing, and what is true"},
        evidence=mc.EVIDENCE))}})}
SAVE_CORRECTIONS = {
    "name": "save_corrections", "description": "Save the corrected cards. Every quote is checked against the file.",
    "input_schema": mc.obj({"corrections": {"type": "array", "items": mc.obj(dict(
        n=NUMBER, decision=one_of("correct", "keep"), reason={**mc.TEXT, "description": "one sentence"},
        kind=one_of(*KINDS), **{**A_CARD, "since": {**mc.TEXT, "description": "YYYY-MM-DD, YYYY-MM or YYYY; empty if not known"},
                                "until": {**mc.TEXT, "description": "the same; empty while it holds"}}),
        optional=("kind", *A_CARD))}})}


def claim(kind: str, card: dict) -> str:
    """What the card says, without why or on which messages."""
    if kind == "not_his":
        return f"NOT HIS: {card['name']}. {card['why']}"
    also = f" (also called {', '.join(card['also_called'])})" if card.get("also_called") else ""
    return (f"{card['name']}{also}. Status: {'holds now' if card['status'] == 'now' else 'ended'}. "
            f"Since: {card.get('since') or 'not known'}. Until: {card.get('until') or '-'}. {card['is']}")


def key(subject: str, said: str) -> str:
    return hashlib.sha256(f"{subject}\n{said}".encode()).hexdigest()[:20]


def not_found(vault: mc.Vault, n: int, quotes) -> list[str]:
    return [f"{n}: not found in {e['file']} on {e['when']} by {e['who']}: {e['quote'][:100]}"
            for e in quotes or [] if not vault.has(e)]


def bad_verdicts(vault: mc.Vault, count: int, given: dict) -> list[str]:
    said = [v["n"] for v in given["verdicts"]]
    out = [f"no single verdict for {n}" for n in range(1, count + 1) if said.count(n) != 1]
    for v in given["verdicts"]:
        if v["verdict"] in ("detail", "wrong") and not v["evidence"]:
            out.append(f"{v['n']}: no quote")
        out += not_found(vault, v["n"], v["evidence"])
    return out


def bad_corrections(vault: mc.Vault, cards: list, due: set[int], given: dict) -> list[str]:
    said = [c["n"] for c in given["corrections"]]
    out = [f"no single entry for {n}" for n in sorted(due | set(said)) if said.count(n) != 1]
    names = [mc.squash(c["name"]) for n, (_, c) in enumerate(cards, 1) if n not in said]
    for c in given["corrections"]:
        n = c["n"]
        if not 1 <= n <= len(cards):
            out.append(f"{n}: no such card")
        elif c["decision"] == "correct":
            need = ("kind", "name", "why", "evidence", *(("status", "is", "sure") if c.get("kind") == "cards" else ()))
            out += [f"{n}: {field} is missing" for field in need if not c.get(field)]
            out += [f"{n}: not a date: {c[f]}" for f in ("since", "until") if c.get(f) and not A_DATE.fullmatch(c[f])]
            out += not_found(vault, n, c.get("evidence"))
            name = mc.squash(c.get("name") or "")
            if name in names:
                out.append(f"{n}: another card has that name")
            names.append(name)
    return out


def job(vault: mc.Vault, owner: str, send, path: Path) -> None:
    """One reader: a list of statements to check, or a subject whose faulty cards are to be corrected."""
    task, about = json.loads(path.read_text("utf-8")), {"owner": owner, "today": date.today().isoformat()}
    kept, log = path.with_suffix(".reading"), mc.logger(path.stem)
    if "claims" in task:
        said = "The statements:\n\n" + "\n\n".join(f"{n}. {c}" for n, c in enumerate(task["claims"], 1))
        given = mc.run(vault, CHECK.format(**about), said, send, log, kept, tools=[*LOOK, SAVE_VERDICTS],
                       check=partial(bad_verdicts, vault, len(task["claims"])))
    else:
        cards = [(kind, c) for kind in KINDS for c in task["cards"][kind]]
        found = {int(n): v for n, v in task["found"].items()}
        lines = []
        for n, (kind, c) in enumerate(cards, 1):
            shown = {f: v for f, v in c.items() if (f not in OURS if n in found else f in ("name", "is", "why"))}
            lines.append(f"{n}. [{kind}] {json.dumps(shown, ensure_ascii=False)}")
            if v := found.get(n):
                lines.append(f"   FINDING ({v['verdict']}): {v['what_is_true']}\n"
                             f"   its quotes: {json.dumps(v['evidence'], ensure_ascii=False)}")
        given = mc.run(vault, FIX.format(**about), f"The subject: {task['about']}\n\nIts cards:\n\n" + "\n".join(lines),
                       send, log, kept, tools=[*LOOK, SAVE_CORRECTIONS],
                       check=partial(bad_corrections, vault, cards, set(found)))
    mc.write(path.with_suffix(".done"), given)


def corrected(old: dict, given: dict, today: str) -> dict:
    """The subject with its corrected cards, each in the place it had, and all it holds marked as checked."""
    cards = [(kind, c) for kind in KINDS for c in old[kind]]
    new = {c["n"]: c for c in given.get("corrections") or [] if c["decision"] == "correct"}
    out = {kind: [] for kind in KINDS}
    for n, (kind, was) in enumerate(cards, 1):
        if fix := new.get(n):
            kind, fields = fix["kind"], A_CARD if fix["kind"] == "cards" else ("name", "why", "evidence")
            was = {**{f: fix.get(f, was.get(f, [] if f == "also_called" else "")) for f in fields},
                   **{f: was[f] for f in OURS if f in was and kind == "cards"}}
        out[kind].append({**was, "checked": today})
    return {**old, **out}


def bring(folder: Path, state_dir: Path, each) -> tuple[int, int, int]:
    """Check what is not checked yet, what matters most first. each(job file) runs one reader, and leaves no answer when
    it stops. -> (cards checked, cards corrected, cards left for the next run)."""
    work = state_dir / "checking"
    work.mkdir(parents=True, exist_ok=True)
    files = {f: json.loads(f.read_text("utf-8")) for f in sorted(folder.glob("*.json"))}
    due = {f: [(n, claim(kind, c), c.get("matters") or 0) for n, (kind, c) in
               enumerate(((k, c) for k in KINDS for c in d[k]), 1) if not c.get("checked")] for f, d in files.items()}
    verdict = {f: {n: work / f"{key(f.stem, said)}.verdict" for n, said, _ in rows} for f, rows in due.items()}
    todo = [(f, n, said, matters) for f, rows in due.items() for n, said, matters in rows if not verdict[f][n].exists()]
    groups = [todo[i:i + AT_ONCE] for i in range(0, len(todo), AT_ONCE)]
    groups.sort(key=lambda g: -max(row[3] for row in g))
    today, stamp = date.today().isoformat(), datetime.now().strftime("%Y-%m-%d-%H%M%S")
    done = fixed = 0

    def ask(name: str, task: dict) -> dict | None:
        path = work / f"{name}.job"
        mc.write(path, task)
        if not path.with_suffix(".done").exists():
            each(path)
        try:
            return json.loads(path.with_suffix(".done").read_text("utf-8"))
        except OSError:
            return None

    def look(group: list) -> set[Path]:
        given = ask("check-" + key("", "\n".join(said for _, _, said, _ in group)), {"claims": [g[2] for g in group]})
        for v in (given or {}).get("verdicts") or []:
            f, n, _, _ = group[v["n"] - 1]
            mc.write(verdict[f][n], v)
        return {f for f, _, _, _ in group}

    def finish(f: Path) -> tuple[Path, dict | None]:
        said = {n: json.loads(p.read_text("utf-8")) for n, p in verdict[f].items()}
        found = {n: v for n, v in said.items() if v["verdict"] != "right"}
        if not found:
            return f, {}
        d = files[f]
        return f, ask(f"fix-{f.stem}-{key(f.stem, json.dumps(found, sort_keys=True))}", {
            "about": f"{d.get('title') or f.stem}. {d.get('about') or ''}", "cards": {k: d[k] for k in KINDS}, "found": found})

    with ThreadPoolExecutor(READERS) as pool:
        waits = {f: sum(any(row[0] == f for row in g) for g in groups) for f, rows in due.items() if rows}
        looks = [pool.submit(look, g) for g in groups]
        ends = [pool.submit(finish, f) for f, n in waits.items() if not n]
        for one in as_completed(looks):
            for f in one.result():
                waits[f] -= 1
                if not waits[f] and all(p.exists() for p in verdict[f].values()):
                    ends.append(pool.submit(finish, f))
        for one in as_completed(ends):
            f, given = one.result()
            if given is None or json.loads(f.read_text("utf-8")) != files[f]:
                continue
            changes = [c for c in given.get("corrections") or [] if c["decision"] == "correct"]
            if changes:
                mc.write(state_dir / "before" / f"{stamp}-check" / f.name, files[f])
            mc.write(f, corrected(files[f], given, today))
            for c in changes:
                print(f"put right: {f.stem}: {c['name']}: {c['reason']}")
            for path in verdict[f].values():
                path.unlink()
            done, fixed, due[f] = done + len(due[f]), fixed + len(changes), []
    left = sum(map(len, due.values()))
    if not left:
        shutil.rmtree(work)
    return done, fixed, left


def main(argv=None) -> int:
    import memory_cards_daily as daily
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--job", type=Path, help="one reader")
    a = ap.parse_args(argv)
    os.umask(0o077)
    vault, folder, state_dir = daily.places()
    if a.job:
        job(vault, daily.get("OWNER_NAME"), mc.sender(daily.ROOT, stop_at=1.0), a.job)
        return 0
    print("checked {} cards, put {} right, {} wait for the next run".format(*bring(folder, state_dir, alone)))
    return 0


def alone(path: Path) -> None:
    subprocess.run([sys.executable, __file__, "--job", str(path)], check=False)


if __name__ == "__main__":
    sys.exit(main())
