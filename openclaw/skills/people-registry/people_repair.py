# SPDX-License-Identifier: AGPL-3.0-only
"""One-off repair of the names the registry took in before the name guard (Registry.name_fits) existed.

For every active person but the owner, each name from a source other than the owner that is not clearly a name of
theirs (Registry.conflicts: people_names.name_conflict against every name they surely go by), and that the owner
never confirmed:

- the owner's own name is removed (Registry.remove_alias, so no source adds it again);
- a name the chat-name guesser gave with less than N.GUESS_MIN_CONFIDENCE (which the seed no longer takes) is
  removed the same way;
- a program's other guesses (a sure guess of the chat-name guesser, a learned spelling) stay, and the owner is
  asked about each once ("is this their name?", people_digest.py);
- with ask_titles, so is every other name (a chat title, a contact, the calendar) that is shaped like a name.

Names the owner gave or confirmed are never touched. Dry run unless apply=True.

  people.py repair-names                      what it would do
  people.py repair-names --apply [--titles]   do it
"""
import re

import people_names as N
import people_seed
from people_registry import GUESS_SOURCES, OWNER_SOURCES

# A name holds letters, spaces, hyphens, apostrophes and dots; anything else (a digit, "_", "|", "/", "#", an emoji)
# marks a label or a handle, which is never asked about.
_NOT_A_NAME = re.compile(r"[^\w\s'’.\-]|[\d_]")


def plan(reg, guessed: dict[str, tuple[set[str], set[str]]], ask_titles: bool = False) -> list[dict]:
    """[{person_id, text, source, action: remove|ask, why}] for every name to repair."""
    marks = ",".join("?" * len(OWNER_SOURCES))
    out = []
    for p in reg.db.execute("SELECT id, display_name FROM person WHERE status='active' AND is_owner=0").fetchall():
        pid = p["id"]
        sure, unsure = set(), set()
        for r in reg.db.execute("SELECT value FROM identifier WHERE person_id=? AND kind='tg'", (pid,)):
            s, u = guessed.get(r["value"], (set(), set()))
            sure |= s
            unsure |= u
        decided = {r["norm"]: r["state"] for r in reg.db.execute("SELECT norm, state FROM alias_question WHERE person_id=?", (pid,))}
        for a in reg.db.execute(f"SELECT text, norm, source FROM alias WHERE person_id=? AND source NOT IN ({marks})",
                                (pid, *OWNER_SOURCES)).fetchall():
            if a["text"] == p["display_name"] or decided.get(a["norm"]) == "same":
                continue

            def do(action, why):
                out.append({"person_id": pid, "text": a["text"], "source": a["source"], "action": action, "why": why})

            if reg.is_owner_name(pid, a["text"]):
                do("remove", "the owner's own name, guessed for someone else")
            elif not reg.conflicts(pid, a["text"]):
                continue
            elif a["norm"] in unsure:
                do("remove", "a name guessed with too little confidence")
            elif a["source"] in GUESS_SOURCES or a["norm"] in sure:
                do("ask", "a guessed name")
            elif ask_titles and not _NOT_A_NAME.search(a["text"]):
                do("ask", f"from {a['source']}")
    return out


def repair(reg, apply: bool = False, guessed=None, ask_titles: bool = False) -> dict:
    if guessed is None:
        guessed = people_seed.guesses(people_seed._load(people_seed.ROOT / "data" / "conv-names.json", {}),
                                      (people_seed._load(people_seed.ROOT / "data" / "aliases-tier2.json", {}) or {}).get("results", {}))
    todo = plan(reg, guessed, ask_titles)
    if apply:
        for t in todo:
            if t["action"] == "remove":
                reg.remove_alias(t["person_id"], t["text"], why="repair: " + t["why"])
            else:
                reg.ask_name(t["person_id"], t["text"], t["source"], t["why"])
    removed = [t for t in todo if t["action"] == "remove"]
    asked = [t for t in todo if t["action"] == "ask"]
    return {"applied": apply, "removed": len(removed), "removed_people": len({t["person_id"] for t in removed}),
            "owner_name": sum(t["why"].startswith("the owner") for t in removed),
            "asked": len(asked), "asked_people": len({t["person_id"] for t in asked})}
