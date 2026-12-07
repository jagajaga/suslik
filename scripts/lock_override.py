#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Writes the pins of a compiled override file (<name>.override.in, hashed) into a compiled lock in place of the same
packages' pins there: `scripts/dev lock` runs it after pip-compile, so a re-lock keeps a pin that must win over what a
dependency asks for (the image installs with --no-deps). Usage: lock_override.py LOCK OVERRIDE."""
import re
import sys

BLOCK = re.compile(r"^([A-Za-z0-9_.-]+)==\S+(?: \\\n(?:    --hash=\S+(?: \\)?\n?)+)", re.M)


def blocks(text: str) -> dict[str, str]:
    return {m.group(1).lower().replace("_", "-"): m.group(0).rstrip("\n") for m in BLOCK.finditer(text)}


def apply(lock: str, override: str) -> str:
    wins = blocks(override)
    if not wins:
        raise SystemExit("lock_override: the override file pins nothing")
    out, seen = lock, set()
    for m in reversed(list(BLOCK.finditer(lock))):         # from the end: earlier offsets stay right
        name = m.group(1).lower().replace("_", "-")
        if name in wins:
            out = out[:m.start()] + wins[name] + "\n" + out[m.end():]
            seen.add(name)
    missing = set(wins) - seen
    if missing:
        raise SystemExit(f"lock_override: {', '.join(sorted(missing))} not in the lock: nothing to override")
    return out


if __name__ == "__main__":
    lock_path, override_path = sys.argv[1:3]
    with open(lock_path, encoding="utf-8") as f:
        lock = f.read()
    with open(override_path, encoding="utf-8") as f:
        override = f.read()
    with open(lock_path, "w", encoding="utf-8") as f:
        f.write(apply(lock, override))
