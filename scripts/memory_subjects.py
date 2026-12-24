#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The subjects of the owner's life, worked out from his own memory, and the cards of each.

No list of subjects is written anywhere. One reader (scripts/memory_cards.py) is shown where the owner writes and how
much, a spread of what he wrote over the years, and every card there is. It names the subjects and gives each card its
place; code checks that no card is left out. Then, for each subject, a reader finds what is missing and brings the
cards up to date, and another tries to prove wrong what the first one changed.

    memory_subjects.py              work it all out, into --out (a stopped run goes on where it was)
    memory_subjects.py --install    put the finished subjects where the assistant and the apps read them

The cards as they were are kept in the state's before/. With no cards yet it makes the first ones.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import memory_cards as mc  # noqa: E402
import memory_cards_daily as daily  # noqa: E402

CHATS, RECENT_CHATS = 250, 100     # chats and folders listed: by all he wrote, and by the last year
SAID, RECENT_SAID = 1000, 800      # his own messages shown, spread over all the years, and over the last one
LONG = 40                          # a message shorter than this says too little to show
READERS = 10                       # subjects read at the same time, each in a process of its own: a search is heavy work

FIND = """Work out the subjects of {owner}'s life: the parts it really divides into, under which he will look things up. Today is {today}.

- They come from his memory, not from a usual list. A subject is there because he lives it: he keeps writing about it, spends time or money on it, or people and decisions hang on it.
- Call each what it is to him. Something big enough to stand alone, such as one company, one place or one sport, is a subject of its own, under its own name.
- He must be able to tell at once where a thing is. Two subjects that would share most of their things are one. One that would hold far more than the others is several. One with next to nothing belongs to its neighbour.
- Together they cover his life, also what has no card yet: the cards so far were made for a few subjects only, so a part of his life can be missing from them altogether. Look for such parts on purpose, and search before you leave one out.
- What is long over is no subject of its own, unless it still matters to him.

Finish with save_subjects: the subjects, those that are close to each other side by side, and for each numbered card below the one subject it belongs to.

WHERE HE WRITES (chat or folder: messages, of them his, his in the last year, from when to when)
{chats}

WHAT HE WROTE, spread over the years
{said}

THE CARDS SO FAR
{cards}"""

FILL = """These are the cards on this subject so far. Most were found while looking for something else, so things are missing and some may no longer be right.

Find every real thing of this subject that has no card, and check that each card here still holds today. What belongs to one of his other subjects stays out:
{others}

Then use save_cards for only the cards and "not_his" entries that change or are new, whole, each under the name it has now; the rest stays as it is. "drop" is for a card that is the same thing as another one here. "ask_him" is the full list of questions that are still open.

{cards}"""

DOUBT = """Another reader has just made or changed these cards. Assume each has a mistake and try to prove it wrong from the original messages, with your own searches rather than its quotes:
- Is it really this thing? Take every name in also_called and check what people use it for across all chats, and look for names the reader missed.
- Is it really his, and not the other person's in that chat?
- Is the status right today? For "now", look for its end: sold, given, closed, moved, the money for it. For "ended", look for signs of it afterwards.
- Is it the same thing as another card of this subject? Is a thing missing?
- Is an "ask_him" question already answered somewhere?
Then use save_cards for only what you correct or add, whole, each under the name it has now; a card that is not his is saved in "not_his" under the same name. What stands needs nothing. "ask_him" is the full list of questions that are still open.

Made or changed:
{changed}

The other cards of this subject:
{rest}"""


def life(vault: mc.Vault, owner: str) -> tuple[str, str]:
    """(where the owner writes, a spread of what he wrote)."""
    year = (date.today() - timedelta(days=365)).isoformat()
    chats: dict[str, list] = {}
    said, me = set(), mc.squash(owner)
    for path in vault.root.rglob("*.md"):
        rel = str(path.relative_to(vault.root))
        if rel.split("/")[0] in vault.skip:
            continue
        chat = chats.setdefault(str(Path(rel).parent), [0, 0, 0, "9999", ""])
        for when, who, text in vault.messages(rel):
            mine = who == "(note)" or mc.squash(who) == me
            chat[0] += 1
            chat[1] += mine
            chat[2] += mine and when >= year
            if when:
                chat[3], chat[4] = min(chat[3], when[:7]), max(chat[4], when[:7])
            if mine and when and len(text) >= LONG:
                said.add((when, str(Path(rel).parent), " ".join(text[:260].split())[:220]))
    top = {*sorted(chats, key=lambda c: -chats[c][1])[:CHATS], *sorted(chats, key=lambda c: -chats[c][2])[:RECENT_CHATS]}
    rows = [f"{c}: {n}, {mine}, {last}, {a} to {b}" for c, (n, mine, last, a, b) in
            sorted(chats.items(), key=lambda x: -x[1][1]) if c in top]
    rows.append(f"and {len(chats) - len(top)} more")
    told = sorted(said)
    recent = [m for m in told if m[0] >= year]
    shown = sorted({*spread(told, SAID), *spread(recent, RECENT_SAID)})
    return "\n".join(rows), "\n".join(f"[{w[:10]}] {c}: {t}" for w, c, t in shown)


def spread(rows: list, n: int) -> list:
    return rows if len(rows) <= n else [rows[i * len(rows) // n] for i in range(n)]


def find_tools() -> list[dict]:
    look = [t for t in mc.TOOLS if t["name"] != "save_cards"]
    return look + [{"name": "save_subjects", "description": "Save the subjects and the place of every card.",
                    "input_schema": mc.obj({
                        "subjects": {"type": "array", "items": mc.SUBJECT},
                        "places": {"type": "array", "items": mc.obj({"card": {"type": "integer"}, "subject": mc.TEXT})}})}]


def misplaced(count: int, found: dict) -> list[str]:
    """What is wrong with the subjects and places: every card has exactly one."""
    ids = {s["id"] for s in found["subjects"]}
    seen = [p["card"] for p in found["places"]]
    return (mc.bad_subjects(found["subjects"])
            + [f"card {p['card']}: there is no subject {p['subject']}" for p in found["places"] if p["subject"] not in ids]
            + [f"card {n}: {'no place' if n not in seen else 'more than one place'}"
               for n in range(1, count + 1) if seen.count(n) != 1]
            + [f"there is no card {n}" for n in sorted(set(seen)) if not 1 <= n <= count])


def find(vault: mc.Vault, owner: str, cards: list[tuple[str, dict]], send, out: Path) -> list[dict]:
    """The subjects, each with the cards that belong to it."""
    chats, said = life(vault, owner)
    listed = "\n".join(f"{n}. {'' if kind == 'cards' else 'NOT HIS: '}{c['name']}. {c.get('is') or c.get('why') or ''}"
                       for n, (kind, c) in enumerate(cards, 1))
    task = FIND.format(owner=owner, today=date.today().isoformat(), chats=chats, said=said, cards=listed or "none")
    found = mc.run(vault, "", task, send, mc.logger("subjects"), out / "subjects.reading.json", tools=find_tools(),
                   check=partial(misplaced, len(cards)))
    place = {p["card"]: p["subject"] for p in found["places"]}
    return [{"subject": s["id"], "title": s["title"], "about": s["about"], "ask_him": [], **{
        kind: [c for n, (k, c) in enumerate(cards, 1) if k == kind and place[n] == s["id"]] for kind in ("cards", "not_his")}}
            for s in found["subjects"]]


def fill_tools() -> list[dict]:
    out = json.loads(json.dumps(mc.TOOLS))
    schema = next(t for t in out if t["name"] == "save_cards")["input_schema"]
    schema["properties"]["drop"] = {"type": "array", "items": mc.obj({"name": mc.TEXT, "same_as": mc.TEXT})}
    schema["required"].append("drop")
    return out


def lost(old: dict, change: dict) -> list[str]:
    """What is wrong with the cards a reader drops: each must live on in another one."""
    left = {mc.squash(c["name"]) for kind in ("cards", "not_his") for c in mc.merged(old, change)[kind]}
    return [f"{d['name']}: dropped as {d['same_as']}, and there is no such card" for d in change["drop"]
            if mc.squash(d["same_as"]) not in left]


def fill(vault: mc.Vault, owner: str, subject: dict, others: str, send, out: Path) -> dict:
    """One subject brought up to date: what is missing is found, and what changed is doubted."""
    name = subject["subject"]
    system = mc.RULES.format(owner=owner, today=date.today().isoformat(), about=f"{subject['title']}: {subject['about']}")

    def step(stage: str, old: dict, task: str) -> dict:
        kept = out / f"{name}.{stage}.saved.json"
        if not kept.exists():
            mc.write(kept, mc.run(vault, system, task, send, mc.logger(f"{name} {stage}"), out / f"{name}.{stage}.reading.json",
                                  tools=fill_tools(), check=partial(lost, old)))
        return json.loads(kept.read_text("utf-8"))

    def text(cards: dict) -> str:
        return json.dumps(cards, ensure_ascii=False)

    change = step("fill", subject, FILL.format(others=others, cards=text({k: subject[k] for k in ("cards", "not_his")})))
    new = mc.merged(subject, change)
    changed = {k: change[k] for k in ("cards", "not_his")}
    if any(changed.values()):
        names = {c["name"] for kind in changed.values() for c in kind}
        rest = {k: [f"{c['name']}. {c.get('is') or c.get('why') or ''}" for c in new[k] if c["name"] not in names] for k in changed}
        new = mc.merged(new, step("doubt", new, DOUBT.format(changed=text({**changed, "ask_him": change["ask_him"]}), rest=text(rest))))
    return {**new, "made": date.today().isoformat()}


def work_out(vault: mc.Vault, folder: Path, out: Path, owner: str, send, each) -> list[dict]:
    """Every subject with its cards. each(id) brings one up to date (`one`), and may leave it undone when it stops."""
    first = out / "subjects.json"
    if not first.exists():
        sets = [json.loads(f.read_text("utf-8")) for f in sorted(folder.glob("*.json"))]
        cards = sorted(((k, c) for d in sets for k in ("cards", "not_his") for c in d.get(k) or []), key=lambda x: x[1]["name"])
        mc.write(first, find(vault, owner, cards, send, out))
    done = {s["subject"]: out / "done" / f"{s['subject']}.json" for s in json.loads(first.read_text("utf-8"))}
    with ThreadPoolExecutor(READERS) as pool:
        list(pool.map(each, [name for name, path in done.items() if not path.exists()]))
    if left := [name for name, path in done.items() if not path.exists()]:
        raise RuntimeError(f"not finished, run it again: {', '.join(left)}")
    return [json.loads(path.read_text("utf-8")) for path in done.values()]


def one(vault: mc.Vault, out: Path, owner: str, send, name: str) -> None:
    subjects = json.loads((out / "subjects.json").read_text("utf-8"))
    others = "\n".join(f"- {s['title']}: {s['about']}" for s in subjects if s["subject"] != name)
    subject = next(s for s in subjects if s["subject"] == name)
    mc.write(out / "done" / f"{name}.json", fill(vault, owner, subject, others, send, out))


def install(folder: Path, out: Path, state_dir: Path) -> int:
    """The finished subjects in place of the ones there are; those are kept."""
    subjects = json.loads((out / "subjects.json").read_text("utf-8"))
    done = [json.loads((out / "done" / f"{s['subject']}.json").read_text("utf-8")) for s in subjects]
    before = state_dir / "before" / datetime.now().strftime("%Y-%m-%d-%H%M%S")
    old = list(folder.glob("*.json"))
    for path in old:
        mc.write(before / path.name, json.loads(path.read_text("utf-8")))
    for n, d in enumerate(done, 1):
        mc.write(folder / f"{d['subject']}.json", {**d, "order": n})         # the reader put what is close together
    for path in old:
        if path.stem not in {d["subject"] for d in done}:
            path.unlink()
    out.rename(out.with_name(f"{out.name}-{before.name}"))        # the next run starts from the life as it is then
    return len(done)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", help="where the work is kept (default: beside the daily job's state)")
    ap.add_argument("--install", action="store_true", help="put the finished subjects in place")
    ap.add_argument("--only", help="bring this one subject up to date (each runs so, in its own process)")
    ap.add_argument("--stop-at", type=float, default=0.9, help="stop when this share of the week's subscription is used")
    a = ap.parse_args(argv)
    os.umask(0o077)
    vault, folder, state_dir = daily.places()
    out = Path(a.out) if a.out else state_dir / "subjects"
    if a.install:
        print(f"{install(folder, out, state_dir)} subjects in place")
        return 0
    owner, send = daily.get("OWNER_NAME"), mc.sender(daily.ROOT, a.stop_at)
    if a.only:
        one(vault, out, owner, send, a.only)
        return 0

    def each(name: str) -> None:
        subprocess.run([sys.executable, __file__, "--only", name, "--out", str(out), "--stop-at", str(a.stop_at)], check=False)
    for d in work_out(vault, folder, out, owner, send, each):
        print(f"{d['title']}: {len(d['cards'])} cards, {len(d['not_his'])} not his. {d['about']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
