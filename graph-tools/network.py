# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's network of PEOPLE, and the few graph algorithms the bot uses on it.

Why a person graph at all: the knowledge graph is split per source (anti-fusion), so it has no edge
between namespaces, and the same human is a different :Entity in every chat. Run on that graph, a
global PageRank only counts facts and a global Louvain only finds the namespaces again (measured:
about one community per namespace). People become comparable only once their entities are joined
by the registry's `person_id`, which Cypher cannot traverse. So graph-tools reads a few aggregates
(engine.Engine._person_graph) and builds the graph here: one node per registry person, one weighted
edge per pair that the graph connects, remembering in which namespaces and how.

It is small (hundreds of people, a few thousand edges), so the algorithms are plain Python:
measured they take milliseconds, the Cypher behind them a few hundred ms, and they need no MAGE.

Edge kinds (`ctx` keeps which ones produced an edge, with the namespace, for the evidence lines):
  fact     a RELATES_TO fact between an entity of A and an entity of B (any namespace)
  mention  B appears in A's OWN namespace (A's Telegram chat or email thread): A talks about B
  group    both appear in the same group chat (weight shared out by the group's size)
  meeting  both are named in the same recorded meeting

Stdlib only; no I/O: everything here is unit-tested without a database.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque

FACT, MENTION, GROUP, MEETING = "fact", "mention", "group", "meeting"


def _key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


class PersonGraph:
    """Undirected, weighted graph of person ids. `ctx[(a, b)]` counts (kind, namespace) pairs."""

    def __init__(self):
        self.w: dict[tuple[str, str], float] = defaultdict(float)
        self.ctx: dict[tuple[str, str], Counter] = defaultdict(Counter)
        self.adj: dict[str, set[str]] = defaultdict(set)

    def add(self, a: str, b: str, weight: float, kind: str, ns: str = "", count: int = 1) -> None:
        """One tie of `kind` in namespace `ns`; `count` is what describe_tie reports (facts, meetings)."""
        if not a or not b or a == b or weight <= 0:
            return
        k = _key(a, b)
        self.w[k] += weight
        self.ctx[k][(kind, ns)] += count
        self.adj[a].add(b)
        self.adj[b].add(a)

    def add_group(self, members, kind: str, ns: str, max_size: int = 40) -> None:
        """Everyone in a group chat / meeting with everyone else. A big group says little about any
        one pair, so each pair gets 1 / (size - 1); groups larger than max_size are skipped (a
        broadcast channel is not a circle of friends)."""
        ms = sorted(set(m for m in members if m))
        if len(ms) < 2 or len(ms) > max_size:
            return
        share = 1.0 / (len(ms) - 1)
        for i, a in enumerate(ms):
            for b in ms[i + 1:]:
                self.add(a, b, share, kind, ns)

    # ── views ───────────────────────────────────────────────────────────────────────────────────
    @property
    def nodes(self) -> set[str]:
        return {n for n, nb in self.adj.items() if nb}

    def weight(self, a: str, b: str) -> float:
        return self.w.get(_key(a, b), 0.0)

    def neighbours(self, n: str) -> set[str]:
        return set(self.adj.get(n, ()))

    def without(self, drop) -> "PersonGraph":
        """A copy without the given nodes (the owner, the assistant) and their edges."""
        drop = set(drop)
        g = PersonGraph()
        for (a, b), w in self.w.items():
            if a in drop or b in drop:
                continue
            g.w[(a, b)] = w
            g.ctx[(a, b)] = Counter(self.ctx[(a, b)])
            g.adj[a].add(b)
            g.adj[b].add(a)
        return g

    def weighted_adj(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = defaultdict(dict)
        for (a, b), w in self.w.items():
            out[a][b] = w
            out[b][a] = w
        return out

    def strength(self, n: str) -> float:
        return sum(self.weight(n, m) for m in self.adj.get(n, ()))


# ── building it from the graph's aggregates ─────────────────────────────────────────────────────

def build(facts, presence, meetings, ns_owner, skip_ns=()) -> tuple[PersonGraph, dict]:
    """The person graph from three aggregate result sets (engine.Engine._NET_QUERIES):

    facts     [{a, b, g, n}]   n RELATES_TO facts between an entity of a and one of b, in namespace g
    presence  [{p, g, deg}]    person p has an entity in namespace g with deg facts
    meetings  [{m, ps}]        the people named in one recorded meeting
    ns_owner  namespace -> the person whose OWN namespace it is (their chat / email thread), or None
    skip_ns   namespaces that say nothing about the people in them (the assistant's own chat)

    Returns (graph, presence map {person: {namespace: facts}})."""
    skip_ns = set(skip_ns)
    g = PersonGraph()
    where: dict[str, dict[str, int]] = defaultdict(dict)
    for r in facts:
        if r["g"] not in skip_ns:
            g.add(r["a"], r["b"], r["n"], FACT, r["g"], count=r["n"])
    groups: dict[str, set] = defaultdict(set)
    owners: dict[str, str | None] = {}
    for r in presence:
        p, ns = r["p"], r["g"]
        if ns in skip_ns:
            continue
        where[p][ns] = where[p].get(ns, 0) + (r.get("deg") or 0)
        if ns not in owners:
            owners[ns] = ns_owner(ns)
        if owners[ns] and owners[ns] != p:
            g.add(owners[ns], p, max(1, r.get("deg") or 0), MENTION, ns)
        if ns.startswith("tgchat_"):
            groups[ns].add(p)
    for ns in sorted(groups):
        g.add_group(groups[ns], GROUP, ns)
    for r in meetings:
        g.add_group(r["ps"], MEETING, "meetings")
    return g, dict(where)


_KIND_ORDER = {FACT: 0, MENTION: 1, MEETING: 2, GROUP: 3}


def best_contexts(ctx: Counter, limit: int = 3) -> list[tuple[str, str, int]]:
    """A tie's (kind, namespace, count), most telling first: facts, then mentions, meetings, groups."""
    return sorted(((k, ns, c) for (k, ns), c in ctx.items()),
                  key=lambda t: (_KIND_ORDER.get(t[0], 9), -t[2], t[1]))[:limit]


def describe_tie(ctx: Counter, label, limit: int = 3) -> str:
    """'3 facts in Anna's chat; both in group Northwind; 2 meetings' — label(namespace) names a place."""
    parts = []
    for kind, ns, c in best_contexts(ctx, limit):
        if kind == FACT:
            parts.append(f"{c} fact{'s' if c != 1 else ''} in {label(ns)}" if c > 1 else f"a fact in {label(ns)}")
        elif kind == MENTION:
            parts.append(f"mentioned in {label(ns)}")
        elif kind == MEETING:
            parts.append(f"{c} meeting{'s' if c != 1 else ''} together" if c > 1 else "a meeting together")
        elif kind == GROUP:
            parts.append(f"both in {label(ns)}")
    return "; ".join(parts)


# ── shortest paths ──────────────────────────────────────────────────────────────────────────────

def shortest_path(g: PersonGraph, src: str, dst: str, avoid=(), max_hops: int = 4) -> list[str] | None:
    """Fewest hops from src to dst, the strongest edges first among equally short paths. None if
    there is none within max_hops. `avoid`: nodes never used as an intermediate hop."""
    if src == dst:
        return [src]
    avoid = set(avoid) - {src, dst}
    prev: dict[str, str | None] = {src: None}
    frontier = [src]
    for _ in range(max_hops):
        nxt = []
        for u in frontier:
            # stronger ties explored first, so the first path found prefers them; ties by id (stable)
            for v in sorted(g.adj.get(u, ()), key=lambda v: (-g.weight(u, v), v)):
                if v in prev or (v in avoid):
                    continue
                prev[v] = u
                if v == dst:
                    path = [v]
                    while prev[path[-1]] is not None:
                        path.append(prev[path[-1]])
                    return path[::-1]
                nxt.append(v)
        frontier = nxt
        if not frontier:
            break
    return None


def mutual(g: PersonGraph, a: str, b: str, exclude=()) -> list[tuple[str, float]]:
    """People linked to both a and b, strongest first (by the weaker of the two ties)."""
    exclude = set(exclude) | {a, b}
    common = (g.neighbours(a) & g.neighbours(b)) - exclude
    return sorted(((m, min(g.weight(a, m), g.weight(b, m))) for m in common), key=lambda t: (-t[1], t[0]))


# ── centrality ──────────────────────────────────────────────────────────────────────────────────

def betweenness(g: PersonGraph, normalized: bool = True) -> dict[str, float]:
    """Brandes' betweenness, unweighted, undirected: how often a person sits on the shortest path
    between two others. On the owner-less graph that is "who bridges my circles"."""
    nodes = sorted(g.nodes)
    bc = dict.fromkeys(nodes, 0.0)
    for s in nodes:
        stack, pred = [], defaultdict(list)
        sigma = dict.fromkeys(nodes, 0.0)
        dist = dict.fromkeys(nodes, -1)
        sigma[s], dist[s] = 1.0, 0
        q = deque([s])
        while q:
            v = q.popleft()
            stack.append(v)
            for w in g.adj[v]:
                if dist[w] < 0:
                    dist[w] = dist[v] + 1
                    q.append(w)
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)
        delta = dict.fromkeys(nodes, 0.0)
        while stack:
            w = stack.pop()
            for v in pred[w]:
                delta[v] += sigma[v] / sigma[w] * (1 + delta[w])
            if w != s:
                bc[w] += delta[w]
    n = len(nodes)
    for v in bc:
        bc[v] /= 2.0                                   # undirected: each pair counted twice
        if normalized and n > 2:
            bc[v] /= (n - 1) * (n - 2) / 2.0
    return bc


# ── communities (Louvain) ───────────────────────────────────────────────────────────────────────

def _one_level(adj: dict, loops: dict, resolution: float) -> tuple[dict, bool]:
    nodes = sorted(adj)
    k = {n: sum(adj[n].values()) + 2 * loops.get(n, 0.0) for n in nodes}
    m2 = sum(k.values())
    if m2 == 0:
        return {n: n for n in nodes}, False
    comm = {n: n for n in nodes}
    tot = dict(k)
    moved_any, moved = False, True
    while moved:
        moved = False
        for i in nodes:
            ci = comm[i]
            links: dict = defaultdict(float)
            for j, w in adj[i].items():
                links[comm[j]] += w
            tot[ci] -= k[i]
            best, best_gain = ci, links.get(ci, 0.0) - resolution * tot[ci] * k[i] / m2
            for c in sorted(links):
                gain = links[c] - resolution * tot[c] * k[i] / m2
                if gain > best_gain + 1e-12:
                    best, best_gain = c, gain
            tot[best] += k[i]
            if best != ci:
                comm[i] = best
                moved = moved_any = True
    return comm, moved_any


def louvain(g: PersonGraph, resolution: float = 1.0) -> list[set[str]]:
    """Louvain communities (Blondel et al. 2008), deterministic (nodes visited in sorted order).
    Returned largest first; every node of g is in exactly one."""
    adj = {n: dict(nb) for n, nb in g.weighted_adj().items()}
    loops: dict = {}
    member = {n: n for n in adj}                       # original node -> current super-node
    while True:
        comm, moved = _one_level(adj, loops, resolution)
        if not moved:
            break
        member = {n: comm[c] for n, c in member.items()}
        new_adj: dict = defaultdict(lambda: defaultdict(float))
        new_loops: dict = defaultdict(float)
        for n, c in comm.items():
            new_loops[c] += loops.get(n, 0.0)
            new_adj[c]                                  # keep isolated super-nodes
            for m, w in adj[n].items():
                cm = comm[m]
                if cm == c:
                    if n < m:
                        new_loops[c] += w
                else:
                    new_adj[c][cm] += w
        adj = {c: dict(nb) for c, nb in new_adj.items()}
        loops = dict(new_loops)
    groups: dict = defaultdict(set)
    for n, c in member.items():
        groups[c].add(n)
    return sorted(groups.values(), key=lambda s: (-len(s), sorted(s)[0]))


def modularity(g: PersonGraph, communities, resolution: float = 1.0) -> float:
    m = sum(g.w.values())
    if m == 0:
        return 0.0
    which = {n: i for i, c in enumerate(communities) for n in c}
    inside, tot = defaultdict(float), defaultdict(float)
    for (a, b), w in g.w.items():
        tot[which[a]] += w
        tot[which[b]] += w
        if which[a] == which[b]:
            inside[which[a]] += w
    return sum(inside[c] / m - resolution * (tot[c] / (2 * m)) ** 2 for c in tot)
