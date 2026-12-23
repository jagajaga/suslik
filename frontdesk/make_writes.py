# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/vectors/writes.json: every route that takes the owner's signed envelope, and what it takes. The
apps check each envelope they build against it, and a replay of the apps' own envelopes checks that none is missing.

    python3 frontdesk/make_writes.py            # rewrite it
    python3 frontdesk/make_writes.py --check    # exit 1 if it would change (CI: tests/test_frontdesk_writes.py)

Nothing in it is written by hand from the routes: each owner route's own handler runs here on a stand-in for desk-core
that records what the handler asks verify_envelope for, then runs again on an envelope with one change twice, to see
whether the handler refuses it. A route that changes something and never verifies an envelope stops the generator
unless UNSIGNED names it."""
from __future__ import annotations

import contextlib
import json
import os
import random
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import core_ops as OPS  # noqa: E402
import core_routes as R  # noqa: E402
import gate as G  # noqa: E402
import proto as P  # noqa: E402
import ticks as TK  # noqa: E402
from fdhttp import HttpError, Router  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectors", "writes.json")
ID = "a" * 64                                              # every id in a path and in a body: they agree
# the owner's routes that write and take no envelope: a Deny, the relay between two devices, a card only dismissed, a
# proposed circle renamed or deleted (nothing is shared until he signs one)
UNSIGNED = frozenset({("POST", "/v1/asks/dismiss"), ("POST", "/v1/approvers/pending"),
                      ("POST", "/v1/approvers/pending/pins"), ("POST", "/v1/peers/cards/:id/dismiss"),
                      ("POST", "/v1/trust-circles/proposals/:id/rename"),
                      ("POST", "/v1/trust-circles/proposals/:id/delete")})
# objects a body alone does not name (core_ops.obj_ok reads the leaf)
OBJ = {"asker.peer": "<asker>", "root.pin": "<our root's fingerprint>", "statement.mark": "statement:<st>",
       "peer.revocation": "revocation:<first 32 hex of sha256(agree_pub)>",
       "policy.widen": "widen:<person>:<intent or contour>"}
# a change that does nothing unless the other one is in the chain before it (sender._fold_asker)
AFTER = {"asker.nonce": "asker.pending", "asker.confirm": "asker.nonce"}


class Done(Exception):
    """The handler has what it wanted from the stand-in: past its own checks, at its first write."""


class Body(dict):
    """A change's body with every field there: an id is `of`, the path's or another, the rest what a handler's own
    checks accept."""
    FIELDS = {"on": False, "nonce": P.b64u(b"\0" * 8), "expires_at": 1, "fingerprint": ID, "blob_sha256": P.hx(b"b")}

    def __init__(self, of: str):
        super().__init__()
        self.of = of

    def get(self, key, default=None):
        return self.FIELDS.get(key, self.of)


class Desk:
    """What the owner's routes ask of desk-core, up to its first write."""
    host, auto_answers, canonical, rng, ttl_ms = "asker.example", True, None, random.Random(0), 1

    def __init__(self, tmp: str):
        self.dir, self.asked, self.leaves = tmp, None, None
        row = {"state": "open", "person": ID, "lang": "en", "asker": ID, "id": ID, "channel": "link", "payload": "{}",
               "slot_at": 1}
        self.db = types.SimpleNamespace(one=lambda *a: row, q=lambda *a: [], x=self._write, meta=lambda *a: None)

    def _write(self, *a, **kw):
        raise Done

    apply = append = event = _write

    def clock(self) -> int:
        return 0

    def view(self):
        return types.SimpleNamespace(owner_lang="en", askers={}, people={}, person_circles={}, contours={}, circles={})

    def state(self):
        return types.SimpleNamespace(fingerprint=ID, records={c: [] for c in P.CHAINS})

    def _replay_check(self, env, until):
        """An approval that is never appended (peer.ask, peer.revocation) is spent by its id: not a write here."""

    def person_lock(self, person):
        return contextlib.nullcontext()

    def verify_envelope(self, signed, ops, text_ops=frozenset(), decision=False) -> dict:
        self.asked = (frozenset(ops), frozenset(text_ops), decision)
        if self.leaves is None:
            raise Done
        return {"changes": self.leaves, "texts": [], "pages": [], "senders": [], "signer": ID, "content": []}


def _request(desk: Desk, path: str) -> dict:
    ask = dict(text=ID, owner_only=False, lang="en", tz="Europe/Lisbon")
    signed = dict(env=dict(op="", ts=0), leaves=[], sig="")
    return {"params": {p[1:]: ID for p in path.split("/") if p.startswith(":")}, "query": {}, "headers": {},
            "body": {**signed, "signed": signed, "text": ID, "lang": "en", "ask": ask, "code": ID,
                     "blob": P.b64u(b"b")}}


def _run(desk: Desk, path: str, handler, ops: list | None, of: str = ID, bodies: dict | None = None) -> str:
    """How the handler ends: "done" at its first write, or the refusal of its own. `bodies`: op -> the body its
    change carries instead of one with every field there."""
    desk.asked = None
    desk.leaves = None if ops is None else [{"leaf": {"t": "change", "op": op, "chain": OPS.OPS[op][0], "obj": ID,
                                                      "body": (bodies or {}).get(op, Body(of))}, "index": i, "path": []}
                                            for i, op in enumerate(ops)]
    try:
        handler(_request(desk, path))
    except Done:
        return "done"
    except HttpError as e:
        return f"{e.status} {e.code} {e}"
    return "answered"


def _route(desk: Desk, method: str, path: str, handler) -> dict | None:
    first = _run(desk, path, handler, None)
    if desk.asked is None:
        if (method, path) not in UNSIGNED:
            raise SystemExit(f"{method} {path} writes and asked for no envelope ({first}): sign it, or name it in "
                             "UNSIGNED")
        return None
    ops, text, decision = desk.asked
    out = {"method": method, "path": "/api" + path,
           "env_op": sorted(P.DECIDE_OPS if decision else ops | text), "ops": sorted(ops)}
    if not decision and ops:
        one_each = sorted(ops)
        alone = _run(desk, path, handler, one_each)
        twice = {op: _run(desk, path, handler, [*one_each, op]) for op in one_each}
        once = [op for op, end in twice.items() if end != alone and end.startswith("400 ")]
        if once:
            out["once"] = once
        # changes of another object than the one in the path: refused, or the path has none, or it is not compared
        other = _run(desk, path, handler, one_each, of="b" * 64)
        if ":" in path and other != alone and other.startswith("400 "):
            out["of_path"] = True
        # a policy.set2 every reader reads as signed, or none (ticks.readable): the Blocked marker alone passes, the
        # marker with anything ticked beside it is refused
        if "policy.set2" in ops:
            marked = TK.set2_body(ID, {"levels": {}, "parts": {}, "blocked": True}, {})
            ticked = {**marked, "kinds": {**marked["kinds"], TK.kinds("kind")[0]: 1}}
            set3 = {"policy.set3": {"circle": ID, "parts": [], "facts_off": None, "facts_on": None}}   # one it takes
            alone_ok = _run(desk, path, handler, one_each, bodies={**set3, "policy.set2": marked})
            refused = _run(desk, path, handler, one_each, bodies={**set3, "policy.set2": ticked})
            if refused != alone_ok and refused.startswith("422 bad_policy"):
                out["set2_readable"] = True
    return out


def _object(op: str) -> str:
    """The op's object as core_ops makes it from a body, its fields by name."""
    if op in OBJ:
        return OBJ[op]
    make = OPS.OPS[op][1]
    named = make(types.SimpleNamespace(get=lambda k, d=None: f"<{k}>"))
    if named is not None:
        return named
    for digits in (32, 64):                                # an object of hex digits: any digits, then their field
        keys = []
        obj = make(types.SimpleNamespace(get=lambda k, d=None: keys.append(k) or "0" * digits))
        if obj is not None:
            return obj.replace("0" * digits, f"<{keys[0]}>")
    raise SystemExit(f"{op}: no object from a body, and none in OBJ")


def _direct() -> list:
    """desk-gate's own two: the leaves of any other op make it refuse the whole post."""
    out = []
    for path, take in (("/v1/narrow", G.Gate.narrow), ("/v1/nonce", G.Gate.relay_nonce)):
        seen = []

        def verify(signed, ops):
            seen.append(sorted(ops))
            raise Done
        with contextlib.suppress(Done):
            take(types.SimpleNamespace(_verify_owner=verify), {})
        out.append({"method": "POST", "path": path, "ops": seen[0]})
    return out


def writes() -> dict:
    routes = []
    with tempfile.TemporaryDirectory() as tmp:
        desk = Desk(tmp)
        router = R.owner_router(desk)
        try:
            import peers
        except ImportError:                                # before phase 4
            peers = None
        if peers is not None:
            peers.start = lambda ctx: None                 # its receive loop
            peers._call = desk._write                      # and federation
            R.mount_peers(router, desk, peers)
        assert isinstance(router, Router)
        for method, _rx, path, handler in router.routes:
            if method != "GET" and (r := _route(desk, method, path, handler)) is not None:
                routes.append(r)
    taken = {op for r in routes for op in r["ops"]}
    return {
        "about": "Every route that takes the owner's signed envelope, generated from desk-core's and desk-gate's own "
                 "handlers (frontdesk/make_writes.py). A route refuses any op outside `ops`, and any `env.op` outside "
                 "`env_op`. For changes, `env.op` is the first leaf's op. `once`: exactly one change of that op. "
                 "`of_path`: every change names the object in the path. `set2_readable`: a policy.set2 body every "
                 "reader does not read as signed (ticks.readable) is refused, 422 bad_policy, nothing appended: one "
                 "of another shape, or the Blocked marker (`blocked: true`) with anything ticked beside it. Leaves are appended in their order, so "
                 "`base_version` counts the envelope's earlier leaves for the same chain and object; a second change of one object is stale on the approvers chain and beside a decision. "
                 "heads.accept is signed alone. `after`: a change that does nothing unless the other is in the chain "
                 "before it. `unrouted`: ops no route takes. `direct`: desk-gate's routes on the asker host.",
        "routes": sorted(routes, key=lambda r: (r["path"], r["method"])),
        "ops": {op: {"chain": OPS.OPS[op][0], "obj": _object(op), "appended": op not in OPS.NEVER_APPENDED}
                for op in sorted(OPS.OPS)},
        "after": AFTER,
        "unrouted": sorted(set(OPS.OPS) - taken),
        "direct": _direct(),
    }


def main() -> int:
    text = json.dumps(writes(), indent=1, ensure_ascii=False) + "\n"
    try:
        with open(OUT, encoding="utf-8") as f:
            same = f.read() == text
    except FileNotFoundError:
        same = False
    if not same and "--check" in sys.argv:
        print("vectors/writes.json would change: run python3 frontdesk/make_writes.py")
        return 1
    if not same:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(text)
    print("unchanged" if same else "changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
