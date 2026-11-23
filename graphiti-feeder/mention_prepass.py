# SPDX-License-Identifier: AGPL-3.0-only
"""Additive GAZ_MENTIONS pre-pass for the graphiti-feeder (Move #1).

Runs zero-LLM roster-gazetteer mention extraction over a chat's messages and
emits additive `(:Entity)-[:GAZ_MENTIONS]->(:Entity)` edges into the graph.

Key design:
- Reuses ``feeder.ground_chat`` for namespace + sender rewriting (no parallel
  reimplementation of grounding logic).
- Sender uid is inferred from the rewritten sender string produced by
  ``ground_chat``:
    * ``"Canonical Name (#<chat_id>)"`` -> uid = chat_id
    * ``"Self (#me)"``                  -> uid = "me" (ignored as self)
    * bare display name (group chats)   -> looked up in roster by canonical
- Pure: ``write=False`` does no I/O; ``write=True`` issues MERGE Cypher.
- NEVER writes ``:RELATES_TO`` edges (only ``:GAZ_MENTIONS``).

CLI (``python -m mention_prepass``):
    --report            count only, no writes (quantifies LLM-skip opportunity)
    --write             emit edges to the graph (env: NEO4J_URI/NEO4J_USER/NEO4J_PASSWORD)
    --chats a,b,...     restrict to named chat dirs (default: all)
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import feeder as fd
from gazetteer import Gazetteer, build_gazetteer, find_mentions

# ---------------------------------------------------------------------------
# Sender-uid extraction helpers
# ---------------------------------------------------------------------------

# Matches the "(#<id>)" suffix appended by ground_chat, e.g. "Alice (#999)"
_GROUND_TAG_RE = re.compile(r"\s*\(#([^)]+)\)\s*$")


def _sender_to_uid(sender: str, roster: dict) -> str | None:
    """Extract the uid from a grounded sender string.

    ``ground_chat`` rewrites:
    - 1:1 partner  -> ``"Canonical (#<chat_id>)"``  -> uid = chat_id string
    - self         -> ``"Canonical (#me)"``          -> return None (skip self)
    - group member -> bare display name              -> look up in roster by canonical

    Returns ``None`` for self or unrecognised senders.
    """
    m = _GROUND_TAG_RE.search(sender)
    if m:
        tag = m.group(1)
        if tag == "me":
            return None  # self — always skip
        return tag  # the uid IS the chat_id string

    # Group chat: bare display name — resolve via roster canonical
    for uid, entry in roster.items():
        if entry.get("canonical") == sender:
            return uid
    return None


# ---------------------------------------------------------------------------
# Core prepass
# ---------------------------------------------------------------------------

# Cypher: idempotent MERGE of :GAZ_MENTIONS edge with additive count.
_MERGE_CYPHER = """
MERGE (src:Entity {name: $src_name, group_id: $group_id})
ON CREATE SET src.created_by = 'gaz_prepass'
MERGE (tgt:Entity {name: $tgt_name, group_id: $group_id})
ON CREATE SET tgt.created_by = 'gaz_prepass'
MERGE (src)-[r:GAZ_MENTIONS {source: 'gazetteer'}]->(tgt)
ON CREATE SET r.count = $count
ON MATCH SET r.count = r.count + $count
"""


def prepass_chat(
    doc: fd.ChatDoc,
    roster: dict,
    driver: Any,
    *,
    write: bool,
) -> dict:
    """Run the mention pre-pass for a single ChatDoc.

    Args:
        doc:    Parsed ChatDoc (from feeder.parse_chat / feeder.parse_chat_md).
        roster: Roster dict {uid: {canonical, aliases, ...}}.
        driver: Bolt driver (or fake); only used when write=True.
        write:  If True, emit MERGE Cypher; if False, dry-run (no I/O).

    Returns a summary dict:
        {
            "namespace":             str,          # group_id used
            "mentions":              list[dict],   # [{sender_uid, mentioned_uid, count}]
            "messages":              int,
            "messages_with_mention": int,
        }
    """
    # Ground the chat to get namespace, participant line, and rewritten messages.
    group_id, _participant_line, grounded_msgs, _mode = fd.ground_chat(doc, roster)

    # Build gazetteer from the roster.
    gaz: Gazetteer = build_gazetteer(roster)

    # Build a uid -> canonical name map (needed for Cypher node names).
    uid_to_canonical: dict[str, str] = {
        uid: entry["canonical"]
        for uid, entry in roster.items()
        if entry.get("canonical")
    }

    # Aggregate (sender_uid, mentioned_uid) -> count over all messages.
    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    total_messages = 0
    messages_with_mention = 0

    for msg in grounded_msgs:
        total_messages += 1
        sender_uid = _sender_to_uid(msg.sender, roster)
        # Run gazetteer scan; self_uid skips the sender from being mentioned.
        found = find_mentions(msg.text, gaz, self_uid=sender_uid)
        if found:
            messages_with_mention += 1
        for mention in found:
            if mention.uid == sender_uid:
                continue  # extra guard (find_mentions handles this, but be safe)
            pair_counts[(sender_uid or "unknown", mention.uid)] += 1

    # Build result list.
    mentions_list = [
        {"sender_uid": s, "mentioned_uid": t, "count": c}
        for (s, t), c in pair_counts.items()
    ]

    # Write edges if requested.
    if write:
        with driver.session() as session:
            # F-021: clear THIS namespace's prior gazetteer mention edges first, so a re-run REPLACES
            # counts instead of additively inflating them (the MERGE's ON MATCH does r.count + count).
            # Scoped to this chat's namespace (group_id), so subset (--chats) runs never wipe others.
            session.run(
                "MATCH (s:Entity {group_id:$g})-[r:GAZ_MENTIONS {source:'gazetteer'}]->"
                "(t:Entity {group_id:$g}) DELETE r",
                g=group_id,
            )
            for item in mentions_list:
                src_uid = item["sender_uid"]
                tgt_uid = item["mentioned_uid"]
                src_name = uid_to_canonical.get(src_uid, src_uid)
                tgt_name = uid_to_canonical.get(tgt_uid, tgt_uid)
                session.run(
                    _MERGE_CYPHER,
                    src_name=src_name,
                    tgt_name=tgt_name,
                    group_id=group_id,
                    count=item["count"],
                )

    return {
        "namespace": group_id,
        "mentions": mentions_list,
        "messages": total_messages,
        "messages_with_mention": messages_with_mention,
    }


# ---------------------------------------------------------------------------
# Report helper (used by CLI --report and tests)
# ---------------------------------------------------------------------------


def report_chats(
    telegram_dir: str,
    roster: dict,
    chat_selectors: list[str] | None,
) -> dict:
    """Scan chat files and aggregate opportunity stats (no writes).

    Returns:
        {
            "total_messages":        int,
            "messages_with_mention": int,
            "pct_with_mention":      float,
            "chats_scanned":         int,
        }
    """
    try:
        if chat_selectors:
            refs = fd.select_chats(telegram_dir, chat_selectors)
        else:
            refs = fd.discover_chats(telegram_dir)
    except fd.FeederError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return {"total_messages": 0, "messages_with_mention": 0,
                "pct_with_mention": 0.0, "chats_scanned": 0}

    total = 0
    with_mention = 0
    chats_scanned = 0

    # Null driver — write=False so no I/O needed.
    class _NullDriver:
        def session(self):  # pragma: no cover
            raise RuntimeError("report mode must not touch driver")

    null_drv = _NullDriver()

    for ref in refs:
        try:
            doc = fd.parse_chat(ref)
        except fd.FeederError as exc:
            print(f"  skip {ref.dir_name}: {exc}", file=sys.stderr)
            continue
        result = prepass_chat(doc, roster, null_drv, write=False)
        total += result["messages"]
        with_mention += result["messages_with_mention"]
        chats_scanned += 1

    pct = (with_mention / total * 100.0) if total > 0 else 0.0
    return {
        "total_messages": total,
        "messages_with_mention": with_mention,
        "pct_with_mention": round(pct, 1),
        "chats_scanned": chats_scanned,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _make_driver(env: dict):
    from neo4j import GraphDatabase
    uri = env.get("NEO4J_URI") or "bolt://memgraph:7687"
    user = env.get("NEO4J_USER") or "neo4j"
    password = env.get("NEO4J_PASSWORD") or ""
    return GraphDatabase.driver(uri, auth=(user, password))


def main(argv=None, env=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        prog="mention_prepass",
        description="Zero-LLM roster mention pre-pass: emit :GAZ_MENTIONS edges or report opportunity.",
    )
    parser.add_argument("--report", action="store_true",
                        help="Count messages with >= 1 roster mention (no writes).")
    parser.add_argument("--write", action="store_true",
                        help="Emit :GAZ_MENTIONS edges to the graph (env NEO4J_URI/USER/PASSWORD).")
    parser.add_argument("--chats", default=None,
                        help="Comma-separated chat dir names (default: all).")
    args = parser.parse_args(argv)

    if not args.report and not args.write:
        print("error: pass --report or --write", file=sys.stderr)
        return 2

    roster_path = env.get("FEEDER_ROSTER") or "/feeder/roster.json"
    try:
        import json
        with open(roster_path, encoding="utf-8") as f:
            roster = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot load roster {roster_path}: {exc}", file=sys.stderr)
        return 1

    telegram_dir = env.get("TELEGRAM_DIR") or "/telegram"
    selectors = [s.strip() for s in (args.chats or "").split(",") if s.strip()] or None

    if args.report:
        stats = report_chats(telegram_dir, roster, selectors)
        total = stats["total_messages"]
        hit = stats["messages_with_mention"]
        pct = stats["pct_with_mention"]
        chats = stats["chats_scanned"]
        print(f"scanned {chats} chat(s), {total} messages")
        print(f"messages with >= 1 roster mention: {hit} ({pct:.1f}%)")

    if args.write:
        try:
            refs = fd.select_chats(telegram_dir, selectors or []) if selectors else fd.discover_chats(telegram_dir)
        except fd.FeederError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        driver = _make_driver(env)
        total_edges = 0
        try:
            for ref in refs:
                try:
                    doc = fd.parse_chat(ref)
                except fd.FeederError as exc:
                    print(f"  skip {ref.dir_name}: {exc}", file=sys.stderr)
                    continue
                result = prepass_chat(doc, roster, driver, write=True)
                n = len(result["mentions"])
                total_edges += n
                print(f"  {ref.dir_name}: {result['messages']} msgs, "
                      f"{result['messages_with_mention']} with mention, "
                      f"{n} (sender,mentioned) pairs merged")
        finally:
            driver.close()
        print(f"done: {total_edges} :GAZ_MENTIONS pairs merged")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
