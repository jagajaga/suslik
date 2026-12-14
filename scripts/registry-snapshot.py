#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The people registry's snapshot for the front desk (docs/CIRCLES.md §6.1, §7.6): the folded names of every active
person, split into the owner's and everyone else's, and the merges, written to <circles>/registry/names.json for
desk-export's and draft-check's person check. Run as the last step of link-people.sh where circles is on. Stdlib only;
opens the registry read-only and never writes it.

    {v: 1, at, owner: [folded keys], others: [folded keys], merged: {person id: into}}

The keys are the registry's own `alias.norm` (people_names.key: order-, script-, case- and accent-insensitive), so
the readers fold a text's words the same way and compare, with no list of names of their own.

    scripts/registry-snapshot.py --db PATH --out DIR
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time


def snapshot(db_path: str, now_ms: int | None = None) -> dict:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        db.execute("PRAGMA query_only=ON")
        merged = {pid: into for pid, into in db.execute(
            "SELECT id, merged_into FROM person WHERE merged_into IS NOT NULL AND merged_into != ''")}

        def resolve(pid: str) -> str:
            seen = set()
            while pid in merged and pid not in seen:
                seen.add(pid)
                pid = merged[pid]
            return pid

        active = {pid: bool(own) for pid, own in db.execute("SELECT id, is_owner FROM person WHERE status='active'")}
        owner, others = set(), set()
        for pid, norm in db.execute("SELECT person_id, norm FROM alias"):
            pid = resolve(pid)
            if pid in active and norm:
                (owner if active[pid] else others).add(norm)
    finally:
        db.close()
    return {"v": 1, "at": now_ms or int(time.time() * 1000), "owner": sorted(owner), "others": sorted(others - owner),
            "merged": dict(sorted(merged.items()))}


def write(out_dir: str, snap: dict) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "names.json")
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if not os.path.exists(a.db):
        print("registry-snapshot: no registry; nothing written")
        return 0
    snap = snapshot(a.db)
    write(a.out, snap)
    print(f"registry-snapshot: {len(snap['others'])} names of others, {len(snap['owner'])} of the owner")
    return 0


if __name__ == "__main__":
    sys.exit(main())
