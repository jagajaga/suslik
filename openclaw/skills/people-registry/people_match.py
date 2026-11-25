# SPDX-License-Identifier: AGPL-3.0-only
"""Suggest merges between people that share no identifier (those already merged automatically).

Rules, strongest first (a first name alone never suggests anything):
  full_name   same folded full name (2+ words, any script/order)                        0.95
  alias_full  one person's full alias equals the other's full name                     0.90
  given_name  same surname + first names this registry already knows as one person's   0.80
              names (some person goes by both: learned from the aliases, not a list)
  spelling    the same full name up to a couple of letters (Samborsky / Samborskiy)    0.75
"""
import difflib
import itertools
import json
import time
from collections import defaultdict

import people_names as N

RULE_SCORE = {"full_name": 0.95, "alias_full": 0.90, "given_name": 0.80, "spelling": 0.75}
MAX_GROUP = 6          # people shown in one question
REASK_DAYS = 7         # an unanswered question comes back after a week
GIVEN_SUPPORT = 2      # people who go by both first names before the pair counts as one name
SPELLING_EDITS = 2     # letter edits over the whole full name for the spelling rule
SPELLING_RATIO = 0.75  # and each word at least this similar


def _full(names: list[str]) -> list[str]:
    return [n for n in names if len(N.tokens(n)) >= 2]


def given_pairs(names: dict[str, list[str]]) -> set[tuple[str, str]]:
    """First names that belong together, learned from the registry: pairs of folded words that are
    both a one-word alias or the first word of a full alias of the same person, in GIVEN_SUPPORT people."""
    support: dict[tuple[str, str], int] = defaultdict(int)
    for ns in names.values():
        given = set()
        for n in ns:
            t = N.tokens(n)
            if len(t) == 1:
                given.add(N.fold(t[0]))
            elif t:
                given.update({N.fold(t[0]), N.fold(t[-1])} if len(t) == 2 else {N.fold(t[0])})
        for a, b in itertools.combinations(sorted(g for g in given if g), 2):
            support[(a, b)] += 1
    return {p for p, n in support.items() if n >= GIVEN_SUPPORT}


def same_spelling(a: str, b: str) -> bool:
    """Two full names that differ by at most SPELLING_EDITS letters (words matched in any order)."""
    ta, tb = [N.fold(t) for t in N.tokens(a)], [N.fold(t) for t in N.tokens(b)]
    if len(ta) != len(tb) or len(ta) < 2 or sorted(ta) == sorted(tb):
        return False
    for perm in itertools.permutations(tb):
        if sum(N.edits(x, y) for x, y in zip(ta, perm)) <= SPELLING_EDITS and \
                all(difflib.SequenceMatcher(None, x, y).ratio() >= SPELLING_RATIO for x, y in zip(ta, perm)):
            return True
    return False


def suggest(reg, now: float | None = None) -> int:
    """Refresh pending candidates. Returns how many new ones were added."""
    people = {r["id"]: r for r in reg.db.execute("SELECT * FROM person WHERE status='active'")}
    names = defaultdict(list)
    for r in reg.db.execute("SELECT person_id, text FROM alias"):
        if r["person_id"] in people:
            names[r["person_id"]].append(r["text"])
    given = given_pairs(names)
    by_key, by_last, by_initials = defaultdict(set), defaultdict(set), defaultdict(set)
    for pid, ns in names.items():
        for n in _full(ns):
            t = N.tokens(n)
            by_key[N.key(n)].add(pid)
            by_initials[tuple(sorted(N.fold(w)[:1] for w in t))].add((pid, n))
            for surname in (t[-1], t[0]):
                by_last[N.fold(surname)].add((pid, n))
    pairs: dict[tuple[str, str], tuple[str, str]] = {}

    def add(a, b, rule, why):
        if a == b:
            return
        k = tuple(sorted((a, b)))
        if k not in pairs or RULE_SCORE[rule] > RULE_SCORE[pairs[k][0]]:
            pairs[k] = (rule, why)

    for k, pids in by_key.items():
        for a in pids:
            for b in pids:
                add(a, b, "full_name", k)
    for pid, ns in names.items():
        for n in _full(ns):
            for other in by_key.get(N.key(n), ()):
                if n not in names[other]:
                    add(pid, other, "alias_full", n)
    for entries in by_initials.values():
        entries = sorted(entries)
        if len(entries) > 400:
            continue  # bound the work; such a block is checked by its surnames below
        for i, (a, na) in enumerate(entries):
            for b, nb in entries[i + 1:]:
                if a != b and same_spelling(na, nb):
                    add(a, b, "spelling", f"{na} ~ {nb}")
    for surname, entries in by_last.items():
        entries = list(entries)
        if len(entries) > 40:
            continue  # very common surname: too many pairs to be useful
        for i, (a, na) in enumerate(entries):
            for b, nb in entries[i + 1:]:
                ta, tb = N.tokens(na), N.tokens(nb)
                fa = ta[0] if N.fold(ta[-1]) == surname else ta[-1]
                fb = tb[0] if N.fold(tb[-1]) == surname else tb[-1]
                fa, fb = N.fold(fa), N.fold(fb)
                if fa == fb or tuple(sorted((fa, fb))) in given:
                    add(a, b, "given_name", f"{na} ~ {nb}")
                elif a != b and same_spelling(na, nb):
                    add(a, b, "spelling", f"{na} ~ {nb}")
    added = 0
    now = now or time.time()
    for (a, b), (rule, why) in pairs.items():
        if reg.is_not_same(a, b) or people[a]["is_owner"] and people[b]["is_owner"]:
            continue
        cur = reg.db.execute("INSERT OR IGNORE INTO candidate(a, b, score, rule, evidence, created_at) VALUES (?,?,?,?,?,?)",
                             (a, b, RULE_SCORE[rule], rule, json.dumps({"why": why}, ensure_ascii=False), now))
        added += cur.rowcount
    return added


def next_questions(reg, n: int) -> list:
    return reg.db.execute("SELECT * FROM candidate WHERE state='pending' ORDER BY score DESC, id LIMIT ?", (n,)).fetchall()


def decide(reg, cid: int, answer: str) -> str:
    """answer: same | different | skip. Returns the resulting person id (or '')."""
    c = reg.db.execute("SELECT * FROM candidate WHERE id=?", (cid,)).fetchone()
    if c is None:
        raise KeyError(cid)
    now = time.time()
    if answer == "same":
        pid = reg.merge(c["a"], c["b"], reason=f"candidate {cid}")
        reg.db.execute("UPDATE candidate SET state='accepted', decided_at=? WHERE id=?", (now, cid))
        return pid
    if answer == "different":
        reg.mark_not_same(c["a"], c["b"])
        return ""
    reg.db.execute("UPDATE candidate SET state='skipped', decided_at=? WHERE id=?", (now, cid))
    return ""


def accept_rule(reg, rule: str) -> int:
    """Bulk 'yes' for one rule (e.g. every exact full-name match)."""
    rows = reg.db.execute("SELECT id FROM candidate WHERE state='pending' AND rule=?", (rule,)).fetchall()
    for r in rows:
        decide(reg, r["id"], "same")
    return len(rows)


# ---------------------------------------------------------------- questions (what the owner is asked)
def groups(reg, n: int, now: float | None = None) -> list[dict]:
    """Pending candidates clustered into "are these the same person?" groups, strongest first.
    One group per cluster, so A~B, B~C, A~C is asked once, not three times."""
    cutoff = (now or time.time()) - REASK_DAYS * 86400
    rows = reg.db.execute("SELECT * FROM candidate WHERE state='pending' AND (asked_at IS NULL OR asked_at < ?) "
                          "ORDER BY score DESC, id", (cutoff,)).fetchall()
    parent: dict[str, str] = {}

    def root(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in rows:
        parent[root(r["a"])] = root(r["b"])
    out: dict[str, dict] = {}
    for r in rows:  # score order: the first pairs of a cluster are its strongest
        g = out.setdefault(root(r["a"]), {"members": [], "cids": [], "score": r["score"], "rule": r["rule"]})
        new = [m for m in (r["a"], r["b"]) if m not in g["members"]]
        if len(g["members"]) + len(new) > MAX_GROUP:
            continue
        g["members"] += new
        g["cids"].append(r["id"])
    return sorted(out.values(), key=lambda g: -g["score"])[:n]


def ask(reg, n: int, now: float | None = None) -> list[dict]:
    """Record up to n questions as asked; returns them with their ids."""
    now = now or time.time()
    qs = groups(reg, n, now)
    for g in qs:
        cur = reg.db.execute("INSERT INTO question(members, cids, asked_at) VALUES (?,?,?)",
                             (json.dumps(g["members"]), json.dumps(g["cids"]), now))
        g["id"] = cur.lastrowid
        reg.db.executemany("UPDATE candidate SET asked_at=? WHERE id=?", [(now, c) for c in g["cids"]])
    return qs


def answer(reg, qid: int, verdict: str, picks: list[int] | None = None) -> str:
    """verdict same|different|skip for question qid. picks (0-based) = only those members are one person
    (the rest are someone else). Returns the merged person id for 'same', else ''."""
    q = reg.db.execute("SELECT * FROM question WHERE id=?", (qid,)).fetchone()
    if q is None:
        raise KeyError(f"q{qid}")
    result = answer_members(reg, json.loads(q["members"]), verdict, picks, reason=f"question {qid}")
    reg.db.execute("UPDATE question SET answered_at=?, answer=? WHERE id=?",
                   (time.time(), verdict + (" " + ",".join(map(str, picks)) if picks else ""), qid))
    return result


def answer_members(reg, members: list[str], verdict: str, picks: list[int] | None = None, reason: str = "user") -> str:
    """The same decision for any list of people (the app answers groups without a recorded question)."""
    now = time.time()
    result = ""
    if verdict == "same":
        chosen = [members[i] for i in picks] if picks else members
        result = reg.resolve(chosen[0])
        for m in chosen[1:]:
            result = reg.merge(m, result, reason=reason)
        for m in members:
            if m not in chosen and reg.resolve(m) != reg.resolve(result):
                reg.mark_not_same(m, result)
    elif verdict == "different":
        chosen = [members[i] for i in picks] if picks else members
        for i, a in enumerate(chosen):
            for b in (members if picks else chosen[i + 1:]):
                if reg.resolve(a) != reg.resolve(b):
                    reg.mark_not_same(a, b)
    elif verdict == "skip":
        ids = [reg.resolve(m) for m in members]
        marks = ",".join("?" * len(ids))
        reg.db.execute(f"UPDATE candidate SET state='skipped', decided_at=? WHERE state='pending' AND a IN ({marks}) AND b IN ({marks})",
                       (now, *ids, *ids))
    else:
        raise ValueError(verdict)
    return result
