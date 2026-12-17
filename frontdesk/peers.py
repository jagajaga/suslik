# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's side of Suslik-to-Suslik (docs/CIRCLES.md §9.2, §10.1, §14.1): the owner's peer routes, the inbound
stream from federation, and answers out. desk-core mounts it (core_routes.mount_peers, FRONTDESK_PEERS=peers) on its
owner listener; the gateway proxies /api/v1/peers/* and /api/v1/asks/outgoing here literally.

Every write carries an envelope the owner's app signed. desk-core verifies it first (ctx.verify_envelope), federation
verifies it again against the chains it reads itself, and fed-signer a third time before the root signs anything.
Records are appended after federation acted, except a removal, which narrows: it is appended first, so the front
desk drops the peer even while federation is down.

Hooks agreed with phase 2:
  ctx.inbound_peer(ask_id, peer_fp, group, frame, received_at, root_pub)
                                                                 an ask from a bound peer becomes a card; an unknown
                                                                 or revoked root is refused (403) and dropped here
  send_answer(ctx, item)                                         desk-core calls it for a decision on a "group" ask
  ctx.peers_db_path / ctx.peers_open_dir                         this module's durable state (backed up) and its
                                                                 clear text, which is never backed up
  start(ctx)                                                     the receive loop, a thread of desk-core's process

It reads no setting: desk-core gives it federation's address and bearer (connect), from its own SETTINGS.

Times here, in what the routes answer and in what send_answer returns are epoch milliseconds, as everywhere in
desk-core. federation counts in seconds: _ms converts its send_at where its reply is taken, and nothing else does.

Nothing a peer sends reaches the owner's assistant: asks become cards, answers are kept for Asks ▸ Asked by me (in
clear only for OPEN_KEEP_MS) and sealed into the audit.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

import proto as P

try:                                                      # desk-core's error type, when mounted there
    from fdhttp import HttpError
except ImportError:                                       # standalone (this module's own tests)
    class HttpError(Exception):                           # fdhttp.HttpError's shape: the words are `error`
        def __init__(self, status: int, code: str, error: str = "", **extra):
            super().__init__(error or code)
            self.status, self.code, self.error, self.extra = status, code, error or code, extra

FP_RE = re.compile(r"[0-9a-f]{64}")
ID_RE = re.compile(r"[0-9a-f]{32}")
C_RE = re.compile(r"[0-9a-f]{64}")                        # a decision's commitment (proto.commitment, hex)
CARD_RE = re.compile(r"[a-z0-9._:-]{1,120}")
ASK_MAX = 1000
POLL_WAIT_S = 20
OPEN_KEEP_MS = 14 * 86_400_000                            # the words of an outgoing ask and its answer
PARK_FIRST_MS, PARK_MAX_MS = 5_000, 3_600_000             # a set-aside item is tried again after 5 s, doubling to 1 h


class FedError(Exception):
    def __init__(self, status: int, body: dict):
        super().__init__(f"federation answered {status}")
        self.status, self.body = status, body


def _circles() -> str:
    return os.environ.get("CIRCLES_DIR", "/circles")


class Federation:
    """federation's local interface (§10.1): JSON over HTTP with desk-core's bearer."""

    def __init__(self, url: str, bearer: str, opener=None):
        self.url, self.bearer = url.rstrip("/"), bearer
        self.opener = opener or urllib.request.urlopen

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"authorization": f"Bearer {self.bearer}", "content-type": "application/json"})
        try:
            with self.opener(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read() or b"{}")
            except ValueError:
                out = {}
            raise FedError(e.code, out if isinstance(out, dict) else {}) from None
        except (urllib.error.URLError, OSError) as e:
            raise FedError(503, {"error": "unreachable", "detail": type(e).__name__}) from None


FED: Federation | None = None
_CONNECT: tuple | None = None                             # (url, read_bearer), from desk-core


def connect(url: str, read_bearer) -> None:
    """Where federation answers, and how to read the bearer it takes: desk-core calls it once, before it mounts this
    module. The bearer is read on first use and, while it is missing, on every use: until then each call is a 503."""
    global FED, _CONNECT
    FED, _CONNECT = None, (url, read_bearer)


def fed() -> Federation:
    global FED
    if FED is None:
        url, read_bearer = _CONNECT or ("", None)
        try:
            bearer = read_bearer() if url else ""
        except (OSError, ValueError):                     # not there yet, or not a bearer
            bearer = ""
        if not bearer:
            raise FedError(503, {"error": "unreachable", "detail": "federation's address or bearer is missing: run "
                                                                   "./install module add federation, then "
                                                                   "scripts/stack restart desk-egress"})
        FED = Federation(url, bearer)
    return FED


# ---------------------------------------------------------------------------------------------------- own state

class Store:
    """durable (peers.db, backed up): which peer sent each inbound ask, outgoing asks without their words, the receive
    cursor. open (desk-open/peers/open.db, never backed up): the words of outgoing asks and their answers, and received
    items set aside because handling them failed."""

    def __init__(self, db_path: str, open_dir: str):
        os.makedirs(os.path.dirname(db_path) or ".", mode=0o700, exist_ok=True)
        os.makedirs(open_dir, mode=0o700, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.db.execute("ATTACH DATABASE ? AS open", (os.path.join(open_dir, "open.db"),))
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            PRAGMA open.secure_delete=ON;
            CREATE TABLE IF NOT EXISTS inbound (id TEXT PRIMARY KEY, peer TEXT NOT NULL, grp TEXT, at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS outgoing (id TEXT PRIMARY KEY, peer TEXT NOT NULL, person TEXT, sent_at INTEGER NOT NULL,
              send_at INTEGER, state TEXT NOT NULL, answered_at INTEGER);
            CREATE TABLE IF NOT EXISTS cursor (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS answers (c TEXT PRIMARY KEY, frame TEXT NOT NULL, taken INTEGER NOT NULL,
              send_at INTEGER, at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS open.words (id TEXT PRIMARY KEY, text TEXT NOT NULL, lang TEXT, answer TEXT,
              at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS open.parked (seq INTEGER PRIMARY KEY, item TEXT NOT NULL, tries INTEGER NOT NULL,
              next_at INTEGER NOT NULL, at INTEGER NOT NULL);
        """)

    def x(self, sql: str, *args):
        with self.lock:
            return self.db.execute(sql, args)

    def rows(self, sql: str, *args) -> list[dict]:
        with self.lock:
            cur = self.db.execute(sql, args)
            names = [c[0] for c in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def cursor(self) -> int:
        r = self.rows("SELECT v FROM cursor WHERE k = 'receive'")
        return r[0]["v"] if r else 0

    def set_cursor(self, v: int) -> None:
        self.x("INSERT OR REPLACE INTO cursor (k, v) VALUES ('receive', ?)", v)

    def expire(self, now_ms: int) -> None:
        self.x("DELETE FROM open.words WHERE at < ?", now_ms - OPEN_KEEP_MS)
        self.x("DELETE FROM open.parked WHERE at < ?", now_ms - OPEN_KEEP_MS)
        self.x("DELETE FROM inbound WHERE at < ?", now_ms - OPEN_KEEP_MS)
        self.x("DELETE FROM answers WHERE at < ?", now_ms - OPEN_KEEP_MS)


_STORES: dict[tuple[str, str], Store] = {}


def store(ctx) -> Store:
    db = getattr(ctx, "peers_db_path", None) or os.path.join(_circles(), "desk", "peers.db")
    od = getattr(ctx, "peers_open_dir", None) or os.path.join(_circles(), "desk-open", "peers")
    if (db, od) not in _STORES:
        _STORES[(db, od)] = Store(db, od)
    return _STORES[(db, od)]


# ---------------------------------------------------------------------------------------------------- helpers

def _now_ms() -> int:
    return int(time.time() * 1000)


def _ms(seconds) -> int | None:
    """One of federation's times (epoch seconds) in desk-core's unit."""
    return seconds * 1000 if isinstance(seconds, int) and not isinstance(seconds, bool) else None


def _fed_error(e: FedError) -> HttpError:
    status = e.status if e.status in (400, 403, 404, 409, 503) else 502
    return HttpError(status, str(e.body.get("error") or "federation"), str(e.body.get("detail") or ""))


def _call(method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    try:
        return fed().call(method, path, body, timeout)
    except FedError as e:
        raise _fed_error(e) from None


def _signed(body: dict) -> dict:
    s = body.get("signed")
    if not isinstance(s, dict):
        raise HttpError(400, "bad_request", "the body carries the owner's envelope as `signed`")
    return s


def _one(checked: dict, op: str) -> dict:
    found = [i["leaf"] for i in checked.get("changes", []) if i["leaf"].get("op") == op]
    if len(found) != 1:
        raise HttpError(400, "bad_request", f"the envelope carries one {op}")
    return found[0]


def _fp(body: dict) -> str:
    fp = (body.get("_params") or {}).get("fp", "")
    if not isinstance(fp, str) or not FP_RE.fullmatch(fp):
        raise HttpError(400, "bad_request", "not a Suslik's fingerprint")
    return fp


def binding(ctx, fp: str):
    """(asker id, person) bound to that root in the askers chain (asker.peer), unless revoked since; else None."""
    bound = None
    for r in ctx.chains.records["askers"]:
        if r.op == "asker.peer" and r.body.get("root") == fp:
            bound = (r.leaf["obj"], r.body.get("person"))
        elif r.op == "asker.revoke" and bound and r.body.get("asker") == bound[0]:
            bound = None
    return bound


# ---------------------------------------------------------------------------------------------------- routes

def invite(ctx, body):
    """§10.4 step 1: a one-member group, and the payload the app shows as a QR and a link."""
    signed = _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.invite"})
    _one(checked, "peer.invite")
    out = _call("POST", "/v1/invite", {"approval": signed})
    ctx.append(signed, checked)
    ctx.audit("peer.invite")
    return 200, {"code": out["code"], "payload": out["payload"], "expires": out["expires"]}


def accept(ctx, body):
    """§10.4 step 2: the owner scanned or opened an invite. One envelope: peer.accept (naming exactly that invite's
    group and root) and asker.peer (the person this Suslik belongs to), and optionally the person's name."""
    signed, code = _signed(body), body.get("code")
    if not isinstance(code, str) or not 0 < len(code) <= 512:
        raise HttpError(400, "bad_request", "code")
    checked = ctx.verify_envelope(signed, {"peer.accept", "asker.peer", "person.name"})
    acc, bound = _one(checked, "peer.accept"), _one(checked, "asker.peer")
    if bound["body"].get("root") != acc["body"].get("fp") or bound["body"].get("person") != acc["body"].get("person"):
        raise HttpError(400, "bad_request", "the binding names another Suslik or person than the accept")
    out = _call("POST", "/v1/accept", {"approval": signed, "code": code}, timeout=60)
    ctx.append(signed, checked)
    ctx.audit("peer.paired", person=bound["body"].get("person"))
    return 200, {"peer": out["peer"], "group": out["group"], "verified": False}


def bind(ctx, body):
    """The inviting side: a Suslik paired with this one (its `paired` card); the owner says whose it is."""
    fp, signed = _fp(body), _signed(body)
    checked = ctx.verify_envelope(signed, {"asker.peer", "person.name"})
    b = _one(checked, "asker.peer")
    if b["body"].get("root") != fp:
        raise HttpError(400, "bad_request", "the binding names another Suslik")
    peers = _call("GET", "/v1/peers")
    if not any(p.get("fp") == fp and not p.get("blocked") for p in peers.get("peers", [])):
        raise HttpError(404, "not_paired", "no Suslik with that fingerprint is paired")
    ctx.append(signed, checked)
    try:
        fed().call("POST", f"/v1/cards/paired-{fp}/dismiss", {})
    except FedError:
        pass                                              # the card only says it waits for this; it goes stale anyway
    ctx.audit("peer.paired", person=b["body"].get("person"))
    return 200, {"peer": fp, "person": b["body"].get("person")}


def list_peers(ctx, body):
    """Connected Susliks: federation's view, with the person each is bound to."""
    out = _call("GET", "/v1/peers")
    for p in out.get("peers", []):
        p["asker"], p["person"] = binding(ctx, p["fp"]) or (None, None)
    return 200, out


def safety(ctx, body):
    """Both roots; the apps compute the number themselves (federation/vectors/safety.json)."""
    return 200, _call("GET", f"/v1/peers/{_fp(body)}/safety")


def verify(ctx, body):
    """The owners compared safety numbers: peer.verify {peer, fp_self, fp_peer, version}; federation checks both
    fingerprints against the real roots."""
    fp, signed = _fp(body), _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.verify"})
    if _one(checked, "peer.verify")["body"].get("peer") != fp:
        raise HttpError(400, "bad_request", "the verify names another Suslik")
    out = _call("POST", "/v1/verify", {"approval": signed})
    ctx.append(signed, checked)
    ctx.audit("peer.verified", person=(binding(ctx, fp) or (None, None))[1])
    return 200, out


def remove(ctx, body):
    """A narrowing: the records go into the chains first, so the front desk ignores the peer at once; then federation
    commits the Remove (or leaves). peer.remove {peer, block}."""
    fp, signed = _fp(body), _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.remove", "asker.revoke"})
    if _one(checked, "peer.remove")["body"].get("peer") != fp:
        raise HttpError(400, "bad_request", "the remove names another Suslik")
    ctx.append(signed, checked)
    ctx.audit("peer.removed")
    try:
        out = fed().call("POST", "/v1/remove", {"approval": signed}, timeout=60)
    except FedError as e:
        e2 = _fed_error(e)                                # the binding is gone either way; federation catches up
        return 202, {"removed": True, "federation": {"error": e2.code, "detail": e2.error}}
    return 200, {"removed": True, **out}


def ask(ctx, body):
    """The owner asks another Suslik (§9.2). peer.ask binds the exact body by hash: {peer, type: "ask",
    body_sha256: dhash({text, owner_only, lang?})}. It leaves at the next delivery slot unless `now`."""
    fp, signed = _fp(body), _signed(body)
    text, lang, owner_only = body.get("text"), body.get("lang"), body.get("owner_only", False)
    if not isinstance(text, str) or not text or len(text) > ASK_MAX or not isinstance(owner_only, bool) \
            or not (lang is None or isinstance(lang, str) and 0 < len(lang) <= 35):
        raise HttpError(400, "bad_request", "text, lang or owner_only")
    frame_body = {"text": text, "owner_only": owner_only} | ({"lang": lang} if lang else {})
    checked = ctx.verify_envelope(signed, {"peer.ask"})
    if _one(checked, "peer.ask")["body"] != {"peer": fp, "type": "ask", "body_sha256": P.dhash(frame_body)}:
        raise HttpError(400, "bad_request", "the approval is for another ask")
    bound = binding(ctx, fp)
    if bound is None:
        raise HttpError(403, "not_bound", "that Suslik is not bound to a person, or was revoked")
    out = _call("POST", "/v1/send", {"peer": fp, "frame": {"type": "ask", "body": frame_body}, "approval": signed,
                                     "now": body.get("now") is True})
    s, now, send_at = store(ctx), _now_ms(), _ms(out.get("send_at"))
    s.x("INSERT OR REPLACE INTO outgoing (id, peer, person, sent_at, send_at, state) VALUES (?, ?, ?, ?, ?, 'queued')",
        out["id"], fp, bound[1], now, send_at)
    s.x("INSERT OR REPLACE INTO open.words (id, text, lang, at) VALUES (?, ?, ?, ?)", out["id"], text, lang, now)
    ctx.audit("peer.ask.sent", person=bound[1], ask=out["id"], texts={"question": text})
    return 200, {"id": out["id"], "send_at": send_at, "state": "queued"}


def outgoing(ctx, body):
    """Asks ▸ Asked by me. Times as epoch ms; the apps write the words around them."""
    s = store(ctx)
    s.expire(_now_ms())
    return 200, {"asks": s.rows(
        "SELECT o.id, o.peer, o.person, o.sent_at, o.send_at, o.state, o.answered_at, w.text, w.lang, w.answer "
        "FROM outgoing o LEFT JOIN open.words w ON w.id = o.id ORDER BY o.sent_at DESC LIMIT 200")}


def cards(ctx, body):
    """federation's own cards: a Suslik that paired with this one, a rejoin to accept, a quarantine, a removal, an
    epoch mismatch, an endpoint that moved."""
    return 200, _call("GET", "/v1/cards")


def dismiss_card(ctx, body):
    cid = (body.get("_params") or {}).get("id", "")
    if not isinstance(cid, str) or not CARD_RE.fullmatch(cid):
        raise HttpError(400, "bad_request", "card")
    return 200, _call("POST", f"/v1/cards/{cid}/dismiss", {})


def rejoin(ctx, body):
    """After a restore: the owner approves rejoining one quarantined group (peer.rejoin {group})."""
    signed = _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.rejoin"})
    _one(checked, "peer.rejoin")
    out = _call("POST", "/v1/rejoin", {"approval": signed}, timeout=60)
    ctx.append(signed, checked)
    return 200, out


def accept_rejoin(ctx, body):
    """The hub's owner accepts a restored Suslik's rejoin (peer.add {group, peer}) after checking with its owner."""
    signed = _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.add"})
    _one(checked, "peer.add")
    out = _call("POST", "/v1/rejoin/accept", {"approval": signed}, timeout=60)
    ctx.append(signed, checked)
    return 200, out


def revocation(ctx, body):
    """This device's copy of the pre-signed revocation (CIRCLES.md §10.7): peer.revocation {agree_pub}, signed by the
    device whose key-agreement key it names, is an approval only (never appended). fed-signer wraps the statement to
    that key, so neither desk-core nor the gateway can read or fire it."""
    signed = _signed(body)
    checked = ctx.verify_envelope(signed, {"peer.revocation"})
    agree = _one(checked, "peer.revocation")["body"].get("agree_pub")
    if not isinstance(agree, str) or not re.fullmatch(r"[A-Za-z0-9_-]{87}", agree):
        raise HttpError(400, "bad_request", "agree_pub is a P-256 key, SEC1 uncompressed, base64url")
    return 200, _call("POST", "/v1/revocation", {"approval": signed})


def _started(fn):
    """Every route makes sure the receive loop runs (desk-core calls start() at mount; this is the backstop)."""
    def h(ctx, body):
        start(ctx)
        return fn(ctx, body)
    h.__name__, h.__doc__ = fn.__name__, fn.__doc__
    return h


ROUTES = [(m, p, _started(f)) for m, p, f in (
    ("POST", "/v1/peers/invites", invite),
    ("POST", "/v1/peers/accept", accept),
    ("GET", "/v1/peers", list_peers),
    ("GET", "/v1/peers/cards", cards),
    ("POST", "/v1/peers/cards/:id/dismiss", dismiss_card),
    ("POST", "/v1/peers/rejoin", rejoin),
    ("POST", "/v1/peers/rejoin/accept", accept_rejoin),
    ("POST", "/v1/peers/revocation", revocation),
    ("GET", "/v1/peers/:fp/safety", safety),
    ("POST", "/v1/peers/:fp/verify", verify),
    ("POST", "/v1/peers/:fp/bind", bind),
    ("POST", "/v1/peers/:fp/asks", ask),
    ("DELETE", "/v1/peers/:fp", remove),
    ("GET", "/v1/asks/outgoing", outgoing),
)]


# ---------------------------------------------------------------------------------------------------- answers out

_ANSWERING = threading.Lock()


def send_answer(ctx, item: dict) -> dict:
    """desk-core's outbound item for a decision on a channel "group" ask (PROTOCOL.md §10): the owner's own words go
    to the peer that asked, co-signed by fed-signer after its own checks. Templates are refused until fed-signer
    renders them.

    desk-core hands an answer over again after a crash or a raised error (core_routes.mount_peers): it is taken once
    per decision commitment C, and a repeat is answered as the first was. A hand-off whose outcome is unknown
    (federation unreachable mid-call, its 5xx, a crash) goes again as the same frame id, and federation gives a frame
    id it queued its first reply again. So sent means federation's 200 and nothing else, whatever happened before: a
    4xx means that nothing went.

    What it raises, for desk-core's retry (PROTOCOL.md §10, "The federation module's answer hand-off")."""
    if not isinstance(item, dict) or item.get("type") != "answer" or not isinstance(item.get("decision"), dict):
        raise HttpError(400, "bad_item", "an answer item")
    c = item["decision"].get("C")
    if not isinstance(c, str) or not C_RE.fullmatch(c):
        raise HttpError(400, "bad_item", "the decision names no commitment")
    sender = (item["decision"].get("sender") or {}).get("leaf") or {}
    if sender.get("kind") == "template":
        raise HttpError(409, "template_to_peer", "a Suslik gets the owner's own words only; templates come later")
    if sender.get("do") != "send":
        raise HttpError(400, "bad_item", "only a decision to send leaves")
    text = (sender.get("body") or {}).get("text")
    if not isinstance(text, str) or not text:
        raise HttpError(400, "bad_item", "the decision carries no body")
    ask_id = item.get("ask")
    s = store(ctx)
    row = s.rows("SELECT peer FROM inbound WHERE id = ?", ask_id) if isinstance(ask_id, str) else []
    if not row:
        raise HttpError(404, "no_peer_ask", "no ask from a Suslik with that id")
    with _ANSWERING:                                      # one hand-off at a time: a repeat waits for the first
        done = s.rows("SELECT frame, taken, send_at FROM answers WHERE c = ?", c)
        if done and done[0]["taken"]:
            return {"id": done[0]["frame"], "send_at": done[0]["send_at"]}
        frame_id = done[0]["frame"] if done else os.urandom(16).hex()      # done: its outcome never came back
        if not done:
            s.x("INSERT INTO answers (c, frame, taken, send_at, at) VALUES (?, ?, 0, NULL, ?)", c, frame_id, _now_ms())
        out = _call("POST", "/v1/send", {"peer": row[0]["peer"], "decision": item["decision"],
                                         "verdict": item.get("verdict"),
                                         "frame": {"type": "answer", "id": frame_id, "re": ask_id, "body": {"text": text}}})
        send_at = _ms(out.get("send_at"))
        # before it counts as taken: an audit that fails is tried again with the repeat
        ctx.audit("peer.answer.sent", person=(binding(ctx, row[0]["peer"]) or (None, None))[1], ask=ask_id)
        s.x("UPDATE answers SET taken = 1, send_at = ? WHERE c = ?", send_at, c)
    return {"id": frame_id, "send_at": send_at}


# ---------------------------------------------------------------------------------------------------- inbound

def handle(ctx, item: dict) -> bool:
    """One item from federation's receive(); True when it is taken, or dropped for good; False while desk-core has no
    hook for it. What it raises is desk-core's own trouble with the item, to be tried again: doing so is safe."""
    f, fp = item.get("frame") or {}, item.get("peer", "")
    kind, s = f.get("type"), store(ctx)
    if kind == "ask":
        inbound = getattr(ctx, "inbound_peer", None)
        if inbound is None:
            return False                                  # no hook yet: federation keeps it for later
        if not ID_RE.fullmatch(str(f.get("id", ""))):
            return True
        try:
            inbound(f["id"], fp, item.get("group"), f, item.get("received_at"), item.get("root"))
        except HttpError as e:
            if e.status >= 500:
                raise
            return True                                   # an unknown or revoked root, a duplicate: dropped
        s.x("INSERT OR IGNORE INTO inbound (id, peer, grp, at) VALUES (?, ?, ?, ?)", f["id"], fp, item.get("group"), _now_ms())
        return True
    if kind in ("ask.held", "ask.closed", "answer"):
        row = s.rows("SELECT id, person FROM outgoing WHERE id = ? AND peer = ?", f.get("re"), fp)
        if not row:
            return True
        if kind == "answer":
            text = (f.get("body") or {}).get("text", "")
            s.x("UPDATE open.words SET answer = ? WHERE id = ?", text, f["re"])
            s.x("UPDATE outgoing SET state = 'answered', answered_at = COALESCE(answered_at, ?) WHERE id = ?", _now_ms(), f["re"])
            ctx.audit("peer.answer", person=row[0]["person"], ask=f["re"], texts={"answer": text})
        else:
            s.x("UPDATE outgoing SET state = ? WHERE id = ? AND state NOT IN ('answered', 'closed')",
                "waiting" if kind == "ask.held" else "closed", f["re"])
        return True
    return True                                           # proposals and newer types: not handled in this release


def _retry_parked(ctx, s: Store) -> None:
    """Try the items set aside earlier that are due; one that fails again waits longer, and goes after OPEN_KEEP_MS."""
    now = _now_ms()
    for r in s.rows("SELECT seq, item, tries FROM open.parked WHERE next_at <= ? ORDER BY seq", now):
        try:
            done = handle(ctx, json.loads(r["item"]))
        except Exception:                                 # its message may hold a peer's words: never logged
            done = False
        if done:
            s.x("DELETE FROM open.parked WHERE seq = ?", r["seq"])
        else:
            s.x("UPDATE open.parked SET tries = tries + 1, next_at = ? WHERE seq = ?",
                now + min(PARK_FIRST_MS << min(r["tries"], 20), PARK_MAX_MS), r["seq"])


def poll_once(ctx, wait: int = 0) -> int:
    """Take what federation received since the cursor, in order; acknowledge what was handled. An item desk-core
    cannot handle is set aside, acknowledged and tried again later: it never holds back the ones after it."""
    s = store(ctx)
    s.expire(_now_ms())
    _retry_parked(ctx, s)
    after = s.cursor()
    out = fed().call("GET", f"/v1/receive?after={after}&wait={wait}", timeout=wait + 10)
    upto, taken = after, 0
    for item in out.get("items", []):
        try:
            if not handle(ctx, item):
                break                                     # no hook yet: federation keeps it and what follows
        except Exception:                                 # its message may hold a peer's words: never logged
            now = _now_ms()
            s.x("INSERT OR IGNORE INTO open.parked (seq, item, tries, next_at, at) VALUES (?, ?, 1, ?, ?)",
                item["seq"], json.dumps(item), now + PARK_FIRST_MS, now)
        upto, taken = item["seq"], taken + 1
    if upto > after:
        fed().call("POST", "/v1/ack", {"upto": upto})
        s.set_cursor(upto)
    return taken


_POLLER: threading.Thread | None = None
_POLL_LOCK = threading.Lock()


def start(ctx) -> threading.Thread:
    """The receive loop, in a daemon thread of desk-core's process. Idempotent."""
    global _POLLER
    with _POLL_LOCK:
        if _POLLER is not None and _POLLER.is_alive():
            return _POLLER

        def loop():
            while True:
                try:
                    poll_once(ctx, wait=POLL_WAIT_S)
                except Exception:                         # never logged with the message: it may hold a peer's words
                    time.sleep(5)

        _POLLER = threading.Thread(target=loop, name="peers-receive", daemon=True)
        _POLLER.start()
        return _POLLER
