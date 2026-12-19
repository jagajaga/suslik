# SPDX-License-Identifier: AGPL-3.0-only
"""desk-export (docs/CIRCLES.md §7.4): the quote rows of the release store, and nothing else. It holds the shared
Bolt user, so it signs no busy/free bit; every row it signs is bound to an owner-signed hash in log/release/, which
the senders check again.

    export.py run       verify the chains, read the marks, sign quote rows, manifests and release-head/
    export.py dirty     the `desk-dirty` 1-minute trigger: exit 0 when a run is due, 3 when not

For every person with a quote intent allowed, and every statement or quotable fact the owner marked for them:

- **statements**: the text is the `log/content/` row whose salted hash the `statement.mark` binds;
- **facts**: the edge's text from the graph must hash to the `quote.mark`'s sha256, else the mark has lapsed (a
  digest question tells the owner);
- the mark's contours must all be allowed for this person, live and not `never_out` (and `quotable_ok` for a fact);
  a contour with `separate_storage` (in the log or the definitions) needs the keyring;
- the text must be in canonical form, and the person check (the registry snapshot and the graph's person nodes) must
  find no one else in it. A registry snapshot that cannot be read stops the export.
- With a phase-5 keyring socket configured, each fact is unwrapped through `POST /v1/unwrap` (PROTOCOL.md §12) and a
  refused item is skipped.

Layout written (frontdesk/core_release.py reads it): release/<person>/quotes/<sha256(id)>.json,
release/<person>/manifest.json, release-head/head.json, digest/export/.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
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

NAME = "desk-export"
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
            if not m["contours"] or any(c not in pol["contours"] or not rel.contour_ok(c, kind == "fact")
                                        for c in m["contours"]):
                continue
            if not rel.marks_hold(m["contours"], m["seq"]):
                continue                                   # a contour merged, split or deleted since the mark
            if any(c in separate for c in m["contours"]) and keyring is None:
                continue
            if not rel.receives(person, m["receivers"], m["seq"], m["contours"]):
                continue
            if not CN.is_canonical(text, (owner_lang,)) or check.names_someone(text):
                continue
            rows.append({"v": 1, "k": "quote", "id": f"q:{person}:{sid}", "person": person, "kind": kind,
                         "text": text, "sha256": sha, "salt": salt, "mark": h})
        out[person] = rows
    return {"people": out, "lapsed": lapsed}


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
    try:
        others, owner = PE.graph_person_names(driver)
        facts = graph_facts(driver, uuids)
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
    out = compute(st, circles_dir, check, facts, defs_separate(circles_dir), keyring)
    seq = RD.Counter(os.path.join(state_dir, "export_seq.json")).next()
    fresh = {"export_seq": seq, "heads": dict(st.heads), "not_after": now + NOT_AFTER_MS}
    rel_dir = os.path.join(circles_dir, "release")
    keep: set = set()
    for person, rows in out["people"].items():
        for o in rows:
            path = os.path.join(rel_dir, person, "quotes", f"{hashlib.sha256(o['id'].encode()).hexdigest()}.json")
            RD.write_json(path, compkey.sign_obj(priv, NAME, "row", {**o, **fresh}))
            keep.add(path)
        words = [len(o["text"].split()) for o in rows]
        path = os.path.join(rel_dir, person, "manifest.json")
        RD.write_json(path, compkey.sign_obj(priv, NAME, "manifest", {
            "v": 1, "k": "manifest", "person": person, "from": None, "to": None, "trips": [],
            "quotes": [o["id"] for o in rows],
            "quote_stats": {"n": len(rows), "avgdl": (sum(words) * 1000 // len(words)) if words else 0},
            **fresh}))
        keep.add(path)
    RD.prune(rel_dir, keep)
    RD.write_json(os.path.join(circles_dir, "release-head", "head.json"), compkey.sign_obj(priv, NAME, "head", {
        "v": 1, "k": "head", "signer": NAME, "export_seq": seq, "heads": dict(st.heads), "at": now,
        "not_after": now + NOT_AFTER_MS}))
    asked = DG.lapsed_questions(st, circles_dir, out["lapsed"], priv, state_dir, now)
    RD.sign_mark(circles_dir, NAME, priv, st, now)
    return {"people": len(out["people"]), "rows": sum(len(r) for r in out["people"].values()),
            "lapsed": len(out["lapsed"]), "questions": asked, "export_seq": seq}


# ------------------------------------------------------------------------------------------------ desk-dirty

def dirty(circles_dir: str, heads_file: str, now: int) -> bool:
    """A run is due when desk-core's published heads differ from desk-export's mark, or the release head is older
    than 15 minutes (frontdesk/dirty.py, which the scheduler runs on the host)."""
    import dirty as DT
    return DT.due(circles_dir, NAME, heads_file, DT.HEAD_OF[NAME], EVERY_MS, now)


def _driver():
    if not os.environ.get("NEO4J_URI"):
        return None
    from neo4j import GraphDatabase
    return GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ.get("NEO4J_USER", "neo4j"),
                                                                os.environ.get("NEO4J_PASSWORD", "")))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="export", description="desk-export: sign the quote rows of the release store.")
    ap.add_argument("cmd", choices=("run", "dirty"))
    ap.add_argument("--circles", default=os.environ.get("CIRCLES_DIR", "/circles"))
    ap.add_argument("--heads", default="", help="dirty: desk-core's published heads file")
    a = ap.parse_args(argv)
    if a.cmd == "dirty":
        heads = a.heads or os.path.join(a.circles, "desk", "heads.json")
        return 0 if dirty(a.circles, heads, RD.now_ms()) else 3
    driver = _driver()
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
