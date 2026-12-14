# SPDX-License-Identifier: AGPL-3.0-only
"""The person check (docs/CIRCLES.md §5.6, §7.6): does a text name someone other than the owner? It uses only the
owner's own data, never a word list: the people registry's folded names (the `registry/` snapshot that
scripts/registry-snapshot.py writes after link-people) and the names of the graph's person nodes, folded the way the
registry folds them (openclaw/skills/people-registry/people_names.py, as graph-tools/identity.py does).

desk-export runs it on every quote before signing a row; draft-check runs it on owner-written bodies."""
from __future__ import annotations

import json
import os
import re
import sys

_WORD = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*", re.UNICODE)
_HERE = os.path.dirname(os.path.abspath(__file__))


class NoSnapshot(Exception):
    """The registry snapshot cannot be read: stop rather than guess (§6.1)."""


def _names_module():
    try:
        import people_names
        return people_names
    except ModuleNotFoundError:
        pass
    for d in (os.environ.get("PEOPLE_REGISTRY_CODE", ""), "/people-registry",
              os.path.join(os.path.dirname(_HERE), "openclaw", "skills", "people-registry")):
        if d and os.path.isfile(os.path.join(d, "people_names.py")):
            if d not in sys.path:
                sys.path.insert(0, d)
            import people_names
            return people_names
    raise ModuleNotFoundError("people_names (set PEOPLE_REGISTRY_CODE)")


def fold_key(text: str) -> str:
    return _names_module().key(text)


def load_registry(circles_dir: str) -> dict:
    try:
        with open(os.path.join(circles_dir, "registry", "names.json"), encoding="utf-8") as f:
            snap = json.load(f)
        if snap.get("v") != 1 or not isinstance(snap.get("others"), list) or not isinstance(snap.get("owner"), list):
            raise ValueError("not a registry snapshot")
        return snap
    except (FileNotFoundError, ValueError, OSError) as e:
        raise NoSnapshot(str(e)) from e


def graph_person_names(driver) -> tuple[set, set]:
    """(others, owner): folded names of the graph's person nodes (a person_id, or a person: / name: canonical id) and
    of the owner's node, read through the shared Bolt user."""
    others, owner = set(), set()
    if driver is None:
        return others, owner
    q = ("MATCH (e:Entity) WHERE e.person_id IS NOT NULL OR e.canonical_id IS NOT NULL "
         "RETURN e.name AS name, e.canonical_id AS cid, e.person_id AS pid")
    with driver.session() as s:
        for r in s.run(q):
            k = fold_key(r["name"] or "")
            if not k:
                continue
            if r["cid"] == "owner":
                owner.add(k)
            elif r["pid"] or str(r["cid"] or "").startswith(("person:", "name:")):
                others.add(k)
    return others, owner


class PersonCheck:
    def __init__(self, registry: dict, graph_others: set = frozenset(), graph_owner: set = frozenset()):
        owner = set(registry.get("owner") or []) | set(graph_owner)
        self.names = (set(registry.get("others") or []) | set(graph_others)) - owner

    def names_someone(self, text: str) -> bool:
        words = _WORD.findall(text or "")
        for n in (1, 2, 3):
            for i in range(len(words) - n + 1):
                k = fold_key(" ".join(words[i:i + n]))
                if k and k in self.names:
                    return True
        return False

    def which(self, text: str) -> list[str]:
        """The folded names found (for draft-check's sealed detail only; never returned in clear)."""
        out = []
        words = _WORD.findall(text or "")
        for n in (1, 2, 3):
            for i in range(len(words) - n + 1):
                k = fold_key(" ".join(words[i:i + n]))
                if k and k in self.names and k not in out:
                    out.append(k)
        return out
