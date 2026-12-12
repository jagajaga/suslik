#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Build the Person ROSTER for grounded extraction (rebuild Stage 1).

Identity must live on the stable Telegram user_id, not the name string. For a 1:1 chat the partner
IS the chat: vault frontmatter chat_id == backup-store dir prefix == the partner's user_id (verified).
So we emit one canonical Person per user_id, with its own namespace (group_id). Two different "Илья"s
get different ids and disjoint namespaces -> the extractor/resolver can never fuse them.

Read-only over the backup store. Output: the people roster (config/instance_settings.py roster_file) keyed by
chat_id(str):
  { "100000776": {"canonical": "Илья Бобриков", "aliases": [...], "group_id": "tg:100000776"} , ... }
"""
import json
import os
import re

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "openclaw", "skills", "people-registry"))
import people_names as N  # noqa: E402
STORE = os.environ.get("TG_STORE") or os.path.join(settings.get("TELEGRAM_BACKUP_DIR"), "data/messages")
OUT = settings.roster_file(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# Marks of a label that is not a person's name: a character no name is written with (a digit, or
# anything but letters, spaces, hyphens and apostrophes: # @ " | & emoji ...), and words from this
# installation's own chat titles (config/rules/chat_titles.json, label_words).
_LABEL_RE = re.compile("|".join([r"[^\w\s'’-]|\d"] + list(settings.rules("chat_titles").get("label_words", []))))


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[_\s]+", name) if t]


def is_cyr(s: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", s))


def score(name: str) -> int:
    """Higher = more real-full-name-like. Prefer multi-token Cyrillic names over handles/labels."""
    t, s = tokens(name), 0
    if len(t) >= 2:
        s += 2
    if is_cyr(name):
        s += 1
    if _LABEL_RE.search(name):
        s -= 3
    return s


def owner_words() -> set[str]:
    """The folded words of the owner's names (OWNER_NAME, OWNER_ALIASES)."""
    names = [settings.get("OWNER_NAME") or ""] + list(settings.get_list("OWNER_ALIASES"))
    return {N.fold(t) for n in names for t in N.tokens(n)} - {""}


def usable_guess(r: dict, owner: set[str]) -> bool:
    """A name guessed from a conversation is used only when the guesser was sure (N.GUESS_MIN_CONFIDENCE) and it is
    not the owner's own name: in the owner's chats the guesser hears the owner addressed, or a third person named
    ("your friend Evan"), and takes it for the other person's name."""
    words = [N.fold(t) for t in N.tokens(r.get("real_name") or "")]
    return bool(words) and (r.get("confidence") or 0) >= N.GUESS_MIN_CONFIDENCE \
        and not all(any(N.same_word(w, o) for o in owner) for w in words)


def fold_detected(roster: dict) -> None:
    """Merge LLM-detected names/nicknames (data/aliases-tier2.json) + hand-curated data/aliases.json into
    the roster — real names + diminutives become aliases; high-confidence codenames get promoted to
    canonical. Without this, infer-aliases' findings never reach the roster the feeder + panel read."""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def add(pid, names):
        pid = str(pid)
        if pid not in roster:
            return
        al = roster[pid].setdefault("aliases", [])
        seen = {a.lower() for a in al}
        for nm in names:
            nm = (nm or "").strip()
            if nm and nm.lower() not in seen:
                al.append(nm)
                seen.add(nm.lower())

    try:
        t2 = json.load(open(os.path.join(base, "data", "aliases-tier2.json"), encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        t2 = {}
    res, auto = t2.get("results", {}), t2.get("auto_apply", {})
    owner = owner_words()
    for label, r in res.items():
        if not isinstance(r, dict) or r.get("error") or r.get("is_group"):
            continue
        pid = r.get("partner_id")
        if not pid:
            continue
        add(pid, ([r["real_name"]] + (r.get("diminutives") or []) if usable_guess(r, owner) else []) + [label])
        if label in auto and usable_guess(r, owner) and str(pid) in roster:
            roster[str(pid)]["canonical"] = r["real_name"]   # high-confidence codename -> real name
    try:
        a1 = json.load(open(os.path.join(base, "data", "aliases.json"), encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        a1 = {}
    for pid, e in a1.items():
        if isinstance(e, dict):
            add(pid, ([e.get("canonical")] if e.get("canonical") else []) + (e.get("aliases") or []))
    for e in roster.values():                                # drop alias duplicating the canonical
        c = (e.get("canonical") or "").lower()
        e["aliases"] = [a for a in e.get("aliases", []) if a.lower() != c]


def main() -> None:
    by_id: dict[str, set[str]] = {}
    for d in sorted(os.listdir(STORE)):
        m = re.match(r"^(-?\d+)__(.+)$", d)
        if m:
            by_id.setdefault(m.group(1), set()).add(m.group(2).replace("_", " ").strip())
    roster: dict[str, dict] = {}
    for uid, names in by_id.items():
        canonical = max(names, key=score)
        # negative id = group chat (no single partner) -> its own namespace; positive = 1:1 partner id.
        # group_id allows only [A-Za-z0-9_-] (Graphiti rejects ':'), so underscore-separate.
        group_id = f"tgchat_{uid.lstrip('-')}" if uid.startswith("-") else f"tg_{uid}"
        roster[uid] = {"canonical": canonical, "aliases": sorted(names),
                       "is_group": uid.startswith("-"), "group_id": group_id}
    fold_detected(roster)           # fold in the LLM-detected real names + nicknames (else they're lost)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(roster, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    print(f"roster: {len(roster)} contacts -> {OUT}")
    for uid in os.environ.get("ROSTER_SPOT_CHECK", "").split(","):     # ids to print as a spot check
        if uid in roster:
            print(f"  {uid} -> {roster[uid]['canonical']}  (ns {roster[uid]['group_id']})")


if __name__ == "__main__":
    main()
