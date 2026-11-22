# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/consolidate.py — LLM-free fact dedup for Move #6.

Greedy cosine clustering of near-identical RELATES_TO facts within each
namespace (group_id), then marks superseded facts with consolidated_at /
consolidated_into / invalid_at.  NEVER DELETES anything.  Entity-node
duplicates are REPORTED ONLY — never merged.

CLI:
  python consolidate.py --report          # dry-run: print clusters + entity dups
  python consolidate.py --write           # apply SET (no DELETE)
  python consolidate.py --write --group_id tg_100000305  # single namespace

Reads NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD from env.
Default URI: bolt://memgraph:7687; the password is required.
"""
from __future__ import annotations

import argparse
import math
import os
from datetime import datetime, timezone


# ── pure cosine helper (no deps) ─────────────────────────────────────────────

def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two equal-length float vectors. Returns 0 on zero-norm."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# ── cluster_facts — pure, no I/O ──────────────────────────────────────────────

# voyage-4-nano's cosines run higher than OpenAI's: 0.90 makes the calls 0.85 made with OpenAI's
# vectors (best F1 on 12.5 M pairs of the owner's facts, embedded by both, 2026-11-24).
DEFAULT_THRESHOLD = 0.90


def cluster_facts(rows: list[dict], threshold: float = DEFAULT_THRESHOLD) -> list[list[dict]]:
    """Greedy cosine clustering of fact rows by their fact_embedding vectors.

    Each row must have an "embedding" key (list[float]).  Rows without an
    embedding (None / missing) are treated as singletons (their own cluster).

    Algorithm: for each row (in input order) look for the first existing cluster
    whose representative (first member) has cosine(repr.emb, row.emb) >= threshold.
    If found, append to that cluster; otherwise start a new singleton cluster.

    Returns list of clusters (each cluster is a list of row dicts).  Clusters
    are returned in discovery order; single-member clusters from un-embedded rows
    are included.
    """
    clusters: list[list[dict]] = []
    repr_embs: list[list[float] | None] = []  # representative embedding per cluster

    for row in rows:
        emb = row.get("embedding")
        assigned = False
        if emb is not None:
            for idx, repr_emb in enumerate(repr_embs):
                if repr_emb is not None and _cosine(repr_emb, emb) >= threshold:
                    clusters[idx].append(row)
                    assigned = True
                    break
        if not assigned:
            clusters.append([row])
            repr_embs.append(emb)  # None-safe: singletons from null-emb rows never match

    return clusters


# ── _pick_representative — choose keeper from a cluster ──────────────────────

def _pick_representative(cluster: list[dict]) -> dict:
    """From a cluster of near-duplicate facts, pick the one to keep.

    Selection rule (deterministic):
      1. Newest valid_at (None treated as epoch so dated facts win).
      2. Tiebreak: longest fact string.
    """
    def sort_key(row: dict):
        vat = row.get("valid_at")
        # Convert the driver's DateTime or string to a comparable value.
        ts: float = 0.0
        if vat is not None:
            if isinstance(vat, str):
                try:
                    ts = datetime.fromisoformat(
                        vat.replace("Z", "+00:00").split("[")[0]
                    ).timestamp()
                except ValueError:
                    ts = 0.0
            else:
                try:
                    native = vat.to_native()
                    if native.tzinfo is None:
                        native = native.replace(tzinfo=timezone.utc)
                    ts = native.timestamp()
                except Exception:
                    ts = 0.0
        fact_len = len(row.get("fact") or "")
        return (ts, fact_len)

    return max(cluster, key=sort_key)


# ── consolidate ───────────────────────────────────────────────────────────────

def consolidate(
    driver,
    *,
    group_id: str | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    write: bool = False,
) -> dict:
    """Cluster near-duplicate RELATES_TO facts within each namespace; optionally write.

    For each namespace (or the given group_id):
    - Fetch RELATES_TO edges that have a fact_embedding and consolidated_into IS NULL
      (idempotent: already-consolidated edges are skipped).
    - Cluster by cosine similarity >= threshold.
    - For each cluster of size >= 2: the representative (newest valid_at, else longest
      fact) keeps its properties unchanged.  The other members get:
        consolidated_at  = <now UTC ISO>
        consolidated_into = <keeper.uuid>
        invalid_at       = coalesce(current invalid_at, keeper.valid_at)
      … via SET (no DELETE, no DETACH, no REMOVE).

    Returns:
      {
        "clusters":          int,  # total multi-fact clusters found
        "facts_consolidated": int, # edges marked as consolidated (write=True only)
        "namespaces":        int,  # namespaces processed
        "entity_dups":       list[tuple[str, str, int]],  # (name, group_id, count)
      }
    """
    # ── 1. determine which namespaces to process ──────────────────────────────
    with driver.session() as s:
        if group_id:
            ns_list = [group_id]
        else:
            rows = s.run(
                "MATCH ()-[e:RELATES_TO]->() WHERE e.fact_embedding IS NOT NULL "
                "RETURN DISTINCT e.group_id AS g"
            ).data()
            ns_list = [r["g"] for r in rows if r["g"] is not None]

    # ── 2. detect entity node duplicates (report-only, never merged) ──────────
    with driver.session() as s:
        dup_rows = s.run(
            """
            MATCH (n:Entity)
            WHERE n.group_id IS NOT NULL AND n.name IS NOT NULL
            WITH n.name AS name, n.group_id AS gid, count(n) AS cnt
            WHERE cnt > 1
            RETURN name, gid, cnt ORDER BY cnt DESC
            """
        ).data()
    entity_dups: list[tuple[str, str, int]] = [
        (r["name"], r["gid"], r["cnt"]) for r in dup_rows
    ]

    # ── 3. cluster facts per namespace ─────────────────────────────────────────
    total_clusters = 0
    total_consolidated = 0

    now_iso = datetime.now(tz=timezone.utc).isoformat()

    for ns in ns_list:
        with driver.session() as s:
            edge_rows = s.run(
                """
                MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity)
                WHERE e.group_id = $gid
                  AND e.fact_embedding IS NOT NULL
                  AND e.consolidated_into IS NULL
                RETURN e.uuid AS uuid,
                       e.fact AS fact,
                       e.valid_at AS valid_at,
                       e.invalid_at AS invalid_at,
                       e.fact_embedding AS embedding
                """,
                gid=ns,
            ).data()

        if not edge_rows:
            continue

        clusters = cluster_facts(edge_rows, threshold=threshold)

        for cluster in clusters:
            if len(cluster) < 2:
                continue

            total_clusters += 1
            keeper = _pick_representative(cluster)
            keeper_uuid = keeper["uuid"]
            keeper_valid_at = keeper.get("valid_at")

            # invalid_at for the dupes: keep their own if already set; else the keeper's valid_at;
            # else (keeper has NO valid_at) the consolidation time — so a dup is ALWAYS marked
            # superseded and never left NULL/"current" alongside the keeper (F-015).
            others = [r for r in cluster if r["uuid"] != keeper_uuid]
            fallback_invalid = keeper_valid_at or now_iso

            if write:
                for dup in others:
                    with driver.session() as s:
                        s.run(
                            """
                            MATCH ()-[e:RELATES_TO]->()
                            WHERE e.uuid = $uuid
                            SET e.consolidated_at    = $consolidated_at,
                                e.consolidated_into  = $consolidated_into,
                                e.invalid_at         = coalesce(e.invalid_at, $fallback_invalid)
                            """,
                            uuid=dup["uuid"],
                            consolidated_at=now_iso,
                            consolidated_into=keeper_uuid,
                            fallback_invalid=fallback_invalid,
                        )
                    total_consolidated += 1

    return {
        "clusters": total_clusters,
        "facts_consolidated": total_consolidated,
        "namespaces": len(ns_list),
        "entity_dups": entity_dups,
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

def _make_driver():
    from neo4j import GraphDatabase  # type: ignore[import]

    uri = os.environ.get("NEO4J_URI", "bolt://memgraph:7687")
    user = os.environ.get("NEO4J_USER", "neo4j")
    password = os.environ.get("NEO4J_PASSWORD")
    if not password:
        raise SystemExit(
            "error: NEO4J_PASSWORD env var is required (not set). "
            "Export it before running consolidate.py."
        )
    return GraphDatabase.driver(uri, auth=(user, password))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Move #6: LLM-free fact consolidation (NEVER DELETES)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--report",
        action="store_true",
        help="Dry-run: print dup-fact cluster count + entity dup flags (no writes).",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Apply consolidation: SET consolidated_at / consolidated_into / invalid_at.",
    )
    parser.add_argument(
        "--group_id",
        default=None,
        help="Restrict to a single namespace (group_id).  Default: all namespaces.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"Cosine similarity threshold for clustering (default {DEFAULT_THRESHOLD}).",
    )
    args = parser.parse_args()

    driver = _make_driver()
    try:
        result = consolidate(
            driver,
            group_id=args.group_id,
            threshold=args.threshold,
            write=args.write,
        )
    finally:
        driver.close()

    mode_label = "WRITE" if args.write else "REPORT (dry-run)"
    print(f"\n=== Move #6 consolidate [{mode_label}] ===")
    print(f"Namespaces processed : {result['namespaces']}")
    print(f"Dup-fact clusters    : {result['clusters']}")
    if args.write:
        print(f"Facts consolidated   : {result['facts_consolidated']}")
    print()

    dups = result["entity_dups"]
    if dups:
        print(f"ENTITY DUPS — needs sign-off, NOT merged ({len(dups)} name+namespace pairs):")
        for name, gid, cnt in dups:
            print(f"  [{cnt}x] {name!r}  in namespace {gid}")
    else:
        print("No entity-node duplicates detected.")

    print()
    if not args.write:
        print("Re-run with --write to apply consolidation.")


if __name__ == "__main__":
    main()
