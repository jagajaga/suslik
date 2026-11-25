#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Auto-resolve Telegram contact aliases.

Tier 1 (this script, deterministic): the message store dirs are `<USER_ID>__<display_name>`. The
user_id is stable, so the SAME id appearing under multiple names IS the alias set. We canonicalize
to the most real-name-like variant and list the rest as aliases. (Tier 2 = LLM content/vocative
inference for single-nickname chats like «Комета»; run separately. Tier 3 = user teaches it.)

Read-only over the backup store; writes data/aliases.json. Safe to run anytime (no graph/feeder touch).
"""
import json
import os
import re

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
# Marks of a label that is not a person's name: a character no name is written with (a digit, or
# anything but letters, spaces, hyphens and apostrophes: # @ " | & emoji ...), and words from this
# installation's own chat titles (config/rules/chat_titles.json, label_words).
_LABEL_RE = re.compile("|".join([r"[^\w\s'’-]|\d"] + list(settings.rules("chat_titles").get("label_words", []))))
STORE = os.environ.get("TG_STORE") or os.path.join(settings.get("TELEGRAM_BACKUP_DIR"), "data/messages")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "aliases.json")


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[_\s]+", name) if t]


def is_cyrillic(s: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", s))


def score_name(name: str) -> int:
    """Higher = more 'real full name'-like. Prefer multi-token Cyrillic names over handles/codenames."""
    t = tokens(name)
    s = 0
    if len(t) >= 2:
        s += 2
    if is_cyrillic(name):
        s += 1
    if _LABEL_RE.search(name):
        s -= 3  # group-chat / codename / handle markers
    return s


def resolve(store: str) -> dict[str, dict]:
    """Returns {"scanned_ids": int, "aliases": {uid: {canonical, aliases}}} — fully JSON-safe."""
    by_id: dict[str, set[str]] = {}
    for d in sorted(os.listdir(store)):
        m = re.match(r"^(\d+)__(.+)$", d)
        if m:
            by_id.setdefault(m.group(1), set()).add(m.group(2))
    aliases: dict[str, dict] = {}
    for uid, names in by_id.items():
        if len(names) < 2:
            continue
        canonical = max(names, key=score_name)
        others = sorted(names - {canonical})
        aliases[uid] = {
            "canonical": canonical.replace("_", " "),
            "aliases": [o.replace("_", " ") for o in others],
        }
    return {"scanned_ids": len(by_id), "aliases": aliases}


def load_existing_kinds(path: str) -> dict[str, str]:
    """Preserve hand-curated 'kind' tags (private|group) across re-runs — they are human knowledge
    this script cannot rederive (the Paper Boats lesson: structure, not labels, decides what's private)."""
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
        return {uid: e["kind"] for uid, e in prev.items() if isinstance(e, dict) and "kind" in e}
    except (OSError, json.JSONDecodeError):
        return {}


def main() -> None:
    r = resolve(STORE)
    aliases = r["aliases"]
    kinds = load_existing_kinds(OUT)
    for uid, kind in kinds.items():
        if uid in aliases:
            aliases[uid]["kind"] = kind
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(aliases, f, ensure_ascii=False, indent=2)
    print(f"scanned {r['scanned_ids']} contact ids; {len(aliases)} have multiple names (auto-resolved):")
    for uid, a in sorted(aliases.items(), key=lambda kv: kv[1]["canonical"].lower()):
        print(f"  {a['canonical']}  ←  {', '.join(a['aliases'])}   [id {uid}]")
    print(f"\nwrote {OUT}")


if __name__ == "__main__":
    main()
