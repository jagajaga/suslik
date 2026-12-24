# SPDX-License-Identifier: AGPL-3.0-only
"""desk-export (docs/CIRCLES.md §7.4): the quote rows of the release store, and nothing else. It holds the shared
Bolt user, so it signs no busy/free bit; every row it signs is bound to an owner-signed hash in log/release/, which
the senders check again.

    export.py run       verify the chains, read the marks, sign quote rows, manifests and release-head/
    export.py dirty     the `desk-dirty` 1-minute trigger: exit 0 when a run is due, 3 when not

For every person with a quote intent allowed, and every statement or quotable fact the owner marked for them:

- **statements**: the text is the `log/content/` row whose salted hash the `statement.mark` binds;
- **facts**: the edge's text from the graph must hash to the `quote.mark`'s sha256, else the mark has lapsed: its
  fact is quoted no more, and nothing asks the owner (he marks the new text again if he wants it quoted);
- the mark's contours must all be allowed for this person, live and not `never_out` (and `quotable_ok` for a fact);
  a contour with `separate_storage` (in the log or the definitions) needs the keyring;
- the text must be in canonical form, and the person check (the registry snapshot and the graph's person nodes) must
  find no one else in it. A registry snapshot that cannot be read stops the export.
- With a phase-5 keyring socket configured, each fact is unwrapped through `POST /v1/unwrap` (PROTOCOL.md §12) and a
  refused item is skipped.

**Part rows** (`k: "part"`), for a person in a circle signed with `policy.set3`: each fact of his memory the
labeller sorted (labels/labels.db, the owner's definitions defs/defs.json, by graph-tools/contours.py's own rule,
`part_fact`: sorted, no never_out part; it may name other people) that one of the person's circles ticks
(ticks.fact_in: a part of it ticked, the fact not in its facts_off, and a private one, a password or
a login (ticks.starts_unticked), only when in its facts_on). Not a quote: the drafter alone reads it (the senders refuse it in an answer), so a
draft from it goes only with the owner's approval of that answer. Picked by the person's open questions only
(desk-core's wants, desk-open/wants/, wants.py): the graph's facts that hold a word of the question (a long word by its
first letters), ranked by BM25 with idf over the whole graph, and the facts nearest the question's meaning (the graph's
vector index, asked with the question's vector from the graph's own embedder: "car" finds the fact that says "Porsche",
in any of his languages), the two rankings joined (score_of), the best PART_ROWS_PER_ASK a question that one of the
person's circles shares; no embedder: by words alone. The manifest's `asked` says which questions this run looked at,
its `picked` which rows it picked for each, best first. No question: no part row. A
part in separate storage gives none. Only the labels of those facts are read, by key.

Layout written (frontdesk/core_release.py reads it): release/<person>/quotes/<sha256(id)>.json,
release/<person>/parts/<sha256(id)>.json, release/<person>/manifest.json, release-head/head.json, digest/export/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import importlib.util
import json
import math
import os
import re
import socket
import sys
import urllib.request

import canonical as CN
import chains as CH
import compkey
import desk_digest as DG
import desk_people as PE
import job_status as JS
import proto as P
import reader as RD
import render as R
import sender as S
import ticks as TK
import wants as WN

NAME = "desk-export"
AUTO = "auto"                           # the label rows graph-tools/contour_parts.py makes (its AUTO)
PART_ROWS = 2000                        # a person's part rows at most, over all of their open questions
PART_ROWS_PER_ASK = 120                 # a question's part rows at most, the best by score_of
NEAR = 600                              # the facts nearest a question's meaning looked at, of all of his
EMBED_TIMEOUT_S = 60      # its first question after a start takes longest; nobody waits on this job
RANK_K = 20                             # how fast a place in one ranking counts less (score_of)
RECENT_SHARE, RECENT_YEARS = 0.3, 2.0   # the share of a score a fact loses with age, most of it in this many years
UNDATED_YEARS = 6                       # a fact with no date counts as this old
ENDED_SHARE = 0.5                       # a fact that says it is over counts this much: after those that still hold
BM25_K1, BM25_B = 1.2, 0.75
IMPORTANCE_LIFT = 0.05                  # a fact's score, times 1 + this a step of importance above 3 (5: +10%)
# a stem in more than this share of his facts picks nothing worth reading ("the", "and" in any language): left out of
# the search, with no word list. Counts are kept in desk-export's state for DF_KEEP_MS (one pass over the graph).
DF_COMMON, DF_FLOOR, DF_KEEP_MS = 0.02, 1000, 24 * 3600 * 1000      # never common under DF_FLOOR facts
NOT_AFTER_MS = 2 * 3600 * 1000
EVERY_MS = 15 * 60 * 1000
_SAFE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


# ------------------------------------------------------------------------------------------------ inputs

def content_row(circles_dir: str, h: str) -> tuple[str, str] | None:
    """(salt, text) of a content row whose file hashes to h; None once deleted."""
    try:
        P.unhex32(h)
        with open(os.path.join(circles_dir, "log", "content", f"{h}.cbor"), "rb") as f:
            raw = f.read(1 << 20)
    except (FileNotFoundError, P.ProtoError, OSError):
        return None
    if P.hx(raw) != h:
        return None
    row = P.dcbor_decode(raw)
    if not isinstance(row, dict) or set(row) != {"salt", "text"}:
        return None
    return row["salt"], row["text"]


def graph_facts(driver, uuids: list[str]) -> dict:
    """uuid -> fact text (and the keyring envelope, where phase 5 stores one) of RELATES_TO edges."""
    out = {}
    if driver is None or not uuids:
        return out
    with driver.session() as s:
        for r in s.run("UNWIND $keys AS k MATCH ()-[e:RELATES_TO {uuid: k}]->() "
                       "RETURN e.uuid AS uuid, e.fact AS fact, e.keyring_envelope AS envelope", keys=uuids):
            out[r["uuid"]] = {"text": r["fact"] or "", "envelope": r["envelope"]}
    return out


def _variants(stems: list) -> list:
    """What the graph matches each stem by. Memgraph's toLower folds Latin letters only, so a Cyrillic one is sent as
    it is, capitalised and in capitals too."""
    out = []
    for t in stems:
        for v in (t, t[:1].upper() + t[1:], t.upper()):
            if v not in out:
                out.append(v)
    return out


def day_of(at) -> str | None:
    """The date of a time the graph wrote ("2020-11-05T10:55:00…"), None without one."""
    s = str(at or "")[:10]
    return s if S.iso_day(s) else None


def graph_candidates(driver, words: list) -> dict:
    """uuid -> {text, since, ended (the days the graph has it true from and to)} of every RELATES_TO edge whose text holds one of the words' stems (wants.stem): all of them, so
    a stem's count among them is its count in the whole graph (BM25's idf). A fact a newer one replaced (expired_at
    set) is left out; one about something that has ended (invalid_at) stays, a good answer to "how was it"."""
    stems = sorted({WN.stem(w) for w in words})
    out = {}
    if driver is None or not stems:
        return out
    with driver.session() as s:
        for r in s.run("MATCH ()-[e:RELATES_TO]->() WHERE e.expired_at IS NULL "
                       "AND any(t IN $ts WHERE toLower(e.fact) CONTAINS t) RETURN e.uuid AS uuid, e.fact AS fact, "
                       "toString(e.valid_at) AS since, toString(e.invalid_at) AS ended", ts=_variants(stems)):
            if r["uuid"]:
                out[r["uuid"]] = {"text": r["fact"] or "", "envelope": None, "since": day_of(r.get("since")),
                                  "ended": day_of(r.get("ended"))}
    return out


def question_vectors(wants: list, url: str | None = None, opener=urllib.request.urlopen) -> dict:
    """ask -> the vector of its question's text, from the graph's own embedder (stack/compose.yml `embedder`, on the
    internal graph network); {} without one: the facts are then picked by words alone."""
    asked = [w for w in wants if w["text"]]
    if not asked:
        return {}
    url = url or os.environ.get("EMBEDDER_URL") or "http://embedder:8000/v1/embeddings"
    try:
        req = urllib.request.Request(url, json.dumps({"model": "voyage-4-nano", "input": [w["text"] for w in asked]}).encode(),
                                     {"content-type": "application/json"})
        with opener(req, timeout=EMBED_TIMEOUT_S) as r:
            data = json.load(r)["data"]
        got = {asked[d["index"]]["ask"]: [float(x) for x in d["embedding"]] for d in data}
    except (OSError, ValueError, KeyError, TypeError, IndexError, http.client.HTTPException) as e:
        print(f"desk-export: no embedder ({type(e).__name__}): facts are picked by words alone")
        return {}
    return got


def graph_nearest(driver, vector: list) -> dict:
    """uuid -> {text, since, ended, near} of the NEAR facts nearest a question's vector, `near` their place in that
    order (0: the nearest), replaced ones left out. {} when the graph has no such index."""
    out: dict = {}
    try:
        with driver.session() as s:
            for r in s.run('CALL vector_search.search_edges("edge_fact_embedding", $k, $v) YIELD edge, similarity '
                           "WITH edge, similarity WHERE edge.expired_at IS NULL "
                           "RETURN edge.uuid AS uuid, edge.fact AS fact, toString(edge.valid_at) AS since, "
                           "toString(edge.invalid_at) AS ended ORDER BY similarity DESC", k=NEAR, v=vector):
                if r["uuid"]:
                    out[r["uuid"]] = {"text": r["fact"] or "", "envelope": None, "since": day_of(r.get("since")),
                                      "ended": day_of(r.get("ended")), "near": len(out)}
    except Exception as e:               # noqa: BLE001 - the words' own search still answers, or says the graph is down
        print(f"desk-export: no search by meaning ({type(e).__name__})")
        return {}
    return out


def score_of(word_place, near_place, imp: int, since: str | None, today: dt.date, ended: str | None = None) -> float:
    """One fact's score for one question: its places in the two rankings (None: not in it), a little more for an
    important fact and for a recent one ("which car do you drive": this year's, not the one from 2020), and less for
    one that is over (a question about the past still gets it, with its end date)."""
    places = sum(1 / (RANK_K + p) for p in (word_place, near_place) if p is not None)
    years = max(0, (today - dt.date.fromisoformat(since)).days) / 365 if since else UNDATED_YEARS
    places *= ENDED_SHARE if ended and ended <= today.isoformat() else 1
    return places * (1 + IMPORTANCE_LIFT * (imp - 3)) * (1 - RECENT_SHARE + RECENT_SHARE * math.exp(-years / RECENT_YEARS))


def graph_df(driver, stems: list) -> dict:
    """stem -> how many facts hold it (its variants' counts summed: an upper bound), in one pass over the graph."""
    out = {t: 0 for t in stems}
    if driver is None or not stems:
        return out
    owner = {}
    for t in stems:
        for v in _variants([t]):
            owner.setdefault(v, t)
    with driver.session() as s:
        for r in s.run("MATCH ()-[e:RELATES_TO]->() WITH toLower(e.fact) AS f UNWIND $ts AS t WITH t, f "
                       "WHERE f CONTAINS t RETURN t AS t, count(*) AS n", ts=sorted(owner)):
            if r["t"] in owner:
                out[owner[r["t"]]] += int(r["n"] or 0)
    return out


def searched(driver, wants: list, total: int, state_dir: str, now: int) -> list:
    """The wants with the words desk-export searches by: each word whose stem more than DF_COMMON of his facts hold is
    left out (the rarest one stays when all are), the counts read from state_dir/df.json while under DF_KEEP_MS old."""
    path = os.path.join(state_dir, "df.json")
    try:
        with open(path, encoding="utf-8") as f:
            kept = {k: v for k, v in json.load(f).items() if isinstance(v, list) and len(v) == 2
                    and all(isinstance(x, int) for x in v) and 0 <= now - v[1] < DF_KEEP_MS}
    except (OSError, ValueError, AttributeError):
        kept = {}
    need = sorted({WN.stem(x) for w in wants for x in w["words"]} - set(kept))
    if need:
        kept.update({t: [n, now] for t, n in graph_df(driver, need).items()})
        RD.write_json(path, kept)
    out = []
    for w in wants:
        df = {x: kept.get(WN.stem(x), [0, now])[0] for x in w["words"]}
        words = [x for x in w["words"] if df[x] <= max(DF_COMMON * total, DF_FLOOR)]
        if not words and w["words"]:
            words = [min(w["words"], key=lambda x: (df[x], x))]
        out.append({**w, "words": words})
    return out


def graph_total(driver) -> int:
    """How many facts the graph holds (BM25's N)."""
    with driver.session() as s:
        got = list(s.run("MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS n"))
    return int(got[0]["n"]) if got and got[0]["n"] else 0


def defs_separate(circles_dir: str) -> set:
    """Contours the owner's definitions (defs/defs.json) keep in separate storage. The gateway writes the file at its
    own start, so one that cannot be read is no empty one: nothing is signed."""
    try:
        with open(os.path.join(circles_dir, "defs", "defs.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {c["id"] for c in d.get("contours", []) if c.get("separate_storage")}
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as e:
        raise RD.NotReady("the definitions (defs/defs.json) cannot be read") from e


def contours_rule():
    """graph-tools/contours.py, the one rule for an item's effective contours (mounted read-only beside the app)."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "graph-tools", "contours.py")
    spec = importlib.util.spec_from_file_location("graph_tools_contours", path)
    if spec is None or spec.loader is None or not os.path.exists(path):
        raise RD.NotReady("graph-tools/contours.py is not mounted")
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                  # its dataclasses look their module up while they are made
    spec.loader.exec_module(mod)
    return mod


def part_labels(circles_dir: str, C, keys) -> tuple:
    """(the owner's definitions, {(kind, key): label row}, {key: when}) of the labeller's snapshot, for these facts and
    the conversations they come from only, looked up by key (never all of his labels); no snapshot yet is no label."""
    defs = C.load_defs(os.path.join(circles_dir, "defs", "defs.json"))
    con = C.open_snapshot(os.path.join(circles_dir, "labels", "labels.db"))
    rows, at = {}, {}
    if con is None:
        return defs, rows, at

    def fetch(kind: str, ks: list) -> None:
        for i in range(0, len(ks), 500):
            part = ks[i:i + 500]
            for r in con.execute(f"SELECT * FROM label WHERE kind=? AND key IN ({','.join('?' * len(part))})",
                                 [kind, *part]):
                rows[(r["kind"], r["key"])] = C.row_from(r)
                at[r["key"]] = r["at"] or 0
    try:
        fetch("edge", sorted(set(keys)))
        fetch("episode", sorted({e for (kind, _), r in rows.items() if kind == "edge" for e in r.episodes or []}))
    finally:
        con.close()
    return defs, rows, at


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 30):
        super().__init__("keyring", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def keyring_unwrap(sock_path: str, token: str, items: list[dict]) -> dict:
    """POST /v1/unwrap {items: [{ref, envelope}]} -> {ref: data}; refused refs are absent (PROTOCOL.md §12)."""
    if not items:
        return {}
    c = _UnixHTTP(sock_path)
    try:
        c.request("POST", "/v1/unwrap", body=json.dumps({"items": items}),
                  headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        r = c.getresponse()
        if r.status != 200:
            return {}
        data = json.loads(r.read(16 << 20))
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        c.close()
    return {i["ref"]: i["data"] for i in data.get("items", []) if isinstance(i, dict) and "data" in i
            and isinstance(i.get("data"), str)}


# ------------------------------------------------------------------------------------------------ the rows

def quote_people(rel: S.ReleaseState) -> dict:
    """Everyone in a circle that allows a quote intent: person -> policy (the union of their circles, with `each`)."""
    out = {}
    for circle, ppl in rel.members.items():
        for p in ppl:
            pol = rel.policy_for(p)
            if _SAFE.match(p) and any(R.rank(i, pol["intents"].get(i, "none")) > 0 for i in R.QUOTE_INTENTS):
                out[p] = pol
    return out


def compute(st: CH.State, circles_dir: str, check: PE.PersonCheck, facts: dict, separate: set,
            keyring: dict | None) -> dict:
    """{person: [quote row objects]} and the lapsed fact marks. `keyring` is None without a keyring, else the
    unwrapped texts by ref."""
    rel = S.release_state(st)
    owner_lang = (rel.owner or {}).get("lang") or "en"
    separate = separate | {c for c, d in rel.contours.items() if d.get("separate_storage")}
    texts: dict = {}
    lapsed = []
    for h, m in rel.statements.items():
        row = content_row(circles_dir, m["sha"])
        if row is not None:
            texts[h] = ("statement", m["obj"].split(":", 1)[1], row[1], row[0], m["sha"], m)
    for h, m in rel.quotes.items():
        key = m["key"]
        if not key.startswith("edge:"):
            continue
        uuid = key[5:]
        f = facts.get(uuid)
        text = None
        if keyring is not None:
            text = keyring.get(key)
            if text is None:
                continue                                   # refused by the keyring: never exported
        elif f is not None:
            text = f["text"]
        if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != m["sha256"]:
            lapsed.append(m)
            continue
        texts[h] = ("fact", key, text, None, m["sha256"], m)
    out: dict = {}
    for person, pol in quote_people(rel).items():
        rows = []
        for h, (kind, sid, text, salt, sha, m) in sorted(texts.items(), key=lambda kv: kv[1][1]):
            if not m["contours"] or not rel.marks_hold(m["contours"], m["seq"]):
                continue                                   # a contour merged, split or deleted since the mark
            if any(c in separate for c in m["contours"]) and keyring is None:
                continue
            if not any(quote_ok(rel, person, one, m, kind == "fact") for one in S.each(pol)):
                continue                                   # no circle of theirs allows it alone
            if not CN.is_canonical(text, (owner_lang,)) or check.names_someone(text):
                continue
            rows.append({"v": 1, "k": "quote", "id": f"q:{person}:{sid}", "person": person, "kind": kind,
                         "text": text, "sha256": sha, "salt": salt, "mark": h})
        out[person] = rows
    return {"people": out, "lapsed": lapsed}


def quote_ok(rel: S.ReleaseState, person: str, one: dict, m: dict, for_fact: bool) -> bool:
    """A marked quote through ONE circle (an item of policy_for's `each`), as the senders check it: a quote intent,
    every contour of the mark allowed, and the mark's receivers, all in that circle."""
    return any(R.rank(i, one["intents"].get(i, "none")) > 0 for i in R.QUOTE_INTENTS) \
        and all(c in one["contours"] and rel.contour_ok(c, for_fact) for c in m["contours"]) \
        and rel.receives(person, m["receivers"], m["seq"], m["contours"], one.get("circle"))


def part_ok(one: dict, ref: str, cs: list, private: bool, rel: S.ReleaseState) -> bool:
    """A fact through ONE circle: every part of it still shareable, and its policy.set3 ticks it (ticks.fact_in;
    sender.check_part_row checks the same)."""
    parts = {c for c in one.get("parts") or {} if rel.contour_ok(c)}
    return all(rel.contour_ok(c) for c in cs) and TK.fact_in(
        ref, cs, private, parts, one.get("facts_off") or frozenset(), one.get("facts_on") or frozenset())


def part_people(rel: S.ReleaseState) -> dict:
    """Everyone in a circle signed with policy.set3 that has a part ticked: person -> policy."""
    out = {}
    for circle, ppl in rel.members.items():
        for p in ppl:
            pol = rel.policy_for(p)
            if _SAFE.match(p) and pol.get("parts"):
                out[p] = pol
    return out


def compute_parts(rel: S.ReleaseState, C, labels: tuple, facts: dict, check: PE.PersonCheck, separate: set,
                  wants: list, total: int | None = None, near: dict | None = None, now: int | None = None) -> tuple:
    """({person: [part row objects]}, {person: {ask: [row ids, best first]}}), for the people of `wants` (wants.py)
    only. `labels`: part_labels of `facts`; `facts`: uuid -> {text}, every fact of the graph that holds a stem of a
    want's words (graph_candidates) or is near its meaning (`near`: ask -> {uuid: place}, graph_nearest); `total`:
    how many facts the graph holds (BM25's N)."""
    today = dt.datetime.fromtimestamp((now if now is not None else RD.now_ms()) / 1000, dt.timezone.utc).date()
    defs, rows, at = labels
    episodes = {k: r for (kind, k), r in rows.items() if kind == "episode"}
    # A fact of an automatic part (graph-tools/contour_parts.py) is not held back for a source whose floor he never
    # confirmed: it is read as no floor (C.release_defs). It goes only through a circle whose policy.set3 ticks it: a
    # part of it ticked, the fact not unticked, and a private one (a password or a login: ticks.starts_unticked)
    # only where he ticked it by itself. A fact that names someone else is kept: "Where do you
    # know Dana from?" is answered from what his circles share (the owner, 2026-12-21). A part row goes only to the
    # drafter, and its draft only with his approval.
    auto_defs = C.release_defs(defs, rows.values())
    ok = []                                       # (when, key, text, contours, tier, never)
    for (kind, key), row in rows.items():
        f = facts.get(key)
        if kind != "edge" or f is None:
            continue
        text = f["text"]
        got = C.part_fact(row, defs, auto_defs, episodes, C.sha256(text))
        if got is None:
            continue
        cs = got[0]
        if any(c in separate for c in cs) or not CN.is_canonical(text, CN.packs()):
            continue
        ok.append((-int(at.get(key) or 0), key, text, cs, row.tier, sorted(row.never), C.important(row),
                   row.importance))
    ok.sort()
    # BM25 over the candidates: each stem's count among them is its count in the graph (graph_candidates)
    folded = {k: f["text"].casefold() for k, f in facts.items()}
    n = max(total or 0, len(folded), 1)
    avgdl = (sum(len(t.split()) for t in folded.values()) / len(folded)) if folded else 1.0
    df: dict = {}
    out: dict = {}
    picked: dict = {}
    people = part_people(rel)
    for w in wants:
        close = (near or {}).get(w["ask"]) or {}
        pol = people.get(w["person"])
        if pol is None:
            continue
        stems = sorted({WN.stem(x) for x in w["words"]})
        for t in stems:
            if t not in df:
                df[t] = sum(1 for x in folded.values() if t in x)
        idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in stems}
        scored = []
        for when, key, text, cs, tier, never, important, imp in ok:
            body = folded[key]
            dl = len(body.split()) or 1
            score = 0.0
            for t in stems:
                tf = body.count(t)
                if tf:
                    score += idf[t] * tf * (BM25_K1 + 1) / (tf + BM25_K1 * (1 - BM25_B + BM25_B * dl / avgdl))
            ref = f"edge:{key}"
            # an unimportant fact (C.important) only through a circle where he ticked it by itself
            if (score > 0 or key in close) and any(part_ok(one, ref, cs, TK.starts_unticked(never), rel)
                                 and (important or ref in (one.get("facts_on") or ())) for one in S.each(pol)):
                scored.append((-score, when, key, text, cs, tier, never, imp or C.IMPORTANT_FROM))
        scored.sort()
        words = {x[2]: i for i, x in enumerate(x for x in scored if x[0] < 0)}      # its place by words, then by meaning
        nearest = {k: i for i, k in enumerate(sorted((x[2] for x in scored if x[2] in close), key=close.get))}
        scored.sort(key=lambda x: (-score_of(words.get(x[2]), nearest.get(x[2]), x[7], facts[x[2]].get("since"), today,
                                             facts[x[2]].get("ended")), x[1], x[2]))
        once: dict = {}                              # the same words again are the same fact: the best one is enough
        for x in scored:
            once.setdefault(" ".join(re.findall(r"\w+", folded[x[2]])) or x[2], x)
        scored = list(once.values())
        mine = out.setdefault(w["person"], [])
        have = {o["key"] for o in mine}
        best = picked.setdefault(w["person"], {}).setdefault(w["ask"], [])
        for _, _, key, text, cs, tier, never, _ in scored[:PART_ROWS_PER_ASK]:
            if f"edge:{key}" not in have and len(mine) < PART_ROWS:
                have.add(f"edge:{key}")
                mine.append({"v": 1, "k": "part", "id": f"p:{w['person']}:edge:{key}", "person": w["person"],
                             "key": f"edge:{key}", "contours": cs, "tier": tier, "never": never,
                             "private": TK.starts_unticked(never), "text": text, "sha256": C.sha256(text),
                             "since": facts[key].get("since"), "ended": facts[key].get("ended")})
            if f"edge:{key}" in have:
                best.append(f"p:{w['person']}:edge:{key}")
    return out, picked


def run(circles_dir: str, driver=None, now: int | None = None, state_dir: str | None = None) -> dict:
    now = now or RD.now_ms()
    state_dir = state_dir or os.path.join(circles_dir, "desk-export")
    priv = compkey.load_or_make(circles_dir, NAME)
    st = RD.open_logs(circles_dir, NAME, now)
    if st.components.get(NAME) != P.pub_of(priv):
        raise RD.NotReady("desk-export's key is not enrolled")
    try:
        registry = PE.load_registry(circles_dir)
    except PE.NoSnapshot as e:
        raise RD.NotReady("the registry snapshot cannot be read") from e
    if driver is None:                   # no graph: no person nodes to check against, and every fact would lapse
        raise RD.NotReady("the graph is not configured")
    rel = S.release_state(st)
    uuids = sorted({m["key"][5:] for m in rel.quotes.values() if m["key"].startswith("edge:")})
    # the open questions of people with some part ticked (desk-core's wants): their facts are picked by their words
    people = part_people(rel)
    wants = WN.read_all(circles_dir)
    wanted = [w for w in wants if w["person"] in people]
    C = contours_rule() if wanted else None
    candidates, near, total = {}, {}, 0
    try:
        others, owner = PE.graph_person_names(driver)
        facts = graph_facts(driver, uuids)
        total = graph_total(driver) if wanted else 0
        wanted = searched(driver, wanted, total, state_dir, now) if wanted else []
        for w in wanted:
            candidates.update(graph_candidates(driver, w["words"]))
        for ask, vector in question_vectors(wanted).items():
            found = graph_nearest(driver, vector)
            near[ask] = {u: f["near"] for u, f in found.items()}
            candidates.update({u: f for u, f in found.items() if u not in candidates})
    except Exception as e:               # noqa: BLE001 - the graph is down: release and lapse nothing this run
        raise RD.NotReady("the graph cannot be read") from e
    labels = part_labels(circles_dir, C, sorted(candidates)) if C is not None else None
    check = PE.PersonCheck(registry, others, owner)
    keyring = None
    sock = os.environ.get("KEYRING_SOCK", "")
    if sock:
        try:
            with open(os.environ.get("KEYRING_TOKEN_FILE", os.path.join(os.path.dirname(sock), "token")),
                      encoding="ascii") as f:
                token = f.read().strip()
        except OSError as e:
            raise RD.NotReady("the keyring is configured but its token cannot be read") from e
        keyring = keyring_unwrap(sock, token, [{"ref": f"edge:{u}", "envelope": facts.get(u, {}).get("envelope")}
                                               for u in uuids])
    separate = defs_separate(circles_dir)
    out = compute(st, circles_dir, check, facts, separate, keyring)
    parts, picked = compute_parts(rel, C, labels, candidates, check, separate | {c for c, d in rel.contours.items()
                                                                         if d.get("separate_storage")},
                          wanted, total, near, now) if C else ({}, {})
    asked: dict = {}
    for w in wants:          # what desk-core waits for before it drafts (core_desk context_rows); every one, so a
        asked.setdefault(w["person"], {})[w["ask"]] = w["at"]      # question with nothing ticked keeps no run due
    seq = RD.Counter(os.path.join(state_dir, "export_seq.json")).next()
    fresh = {"export_seq": seq, "heads": dict(st.heads), "not_after": now + NOT_AFTER_MS}
    rel_dir = os.path.join(circles_dir, "release")
    keep: set = set()
    for person in sorted(set(out["people"]) | set(parts) | set(asked)):
        rows = out["people"].get(person, [])
        for sub, objs in (("quotes", rows), ("parts", parts.get(person, []))):
            for o in objs:
                path = os.path.join(rel_dir, person, sub, f"{hashlib.sha256(o['id'].encode()).hexdigest()}.json")
                RD.write_json(path, compkey.sign_obj(priv, NAME, "row", {**o, **fresh}))
                keep.add(path)
        words = [len(o["text"].split()) for o in rows]
        path = os.path.join(rel_dir, person, "manifest.json")
        RD.write_json(path, compkey.sign_obj(priv, NAME, "manifest", {
            "v": 1, "k": "manifest", "person": person, "from": None, "to": None, "trips": [],
            "quotes": [o["id"] for o in rows], "parts": [o["id"] for o in parts.get(person, [])],
            "asked": asked.get(person, {}), "picked": picked.get(person, {}),
            "quote_stats": {"n": len(rows), "avgdl": (sum(words) * 1000 // len(words)) if words else 0},
            **fresh}))
        keep.add(path)
    RD.prune(rel_dir, keep)
    RD.write_json(os.path.join(circles_dir, "release-head", "head.json"), compkey.sign_obj(priv, NAME, "head", {
        "v": 1, "k": "head", "signer": NAME, "export_seq": seq, "heads": dict(st.heads), "at": now,
        "not_after": now + NOT_AFTER_MS}))
    DG.publish(circles_dir, NAME, "export", priv, st, [], state_dir, now)     # drops what an older run asked
    RD.sign_mark(circles_dir, NAME, priv, st, now)
    return {"people": len(set(out["people"]) | set(parts) | set(asked)), "rows": sum(len(r) for r in out["people"].values()),
            "parts": sum(len(r) for r in parts.values()), "lapsed": len(out["lapsed"]), "export_seq": seq}


# ------------------------------------------------------------------------------------------------ desk-dirty

def dirty(circles_dir: str, heads_file: str, now: int) -> bool:
    """A run is due when desk-core's published heads differ from desk-export's mark, or the release head is older
    than 15 minutes (frontdesk/dirty.py, which the scheduler runs on the host)."""
    import dirty as DT
    return DT.due(circles_dir, NAME, heads_file, DT.HEAD_OF[NAME], EVERY_MS, now)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="export", description="desk-export: sign the quote rows of the release store.")
    ap.add_argument("cmd", choices=("run", "dirty"))
    ap.add_argument("--circles", default=os.environ.get("CIRCLES_DIR", "/circles"))
    ap.add_argument("--heads", default="", help="dirty: desk-core's published heads file")
    a = ap.parse_args(argv)
    if a.cmd == "dirty":
        heads = a.heads or os.path.join(a.circles, "desk", "heads.json")
        return 0 if dirty(a.circles, heads, RD.now_ms()) else 3
    driver = RD.graph_driver()
    try:
        r = run(a.circles, driver)
    except RD.NotReady as e:
        print(f"desk-export: nothing signed: {e}")
        return JS.WAITING
    finally:
        if driver is not None:
            driver.close()
    print(f"desk-export: {r['people']} people, {r['rows']} quote rows, {r['lapsed']} lapsed, run {r['export_seq']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
