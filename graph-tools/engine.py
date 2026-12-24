# SPDX-License-Identifier: AGPL-3.0-only
"""Roster-grounded graph retrieval engine over the grounded Graphiti graph (Memgraph).

This is the STRUCTURAL layer the bot's flat `graphiti__search_memory_facts` lacks. graphiti gives
fuzzy SEMANTIC recall; this gives what semantics can't: grounding every result against the user's REAL
contacts (the curated roster), traversing RELATIONSHIPS between two entities, projecting a person's
profile with temporal awareness, and labelling every fact with WHOSE chat it came from. Combined with
graphiti's semantic search by the `advise`/`people` skills, this is the graph-RAG brain.

Key idea (why it isn't a per-query костыль): nothing here is place- or topic-specific. The roster is the
user's real contacts; grounding candidate entities against it makes noise (a Ferrari «Berlinetta», a
channel, a one-off mention) self-filter for ANY query. `people_for(X)` works for any X; `relationship`
for any pair; `about` for any contact. The reasoning lives in the LLM skill on top; this returns clean,
cited evidence.

Stdlib + the Bolt driver (the `neo4j` package) only. Read-only. Recall uses the full-text index
edge_name_and_fact — ranked + tokenised, far better than CONTAINS — unioned with a substring scan.
Memgraph's Cypher specifics live in config/graph_backend.py.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

from neo4j import GraphDatabase

import fact_scores
import graph_view as _gv
import network as _nw
import people_link as _pl

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
import graph_backend as gb  # noqa: E402  (Memgraph specifics)

# Graph entity names that ARE the owner (config/instance.env OWNER_GRAPH_FORMS).
OWNER_FORMS = {f.lower() for f in settings.get_list("OWNER_GRAPH_FORMS")}
SELF_NAME = os.environ.get("FEEDER_SELF_NAME") or settings.get("OWNER_NAME")
GROUNDED_PREFIXES = ("tg_", "tgchat_")

# The assistant's OWN chat namespaces. Facts extracted here are frequently the bot's own prior output:
# it summarises, infers and generates task lists, and the user pastes that output back into chats. The
# corpus cannot tell them from primary evidence, so retrieved unlabelled they let the bot cite ITSELF
# and launder an old guess into a "fact" — with a real ⟦id⟧ citation. Seen in practice: a generated
# task table marking an order "✅ РЕШЕНО" became an immutable episode and was falsified by a new order
# two weeks later.
#
# LABELLED, not dropped: the user's OWN messages live in this chat too (it is where he states goals and
# constraints), and extraction does not record who spoke. Dropping the namespace would destroy real
# evidence to remove derived evidence. A true authorship axis belongs at ingest and is forward-only;
# this is the read-time mitigation that stops the amplification now.
# Which namespaces: config/rules/own_chat.json (graph_namespaces — tg_<the bot's Telegram id>), or
# GRAPH_TOOLS_ASSISTANT_NS for one run.
ASSISTANT_NAMESPACES = {
    ns.strip() for ns in (
        os.environ["GRAPH_TOOLS_ASSISTANT_NS"].split(",") if "GRAPH_TOOLS_ASSISTANT_NS" in os.environ
        else settings.rules("own_chat").get("graph_namespaces", [])) if ns.strip()
}
_ASSISTANT_LABEL = ("the assistant's OWN chat ⚠ NOT primary evidence — may be this bot's prior output; "
                    "re-derive from the original source before relying on it")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


_CITE_LEN = 12


def _cite(uuid: str) -> str:
    """Return the citation token '  ⟦<id>⟧' for an edge uuid (12-char prefix).

    Was 8 chars, which collided: prefixes collided in a large graph. Since
    `verify()` matches with `STARTS WITH … LIMIT 1`, a collided ref silently validated against the
    WRONG edge — a hole in the anti-hallucination gate. 12 chars makes collision negligible at this
    scale. Display-only: no re-extraction, and `verify` stays prefix-based so older 8-char refs still
    resolve (they just may be ambiguous — which is exactly what widening prevents going forward).

    Returns an empty string when uuid is absent so callers don't need to guard.
    """
    uid = (uuid or "")[:_CITE_LEN]
    return f"  ⟦{uid}⟧" if uid else ""


# ── dense re-rank helpers (GRAPH_TOOLS_RERANK, default OFF) ────────────────────

def _should_rerank() -> bool:
    """True only when GRAPH_TOOLS_RERANK=1 (or 'true')."""
    return os.environ.get("GRAPH_TOOLS_RERANK", "0").lower().strip() in ("1", "true", "yes")


# The graph's embedder: the stack's own service (embedder/, voyage-4-nano, 1024 dimensions), the only
# one (graphiti-feeder/embedding.py and graphiti/config.yaml carry the same values). It takes no key (the
# OpenAI client gets a placeholder, never OpenAI's key) and embeds a question with its query prompt.
_EMBEDDER = {"model": "voyage-4-nano", "dimensions": 1024, "base_url": "http://embedder:8000/v1"}


def _embedding_config() -> dict:
    """{'client': OpenAI(...) arguments, 'request': embeddings.create arguments} for the embedder."""
    return {"client": {"api_key": "local", "base_url": _EMBEDDER["base_url"]},
            "request": {"model": _EMBEDDER["model"], "dimensions": _EMBEDDER["dimensions"],
                        "extra_body": {"input_type": "query"}}}


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two equal-length float vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _embed_query(terms: list[str], query: str | None = None) -> list[float] | None:
    """Embed the NL query (or joined terms fallback) with the graph's embedder (_embedding_config).

    When `query` is a non-empty string it is used verbatim — this is the NL question
    and gives a far better semantic signal than keyword terms for re-ranking.
    Falls back to joining `terms` when `query` is absent (backward-compatible).
    Returns None on failure.
    """
    cfg = _embedding_config()
    text = (query.strip() if query and query.strip() else " ".join(t for t in terms if t).strip())
    if not text:
        return None
    try:
        from openai import OpenAI  # type: ignore[import]
        client = OpenAI(**cfg["client"])
        resp = client.embeddings.create(**cfg["request"], input=text)
        return resp.data[0].embedding
    except Exception:
        return None


_FRESHNESS_BONUS = 0.02  # added to cosine score for non-superseded (current) facts


def _rerank_rows(rows: list[dict], terms: list[str], limit: int, query: str | None = None) -> list[dict]:
    """Dense re-rank `rows` by cosine(query_emb, fact_embedding) + freshness bonus; fall through on failure.

    Scoring: score = cosine(query, fact_embedding) + FRESHNESS_BONUS if current (invalid_at IS NULL).
    The freshness bonus breaks ties in favour of current facts, which helps temporal queries where
    multiple semantically similar facts exist but only the non-superseded one is the gold answer.

    `query` is the NL question string.  When provided it is embedded instead of the keyword
    `terms`, yielding a much better semantic match for relationship/temporal queries.

    Rows without a fact_embedding are placed at the end in original order. The result
    is capped to `limit` rows.
    """
    query_emb = _embed_query(terms, query=query)
    if query_emb is None:
        return rows[:limit]
    scored: list[tuple[float, int, dict]] = []
    unembedded: list[dict] = []
    for i, r in enumerate(rows):
        fe = r.get("fact_embedding")
        if fe is None:
            unembedded.append(r)
            continue
        try:
            sim = _cosine(query_emb, list(fe))
        except Exception:
            unembedded.append(r)
            continue
        # Freshness bonus: current facts (invalid_at is None/missing) score slightly higher.
        # NOTE: key is "invalid" (not "invalid_at") because _fact_rows aliases it as
        #   `e.invalid_at AS invalid` — a future refactor must keep that alias.
        is_current = r.get("invalid") is None
        score = sim + (_FRESHNESS_BONUS if is_current else 0.0)
        scored.append((score, i, r))
    scored.sort(key=lambda t: (-t[0], t[1]))
    reranked = [r for _, _, r in scored] + unembedded
    return reranked[:limit]


class Engine:
    def __init__(self, uri: str, user: str, password: str, roster_path: str, self_name: str = SELF_NAME,
                 people=None, people_factory=None):
        self.driver = GraphDatabase.driver(uri, auth=(user, password))
        self.self_name = self_name
        self.roster_path = roster_path
        self._roster_mtime = -1.0
        self.name2uid: dict[str, str] = {}
        self.uid2canon: dict[str, str] = {}
        self.is_group: dict[str, bool] = {}
        self._load_roster(roster_path)
        # People registry (people_link.PeopleLink): ONE identity per person across every namespace.
        # Optional and fail-open — without it every tool behaves exactly as the roster-only engine did.
        self.people = people
        self._people_factory = people_factory
        self._people_tried = 0.0

    def close(self):
        self.driver.close()

    # ── people registry (identity across namespaces) ───────────────────────────────────────────
    _PEOPLE_RETRY_S = 60.0

    def _people(self):
        """The registry link, retrying a missing one at most once a minute (DB may appear later)."""
        pl = getattr(self, "people", None)
        factory = getattr(self, "_people_factory", None)
        if pl is not None or factory is None:
            return pl
        now = time.monotonic()
        if now - getattr(self, "_people_tried", 0.0) < self._PEOPLE_RETRY_S and self._people_tried:
            return None
        self._people_tried = now
        try:
            self.people = factory()
        except Exception:
            self.people = None
        return self.people

    def _resolve(self, query: str):
        """(Person | None, note, disambiguation_text | None). Registry first; Person None and no
        disambiguation means 'not in the registry / registry unavailable': the caller falls back to
        the roster, and `note` may then carry similar-name suggestions to show if that finds nothing."""
        pl = self._people()
        if pl is None:
            return None, "", None
        try:
            res = pl.resolve(query)
        except Exception:                                  # fail open: roster behaviour
            return None, "", None
        if res.ambiguous:
            return None, "", _pl.disambiguation(query, res.candidates)
        if res.person is not None:
            return res.person, _pl.others_note(query, res.others), None
        return None, _pl.suggestions_note(res.suggestions), None

    def person_for_uid(self, uid: str):
        """Registry person for a roster/Telegram uid (context_reflex), or None."""
        pl = self._people()
        if pl is None:
            return None
        try:
            return pl.by_tg(uid)
        except Exception:
            return None

    def registry_mentions(self, text: str, max_people: int = 3) -> list:
        """Registry people named in text by a unique 2+-token name (context_reflex), fail-open."""
        pl = self._people()
        if pl is None:
            return []
        try:
            return pl.mentions(text, max_people=max_people)
        except Exception:
            return []

    def _identify(self, name: str, g: str | None, node_pid: str | None) -> str | None:
        """Group key for an entity in people_for: a registry person id, else 'tg:<uid>' (roster),
        else None (noise). The owner is never a key."""
        n = (name or "").lower().strip()
        if not n or n in OWNER_FORMS:
            return None
        pl = self._people()
        if pl is not None:
            try:
                pid = pl.identify(name, g, node_pid)
                if pid:
                    return None if pl.is_owner(pid) else pid
            except Exception:
                pl = None
        uid = self.match_person(name)
        if uid is None:
            return None
        if pl is not None:
            try:
                p = pl.by_tg(uid)
                if p:
                    return None if p.owner else p.id
            except Exception:
                pass
        return f"tg:{uid}"

    def _person_header(self, p, note: str = "") -> list[str]:
        where = []
        if p.tg:
            where.append("Telegram " + ", ".join(_pl.tg_namespace(u) for u in p.tg))
        if p.emails:
            where.append("emails " + ", ".join(p.emails[:4]) + (" …" if len(p.emails) > 4 else ""))
        out = [f"_(registry person {p.id}" + ("; " + "; ".join(where) if where else "") + ")_"]
        if note:
            out.append(note)
        return out

    # ── roster grounding ────────────────────────────────────────────────────────────────────────
    def reload_if_changed(self):
        """Re-read the roster when the panel rewrites it, so curation sharpens results without a
        restart — the tight feedback loop: better contacts → cleaner grounding."""
        try:
            mtime = os.path.getmtime(self.roster_path)
        except OSError:
            return
        if mtime != self._roster_mtime:
            self._load_roster(self.roster_path)

    def _load_roster(self, path: str):
        try:
            roster = json.load(open(path, encoding="utf-8"))
            self._roster_mtime = os.path.getmtime(path)
        except (OSError, json.JSONDecodeError):
            roster = {}
        self.name2uid, self.uid2canon, self.is_group = {}, {}, {}
        self.group_names: dict[str, str] = {}             # tgchat_<id> -> the group's name
        for uid, e in roster.items():
            if not isinstance(e, dict):
                continue
            self.uid2canon[uid] = e.get("canonical", "") or uid
            self.is_group[uid] = bool(e.get("is_group"))
            if e.get("is_group") and e.get("group_id") and e.get("canonical"):
                self.group_names.setdefault(e["group_id"], e["canonical"])
            for nm in [e.get("canonical", ""), *e.get("aliases", [])]:
                nm = (nm or "").strip()
                if len(nm) >= 3 and not nm.startswith("@"):
                    self.name2uid.setdefault(nm.lower(), uid)

    def match_person(self, entity_name: str, include_groups: bool = False) -> str | None:
        """Resolve a graph entity name to a known contact's user_id, else None. A Ferrari or a one-off
        mention matches nobody, so noise self-filters. Multi-token roster names also match when fully
        contained in a longer entity name (e.g. 'Mikhail Ivanov Berlin')."""
        n = (entity_name or "").lower().strip()
        if not n or n in OWNER_FORMS:
            return None
        uid = self.name2uid.get(n)
        if uid is None:
            toks = set(re.findall(r"[a-zа-яё]+", n))
            for rname, ru in self.name2uid.items():
                rt = rname.split()
                if len(rt) >= 2 and all(t in toks for t in rt):
                    uid = ru
                    break
        if uid is None:
            return None
        if self.is_group.get(uid) and not include_groups:
            return None
        return uid

    def label_ns(self, group_id: str) -> str:
        """Whose chat a fact came from — the perspective.
        tg_<uid>     → that contact's Telegram chat
        tgchat_<id>  → a Telegram group
        gmail_<id>   → an email correspondent
        notes_*      → personal notes namespace
        """
        if not group_id:
            return "?"
        if group_id in ASSISTANT_NAMESPACES:           # checked FIRST: it is also a tg_ namespace
            return _ASSISTANT_LABEL
        if group_id.startswith("tg_"):
            uid = group_id[3:]
            if uid not in self.uid2canon:
                p = self._ns_person(group_id)
                if p is not None:
                    return f"{p.name}'s chat"
            return f"{self.uid2canon.get(uid, uid)}'s chat"
        if group_id.startswith("tgchat_"):
            return f"group {group_id[7:]}"
        if group_id.startswith("gmail_"):
            # Reverse-sanitize the email fragment for readability:
            # gmail_alice_corp_com → "emails: alice_corp_com"
            sanitized = group_id[6:]
            p = self._ns_person(group_id)
            if p is not None:
                return f"emails with {p.name}"
            return f"emails: {sanitized}"
        if group_id.startswith("notes_"):
            return f"notes ({group_id[6:]})"
        return group_id

    def _ns_person(self, group_id: str):
        pl = self._people() if hasattr(self, "_people") else None
        if pl is None:
            return None
        try:
            return pl.owner_of_namespace(group_id)
        except Exception:
            return None

    # ── recall (fulltext, with CONTAINS fallback) ───────────────────────────────────────────────
    # Dates come back as values and are formatted in Python (gb.iso): Memgraph's toString() of a
    # datetime is not the ISO form the readers expect.
    # $emb: a fact's vector (1024 numbers, most of a row's size) only where the re-rank reads it
    _ROW_PROJECTION = (
        "RETURN a.name AS a, b.name AS b, e.fact AS fact, e.group_id AS g, "
        "e.valid_at AS valid, e.invalid_at AS invalid, "
        "coalesce(e.uuid, '') AS uuid, 1.0 AS score, "
        "CASE WHEN $emb THEN e.fact_embedding ELSE null END AS fact_embedding, a.person_id AS a_pid, b.person_id AS b_pid, "
        "e.importance AS importance"
    )

    def _fulltext_rows(self, terms: list[str], limit: int) -> list[dict]:
        call, q = gb.edge_fulltext(terms)                  # Tantivy
        if not q:
            return []
        cypher = call + """
        RETURN startNode(e).name AS a, endNode(e).name AS b, e.fact AS fact, e.group_id AS g,
               e.valid_at AS valid, e.invalid_at AS invalid,
               coalesce(e.uuid, '') AS uuid, score, CASE WHEN $emb THEN e.fact_embedding ELSE null END AS fact_embedding,
               startNode(e).person_id AS a_pid, endNode(e).person_id AS b_pid, e.importance AS importance
        ORDER BY score DESC LIMIT $lim"""
        try:
            with self.driver.session() as s:
                return gb.iso_rows([r.data() for r in s.run(cypher, q=q, lim=limit, emb=_should_rerank())], "valid", "invalid")
        except Exception:                                  # fulltext parse error → scan still runs
            return []

    def _scan_rows(self, terms: list[str], limit: int) -> list[dict]:
        """Substring scan with a LEADING word boundary.

        Why a scan at all: the full-text index does not stem Russian ("Мадрид" won't match "Мадриде") and it
        tokenizes `Musterhof.example` apart — so fulltext misses facts a substring match finds.

        Why a LEADING `\\b` and not a full `\\b…\\b`: a nominative term MUST still match its inflected
        forms (Мадрид → Мадриде), which a trailing boundary would forbid — that is the entire
        point of this path. A leading boundary is enough to stop the real false positives: 'brace'
        no longer matches 'embrace', 'orth' no longer matches 'worth'/'Northern'.

        Split in two because Memgraph's regex has no `(?iU)`, `\\Q…\\E` or Unicode `\\b`: the
        graph returns facts containing a term in any case (gb.lower_contains), and Python keeps those
        where the term starts a word (gb.starts_word), case-insensitively and Unicode-aware, with the
        term taken literally so punctuation (Erika-Mustermann-Weg, Musterhof.example) is not a pattern.
        LIMIT stays in the query (Memgraph only stops scanning at a LIMIT): twice `limit` rows, and
        more only if Python dropped so many that fewer than `limit` remain.
        """
        words = [gb.starts_word(t) for t in terms]
        cy = ("MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) WHERE " + gb.lower_contains("e.fact", "terms") + " "
              + self._ROW_PROJECTION + " LIMIT $cap")
        cap = 2 * limit
        try:
            with self.driver.session() as s:
                while True:
                    got = [r.data() for r in s.run(cy, terms=gb.lower_contains_value(terms), cap=cap,
                                                      emb=_should_rerank())]
                    rows = [r for r in got if any(w.search(r["fact"]) for w in words)][:limit]
                    if len(rows) >= limit or len(got) < cap:
                        break
                    cap *= 4
        except Exception:
            return []
        return gb.iso_rows(rows, "valid", "invalid")

    def _fact_rows(self, terms: list[str], limit: int, past: bool = False, every: bool = False) -> list[dict]:
        """Fulltext UNION scan — never one or the other.

        This used to be `if rows: return rows`, which made the scan a zero-rows-only fallback. That
        silently dropped the facts that matter most: verified live, fulltext 'Musterhof OR Мустерхоф' returns
        6 rows (non-empty → scan skipped) while the scan finds 9 across 4 namespaces — including the
        only `Musterhof.example` facts, which are the sole Trailgear→MUSTERHOF bridge in the graph. A non-empty
        fulltext result does not mean a COMPLETE one.

        More are read than are asked for, and only those worth it are kept (fact_scores.worth_showing); `every`
        keeps the others too, after them, for a count over many facts (people_for).
        """
        terms = [t for t in (terms or []) if t and t.strip()]
        if not terms:
            return []
        pool = max(limit, min(limit * fact_scores.IMPORTANT_POOL, fact_scores.POOL_MAX))
        rows = self._fulltext_rows(terms, pool)            # score-ordered; keep these first
        seen = {r["uuid"] for r in rows if r.get("uuid")}
        for r in self._scan_rows(terms, pool):
            uuid = r.get("uuid")
            if uuid and uuid in seen:
                continue
            if uuid:
                seen.add(uuid)
            rows.append(r)
        return fact_scores.important_first(rows, limit) if every else fact_scores.worth_showing(rows, limit, past)

    # ── tools ───────────────────────────────────────────────────────────────────────────────────
    def people_for(self, terms, limit: int = 15, scan: int = 400) -> str:
        """Known CONTACTS connected to a topic/place, ranked, each with evidence facts. The reasoning
        layer judges the nature of the link (lives there / visits / logistics / declined). `terms` is a
        list — expand synonyms/scripts yourself (e.g. ['Berlin','Берлин'], ['cycling','велоспорт','MTB'])."""
        self.reload_if_changed()
        if isinstance(terms, str):
            terms = [terms]
        rows = self._fact_rows(terms, scan, every=True)
        # Group by ONE identity per person: a registry person id when the registry knows the entity
        # (stored person_id / own-namespace partner / unique full name / roster uid → registry), else
        # the roster uid as before. So «Коля Рига» in his chat and «Nikolai Petrov» in an email
        # thread count as one contact, not two.
        people: dict[str, dict] = defaultdict(lambda: {"facts": [], "fact_uuids": {}, "names": set()})
        for r in rows:
            for nm, npid in ((r["a"], r.get("a_pid")), (r["b"], r.get("b_pid"))):
                key = self._identify(nm, r.get("g"), npid)
                if key:
                    f = _clean(r["fact"])
                    if f and f not in people[key]["facts"]:
                        people[key]["facts"].append(f)
                        people[key]["fact_uuids"][f] = r.get("uuid", "")
                    people[key]["names"].add(nm)
        ranked = sorted(people.items(), key=lambda kv: -len(kv[1]["facts"]))[:limit]
        if not ranked:
            return (f"No known contacts found connected to {terms}. (Try broader/other-language terms, "
                    f"or use graphiti semantic search first to find the right entity names.)")
        out = [f"# Contacts connected to {terms} ({len(ranked)} found; noise auto-filtered against your roster)"]
        for key, d in ranked:
            out.append(f"\n## {self._key_label(key, d['names'])}  ({len(d['facts'])} facts)")
            for f in d["facts"][:6]:
                out.append(f"- {f}{_cite(d['fact_uuids'].get(f, ''))}")
        return "\n".join(out)

    def _key_label(self, key: str, names) -> str:
        if key.startswith("tg:"):
            return self.uid2canon.get(key[3:], sorted(names)[0])
        pl = self._people()
        p = None
        if pl is not None:
            try:
                p = pl.person(key)
            except Exception:
                p = None
        return p.label() if p is not None else f"{sorted(names)[0]} ({key})"

    def relationship(self, a: str, b: str, limit: int = 25) -> str:
        """Facts linking two people/entities, grouped by WHOSE chat they came from (perspective). Use
        for 'what is X to Y' / 'what does X think about Y'. Note: opinions are rarely stated outright —
        report the interactions and be honest about whose vantage they're from."""
        self.reload_if_changed()
        a, b = (a or "").strip(), (b or "").strip()
        if not a or not b:
            # F (over-match): an empty side makes `e.fact CONTAINS ''` true for every fact.
            return "relationship: provide two non-empty names."
        pa, na, da = self._resolve(a)
        pb, nb, db_ = self._resolve(b)
        if da or db_:
            return "\n\n".join(t for t in (da, db_) if t)
        if pa is not None or pb is not None:
            notes = [n for p, n in ((pa, na), (pb, nb)) if p is not None and n]
            return self._relationship_people(a, b, pa, pb, " ".join(notes), limit)
        cypher = """
        MATCH (x:Entity)-[e:RELATES_TO]->(y:Entity)
        WHERE (e.fact CONTAINS $a AND e.fact CONTAINS $b)
        RETURN e.fact AS fact, e.group_id AS g, e.valid_at AS valid,
               e.invalid_at AS invalid, coalesce(e.uuid, '') AS uuid
        LIMIT $lim"""
        with self.driver.session() as s:
            rows = gb.iso_rows([r.data() for r in s.run(cypher, a=a, b=b, lim=limit)], "valid")
        if not rows:
            return (f"No facts directly linking '{a}' and '{b}'. They may not co-occur in any chat, or the "
                    f"names differ in the graph — try graphiti semantic search for the right entity names.")
        by_ns: dict[str, list] = defaultdict(list)
        for r in rows:
            tag = "" if r["invalid"] is None else " (superseded)"
            by_ns[r["g"]].append(_clean(r["fact"]) + tag + _cite(r.get("uuid", "")))
        out = [f"# How '{a}' and '{b}' relate — {len(rows)} facts, grouped by whose chat"]
        for g, facts in sorted(by_ns.items(), key=lambda kv: -len(kv[1])):
            out.append(f"\n## from {self.label_ns(g)} ({len(facts)})")
            for f in facts:
                out.append(f"- {f}")
        return "\n".join(out)

    @staticmethod
    def _side(query: str, p) -> dict:
        """One side of relationship(): an edge is about this side when an endpoint carries their
        person_id, OR the fact text names them (the query as typed, as before, plus every 2+-token
        alias in any script), OR the edge is in their OWN namespace and an endpoint is them by alias
        (the chat partner). A side the registry doesn't know is the typed text only (old behaviour)."""
        if p is None:
            return {"pid": None, "terms": [query], "ns": set(), "names": set()}
        terms = [query] + [t for t in p.multi_aliases if len(t) >= 3 and t != query]
        return {"pid": p.id, "terms": terms, "ns": set(p.namespaces), "names": set(p.names_lower)}

    @staticmethod
    def _side_hit(side: dict, r: dict) -> bool:
        if side["pid"] and side["pid"] in (r.get("xp"), r.get("yp")):
            return True
        fact = r.get("fact") or ""
        if any(t in fact for t in side["terms"]):
            return True
        return r.get("g") in side["ns"] and bool(
            {(r.get("xn") or "").lower(), (r.get("yn") or "").lower()} & side["names"])

    _REL_RET = ("RETURN e.fact AS fact, e.group_id AS g, e.valid_at AS valid, "
                "e.invalid_at AS invalid, coalesce(e.uuid, '') AS uuid, "
                "startNode(e).name AS xn, endNode(e).name AS yn, "
                "startNode(e).person_id AS xp, endNode(e).person_id AS yp, e.importance AS importance")

    def _relationship_people(self, a: str, b: str, pa, pb, note: str, limit: int) -> str:
        """Node-driven for each registry side (indexed: person_id / own-namespace partner), plus the
        old fact-text scan; every candidate is then checked against BOTH sides in Python."""
        sa, sb = self._side(a, pa), self._side(b, pb)
        rows: list[dict] = []
        with self.driver.session() as s:
            for p in (pa, pb):
                if p is None or p.owner:      # the owner is on thousands of nodes: let the other side drive
                    continue
                # gb.lower_in: the name in any case (Memgraph's toLower() folds ASCII only)
                rows += [r.data() for r in s.run(
                    "MATCH (n:Entity) WHERE n.person_id = $pid OR (n.group_id IN $ns AND "
                    + gb.lower_in("n.name", "names") + ") "
                    "MATCH (n)-[e:RELATES_TO]-(:Entity) WITH DISTINCT e " + self._REL_RET,
                    pid=p.id, ns=p.namespaces, names=gb.lower_in_value(p.names_lower))]
            rows += [r.data() for r in s.run(
                "MATCH ()-[e:RELATES_TO]->() WHERE any(t IN $at WHERE e.fact CONTAINS t) "
                "AND any(t IN $bt WHERE e.fact CONTAINS t) " + self._REL_RET + " LIMIT $lim",
                at=sa["terms"], bt=sb["terms"], lim=limit * 4)]
        gb.iso_rows(rows, "valid")
        seen: set = set()
        hits = []
        for r in rows:
            k = r.get("uuid") or id(r)
            if k in seen or not (self._side_hit(sa, r) and self._side_hit(sb, r)):
                continue
            seen.add(k)
            hits.append(r)
        hits = fact_scores.worth_showing(hits, limit, past=True)       # how two people came to know each other
        la = pa.label() if pa is not None else a
        lb = pb.label() if pb is not None else b
        if not hits:
            return (f"No facts directly linking {la} and {lb}. They may not co-occur in any chat, or the "
                    f"names differ in the graph — try graphiti semantic search for the right entity names.")
        by_ns: dict[str, list] = defaultdict(list)
        for r in hits:
            tag = "" if r["invalid"] is None else " (superseded)"
            by_ns[r["g"]].append(_clean(r["fact"]) + tag + _cite(r.get("uuid", "")))
        out = [f"# How {la} and {lb} relate — {len(hits)} facts, grouped by whose chat"]
        if note:
            out.append(note)
        for g, facts in sorted(by_ns.items(), key=lambda kv: -len(kv[1])):
            out.append(f"\n## from {self.label_ns(g)} ({len(facts)})")
            for f in facts:
                out.append(f"- {f}")
        return "\n".join(out)

    def about(self, person: str, limit: int = 30) -> str:
        """A contact's profile: summary + facts from THEIR OWN chat, plus how OTHER chats refer to them,
        separating current facts from superseded ones (temporal). Use for 'what do you know about X'."""
        self.reload_if_changed()
        person = (person or "").strip()
        if not person:
            # F (grounding leak): an empty person makes the xref `a.name CONTAINS ''` match EVERY
            # edge, dumping cross-namespace facts. Refuse instead.
            return "about: provide a non-empty person name."
        p, note, dis = self._resolve(person)
        if dis:
            return dis
        if p is not None:
            return self._about_person(p, note, limit)
        suggestions = note
        uid = self.name2uid.get(person.lower())
        if uid is None:
            uid = self.match_person(person, include_groups=True)
        ns = f"tg_{uid}" if uid else None
        with self.driver.session() as s:
            summary = None
            if ns:
                rec = s.run("MATCH (n:Entity {group_id:$g}) WHERE " + gb.lower_in("n.name", "nm") + " "
                            "RETURN n.summary AS summ LIMIT 1",
                            g=ns, nm=gb.lower_in_value([self.uid2canon.get(uid, person)])).single()
                summary = rec["summ"] if rec else None
            own = []
            if ns:
                own = gb.iso_rows([r.data() for r in s.run(
                    "MATCH (a:Entity {group_id:$g})-[e:RELATES_TO]->(b:Entity {group_id:$g}) "
                    "RETURN e.fact AS fact, e.invalid_at AS invalid, e.valid_at AS valid, "
                    "coalesce(e.uuid, '') AS uuid "
                    "ORDER BY " + fact_scores.LITTLE_LAST + ", e.valid_at DESC LIMIT $lim", g=ns, lim=limit)], "valid")
            xref = [r.data() for r in s.run(
                "MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) "
                "WHERE (a.name CONTAINS $p OR b.name CONTAINS $p) AND e.group_id <> coalesce($ns,'') "
                "RETURN e.fact AS fact, e.group_id AS g, e.invalid_at AS invalid, "
                "coalesce(e.uuid, '') AS uuid LIMIT $lim",
                p=person, ns=ns or "", lim=limit)]
        out = [f"# About {self.uid2canon.get(uid, person) if uid else person}"]
        if uid:
            out.append(f"_(known contact, chat {ns})_")
        if summary:
            out.append(f"\n**Graph summary:** {_clean(summary)}")
        cur = [r for r in own if r["invalid"] is None]
        old = [r for r in own if r["invalid"] is not None]
        if cur:
            out.append("\n## From their own chat — current")
            for r in cur[:limit]:
                out.append(f"- {_clean(r['fact'])}{_cite(r.get('uuid', ''))}")
        if old:
            out.append("\n## From their own chat — earlier/superseded")
            for r in old[:8]:
                out.append(f"- {_clean(r['fact'])}{_cite(r.get('uuid', ''))}")
        if xref:
            out.append("\n## How other chats refer to them")
            for r in xref[:12]:
                tag = "" if r["invalid"] is None else " (superseded)"
                out.append(f"- [{self.label_ns(r['g'])}] {_clean(r['fact'])}{tag}{_cite(r.get('uuid', ''))}")
        if not (summary or cur or old or xref):
            return (f"Nothing found for '{person}'. If they're a known contact the name may differ in the graph."
                    + (f"\n{suggestions}" if suggestions else ""))
        return "\n".join(out)

    # Edges in a person's OWN namespaces: from an entity there, in that entity's namespace. The
    # namespace nodes are matched first and `e.group_id = a.group_id` waits behind a WITH: written
    # as one WHERE, Memgraph 3.14 looks e up in its group_id index by a.group_id before `a` is
    # bound and returns no rows at all (no error). The same holds after a separate MATCH for `a`.
    _OWN_EDGES = ("MATCH (a:Entity) WHERE a.group_id IN $ns WITH a MATCH (a)-[e:RELATES_TO]->(b:Entity) "
                  "WITH a, e, b WHERE e.group_id = a.group_id ")

    def _about_person(self, p, note: str, limit: int) -> str:
        """about() for a registry person: their OWN namespaces (every Telegram chat + every email
        thread) as one profile, plus how every other namespace refers to them — by stored person_id
        or by an exact 2+-token alias (any script). No substring match on a bare first name."""
        ns = p.namespaces
        with self.driver.session() as s:
            summaries = [r.data() for r in s.run(
                "MATCH (n:Entity) WHERE n.group_id IN $ns AND (n.person_id = $pid OR "
                + gb.lower_in("n.name", "names") + ") "
                "RETURN n.group_id AS g, n.summary AS summ", ns=ns, pid=p.id,
                names=gb.lower_in_value(p.names_lower))] if ns else []
            own = gb.iso_rows([r.data() for r in s.run(
                self._OWN_EDGES
                + "RETURN e.fact AS fact, e.group_id AS g, e.invalid_at AS invalid, e.valid_at AS valid, "
                "coalesce(e.uuid, '') AS uuid ORDER BY " + fact_scores.LITTLE_LAST + ", e.valid_at DESC LIMIT $lim", ns=ns, lim=limit)],
                "valid") if ns else []
            xref = [r.data() for r in s.run(
                "MATCH (n:Entity) WHERE (n.person_id = $pid OR " + gb.lower_in("n.name", "multi") + ") "
                "AND NOT n.group_id IN $ns "
                "MATCH (n)-[e:RELATES_TO]-(:Entity) "
                "WITH DISTINCT e RETURN e.fact AS fact, e.group_id AS g, e.invalid_at AS invalid, "
                "coalesce(e.uuid, '') AS uuid ORDER BY " + fact_scores.LITTLE_LAST + " LIMIT $lim", pid=p.id, multi=gb.lower_in_value(p.multi_lower), ns=ns,
                lim=limit)]
        multi_ns = len({r["g"] for r in own}) > 1
        out = [f"# About {p.name}", *self._person_header(p, note)]
        seen_summ = set()
        for r in sorted(summaries, key=lambda r: ns.index(r["g"]) if r["g"] in ns else 99):
            summ = _clean(r.get("summ") or "")
            if summ and summ not in seen_summ and len(seen_summ) < 2:
                seen_summ.add(summ)
                src = f" ({self.label_ns(r['g'])})" if len(ns) > 1 else ""
                out.append(f"\n**Graph summary{src}:** {summ}")

        def line(r):
            src = f"[{self.label_ns(r['g'])}] " if multi_ns else ""
            return f"- {src}{_clean(r['fact'])}{_cite(r.get('uuid', ''))}"
        cur = [r for r in own if r["invalid"] is None]
        old = [r for r in own if r["invalid"] is not None]
        if cur:
            out.append("\n## From their own chats/emails — current")
            out.extend(line(r) for r in cur[:limit])
        if old:
            out.append("\n## From their own chats/emails — earlier/superseded")
            out.extend(line(r) for r in old[:8])
        if xref:
            out.append("\n## How other chats refer to them")
            for r in xref[:12]:
                tag = "" if r["invalid"] is None else " (superseded)"
                out.append(f"- [{self.label_ns(r['g'])}] {_clean(r['fact'])}{tag}{_cite(r.get('uuid', ''))}")
        if not (seen_summ or cur or old or xref):
            return (f"Nothing in the graph yet for {p.label()} (registry: {p.hint()}).\n"
                    + "\n".join(self._person_header(p, note)))
        return "\n".join(out)

    def verify(self, refs: list[str], group_id: str | None = None) -> dict:
        """Check which short fact ids (uuid prefix) are valid in the graph.

        A ref is valid if a RELATES_TO edge whose `uuid` STARTS WITH that ref exists,
        optionally scoped to a group_id namespace. Pure Cypher, no LLM.

        Returns {"valid": [...], "invalid": [...]} — stable order matches input.
        """
        if not refs:
            return {"valid": [], "invalid": []}
        cypher = (
            "MATCH ()-[e:RELATES_TO]->() "
            "WHERE e.uuid STARTS WITH $ref"
            + (" AND e.group_id = $gid" if group_id else "")
            + " RETURN e.uuid AS uuid LIMIT 1"
        )
        valid, invalid = [], []
        with self.driver.session() as s:
            for ref in refs:
                if not ref or len(ref) < 4:
                    invalid.append(ref)
                    continue
                params: dict = {"ref": ref}
                if group_id:
                    params["gid"] = group_id
                row = s.run(cypher, **params).single()
                (valid if row else invalid).append(ref)
        return {"valid": valid, "invalid": invalid}

    def trajectory(self, person: str, kind: str | None = None) -> str:
        """Temporal progression of facts for a person — ordered oldest to newest.

        Resolves the person name via the roster, queries their tg_<uid> namespace,
        returns a dated list where the current fact (invalid_at IS NULL) is marked
        as current and earlier superseded ones are marked '(superseded)'. Use for
        'where is X now?', 'what changed about X?', or any "show me the history" ask.
        """
        self.reload_if_changed()
        p, note, dis = self._resolve((person or "").strip())
        if dis:
            return dis
        if p is not None:
            return self._trajectory_person(p, note, kind)
        uid = self.name2uid.get(person.strip().lower())
        if uid is None:
            uid = self.match_person(person)
        if uid is None:
            return f"'{person}' is not a known contact in the roster." + (f"\n{note}" if note else "")
        ns = f"tg_{uid}"
        canon = self.uid2canon.get(uid, person)

        # Optional kind filter in fact text, case-insensitive (gb.lower_contains)
        kind_filter = " AND " + gb.lower_contains("e.fact", "kind") if kind else ""
        cypher = (
            "MATCH (a:Entity {group_id:$ns})-[e:RELATES_TO]->(b:Entity {group_id:$ns}) "
            "WHERE e.valid_at IS NOT NULL"
            + kind_filter +
            " RETURN e.fact AS fact, e.valid_at AS valid_at, "
            "e.invalid_at AS invalid_at, coalesce(e.uuid,'') AS uuid "
            "ORDER BY e.valid_at ASC"
        )
        params: dict = {"ns": ns}
        if kind:
            params["kind"] = gb.lower_contains_value([kind])
        with self.driver.session() as s:
            rows = gb.iso_rows([r.data() for r in s.run(cypher, **params)], "valid_at", "invalid_at")

        if not rows:
            return f"No temporal facts found for {canon} (namespace {ns})."

        out = [f"# Fact trajectory for {canon}"]
        if kind:
            out[0] += f" (filtered by: {kind})"
        for r in rows:
            date_str = (r["valid_at"] or "")[:10]
            is_current = r["invalid_at"] is None
            tag = " ← current" if is_current else " (superseded)"
            out.append(f"- [{date_str}] {_clean(r['fact'])}{tag}{_cite(r.get('uuid', ''))}")
        return "\n".join(out)

    def _trajectory_person(self, p, note: str, kind: str | None) -> str:
        """trajectory() for a registry person: all their own namespaces, plus facts on entities linked
        to them (person_id) anywhere else — one timeline across every source."""
        kind_filter = " AND " + gb.lower_contains("e.fact", "kind") if kind else ""   # see trajectory()
        ret = (" RETURN e.fact AS fact, e.group_id AS g, e.valid_at AS valid_at, "
               "e.invalid_at AS invalid_at, coalesce(e.uuid,'') AS uuid")
        params: dict = {"ns": p.namespaces, "pid": p.id}
        if kind:
            params["kind"] = gb.lower_contains_value([kind])
        with self.driver.session() as s:
            rows = [r.data() for r in s.run(
                self._OWN_EDGES + "AND e.valid_at IS NOT NULL" + kind_filter + ret, **params)] if p.namespaces else []
            rows += [r.data() for r in s.run(
                "MATCH (n:Entity {person_id: $pid})-[e:RELATES_TO]-(:Entity) WHERE NOT e.group_id IN $ns "
                "AND e.valid_at IS NOT NULL" + kind_filter + " WITH DISTINCT e" + ret, **params)]
        gb.iso_rows(rows, "valid_at", "invalid_at")
        seen, uniq = set(), []
        for r in rows:
            k = r.get("uuid") or id(r)
            if k not in seen:
                seen.add(k)
                uniq.append(r)
        uniq.sort(key=lambda r: r.get("valid_at") or "")
        if not uniq:
            return f"No temporal facts found for {p.label()} (namespaces {', '.join(p.namespaces) or 'none'})."
        own = set(p.namespaces)
        out = [f"# Fact trajectory for {p.name}" + (f" (filtered by: {kind})" if kind else ""),
               *self._person_header(p, note)]
        for r in uniq:
            date_str = (r["valid_at"] or "")[:10]
            tag = " ← current" if r["invalid_at"] is None else " (superseded)"
            src = "" if r.get("g") in own and len(own) == 1 else f"[{self.label_ns(r.get('g'))}] "
            out.append(f"- [{date_str}] {src}{_clean(r['fact'])}{tag}{_cite(r.get('uuid', ''))}")
        return "\n".join(out)

    def staleness(self, days: int = 90) -> str:
        """List roster people whose newest graph fact is older than `days` days.

        Queries every tg_<uid> namespace for MAX(valid_at), compares to now, and
        returns people (with their last-seen date) who haven't had a new fact in
        over `days` days. Use for 'what's gone quiet?', 'who don't we know much
        about lately?', 'what's missing from the graph?'.
        """
        self.reload_if_changed()
        cypher = """
        MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity)
        WHERE e.group_id STARTS WITH 'tg_' AND e.valid_at IS NOT NULL
          AND e.consolidated_into IS NULL
        RETURN e.group_id AS ns, max(e.valid_at) AS newest
        """
        with self.driver.session() as s:
            rows = [r.data() for r in s.run(cypher)]

        now = datetime.now(tz=timezone.utc)
        stale: list[tuple[str, str, int]] = []  # (canon, date_str, age_days)
        for r in rows:
            ns = r["ns"] or ""
            if not ns.startswith("tg_"):
                continue
            uid = ns[3:]
            canon = self.uid2canon.get(uid)
            if canon is None:
                continue
            newest = r["newest"]
            if newest is None:
                continue
            # the driver returns datetime objects; some writers stored strings
            if isinstance(newest, str):
                date_str = newest[:10]
                try:
                    dt = datetime.fromisoformat(newest.replace("Z", "+00:00").split("[")[0])
                except ValueError:
                    continue
                if dt.tzinfo is None:  # F-006: tz-naive ISO string vs tz-aware now() -> TypeError at (now - dt)
                    dt = dt.replace(tzinfo=timezone.utc)
            else:
                # the driver's DateTime
                try:
                    dt = newest.to_native()
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    date_str = dt.strftime("%Y-%m-%d")
                except Exception:
                    continue
            age = (now - dt).days
            if age >= days:
                stale.append((canon, date_str, age))

        if not stale:
            return f"No roster contacts with facts older than {days} days (or no namespaces found)."

        stale.sort(key=lambda t: -t[2])  # oldest first
        out = [f"# Roster contacts with no new facts in the last {days} days"]
        for canon, date_str, age in stale:
            out.append(f"- {canon}: last fact {date_str} ({age} days ago)")
        return "\n".join(out)

    def recall(self, terms, limit: int = 25, query: str | None = None, past: bool = False) -> str:
        """General fact recall about a topic, each labelled with whose chat — including the user's OWN
        facts. Use for grounding a task (e.g. an incoming email) in what the graph already knows.

        `query` is the NL question string (optional).  When GRAPH_TOOLS_RERANK=1 it is embedded
        instead of the keyword `terms`, so the dense re-rank scores against the full NL intent
        rather than individual keywords.  Default (query=None, flag off) is byte-identical to the
        previous behaviour.
        """
        self.reload_if_changed()
        if isinstance(terms, str):
            terms = [terms]
        # When GRAPH_TOOLS_RERANK=1 and the embedder has its key, fetch more candidates
        # for dense re-ranking; otherwise use the requested limit directly.
        _rerank_on = _should_rerank()
        candidate_limit = min(40, max(limit, 25)) if _rerank_on else limit
        rows = self._fact_rows(terms, candidate_limit, past)
        if not rows:
            return f"No facts found for {terms}."
        if _rerank_on:
            rows = _rerank_rows(rows, terms, candidate_limit, query=query)
        rows = fact_scores.worth_showing(rows, limit, past)
        mine, others = [], []
        for r in rows:
            line = _clean(r["fact"]) + ("" if r["invalid"] is None else " (superseded)") + _cite(r.get("uuid", ""))
            (mine if (r["a"] or "").lower() in OWNER_FORMS else others).append((line, r["g"]))
        out = [f"# What the graph knows about {terms} ({len(rows)} facts)"]
        if mine:
            out.append("\n## About you (the user)")
            for line, _ in mine[:limit]:
                out.append(f"- {line}")
        if others:
            out.append("\n## Related (from chats)")
            for line, g in others[:limit]:
                out.append(f"- [{self.label_ns(g)}] {line}")
        return "\n".join(out)

    # ── the owner's network of people (network.py) ──────────────────────────────────────────────
    # Three aggregates make the person graph (about 0.6 s together on the production graph); it is
    # rebuilt at most every _NET_TTL_S, so new facts show up within minutes and repeated questions
    # cost only the evidence lookups.
    _NET_TTL_S = 600.0
    _NET_FACTS = ("MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) WHERE a.person_id IS NOT NULL "
                  "AND b.person_id IS NOT NULL AND a.person_id <> b.person_id "
                  "RETURN a.person_id AS a, b.person_id AS b, e.group_id AS g, count(e) AS n")
    _NET_PRESENCE = ("MATCH (n:Entity) WHERE n.person_id IS NOT NULL "
                     "RETURN n.person_id AS p, n.group_id AS g, size([(n)-[:RELATES_TO]-() | 1]) AS deg")
    _NET_MEETINGS = ("MATCH (m:Episodic {group_id: 'meetings'})-[:MENTIONS]->(n:Entity) WHERE n.person_id IS NOT NULL "
                     "WITH m, collect(DISTINCT n.person_id) AS ps WHERE size(ps) > 1 RETURN m.uuid AS m, ps")

    def _network(self) -> dict | None:
        """{'g', 'core', 'where', 'owner', 'skip', 'circles', 'circle_of', 'bridges'} or None without
        the registry. `core` is the graph without the owner and the assistant: everyone is linked to
        the owner, so circles and bridges are only visible without him."""
        pl = self._people()
        if pl is None:
            return None
        lock = self.__dict__.setdefault("_net_lock", threading.Lock())
        with lock:
            net = getattr(self, "_net", None)
            gone = pl.not_people() if hasattr(pl, "not_people") else frozenset()
            fresh = net is not None and time.monotonic() - net["at"] < self._NET_TTL_S
            if fresh and net.get("not_people", frozenset()) == gone:      # a mark or unmark rebuilds it at once
                return net
            with self.driver.session() as s:
                facts = [r.data() for r in s.run(self._NET_FACTS)]
                presence = [r.data() for r in s.run(self._NET_PRESENCE)]
                meetings = [r.data() for r in s.run(self._NET_MEETINGS)]
            # Records the owner marked as not a person keep their person_id on graph entities until link-people
            # next runs: they are no one's tie, circle member or presence from the moment they are marked.
            facts = [r for r in facts if r["a"] not in gone and r["b"] not in gone]
            presence = [r for r in presence if r["p"] not in gone]
            meetings = [{**r, "ps": [p for p in r["ps"] if p not in gone]} for r in meetings]
            owner = pl.owner()
            skip = {p.id for p in (pl.owner_of_namespace(ns) for ns in ASSISTANT_NAMESPACES) if p}

            def ns_owner(ns):
                p = pl.owner_of_namespace(ns)
                return p.id if p else None
            g, where = _nw.build(facts, presence, meetings, ns_owner, skip_ns=ASSISTANT_NAMESPACES)
            core = g.without(skip | ({owner.id} if owner else set()))
            circles = [c for c in _nw.louvain(core) if len(c) >= 3]
            self._net = net = {
                "g": g, "core": core, "where": where, "owner": owner.id if owner else None, "skip": skip,
                "circles": circles, "circle_of": {p: i for i, c in enumerate(circles) for p in c},
                "bridges": _nw.betweenness(core), "at": time.monotonic(), "not_people": gone}
            return net

    def _place(self, ns: str) -> str:
        """A namespace as the owner knows it: a group's name, 'recorded meetings', 'Anna's chat'."""
        if ns in getattr(self, "group_names", {}):
            return f"group «{self.group_names[ns]}»"
        if ns == "meetings":
            return "recorded meetings"
        return self.label_ns(ns)

    def _pname(self, pid: str) -> str:
        pl = self._people()
        p = pl.person(pid) if pl is not None else None
        return p.name if p is not None else pid

    _EVIDENCE_HOPS = 4

    def _chain(self, s, pa: str, pb: str, ns: str, avoid, owner: str | None = None) -> list[dict]:
        """The shortest chain of facts inside namespace `ns` from an entity of person pa to one of
        pb, never passing through an entity of a person in `avoid`. The owner is a hub in every chat
        ('A knows the owner, the owner knows B' explains nothing), and in many chats his entity is an
        unlinked first name, so unless he is an end, entities named as him (OWNER_GRAPH_FORMS) are
        avoided too. [] when there is none."""
        node_ok = "n.person_id IS NULL OR NOT n.person_id IN $avoid"
        params = {"g": ns, "pa": pa, "pb": pb, "avoid": sorted(set(avoid) - {pa, pb})}
        if OWNER_FORMS and owner not in (pa, pb):
            node_ok = f"({node_ok}) AND NOT ({gb.lower_in('n.name', 'owner_names')})"
            params["owner_names"] = gb.lower_in_value(sorted(OWNER_FORMS))
        q = ("MATCH (a:Entity {group_id: $g, person_id: $pa}), (b:Entity {group_id: $g, person_id: $pb}) "
             + gb.shortest_path("a", "b", "RELATES_TO", self._EVIDENCE_HOPS, "r.group_id = $g", node_ok)
             + " WITH relationships(p) AS rs ORDER BY size(rs) LIMIT 1 "
             "RETURN [r IN rs | {fact: r.fact, uuid: coalesce(r.uuid, ''), invalid: r.invalid_at}] AS rs")
        try:
            rec = s.run(q, **params).single()
        except Exception:
            return []
        return list(rec["rs"]) if rec else []

    def _about_in(self, s, pid: str, ns: str) -> list[dict]:
        """The newest fact on person pid's entity in namespace ns (the evidence for a mention)."""
        rows = s.run("MATCH (n:Entity {group_id: $g, person_id: $p})-[e:RELATES_TO]-() "
                     "RETURN e.fact AS fact, coalesce(e.uuid, '') AS uuid, e.invalid_at AS invalid "
                     "ORDER BY coalesce(e.valid_at, e.created_at) DESC LIMIT 1", g=ns, p=pid)
        return [r.data() for r in rows]

    @staticmethod
    def _chain_text(rs: list[dict]) -> str:
        """Facts of a chain joined by ' → '. Graphiti stores a fact that names three entities on
        several edges, so a chain can repeat a sentence: it is shown once, with its first citation."""
        parts, seen = [], set()
        for r in rs:
            fact = _clean(r.get("fact") or "")
            if not fact or fact in seen:
                continue
            seen.add(fact)
            parts.append(fact + ("" if r.get("invalid") is None else " (superseded)") + _cite(r.get("uuid", "")))
        return " → ".join(parts)

    def _hop_evidence(self, s, net: dict, a: str, b: str) -> str:
        """One line of evidence for the tie a—b, from its most telling context."""
        avoid = {net["owner"], *net["skip"]} - {None}
        for kind, ns, _ in _nw.best_contexts(net["g"].ctx.get(_nw._key(a, b), Counter()), limit=3):
            rs = self._chain(s, a, b, ns, avoid, net["owner"])
            if not rs:                     # no chain without the owner: what is said about b there
                rs = self._about_in(s, b, ns)
            if rs:
                return f"[{self._place(ns)}] {self._chain_text(rs)}"
        return ""

    @staticmethod
    def _shared_places(net: dict, ps, pt) -> tuple[list[str], set[str]]:
        """(namespaces where ps and pt meet, best first; their own namespaces). Where both appear,
        plus one side's own chat/thread where the other appears: the partner of a 1:1 chat is often
        a bare first name, which is never linked, yet the chat IS the tie."""
        at_s, at_t = set(net["where"].get(ps.id, {})), set(net["where"].get(pt.id, {}))
        shared = (at_s & at_t) | (set(pt.namespaces) & at_s) | (set(ps.namespaces) & at_t)
        own = set(ps.namespaces) | set(pt.namespaces)

        def rank(ns):          # their own chats/threads first, then meetings, groups, the rest
            return (0 if ns in own else 1 if ns == "meetings" else 2 if ns.startswith("tgchat_") else 3,
                    -(net["where"].get(ps.id, {}).get(ns, 0) + net["where"].get(pt.id, {}).get(ns, 0)), ns)
        return sorted(shared, key=rank), own

    def connection(self, target: str, source: str | None = None, limit: int = 5) -> str:
        """How the owner (or `source`) is connected to `target`: where they meet directly, the mutual
        contacts, and when there is no direct tie, the shortest chain of people — each hop with facts."""
        self.reload_if_changed()
        target = (target or "").strip()
        if not target:
            return "connection: provide a person."
        net = self._network()
        if net is None:
            return "connection: the people registry is unavailable, so people cannot be joined across chats."
        pt, nt, dt = self._resolve(target)
        ps, ns_, ds = (self._resolve(source.strip()) if source and source.strip() else (None, "", None))
        if dt or ds:
            return "\n\n".join(t for t in (ds, dt) if t)
        if pt is None:
            return (f"'{target}' is not in the people registry, so there is no network position to show. "
                    f"Try about('{target}') or recall([...]) instead." + (f"\n{nt}" if nt else ""))
        pl = self._people()
        if ps is None:
            if source and source.strip():
                return f"'{source}' is not in the people registry." + (f"\n{ns_}" if ns_ else "")
            ps = pl.owner() if pl is not None else None
            if ps is None:
                return "connection: the registry has no owner record."
        if ps.id == pt.id:
            return f"{pt.label()} is the same person on both sides."
        g, owner = net["g"], net["owner"]
        you = ps.id == owner
        who = "you are" if you else f"{ps.name} is"
        out = [f"# How {who} connected to {pt.label()}", *self._person_header(pt, nt)]
        avoid = {owner, *net["skip"]} - {None, ps.id, pt.id}
        shared, own = self._shared_places(net, ps, pt)
        with self.driver.session() as s:
            if shared:
                out.append(f"\n## Directly — together in {len(shared)} chat(s)/thread(s)/group(s)")
                for ns in shared[:3]:
                    rs = self._chain(s, ps.id, pt.id, ns, avoid, owner)
                    if not rs and ns in own:       # the partner is unlinked: the other side's newest fact
                        rs = self._about_in(s, ps.id if ns in pt.namespaces else pt.id, ns)
                    out.append(f"- [{self._place(ns)}] "
                               + (self._chain_text(rs) if rs else "both appear here; no fact links them directly"))
                if len(shared) > 3:
                    out.append(f"- …and {len(shared) - 3} more: "
                               + ", ".join(self._place(n) for n in shared[3:8]) + (" …" if len(shared) > 8 else ""))
            mutual = _nw.mutual(g, ps.id, pt.id, exclude=net["skip"] | {owner} - {None})[:limit]
            if mutual:
                n_all = len(_nw.mutual(g, ps.id, pt.id, exclude=net["skip"] | {owner} - {None}))
                out.append(f"\n## Mutual contacts ({n_all}; strongest {len(mutual)})")
                for m, _ in mutual:
                    tie = _nw.describe_tie(g.ctx[_nw._key(m, pt.id)], self._place, limit=2)
                    ev = self._hop_evidence(s, net, m, pt.id)
                    out.append(f"- **{self._pname(m)}** ({m}) — {tie}" + (f"\n  {ev}" if ev else ""))
            if not shared and not mutual:
                path = _nw.shortest_path(g, ps.id, pt.id, avoid=avoid)
                if path is None:
                    out.append(f"\nNo chain of people links them within 4 hops in the graph. "
                               f"{pt.name}'s own sources: {', '.join(pt.namespaces) or 'none'}.")
                else:
                    out.append(f"\n## Shortest chain ({len(path) - 1} hop{'s' if len(path) > 2 else ''}): "
                               + " → ".join(("you" if p == owner else self._pname(p)) for p in path))
                    for a, b in zip(path, path[1:]):
                        ev = self._hop_evidence(s, net, a, b)
                        tie = _nw.describe_tie(g.ctx[_nw._key(a, b)], self._place, limit=2)
                        out.append(f"- {self._pname(a)} — {self._pname(b)}: {tie}" + (f"\n  {ev}" if ev else ""))
        if len(out) == 2 + (1 if nt else 0):
            out.append("\nNothing in the graph links them yet.")
        return "\n".join(out)

    def circles(self, person: str | None = None, limit: int = 8) -> str:
        """The owner's circles: groups of people linked to EACH OTHER (not only to him), found by
        Louvain on the person graph without the owner. With `person`: that person's circle."""
        self.reload_if_changed()
        net = self._network()
        if net is None:
            return "circles: the people registry is unavailable, so people cannot be joined across chats."
        core, circles = net["core"], net["circles"]

        def places(c, n=3):
            return self._circle_places(core, c, n)

        def ranked(c):
            return sorted(c, key=lambda p: (-sum(core.weight(p, q) for q in core.adj.get(p, ()) if q in c), p))

        if person and person.strip():
            p, note, dis = self._resolve(person.strip())
            if dis:
                return dis
            if p is None:
                return f"'{person}' is not in the people registry." + (f"\n{note}" if note else "")
            i = net["circle_of"].get(p.id)
            if i is None:
                return (f"{p.label()} is not in any circle: in the graph they are linked only to you"
                        + (" (or to nobody)" if p.id not in core.nodes else f" and {len(core.adj[p.id])} other(s)")
                        + ". Use connection() for the details.")
            c = circles[i]
            out = [f"# {p.name}'s circle — circle {i + 1} of {len(circles)}, {len(c)} people",
                   *self._person_header(p, note)]
            pl = places(c)
            if pl:
                out.append("Where they meet: " + ", ".join(pl))
            out.append(f"\n## Linked to {p.name} directly")
            for q in sorted(core.adj.get(p.id, ()), key=lambda q: (-core.weight(p.id, q), q))[:15]:
                tag = "" if q in c else f" (circle {net['circle_of'][q] + 1})" if q in net["circle_of"] else ""
                out.append(f"- **{self._pname(q)}** ({q}){tag} — "
                           + _nw.describe_tie(core.ctx[_nw._key(p.id, q)], self._place, limit=2))
            others = [q for q in ranked(c) if q != p.id and q not in core.adj.get(p.id, ())]
            if others:
                out.append("\nAlso in this circle: " + ", ".join(self._pname(q) for q in others[:15])
                           + (f" (+{len(others) - 15})" if len(others) > 15 else ""))
            out.append("\n_Ask connection(person) for the facts behind any tie._")
            return "\n".join(out)

        out = [f"# Your circles — {len(circles)} groups of people linked to each other, not only to you",
               f"_(from {len(core.nodes)} registry people with ties besides you; the biggest {min(limit, len(circles))})_"]
        for i, c in enumerate(circles[:limit]):
            pl = places(c)
            out.append(f"\n## Circle {i + 1} — {len(c)} people" + (" · " + ", ".join(pl) if pl else ""))
            top = ranked(c)
            out.append("Core: " + ", ".join(f"{self._pname(q)}" for q in top[:8]) + (f" (+{len(c) - 8})" if len(c) > 8 else ""))
        br = sorted(((p, v) for p, v in net["bridges"].items() if v > 0), key=lambda t: (-t[1], t[0]))[:5]
        if br:
            out.append("\n## Bridges between circles (on the most paths between others)")
            for p, _ in br:
                touched = sorted({net["circle_of"][q] + 1 for q in core.adj.get(p, ()) if q in net["circle_of"]})
                out.append(f"- **{self._pname(p)}** ({p}) — linked into circles {', '.join(map(str, touched[:6]))}")
        out.append("\n_circles(person) shows one person's circle; connection(person) the facts behind a tie._")
        return "\n".join(out)

    def _scope_namespaces(self, scope: str) -> tuple[list[str], str | None]:
        """(namespaces, message): a group chat by name (roster), a namespace id, or 'meetings'."""
        s = scope.strip()
        if s.lower().rstrip("s") == "meeting":          # the meetings namespace, by its id
            return ["meetings"], None
        if re.match(r"^(tg|tgchat|gmail|notes)_\S+$", s) or s in ("main",):
            return [s], None
        fold = s.casefold()
        names = getattr(self, "group_names", {})
        exact = [g for g, n in names.items() if n.casefold() == fold]
        if exact:
            return exact[:1], None
        part = sorted((g for g, n in names.items() if fold in n.casefold()), key=lambda g: names[g])
        if len(part) == 1:
            return part, None
        if part:
            return [], (f"'{scope}' matches several group chats: "
                        + "; ".join(f"{names[g]} ({g})" for g in part[:10]) + ". Call again with one of them.")
        return [], (f"'{scope}' is not a known group chat. Pass a group chat's name, a namespace id "
                    f"(tgchat_…, tg_…, gmail_…) or 'meetings'; for a topic use people_for([...]).")

    def key_people(self, scope: str | None = None, limit: int = 15) -> str:
        """Who matters. No scope: across the owner's whole network (most linked people, and the
        bridges between circles). scope = a group chat / namespace / 'meetings': the people with the
        most facts there, each with their newest fact."""
        self.reload_if_changed()
        if not (scope and scope.strip()):
            net = self._network()
            if net is None:
                return "key_people: the people registry is unavailable."
            core = net["core"]
            deg = sorted(core.nodes, key=lambda p: (-len(core.adj[p]), p))[:limit]
            out = ["# Key people in your network",
                   "_(people linked to the most of your other contacts; you are linked to nearly everyone, "
                   "so you are left out)_", "\n## Most linked"]
            for p in deg:
                c = net["circle_of"].get(p)
                out.append(f"- **{self._pname(p)}** ({p}) — linked to {len(core.adj[p])} of your contacts"
                           + (f"; circle {c + 1}" if c is not None else ""))
            br = sorted(((p, v) for p, v in net["bridges"].items() if v > 0), key=lambda t: (-t[1], t[0]))[:min(limit, 8)]
            if br:
                out.append("\n## Bridges (connect circles that otherwise barely touch)")
                for p, v in br:
                    touched = sorted({net["circle_of"][q] + 1 for q in core.adj.get(p, ()) if q in net["circle_of"]})
                    out.append(f"- **{self._pname(p)}** ({p}) — betweenness {v:.2f}; circles {', '.join(map(str, touched[:6]))}")
            return "\n".join(out)
        nss, msg = self._scope_namespaces(scope)
        if msg:
            return msg
        ns = nss[0]
        with self.driver.session() as s:
            rows = [r.data() for r in s.run(
                "MATCH (n:Entity {group_id: $g}) WITH n, size([(n)-[:RELATES_TO]-() | 1]) AS deg WHERE deg > 0 "
                "RETURN n.uuid AS uuid, n.name AS name, n.person_id AS pid, deg ORDER BY deg DESC LIMIT $cap",
                g=ns, cap=max(60, 6 * limit))]
            pl = self._people()
            skip = set()
            if pl is not None:
                skip = {p.id for p in (pl.owner_of_namespace(n) for n in ASSISTANT_NAMESPACES) if p}
            people: dict[str, dict] = {}
            for r in rows:
                key = self._identify(r["name"], ns, r.get("pid"))
                if not key or key in skip:
                    continue
                d = people.setdefault(key, {"deg": 0, "uuids": [], "names": set()})
                d["deg"] += r["deg"]
                d["uuids"].append(r["uuid"])
                d["names"].add(r["name"])
            top = sorted(people.items(), key=lambda kv: (-kv[1]["deg"], kv[0]))[:limit]
            ev = {}
            if top:
                uu = [u for _, d in top for u in d["uuids"][:1]]
                ev = {r["u"]: r for r in (x.data() for x in s.run(
                    "UNWIND $uu AS u MATCH (n:Entity {uuid: u})-[e:RELATES_TO]-() "
                    "WITH u, e ORDER BY coalesce(e.valid_at, e.created_at) DESC "
                    "WITH u, collect(e)[0] AS e RETURN u, e.fact AS fact, coalesce(e.uuid, '') AS uuid, "
                    "e.invalid_at AS invalid", uu=uu))}
        if not top:
            return f"No known people with facts in {self._place(ns)} ({ns})."
        out = [f"# Key people in {self._place(ns)} — by facts there ({ns})"]
        for key, d in top:
            out.append(f"- **{self._key_label(key, d['names'])}** — {d['deg']} fact{'' if d['deg'] == 1 else 's'}")
            e = ev.get(d["uuids"][0])
            if e and e.get("fact"):
                out.append(f"  newest: {self._chain_text([e])}")
        return "\n".join(out)

    def _pick_meeting(self, s, meeting: str):
        """(meeting {uuid, name, at}, number of equally good matches) by words of its title and/or its
        date, the latest of the best matches; (None, message) when nothing matches."""
        words = [w for w in re.findall(r"[\w-]+", (meeting or "").casefold()) if len(w) >= 3 or w.isdigit()]
        if not words:
            return None, "give words from the meeting's title and/or its date (YYYY-MM-DD)."
        all_m = [r.data() for r in s.run(
            "MATCH (m:Episodic {group_id: 'meetings'}) RETURN m.uuid AS uuid, m.name AS name, m.valid_at AS at")]
        scored = []
        for m in all_m:
            name = (m["name"] or "").casefold()
            hit = sum(1 for w in words if w in name)
            if hit:
                scored.append((hit, gb.iso(m["at"]) or "", m))
        if not scored:
            return None, f"No recorded meeting's title matches '{meeting}'. Try other words or the date."
        best = max(h for h, _, _ in scored)
        cands = sorted((t for t in scored if t[0] == best), key=lambda t: t[1], reverse=True)
        m = dict(cands[0][2])
        m["at"] = cands[0][1]
        return m, len(cands)

    def _meeting_noise(self) -> tuple[str, dict]:
        """WHERE text (on x) and its parameters: not the owner, not an unnamed 'Speaker N'."""
        owner_pid = self._owner_pid()
        noise = ("NOT coalesce(x.person_id, '') IN $skip AND NOT x.name STARTS WITH 'Speaker ' "
                 "AND NOT " + gb.lower_in("x.name", "owner"))
        return noise, {"skip": [owner_pid] if owner_pid else [],
                       "owner": gb.lower_in_value(sorted(OWNER_FORMS)) if OWNER_FORMS else gb.NEVER}

    def _related_rows(self, s, uuid: str, limit: int) -> list[dict]:
        noise, params = self._meeting_noise()
        return [r.data() for r in s.run(
            "MATCH (m:Episodic {uuid: $u})-[:MENTIONS]->(x:Entity) WHERE " + noise + " "
            "WITH m, collect(x) AS xs UNWIND xs AS x "
            "MATCH (x)<-[:MENTIONS]-(o:Episodic {group_id: 'meetings'}) WHERE o <> m "
            "WITH size(xs) AS a, o, collect(DISTINCT x.name) AS shared WHERE size(shared) >= 2 "
            "WITH a, o, shared, size([(o)-[:MENTIONS]->(x:Entity) WHERE " + noise + " | x]) AS b "
            "RETURN o.uuid AS uuid, o.name AS name, o.valid_at AS at, shared, "
            "toFloat(size(shared)) / (a + b - size(shared)) AS jac "
            "ORDER BY jac DESC LIMIT $lim",
            u=uuid, lim=limit, **params)]

    def related_meetings(self, meeting: str, limit: int = 5) -> str:
        """Recorded meetings that share the most people and topics with one meeting (picked by words
        of its title and/or its date, the latest if several match)."""
        with self.driver.session() as s:
            m, n = self._pick_meeting(s, meeting)
            if m is None:
                return n if n.startswith("No ") else "related_meetings: " + n
            rows = self._related_rows(s, m["uuid"], limit)
        out = [f"# Meetings related to «{_clean(m['name'])}»"]
        if n > 1:
            out.append(f"_({n} meetings match '{meeting}'; this is the latest — add words or the date to pick another)_")
        if not rows:
            out.append("\nNo other recorded meeting shares two or more people or topics with it.")
            return "\n".join(out)
        out.append("_(ranked by the share of people and topics in common)_")
        for r in rows:
            out.append(f"- [{(gb.iso(r['at']) or '')[:10]}] {_clean(r['name'])} — shared: "
                       + ", ".join(r["shared"][:6]) + (" …" if len(r["shared"]) > 6 else ""))
        return "\n".join(out)

    # ── graph_view: the same network as a picture for the Suslik chat (graph_view.py) ─────────────
    VIEW_MODES = ("person", "connection", "circles", "meeting")

    @classmethod
    def _view_mode(cls, mode: str | None) -> str | None:
        """One of VIEW_MODES, also in the other number ('meetings', 'circle')."""
        m = (mode or "person").strip().lower()
        return next((v for v in cls.VIEW_MODES if m == v or m.rstrip("s") == v.rstrip("s")), None)

    def graph_view(self, mode: str = "person", subject: str | None = None, source: str | None = None,
                   limit: int = _gv.DEFAULT_NODES, lang: str = "en") -> dict:
        """{ok, summary, widget: {title, html, height} | None, graph}: a picture of one part of the
        owner's network. Reads only the cached person graph, except the meeting mode (two queries)."""
        self.reload_if_changed()
        m = self._view_mode(mode)
        if m is None:
            return _gv.result(None, f"graph_view: mode must be one of person, connection, circles, meeting (got '{mode}').")
        subject = (subject or "").strip()
        if m == "meeting":
            return self._meeting_view(subject, limit, lang)
        net = self._network()
        if net is None:
            return _gv.result(None, "graph_view: the people registry is unavailable, so people cannot be joined across chats.")
        core = net["core"]

        def circle_places(i):
            return self._circle_places(core, net["circles"][i], 1) if i is not None else []
        if m == "circles" and not subject:
            return _gv.result(_gv.circles_view(net, self._pname, circle_places, limit, lang),
                              "graph_view: no circles in the graph yet.")
        if not subject:
            return _gv.result(None, f"graph_view: mode {m} needs a subject (a person's name or registry id).")
        p, note, dis = self._resolve(subject)
        if dis:
            return _gv.result(None, dis)
        if p is None:
            return _gv.result(None, f"'{subject}' is not in the people registry." + (f"\n{note}" if note else ""))
        if m in ("person", "circles"):
            v = _gv.person_view(net, p.id, self._pname, self._place, circle_places, limit, lang)
            if v is not None:
                return _gv.result(v)
            # linked only to the owner: how he knows them is the whole picture
        ps = None
        if m == "connection" and source and source.strip():
            ps, n2, d2 = self._resolve(source.strip())
            if d2:
                return _gv.result(None, d2)
            if ps is None:
                return _gv.result(None, f"'{source}' is not in the people registry." + (f"\n{n2}" if n2 else ""))
        if ps is None:
            pl = self._people()
            ps = pl.owner() if pl is not None else None
            if ps is None:
                return _gv.result(None, "graph_view: the registry has no owner record.")
        if ps.id == p.id:
            return _gv.result(None, f"{p.label()} is the same person on both sides.")
        shared, _ = self._shared_places(net, ps, p)
        avoid = {net["owner"], *net["skip"]} - {None, ps.id, p.id}
        return _gv.result(_gv.connection_view(net, ps.id, p.id, shared, self._pname, self._place, limit, lang, avoid),
                          "Nothing in the graph links them yet.")

    def _circle_places(self, core, c, n: int = 3) -> list[str]:
        """Where a circle meets: its group chats and meetings, most ties first."""
        cnt = Counter()
        for a in c:
            for b in core.adj.get(a, ()):
                if b in c and a < b:
                    for (kind, ns), k in core.ctx[(a, b)].items():
                        if kind in (_nw.GROUP, _nw.MEETING) or ns.startswith("tgchat_"):
                            cnt[ns] += 1
        return [self._place(ns) for ns, _ in cnt.most_common(n)]

    def _meeting_view(self, meeting: str, limit, lang: str) -> dict:
        noise, params = self._meeting_noise()
        with self.driver.session() as s:
            m, n = self._pick_meeting(s, meeting)
            if m is None:
                return _gv.result(None, n if n.startswith("No ") else "graph_view: " + n)
            ents = [r.data() for r in s.run(
                "MATCH (m:Episodic {uuid: $u})-[:MENTIONS]->(x:Entity) WHERE " + noise + " "
                "RETURN x.name AS name, x.person_id AS pid, "
                "size([(x)<-[:MENTIONS]-(:Episodic {group_id: 'meetings'}) | 1]) AS n ORDER BY n DESC, name LIMIT 120",
                u=m["uuid"], **params)]
            rel = self._related_rows(s, m["uuid"], 8)
        for r in rel:
            r["at"] = gb.iso(r["at"]) or ""
        m["name"] = _clean(m["name"] or "")
        return _gv.result(_gv.meeting_view(m, ents, rel, self._pname, limit, lang),
                          f"«{m['name']}» mentions nobody and nothing else.")

    def _owner_pid(self) -> str | None:
        pl = self._people()
        if pl is None:
            return None
        try:
            o = pl.owner()
        except Exception:
            return None
        return o.id if o else None


def from_env() -> Engine:
    return Engine(
        uri=os.environ.get("NEO4J_URI", "bolt://memgraph:7687"),
        user=os.environ.get("NEO4J_USER", "neo4j"),
        password=os.environ.get("NEO4J_PASSWORD", ""),
        roster_path=os.environ.get("GRAPH_TOOLS_ROSTER", "/roster/roster.json"),
        self_name=SELF_NAME,
        people_factory=_people_factory,
    )


def _people_factory():
    pl = _pl.from_env()
    if pl is None:
        raise RuntimeError("people registry unavailable")
    return pl


if __name__ == "__main__":   # host smoke test: python3 engine.py people_for Berlin Берлин
    import sys
    eng = from_env()
    fn, args = (sys.argv[1] if len(sys.argv) > 1 else "people_for"), sys.argv[2:]
    if fn == "relationship":
        print(eng.relationship(args[0], args[1]))
    elif fn == "about":
        print(eng.about(" ".join(args)))
    elif fn == "recall":
        print(eng.recall(args))
    else:
        print(eng.people_for(args))
    eng.close()
