# SPDX-License-Identifier: AGPL-3.0-only
"""One identity across namespaces: `canonical_id` on graph entities.

Graphiti resolves an entity only inside its own namespace (group_id), and every chat, mail correspondent and source
is a namespace. On a real graph the owner was thousands of entity nodes in thousands of namespaces and one city
hundreds of nodes, one per namespace, so nothing could read "the owner's history" or "everything about a place"
as one thing. This pass gives such nodes one `canonical_id`. It never merges nodes or edges and touches nothing else,
so it can be undone by removing the property.

    owner          the registry's owner: entities linked to him (person_id), entities named with one of his 2+-word
                   names, and a bare first name of his inside a one-to-one chat or mail thread whose partner does
                   not share it
    person:<id>    any other registry person the linker (link_people.py) has linked (person_id)
    name:<key>     anything else whose folded name (people_names.key: script-, case- and order-insensitive) occurs in
                   two or more namespaces, unless it is a registry person's full name or, alone, someone's given name
                   (two people can share a name without being one person: people are joined by the registry only)

No word lists (docs/NO_VOCABULARIES.md): who is a person comes from the people registry, how names compare from its
folding. No AI calls.

    python identity.py [--write]       print what would change (and change it with --write); RESULT line at the end
"""
from __future__ import annotations

import collections
import os
import sys
from dataclasses import dataclass

OWNER = "owner"
PAGE = 20000
BATCH = 1000


@dataclass
class People:
    """What the plan needs from the registry, as plain data (so it can be tested without one)."""
    owner_pid: str | None
    owner_keys: set            # folded 2+-word names of the owner
    owner_words: set           # folded single words of the owner's names (his first name in its forms)
    person_keys: set           # folded full names of every other person
    person_words: set          # folded given names of every other person (the first word of each name or alias)
    partner_words: dict        # namespace -> folded name words of the person whose own chat or mail it is


def plan(entities, people: People, key) -> list[tuple[str, str | None]]:
    """[(uuid, canonical_id or None)] for every entity whose canonical_id should change.
    entities: [{uuid, g, name, pid, cid}]. key: the registry's name folding."""
    keyed = [(e, key(e.get("name") or "")) for e in entities]
    spread = collections.defaultdict(set)
    for e, k in keyed:
        if k:
            spread[k].add(e.get("g"))
    out = []
    for e, k in keyed:
        want = None
        pid = e.get("pid")
        if pid and pid == people.owner_pid:
            want = OWNER
        elif pid:
            want = f"person:{pid}"
        elif k and k in people.owner_keys:
            want = OWNER
        elif k and " " not in k and k in people.owner_words and e.get("g") in people.partner_words \
                and k not in people.partner_words[e.get("g")]:
            want = OWNER
        elif k and len(spread[k]) >= 2 and k not in people.person_keys and not (
                " " not in k and (k in people.person_words or k in people.owner_words)):
            want = f"name:{k}"
        if want != e.get("cid"):
            out.append((e["uuid"], want))
    return out


def people_from_registry(pl) -> People:
    """People from a people_link.PeopleLink."""
    owner = pl.owner()
    with pl._lock:
        pl._fresh()
        ids = [r["id"] for r in pl.reg.db.execute("SELECT id FROM person WHERE status='active'")]
        persons = [p for p in (pl._person(i) for i in ids) if p is not None]
    owner_keys, owner_words, person_keys, person_words, partner = set(), set(), set(), set(), {}
    for p in persons:
        keys = {k for k in p.keys if k}
        words = {w for k in keys for w in k.split()}
        given = {pl.N.fold(t[0]) for t in (pl.N.tokens(n) for n in [p.name, *p.aliases]) if t}
        if owner is not None and p.id == owner.id:
            owner_keys |= {k for k in keys if " " in k}
            owner_words |= words
            continue
        person_keys |= keys
        person_words |= given
        for ns in p.namespaces:
            partner.setdefault(ns, set()).update(words)
    return People(owner.id if owner else None, owner_keys, owner_words, person_keys, person_words, partner)


def read_entities(driver) -> list[dict]:
    out, last = [], ""
    with driver.session() as s:
        while True:
            rows = s.run("MATCH (n:Entity) WHERE n.uuid > $last RETURN n.uuid AS uuid, n.group_id AS g, n.name AS name, "
                         "n.person_id AS pid, n.canonical_id AS cid ORDER BY n.uuid LIMIT $k", last=last, k=PAGE).data()
            if not rows:
                return out
            out += rows
            last = rows[-1]["uuid"]


def write(driver, changes) -> int:
    n = 0
    with driver.session() as s:
        for i in range(0, len(changes), BATCH):
            part = [{"u": u, "c": c} for u, c in changes[i:i + BATCH]]
            s.run("UNWIND $rows AS r MATCH (n:Entity {uuid: r.u}) SET n.canonical_id = r.c", rows=part).consume()
            n += len(part)
    return n


def summary(entities, changes) -> dict:
    final = {e["uuid"]: e.get("cid") for e in entities}
    final.update(dict(changes))
    by_kind = collections.Counter((c or "none").split(":")[0] for c in final.values())
    groups = collections.defaultdict(set)
    for e in entities:
        c = final[e["uuid"]]
        if c:
            groups[c].add(e.get("g"))
    return {"entities": len(entities), "changed": len(changes), "owner": by_kind.get(OWNER, 0),
            "owner_namespaces": len(groups.get(OWNER, ())), "person": by_kind.get("person", 0),
            "name": by_kind.get("name", 0), "name_ids": sum(1 for c in groups if c.startswith("name:")),
            "none": by_kind.get("none", 0)}


def run(driver, pl, do_write: bool) -> dict:
    people = people_from_registry(pl)
    entities = read_entities(driver)
    changes = plan(entities, people, pl.N.key)
    if do_write:
        write(driver, changes)
    return summary(entities, changes)


def main(argv=None) -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import engine as E
    import people_link as P
    args = argv if argv is not None else sys.argv[1:]
    pl = P.from_env()
    if pl is None:
        print("identity: no people registry; nothing to do")
        return 0
    s = run(E.from_env().driver, pl, "--write" in args)
    print("identity: " + ", ".join(f"{k} {v}" for k, v in s.items()))
    print(f"RESULT {s['changed']} entity")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
