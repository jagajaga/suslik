# SPDX-License-Identifier: AGPL-3.0-only
"""Which vault folders the notes feeder feeds: the owner's own writing, and never a folder another source feeds.

The folders come from config/rules/notes_folders.json: default_folders and own_writing_folders together (the
owner's diary and his other notes). A folder is refused when it is, is inside, or holds the vault folder of
another source: that folder's notes are already that source's (a chat, a mail thread, a meeting, a calendar day),
and feeding them again as the owner's own writing would put every message into memory twice, as something he
wrote. Which folders those are is not written here: the caller passes {folder: source} as the sources describe
themselves (scripts/sources.py other-folders: the graph's health catalog and the descriptions' vault stores, plus
the assistant's own chat from config/rules/own_chat.json). Folder names are compared case-insensitively, so a
folder that differs only in case is refused too.

Standard library only: the feeder (in the graphiti image) and scripts/sources.py (on the host) both read it.
"""
from __future__ import annotations

import posixpath


def own_writing(rules: dict) -> list[str]:
    """default_folders, then own_writing_folders (default: default_folders), each once, in that order."""
    out: list[str] = []
    for key in ("default_folders", "own_writing_folders"):
        for f in rules.get(key) or []:
            if isinstance(f, str) and f.strip() and f.strip() not in out:
                out.append(f.strip())
    return out


def normal(folder: str) -> str | None:
    """A folder relative to the vault, as a/b with no leading or trailing slash; "" for the vault itself; None for
    one that is not inside the vault (absolute, or climbing out with ..)."""
    f = (folder or "").strip().replace("\\", "/")
    if f.startswith("/"):
        return None
    f = posixpath.normpath(f) if f else "."
    if f == ".":
        return ""
    if f == ".." or f.startswith("../") or "/../" in f:
        return None
    return f.strip("/")


def _parts(folder: str) -> tuple[str, ...]:
    return tuple(p.casefold() for p in folder.split("/") if p)


def refusal(folder: str, others: dict[str, str]) -> str | None:
    """Why `folder` must not be fed as the owner's own writing, or None. `others`: {vault folder: source} of every
    other source."""
    f = normal(folder)
    if f is None:
        return "it is not a folder inside the vault"
    mine = _parts(f)
    for other, source in sorted(others.items()):
        o = normal(other)
        if not o:
            continue
        theirs = _parts(o)
        if mine[:len(theirs)] == theirs:
            return f"{source} feeds it" if mine == theirs else f"it is inside {o}, which {source} feeds"
        if theirs[:len(mine)] == mine:
            return f"it holds {o}, which {source} feeds"
    return None


def select(folders: list[str], others: dict[str, str]) -> tuple[list[str], list[tuple[str, str]]]:
    """(folders to feed, [(folder, why)] refused), each folder once, in the order given."""
    fed: list[str] = []
    refused: list[tuple[str, str]] = []
    for folder in folders:
        why = refusal(folder, others)
        if why:
            refused.append((folder, why))
        elif normal(folder) not in fed:
            fed.append(normal(folder))
    return fed, refused
