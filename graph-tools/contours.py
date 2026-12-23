# SPDX-License-Identifier: AGPL-3.0-only
"""Contours: the owner's own sensitivity labels on his memory, and what an item's labels add up to (docs/CIRCLES.md §5).

Pure logic, shared by the labelling job (contour_label.py) and graph-tools's owner routes (server.py, /circles/*). No
model, no graph, no network: what comes in is plain data, so every rule here is tested on its own
(tests/test_contours.py).

Inputs:

- **The definitions** (`Defs`), published by the gateway as `defs/defs.json` after every change the owner makes:
  his contours (id, name, description, version, flags; a deleted one keeps its row, with `merged_into` when it was
  merged), the confirmed source floors, his label overrides and quotable marks.
- **Label rows** (`labels/labels.db`, written by contour_label.py): per item, the contours the model returned with
  their confidences, the versions of the contours it was labelled against, and the model's and the graph's
  "names someone else" flag.

The rules (§5.1-§5.4), each fail-closed:

- **Strictest wins.** An item's effective contours are the union of its own labels, its source's floor and, for a
  fact, every effective contour of the conversations it came from. Releasable means every effective contour is allowed.
- **Unsorted** (releases nothing, under any policy): no label row; an unconfirmed floor; a contour between the low
  floor (0.2) and the threshold (0.7); labels made against an older description, or before a contour was added; a
  label naming a deleted (not merged) contour, even beside others; an empty label set with an empty floor.
- **Names someone else** (`mentions_others`) is the model's flag or the graph's; nothing clears it.
- **never_out**: an item with such a contour is never released.
- **The owner's own labels** replace the model's for that item and text, never go below the floor, and never clear
  `mentions_others`.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import dataclasses
from dataclasses import dataclass, field

THRESHOLD = 0.7      # a contour at or above it counts as sure
LOW = 0.2            # below it a returned contour is dropped; between LOW and THRESHOLD the item is unsorted

# Why an item is unsorted (protocol ids, never shown: the gateway words them).
NO_LABEL, NO_FLOOR, UNSURE, STALE, DELETED, EMPTY, CHANGED = (
    "no_label", "no_floor", "unsure", "stale", "deleted", "empty", "changed")


def sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Contour:
    id: str
    name: str
    description: str = ""
    version: int = 1
    rank: int = 0
    never_out: bool = False
    quotable_ok: bool = False
    separate_storage: bool = False  # phase 5: kept encrypted under its own key (docs/CIRCLES.md §11)
    created_seq: int = 0
    origin: str = "add"            # proposal | add | split | merge: a split's children do not queue every item
    deleted: bool = False
    merged_into: str | None = None


@dataclass
class Defs:
    contours: dict = field(default_factory=dict)           # id -> Contour (deleted ones too)
    floors: dict = field(default_factory=dict)             # source -> [ids], confirmed only
    overrides: dict = field(default_factory=dict)          # (kind, key, sha256) -> [ids]
    marks: set = field(default_factory=set)                # (key, sha256) of facts marked "may be quoted"
    seq: int = 0
    wants: dict = field(default_factory=dict)              # what the owner asked the job for: {"propose": seq}

    def live(self) -> list:
        """The contours in force, in the owner's order."""
        return sorted((c for c in self.contours.values() if not c.deleted), key=lambda c: (c.rank, c.created_seq, c.id))

    def resolve(self, cid: str) -> str | None:
        """The live contour an id stands for now (through merges), or None when it was deleted or split or is
        unknown. A merge chain is followed at most as long as there are contours."""
        seen = 0
        while cid in self.contours and seen <= len(self.contours):
            c = self.contours[cid]
            if not c.deleted:
                return cid
            if not c.merged_into:
                return None
            cid, seen = c.merged_into, seen + 1
        return None

    def newest_added(self) -> int:
        """The sequence of the newest contour whose arrival queues every item (an added one, not a split's child)."""
        return max((c.created_seq for c in self.live() if c.origin == "add"), default=0)

    def floor(self, source: str):
        """(confirmed, ids) for a source's floor. A floor naming a deleted or split contour is unconfirmed again: a
        delete must never weaken an item, so the owner confirms that source anew. An item of several sources ("a+b":
        a raw-text unit of a folder several sources feed) carries every one's floor, and is confirmed when all are."""
        if "+" in source:
            parts = [self.floor(s) for s in source.split("+")]
            if not all(ok for ok, _ in parts):
                return False, frozenset()
            return True, frozenset().union(*(ids for _, ids in parts))
        if source not in self.floors:
            return False, frozenset()
        out = set()
        for cid in self.floors[source]:
            live = self.resolve(cid)
            if live is None:
                return False, frozenset()
            out.add(live)
        return True, frozenset(out)


def load_defs(path: str) -> Defs:
    """defs.json as Defs. A missing file is no contours at all (everything unsorted); a broken one raises."""
    if not path or not os.path.exists(path):
        return Defs()
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return defs_from(raw)


def defs_from(raw: dict) -> Defs:
    d = Defs(seq=int(raw.get("seq") or 0), wants=dict(raw.get("wants") or {}))
    for c in raw.get("contours") or []:
        d.contours[c["id"]] = Contour(
            id=c["id"], name=str(c.get("name") or ""), description=str(c.get("description") or ""),
            version=int(c.get("version") or 1), rank=int(c.get("rank") or 0), never_out=bool(c.get("never_out")),
            quotable_ok=bool(c.get("quotable_ok")), separate_storage=bool(c.get("separate_storage")),
            created_seq=int(c.get("created_seq") or 0),
            origin=str(c.get("origin") or "add"), deleted=bool(c.get("deleted")), merged_into=c.get("merged_into"))
    d.floors = {str(k): list(v or []) for k, v in (raw.get("floors") or {}).items()}
    for o in raw.get("overrides") or []:
        d.overrides[(o["kind"], o["key"], o["sha256"])] = list(o.get("contours") or [])
    d.marks = {(m["key"], m["sha256"]) for m in raw.get("marks") or []}
    return d


@dataclass
class Row:
    """One item's label row (labels.db)."""
    kind: str                      # edge | episode | unit
    key: str                       # uuid; "path#unit" for a raw-text unit
    sha256: str                    # of the text it was labelled from
    contours: list                 # [[id, conf], ...] as the model returned them (>= LOW)
    contour_v: dict                # id -> the version it was labelled against, for every live contour then
    known_seq: int                 # the newest added contour's sequence when it was labelled
    source: str
    mentions_others: bool = False  # the model's flag or the graph's, never cleared
    states_detail: bool = False
    episodes: list = field(default_factory=list)   # a fact's conversations
    labelled_at: int = 0
    # how much a fact tells (1 general, 2 specific, 3 detailed) and the never-without-asking categories it touches
    # (frontdesk/circle_parts.json `never`, `by: labeller`); None: labelled before the job asked, so it waits for a
    # label again and desk-export signs nothing of it
    tier: int | None = None
    never: list | None = None
    by: str = ""                   # who made the row: "auto" for graph-tools/contour_parts.py's (export.compute_parts)
    # how much the fact matters, 1 noise to 5 key (graph-tools/fact_importance.py), for this very text; None: not
    # scored yet (important: in)
    importance: int | None = None


@dataclass(frozen=True)
class Effective:
    contours: frozenset
    unsorted: bool
    why: tuple = ()                # reasons it is unsorted
    mentions_others: bool = False
    never_out: bool = False
    by: str = "model"              # floor | model | owner: who put the item's own labels there
    unsure: tuple = ()             # (id, conf) between LOW and THRESHOLD


UNSORTED = Effective(frozenset(), True, (NO_LABEL,))


def own(row: Row | None, defs: Defs, current_sha: str | None = None) -> Effective:
    """An item's own effective contours: its labels (the owner's, else the model's) joined to its source's floor."""
    if row is None:
        return UNSORTED
    why = []
    confirmed, floor = defs.floor(row.source)
    if not confirmed:
        why.append(NO_FLOOR)
    if current_sha is not None and current_sha != row.sha256:
        why.append(CHANGED)
    chosen = defs.overrides.get((row.kind, row.key, row.sha256))
    out, unsure, by = set(floor), [], "floor"
    if chosen is not None:
        by = "owner"
        for cid in chosen:
            live = defs.resolve(cid)
            if live is None:
                why.append(DELETED)
            else:
                out.add(live)
    else:
        newest = defs.newest_added()
        if row.known_seq < newest:
            why.append(STALE)
        model = set()
        for cid, conf in row.contours:
            c = defs.contours.get(cid)
            live = defs.resolve(cid)
            if c is None or live is None:
                why.append(DELETED)
                continue
            if int(row.contour_v.get(cid, -1)) != c.version:
                why.append(STALE)
            if conf < LOW:
                continue
            model.add(live)
            if conf < THRESHOLD:
                unsure.append((live, float(conf)))
        if unsure:
            why.append(UNSURE)
        if model - floor:
            by = "model"
        out |= model
    if not out and not why:
        why.append(EMPTY)
    never = any(defs.contours[c].never_out for c in out if c in defs.contours)
    return Effective(frozenset(out), bool(why), tuple(dict.fromkeys(why)), bool(row.mentions_others), never, by,
                     tuple(unsure))


def join(*parts: Effective) -> Effective:
    """Strictest wins: the union of contours, unsorted if any part is, and every flag of any part."""
    if not parts:
        return UNSORTED
    why = []
    for p in parts:
        why.extend(p.why)
    return Effective(frozenset().union(*(p.contours for p in parts)), any(p.unsorted for p in parts),
                     tuple(dict.fromkeys(why)), any(p.mentions_others for p in parts), any(p.never_out for p in parts),
                     parts[0].by, tuple(u for p in parts for u in p.unsure))


def effective(row: Row | None, defs: Defs, episodes: dict, current_sha: str | None = None) -> Effective:
    """An item's effective contours. For a fact: its own, joined with each of its conversations' (a conversation with
    no row makes the fact unsorted). episodes: uuid -> Row."""
    mine = own(row, defs, current_sha)
    if row is None or row.kind != "edge":
        return mine
    if not row.episodes:
        return mine
    return join(mine, *(own(episodes.get(u), defs) for u in row.episodes))


BY_AUTO = "auto"     # the label rows the parts job makes (contour_parts.py AUTO)


def release_defs(defs: Defs, rows) -> Defs:
    """The definitions a fact of an automatic part is read by (desk-export, and the facts the app lists for a part):
    a source whose floor he never confirmed reads as having none. `rows`: the snapshot's label rows."""
    srcs = {s for r in rows for s in (r.source or "").split("+") if s}
    return dataclasses.replace(defs, floors={**{s: [] for s in srcs}, **defs.floors})


WITH_TOPIC = frozenset({"money", "health", "beliefs"})       # frontdesk/ticks.py WITH_TOPIC, held to it by a test


def starts_unticked(never) -> bool:
    """Whether a fact of these never-without-asking categories stays out of a ticked topic until ticked by itself."""
    return not set(never) <= WITH_TOPIC


def part_fact(row: Row, defs: Defs, auto_defs: Defs, episodes: dict, current_sha: str | None = None):
    """(its parts sorted, private) of a fact as desk-export releases it to a circle that ticks it; None when no circle
    may have it: not a fact, labelled before the tier job, unsorted, of a never-shared part, or of no part. `private`:
    a password or a login (starts_unticked); a circle has such a fact only where he ticked it by itself
    (frontdesk/ticks.py fact_in)."""
    if row.kind != "edge" or row.tier is None or row.never is None:
        return None
    eff = effective(row, auto_defs if row.by == BY_AUTO else defs, episodes, current_sha)
    if eff.unsorted or eff.never_out or not eff.contours:
        return None
    return sorted(eff.contours), starts_unticked(row.never)


IMPORTANT_FROM = 3                 # a score below this is noise or trivial: in no circle (fact_importance.py)


def important(row: Row) -> bool:
    """Whether a fact may be in a circle by how much it matters: scored IMPORTANT_FROM or more, or not scored yet. The
    one rule every reader of a circle's facts applies beside part_fact: desk-export's pick (where the owner's tick of
    the fact by itself still wins), and the circles page's facts and counts (circles_api)."""
    return row.importance is None or row.importance >= IMPORTANT_FROM


def releasable(eff: Effective, allowed) -> bool:
    """Whether an item's content may go to someone whose policy allows these contours. Phase 1 has no such policy;
    this is the rule the later phases build on, and what the tests hold every other rule to."""
    allowed = frozenset(allowed or ())
    return (not eff.unsorted and not eff.mentions_others and not eff.never_out and bool(eff.contours)
            and eff.contours <= allowed)


def needs_label(row: Row | None, defs: Defs, current_sha: str) -> bool:
    """Whether the job should (re)label an item: no row, its text changed, a contour of its labels changed its
    description or was deleted or split, or a contour was added since. The owner's own labels for this text stand."""
    if row is None or row.sha256 != current_sha:
        return True
    if row.kind == "edge" and (row.tier is None or row.never is None):
        return True                    # a fact labelled before the job asked how much it tells
    if (row.kind, row.key, row.sha256) in defs.overrides:
        return any(defs.resolve(c) is None for c in defs.overrides[(row.kind, row.key, row.sha256)])
    if row.known_seq < defs.newest_added():
        return True
    for cid, _ in row.contours:
        c = defs.contours.get(cid)
        if c is None or defs.resolve(cid) is None or int(row.contour_v.get(cid, -1)) != c.version:
            return True
    return False


def quotable(eff: Effective, defs: Defs) -> tuple[bool, str | None]:
    """Whether the owner may mark a fact "may be quoted": sorted, about him only, never_out-free, and every contour
    quotable_ok. (False, reason id) otherwise."""
    if eff.unsorted:
        return False, "unsorted"
    if eff.mentions_others:
        return False, "mentions_others"
    if eff.never_out:
        return False, "never_out"
    if not eff.contours or not all(defs.contours[c].quotable_ok for c in eff.contours if c in defs.contours):
        return False, "not_quotable"
    return True, None


# ── labels.db ────────────────────────────────────────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS label (
  kind TEXT NOT NULL, key TEXT NOT NULL, sha256 TEXT NOT NULL,
  contours TEXT NOT NULL,            -- JSON [[id, conf], ...]
  by TEXT NOT NULL,                  -- model | floor
  conf REAL,                         -- the lowest kept confidence
  contour_v TEXT NOT NULL,           -- JSON {id: version}
  known_seq INTEGER NOT NULL,
  mentions_others INTEGER NOT NULL, states_detail INTEGER NOT NULL,
  source TEXT NOT NULL, episodes TEXT NOT NULL DEFAULT '[]', at INTEGER, labelled_at INTEGER NOT NULL,
  PRIMARY KEY (kind, key));
CREATE INDEX IF NOT EXISTS label_source ON label (source);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

# added to the published snapshot only (contour_label.Work.publish): the fact's importance where it was scored for the
# row's text; a snapshot from before has none (row_from reads it as None)
IMPORTANCE_COLUMN = ("importance", "INTEGER")
# added later, so a snapshot or a work database from before has none (row_from reads them as None)
TIER_COLUMNS = (("tier", "INTEGER"),      # 1 general, 2 specific, 3 detailed; NULL before the job asked
                ("never", "TEXT"))        # JSON [category, ...] of the never-without-asking list; NULL before


def add_tier_columns(db) -> None:
    have = {r[1] for r in db.execute("PRAGMA table_info(label)")}
    for name, kind in TIER_COLUMNS:
        if name not in have:
            db.execute(f"ALTER TABLE label ADD COLUMN {name} {kind}")


def row_from(r) -> Row:
    cols = r.keys()
    tier = r["tier"] if "tier" in cols else None
    never = json.loads(r["never"]) if "never" in cols and r["never"] is not None else None
    imp = r["importance"] if "importance" in cols else None
    return Row(kind=r["kind"], key=r["key"], sha256=r["sha256"], contours=json.loads(r["contours"]),
               contour_v=json.loads(r["contour_v"]), known_seq=int(r["known_seq"]), source=r["source"],
               mentions_others=bool(r["mentions_others"]), states_detail=bool(r["states_detail"]),
               episodes=json.loads(r["episodes"] or "[]"), labelled_at=int(r["labelled_at"] or 0),
               tier=tier if isinstance(tier, int) and 1 <= tier <= 3 else None,
               never=[str(c) for c in never] if isinstance(never, list) else None,
               by=str(r["by"] or "") if "by" in cols else "",
               importance=imp if isinstance(imp, int) and not isinstance(imp, bool) and 1 <= imp <= 5 else None)


def open_snapshot(path: str) -> sqlite3.Connection | None:
    """The published labels.db, read-only and immutable (it is renamed into place, never written afterwards), with
    trusted_schema off. None when there is none yet."""
    if not path or not os.path.exists(path):
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA trusted_schema=OFF")
    return con


# ── the review queue and the counts (Memory ▸ Contours) ──────────────────────────────────────────────────────────
SAMPLE_EVERY = 50          # one confident item in this many joins its contours' queues, to measure the labeller (§17)
UNSORTED_QUEUE = "unsorted"
WAITING = frozenset({NO_LABEL, NO_FLOOR, STALE, DELETED, CHANGED})   # unsorted until the job gets to it


def sampled(key: str) -> bool:
    return int(sha256(key)[:8], 16) % SAMPLE_EVERY == 0


def queues(row: Row, eff: Effective) -> dict:
    """The review queues an item is in: {contour id or "unsorted": why}. Items the owner labelled himself are in none;
    items waiting for the job are in none."""
    if eff.by == "owner" or WAITING & set(eff.why):
        return {}
    out = {}
    if eff.unsure:
        for cid, _ in eff.unsure:
            out[cid] = "unsure"
    elif EMPTY in eff.why:
        out[UNSORTED_QUEUE] = "unsorted"
    elif not eff.unsorted and sampled(row.key):
        for cid in eff.contours:
            out[cid] = "sample"
    return out


def tally(rows, defs: Defs) -> dict:
    """Per contour: items, queue, and who put the contour there (floor, model, owner); the unsorted queue; how many
    items the job has done."""
    per = {c.id: {"items": 0, "queue": 0, "floor": 0, "model": 0, "owner": 0} for c in defs.live()}
    out = {"contours": per, "unsorted": {"items": 0, "queue": 0}, "labelled": 0, "rows": 0, "sorted": 0}
    for row in rows:
        e = own(row, defs)
        out["rows"] += 1
        if not WAITING & set(e.why):
            out["labelled"] += 1
        if e.unsorted:
            out["unsorted"]["items"] += 1
        else:
            out["sorted"] += 1
        _, floor = defs.floor(row.source)
        for cid in e.contours:
            if cid in per:
                per[cid]["items"] += 1
                per[cid]["floor" if cid in floor else ("owner" if e.by == "owner" else "model")] += 1
        for q in queues(row, e):
            if q == UNSORTED_QUEUE:
                out["unsorted"]["queue"] += 1
            elif q in per:
                per[q]["queue"] += 1
    return out
