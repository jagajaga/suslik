# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's read-only view of the release store (docs/CIRCLES.md §7.4): the day signer's `days/` and desk-export's
`release/` and `release-head/`. Every object is checked against its signer's key from the verified genesis or
component.add records before it is used; anything that fails, is past `not_after`, or is older than the newest head
counts as missing, so the part comes without a draft.

Layout (fd-release writes it; PROTOCOL.md §9's objects, one {obj, sig, by} per file):
  days/head.json                              the day signer's head
  days/<person>/<YYYY-MM-DD>.json             a day row
  days/<person>/trips/<trip>.json             a trip row (id t:<person>:<trip>)
  days/<person>/manifest.json                 the day signer's manifest: from, to, trips (what senders take)
  days/flags/<person>_<from>_<to>.json        a flag statement
  days/hisdays/<person>_<ask>.json            a his-days statement: which of his days the question is about
  days/found.json                             the trips Suslik found, signed for someone or held (Settings)
  release-head/head.json                      desk-export's head
  release/<person>/manifest.json              desk-export's manifest: quotes, quote_stats (what desk-core ranks)
  release/<person>/quotes/<sha256 of id>.json a quote row
  release/<person>/parts/<sha256 of id>.json  a part row: one of his facts, for the drafter alone (policy.set2)
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re

import chains as CH
import proto as P

_SAFE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


def _load(path: str):
    try:
        with open(path, "rb") as f:
            raw = f.read(1 << 20)
        return json.loads(raw)
    except (FileNotFoundError, ValueError, OSError):
        return None


class ReleaseStore:
    def __init__(self, circles_dir: str, components: dict, now_ms: int):
        self.dir, self.components, self.now = circles_dir, components, now_ms
        self.day_head = self._signed(os.path.join("days", "head.json"), "day-signer", "head")
        self.export_head = self._signed(os.path.join("release-head", "head.json"), "desk-export", "head")

    def _signed(self, rel: str, signer: str, kind: str):
        s = _load(os.path.join(self.dir, rel))
        pub = self.components.get(signer)
        if not pub or not isinstance(s, dict) or s.get("by") != signer:
            return None
        obj = s.get("obj")
        if not isinstance(obj, dict) or not P.component_verify(pub, signer, kind, obj, s.get("sig", "")):
            return None
        if not isinstance(obj.get("not_after"), int) or obj["not_after"] <= self.now:
            return None
        return s

    def _fresh(self, s, head) -> bool:
        if s is None or head is None:
            return False
        return s["obj"].get("export_seq", -1) >= head["obj"].get("export_seq", 0)

    def day(self, person: str, date: str):
        if not _SAFE.match(person):
            return None
        s = self._signed(os.path.join("days", person, f"{date}.json"), "day-signer", "row")
        if s is None or not self._fresh(s, self.day_head):
            return None
        o = s["obj"]
        if o.get("k") != "day" or o.get("person") != person or o.get("date") != date:
            return None
        return s

    def days(self, person: str, rng: dict) -> list | None:
        """Every day row of the range, or None if any is missing or stale."""
        a, b = dt.date.fromisoformat(rng["from"]), dt.date.fromisoformat(rng["to"])
        out = []
        d = a
        while d <= b:
            s = self.day(person, d.isoformat())
            if s is None:
                return None
            out.append(s)
            d += dt.timedelta(days=1)
        return out

    def day_manifest(self, person: str):
        s = self._signed(os.path.join("days", person, "manifest.json"), "day-signer", "manifest") \
            if _SAFE.match(person) else None
        if s is None or s["obj"].get("k") != "manifest" or s["obj"].get("person") != person \
                or not self._fresh(s, self.day_head):
            return None
        return s

    def trip(self, person: str, tid: str):
        if not _SAFE.match(person) or not isinstance(tid, str) or not tid.startswith(f"t:{person}:"):
            return None
        name = tid.split(":", 2)[2]
        if not _SAFE.match(name):
            return None
        s = self._signed(os.path.join("days", person, "trips", f"{name}.json"), "day-signer", "row")
        if s is None or not self._fresh(s, self.day_head) or s["obj"].get("id") != tid:
            return None
        return s

    def trips(self, person: str, rng: dict) -> list:
        d = os.path.join(self.dir, "days", person, "trips")
        if not _SAFE.match(person) or not os.path.isdir(d):
            return []
        out = []
        for n in sorted(os.listdir(d)):
            s = self._signed(os.path.join("days", person, "trips", n), "day-signer", "row")
            if s is None or not self._fresh(s, self.day_head):
                continue
            o = s["obj"]
            if o.get("k") == "trip" and o.get("person") == person and o.get("from", "") <= rng["to"] \
                    and o.get("to", "") >= rng["from"]:
                out.append(s)
        return out

    def found_trips(self) -> list:
        """The trips the day signer found and did not drop (`days/found.json`, signed, of its newest run): each
        {id, from, to, country, city, held, sources}, `held` when no one may receive it and its days show busy to
        everyone, `sources` what its evidence came from ("calendar", "notes" or both, in that order). What Settings
        lists with "Not right?". Missing, stale or malformed: none."""
        s = self._signed(os.path.join("days", "found.json"), "day-signer", "found")
        o = s["obj"] if s is not None and self._fresh(s, self.day_head) else {}
        out = []
        for t in o.get("trips") or [] if o.get("k") == "found" else []:
            if isinstance(t, dict) and isinstance(t.get("id"), str) and _SAFE.match(t["id"]) \
                    and all(isinstance(t.get(k), str) for k in ("from", "to", "country")) \
                    and (t.get("city") is None or isinstance(t["city"], str)) and isinstance(t.get("held"), bool) \
                    and isinstance(t.get("sources"), list) and t["sources"] \
                    and t["sources"] == [x for x in P.TRIP_SOURCES if x in t["sources"]]:
                out.append({"id": t["id"], "from": t["from"], "to": t["to"], "country": t["country"],
                            "city": t.get("city"), "held": t["held"], "sources": list(t["sources"])})
        return sorted(out, key=lambda t: (t["from"], t["id"]))

    def flag(self, person: str, rng: dict):
        s = self._signed(os.path.join("days", "flags", f"{person}_{rng['from']}_{rng['to']}.json"), "day-signer",
                         "flags")
        if s is None or s["obj"].get("person") != person:
            return None
        return s

    def request_flag(self, person: str, rng: dict) -> None:
        """Ask the day signer for a flag statement (check-in/flags/; desk-core is that directory's writer)."""
        p = os.path.join(self.dir, "check-in", "flags", f"{person}_{rng['from']}_{rng['to']}")
        if _SAFE.match(person) and not os.path.exists(p):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="ascii") as f:
                f.write("")

    def hisdays(self, person: str, ask: str):
        """The day signer's his-days statement for this question and person, of its newest run, or None."""
        if not _SAFE.match(person) or not _SAFE.match(ask):
            return None
        s = self._signed(os.path.join("days", "hisdays", f"{person}_{ask}.json"), "day-signer", "hisdays")
        if s is None or not self._fresh(s, self.day_head):
            return None
        o = s["obj"]
        if o.get("k") != "hisdays" or o.get("person") != person or o.get("id") != f"h:{person}:{ask}":
            return None
        return s

    def request_hisdays(self, person: str, ask: str, asked_at: int, parse: dict) -> None:
        """Ask the day signer which of his days the question is about (check-in/hisdays/; desk-core is that directory's
        writer). It reads the zone and the dates from the proxy-signed `parse` only; `asked_at` counts only for a
        reading made before the field came."""
        if not _SAFE.match(person) or not _SAFE.match(ask):
            return
        p = os.path.join(self.dir, "check-in", "hisdays", f"{ask}.json")
        data = json.dumps({"person": person, "ask": ask, "asked_at": asked_at, "reading": {"parse": parse}},
                          sort_keys=True, separators=(",", ":")).encode()
        try:
            with open(p, "rb") as f:
                if f.read() == data:
                    return
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(p), exist_ok=True)
        CH.write_atomic(p, data)

    def drop_hisdays(self, keep: set) -> int:
        """Requests for questions no card or queued answer needs any more go: the day signer then stops stating them."""
        d = os.path.join(self.dir, "check-in", "hisdays")
        n = 0
        for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if name.endswith(".json") and name[:-5] not in keep:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(d, name))
                n += 1
        return n

    def manifest(self, person: str):
        s = self._signed(os.path.join("release", person, "manifest.json"), "desk-export", "manifest") \
            if _SAFE.match(person) else None
        if s is None or s["obj"].get("person") != person or not self._fresh(s, self.export_head):
            return None
        return s

    def quotes(self, person: str, sub: str = "quotes") -> list:
        m = self.manifest(person)
        if m is None:
            return []
        out = []
        for qid in m["obj"].get(sub) or []:
            name = hashlib.sha256(str(qid).encode()).hexdigest()
            s = self._signed(os.path.join("release", person, sub, f"{name}.json"), "desk-export", "row")
            if s is not None and s["obj"].get("id") == qid and s["obj"].get("person") == person \
                    and self._fresh(s, self.export_head):
                out.append(s)
        return out

    def parts(self, person: str) -> list:
        """desk-export's part rows for this person, as its fresh manifest lists them (the senders' check_part_row
        decides what the drafter may read of them)."""
        return self.quotes(person, "parts")

    def heads_ok(self) -> bool:
        return self.day_head is not None
