# SPDX-License-Identifier: AGPL-3.0-only
"""Write the people-registry identity onto the graph: `person_id` (+ `person_rule`) on Entity nodes.

Rules (people_link.LinkIndex.desired — the read path in engine.py applies the same ones live):
  own   entity in a person's OWN namespace (tg_<their uid> / gmail_<their email>) named by one of
        their 2+-token aliases (folded: any script, order, spelling) — the chat/email partner.
  name  entity in any other namespace whose folded name has 2+ tokens and is an alias of exactly ONE
        active registry person. A bare first name is never linked (any namespace); a name shared by
        several registry records (often unmerged duplicates) is skipped until the user merges them.

Idempotent: every run recomputes the desired link for every Entity and only writes differences,
including REMOVING person_id that is stale (alias removed, identifier split, merged-away id).
Graphiti keeps unknown node properties when it re-saves a node (they ride in `attributes`), but new
entities arrive unlinked — so run this after the feeders (link-people.timer).

  python link_people.py --dry-run            # read-only: counts + examples, writes nothing
  python link_people.py --unlinked-names     # read-only: names no one resolves (input of people_spelling.py)
  python link_people.py                      # apply (also re-keys the registry's names after a change of
                                             # people_names.key, remembering the spellings it had linked)
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict

import people_link as PL

BATCH = 500


def ns_class(g: str) -> str:
    g = g or ""
    for p in ("tgchat_", "tg_", "gmail_", "notes_"):
        if g.startswith(p):
            return p.rstrip("_")
    return g or "?"


def fetch_nodes(session):
    for r in session.run("MATCH (n:Entity) RETURN n.uuid AS uuid, n.name AS name, n.group_id AS g, "
                         "n.person_id AS pid, n.person_rule AS rule"):
        yield r.data()


def report(nodes: list[dict], changes: list[dict], index: PL.LinkIndex, names: dict[str, str],
           examples: int = 8, anchored: set[str] | None = None) -> str:
    """anchored: person ids with a tg/email identifier. A name-rule link to someone WITHOUT one (known
    only from contacts/calendar/voice) is the likeliest collision with a stranger of the same name."""
    anchored = anchored or set()
    desired = {}
    by_rule, by_class = Counter(), Counter()
    per_person = Counter()
    risky, single_partner, ambiguous = [], 0, []
    name_examples = defaultdict(list)
    for n in nodes:
        pid, rule = index.desired(n.get("name"), n.get("g"))
        if pid:
            desired[n["uuid"]] = pid
            by_rule[rule] += 1
            by_class[(ns_class(n.get("g")), rule)] += 1
            per_person[pid] += 1
            if rule == "name":
                name_examples[ns_class(n.get("g"))].append(n)
                if pid not in anchored:
                    risky.append(n)
        else:
            k = index.key(n.get("name") or "")
            if k in index.ambiguous_keys:
                ambiguous.append(n)
            own = index.ns_owner.get(n.get("g") or "")
            if own and k and len(k.split()) == 1 and k in index.keys_by_pid.get(own, ()):
                single_partner += 1
    adds = sum(1 for c in changes if c["pid"] and not c["old"])
    updates = sum(1 for c in changes if c["pid"] and c["old"])
    removes = sum(1 for c in changes if not c["pid"])
    changed = {c["uuid"] for c in changes}
    L = [f"entities scanned: {len(nodes)}",
         f"linked (desired): {len(desired)} nodes -> {len(per_person)} people  "
         f"[own={by_rule['own']}, name={by_rule['name']}]",
         f"changes: +{adds} set, ~{updates} update, -{removes} remove "
         f"(already correct: {sum(1 for n in nodes if n.get('pid') and n['uuid'] not in changed)})",
         "by namespace class (class, rule): " + ", ".join(f"{c}/{r}={v}" for (c, r), v in sorted(by_class.items())),
         f"skipped — 2+-token name shared by several registry people: {len(ambiguous)} nodes",
         f"NOT linked — partner in own namespace named by a single token (bare first name): {single_partner}",
         f"name-rule links to people with no tg/email identifier (contacts/calendar/voice only): {len(risky)}"]

    def ex(n):
        return f"{n.get('name')!r} [{n.get('g')}] -> {names.get(desired.get(n['uuid']), '?')} ({desired.get(n['uuid'])})"

    L.append("\ntop people by linked nodes:")
    for pid, c in per_person.most_common(examples):
        L.append(f"  {c:5d}  {names.get(pid, '?')} ({pid})")
    for cls in sorted(name_examples):
        L.append(f"\nname-rule examples in {cls}:")
        L.extend("  " + ex(n) for n in name_examples[cls][:examples])
    L.append("\nRISKY name-rule links (person known only from contacts/calendar/voice):")
    L.extend("  " + ex(n) for n in risky[:examples])
    L.append("\nskipped ambiguous names (fix by merging in the registry):")
    seen = Counter(index.key(n["name"]) for n in ambiguous)
    for k, c in seen.most_common(examples):
        L.append(f"  {k!r}: {c} nodes")
    if removes:
        L.append("\nremovals:")
        L.extend(f"  {c['name']!r} [{c['g']}] had {c['old']}" for c in changes if not c["pid"])
    return "\n".join(L)


def apply(session, changes: list[dict]) -> int:
    session.run("CREATE INDEX entity_person_id IF NOT EXISTS FOR (n:Entity) ON (n.person_id)").consume()
    sets = [{"uuid": c["uuid"], "pid": c["pid"], "rule": c["rule"]} for c in changes if c["pid"]]
    rems = [c["uuid"] for c in changes if not c["pid"]]
    done = 0
    for i in range(0, len(sets), BATCH):
        session.run("UNWIND $rows AS r MATCH (n:Entity {uuid: r.uuid}) "
                    "SET n.person_id = r.pid, n.person_rule = r.rule", rows=sets[i:i + BATCH]).consume()
        done += len(sets[i:i + BATCH])
    for i in range(0, len(rems), BATCH):
        session.run("UNWIND $ids AS id MATCH (n:Entity {uuid: id}) REMOVE n.person_id, n.person_rule",
                    ids=rems[i:i + BATCH]).consume()
        done += len(rems[i:i + BATCH])
    return done


def open_registry(PR, db_path: str, write: bool):
    """The registry for this run. write=False: an in-memory copy, so a dry run writes nothing (the
    copy still gets the stored names re-keyed and the links remembered, as a real run would)."""
    if write:
        return PR.Registry(db_path)
    src = PL.open_ro(db_path)
    mem = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    src.backup(mem)
    src.close()
    mem.row_factory = sqlite3.Row
    reg = PR.Registry.__new__(PR.Registry)
    reg.path, reg.db = db_path, mem
    mem.executescript(PR.SCHEMA)
    reg._renorm()
    return reg


def prepare(PR, N, db_path: str, nodes: list[dict], write: bool):
    """(registry, index) with the spellings already linked remembered (once per key scheme:
    Registry.remember_links_once), so a change of people_names.key keeps every link."""
    reg = open_registry(PR, db_path, write)
    kept = reg.remember_links_once((n["name"], n["pid"]) for n in nodes if n.get("pid") and n.get("name"))
    if kept:
        print(f"remembered {kept} linked spellings as registry aliases", file=sys.stderr)
    return reg, PL.LinkIndex.from_db(reg.db, N, reg.resolve)


def unlinked_names(nodes: list[dict], index: PL.LinkIndex) -> list[str]:
    """2-3 word entity names no registry person goes by: what people_spelling.py may learn."""
    out = {}
    for n in nodes:
        name = (n.get("name") or "").strip()
        k = index.key(name)
        if 2 <= len(k.split()) <= 3 and k not in index.ambiguous_keys and k not in index.name_owner \
                and index.desired(name, n.get("g")) == (None, None):
            out.setdefault(k, name)
    return sorted(out.values())


def run(driver, db_path: str, dry_run: bool, examples: int = 8, out=sys.stdout) -> list[dict]:
    from neo4j import READ_ACCESS, WRITE_ACCESS
    PR, N = PL._import_registry()
    with driver.session(default_access_mode=READ_ACCESS) as s:
        nodes = list(fetch_nodes(s))
    reg, index = prepare(PR, N, db_path, nodes, write=not dry_run)
    db = reg.db
    names = {r["id"]: r["display_name"] for r in db.execute("SELECT id, display_name FROM person")}
    anchored = {reg.resolve(r[0]) for r in db.execute("SELECT person_id FROM identifier WHERE kind IN ('tg','email')")}
    changes = PL.plan_links(nodes, index)
    print(report(nodes, changes, index, names, examples, anchored), file=out)
    if dry_run:
        print("\nDRY RUN — nothing written.", file=out)
    else:
        with driver.session(default_access_mode=WRITE_ACCESS) as s:
            n = apply(s, changes)
        print(f"\nwrote {n} node changes.", file=out)
    db.close()
    return changes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="read-only: report what would change")
    ap.add_argument("--db", default=PL.default_db_path())
    ap.add_argument("--examples", type=int, default=8)
    ap.add_argument("--unlinked-names", action="store_true",
                    help="read-only: print the 2-3 word entity names no one resolves, one per line")
    a = ap.parse_args(argv)
    if not os.path.exists(a.db):
        # A new installation: nobody has been imported yet, so there is nothing to link.
        print(f"no people registry at {a.db} yet; nothing to link.", file=sys.stderr if a.unlinked_names else sys.stdout)
        return 0
    from neo4j import GraphDatabase
    driver = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://memgraph:7687"),
                                  auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")))
    try:
        if a.unlinked_names:
            from neo4j import READ_ACCESS
            PR, N = PL._import_registry()
            with driver.session(default_access_mode=READ_ACCESS) as s:
                nodes = list(fetch_nodes(s))
            _, index = prepare(PR, N, a.db, nodes, write=False)
            print("\n".join(unlinked_names(nodes, index)))
        else:
            run(driver, a.db, a.dry_run, a.examples)
    finally:
        driver.close()


if __name__ == "__main__":
    sys.exit(main())
