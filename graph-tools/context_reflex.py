# SPDX-License-Identifier: AGPL-3.0-only
"""Zero-LLM roster-pointer context reflex (Move #7).

Given a user message, deterministically surfaces roster contacts named in it with
a one-line graph recall — so the agent knows it has a profile to pull before
answering.  Designed as the MCP ``context_pointers`` tool and (optionally) as an
OpenClaw context engine that auto-injects the block every turn.

Guarantees:
- ZERO LLM calls (pure Cypher + gazetteer).
- FAIL-OPEN: any exception returns "" — never breaks the conversation turn.
- Capped at ``max_pointers`` mentions (default 3), precision order.

Reuses:
- graphiti-feeder/gazetteer.py  (build_gazetteer, find_mentions) — Move #1.
- graph-tools/engine.py         (Engine) — Move #5.
"""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING

# ── import gazetteer from the feeder directory ──────────────────────────────
# The server runs from graph-tools/; gazetteer lives in graphiti-feeder/.
# We support two scenarios:
#   1. Deployed: GRAPHITI_FEEDER_DIR env var or sibling directory.
#   2. Tests: graphiti-feeder/ already on sys.path via conftest.

def _ensure_gazetteer_importable() -> None:
    """Add the graphiti-feeder dir to sys.path if needed."""
    try:
        import gazetteer  # noqa: F401
        return  # already importable
    except ModuleNotFoundError:
        pass

    # Try sibling of this file's parent (project root / graphiti-feeder).
    candidates = [
        os.environ.get("GRAPHITI_FEEDER_DIR", ""),
        os.path.join(os.path.dirname(__file__), "..", "graphiti-feeder"),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            if candidate not in sys.path:
                sys.path.insert(0, os.path.abspath(candidate))
            try:
                import gazetteer  # noqa: F401
                return
            except ModuleNotFoundError:
                continue
    # If still not found, the ImportError will bubble up to the fail-open wrapper.


_ensure_gazetteer_importable()

import gazetteer as _gz  # noqa: E402 (after path fix)

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import graph_backend as gb  # noqa: E402  (Neo4j / Memgraph differences)

if TYPE_CHECKING:
    from engine import Engine


# ── one-line recall from the graph ─────────────────────────────────────────

def _one_liner(engine: "Engine", uid: str | None, canonical: str, person=None) -> str:
    """Return a one-line recall for the given roster uid (or a registry person's namespaces).

    Strategy (cheapest path first, zero-LLM):
    1. n.summary from the entity node in their grounded namespace.
    2. Most-recent current RELATES_TO fact in their namespace (invalid_at IS NULL).
    3. Most-recent fact of any kind in their namespace (ignore invalid_at).

    Returns "" when no data is found.  Lets driver/session exceptions propagate
    so the outer fail-open wrapper in ``pointers`` can catch them — this way a
    fully broken engine (unreachable DB) results in "" from ``pointers`` rather
    than a partial block with names but no evidence.
    """
    if person is not None:   # people_link.Person: every own namespace, every name they go by
        nss = list(person.namespaces) or ([f"tg_{uid}"] if uid else [])
        nms = sorted({canonical.lower(), *person.names_lower})
    else:
        nss = [f"tg_{uid}"] if uid else []
        nms = [canonical.lower()]
    with engine.driver.session() as s:
        for ns in nss:
            # 1. Try entity summary (the partner node, by any of their names, any case:
            #    gb.lower_in is `toLower(n.name) IN $nms`, also where toLower() folds ASCII only).
            rec = s.run(
                "MATCH (n:Entity {group_id:$g}) WHERE " + gb.lower_in("n.name", "nms") + " "
                "RETURN n.summary AS summ LIMIT 1",
                g=ns, nms=gb.lower_in_value(nms),
            ).single()
            if rec and rec["summ"]:
                return rec["summ"].strip()

            # 2. Most-recent current fact.
            rec = s.run(
                "MATCH (a:Entity {group_id:$g})-[e:RELATES_TO]->(b:Entity {group_id:$g}) "
                "WHERE e.invalid_at IS NULL AND e.fact IS NOT NULL "
                "RETURN e.fact AS fact ORDER BY e.valid_at DESC LIMIT 1",
                g=ns,
            ).single()
            if rec and rec["fact"]:
                return rec["fact"].strip()

            # 3. Any fact (fallback).
            rec = s.run(
                "MATCH (a:Entity {group_id:$g})-[e:RELATES_TO]->(b:Entity {group_id:$g}) "
                "WHERE e.fact IS NOT NULL "
                "RETURN e.fact AS fact ORDER BY e.valid_at DESC LIMIT 1",
                g=ns,
            ).single()
            if rec and rec["fact"]:
                return rec["fact"].strip()
        # 4. A registry person with no own chat/email (met in a meeting, a group): the summary of an
        #    entity that is them anywhere — linked (person_id) or named by a full 2+-token alias.
        if person is not None:
            rec = s.run(
                "MATCH (n:Entity) WHERE (n.person_id = $pid OR " + gb.lower_in("n.name", "multi") + ") "
                "AND n.summary IS NOT NULL AND n.summary <> '' "
                "RETURN n.summary AS summ LIMIT 1",
                pid=person.id, multi=gb.lower_in_value(person.multi_lower),
            ).single()
            if rec and rec["summ"]:
                return rec["summ"].strip()

    return ""


# ── public API ──────────────────────────────────────────────────────────────

def pointers(
    text: str,
    gaz: _gz.Gazetteer,
    engine: "Engine",
    *,
    max_pointers: int = 3,
) -> str:
    """Return an advisory block listing roster contacts named in *text*.

    Uses gazetteer.find_mentions (maximal-munch, zero-LLM) to identify roster
    contacts, then fetches a one-line recall from the graph for each (also zero-
    LLM).  Results are in mention order and capped at *max_pointers*.

    With the people registry (engine.person_for_uid / engine.registry_mentions):
    each roster contact is shown as its registry identity "Name (p_…)" with a
    recall from ANY of its own namespaces (Telegram chats, email threads), and
    people named by a unique 2+-token registry name (email/meeting contacts who
    are not on the Telegram roster) are surfaced too.

    Returns "" when:
    - no roster contacts are found in the text,
    - or any exception occurs (fail-open: never raises).

    Format (when contacts are found):
        Known contacts mentioned (pull their profile before answering):
        - <canonical> — <one-liner>
        - ...
    """
    try:
        mentions = _gz.find_mentions(text, gaz)
        by_uid = getattr(engine, "person_for_uid", None)
        extra = getattr(engine, "registry_mentions", None)

        lines: list[str] = []
        seen: set[str] = set()
        for mention in mentions[:max_pointers]:
            uid = mention.uid
            canonical = engine.uid2canon.get(uid) or mention.name
            person = by_uid(uid) if callable(by_uid) else None
            if person is not None:
                seen.add(person.id)
                label = person.label()
                one_liner = _one_liner(engine, uid, canonical, person)
            else:
                label = canonical
                one_liner = _one_liner(engine, uid, canonical)
            lines.append(f"- {label} — {one_liner}" if one_liner else f"- {label}")
        if callable(extra) and len(lines) < max_pointers:
            for person in extra(text, max_people=max_pointers):
                if len(lines) >= max_pointers:
                    break
                if person.id in seen:
                    continue
                seen.add(person.id)
                one_liner = _one_liner(engine, None, person.name, person)
                if one_liner:   # a name in the text with nothing in the graph is not worth a pointer
                    lines.append(f"- {person.label()} — {one_liner}")

        if not lines:
            return ""

        header = "Known contacts mentioned (pull their profile before answering):"
        return header + "\n" + "\n".join(lines)
    except Exception:
        return ""


# ── gazetteer builder (for server + tests) ─────────────────────────────────

def build_gaz_from_roster_path(roster_path: str) -> _gz.Gazetteer:
    """Load a roster JSON file and build a gazetteer from it.

    Returns an empty gazetteer on any error (fail-open).
    """
    try:
        with open(roster_path, encoding="utf-8") as fh:
            roster: dict = json.load(fh)
        return _gz.build_gazetteer(roster)
    except Exception:
        return {}
