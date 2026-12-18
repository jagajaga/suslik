# SPDX-License-Identifier: AGPL-3.0-only
"""Evidence for memory consolidation: what the records and the graph say about one subject in one year.

The consolidation job (scripts/memory_consolidate.py, run by memory-consolidate.sh) writes the owner's life timeline
and a profile of each person he deals with most. Every statement in them must cite where it comes from. This part
does no AI call: it reads the graph and the raw-text index and hands the job, per unit, the evidence a model may use.

    unit         one subject in one year: "owner/2022", "person:p_12/2019"
    subject      `owner` or `person:<id>`, the canonical ids graph-tools/identity.py gives entities across all
                 namespaces (the owner is one subject, not one node per chat)
    facts        the graph's facts on an edge that touches one of the subject's entities, dated in that year (the
                 fact's valid_at, else its first episode's date). Each keeps its episodes (name, date, source).
    passages     raw-index units from the same year: for each fact, the unit of its episode's day that matches the
                 fact's words (the record the fact was extracted from); then units naming the subject (a person's
                 names from the people registry) or what the year's facts name (for the owner)
    facts_hash   a hash of the unit's facts. The job keeps the hash each unit was written from and asks again only for
                 units whose facts changed, which new episodes cause; a unit's passages come with it.

Protocol (the job runs this in the graph-tools image, which has the index and the graph):

    stdin   {"known": {unit: facts_hash}, "want": N, "refresh": [unit, ...]}
    stdout  JSON lines: one {"unit", "subject", "year", "facts_hash"} per unit there is (the manifest), then up to
            N {"unit", ..., "title", "facts", "passages"} for the units that are new, changed or in `refresh`, in
            the order the job should write them: the owner first, newest year first, then people by how much the
            graph knows about them.

No word lists (docs/NO_VOCABULARIES.md): what is searched comes from the facts' own words and the registry's names.
The summaries folder the job writes (MEMORY_SUMMARY_DIR) and the assistant's own chat are never evidence.

    python memory_evidence.py [--people N] < request.json > units.jsonl
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

OWNER = "owner"
MAX_FACTS = 150             # per unit: the ones with the most episodes, then the newest
MAX_PASSAGES = 24           # per unit
PASSAGE_CHARS = 1500        # one passage: a window of its unit around the matched words
EVIDENCE_CHARS = 45000      # all passages of one unit
NAME_QUERIES = 8            # names searched per unit (a person's names; what the owner's year names most)


def summary_dir(env=None) -> str:
    """The vault folder the consolidation job writes (never evidence for it)."""
    return ((env if env is not None else os.environ).get("MEMORY_SUMMARY_DIR") or "Memory Summaries").strip("/ ")


def _day(v) -> str:
    """YYYY-MM-DD of a graph timestamp (neo4j DateTime, datetime or ISO string), or ''."""
    if v is None or v == "":
        return ""
    if hasattr(v, "to_native"):
        v = v.to_native()
    if isinstance(v, datetime):
        return (v.astimezone(timezone.utc) if v.tzinfo else v).date().isoformat()
    s = str(v)
    return s[:10] if len(s) >= 10 and s[4] == "-" and s[7] == "-" else ""


def fact_day(fact: dict, episodes: dict) -> str:
    """The date a fact belongs to: when it became true, else its first episode's date, else when it was written."""
    d = _day(fact.get("valid"))
    if d:
        return d
    eps = sorted(e["day"] for e in (episodes.get(u) for u in fact.get("episodes") or []) if e and e.get("day"))
    return eps[0] if eps else _day(fact.get("created"))


def by_year(facts: list[dict], episodes: dict) -> dict[int, list[dict]]:
    """{year: facts} with each fact's `day` set; one fact per text (the same fact from several chats is one, with
    all their episodes)."""
    seen: dict[tuple, dict] = {}
    for f in facts:
        text = " ".join(str(f.get("fact") or "").split())
        day = fact_day(f, episodes)
        if not text or not day:
            continue
        key = (day[:4], text.casefold())
        if key in seen:
            have = seen[key]
            have["episodes"] = list(dict.fromkeys([*have["episodes"], *(f.get("episodes") or [])]))
            have["day"] = min(have["day"], day)
            continue
        seen[key] = {**f, "fact": text, "day": day, "episodes": list(f.get("episodes") or [])}
    out: dict[int, list[dict]] = collections.defaultdict(list)
    for (year, _), f in seen.items():
        out[int(year)].append(f)
    return dict(out)


def pick(facts: list[dict], n: int = MAX_FACTS) -> list[dict]:
    """The unit's facts the model sees: most episodes first (said in many places), then newest; in date order."""
    ranked = sorted(facts, key=lambda f: (f["day"], f["fact"]), reverse=True)
    ranked.sort(key=lambda f: -len(f["episodes"]))          # stable: newest first among equals
    top = ranked[:n]
    return sorted(top, key=lambda f: (f["day"], f["fact"]))


def facts_hash(facts: list[dict]) -> str:
    h = hashlib.sha256()
    for f in sorted(facts, key=lambda f: (f.get("uuid") or "", f["fact"])):
        h.update(f"{f.get('uuid') or ''}\x1f{f['fact']}\x1f{f['day']}\x1f{_day(f.get('invalid'))}\n".encode())
    return h.hexdigest()[:16]


def priority(unit: dict, rank: dict) -> tuple:
    """Write order: the owner first, newest year first; then people in the order of `rank` (most known first)."""
    s = unit["subject"]
    return (0 if s == OWNER else 1, rank.get(s, 0), -unit["year"])


def _excerpt(raw_mod, body: str, words: list[str]) -> str:
    return raw_mod.excerpt(body, words, PASSAGE_CHARS) if raw_mod else body[:PASSAGE_CHARS]


def passages_for(raw, year: int, facts: list[dict], names: list[str], skip: tuple, raw_mod=None) -> list[dict]:
    """[{id, path, day, text, facts: [fact ids]}] for one unit: the record each fact came from (its episode's day,
    the fact's words), then the units that name what the unit is about, within EVIDENCE_CHARS."""
    if raw is None:
        return []
    got: dict[tuple, dict] = {}
    order: list[tuple] = []

    def add(h, words, fid=None):
        key = (h["path"], h["day"], h["body"][:80])
        if key not in got:
            if len(order) >= MAX_PASSAGES:
                return
            got[key] = {"path": h["path"], "day": h["day"], "text": _excerpt(raw_mod, h["body"], words), "facts": []}
            order.append(key)
        if fid and fid not in got[key]["facts"]:
            got[key]["facts"].append(fid)

    for f in facts:
        days = sorted({f["day"], *f.get("episode_days", [])})
        try:
            hits = raw.search([f["text"]], days=set(days), limit=3, only_years={year}, skip_prefixes=skip)
        except Exception:                      # a broken index: the facts still stand with their episodes
            hits = []
        for h in hits:
            if h["day"] in days:               # the record of that day: the one the fact was extracted from
                add(h, f["text"].split(), f["id"])
                break
    for name in names[:NAME_QUERIES]:
        try:
            hits = raw.search([name], limit=4, only_years={year}, skip_prefixes=skip)
        except Exception:
            hits = []
        for h in hits:
            add(h, name.split())
    out, used = [], 0
    for i, key in enumerate(order):
        p = got[key]
        if used + len(p["text"]) > EVIDENCE_CHARS and out:
            break
        used += len(p["text"])
        out.append({"id": f"p{i + 1}", **p})
    return out


def owner_names(facts: list[dict], own_keys: set, key, n: int = NAME_QUERIES) -> list[str]:
    """What the owner's facts of one year name most often, other than the owner himself: the places, people and
    organisations his year was about (the other end of each fact's edge)."""
    count: collections.Counter = collections.Counter()
    shown: dict[str, str] = {}
    for f in facts:
        for side in ("a", "b"):
            name = " ".join(str(f.get(side) or "").split())
            k = key(name) if name else ""
            if k and k not in own_keys and f.get(f"{side}_cid") != OWNER:
                count[k] += 1
                shown.setdefault(k, name)
    return [shown[k] for k, _ in count.most_common(n)]


def build_unit(subject: str, year: int, title: str, facts: list[dict], episodes: dict, raw, names: list[str],
               skip: tuple, raw_mod=None) -> dict:
    chosen = pick(facts)
    out_facts = []
    for i, f in enumerate(chosen):
        eps = [episodes[u] for u in f["episodes"] if u in episodes]
        out_facts.append({"id": f"f{i + 1}", "uuid": f.get("uuid") or "", "text": f["fact"], "day": f["day"],
                          "until": _day(f.get("invalid")),
                          "episodes": [{"name": e.get("name") or "", "day": e.get("day") or "",
                                        "source": e.get("source") or ""} for e in eps[:3]],
                          "episode_days": sorted({e["day"] for e in eps if e.get("day")})})
    passages = passages_for(raw, year, out_facts, names, skip, raw_mod)
    for f in out_facts:
        f.pop("episode_days", None)
    return {"unit": f"{subject}/{year}", "subject": subject, "year": year, "title": title,
            "facts_hash": facts_hash(facts), "facts": out_facts, "passages": passages}


def plan(subjects: list[dict], known: dict, want: int, refresh=(), rank: dict | None = None):
    """(manifest, todo): every unit's {unit, subject, year, facts_hash}, and those to build now (new, changed or
    asked to refresh), in write order, at most `want`.
    subjects: [{subject, years: {year: facts}}]."""
    rank = rank or {}
    refresh = set(refresh or ())
    manifest, todo = [], []
    for s in subjects:
        for year, facts in sorted(s["years"].items()):
            u = {"unit": f"{s['subject']}/{year}", "subject": s["subject"], "year": year,
                 "facts_hash": facts_hash(facts)}
            manifest.append(u)
            if known.get(u["unit"]) != u["facts_hash"] or u["unit"] in refresh:
                todo.append(u)
    todo.sort(key=lambda u: priority(u, rank))
    return manifest, todo[:max(0, int(want))]


# ── reading the graph ─────────────────────────────────────────────────────────────────────────────
PAGE = 5000


def read_facts(driver, cid: str, cap: int = 20000) -> list[dict]:
    """Every fact on an edge that touches an entity with this canonical_id (either direction), with its episodes."""
    out, skip = [], 0
    q = ("MATCH (a:Entity)-[e:RELATES_TO]-(b:Entity) WHERE a.canonical_id = $c "
         "RETURN DISTINCT e.uuid AS uuid, e.fact AS fact, e.valid_at AS valid, e.invalid_at AS invalid, "
         "e.created_at AS created, e.group_id AS g, e.episodes AS episodes, "
         "startNode(e).name AS a, endNode(e).name AS b, "
         "startNode(e).canonical_id AS a_cid, endNode(e).canonical_id AS b_cid "
         "ORDER BY uuid SKIP $s LIMIT $k")
    with driver.session() as s:
        while len(out) < cap:
            rows = s.run(q, c=cid, s=skip, k=PAGE).data()
            out += rows
            skip += len(rows)
            if len(rows) < PAGE:
                break
    return out[:cap]


def read_episodes(driver, uuids) -> dict:
    out, ids = {}, sorted(set(uuids))
    with driver.session() as s:
        for i in range(0, len(ids), PAGE):
            for r in s.run("MATCH (ep:Episodic) WHERE ep.uuid IN $u RETURN ep.uuid AS uuid, ep.name AS name, "
                           "ep.valid_at AS valid, ep.source_description AS source", u=ids[i:i + PAGE]).data():
                out[r["uuid"]] = {"name": r["name"] or "", "day": _day(r["valid"]), "source": r["source"] or ""}
    return out


def top_people(driver, n: int) -> list[tuple[str, int]]:
    """The registry people the graph knows most about: (canonical id, facts on their entities)."""
    if n <= 0:
        return []
    with driver.session() as s:
        rows = s.run("MATCH (a:Entity)-[e:RELATES_TO]-() WHERE a.canonical_id STARTS WITH 'person:' "
                     "RETURN a.canonical_id AS cid, count(e) AS n ORDER BY n DESC LIMIT $k", k=n).data()
    return [(r["cid"], int(r["n"])) for r in rows]


def run(driver, raw, pl, request: dict, people: int, env=None, raw_mod=None, out=sys.stdout) -> dict:
    """Writes the manifest and the units to build to `out`; returns counts."""
    env = env if env is not None else os.environ
    owner = pl.owner() if pl is not None else None
    key = pl.N.key if pl is not None else (lambda s: " ".join(s.casefold().split()))
    own_keys = set(owner.keys) if owner is not None else set()
    owner_title = env.get("OWNER_NAME") or (owner.name if owner else "") or "Owner"
    people_rows = top_people(driver, people)
    rank = {cid: i for i, (cid, _) in enumerate(people_rows)}
    subjects, titles, names, facts_of = [], {OWNER: owner_title}, {}, {}
    all_eps: dict = {}
    for cid in [OWNER, *[c for c, _ in people_rows]]:
        facts = read_facts(driver, cid)
        eps = read_episodes(driver, [u for f in facts for u in (f.get("episodes") or [])])
        all_eps.update(eps)
        years = by_year(facts, eps)
        facts_of[cid] = years
        subjects.append({"subject": cid, "years": years})
        if cid != OWNER and pl is not None:
            p = pl.person(cid.split(":", 1)[1])
            titles[cid] = p.name if p else cid
            names[cid] = list(dict.fromkeys([p.name, *p.aliases])) if p else []
    manifest, todo = plan(subjects, request.get("known") or {}, int(request.get("want") or 0),
                          request.get("refresh") or (), rank)
    for u in manifest:
        out.write(json.dumps(u, ensure_ascii=False) + "\n")
    skip = (summary_dir(env) + "/", *[d.rstrip("/") + "/" for d in getattr(raw, "skip", ())])
    for u in todo:
        facts = facts_of[u["subject"]][u["year"]]
        nm = names.get(u["subject"]) if u["subject"] != OWNER else owner_names(facts, own_keys, key)
        unit = build_unit(u["subject"], u["year"], titles.get(u["subject"], u["subject"]), facts, all_eps, raw,
                          nm or [], skip, raw_mod)
        out.write(json.dumps(unit, ensure_ascii=False) + "\n")
    out.flush()
    return {"subjects": len(subjects), "units": len(manifest), "built": len(todo)}


def main(argv=None) -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import engine as E
    import people_link as P
    import rawindex as R
    import sealed_copy as SC
    import ask
    ap = argparse.ArgumentParser(prog="memory_evidence")
    ap.add_argument("--people", type=int, default=int(os.environ.get("MEMORY_CONSOLIDATE_PEOPLE") or "30"))
    args = ap.parse_args(argv)
    try:
        request = json.load(sys.stdin)
    except ValueError:
        request = {}
    db = os.environ.get("RAW_INDEX_DB", "/rawindex/raw.sqlite")
    # on a read-only copy, without the raw-text units of the locked-away contours, as graph-tools serves it
    units = SC.Gate(os.path.join(os.environ.get("CIRCLES_DIR", "/circles"), "sealed"), None).units if SC.active() else None
    raw = R.RawIndex(os.environ.get("VAULT_DIR", "/vault"), db, ask.SKIP_DIRS, withheld=units) if db else None
    if raw is not None and not raw.status().get("ready"):
        raw = None                              # no index yet: facts with their episodes only
    s = run(E.from_env().driver, raw, P.from_env(), request, args.people, raw_mod=R)
    print("memory_evidence: " + ", ".join(f"{k} {v}" for k, v in s.items()) +
          ("" if raw is not None else " (no raw index: facts only)"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
