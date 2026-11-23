# SPDX-License-Identifier: AGPL-3.0-only
"""Test stand-in for the bot's people_match: pending candidates clustered into groups."""
import time


def groups(reg, n, now=None):
    rows = reg.db.execute("SELECT * FROM candidate WHERE state='pending' ORDER BY score DESC, id").fetchall()
    parent = {}

    def root(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x

    for r in rows:
        parent[root(r["a"])] = root(r["b"])
    out = {}
    for r in rows:
        g = out.setdefault(root(r["a"]), {"members": [], "cids": [], "score": r["score"], "rule": r["rule"]})
        g["members"] += [m for m in (r["a"], r["b"]) if m not in g["members"]]
        g["cids"].append(r["id"])
    return sorted(out.values(), key=lambda g: -g["score"])[:n]


def answer_members(reg, members, verdict, picks=None, reason="user"):
    chosen = [members[i] for i in picks] if picks else members
    if verdict == "same":
        result = reg.resolve(chosen[0])
        for m in chosen[1:]:
            result = reg.merge(m, result, reason=reason)
        for m in members:
            if m not in chosen and reg.resolve(m) != reg.resolve(result):
                reg.mark_not_same(m, result)
        return result
    if verdict == "different":
        for i, a in enumerate(chosen):
            for b in (members if picks else chosen[i + 1:]):
                if reg.resolve(a) != reg.resolve(b):
                    reg.mark_not_same(a, b)
        return ""
    if verdict == "skip":
        ids = [reg.resolve(m) for m in members]
        marks = ",".join("?" * len(ids))
        reg.db.execute(f"UPDATE candidate SET state='skipped', decided_at=? WHERE state='pending' AND a IN ({marks}) AND b IN ({marks})",
                       (time.time(), *ids, *ids))
        return ""
    raise ValueError(verdict)
