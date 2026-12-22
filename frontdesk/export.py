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

**Part rows** (`k: "part"`), for a person whose circle was signed with `policy.set2` only: each fact of his memory
the labeller sorted (labels/labels.db, the owner's definitions defs/defs.json, by graph-tools/contours.py's own rule:
sorted, no never_out part; it may name other people), whose every part is on in that circle at a level whose `facts` tier
(frontdesk/circle_parts.json, ticks.facts_of) is at least the fact's tier, and that touches no category of the
never-without-asking list. A fact of an automatic part (graph-tools/contour_parts.py) whose source has no floor he
confirmed is read as having none: the part he ticked, its signed name and kind, and the tier and never checks decide.
Not a quote: the drafter alone reads it (the senders refuse it in an answer), so a draft
from it goes only with the owner's approval of that answer. At most PART_ROWS a person, the newest first. A part in
separate storage gives none.

Layout written (frontdesk/core_release.py reads it): release/<person>/quotes/<sha256(id)>.json,
release/<person>/parts/<sha256(id)>.json, release/<person>/manifest.json, release-head/head.json, digest/export/.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import http.client
import importlib.util
import json
import os
import re
import socket
import sys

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

NAME = "desk-export"
AUTO = "auto"                           # the label rows graph-tools/contour_parts.py makes (its AUTO)
PART_ROWS = 400                         # a person's part rows at most, the newest facts first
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


def part_labels(circles_dir: str, C) -> tuple:
    """(the owner's definitions, {(kind, key): label row}, {key: when}) of the labeller's snapshot; no snapshot yet is
    no label at all."""
    defs = C.load_defs(os.path.join(circles_dir, "defs", "defs.json"))
    con = C.open_snapshot(os.path.join(circles_dir, "labels", "labels.db"))
    rows, at = {}, {}
    if con is None:
        return defs, rows, at
    try:
        for r in con.execute("SELECT * FROM label WHERE kind IN ('edge', 'episode')"):
            rows[(r["kind"], r["key"])] = C.row_from(r)
            at[r["key"]] = r["at"] or 0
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


def part_ok(rel: S.ReleaseState, one: dict, cs: list, tier: int) -> bool:
    """A fact of these parts at this tier through ONE circle: every part on in that circle, at a level whose facts
    tier reaches it (sender.check_part_row checks the same)."""
    parts = one.get("parts") or {}
    return all(c in parts and rel.contour_ok(c) and TK.facts_of(rel.contours[c].get("kind"), parts[c]) >= tier
               for c in cs)


def part_people(rel: S.ReleaseState) -> dict:
    """Everyone in a circle signed with policy.set2 that has a part on: person -> policy."""
    out = {}
    for circle, ppl in rel.members.items():
        for p in ppl:
            pol = rel.policy_for(p)
            if _SAFE.match(p) and pol.get("parts"):
                out[p] = pol
    return out


def compute_parts(rel: S.ReleaseState, C, labels: tuple, facts: dict, check: PE.PersonCheck, separate: set) -> dict:
    """{person: [part row objects]}. `labels`: part_labels; `facts`: uuid -> {text} from the graph."""
    defs, rows, at = labels
    owner_lang = (rel.owner or {}).get("lang") or "en"
    episodes = {k: r for (kind, k), r in rows.items() if kind == "episode"}
    # A fact of an automatic part (graph-tools/contour_parts.py, by "auto") is not held back for a source whose floor he
    # never confirmed: it is read as no floor. It still goes only through a part he ticked in a circle, under the name
    # and kind he signed, at a tier that part's level allows, and never with a never category (money, health, beliefs,
    # credentials). A floor he did set, or one a deleted part unconfirmed again, stays as the labeller reads it. The
    # owner: "no-one will label anything, do that automatically".
    srcs = {s for r in rows.values() for s in (r.source or "").split("+") if s}
    auto_defs = dataclasses.replace(defs, floors={**{s: [] for s in srcs}, **defs.floors})
    ok = []                                       # (when, key, text, contours, tier): what any circle could take
    for (kind, key), row in rows.items():
        f = facts.get(key)
        if kind != "edge" or f is None or row.tier is None or row.never is None:
            continue
        text = f["text"]
        eff = C.effective(row, auto_defs if row.by == AUTO else defs, episodes, C.sha256(text))
        # a fact that names someone else is kept: "Where do you know Dana from?" is answered from the parts his
        # circles share (the owner, 2026-12-21). A part row goes only to the drafter, and its draft only with his
        # approval; the labeller's never categories (money, health, beliefs, credentials) still keep a fact out
        if eff.unsorted or eff.never_out or not eff.contours or row.never:
            continue                              # unsorted, never shared, or on the never list
        if any(c in separate for c in eff.contours) or not CN.is_canonical(text, (owner_lang,)):
            continue
        ok.append((-int(at.get(key) or 0), key, text, sorted(eff.contours), row.tier))
    ok.sort()
    out = {}
    for person, pol in part_people(rel).items():
        mine = []
        for _, key, text, cs, tier in ok:
            if any(part_ok(rel, one, cs, tier) for one in S.each(pol)):
                mine.append({"v": 1, "k": "part", "id": f"p:{person}:edge:{key}", "person": person,
                             "key": f"edge:{key}", "contours": cs, "tier": tier, "never": [], "text": text,
                             "sha256": C.sha256(text)})
            if len(mine) >= PART_ROWS:
                break
        out[person] = mine
    return out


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
    C = contours_rule() if part_people(rel) else None
    labels = part_labels(circles_dir, C) if C is not None else None
    part_uuids = sorted(k for (kind, k), r in (labels[1] if labels else {}).items()
                        if kind == "edge" and r.tier is not None)
    try:
        others, owner = PE.graph_person_names(driver)
        facts = graph_facts(driver, sorted(set(uuids) | set(part_uuids)))
    except Exception as e:               # noqa: BLE001 - the graph is down: release and lapse nothing this run
        raise RD.NotReady("the graph cannot be read") from e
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
    parts = compute_parts(rel, C, labels, facts, check, separate | {c for c, d in rel.contours.items()
                                                                    if d.get("separate_storage")}) if C else {}
    seq = RD.Counter(os.path.join(state_dir, "export_seq.json")).next()
    fresh = {"export_seq": seq, "heads": dict(st.heads), "not_after": now + NOT_AFTER_MS}
    rel_dir = os.path.join(circles_dir, "release")
    keep: set = set()
    for person in sorted(set(out["people"]) | set(parts)):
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
            "quote_stats": {"n": len(rows), "avgdl": (sum(words) * 1000 // len(words)) if words else 0},
            **fresh}))
        keep.add(path)
    RD.prune(rel_dir, keep)
    RD.write_json(os.path.join(circles_dir, "release-head", "head.json"), compkey.sign_obj(priv, NAME, "head", {
        "v": 1, "k": "head", "signer": NAME, "export_seq": seq, "heads": dict(st.heads), "at": now,
        "not_after": now + NOT_AFTER_MS}))
    DG.publish(circles_dir, NAME, "export", priv, st, [], state_dir, now)     # drops what an older run asked
    RD.sign_mark(circles_dir, NAME, priv, st, now)
    return {"people": len(set(out["people"]) | set(parts)), "rows": sum(len(r) for r in out["people"].values()),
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
