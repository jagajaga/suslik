# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's full-text indexes: created so that every field is searched, and checked.

Memgraph 3.14.0 numbers each property name when it first sees it, and a text index reads a node's or fact's fields in
the order they were declared, through a reader that only goes forward by number (PropertyStore's
ExtractPropertyValuesMissingAsNull takes "ordered_properties"; text_index_utils.cpp hands it the declared ones). So a
field declared after one with a higher number is left out of the index, without an error: a graph where `fact` was
stored before `name` was seen finds nothing by a fact's words in an index on (group_id, name, fact). A snapshot keeps
the order of the numbers, and a restored graph builds the index again as it was declared: as wrong as it was.

So: declare the fields in the server's own order (server_order), and ask the index for words the graph has
(unfound_fields) instead of trusting that it was made.

An existing index is only reported: making or dropping one takes the whole graph for itself, and every read and write
waits meanwhile. By hand (docs/MEMGRAPH.md), at a quiet hour. An index is made from the graph, so no data changes.
"""
from __future__ import annotations

import re
from typing import Any

# (name, "EDGE " for relationships, label or type, fields)
TEXT_INDEXES = [
    ("episode_content", "", "Episodic", ("group_id", "content", "source", "source_description")),
    ("node_name_and_summary", "", "Entity", ("group_id", "name", "summary")),
    ("community_name", "", "Community", ("group_id", "name")),
    ("edge_name_and_fact", "EDGE ", "RELATES_TO", ("group_id", "name", "fact")),
]
_TEXT_NAME = re.compile(r"_text \(name: ([^)]+)\)$")          # SHOW INDEX INFO's "index type" of a text index
_WORD = re.compile(r"[^\W_]+")
SAMPLE = 20                                                    # values a field is asked for with


def statement(name: str, edge: str, label: str, fields) -> str:
    return f"CREATE TEXT {edge}INDEX {name} ON :{label}({', '.join(fields)})"


def declared_fields(rows: list[dict]) -> dict[str, list[str]]:
    """{text index: its fields as declared} of SHOW INDEX INFO's rows."""
    out = {}
    for r in rows:
        if m := _TEXT_NAME.search(str(r.get("index type", ""))):
            p = r.get("property")
            out[m.group(1)] = list(p) if isinstance(p, (list, tuple)) else [p]
    return out


async def _rows(client: Any, query: str, **params: Any) -> list[dict]:
    """An auto-commit query: Memgraph refuses index statements inside a transaction."""
    async with client.session() as s:
        return [dict(r) async for r in await s.run(query, params)]


async def server_order(client: Any, fields) -> list[str]:
    """`fields` in the server's order, read from a node that is never kept."""
    async with client.session() as s:
        tx = await s.begin_transaction()
        try:
            r = await tx.run(f"CREATE (n:TextIndexOrder {{{', '.join(f'{f}: 0' for f in fields)}}}) RETURN keys(n) AS k")
            keys = (await r.single())["k"]
        finally:
            await tx.rollback()
    if sorted(keys) != sorted(fields):
        raise ValueError(f"asked for the order of {list(fields)}, got {keys}")
    return list(keys)


async def unfound_fields(client: Any, name: str, edge: str, label: str, fields) -> list[str]:
    """The fields the graph holds words in, and whose words the index finds nowhere."""
    match = f"MATCH ()-[x:{label}]->()" if edge else f"MATCH (x:{label})"
    call, item = ("search_edges", "edge") if edge else ("search", "node")
    out = []
    for f in fields:
        rows = await _rows(client, f"{match} WHERE x.{f} <> '' RETURN left(x.{f}, 200) AS v LIMIT {SAMPLE}")
        # the first 200 characters may end inside a word: its last one is not asked for, unless it is the only one
        words: dict[str, None] = {}
        for r in rows:
            got = [w.lower() for w in _WORD.findall(str(r["v"])) if len(w.encode()) < 40]
            words.update(dict.fromkeys(got[:-1] or got))
        if not words:
            continue
        ask = " OR ".join(f'data.{f}:"{w}"' for w in list(words)[:SAMPLE * 2])
        hit = await _rows(client, f'CALL text_search.{call}("{name}", $q, {{limit: 1}}) YIELD {item} '
                                  f"RETURN count({item}) AS n", q=ask)
        if not hit or not hit[0]["n"]:
            out.append(f)
    return out


async def problem(client: Any, spec, declared: list[str] | None) -> str | None:
    """What is wrong with one index; None when nothing is."""
    name, edge, label, fields = spec
    if declared is None:
        return "it does not exist"
    if missing := await unfound_fields(client, name, edge, label, fields):
        return f"searching {', '.join(missing)} finds nothing, though the graph has text there"
    order = await server_order(client, fields)
    if list(declared) != order:
        return f"its fields are declared as {', '.join(declared)}, the server reads them as {', '.join(order)}"
    return None


async def problems(client: Any) -> dict[str, str]:
    have = declared_fields(await _rows(client, "SHOW INDEX INFO"))
    out = {}
    for spec in TEXT_INDEXES:
        if why := await problem(client, spec, have.get(spec[0])):
            out[spec[0]] = why
    return out
