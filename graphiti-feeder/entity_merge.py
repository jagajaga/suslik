# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/entity_merge.py — Safe, reversible entity-node merge (Move #6 follow-up).

Graphiti occasionally creates duplicate :Entity nodes with the SAME (name, group_id) for the
same person (e.g. 'Лена Флорист' x3 in a namespace).  consolidate.py flags these but never
merges.  This tool is the merge step — it requires explicit --write approval; by default it
only prints what *would* happen.

Reversibility guarantee
-----------------------
NOTHING is ever deleted.  Every superseded edge is cloned onto the keeper node with a new
relationship, and the original edge gets:
  - redirected_to = <keeper node uuid>
  - invalid_at    = coalesce(existing invalid_at, <now UTC>)   (superseded, not erased)
Every dup node gets:
  - merged_into = <keeper uuid>
  - merged_at   = <now UTC ISO>
The full provenance chain is preserved in the graph; only node identity is consolidated.

CLI
---
  python entity_merge.py [--group_id <ns>]          # dry-run (default)
  python entity_merge.py [--group_id <ns>] --write  # apply (requires sign-off)

Reads NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD from environment.
Defaults: bolt://memgraph:7687 / neo4j (the graph user's name) / <required — error if unset>

SAFETY: this file contains NO DELETE, NO DETACH, NO REMOVE Cypher keywords (see grep check
in tests).  Search for those words only in comments like this one.
"""
from __future__ import annotations

import argparse
import os
import uuid as _uuid_mod
from datetime import datetime, timezone
from typing import Any


# ── helpers ───────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _new_uuid() -> str:
    return str(_uuid_mod.uuid4())


# ── find_dup_entities ─────────────────────────────────────────────────────────

def find_dup_entities(driver, group_id: str | None = None) -> list[dict]:
    """Return groups of :Entity nodes sharing the same (name, group_id) with count > 1.

    Nodes already merged (merged_into IS NOT NULL) are excluded.

    Each returned dict:
      {
        "name":       str,
        "group_id":   str,
        "node_uuids": list[str],          # all dup node uuids in this group
        "edge_counts": {uuid: int, ...},  # total incident edges per node
      }
    """
    groups: list[dict] = []

    # Step 1: find (name, group_id) pairs with >1 unmerged Entity node.
    with driver.session() as s:
        gid_filter = "AND n.group_id = $gid" if group_id else ""
        params: dict[str, Any] = {}
        if group_id:
            params["gid"] = group_id

        rows = s.run(
            f"""
            MATCH (n:Entity)
            WHERE n.group_id IS NOT NULL
              AND n.name IS NOT NULL
              AND n.merged_into IS NULL
            {gid_filter}
            WITH n.name AS name, n.group_id AS gid, collect(n.uuid) AS uuids, count(n) AS cnt
            WHERE cnt > 1
            RETURN name, gid, uuids
            ORDER BY gid, name
            """,
            **params,
        ).data()

    if not rows:
        return []

    # Step 2: for each group, get edge counts per node (RELATES_TO + MENTIONS + GAZ_MENTIONS).
    for row in rows:
        name = row["name"]
        gid = row["gid"]
        node_uuids: list[str] = list(row["uuids"])

        edge_counts: dict[str, int] = {}
        for node_uuid in node_uuids:
            with driver.session() as s:
                result = s.run(
                    """
                    MATCH (n:Entity {uuid: $uuid})
                    OPTIONAL MATCH (n)-[r1:RELATES_TO]-()
                    OPTIONAL MATCH ()-[r2:RELATES_TO]->(n)
                    OPTIONAL MATCH (n)-[r3:MENTIONS]-()
                    OPTIONAL MATCH ()-[r4:MENTIONS]->(n)
                    OPTIONAL MATCH (n)-[r5:GAZ_MENTIONS]-()
                    OPTIONAL MATCH ()-[r6:GAZ_MENTIONS]->(n)
                    RETURN (count(r1) + count(r2) + count(r3) + count(r4) + count(r5) + count(r6)) AS total
                    """,
                    uuid=node_uuid,
                ).single()
                edge_counts[node_uuid] = result["total"] if result else 0

        groups.append({
            "name": name,
            "group_id": gid,
            "node_uuids": node_uuids,
            "edge_counts": edge_counts,
        })

    return groups


# ── _pick_keeper ──────────────────────────────────────────────────────────────

def _pick_keeper(group: dict, driver) -> str:
    """Return the uuid of the node chosen as the keeper.

    Selection rule (deterministic):
      1. Most total incident edges (highest edge_counts value).
      2. Tiebreak A: node has a non-null, non-empty summary.
      3. Tiebreak B: lexicographically lowest uuid (stable).
    """
    edge_counts: dict[str, int] = group["edge_counts"]
    node_uuids: list[str] = group["node_uuids"]

    # Fetch summaries in one pass for tiebreaking.
    summaries: dict[str, str | None] = {}
    for uid in node_uuids:
        with driver.session() as s:
            result = s.run(
                "MATCH (n:Entity {uuid: $uuid}) RETURN n.summary AS summary",
                uuid=uid,
            ).single()
            summaries[uid] = result["summary"] if result else None

    def sort_key(uid: str):
        count = edge_counts.get(uid, 0)
        has_summary = 1 if (summaries.get(uid) or "").strip() else 0
        return (count, has_summary, "")  # higher is better for count+summary

    # We want the maximum: most edges, then has summary, then lex-lowest uuid as tiebreak.
    # For lex-lowest as final tiebreak we negate lexicographic order via a trick:
    # sort descending on (count, has_summary) and ascending on uuid — use tuples.
    best = max(
        node_uuids,
        key=lambda uid: (
            edge_counts.get(uid, 0),
            1 if (summaries.get(uid) or "").strip() else 0,
            # Lexicographically lowest uuid wins the final tiebreak:
            # negate by inverting — we want "smallest" to win when others tie,
            # so we use negative sort via a negated comparison helper.
        ),
    )

    # Resolve final lex tiebreak: among nodes with the same (count, has_summary), pick lowest uuid.
    max_count = edge_counts.get(best, 0)
    max_has_summary = 1 if (summaries.get(best) or "").strip() else 0
    candidates = [
        uid for uid in node_uuids
        if edge_counts.get(uid, 0) == max_count
        and (1 if (summaries.get(uid) or "").strip() else 0) == max_has_summary
    ]
    return min(candidates)  # lexicographically lowest uuid among equals


# ── _redirect_edges_for_node ──────────────────────────────────────────────────

_EDGE_TYPES = ("RELATES_TO", "MENTIONS", "GAZ_MENTIONS")

# Properties that must NOT be copied to the new edge (they are auto-managed).
_SKIP_PROPS = frozenset({"redirected_to", "merged_into", "merged_at"})


def _redirect_edges_for_node(driver, dup_uuid: str, keeper_uuid: str, now_iso: str) -> int:
    """For every edge incident on dup_uuid, create an equivalent edge on keeper_uuid,
    then mark the original edge as redirected (superseded).  Returns edge count redirected.

    This function issues only SET and CREATE Cypher — never DELETE, DETACH, or REMOVE.
    """
    redirected = 0

    for rel_type in _EDGE_TYPES:
        # ── outgoing edges: dup -[r]-> target ────────────────────────────────
        with driver.session() as s:
            out_rows = s.run(
                f"""
                MATCH (dup:Entity {{uuid: $dup_uuid}})-[r:{rel_type}]->(target)
                WHERE r.redirected_to IS NULL
                RETURN properties(r) AS r, target.uuid AS target_uuid
                """,
                dup_uuid=dup_uuid,
            ).data()

        for row in out_rows:
            r = row["r"]
            target_uuid = row["target_uuid"]
            new_uuid = _new_uuid()

            # Collect all properties, injecting redirected_to on the original. The query returns
            # properties(r): Result.data() turns a relationship into a (start, type, end) tuple.
            props = {k: v for k, v in dict(r).items() if k not in _SKIP_PROPS}
            # Override uuid on the clone so it has its own identity.
            props["uuid"] = new_uuid

            with driver.session() as s:
                s.run(
                    f"""
                    MATCH (keeper:Entity {{uuid: $keeper_uuid}})
                    MATCH (target {{uuid: $target_uuid}})
                    CREATE (keeper)-[new_r:{rel_type}]->(target)
                    SET new_r = $props
                    WITH new_r
                    MATCH (dup:Entity {{uuid: $dup_uuid}})-[orig_r:{rel_type}]->(target2 {{uuid: $target_uuid}})
                    WHERE orig_r.redirected_to IS NULL
                    SET orig_r.redirected_to = $keeper_uuid,
                        orig_r.invalid_at    = coalesce(orig_r.invalid_at, $now_iso)
                    """,
                    keeper_uuid=keeper_uuid,
                    target_uuid=target_uuid,
                    dup_uuid=dup_uuid,
                    props=props,
                    now_iso=now_iso,
                )
            redirected += 1

        # ── incoming edges: source -[r]-> dup ────────────────────────────────
        with driver.session() as s:
            in_rows = s.run(
                f"""
                MATCH (source)-[r:{rel_type}]->(dup:Entity {{uuid: $dup_uuid}})
                WHERE r.redirected_to IS NULL
                RETURN properties(r) AS r, source.uuid AS source_uuid
                """,
                dup_uuid=dup_uuid,
            ).data()

        for row in in_rows:
            r = row["r"]
            source_uuid = row["source_uuid"]
            new_uuid = _new_uuid()

            props = {k: v for k, v in dict(r).items() if k not in _SKIP_PROPS}
            props["uuid"] = new_uuid

            with driver.session() as s:
                s.run(
                    f"""
                    MATCH (source {{uuid: $source_uuid}})
                    MATCH (keeper:Entity {{uuid: $keeper_uuid}})
                    CREATE (source)-[new_r:{rel_type}]->(keeper)
                    SET new_r = $props
                    WITH new_r
                    MATCH (source2 {{uuid: $source_uuid}})-[orig_r:{rel_type}]->(dup:Entity {{uuid: $dup_uuid}})
                    WHERE orig_r.redirected_to IS NULL
                    SET orig_r.redirected_to = $keeper_uuid,
                        orig_r.invalid_at    = coalesce(orig_r.invalid_at, $now_iso)
                    """,
                    source_uuid=source_uuid,
                    keeper_uuid=keeper_uuid,
                    dup_uuid=dup_uuid,
                    props=props,
                    now_iso=now_iso,
                )
            redirected += 1

    return redirected


# ── merge_group ───────────────────────────────────────────────────────────────

def merge_group(driver, group: dict, *, write: bool) -> dict:
    """Merge a dup group: redirect all edges from non-keeper nodes to the keeper.

    Args:
        driver: Bolt driver.
        group:  One item from find_dup_entities() output.
        write:  If False (default), compute the plan but make NO graph changes.

    Returns:
        {
          "keeper":          str,          # uuid of the chosen keeper node
          "merged":          list[str],    # uuids of dup nodes that were (or would be) merged
          "edges_redirected": int,         # edges redirected (0 in dry-run)
          "dry_run":         bool,
        }
    """
    keeper_uuid = _pick_keeper(group, driver)
    dup_uuids = [uid for uid in group["node_uuids"] if uid != keeper_uuid]

    edges_redirected = 0
    now_iso = _now_iso()

    if write:
        for dup_uuid in dup_uuids:
            edges_redirected += _redirect_edges_for_node(driver, dup_uuid, keeper_uuid, now_iso)

            # Mark the dup node as merged — SET only, never DELETE/DETACH/REMOVE.
            with driver.session() as s:
                s.run(
                    """
                    MATCH (n:Entity {uuid: $uuid})
                    SET n.merged_into = $keeper_uuid,
                        n.merged_at   = $now_iso
                    """,
                    uuid=dup_uuid,
                    keeper_uuid=keeper_uuid,
                    now_iso=now_iso,
                )

    return {
        "keeper": keeper_uuid,
        "merged": dup_uuids,
        "edges_redirected": edges_redirected,
        "dry_run": not write,
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

def _make_driver():
    from neo4j import GraphDatabase  # type: ignore[import]

    uri = os.environ.get("NEO4J_URI", "bolt://memgraph:7687")
    user = os.environ.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD")
    if not password:
        raise SystemExit(
            "error: NEO4J_PASSWORD env var is required (not set).\n"
            "Export it before running entity_merge.py."
        )
    return GraphDatabase.driver(uri, auth=(user, password))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Move #6 follow-up: safe, reversible entity-node merge.  "
            "Default is DRY-RUN (--dry).  Pass --write only after reviewing the report."
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry",
        action="store_true",
        default=True,
        help="Dry-run (default): list every dup group and the proposed keeper.  No writes.",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Apply merges: redirect edges + mark dup nodes (SET only — graph hygiene, never destructive).",
    )
    parser.add_argument(
        "--group_id",
        default=None,
        help="Restrict to a single namespace (group_id).  Default: all namespaces.",
    )
    args = parser.parse_args()

    do_write = args.write  # --write flag explicitly set

    driver = _make_driver()
    try:
        groups = find_dup_entities(driver, group_id=args.group_id)
    finally:
        # Keep driver alive through merges; close after.
        pass

    mode_label = "WRITE" if do_write else "DRY-RUN"
    print(f"\n=== entity_merge [{mode_label}] ===")

    if not groups:
        print("No duplicate Entity node groups found.  Nothing to do.")
        driver.close()
        return

    print(f"Found {len(groups)} duplicate group(s):\n")
    results = []
    try:
        for group in groups:
            result = merge_group(driver, group, write=do_write)
            results.append((group, result))

            keeper = result["keeper"]
            merged = result["merged"]
            edge_counts = group["edge_counts"]

            print(
                f"  name={group['name']!r}  ns={group['group_id']}\n"
                f"    nodes ({len(group['node_uuids'])}):"
            )
            for uid in group["node_uuids"]:
                marker = " ← KEEPER" if uid == keeper else " → merge"
                print(f"      {uid}  edges={edge_counts.get(uid, 0)}{marker}")
            if do_write:
                print(f"    edges_redirected: {result['edges_redirected']}")
            print()

    finally:
        driver.close()

    total_edges = sum(r["edges_redirected"] for _, r in results)
    if do_write:
        print(f"Done.  Merged {len(groups)} group(s), redirected {total_edges} edge(s) total.")
        print("Reversibility: every merged node has merged_into set; every original edge has")
        print("redirected_to + invalid_at set.  Nothing was deleted.")
    else:
        print("DRY-RUN complete — no writes made.")
        print("Re-run with --write to apply (requires user sign-off).")


if __name__ == "__main__":
    main()
