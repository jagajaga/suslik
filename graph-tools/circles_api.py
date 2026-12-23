# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's review of his contours (docs/CIRCLES.md §5.6): graph-tools's routes behind the gateway's
/api/v1/contours/* (suslik/src/contours.js).

Review items are memory's own text, so they come from here, where the graph is, and never pass through anything that
talks to outsiders. These routes take the gateway's bearer (CIRCLES_BEARER_FILE), which the assistant does not hold,
although it reaches graph-tools on the same network; with no bearer configured they answer nothing (404).

Read: `defs/defs.json` (the owner's definitions, the gateway's) and `labels/labels.db` (contour_label.py's snapshot),
both read-only. Nothing here writes: the owner's answers go back to the gateway, which records them in the
definitions.

    summary()                        the counts per contour (contours.tally), with the job's status
    review(contour, limit)           the queue: unsure items, the measurement sample, or the unsorted queue
    search(contour, q, limit)        facts of a contour whose text has q, for "Find items to quote"
    resolve(items)                   what the gateway needs to record an answer: is this still the text he saw, the
                                     item's labels, whether it may be quoted
    check(text)                      whether a text names someone in his people list (statements, quotable marks)
    part_people(parts)               for each of his parts, the people its facts name: registry ids linked on the
                                     facts' ends, never a name guessed (the circles Suslik proposes)
    part_facts(contour, cursor, n)   the facts of one part a circle ticks, newest first, a page at a time, each with
                                     its ref and whether it is private (the app's checkboxes)
    part_counts()                    how many facts each part has, counted the same way
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

import contours as C

REVIEW_LIMIT = 40
PART_PEOPLE_MAX = 20               # people per part, most facts first
PARTS_MAX = 50
SEARCH_LIMIT = 40
PART_FACTS_LIMIT, PART_FACTS_MAX = 50, 200
TEXT_MAX = 600                     # an episode is shown by its start; the label covers all of it
_WORD = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*", re.UNICODE)


class CirclesError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Texts:
    """Item texts from the graph, by key."""

    def __init__(self, driver):
        self.driver = driver

    def fetch(self, refs: list[tuple[str, str]]) -> dict:
        edges = [k for kind, k in refs if kind == "edge"]
        eps = [k for kind, k in refs if kind == "episode"]
        out = {}
        with self.driver.session() as s:
            if edges:
                for r in s.run("UNWIND $keys AS k MATCH ()-[r:RELATES_TO {uuid: k}]->() "
                               "RETURN r.uuid AS key, r.fact AS text, r.group_id AS g", keys=edges):
                    out[("edge", r["key"])] = {"text": r["text"] or "", "g": r["g"]}
            if eps:
                for r in s.run("UNWIND $keys AS k MATCH (e:Episodic {uuid: k}) "
                               "RETURN e.uuid AS key, e.content AS text, e.group_id AS g", keys=eps):
                    out[("episode", r["key"])] = {"text": r["text"] or "", "g": r["g"]}
        return out

    def ends(self, keys: list[str]) -> dict:
        """Fact key -> the person_ids on its two Entity ends (only ends the linker tied to a registry person)."""
        out = {}
        with self.driver.session() as s:
            for i in range(0, len(keys), 1000):
                for r in s.run("UNWIND $keys AS k MATCH (a:Entity)-[r:RELATES_TO {uuid: k}]->(b:Entity) "
                               "RETURN r.uuid AS key, a.person_id AS a, b.person_id AS b", keys=keys[i:i + 1000]):
                    out.setdefault(r["key"], set()).update(p for p in (r["a"], r["b"]) if isinstance(p, str) and p)
        return out


class People:
    """The person check (§5.6): does a text name anyone in his people list other than him? Names are
    the registry's own folded aliases, compared as the linker folds them; no word list of ours."""

    def __init__(self, link=None, ttl_s: int = 600):
        self.link, self.ttl_s = link, ttl_s
        self._names, self._key, self._at = None, None, 0.0
        self._lock = threading.Lock()

    def _link(self):
        if self.link is None:
            import people_link as PL
            self.link = PL.from_env()
        if self.link is None:
            raise CirclesError(503, "the people list cannot be read")
        return self.link

    def linked(self, pids) -> dict:
        """Person ids as the graph holds them -> the registry's active person each is now (merges followed); the
        owner, and records he marked as not a person or that are gone, are left out."""
        link = self._link()
        owner = link.owner()
        out = {}
        for pid in pids:
            p = link.person(pid)
            if p is not None and not p.owner and (owner is None or p.id != owner.id):
                out[pid] = p.id
        return out

    def _load(self):
        self._link()
        import people_link as PL
        idx = PL.LinkIndex.from_db(self.link.reg.db, self.link.N, self.link.reg.resolve)
        owner = self.link.owner()
        names = set()
        for pid, keys in idx.keys_by_pid.items():
            if owner is None or pid != owner.id:
                names |= set(keys)
        own = set(idx.keys_by_pid.get(owner.id, ())) if owner else set()
        return names - own, idx.key

    def names_someone(self, text: str) -> bool:
        with self._lock:
            if self._names is None or time.monotonic() - self._at > self.ttl_s:
                self._names, self._key = self._load()
                self._at = time.monotonic()
            names, key = self._names, self._key
        words = _WORD.findall(text or "")
        for n in (1, 2, 3):
            for i in range(len(words) - n + 1):
                if key(" ".join(words[i:i + n])) in names:
                    return True
        return False


class CirclesApi:
    def __init__(self, circles_dir: str, texts: Texts, people: People | None = None, sources=None):
        self.dir = Path(circles_dir)
        self.texts, self.people = texts, people or People()
        self.sources = sources
        self._snap, self._snap_key = None, None
        self._pf, self._pf_key = None, None            # _part_facts of that snapshot and those definitions
        self._lock = threading.Lock()

    # files
    def defs(self) -> C.Defs:
        return C.load_defs(str(self.dir / "defs" / "defs.json"))

    def rows(self) -> dict:
        """The snapshot's rows, reread when it is replaced (its inode changes)."""
        path = self.dir / "labels" / "labels.db"
        try:
            st = os.stat(path)
        except OSError:
            return {}
        key = (st.st_ino, st.st_mtime_ns)
        with self._lock:
            if key != self._snap_key:
                con = C.open_snapshot(str(path))
                try:
                    # facts and conversations, which he can read and correct here; the vault's raw-text units are
                    # labelled for the sealed store only (contour_seal.py)
                    self._snap = {(r["kind"], r["key"]): (C.row_from(r), r["at"]) for r in con.execute(
                        "SELECT * FROM label WHERE kind IN ('edge', 'episode')")}
                finally:
                    con.close()
                self._snap_key = key
            return self._snap

    def status(self) -> dict:
        try:
            return json.loads((self.dir / "labels" / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def source_label(self, src: str) -> str:
        st = self.status().get("sources") or {}
        return (st.get(src) or {}).get("label") or src

    # routes
    def summary(self) -> dict:
        defs, rows = self.defs(), self.rows()
        t = C.tally((r for r, _ in rows.values()), defs)
        return {**t, "status": self.status()}

    def _effective(self, row, defs, rows, sha=None):
        eps = {u: rows[("episode", u)][0] for u in row.episodes if ("episode", u) in rows}
        return C.effective(row, defs, eps, sha)

    def _item(self, row, at, text, defs, rows, why) -> dict:
        eff = self._effective(row, defs, rows, C.sha256(text))
        mine = C.own(row, defs)
        _, floor = defs.floor(row.source)
        conf = {defs.resolve(c): v for c, v in row.contours if defs.resolve(c)}
        cs = [{"id": c, "name": defs.contours[c].name, "conf": round(conf.get(c, 1.0), 2),
               "by": "floor" if c in floor else ("owner" if mine.by == "owner" else "model")}
              for c in sorted(mine.contours, key=lambda c: (defs.contours[c].rank, c))]
        q = None
        if row.kind == "edge":
            ok, reason = C.quotable(eff, defs)
            q = {"on": (row.key, row.sha256) in defs.marks, "can": ok, "why": reason}
        return {"ref": f"{row.kind}:{row.key}", "kind": row.kind, "sha256": row.sha256,
                "text": text if row.kind == "edge" else text[:TEXT_MAX], "source": row.source,
                "at": at, "contours": cs, "why": why, "mentions_others": eff.mentions_others,
                "states_detail": row.states_detail, "quote": q}

    def review(self, contour: str, limit: int = REVIEW_LIMIT) -> dict:
        defs, rows = self.defs(), self.rows()
        if contour != C.UNSORTED_QUEUE and defs.resolve(contour) != contour:
            raise CirclesError(404, "no such contour")
        picked = []
        for (kind, key), (row, at) in rows.items():
            why = C.queues(row, C.own(row, defs)).get(contour)
            if why:
                picked.append((why != "unsure", -(at or 0), row, at, why))
        picked.sort(key=lambda p: (p[0], p[1]))
        total = len(picked)
        picked = picked[:max(1, min(limit, 100))]
        texts = self.texts.fetch([(p[2].kind, p[2].key) for p in picked])
        items = []
        for _, _, row, at, why in picked:
            t = texts.get((row.kind, row.key))
            if t is None:
                continue          # gone from memory since the snapshot
            items.append(self._item(row, at, t["text"], defs, rows, why))
        return {"items": items, "more": total > len(picked), "total": total}

    def search(self, contour: str, q: str, limit: int = SEARCH_LIMIT) -> dict:
        defs, rows = self.defs(), self.rows()
        if defs.resolve(contour) != contour:
            raise CirclesError(404, "no such contour")
        q = " ".join((q or "").split()).casefold()
        if len(q) < 2:
            raise CirclesError(400, "q is too short")
        cands = sorted(((at or 0, row) for (kind, _), (row, at) in rows.items()
                        if kind == "edge" and contour in C.own(row, defs).contours), key=lambda p: -p[0])
        items, total = [], 0
        for i in range(0, len(cands), 500):
            part = cands[i:i + 500]
            texts = self.texts.fetch([("edge", r.key) for _, r in part])
            for at, row in part:
                t = texts.get(("edge", row.key))
                if t and q in t["text"].casefold():
                    total += 1
                    if len(items) < limit:
                        items.append(self._item(row, at or None, t["text"], defs, rows, "match"))
            if len(items) >= limit:
                break
        return {"items": items, "more": total > len(items), "total": total}

    def resolve(self, refs: list[dict]) -> dict:
        """Per ref {"ref", "sha256"}: {"current": the text is still the one he saw, "contours": its own labels now,
        "model": the model's contours, "floor": the floor, "quote": (ok, why), "names": the person check}."""
        defs, rows = self.defs(), self.rows()
        want = []
        for r in refs[:200]:
            kind, _, key = str(r.get("ref") or "").partition(":")
            if kind in ("edge", "episode") and key:
                want.append((kind, key, str(r.get("sha256") or "")))
        texts = self.texts.fetch([(k, key) for k, key, _ in want])
        out = {}
        for kind, key, sha in want:
            ref = f"{kind}:{key}"
            got = rows.get((kind, key))
            t = texts.get((kind, key))
            if got is None or t is None:
                out[ref] = {"current": False}
                continue
            row, _ = got
            cur = C.sha256(t["text"])
            eff = self._effective(row, defs, rows, cur)
            mine = C.own(row, defs)
            _, floor = defs.floor(row.source)
            ok, why = C.quotable(eff, defs) if kind == "edge" else (False, "not_fact")
            names = False
            if kind == "edge" and ok:
                names = self.people.names_someone(t["text"])
                if names:
                    ok, why = False, "names_someone"
            out[ref] = {"current": cur == sha == row.sha256, "contours": sorted(mine.contours),
                        "model": sorted({defs.resolve(c) for c, v in row.contours if defs.resolve(c) and v >= C.LOW}),
                        "floor": sorted(floor), "quote": {"ok": ok, "why": why}, "names": names}
        return {"items": out}

    def check(self, text: str) -> dict:
        return {"names_someone": self.people.names_someone(text)}

    def part_people(self, parts: list) -> dict:
        """For each of his parts, the people its facts name, for the circles Suslik proposes: the registry person on
        either end of each fact surely sorted into that part (its own labels, as the release reads them), the owner left
        out, with how many of the part's facts name them; most first, at most PART_PEOPLE_MAX. Only people the
        linker tied to a fact: a name in a text is never guessed into a person. {"people": {part: [{person_id,
        facts}]}}; a part that is not one of his gives nothing."""
        defs, rows = self.defs(), self.rows()
        want = {c for c in parts[:PARTS_MAX] if isinstance(c, str) and defs.resolve(c) == c}
        keys = {c: [] for c in want}
        for (kind, key), (row, _) in rows.items():
            eff = C.own(row, defs) if kind == "edge" else None
            if eff is not None and not eff.unsorted:            # sorted, and sure of it: as the release reads it
                for c in eff.contours & want:
                    keys[c].append(key)
        ends = self.texts.ends(sorted({k for ks in keys.values() for k in ks})) if want else {}
        who = self.people.linked({p for e in ends.values() for p in e})
        out = {}
        for c, ks in sorted(keys.items()):
            n = {}
            for k in ks:
                for p in {who[x] for x in ends.get(k, ()) if x in who}:
                    n[p] = n.get(p, 0) + 1
            out[c] = [{"person_id": p, "facts": f} for p, f in sorted(n.items(), key=lambda x: (-x[1], x[0]))
                      ][:PART_PEOPLE_MAX]
        return {"people": out}


    def _part_facts(self) -> list:
        """[(at, key, parts, private)] of every fact desk-export releases to a circle that ticks one of its parts
        (contours.part_fact, the rule export.py reads by), newest first, then by key."""
        rows = self.rows()
        try:
            st = os.stat(self.dir / "defs" / "defs.json")
            dk = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            dk = None
        ck = (self._snap_key, dk)
        with self._lock:
            if ck == self._pf_key and self._pf is not None:
                return self._pf          # the app's circles page asks on every open: worked out once a snapshot
        defs = self.defs()
        eps = {k: r for (kind, k), (r, _) in rows.items() if kind == "episode"}
        auto = C.release_defs(defs, (r for r, _ in rows.values()))
        out = []
        for (kind, key), (row, at) in rows.items():
            got = C.part_fact(row, defs, auto, eps, row.sha256) if kind == "edge" else None
            if got is not None:
                out.append((int(at or 0), key, got[0], got[1]))
        out.sort(key=lambda x: (-x[0], x[1]))
        with self._lock:
            self._pf, self._pf_key = out, ck
        return out

    def part_facts(self, contour: str, cursor: str = "", limit: int = PART_FACTS_LIMIT) -> dict:
        """The facts of one of his parts, as a circle that ticks it has them: {items: [{ref, text, at, private}], more,
        cursor, total}, newest first. `ref` is "edge:<uuid>", desk-export's key for the fact (a policy.set3's
        facts_off / facts_on list these); `private`: in a never-without-asking category, so in a circle only where he
        ticks it by itself. `cursor`: the last page's, "<at>:<key>"; a fact gone from memory since the snapshot is
        left out of its page."""
        defs = self.defs()
        if defs.resolve(contour) != contour:
            raise CirclesError(404, "no such part")
        limit = max(1, min(int(limit), PART_FACTS_MAX))
        mine = [f for f in self._part_facts() if contour in f[2]]
        start = 0
        if cursor:
            at, sep, key = cursor.partition(":")
            if not sep or not at.isdigit() or not key:
                raise CirclesError(400, "bad cursor")
            after = (-int(at), key)
            start = next((i for i, f in enumerate(mine) if (-f[0], f[1]) > after), len(mine))
        page = mine[start:start + limit]
        texts = self.texts.fetch([("edge", k) for _, k, _, _ in page]) if page else {}
        items = [{"ref": f"edge:{k}", "text": texts[("edge", k)]["text"], "at": at or None, "private": private}
                 for at, k, _, private in page if ("edge", k) in texts]
        more = start + len(page) < len(mine)
        return {"items": items, "more": more, "cursor": f"{page[-1][0]}:{page[-1][1]}" if more else None,
                "total": len(mine)}

    def part_counts(self) -> dict:
        """{part: how many facts a circle that ticks it has} for each of his live parts (part_facts' count)."""
        defs = self.defs()
        out = {c: 0 for c in defs.contours if defs.resolve(c) == c}
        for _, _, cs, _ in self._part_facts():
            for c in cs:
                if c in out:
                    out[c] += 1
        return {"parts_count": out}


def bearer() -> str:
    path = os.environ.get("CIRCLES_BEARER_FILE", "")
    try:
        return Path(path).read_text(encoding="utf-8").strip() if path else ""
    except OSError:
        return ""


def authorised(header: str, token: str) -> bool:
    import hmac
    return bool(token) and hmac.compare_digest((header or "").encode(), f"Bearer {token}".encode())
