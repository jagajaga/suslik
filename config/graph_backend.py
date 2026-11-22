# SPDX-License-Identifier: AGPL-3.0-only
"""Memgraph specifics of our own Cypher, in one place.

The knowledge graph runs on Memgraph (3.14) only. The helpers below hold what Memgraph does
differently from the Cypher most of these queries were first written in, so a call site stays one
line. Stdlib only: it lives in config/ because every image that talks to the graph (graph-tools,
graph-ui, the feeders, scripts) already mounts that directory.

What they cover (checked against a full copy of the production graph):
  * toString(datetime) is '2026-06-17T14:56:00.000000+00:00[Etc/UTC]'. The driver returns
    neo4j.time.DateTime (the Bolt driver's type), so queries return the value and iso() formats it.
  * toLower() folds ASCII only: toLower('МАДРИД') is unchanged, so `toLower(n.name) IN $names`
    misses every Cyrillic name without an error: lower_in() and lower_contains().
  * No Java regex: `(?iU)`, `\\Q…\\E` and a Unicode `\\b` are rejected or wrong ("Invalid '(?...)'").
    The word-boundary test runs in Python (starts_word()).
  * A result is computed in full before the first row arrives, so stopping early needs a LIMIT in
    the query, not just reading fewer rows.
  * Full-text is Tantivy (text_search.*): edge_fulltext().
  * vector_search.cosine_similarity returns the raw cosine in [-1, 1]; cosine() maps it to
    (1 + cos) / 2, the [0, 1] scale every threshold here was tuned on.

GRAPH_BACKEND is gone: a leftover value other than `memgraph` is refused (check_backend()), so a
stale setting fails loudly instead of being ignored.
"""
from __future__ import annotations

import os
import re
from datetime import timedelta

EDGE_FULLTEXT_INDEX = "edge_name_and_fact"     # Graphiti creates it
_WORD = re.compile(r"\w+")
_REGEX_SPECIAL = set("\\^$.|?*+()[]{}")        # regex metacharacters
NEVER = r"[^\s\S]"                             # a regex no string matches (an empty name list)


def check_backend(env=None) -> None:
    """Refuse a leftover GRAPH_BACKEND that asks for anything but Memgraph (Neo4j was removed)."""
    value = ((env if env is not None else os.environ).get("GRAPH_BACKEND") or "memgraph").strip().lower()
    if value != "memgraph":
        raise RuntimeError(f"GRAPH_BACKEND={value!r}: the graph runs on Memgraph only (Neo4j support was "
                           "removed); delete GRAPH_BACKEND from config/instance.env")


check_backend()


# ── dates ───────────────────────────────────────────────────────────────────────────────────────

def iso(v):
    """A datetime in the ISO form every reader of ours expects: '2026-06-17T14:56:07Z', '…:07.12Z',
    '…+02:00' (what the graph's dates always looked like in our outputs and stored strings).

    Seconds always, the fraction without trailing zeros, 'Z' for UTC. A zone name ('[Etc/UTC]',
    which Memgraph attaches to every UTC value) is left out: every reader uses the date or the instant.
    None and strings pass through: a few writers store invalid_at as an ISO string."""
    if v is None or isinstance(v, str):
        return v
    nanos = getattr(v, "nanosecond", None)
    if nanos is None:                                  # datetime.datetime
        nanos = v.microsecond * 1000
    s = f"{v.year:04d}-{v.month:02d}-{v.day:02d}T{v.hour:02d}:{v.minute:02d}:{int(v.second):02d}"
    if nanos:
        s += "." + f"{nanos:09d}".rstrip("0")
    off = v.utcoffset()
    if off is None:                                    # a local datetime: no zone at all
        return s
    if off == timedelta(0):
        return s + "Z"
    secs = int(off.total_seconds())
    sign, secs = ("+" if secs >= 0 else "-"), abs(secs)
    s += f"{sign}{secs // 3600:02d}:{secs % 3600 // 60:02d}"
    return s + (f":{secs % 60:02d}" if secs % 60 else "")


def iso_rows(rows, *keys: str):
    """rows (dicts) with the datetime values under `keys` formatted by iso(), in place."""
    for r in rows:
        for k in keys:
            if k in r:
                r[k] = iso(r[k])
    return rows


# ── case-insensitive matching ───────────────────────────────────────────────────────────────────
# Each pair below replaces a toLower() idiom: the predicate goes into the query, the value into its
# parameter. Both take the strings as typed; case is the helpers' business.

def lower_in(expr: str, param: str) -> str:
    """Cypher for "expr equals one of the strings in $<param>, in any case".

    A regex from caseless() (lower_in_value): toLower() would miss 3% of entity names (1.4% of
    those linked to a person), and the regex costs about what toLower() did (197 ms over all 178k
    entity names of the production graph)."""
    return f"{expr} =~ ${param}"


def lower_in_value(strings):
    """The parameter value for lower_in()."""
    return caseless(list(dict.fromkeys(s.lower() for s in strings if s)))


def lower_contains(expr: str, param: str) -> str:
    """Cypher for "expr contains any of the strings, in any case".

    toLower() catches any case of ASCII letters, and the literal case forms in the value
    (lower_contains_value) catch how other scripts are written in practice: as typed, lower, UPPER,
    Capitalized, Title. Over 12 real topics this matched exactly the facts an exact
    case-insensitive match found, 3x faster than the caseless() regex, which spends 4.4 s on a full
    scan of the facts."""
    return f"any(t IN ${param} WHERE {expr} CONTAINS t OR toLower({expr}) CONTAINS t)"


def lower_contains_value(strings) -> list[str]:
    """The parameter value for lower_contains(): each string in its common case forms."""
    out: list[str] = []
    for s in strings:
        if s:
            out.extend((s.lower(), s, s.upper(), s.capitalize(), s.title()))
    return list(dict.fromkeys(out))


def _caseless_char(ch: str) -> str:
    forms = []
    for f in (ch, ch.lower(), ch.upper(), ch.title()):
        if len(f) == 1 and f not in forms:             # 'ß'.upper() is 'SS': not a single letter
            forms.append(f)
    if len(forms) > 1:
        return "(" + "|".join(forms) + ")"
    return "\\" + ch if ch in _REGEX_SPECIAL else ch


def caseless(strings) -> str:
    """A regex for `x =~ $re` that matches the whole of x when it is one of `strings` in any case.

    Each letter becomes '(к|К)': a character class would not do, because Memgraph's regex works on
    UTF-8 bytes and '[кК]' is a class of four bytes. Other characters are literal."""
    alts = list(dict.fromkeys(s for s in strings if s))
    if not alts:
        return NEVER
    return "(" + "|".join("".join(_caseless_char(c) for c in s) for s in alts) + ")"


def starts_word(term: str) -> re.Pattern:
    """Matches `term` (literal, any case) where a word starts: the old Cypher `(?iU).*\\b\\Q…\\E.*`.

    A LEADING boundary only, so a nominative still matches its inflections (Мадрид, Мадриде),
    while 'brace' no longer matches 'embrace'. Python's \\b is Unicode-aware, as (?U) was."""
    return re.compile(r"\b" + re.escape(term), re.IGNORECASE)


# ── full-text over facts ────────────────────────────────────────────────────────────────────────

def tantivy_query(terms, fields=("name", "fact")) -> str:
    """Memgraph's Tantivy query for `terms`: each term quoted (a phrase when it has several words)
    and OR-ed over `fields`. The same approach as the Graphiti adapter's tantivy_query
    (graphiti/memgraph/graphiti_memgraph/search.py); only words go into the quotes, so no input can
    break the query syntax. '' when there are no words."""
    phrases = []
    for t in terms:
        p = " ".join(_WORD.findall((t or "").lower()))
        if p and p not in phrases:
            phrases.append(p)
    return " OR ".join(f'data.{f}:"{p}"' for p in phrases for f in fields)


def edge_fulltext(terms) -> tuple[str, str]:
    """(clause, query) for a ranked full-text search over RELATES_TO name+fact. The clause binds the
    edge as `e` and its rank as `score`, takes the query as $q and caps hits at $lim."""
    return (f'CALL text_search.search_edges("{EDGE_FULLTEXT_INDEX}", $q, {{limit: $lim}}) '
            "YIELD edge AS e, score", tantivy_query(terms))


# ── paths ───────────────────────────────────────────────────────────────────────────────────────

def shortest_path(a: str, b: str, rel: str, max_hops: int, edge_ok: str, node_ok: str) -> str:
    """Cypher binding `p` to one shortest path between the bound nodes `a` and `b` over `rel`
    relationships, at most max_hops long, using only edges where `edge_ok` (about `r`) holds and
    passing only through nodes where `node_ok` (about `n`) holds; node_ok must also hold for `b`.

    Memgraph's built-in BFS, with the filter as a lambda, so the search never enters a filtered
    node or edge (1 ms median in a namespace of the production graph)."""
    return f"MATCH p = ({a})-[:{rel} *BFS ..{int(max_hops)} (r, n | ({edge_ok}) AND ({node_ok}))]-({b})"


# ── vectors ─────────────────────────────────────────────────────────────────────────────────────

def cosine(a: str, b: str) -> str:
    """Cypher for the cosine similarity of two vector expressions on the (1 + cos) / 2 scale, [0, 1]."""
    return f"((1.0 + vector_search.cosine_similarity({a}, {b})) / 2.0)"
