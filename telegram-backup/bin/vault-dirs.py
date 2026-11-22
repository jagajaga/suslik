#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Which vault folder each exported chat renders into: one folder per chat, never shared.

A chat's export lives in data/messages/<id>__<slug>/ and its notes in vault/Telegram/<dir>/<dir>.md,
its media under Telegram/media/<dir>/ on the media remote. <dir> used to be <slug>, so two chats with
the same visible name ("Roman", "Northwind 2.0") shared one folder and the one rendered last overwrote
the other's note, while their media mixed in one folder.

The folder of every export is kept in config/vault-dirs.json ({"<id>__<slug>": "<dir>"}), written the
first time the export is seen and never changed afterwards, so an existing chat keeps its folder, its
note links and its media paths. A new export takes <slug> when no other chat holds that folder, else
<slug>_<id>. When several exports with the same slug are seen together (the first run), <slug> goes to
the chat whose note is already at vault/Telegram/<slug>/ (its links and media stay where they are),
else to the lowest id. Folder names are compared case- and normalization-insensitively, as macOS
devices will see them.

  vault-dirs.py <data home>    prints "<export dir name>\t<vault dir>" for each export with messages
"""
import json
import os
import re
import sys
import unicodedata

CHAT_ID = re.compile(r"^chat_id:\s*(-?\d+)\s*$", re.M)


def fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def split(base: str) -> tuple[str, str]:
    cid, slug = base.split("__", 1)
    return cid, slug


def note_owner(vault: str, slug: str) -> str | None:
    """chat_id of the note already at vault/Telegram/<slug>/ (<slug>.md, else its first year file)."""
    d = os.path.join(vault, "Telegram", slug)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return None
    year = re.compile(re.escape(slug) + r" \(\d{4}\)\.md")
    for name in [n for n in names if n == slug + ".md"] + [n for n in names if year.fullmatch(n)]:
        try:
            with open(os.path.join(d, name), encoding="utf-8", errors="replace") as f:
                m = CHAT_ID.search(f.read(4096))
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def assign(bases: list[str], registry: dict[str, str], owner_of) -> dict[str, str]:
    """registry + a folder for every base not in it yet."""
    reg = dict(registry)
    taken = {fold(d) for d in reg.values()}
    fresh: dict[str, list[str]] = {}   # folded slug -> new exports that would share that folder
    for b in bases:
        if b not in reg:
            fresh.setdefault(fold(split(b)[1]), []).append(b)
    for key in sorted(fresh):
        owners = {owner_of(s) for s in {split(b)[1] for b in fresh[key]}} - {None}

        def rank(b):
            cid = split(b)[0]
            return (cid not in owners, int(cid) if cid.lstrip("-").isdigit() else 0, b)

        for b in sorted(fresh[key], key=rank):
            cid, slug = split(b)
            d, n = slug, 1
            while fold(d) in taken:
                n += 1
                d = f"{slug}_{cid}" if n == 2 else f"{slug}_{cid}_{n - 1}"
            reg[b] = d
            taken.add(fold(d))
    return reg


def exports(root: str) -> list[str]:
    """data/messages/<id>__<slug> dirs that hold at least one export file (the others render nothing)."""
    top = os.path.join(root, "data", "messages")
    out = []
    for b in sorted(os.listdir(top)) if os.path.isdir(top) else []:
        p = os.path.join(top, b)
        if "__" in b and os.path.isdir(p) and any(n.endswith(".json") and not n.startswith(".") for n in os.listdir(p)):
            out.append(b)
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    root = argv[1]
    path = os.path.join(root, "config", "vault-dirs.json")
    try:
        with open(path, encoding="utf-8") as f:
            registry = json.load(f)
    except FileNotFoundError:
        registry = {}
    if not isinstance(registry, dict) or not all(isinstance(v, str) and v for v in registry.values()):
        print(f"vault-dirs: {path} is not a {{export: folder}} object", file=sys.stderr)
        return 1
    bases = exports(root)
    vault = os.path.join(root, "vault")
    reg = assign(bases, registry, lambda slug: note_owner(vault, slug))
    if reg != registry:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, path)
        for b in sorted(set(reg) - set(registry)):
            if reg[b] != split(b)[1]:
                print(f"vault-dirs: {b} shares its name with another chat -> Telegram/{reg[b]}/", file=sys.stderr)
    for b in bases:
        print(f"{b}\t{reg[b]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
