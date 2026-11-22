# SPDX-License-Identifier: AGPL-3.0-only
"""Rewrite the Neo4j-only constructs graphiti-core 0.28.2 emits outside of search into Memgraph Cypher.

Search (full-text, similarity) does not come through here: MemgraphSearchInterface implements it.
What is left are writes and a few lookups:

  vector.similarity.cosine(a, b)        Neo4j returns (1 + cos) / 2 in [0, 1]; Memgraph's
                                        vector_search.cosine_similarity returns cos in [-1, 1].
                                        Rewritten to the same [0, 1] scale, so Graphiti's
                                        min_score thresholds keep their meaning.
  CALL db.create.set{Node,Relationship}VectorProperty(x, "p", v)
                                        -> SET x.p = v (the vector index picks it up)
  SET n:$(expr)                         Memgraph has no dynamic labels. Dropped: every entity in
                                        this graph is plain :Entity, and the labels stay in the
                                        `labels` property Graphiti writes anyway.
  CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF $batch_size ROWS
                                        Neo4j 5 batching; Memgraph has no CALL ... IN TRANSACTIONS.
                                        -> DETACH DELETE n, in one transaction (deletes are per
                                        episode or per namespace here: small).
  db.index.fulltext.query*              only in Graphiti's own search code, which the search
                                        interface replaces; left here as a loud failure.

FORBIDDEN lists what must never reach Memgraph; `check()` raises if a rewrite missed something,
so a new construct in a Graphiti upgrade fails loudly instead of silently returning nothing.
"""
from __future__ import annotations

import re

_SET_VECTOR = re.compile(
    r'CALL\s+db\.create\.set(?:Node|Relationship)VectorProperty\(\s*(\w+)\s*,\s*"(\w+)"\s*,\s*([\w.$]+)\s*\)')
_DYNAMIC_LABELS = re.compile(r'SET\s+\w+\s*:\s*\$\([^)]*\)')
_IN_TRANSACTIONS = re.compile(
    r"CALL\s*\(\s*(\w+)\s*\)\s*\{\s*DETACH\s+DELETE\s+\1\s*\}\s*IN\s+TRANSACTIONS\s+OF\s+\$\w+\s+ROWS")
_COSINE = "vector.similarity.cosine("

FORBIDDEN = ("db.create.set", "db.index.fulltext", "vector.similarity.", ":$(", "IN TRANSACTIONS")


class UnsupportedQuery(RuntimeError):
    """A Neo4j-only construct reached the Memgraph driver without a rewrite."""


def _rewrite_cosine(q: str) -> str:
    """vector.similarity.cosine(a, b) -> ((1.0 + vector_search.cosine_similarity(a, b)) / 2.0).

    Arguments may contain nested parentheses, so the closing one is found by counting."""
    out, i = [], 0
    while True:
        j = q.find(_COSINE, i)
        if j < 0:
            out.append(q[i:])
            return "".join(out)
        out.append(q[i:j])
        k, depth = j + len(_COSINE), 1
        while k < len(q) and depth:
            depth += {"(": 1, ")": -1}.get(q[k], 0)
            k += 1
        if depth:
            raise UnsupportedQuery("unbalanced vector.similarity.cosine(")
        args = q[j + len(_COSINE):k - 1]
        out.append(f"((1.0 + vector_search.cosine_similarity({args})) / 2.0)")
        i = k


def rewrite(q: str) -> str:
    if "db.create.set" in q:
        q = _SET_VECTOR.sub(lambda m: f"SET {m.group(1)}.{m.group(2)} = {m.group(3)}", q)
    if ":$(" in q:
        q = _DYNAMIC_LABELS.sub("", q)
    if _COSINE in q:
        q = _rewrite_cosine(q)
    if "IN TRANSACTIONS" in q:
        q = _IN_TRANSACTIONS.sub(lambda m: f"DETACH DELETE {m.group(1)}", q)
    return q


def check(q: str) -> str:
    for token in FORBIDDEN:
        if token in q:
            raise UnsupportedQuery(f"Neo4j-only construct {token!r} reached Memgraph:\n{q}")
    return q


def translate(q: str) -> str:
    return check(rewrite(q))
