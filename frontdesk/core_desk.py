# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core: the front desk's internal core (docs/CIRCLES.md §4, §6, §7, §8; PROTOCOL.md §10, §12).

It holds the policy and the ledger, reads only the release store, signs cards, and turns the owner's signed decisions
into outbound items for desk-gate. It is not trusted by anyone downstream: the senders re-check every answer, the app
re-checks every card. What it must get right is what nobody else can see: budgets, probes, the audit chain, and that
an outsider's text never reaches anything but the parser (through desk-llm) and the owner.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import secrets
import threading
import time
import unicodedata

import assertion as AS
import canonical as CN
import chains as CH
import compkey
import core_fold as F
import core_ops as OPS
import draft_schema as DS
import parse_schema as PS
import proto as P
import render as R
import sender as SND
import ticks as TK
import wants as WN
from core_db import DB, Audit
from core_release import ReleaseStore
from fdhttp import HttpError

DAY_MS = 86400_000
DEFAULT_TTL_MS = 7 * DAY_MS
DECISION_VALID_MS = DAY_MS                 # a decision may be queued offline for 24 hours (§8.2)
NONCE_KEEP_MS = 2 * DAY_MS
QUOTE_THRESHOLD = 1.0
LANGS = ("en", "ru")
# how long after each failed try a question is read again: then every hour, until the ask ends
READ_AGAIN_MS = (60_000, 5 * 60_000, 15 * 60_000, 60 * 60_000)
WAITING_PER_TICK = 20               # cards redraft_waiting drafts again in one pass of the clock
# the drafter (suggest): the days a draft may be told, the owner's own words it may read, how often new facts are
# looked for, and how many drafts one ask may have (the proxy keeps the same limit, llmproxy.DRAFTS_PER_ASK)
CONTEXT_DAYS, CONTEXT_FIRST_DAYS, CONTEXT_QUOTES = 14, 7, 20
SUGGEST_LOOK_MS = 60_000
DRAFTS_PER_ASK = 3
FACTS_WAIT_MS = 5 * 60_000          # a person's rows not there now (his midnight, a signer down): look again after this
# a question's facts are picked by its words (wants.py): desk-export looks at its want within a minute or two (desk-dirty
# runs each minute and finds it due); desk-core looks every WANT_LOOK_MS meanwhile, the card saying the draft is being
# written. After WANT_WAIT_MS with no run, the card says the facts are late (never "no answer"), and it still looks.
WANT_LOOK_MS, WANT_WAIT_MS = 15_000, 10 * 60_000
WRITING_MS = 30 * 60_000            # his own words posted this recently (POST /check, old builds): he is writing on it
RENEW_MS = 30 * 60_000              # a card's flag statement this near its end is replaced (the day signer signs one
#                                     every 15 minutes for 2 hours, less only before the owner's midnight)
PROBE_RATE_HOUR, PROBE_RATE_FACTOR, PROBE_SWEEP_RANGES = 5, 3, 4
POLICY_REASONS = ("policy_intent", "policy_contour", "policy_precision")
# calendar answers (template parts, day rows, his-days statements): off while a circle is one set of ticked facts
# (policy.set3); the drafter writes every answer from those facts alone
CALENDAR = False
HELD_MAX = 20                       # the most asks desk-gate holds for one asker (gate.HELD_PER_ASKER)
_ID = re.compile(r"^[a-z]{2}_[A-Za-z0-9]{8,24}$")
_TOKEN = re.compile(r"[^\W_]+")


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str, n: int = 16) -> str:
    return prefix + "".join(secrets.choice(P.B32) for _ in range(n))


def _try_import(name: str):
    try:
        return __import__(name)
    except ImportError:
        return None


def channel_of(r) -> str:
    """An ask row's channel: "link" (an asker page) or "group" (a peer Suslik, frontdesk/peers.py)."""
    return (r["channel"] if "channel" in r.keys() else None) or "link"


def waiting(v, r) -> str | None:
    """Why an open ask is not a question card yet (desk_todo.py: the owner's to-dos): "device", asked from a phone he
    has not confirmed; "circle", asked by someone in no circle. None: it is a card. While it waits nothing of it goes
    to a model: no parse, no draft (ensure_parsed, read_again, _drafts)."""
    if channel_of(r) == "link" and v.device_state(r["asker"], r["cred_sha"]) != "confirmed":
        return "device"
    if not in_a_circle(v, r["person"]):
        return "circle"
    return None


def unconfirmed(v, r) -> bool:
    """Whether a link ask came from a phone of a live asker that the owner has not confirmed by its number: pending,
    its code sent, or never named. Nothing is sent to it (CIRCLES-RULES S8, PROTOCOL.md §10 "Recipients' devices"):
    desk-core refuses the owner's decision (`unconfirmed`) and the senders refuse any answer that still comes. A
    revoked asker or phone is refused as before (`recipient` here, `asker_revoked` or `device_revoked` there)."""
    a = v.askers.get(r["asker"])
    return a is not None and not a.revoked and a.creds.get(r["cred_sha"]) not in ("confirmed", "revoked")


def in_a_circle(v, person: str) -> bool:
    """Whether any circle he has not deleted lists the person: the one test of "in no circle", whether a person is in
    one circle or in several."""
    return any(person in (c.get("members") or []) for c in v.circles.values() if not c.get("deleted"))


def facts_changed(old: dict | None, new: dict) -> bool:
    """Whether the facts for an ask (Desk._facts_of) say something new since its last draft: the his-days statement
    or the parts shared changed, a row it had says something else, a trip or the owner's own words came or went. His
    days moving on are not new: at his midnight a day leaves the window and the next one comes in, so a day row is new
    only on a day the last draft's window held, and one gone is never new."""
    if old is None or old.get("rest") != new["rest"]:
        return True

    def inside(span, window) -> bool:
        return span is None or window is None or (span[0] <= window[1] and span[1] >= window[0])
    for i, h in new["rows"].items():
        if i in old["rows"]:
            if old["rows"][i] != h:
                return True
        elif inside(new["spans"].get(i), old.get("window")):
            return True
    return any(i not in new["rows"] and not i.startswith("d:") and inside(old["spans"].get(i), new["window"])
               for i in old["rows"])


class NoReading(Exception):
    """desk-llm gave no parse. `final`: it refused this very ask, so asking again changes nothing."""

    def __init__(self, what: str, final: bool = False):
        super().__init__(what)
        self.final = final


def _shows(text) -> bool:
    """A name with at least one character that shows: not a space, a control, a hidden (default-ignorable, such as
    U+200B or U+3164) or a blank braille character."""
    return any(not ch.isspace() and unicodedata.category(ch)[0] not in "ZC"
               and not CN._is("default_ignorable", ord(ch)) and ch != "\u2800" for ch in str(text or ""))


class Desk:
    def __init__(self, circles_dir: str, host: str = "", llm=None, clock=now_ms, ttl_ms: int = DEFAULT_TTL_MS,
                 audit_days: int = 365, rng=None, auto_answers: bool = False, drafter=None):
        self.dir, self.host, self.llm, self.clock = circles_dir, host, llm, clock
        self.drafter = drafter                              # desk-llm's /v1/draft (core.drafter_client), or none
        self._suggest_looked = 0                            # when suggest_again last looked for new facts
        self.ttl_ms, self.audit_days = ttl_ms, audit_days
        self.auto_answers = auto_answers                    # phase 3 can be switched on at all (core.py's SETTINGS)
        self.rng = rng or random.SystemRandom()
        self.db = DB(os.path.join(circles_dir, "desk", "circles.db"))
        self.open_dir = os.path.join(circles_dir, P.OPEN_DIR)
        os.makedirs(self.open_dir, exist_ok=True)
        self.priv = compkey.load_or_make(circles_dir, "desk-core")
        self.audit = Audit(self.db, self.audit_pub, self.priv, os.path.join(circles_dir, "desk"))
        self._st, self._st_key = None, None
        self._lock = threading.RLock()
        self._person_locks, self._person_locks_guard = {}, threading.Lock()
        self._waiting_tried = {}                            # ask -> what redraft_waiting last drafted it from
        self._peer_out_lock = threading.Lock()              # one pass over peer_out at a time
        self._peer_live = {}                                # peer_out id -> its hand-off still running
        self._wake = threading.Condition()
        self.canonical = _try_import("canonical")
        self.peers = None                                   # a mounted federation module (core_routes.mount_peers)

    # ---------------------------------------------------------------------------------------------- the chains

    def _chain_key(self):
        parts = []
        for c in P.CHAINS:                    # a record rewritten in place changes its mtime: verify again
            d = os.path.join(self.dir, "log", c)
            if os.path.isdir(d):
                with os.scandir(d) as it:
                    sts = [e.stat() for e in it]
                parts.append((len(sts), sum(x.st_mtime_ns ^ x.st_size for x in sts)))
            else:
                parts.append((0, 0))
        g = os.path.join(self.dir, "anchor", "genesis.cbor")
        parts.append(os.stat(g).st_mtime_ns if os.path.exists(g) else 0)
        return tuple(parts)

    def state(self) -> CH.State:
        """The verified chains. Anything that fails verification stops every route that needs them."""
        with self._lock:
            k = self._chain_key()
            if self._st is None or k != self._st_key:
                try:
                    st = CH.verify(self.dir)
                except CH.ChainError as e:
                    if "no genesis" in str(e):
                        raise HttpError(409, "no_genesis", "circles is not set up") from e
                    raise HttpError(503, "chains", "the signed logs do not verify") from e
                self._st, self._st_key = st, k
            # a waited revocation or a rotation takes effect at its due time: settled by the clock on every request,
            # not only when a chain file changes
            CH.settle_rotations(self._st, self.clock())
            return self._st

    def view(self) -> F.View:
        return F.fold(self.state())

    def has_genesis(self) -> bool:
        return os.path.exists(os.path.join(self.dir, "anchor", "genesis.cbor"))

    def home_tz(self) -> str | None:
        """The owner's home zone, from his signed home.set (its content row in log/content/)."""
        try:
            sha = self.view().home_sha
            text = CH.load_content(self.dir, sha) if sha else None
            tz = json.loads(text).get("tz") if text else None
            return tz if isinstance(tz, str) else None
        except (HttpError, CH.ChainError, ValueError, AttributeError, P.ProtoError):
            return None

    def audit_pub(self) -> str:
        return self.state().effective_audit_pub(self.clock())

    # ---------------------------------------------------------------------------------------------- envelopes

    def clock_refused(self, at_least: int = 0) -> HttpError:
        """422 `clock`: a signed ts desk-core's clock refuses, with its time (`server_time`, or `at_least` if that is
        later) so the app re-signs at it, in the owner's words."""
        from core_routes import _lang, words
        return HttpError(422, "clock", words(_lang(self))["approvers.refused.clock"],
                         server_time=max(self.clock(), at_least))

    def _heads_accept_ok(self, env: dict, body: dict, st: CH.State, leaves: list) -> None:
        """A `heads.accept` vouches, after a restore, for the heads the chains have at its position (chains.
        _names_its_heads), so desk-core takes one only signed within the approvers chain's window of its clock (422
        `clock`, with `server_time`), alone in its envelope, and naming the chains' current heads and seqs (409
        `heads`, with them): a stale one would vouch for records its signer never saw."""
        now = self.clock()
        if not now - CH.APPROVER_SKEW_MS <= env["ts"] <= now + CH.APPROVER_AHEAD_MS:
            raise self.clock_refused()
        if len(leaves) != 1:
            raise HttpError(400, "bad_envelope", "a heads.accept is signed alone")
        self._names_current_heads(body, st)

    def _names_current_heads(self, body: dict, st: CH.State) -> None:
        """409 `heads`, with the current heads and seqs, unless a heads.accept's body names exactly them."""
        heads, seqs = dict(st.heads), {c: st.seq(c) for c in P.CHAINS}
        if body != {"heads": heads, "seqs": seqs}:
            raise HttpError(409, "heads", "a heads.accept names the chains' current heads: replay the logs and sign "
                            "again", heads=heads, seqs=seqs)

    def _after_accept_ok(self, env: dict, st: CH.State) -> None:
        """A change signed against a `release` head older than the newest heads.accept (an offline queue, a second
        device) would stop that heads.accept vouching for the chains (chains._names_its_heads): after a restore every
        reader would stay stopped. 409 `heads`, with the current heads and seqs, so the app signs it again at them.
        One signed at the heads.accept's head but dated before it is a device clock behind: 422 `clock` with
        `server_time`, so the app's one retry signs at the server's time, or at the heads.accept's own if that is
        later (signed up to APPROVER_AHEAD_MS ahead): the retry is taken. At its head and time or later: taken."""
        for rec in reversed(st.records["release"]):
            if rec.op != "heads.accept" or rec.in_batch:
                continue
            if st.positions["release"][env["heads"]["release"]] < rec.seq:
                raise HttpError(409, "heads", "signed before the newest heads.accept: replay the logs and sign again",
                                heads=dict(st.heads), seqs={c: st.seq(c) for c in P.CHAINS})
            if env["ts"] < rec.env["ts"]:
                raise self.clock_refused(rec.env["ts"])
            return

    def _approver_refused(self, e: CH.ApproverRefused, st: CH.State) -> HttpError:
        """The 422 for a refused approvers change. `clock` and `ts_order` carry desk-core's time (`server_time`), and
        `ts_order` the newest approvers time (`last_ts`), so the app can say how far off the device's clock is; both
        say so in the owner's language."""
        if e.code not in ("clock", "ts_order"):
            return HttpError(422, e.code, str(e))
        if e.code == "clock":
            return self.clock_refused()
        from core_routes import _lang, words
        extra = {"server_time": self.clock()}
        if e.code == "ts_order":
            extra["last_ts"] = st.approvers_ts
        return HttpError(422, e.code, words(_lang(self))[f"approvers.refused.{e.code}"], **extra)

    def verify_envelope(self, signed, ops: frozenset | set, text_ops=frozenset(), decision: bool = False) -> dict:
        """Check a signed envelope from the app before anything is applied. Returns {"changes": [...], "texts": [...],
        "pages": [...], "senders": [...], "signer": key}. Every check fails closed with the route's error."""
        if not isinstance(signed, dict) or not {"env", "leaves", "sig"} <= set(signed) \
                or set(signed) - {"env", "leaves", "sig", "content"}:
            raise HttpError(400, "bad_envelope", "the body is {env, leaves, sig}")
        env, leaves = signed["env"], signed["leaves"]
        try:
            P.check_env(env)
        except P.ProtoError as e:
            raise HttpError(400, "bad_envelope", str(e)) from e
        if not isinstance(leaves, list) or not 1 <= len(leaves) <= 1 << P.MERKLE_DEPTH:
            raise HttpError(400, "bad_envelope", "leaves")
        st = self.state()
        for c in P.CHAINS:
            if env["heads"][c] not in st.positions[c]:
                raise HttpError(409, "heads", "a head in the envelope is not in its chain")
        signer = st.approvers.get(env["key"])
        # a device whose recovery-key revocation is pending only narrows (chains.narrows: asker.suspend only with
        # on: true), and signs no send
        narrow = not decision and all(isinstance(it, dict) and isinstance(it.get("leaf"), dict)
                                      and it["leaf"].get("t") == "change"
                                      and CH.narrows(it["leaf"].get("chain"), it["leaf"].get("op"),
                                                     it["leaf"].get("body")) for it in leaves)
        ap = st.approvers_seq_of(env["heads"]["approvers"])
        if signer is None or not st.key_valid(env["key"], narrowing=True) \
                or not st.key_valid(env["key"], ap, narrowing=True):
            raise HttpError(403, "not_approver", "not signed by a valid approver")
        if not narrow and (st.suspended(env["key"]) or st.suspended(env["key"], ap)):
            raise HttpError(403, "suspended", "this device's revocation is pending: it only narrows")
        out = {"changes": [], "texts": [], "pages": [], "senders": [], "signer": env["key"], "items": []}
        before: dict = {}                 # (chain, obj) -> how many records this envelope's earlier leaves will add
        for item in leaves:
            if not isinstance(item, dict) or set(item) != {"leaf", "index", "path"}:
                raise HttpError(400, "bad_leaf", "a leaf is {leaf, index, path}")
            leaf = item["leaf"]
            if not P.verify_leaf(env, leaf, item["index"], item["path"], signed["sig"], signer.pub):
                raise HttpError(400, "bad_envelope", "the signature does not verify")
            t = leaf.get("t")
            if t == "change":
                if set(leaf) != {"t", "salt", "chain", "op", "obj", "base_version", "body"} \
                        or not isinstance(leaf["body"], dict):
                    raise HttpError(400, "bad_leaf", "a change leaf")
                if leaf["op"] not in ops or not OPS.obj_ok(leaf):
                    raise HttpError(400, "op_not_here", f"{leaf.get('op')} does not belong on this route")
                # the leaves are appended in their order, so one for an object an earlier leaf here changes names the
                # version that leaf makes (asker.pending, then asker.nonce). Not on the approvers chain, whose rules
                # below are judged at the state before the envelope, nor beside a decision, which reads one change of
                # a kind: there a second change of an object stays stale
                vk = (leaf["chain"], leaf["obj"])
                cur = st.versions.get(vk, 0)
                if leaf["base_version"] != cur + before.get(vk, 0):
                    raise HttpError(409, "stale", "replay the logs and sign again",
                                    versions={f"{leaf['chain']}:{leaf['obj']}": cur})
                if leaf["chain"] == "approvers":
                    try:
                        CH.approver_rule(st, env["key"], leaf["op"], leaf["body"], env["ts"], self.clock())
                    except CH.ApproverRefused as e:
                        raise self._approver_refused(e, st) from e
                if leaf["op"] == "heads.accept":
                    self._heads_accept_ok(env, leaf["body"], st, leaves)
                if not decision and leaf["chain"] != "approvers" and leaf["op"] not in OPS.NEVER_APPENDED:
                    before[vk] = before.get(vk, 0) + 1
                out["changes"].append(item)
            elif t == "text":
                if set(leaf) != {"t", "salt", "sha256"} or env["op"] not in text_ops:
                    raise HttpError(400, "op_not_here", "a text leaf does not belong here")
                P.unhex32(leaf["sha256"])
                out["texts"].append(item)
            elif t in ("decision.page", "decision.sender") and decision and env["op"] in P.DECIDE_OPS:
                out["pages" if t == "decision.page" else "senders"].append(item)
            else:
                raise HttpError(400, "bad_leaf", "a leaf of a kind this route does not take")
        if not decision and env["op"] not in ops | set(text_ops):
            raise HttpError(400, "op_not_here", "the envelope's op")
        if out["changes"] and not decision and env["op"] != out["changes"][0]["leaf"]["op"]:
            raise HttpError(400, "bad_envelope", "an envelope's op is its first leaf's op")
        if any(it["leaf"]["op"] not in OPS.NEVER_APPENDED for it in out["changes"]):
            self._after_accept_ok(env, st)
        if out["changes"] and any(r.env["key"] == env["key"] and r.env["ctr"] == env["ctr"]
                                  and P.commitment(r.env) != P.commitment(env)
                                  for c in P.CHAINS for r in st.records[c]):
            raise HttpError(409, "replay", "this counter was used")      # as the chains refuse it, before any write
        out["content"] = self._content(signed, out["changes"])      # this request's own: never shared across requests
        self._contour_names_ok(out["changes"], out["content"])
        out["items"] = leaves
        out["verified_as"] = (frozenset(ops), frozenset(text_ops), decision)   # apply() checks it again, as it was
        return out

    def person_lock(self, person) -> threading.RLock:
        """One lock per person: a decision's checks and its writes (the ask still open, budgets, holds, suspension),
        and a hold raised or lifted, never interleave with another's for the same person. Taken before the write
        lock, never inside it."""
        with self._person_locks_guard:
            return self._person_locks.setdefault(person, threading.RLock())

    def _content(self, signed: dict, changes: list) -> list:
        pending = []
        rows = signed.get("content") or {}
        if not isinstance(rows, dict):
            raise HttpError(400, "bad_content", "content")
        need = []
        for item in changes:
            fs = OPS.CONTENT_FIELDS.get(item["leaf"]["op"])
            for f in (fs if isinstance(fs, tuple) else (fs,) if fs else ()):
                h = item["leaf"]["body"].get(f)
                if isinstance(h, str):
                    # a policy.set3's lists of facts may be long; any other text is short
                    need.append((h, TK.REFS_MAX if item["leaf"]["op"] == "policy.set3" else 4000))
        for h, most in need:
            path = os.path.join(self.dir, "log", "content", f"{h}.cbor")
            row = rows.get(h)
            if row is None:
                if not os.path.exists(path):
                    raise HttpError(400, "bad_content", "a leaf names text that was not sent")
                continue
            if not isinstance(row, dict) or set(row) != {"salt", "text"} or not isinstance(row["text"], str) \
                    or len(row["text"]) > most:
                raise HttpError(400, "bad_content", "a content row is {salt, text}")
            raw = P.dcbor(row)
            if P.hx(raw) != h:
                raise HttpError(400, "bad_content", "a content row does not match its hash")
            pending.append((path, raw))
        return pending

    def _contour_names_ok(self, changes: list, content: list) -> None:
        """Each contour.name ({contour, name_sha}) names one live part, of the newest contours.set or of the one signed
        in the same envelope (his one Confirm signs the names of the parts Suslik found with the list that adds them,
        and their kinds), and a text that shows something: an app signs no grant under a blank name."""
        names = [it["leaf"]["body"] for it in changes if it["leaf"]["op"] == "contour.name"]
        if not names:
            return
        known = [{"id": k, **c} for k, c in self.view().contours.items()]
        for it in changes:
            if it["leaf"]["op"] == "contours.set":
                known = [c for c in it["leaf"]["body"].get("contours") or [] if isinstance(c, dict)]
        live = {c.get("id") for c in known if not c.get("deleted")}
        sent = {P.hx(raw): P.dcbor_decode(raw)["text"] for _, raw in content}
        for b in names:
            h = b.get("name_sha")
            if set(b) != {"contour", "name_sha"} or not isinstance(h, str):
                raise HttpError(400, "bad_leaf", "a contour.name is {contour, name_sha}")
            if b["contour"] not in live:
                from core_routes import _lang, words
                raise HttpError(422, "unknown_contour", words(_lang(self))["contour.name.unknown"])
            text = sent.get(h)
            if text is None:
                text = CH.load_content(self.dir, h)
            if not _shows(text):
                raise HttpError(400, "bad_content", "a name needs at least one character that shows")

    def _replay_check(self, env: dict, until: int) -> None:
        with self.db.tx() as db:
            if db.one("SELECT 1 FROM seen_env WHERE id=? OR (key=? AND ctr=?) OR nonce=?", env["id"], env["key"],
                      env["ctr"], env["nonce"]):
                raise HttpError(409, "replay", "this envelope, counter or nonce was used")
            db.x("INSERT INTO seen_env(id, key, ctr, nonce, until) VALUES(?,?,?,?,?)", env["id"], env["key"],
                 env["ctr"], env["nonce"], until)

    def apply(self, signed: dict, checked: dict, recheck=None) -> dict:
        """Append the change leaves (one writer: desk-core), write their content rows, audit, and answer `applied`.
        Under the write lock it verifies the envelope again, and runs the route's own checks of mutable state
        (`recheck`), at the state it appends to: anything appended since the route's checks is seen."""
        if any(it["leaf"]["op"] in OPS.NEVER_APPENDED for it in checked["changes"]):
            raise HttpError(422, "refused", "an approval that is never appended")
        return self.applied(self.append(signed, checked, recheck))

    def append(self, signed: dict, checked: dict, recheck=None) -> list:
        """apply()'s write to the chains, alone: the records, or a refusal with nothing appended. It writes nothing in
        circles.db, so a decision runs it inside its own transaction, as that transaction's last step."""
        recs = []
        for it in checked["changes"]:
            if it["leaf"]["op"] == "circle.members" and TK.members_of(it["leaf"]["body"], it["leaf"]["obj"])[1] is None:
                # every reader would empty the circle (ticks.members_of): never appended
                raise HttpError(422, "bad_members", "a circle.members body is {circle, people: [each once]}")
        with self._lock:
            for path, raw in checked.get("content") or []:
                if not os.path.exists(path):
                    CH.write_atomic(path, raw)
            if checked["changes"]:
                # the envelope again, at the state it appends to: a caller that did not hold writing() since
                # verify_envelope (a federation module's verify, then append) may have let another append in between
                # (a heads.accept, a revocation, a change after which this heads.accept's heads are stale)
                self.verify_envelope(signed, *checked["verified_as"])
                if recheck is not None:
                    recheck()
                st = self.state()
                try:
                    recs = CH.append(self.dir, {"env": signed["env"], "leaves": checked["changes"],
                                                "sig": signed["sig"]}, st)
                except CH.ChainError as e:
                    msg = str(e)
                    if "stale" in msg:
                        raise HttpError(409, "stale", "replay the logs and sign again") from e
                    if "counter" in msg:
                        raise HttpError(409, "replay", "this counter was used") from e
                    raise HttpError(422, "refused", "the chains refuse this change") from e
                self._st = None
        return recs

    def applied(self, recs: list) -> dict:
        """What follows an append: the audit rows, redrafts and the readers' trigger; answers `applied`."""
        for r in recs:
            kind = "binding.changed" if r.chain == "askers" else "change.applied"
            self.audit.append(kind, texts={"op": r.op, "chain": r.chain, "seq": r.seq}, now_ms=self.clock())
        self.on_applied(recs)
        if recs:
            self.publish_heads()
        st = self.state()
        return {"records": [{"chain": r.chain, "seq": r.seq, "hash": r.hash} for r in recs], "heads": dict(st.heads),
                "marks": self.marks()}

    def publish_heads(self) -> None:
        """desk/heads.json, {heads, at}: the readers' 1-minute trigger (frontdesk/dirty.py). Untrusted by design: a
        reader that runs on it verifies the logs itself, so a wrong file costs a run, never a wrong answer."""
        try:
            heads = dict(self.state().heads)
        except HttpError:
            return
        CH.write_atomic(os.path.join(self.dir, "desk", "heads.json"),
                        json.dumps({"heads": heads, "at": self.clock()}, sort_keys=True).encode())

    def on_applied(self, recs) -> None:
        """Changes that redraft: confirming a device, moving people, policies, holds lifted (§6.1, §9.1)."""
        if not recs:
            return
        v = self.view()
        for r in recs:
            if r.op in ("asker.revoke", "asker.invite"):     # a revoked device, or an asker invited anew: unflagged
                cred = r.body.get("cred_sha256") if r.op == "asker.revoke" else None
                creds = [cred] if P.cred_ok(cred) else [x["cred_sha"] for x in self.db.q(
                    "SELECT cred_sha FROM creds WHERE asker=?", r.body.get("asker"))]
                for c in creds:
                    self.db.x("DELETE FROM copied WHERE cred_sha=?", c)
            if r.op == "asker.confirm":
                self.redraft(person=v.askers[r.body["asker"]].person if r.body.get("asker") in v.askers else None)
            elif r.op in ("policy.set", "policy.set2", "policy.set3", "circle.members", "circle.delete", "policy.widen",
                          "contours.set", "hold.lift", "budgets.set"):
                self.redraft(person=r.body.get("person"))
            elif r.op == "asker.suspend" and r.body.get("asker") in v.askers:
                self.redraft(person=v.askers[r.body["asker"]].person)        # held, or drafted again on a lift
                if r.body.get("on") is False:
                    import core_decide as D
                    D.resume_suspended(self, r.body["asker"])
        import core_sched
        core_sched.auto_off(self)            # a card that stopped going by itself says so now, not at the next tick

    def marks(self) -> list:
        """Every reader's signed mark (marks/<reader>/mark.cbor, PROTOCOL.md §9), passed on unread."""
        import core_readers
        d = os.path.join(self.dir, "marks")
        names = sorted(os.listdir(d)) if os.path.isdir(d) else []
        return [m for m in (core_readers.signed_mark(self.dir, r) for r in names) if m is not None]

    # ---------------------------------------------------------------------------------------------- inbound (gate)

    def inbound(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise HttpError(400, "bad_json")
        if body.get("type") == "register":
            return self._register(body)
        if body.get("type") == "ask":
            return self._ask(body)
        if body.get("type") == "refused":
            import core_decide as D
            return D.refused(self, body)
        if body.get("type") == "sent":
            import core_decide as D
            return D.delivered(self, body)
        if body.get("type") == "slot":
            import core_decide as D
            return D.slot_set(self, body)
        if body.get("type") == "undone":
            import core_decide as D
            return D.taken_back(self, body)
        if body.get("type") == "cred_count":
            return self._cred_count(body)
        if body.get("type") == "held":
            return self._held(body)
        raise HttpError(400, "bad_type")

    def _held(self, b: dict) -> dict:
        """How many asks desk-gate holds now for a device the askers chain does not name yet (PROTOCOL.md §12): the
        count alone, on that device's row in the owner's to-do (GET /v1/asks `to_confirm`). The newest count replaces
        the one before; 0 clears it. A device desk-core does not know changes nothing (and is answered the same)."""
        sha, asker, n = b.get("cred_sha256"), b.get("asker"), b.get("n")
        if set(b) != {"type", "asker", "cred_sha256", "n"} or not isinstance(sha, str) \
                or not re.fullmatch(r"[0-9a-f]{64}", sha) or not isinstance(asker, str) \
                or not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= HELD_MAX:
            raise HttpError(400, "bad_held", "{type: \"held\", asker, cred_sha256, n}")
        if not self.db.one("SELECT 1 FROM creds WHERE cred_sha=? AND asker=?", sha, asker):
            return {"ok": True}
        if n:
            self.db.x("INSERT OR REPLACE INTO held_asks(cred_sha, asker, n, at) VALUES(?,?,?,?)", sha, asker, n,
                      self.clock())
        else:
            self.db.x("DELETE FROM held_asks WHERE cred_sha=?", sha)
        return {"ok": True}

    def _cred_count(self, b: dict) -> dict:
        """desk-gate refused a sign-in whose passkey's signature count did not go up: the passkey may have been
        copied. The device row is flagged with when desk-core heard it, until the device is revoked or its asker
        invited again. An unknown hash changes nothing (and is answered the same)."""
        sha = b.get("cred_sha256")
        if set(b) != {"type", "cred_sha256"} or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise HttpError(400, "bad_cred_count", "{type: \"cred_count\", cred_sha256}")
        if self.db.one("SELECT 1 FROM creds WHERE cred_sha=?", sha) and \
                not self.db.one("SELECT 1 FROM copied WHERE cred_sha=?", sha):
            at = self.clock()
            self.db.x("INSERT INTO copied(cred_sha, at) VALUES(?, ?)", sha, at)
            self.event("device", f"copied:{sha}:{at}", through_quiet=False)
        return {"ok": True}

    def _register(self, b: dict) -> dict:
        asker, cred, pub = b.get("asker"), b.get("cred"), b.get("cred_pub")
        try:
            P.load_pub(pub)
        except (P.ProtoError, TypeError, ValueError) as e:
            raise HttpError(400, "bad_cred") from e
        v = self.view()
        a = v.askers.get(asker)
        if a is None or a.revoked or not isinstance(cred, str) or len(cred) > 1024:
            raise HttpError(404, "unknown_asker")
        sha = AS.cred_sha256(pub)
        self.db.x("INSERT OR IGNORE INTO creds(cred_sha, cred_id, asker, cred_pub, at) VALUES(?,?,?,?,?)", sha, cred,
                  asker, pub, self.clock())
        self.audit.append("binding.changed", a.person, texts={"registered": sha}, now_ms=self.clock())
        self.event("device", f"device:{sha}", through_quiet=False)
        return {"ok": True}

    def _ask(self, b: dict) -> dict:
        """§7.1 steps 1–3: re-verify the assertion against the askers chain, the replay set, ask_ttl; then queue."""
        ask_id, asker, ask, assertion = b.get("ask_id"), b.get("asker"), b.get("ask"), b.get("assertion")
        if not isinstance(ask_id, str) or not re.match(r"^ak_[A-Z2-7]{16}$", ask_id):
            raise HttpError(400, "bad_ask_id")
        if not isinstance(assertion, dict) or not isinstance(ask, dict):
            raise HttpError(400, "bad_ask")
        if not isinstance(ask.get("text"), str) or len(ask["text"]) > 1000:
            raise HttpError(400, "bad_ask")
        if self.db.one("SELECT 1 FROM asks WHERE id=?", ask_id):
            return {"ok": True, "dup": True}
        v = self.view()
        a = v.askers.get(asker)
        if a is None or a.revoked:
            raise HttpError(403, "unknown_asker")
        row = self.db.one("SELECT * FROM creds WHERE cred_id=? AND asker=?", assertion.get("cred"), asker)
        if row is None:
            raise HttpError(403, "unknown_cred")
        dev = v.device_state(asker, row["cred_sha"])
        if dev not in ("pending", "nonce_sent", "confirmed"):
            raise HttpError(403, "unknown_cred")       # only credentials in the askers chain, pending or confirmed
        now = self.clock()
        try:
            rkey = AS.check(assertion, ask, row["cred_pub"], self.host, now, self.ttl_ms)
        except AS.AssertionError_ as e:
            raise HttpError(403, "assertion", str(e)) from e
        with self.db.tx() as db:
            if db.one("SELECT 1 FROM replay WHERE key=?", rkey):
                raise HttpError(409, "replay")
            db.x("INSERT INTO replay(key, until) VALUES(?, ?)", rkey, now + self.ttl_ms)
            db.x("INSERT INTO asks(id, asker, person, cred_sha, ask_sha256, owner_only, lang, tz, received_at, "
                 "expires_at, state) VALUES(?,?,?,?,?,?,?,?,?,?,?)", ask_id, asker, a.person, row["cred_sha"],
                 P.ask_sha256(ask), int(ask["owner_only"]), ask["lang"], ask["tz"], now, now + self.ttl_ms, "new")
        self._write_open(ask_id, {"ask": ask, "assertion": assertion, "cred_pub": row["cred_pub"], "parse": None})
        self.audit.append("ask.received", a.person, ask_id, {"question": ask["text"]}, now_ms=now)
        with self._wake:
            self._wake.notify_all()
        return {"ok": True}

    # ---------------------------------------------------------------------------------------------- peers' asks

    def peer_binding(self, root_fp: str):
        """(asker id, person) bound to a peer's root in the askers chain (asker.peer), unless revoked since."""
        bound = None
        for rec in self.state().records["askers"]:
            if rec.op == "asker.peer" and rec.body.get("root") == root_fp:
                bound = (rec.leaf["obj"], rec.body.get("person"))
            # deliberate: any revoke of the peer asker, even one naming a device, unbinds it (a peer has no devices
            # of its own to revoke; a proof check fails closed). tests/test_frontdesk_core_peers.py pins it
            elif rec.op == "asker.revoke" and bound and rec.leaf.get("obj") == bound[0]:
                bound = None
        return bound

    def peer_verified(self, root_fp: str) -> bool:
        """The owner compared safety numbers with that peer (peer.verify), and has not removed it since."""
        ok = False
        for rec in self.state().records["changes"]:
            if rec.op == "peer.verify" and rec.body.get("peer") == root_fp:
                ok = True
            elif rec.op == "peer.remove" and rec.body.get("peer") == root_fp:
                ok = False
        return ok

    def inbound_peer(self, ask_id: str, peer_fp: str, group: str, frame: dict, received_at: int | None,
                     root_pub: str | None = None) -> dict:
        """An ask frame from a bound peer (PROTOCOL.md §10: channel "group", ask_sha256 = dhash(frame)) becomes a card
        like a link ask. `root_pub` (base64url Ed25519) is what federation saw the peer's credential name; desk-core
        (and desk-llm-proxy again) verify the co-signature under the root pinned in `askers` (§7.1 step 1), so our own
        federation cannot forge a peer's ask."""
        if not isinstance(ask_id, str) or not re.fullmatch(r"[0-9a-f]{32}", ask_id):
            raise HttpError(400, "bad_ask_id")
        if not isinstance(peer_fp, str) or not re.fullmatch(r"[0-9a-f]{64}", peer_fp) or not isinstance(group, str):
            raise HttpError(400, "bad_peer")
        body = frame.get("body") if isinstance(frame, dict) else None
        if not isinstance(body, dict) or frame.get("type") != "ask" or frame.get("id") != ask_id \
                or not isinstance(body.get("text"), str) or not body["text"] or len(body["text"]) > 1000 \
                or not isinstance(body.get("owner_only", False), bool):
            raise HttpError(400, "bad_ask")
        bound = self.peer_binding(peer_fp)
        if bound is None:
            raise HttpError(403, "unknown_peer")
        asker, person = bound
        if self.db.one("SELECT 1 FROM asks WHERE id=?", ask_id):
            return {"ok": True, "dup": True}
        v = self.view()
        lang = body.get("lang") if body.get("lang") in LANGS else (v.owner_lang or "en")
        tz = body.get("tz") if isinstance(body.get("tz"), str) else "UTC"        # never the owner's own zone
        ask = {"text": body["text"], "owner_only": bool(body.get("owner_only", False)), "lang": lang, "tz": tz}
        import llmproxy as LP
        try:
            LP.check_peer_proof(self.state(), {"asker": asker, "frame": frame, "group": group, "root_pub": root_pub},
                                ask)
        except LP.Refused as e:
            raise HttpError(403, "bad_cosig", "the co-signature does not verify under the pinned root") from e
        now = self.clock()
        with self.db.tx() as db:
            db.x("INSERT INTO asks(id, asker, person, cred_sha, ask_sha256, owner_only, lang, tz, received_at, "
                 "expires_at, state, channel) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ask_id, asker, person, "",
                 P.dhash(frame), int(ask["owner_only"]), lang, tz, now, now + self.ttl_ms, "new", "group")
        self._write_open(ask_id, {"ask": ask, "frame": frame, "group": group, "root_pub": root_pub, "peer": peer_fp,
                                  "received_at": received_at, "parse": None})
        self.audit.append("ask.received", person, ask_id, {"question": ask["text"]}, now_ms=now)
        with self._wake:
            self._wake.notify_all()
        return {"ok": True}

    # ---------------------------------------------------------------------------------------------- open texts

    def _open_path(self, ask_id: str) -> str:
        if not re.fullmatch(r"ak_[A-Z2-7]{16}|[0-9a-f]{32}", ask_id):        # a link ask, or a peer's frame id
            raise HttpError(400, "bad_ask_id")
        return os.path.join(self.open_dir, f"{ask_id}.json")

    def _write_open(self, ask_id: str, data: dict) -> None:
        CH.write_atomic(self._open_path(ask_id), json.dumps(data, ensure_ascii=False).encode(), mode=0o600)

    def read_open(self, ask_id: str) -> dict | None:
        try:
            with open(self._open_path(ask_id), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def drop_open(self, ask_id: str) -> None:
        """An open ask's clear text, and its card, are gone once it is decided or closed (§7.6, the canary test)."""
        base = self._open_path(ask_id)
        for p in (base, base[:-5] + ".card.cbor"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        WN.drop(self.dir, ask_id)                   # what it wanted from his memory goes with it

    def load_card(self, ask_id: str):
        """(card, sig, sha) of an open ask's current card, or None once the ask is decided or closed."""
        r = self.db.one("SELECT sig, sha FROM cards WHERE ask=?", ask_id)
        if r is None:
            return None
        try:
            with open(self._open_path(ask_id)[:-5] + ".card.cbor", "rb") as f:
                card = P.dcbor_decode(f.read())
        except FileNotFoundError:
            return None
        if P.dhash(card) != r["sha"]:
            return None
        return card, r["sig"], r["sha"]

    # ---------------------------------------------------------------------------------------------- processing

    def process_pending(self) -> int:
        """Budgets and probes, then the parse, then the card, for every new ask (§7.1 steps 3–7)."""
        n = 0
        for r in self.db.q("SELECT id FROM asks WHERE state='new' ORDER BY received_at"):
            self._process(r["id"])
            n += 1
        return n

    def _process(self, ask_id: str) -> None:
        r = self.db.one("SELECT * FROM asks WHERE id=?", ask_id)
        o = self.read_open(ask_id)
        if r is None or o is None:
            return
        v = self.view()
        # under the person's lock: a decision's checks and writes, or a hold lifted (release_hold), never in between.
        # A held ask is opened and drafted as held inside it, so a lift that waited on it finds it open and releases
        # it; never a hold raised again, nor an ask left collapsed, after the owner lifted it
        with self.person_lock(r["person"]):
            held = self._budget_or_probe(r, v)
            if held:
                if held == "hold":
                    self.db.x("INSERT OR IGNORE INTO holds(person, since, reason) VALUES(?,?,?)", r["person"],
                              self.clock(), held)
                self.db.x("UPDATE asks SET state='open', collapsed=1 WHERE id=?", ask_id)
                self.draft_and_sign(ask_id, held=held)
        if not held:                     # an ask over budget or under a hold never reaches the parser (§7.6)
            o = self.ensure_parsed(ask_id) or o
            # closed while the model was asked (its asker revoked): it stays closed
            self.db.x("UPDATE asks SET state='open', collapsed=0 WHERE id=? AND state='new'", ask_id)
            if self.read_open(ask_id) is None:
                return
            self.draft_and_sign(ask_id)
        self._tell_urgent(r, v, o)

    def _tell_urgent(self, r, v: F.View, o: dict) -> None:
        if self._is_urgent(r, v, o):
            self.db.x("UPDATE asks SET urgent=1 WHERE id=?", r["id"])
            self.event("urgent", f"urgent:{r['id']}", through_quiet=False)

    def ensure_parsed(self, ask_id: str) -> dict | None:
        """The ask's open record, parsed by desk-llm through the proxy if it was not yet (never an owner-only ask). A
        try that failed is written down in it (`reading`: the tries, the answers that failed the check, and when the next
        one is due, null for never), so a restart changes nothing."""
        r = self.db.one("SELECT * FROM asks WHERE id=?", ask_id)
        o = self.read_open(ask_id)
        if r is None or o is None or r["owner_only"] or o.get("parse") is not None or self.llm is None:
            return o
        if waiting(self.view(), r) is not None:                   # nothing of it to a model before he acts
            return o
        if self.blocked(r["person"]):                              # nor ever for someone who gets only the no
            return o
        signed, why = self._parse(o, r)                            # up to a minute, so under no lock
        with self.person_lock(r["person"]):
            o = self.read_open(ask_id)
            if o is None or o.get("parse") is not None:            # gone meanwhile, or another try was quicker
                return o
            if signed is not None:
                o["parse"] = signed
                o.pop("reading", None)
            else:
                had = o.get("reading") or {"tries": 0, "bad": 0}
                tries, bad = had["tries"] + 1, had["bad"] + (why == "bad")
                wait = READ_AGAIN_MS[min(tries, len(READ_AGAIN_MS)) - 1]
                o["reading"] = {"tries": tries, "bad": bad,
                                "next_at": None if why == "final" or bad > 1 else self.clock() + wait}
            self._write_open(ask_id, o)
        if signed is not None:
            self.audit.append("ask.parsed", r["person"], ask_id, None, now_ms=self.clock())
        return o

    def release_waiting(self, person: str) -> list:
        """Once he confirms a phone or places a person: their open questions that no longer wait on him (`waiting`)
        are read now and drafted again, as a hold's end does (core_decide.release_hold), not at the worker's next
        turn. One held or over budget is not read (§7.6). Returns the ids that no longer wait."""
        v, out = self.view(), []
        for r in self.db.q("SELECT * FROM asks WHERE person=? AND state='open' ORDER BY received_at, id", person):
            if waiting(v, r) is not None:
                continue
            out.append(r["id"])
            if self.held_now(r) not in ("hold", "over_budget"):
                self.ensure_parsed(r["id"])
                self.draft_and_sign(r["id"])
        return out

    def read_again(self) -> bool:
        """Read the one open question whose next try is due longest (READ_AGAIN_MS), if any. Never one held, over
        budget, suspended or for the owner alone. The card follows in redraft_waiting, with its care for what he is
        writing."""
        due, now = [], self.clock()
        v = self.view() if self.llm is not None else None
        rel = SND.release_state(self.state()) if self.llm is not None else None
        for r in self.db.q("SELECT * FROM asks WHERE state='open' AND owner_only=0") if self.llm is not None else []:
            o = self.read_open(r["id"])
            if o is None or o.get("parse") is not None or self.held_now(r) or waiting(v, r) is not None \
                    or rel.blocked_by(r["person"]):         # only the polite no: never to a model
                continue
            at = (o.get("reading") or {"next_at": 0})["next_at"]
            if at is not None and at <= now:
                due.append((at, r["received_at"], r["id"]))
        if due:
            self.ensure_parsed(min(due)[2])
        return bool(due)

    def _unread(self, r, o: dict) -> str | None:
        """Why a question has no parse, or has none that counts: "blocked" (its person gets only the polite no, so no
        model reads it, and a reading from before counts for nothing), "owner_only" (it was asked so), "unread" (it is
        tried again) or "unreadable"."""
        if self.blocked(r["person"]):
            return "blocked"
        if r["owner_only"]:
            return "owner_only"
        if o.get("parse") is not None:
            return None
        return "unreadable" if self.llm is None or (o.get("reading") or {"next_at": 0})["next_at"] is None else "unread"

    def _parse(self, o: dict, r) -> tuple[dict | None, str | None]:
        """desk-llm, then desk-llm-proxy, which checks the assertion again and signs: (the signed parse, None), or (None,
        "later" | "bad" | "final"): no answer this time, one that fails the check, or a refusal of this very ask."""
        if r["channel"] == "group":
            sig = {"kind": "peer", "asker": r["asker"], "frame": o["frame"], "group": o["group"],
                   "root_pub": o.get("root_pub")}
        else:
            sig = {"kind": "assertion", "asker": r["asker"], "assertion": o["assertion"], "cred_pub": o["cred_pub"]}
        try:
            signed = self.llm(o["ask"], sig)
        except NoReading as e:                                     # the ask still reaches him, without a draft
            return None, "final" if e.final else "later"
        except Exception:                                          # unreachable, or too slow
            return None, "later"
        who = {"asker": r["asker"], "cred_sha256": AS.cred_sha256(o["cred_pub"]) if r["channel"] != "group" else None}
        asked_at = o["frame"]["at"] * 60_000 if r["channel"] == "group" else o["assertion"]["ts"]
        return (signed, None) if self._parse_ok(signed, r["ask_sha256"], o["ask"], who, asked_at) else (None, "bad")

    def _parse_ok(self, signed, ask_hex: str, ask: dict, who: dict, asked_at: int) -> bool:
        """The proxy's signed parse of this very ask: its hash, who asked (asker and credential, as the proxy read them
        from the proof it verified), the ask's own language and zone (§12, option B), and made after it was asked: the
        same person may ask the same words again, and Monday's "tomorrow" is not Thursday's. `asked_at`: the time that
        was signed with the ask, by a clock up to 5 minutes ahead."""
        pub = self.state().components.get("desk-llm-proxy")
        if not pub or not compkey.verify_obj(signed, "desk-llm-proxy", "parse", pub):
            return False
        obj = signed["obj"]
        if obj.get("k") != "parse" or obj.get("ask_sha256") != ask_hex:
            return False
        if obj.get("asker") != who["asker"] or obj.get("cred_sha256") != who["cred_sha256"]:
            return False
        if obj.get("ask_lang") != ask["lang"] or obj.get("ask_tz") != ask["tz"]:
            return False
        if not SND.read_for(obj, asked_at):
            return False
        text_len = len(ask["text"])
        try:
            PS.check(obj.get("parse"), text_len, LANGS)
        except PS.SchemaError:
            return False
        return True

    def blocked(self, person: str) -> bool:
        """The person is on a list that blocks (sender.ReleaseState.blocked_by, as every reader reads the
        signed chain): they get nothing from any circle, only the polite no. Nothing of their questions goes to a
        model (no parse, no draft) and none is urgent: there is nothing to answer but no."""
        return bool(SND.release_state(self.state()).blocked_by(person))

    def _is_urgent(self, r, v: F.View, o: dict) -> bool:
        if self.blocked(r["person"]):
            return False                         # only the polite no goes: nothing to hurry
        if any(v.circles.get(c, {}).get("urgent") for c in v.circles_of(r["person"])):
            return True
        p = (o.get("parse") or {}).get("obj", {}).get("parse") or {}
        today = self.today(r["tz"])
        for a in p.get("asks") or []:
            rg = a.get("range")
            if rg and rg["from"] <= today.isoformat() <= rg["to"]:
                return True
        return False

    def today(self, tz: str | None = None) -> dt.date:
        return dt.datetime.fromtimestamp(self.clock() / 1000, P.zone(tz) or dt.timezone.utc).date()

    def over(self, rng: dict | None, tz: str) -> bool:
        """The last of these days has ended where the asker is (his own calendar's "today" is the manifest's)."""
        return rng is not None and dt.date.fromisoformat(rng["to"]) < self.today(tz)

    # ---------------------------------------------------------------------------------------------- budgets, probes

    def _budget_or_probe(self, r, v: F.View) -> str | None:
        """None or "hold" (§7.6): under a hold, or a burst that raises one (_probe). Held, the ask gets no draft and the
        asker sees nothing."""
        person, now = r["person"], self.clock()
        if self.db.one("SELECT 1 FROM holds WHERE person=?", person):
            return "hold"
        # asks still waiting to be processed (a burst arriving together) count once their own turn comes. No count of
        # asks a day, a month or in the first week stops a question (the owner, 2026-12-21: "no per-day question
        # limits"); only a burst far above the person's own rate (abuse: someone scripting the asker page) holds them
        rows = self.db.q("SELECT received_at FROM asks WHERE person=? AND id != ? AND state NOT IN ('preview', 'new')",
                         person, r["id"])
        times = [x["received_at"] for x in rows]
        if self._probe(person, now, times):
            return "hold"
        return None

    def held_now(self, r) -> str | None:
        """"hold" while the person is under a probe hold, "suspended" while the owner has suspended the asker (the
        ask is parsed and drafted, only its answer waits), else None. There are no ask budgets any more."""
        if self.db.one("SELECT 1 FROM holds WHERE person=?", r["person"]):
            return "hold"
        if self.suspended(r):
            return "suspended"
        return None             # an ask an old build held over its ask budget is read and drafted as any other

    def suspended(self, r) -> bool:
        """The ask's asker is suspended on the askers chain (CIRCLES.md §9.1): new answers wait, nothing else."""
        a = self.view().askers.get(r["asker"])
        return bool(a is not None and a.suspended)

    def _over_release_budget(self, r, parts: list, v: F.View) -> bool:
        """§7.6's release budgets, at drafting: released days per ask and per 30 days, quotes per week, and the same
        range answered at most once per repeat window. The senders re-check the day budgets; the rest is ours."""
        person, now = r["person"], self.clock()
        b = v.budgets_for(person)
        drafted = [p for p in parts if p["status"] == "draft"]
        days = {d.isoformat() for p in drafted if p.get("range") and p["intent"] not in F.QUOTE_INTENTS
                for d in R.dates_of(p["range"])}
        if len(days) > b["days_ask"]:
            return True
        if len(set(self.ledger_days(person, now - 30 * DAY_MS)) | days) > b["days_month"]:
            return True
        quotes = [q for p in drafted for q in p["quotes"]]
        if quotes:
            sent = sum(1 for x in self.db.q("SELECT row_ids FROM released WHERE person_id=? AND sent_at > ?",
                                            person, now - 7 * DAY_MS)
                       for i in json.loads(x["row_ids"] or "[]") if i.startswith("q:"))
            if sent + len(quotes) > b["quotes_week"]:
                return True
        key = self._range_key({"parts": drafted})
        return bool(key and self.db.one(
            "SELECT 1 FROM asks WHERE person=? AND id != ? AND range_key=? AND state='decided' AND decided_at > ?",
            person, r["id"], key, now - b["repeat_days"] * DAY_MS))

    def _counts_from(self, person: str, since: int) -> int:
        """`since`, or the moment the owner last lifted this person's hold if that is later: what raised that hold
        raises no other (release_hold writes it down before anything is drafted again)."""
        lift = self.db.one("SELECT at FROM lifts WHERE person=?", person)
        return max(since, lift["at"]) if lift else since

    def _probe(self, person: str, now: int, times: list) -> bool:
        since = self._counts_from(person, now - 3600_000)
        hour = sum(1 for t in times if t > since) + 1
        week = [t for t in times if now - 7 * DAY_MS < t <= now - 3600_000]
        avg = len(week) / (7 * 24 - 1)
        if hour >= PROBE_RATE_HOUR and hour > PROBE_RATE_FACTOR * max(avg, 1.0):
            self._alert(person, "rate")
            return True
        return False

    def probe_after_parse(self, person: str) -> None:
        """Sweeps across ranges: one person asking about many different stretches of his calendar in a day (someone
        mapping where he is). Questions of any other kind, or about other people, are what circles answer now (the
        owner, 2026-12-21) and raise nothing."""
        now = self.clock()
        rs = self.db.q("SELECT id, range_key FROM asks WHERE person=? AND received_at > ? AND state != 'preview'",
                       person, self._counts_from(person, now - DAY_MS))
        keys = {x["range_key"] for x in rs if x["range_key"]}
        if len(keys) >= PROBE_SWEEP_RANGES:
            self._alert(person, "sweep")

    def _alert(self, person: str, why: str) -> None:
        if self.db.one("SELECT 1 FROM holds WHERE person=?", person):
            return
        self.db.x("INSERT OR IGNORE INTO holds(person, since, reason) VALUES(?,?,?)", person, self.clock(), why)
        self.audit.append("probe.alert", person, None, {"why": why}, now_ms=self.clock())
        self.event("security", f"probe:{person}:{self.clock() // DAY_MS}", through_quiet=True)

    def ledger_days(self, person: str | None, since: int) -> dict:
        """date -> state told, from the released ledger (dates and states only)."""
        q = "SELECT values_json FROM released WHERE sent_at > ?" + (" AND person_id=?" if person else "")
        out = {}
        for x in self.db.q(q, since, *([person] if person else [])):
            for d, s in (json.loads(x["values_json"]).get("days") or {}).items():
                out[d] = s
        return out

    def ledger_trips(self, person: str, since: int) -> set:
        """The distinct trips told, as (from, to, country), from the released ledger."""
        out = set()
        for x in self.db.q("SELECT values_json FROM released WHERE sent_at > ? AND person_id=?", since, person):
            for t in json.loads(x["values_json"]).get("trips") or []:
                out.add((t.get("from"), t.get("to"), t.get("country")))
        return out

    # ---------------------------------------------------------------------------------------------- drafting

    def draft_and_sign(self, ask_id: str, held: str | None = None, preview: dict | None = None) -> dict | None:
        r = self.db.one("SELECT * FROM asks WHERE id=?", ask_id) if preview is None else preview["row"]
        o = self.read_open(ask_id) if preview is None else preview["open"]
        if r is None or o is None:
            return None
        if held is None and preview is None:
            held = self.held_now(r)
        card = self.draft(r, o, held=held, preview=preview is not None)
        signed = compkey.sign_obj(self.priv, "desk-core", "card", card)
        sha = P.dhash(card)
        if preview is None:
            with self.db.tx() as db:
                db.x("DELETE FROM cards WHERE ask=?", ask_id)
                db.x("INSERT INTO cards(id, ask, obj, sig, sha, at) VALUES(?,?,?,?,?,?)", card["id"], ask_id,
                     b"", signed["sig"], sha, self.clock())
                db.x("UPDATE asks SET card_id=?, card_sha=?, range_key=? WHERE id=?", card["id"], sha,
                     self._range_key(card), ask_id)
            # the card holds the question in clear: it lives with the open ask's text, never in circles.db
            CH.write_atomic(self._open_path(ask_id)[:-5] + ".card.cbor", P.dcbor(card), mode=0o600)
            self.audit.append("card.signed", r["person"], ask_id, {"card": sha}, now_ms=self.clock())
            self.probe_after_parse(r["person"])
            if held is None and self.held_now(r) == "hold":      # this very question raised it: its card says so too
                return self.draft_and_sign(ask_id, held="hold")
        return {"card": signed, "card_sha256": sha}

    @staticmethod
    def _range_key(card: dict) -> str | None:
        rs = sorted(f"{p['range']['from']}..{p['range']['to']}" for p in card["parts"] if p.get("range"))
        return ",".join(rs) or None

    @staticmethod
    def with_pending(rel, policy: dict, parse, pending: list, person: str, ask: str):
        """The policy and parse as they will be once a decision's own change leaves are appended (they are appended
        only if it is queued): a parse.substitute for this ask, a policy.widen for this person (once: for this ask)."""
        def copy(x):
            return {**x, "intents": dict(x["intents"]), "contours": set(x["contours"])}
        policy = copy(policy)
        policy["each"] = [copy(one) for one in policy.get("each") or []]
        for leaf in pending or []:
            if policy.get("blocked") and leaf.get("op") == "policy.widen":
                continue            # on a list that blocks: a widening counts for them nowhere (policy_for)
            b = leaf.get("body") or {}
            if leaf.get("op") == "parse.substitute" and b.get("ask") == ask:
                parse = b.get("parse")
            elif leaf.get("op") == "policy.widen" and b.get("person") == person and not b.get("void") \
                    and (not b.get("once") or b.get("from_ask") == ask):
                i, p = b.get("intent"), b.get("precision")
                for one in [policy, *policy["each"]]:     # a widening is the person's: it counts in each circle
                    if i in R.LADDER and p in R.LADDER[i] and R.rank(i, p) > R.rank(i, one["intents"].get(i, "none")):
                        one["intents"][i] = p
                    if b.get("contour") is not None and rel.contour_ok(b["contour"]):
                        one["contours"].add(b["contour"])
        return policy, parse

    def draft(self, r, o: dict, held: str | None = None, preview: bool = False, pending: list | None = None) -> dict:
        """The card (PROTOCOL.md §10). Only the release store is read, and only what each part's intent allows. The
        parts and the body come from sender.resolve_parts and render.render, the same code every sender re-runs."""
        st, v = self.state(), self.view()
        rel = SND.release_state(st)
        now = self.clock()
        person, asker = r["person"], r["asker"]
        policy = rel.policy_for(person)
        store = ReleaseStore(self.dir, st.components, now)
        group = channel_of(r) == "group"
        if group:                  # a peer has no asker device; its owner's safety-number check stands in for one
            dev = "confirmed"
            held = held or (None if self.peer_verified(o.get("peer", "")) else "unverified")
        else:
            dev = "confirmed" if v.device_state(asker, r["cred_sha"]) == "confirmed" else "pending"
        signed_parse = o.get("parse")
        parse = (signed_parse or {}).get("obj", {}).get("parse") if signed_parse else None
        sub = v.substitutes.get(r["id"])
        if sub is not None:
            parse = sub
        if pending:
            policy, parse = self.with_pending(rel, policy, parse, pending, person, r["id"])
            sub = sub if sub is not None else next((1 for x in pending if x.get("op") == "parse.substitute"), None)
        blocked = bool(policy.get("blocked"))
        if blocked:
            parse = None             # on a list that blocks: no part to answer, only the polite no
        manifest = store.day_manifest(person)
        stale = manifest is None or not store.heads_ok()
        first_day = manifest["obj"]["from"] if manifest else self.today(r["tz"]).isoformat()
        prior = self.ledger_days(person, now - self.audit_days * DAY_MS)
        first = self.db.one("SELECT 1 FROM released WHERE person_id=?", person) is None
        # §8.4: ready once the owner has sent this person one standard answer, the proof an automatic one carries
        proof = group or first or self.has_approval(person)
        risk, parts, rows_used, quotes_by_n = [], [], {}, {}
        circles = v.circles_of(person)
        hisdays, his = None, None
        # no calendar answers for now (one circle of ticked facts): nothing asks the day signer about his days
        if CALENDAR and not group and not preview and \
                any(SND.day_bound(a.get("intent")) for a in (parse or {}).get("asks") or []):
            # which of HIS days each part is about: only the day signer knows his zone (PROTOCOL.md §9). A reading
            # the owner substituted has none in this version: its parts that tell days get no draft
            hisdays = None if sub is not None else self.his_statement(store, r, o, signed_parse)
            his = "no_statement" if sub is not None else "stale" if hisdays is None else \
                {e["n"]: e for e in hisdays["obj"]["parts"]}
        for n, a in enumerate((parse or {}).get("asks") or []):
            parts.append(self._part(n, a, parse, v, rel, policy, person, held, dev, store, manifest, first_day,
                                    prior, o, rows_used, quotes_by_n, stale, r["tz"], his))
        if not preview and self._over_release_budget(r, parts, v):
            for p in parts:
                if p["status"] == "draft":
                    p.update(status="no_draft", reason="over_budget", rows=[], quotes=[])
            rows_used.clear()
            quotes_by_n.clear()
        flag = None
        rng = self.told_range(parts)
        if rng:
            flag = store.flag(person, rng)
            if flag is None:
                store.request_flag(person, rng)        # refresh_flags redrafts the card when the day signer answers
        if r["owner_only"] and sub is None:
            risk.append({"code": "no_ai", "dates": [], "blocking": False})
        if flag and flag["obj"].get("flag"):
            risk.append({"code": "blocking_run", "dates": [flag["obj"]["from"], flag["obj"]["to"]], "blocking": True})
        if first:
            risk.append({"code": "first_ask", "dates": [], "blocking": False})
        if dev != "confirmed":
            risk.append({"code": "unconfirmed_device", "dates": [], "blocking": False})
        if any(p["reason"] == "today" for p in parts):
            risk.append({"code": "today", "dates": [first_day], "blocking": False})
        if any(p["intent"] in F.QUOTE_INTENTS and p["status"] == "draft" for p in parts):
            risk.append({"code": "quote", "dates": [], "blocking": False})
        vals = self._values(rows_used)
        travel = sorted(d for d, s in vals["days"].items() if s == "travel")
        if travel:
            risk.append({"code": "union", "dates": [travel[0], travel[-1]], "blocking": False})
        tr = ((signed_parse or {}).get("obj") or {}).get("translations") or []
        if len(tr) == 2 and tr[0].get("text") != tr[1].get("text"):
            risk.append({"code": "translations_differ", "dates": [], "blocking": False})
        cap = v.budgets_for(person).get("global_days_month")
        if cap:
            told_all = self.ledger_days(None, now - 30 * DAY_MS)
            if len(set(told_all) | set(vals["days"])) > cap:
                risk.append({"code": "cross_reader", "dates": [], "blocking": False})
        body = None
        if parts and all(p["status"] == "draft" for p in parts):
            body = self.render_body(parse, None, policy, quotes_by_n, first_day, rows_used, rel, r,
                                    his if isinstance(his, dict) else None)
        reason = self._ready_reason(parts, body, flag, first, dev, v, circles, stale, rng is not None, held, proof,
                                    self._unread(r, o), his == "stale", blocked)
        # someone on a list that blocks gets nothing, widenings included (sender.blocked_by): no part, none to offer
        widen = self._widen(parts, v, person)
        export_seq = store.day_head["obj"].get("export_seq", 0) if store.day_head else 0
        return {"v": 1, "k": "card", "id": new_id("cd_"), "ask": "preview" if preview else r["id"],
                "channel": "group" if group else "link", "asker": asker, "person": person,
                # every circle the person is in (`circle`: the one, for apps that show one; null in none or several)
                "circle": circles[0] if len(circles) == 1 else None, "circles": circles,
                "question": {"frame": o["frame"], "group": o["group"], "root_pub": o.get("root_pub")} if group else
                {"ask": o["ask"], "ask_sha256": P.ask_sha256(o["ask"]), "assertion": o.get("assertion") or None},
                # what a peer may be sent for now: the owner's own words (fed-signer co-signs kind "owner" only)
                **({"bodies": ["owner"]} if group else {}),
                "parse": signed_parse, "parts": parts, "body": body, "flag": flag, "hisdays": hisdays,
                "hisdays_sha256": P.dhash(hisdays["obj"]) if hisdays else None, "device": dev, "first": first,
                "widen": widen, "risk": risk, "ready": reason == "ready", "ready_reason": reason,
                "state": "open", "received_at": r["received_at"], "expires_at": r["expires_at"],
                # the written draft, a suggestion (suggest): its words are the owner's only once he signs them
                "suggestion": self.suggestion_view(r, o, held, preview),
                "heads": dict(st.heads), "export_seq": export_seq}

    @staticmethod
    def told_range(parts: list) -> dict | None:
        """The range a card's flag must cover: the days its drafted parts tell, as the senders count them."""
        told = R.told_days([p for p in parts if p["status"] == "draft"])
        return {"from": told[0], "to": told[-1]} if told else None

    def fresh_flag(self, card: dict, store=None):
        """The day signer's flag statement for the card's told days as the store holds it now, or None."""
        rng = self.told_range(card["parts"])
        if rng is None:
            return None
        store = store or ReleaseStore(self.dir, self.state().components, self.clock())
        return store.flag(card["person"], rng)

    def refresh_flags(self) -> int:
        """Open cards still waiting for the flag statement desk-core asked for are redrafted as soon as the day signer
        writes it, so the owner approves a complete card."""
        store, n = None, 0
        for x in self.db.q("SELECT id FROM asks WHERE state='open'"):
            lc = self.load_card(x["id"])
            if lc is None or lc[0].get("flag") is not None or self.told_range(lc[0]["parts"]) is None:
                continue
            store = store or ReleaseStore(self.dir, self.state().components, self.clock())
            if self.fresh_flag(lc[0], store) is not None:
                self.draft_and_sign(x["id"])
                n += 1
        return n

    def drop_his_requests(self) -> int:
        """The his-days requests of questions no longer open and with no answer still to leave go, so the day signer
        stops stating them. One for an answer waiting at its slot stays: the senders take only a fresh statement."""
        keep = {x["id"] for x in self.db.q("SELECT id FROM asks WHERE state='open'")} | \
            {x["ask"] for x in self.db.q("SELECT ask FROM decisions WHERE state IN ('queued', 'suspended', 'undoing')")}
        return ReleaseStore(self.dir, self.state().components, self.clock()).drop_hisdays(keep)

    def redraft_waiting(self, at_most: int = WAITING_PER_TICK) -> int:
        """Open cards that the day signer's newest run can make better are drafted again: those with no draft because
        something of his was not there yet (no rows, no sorted calendar, no home zone, no name), and those whose flag
        statement ends within RENEW_MS or has ended, once a later one is there. And those whose question has been read
        since, or is tried no more. In the order they came, each once per signer's run or name, at most `at_most` a pass. A waiting card that comes out the same keeps its id. One he
        is writing on (an old build posted his own words within WRITING_MS) is left alone, and nothing is pushed: the ask
        was. A decision signed over the card before is answered `changed`, and the ask stays open (core_decide)."""
        store, n = None, 0
        named = bool((SND.release_state(self.state()).owner or {}).get("name"))
        rows = self.db.q("SELECT * FROM asks WHERE state='open' ORDER BY received_at, id")
        self._waiting_tried = {k: v for k, v in self._waiting_tried.items() if k in {r["id"] for r in rows}}
        for r in rows:
            if n >= at_most:
                break
            lc = self.load_card(r["id"])
            read = lc is not None and self._read_since(r, lc[0])
            renew = read or lc is not None and self._outlived(r, lc[0])
            if lc is None or not (renew or self._ends(lc[0]) or self._waits(lc[0])):
                continue
            if not renew:
                store = store or ReleaseStore(self.dir, self.state().components, self.clock())
                had = (named, *((h or {}).get("obj", {}).get("export_seq") for h in (store.day_head, store.export_head)))
                renew = self._ends(lc[0]) and self._later_flag(store, lc[0])
                if self._waiting_tried.get(r["id"]) == had or \
                        not (renew or self._waits(lc[0]) and self._there(store, lc[0])):
                    continue
                self._waiting_tried[r["id"]] = had
            n += 1
            with self.person_lock(r["person"]):                   # never between a decision's checks and its writes
                o = self.read_open(r["id"])
                if o is None or self._writing(r["id"]) or \
                        not self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", r["id"]):
                    continue
                if not renew:
                    new = self.draft(r, o, held=self.held_now(r))
                    if all(new[k] == lc[0][k] for k in ("body", "parts", "ready_reason")):
                        continue
                self.draft_and_sign(r["id"])
                if read:                                             # only now is it known to be about today
                    self._tell_urgent(r, self.view(), o)
        return n

    # ---------------------------------------------------------------------------------------------- the drafter

    def suggestion_view(self, r, o: dict, held: str | None, preview: bool) -> dict | None:
        """The card's `suggestion` (PROTOCOL.md §10): {state: "drafting" | "ready" | "failed", why, signed}, or None
        where no draft is written: no drafter, an owner's preview, an ask held or over budget (it never reaches a
        model, §7.6). An ask for the owner alone has none, and says so (`no_ai`). A ready draft whose facts the
        person may no longer be told (_facts_still) is not shown (`changed`): Send is one tap. Nor is one whose
        facts cannot be read now: a card is signed all the same."""
        if preview or self.drafter is None or held in ("hold", "over_budget"):
            return None
        if self.blocked(r["person"]):
            return {"state": "failed", "why": "blocked", "signed": None}      # only the polite no: nothing written
        if r["owner_only"]:
            return {"state": "failed", "why": "no_ai", "signed": None}
        sug = o.get("suggestion") or {}
        if sug.get("state") is None:
            return {"state": "drafting", "why": None, "signed": None}
        if sug["state"] == "ready":
            try:
                still = self._facts_still(r, o, sug)
            except Exception:                   # the release store unreadable now: no draft shown, the card signed
                still = False
            if not still:
                return {"state": "failed", "why": "changed", "signed": None}
        out = {"state": sug["state"], "why": sug.get("why"), "signed": sug.get("signed")}
        if sug["state"] == "ready" and sug.get("quotes"):
            out["quotes"] = sug["quotes"]           # the facts of his own it tells, for him to see under it
        return out

    def _facts_still(self, r, o: dict, sug: dict, ctx: dict | None = None) -> bool:
        """Every fact a ready draft was written from may still be told as it was, whatever the draft says it used
        (its text may tell more than it cites): each trip and quote it was given is among the rows read for it now,
        passing the senders' check and saying the same, and so is each day row it was given that is still in the
        window; a day that left the window at his midnight is past, not withdrawn. While the signers' word is not
        there (his midnight) it cannot be told, and the person's policy unchanged is taken for it."""
        ctx = ctx if ctx is not None else self.context_rows(r, o, self._parse_of_open(r, o))
        if not ctx["current"]:
            return sug.get("policy") == ctx["policy"]
        first = ctx["window"][0] if ctx["window"] else None
        for i, h in (sug.get("given") or {}).items():
            if i.startswith("d:") and (first is None or i.rsplit(":", 1)[1] < first):
                continue                        # a day of his past
            if ctx["checked"].get(i) != h:
                return False
        return True

    def _settled(self, r, o: dict) -> bool:
        """Its reading is done: parsed, or tried no more. A reading still to come may name the days, so the draft
        waits for it rather than spend one of its three."""
        return o.get("parse") is not None or self.llm is None or (o.get("reading") or {"next_at": 0})["next_at"] is None

    def _drafts(self, r, v: F.View | None = None) -> bool:
        """An open ask the drafter writes for: not the owner's alone, not held or over budget, and not waiting on him
        (a phone to confirm, a person to place)."""
        return self.drafter is not None and not r["owner_only"] and self.held_now(r) not in ("hold", "over_budget") \
            and waiting(v if v is not None else self.view(), r) is None and not self.blocked(r["person"])

    def context_rows(self, r, o: dict, parse: dict | None = None) -> dict:
        """What the writer may read for this ask (the drafter design §2): {rows, manifest, hisdays}, signed objects
        from the release store only, for the asking person only, never free text. desk-llm-proxy checks each again
        against the policy and drops what fails, so this can narrow and never widen.

        - day rows for the days the question names (the parse's ranges, and his days for them in the his-days
          statement), from his today for at most CONTEXT_DAYS; none named: his today and the next six. The day signer
          signs rows for a person only where the policy allows a day intent, at its precision;
        - trip rows overlapping those days (signed only where the person may be told the trip);
        - the owner's own parts: own_part_rows."""
        st = self.state()
        store = ReleaseStore(self.dir, st.components, self.clock())
        person = r["person"]
        rel = SND.release_state(st)
        # the proxy's own reading, where an automatic circle may answer the ask: the draft is then written from that
        # circle's own policy, as the senders check it, and the proxy picks the same (sender.draft_policy)
        reading = self._auto_reading(r, o)
        policy = SND.draft_policy(rel, person, ((reading or {}).get("obj") or {}).get("parse"))
        unticked = DS.not_ticked(policy)
        manifest = store.day_manifest(person)
        first = dt.date.fromisoformat(manifest["obj"]["from"]) if manifest else self.today(r["tz"])
        last = first + dt.timedelta(days=CONTEXT_DAYS - 1)
        his = None if channel_of(r) == "group" else store.hisdays(person, r["id"])
        named, days = False, set()
        spans = [a.get("range") for a in (parse or {}).get("asks") or []]
        spans += [{"from": e["dates"][0], "to": e["dates"][-1]} for e in ((his or {}).get("obj") or {}).get("parts") or []
                  if e.get("dates")]
        for rg in spans:
            if not isinstance(rg, dict):
                continue
            named = True
            try:
                a, b = max(dt.date.fromisoformat(rg["from"]), first), min(dt.date.fromisoformat(rg["to"]), last)
            except (KeyError, TypeError, ValueError):
                continue
            days |= {a + dt.timedelta(days=i) for i in range((b - a).days + 1)}
        if not named:
            days = {first + dt.timedelta(days=i) for i in range(CONTEXT_FIRST_DAYS)}
        days = sorted(days)[:CONTEXT_DAYS]
        late = False
        if not CALENDAR:
            # circles of ticked facts (policy.set3): only the facts the person's circles tick that desk-export picked
            # for this person's questions by their words (wants.py), as it signed them; no day row, no trip, no
            # his-days statement, no quote. Current once desk-export has looked at this question's want: before that
            # no draft, and never "no answer in what you share". Nothing ticked: nothing to wait for.
            manifest, his, days = None, None, []
            rows = self._nearest(store.parts(person), o)
            want = WN.read(self.dir, r["id"]) if policy.get("parts") else None
            asked = (((store.manifest(person) or {}).get("obj") or {}).get("asked") or {}) if want else {}
            current = store.export_head is not None and (not policy.get("parts")
                                                         or (want is not None and asked.get(r["id"]) == want["at"]))
            # late: no run for WANT_WAIT_MS, or a want that could not be written (its folder not writable)
            late = not current and bool(policy.get("parts")) and \
                (want is None or self.clock() - want["at"] >= WANT_WAIT_MS)
        else:
            rows = [x for x in (store.day(person, d.isoformat()) for d in days) if x is not None]
            if days:
                rows += store.trips(person, {"from": days[0].isoformat(), "to": days[-1].isoformat()})[:4]
            if not self.auto_without_parts(r, parse):
                rows += self.own_part_rows(store, person, parse, o)
            # the signers' word for this person is there now: at his midnight every day row and the manifest end
            # together and are signed again minutes later, and a draft written in between would be written from
            # nothing
            days_out = "calendar" not in unticked or "travel" not in unticked
            current = not (days_out and (manifest is None or not store.heads_ok())) and \
                not ("own_parts" not in unticked and store.export_head is None)
        # the rows the person may be told now, by the senders' own check under the policy as it is now (the proxy's)
        heads, checked = (store.day_head or {}).get("obj"), {}
        told = {"trips": [], "from": manifest["obj"]["from"]} if manifest else {"trips": []}   # a found trip's lead
        for x in rows:
            try:
                obj = SND.check_draft_row(x, person, policy, rel, heads, (store.export_head or {}).get("obj"),
                                          self.clock(), manifest=told)
                checked[obj["id"]] = DS.said_sha256(obj)
            except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError):
                continue
        return {"rows": rows, "manifest": manifest, "hisdays": his, "parse": reading, "current": current,
                "unticked": unticked, "checked": checked, "late": late,
                "window": [days[0].isoformat(), days[-1].isoformat()] if days else None,
                "policy": P.dhash(json.loads(json.dumps(policy, sort_keys=True, default=sorted)))}

    def _auto_reading(self, r, o: dict) -> dict | None:
        """The proxy-signed parse an automatic answer is read from (sender.check_auto takes no other), handed to the
        drafter with the rows: a link ask's, never one he substituted a reading for (that one never goes by itself);
        else None, and the draft is written from the union of the person's circles."""
        if channel_of(r) != "link" or self.view().substitutes.get(r["id"]) is not None:
            return None
        return o.get("parse")

    def auto_without_parts(self, r, parse: dict | None) -> bool:
        """An ask one of its person's circles answers by itself (sender.auto_circle: every intent asked switched on
        there): its draft may go without him, so it is written without his own words and parts unless that circle
        lets quotes go by themselves (`quotes_auto`, which policy.set2 never sets). The senders refuse such rows in it
        (sender.auto_draft)."""
        if channel_of(r) != "link":
            return False
        v = self.view()
        intents = [a.get("intent") for a in (parse or {}).get("asks") or []]
        circle = SND.auto_circle(SND.release_state(self.state()), r["person"], intents)   # the one it goes through
        if not circle:
            return False
        return not ((v.circles.get(circle) or {}).get("policy") or {}).get("quotes_auto")

    def own_part_rows(self, store, person: str, parse: dict | None, o: dict) -> list:
        """The owner's own parts the writer may read: the statements he wrote and the facts he marked "may be quoted",
        as desk-export signed them for this person (in the contours the circle allows, never never_out, never naming
        others), and, for a circle signed with policy.set2, his part rows: the facts sorted into a part that circle
        has on, up to the tier its level allows and on no category of the never list (sender.check_part_row, which
        the proxy runs again). The CONTEXT_QUOTES of each nearest the question; nothing else reads his memory."""
        return self._nearest(store.quotes(person), o) + self._nearest(store.parts(person), o)

    @staticmethod
    def _nearest(quotes: list, o: dict) -> list:
        if len(quotes) <= CONTEXT_QUOTES:
            return quotes
        text = o["ask"]["text"] if isinstance(o.get("ask"), dict) else ""
        tr = ((o.get("parse") or {}).get("obj") or {}).get("translations") or []
        qt = {t.casefold() for t in _TOKEN.findall(" ".join([text] + [t.get("text", "") for t in tr
                                                                     if isinstance(t, dict)]))}
        scored = [(-sum(1 for t in _TOKEN.findall(q["obj"].get("text", "")) if t.casefold() in qt), q["obj"]["id"], q)
                  for q in quotes]
        return [q for _, _, q in sorted(scored, key=lambda x: (x[0], x[1]))[:CONTEXT_QUOTES]]

    @staticmethod
    def _facts_of(ctx: dict) -> dict:
        """What a draft's facts say, row by row, kept with it to tell new facts from his days moving on."""
        def span(x):
            return [x.get("date") or x.get("from"), x.get("date") or x.get("to")] if x["k"] in ("day", "trip") else None
        return {"rows": {x["obj"]["id"]: DS.said_sha256(x["obj"]) for x in ctx["rows"]},
                "spans": {x["obj"]["id"]: span(x["obj"]) for x in ctx["rows"]}, "window": ctx["window"],
                "rest": P.dhash({"his": DS.said_sha256(ctx["hisdays"]["obj"]) if ctx["hisdays"] else None,
                                 "unticked": ctx["unticked"]})}

    @staticmethod
    def _context_key(ctx: dict) -> str:
        """The draft's context_sha256 as the proxy will sign it: the rows, the his-days statement, and the parts not
        shared under the policy the draft is written from (context_rows: sender.draft_policy)."""
        return DS.context_sha256([x["obj"] for x in ctx["rows"]], (ctx["hisdays"] or {}).get("obj"), ctx["unticked"])

    def _parse_of_open(self, r, o: dict) -> dict | None:
        sub = self.view().substitutes.get(r["id"])
        return sub if sub is not None else ((o.get("parse") or {}).get("obj") or {}).get("parse")

    def want(self, r, o: dict) -> dict | None:
        """This open ask's want (wants.py) where its person has some part ticked: the words of the question and of its
        translations, for desk-export to pick that person's facts by. None where nothing is ticked."""
        if not (SND.release_state(self.state()).policy_for(r["person"]).get("parts")):
            return None
        tr = ((o.get("parse") or {}).get("obj") or {}).get("translations") or []
        text = o["ask"]["text"] if isinstance(o.get("ask"), dict) else ""
        words = WN.words_of([text] + [t.get("text", "") for t in tr if isinstance(t, dict)])
        try:
            return WN.write(self.dir, r["id"], r["person"], words, self.clock())
        except (OSError, ValueError):
            return None

    def suggest(self, ask_id: str) -> bool:
        """Draft one written answer for an open ask, through desk-llm and desk-llm-proxy, from context_rows. Run by
        the reader beside the worker (suggest_again), never inside a card's drafting, so a slow model delays no card.
        The signed draft is kept with the ask's clear text in desk-open/ (`suggestion`), never in circles.db, and the
        card is signed again to carry it, unless the owner is writing on it. No answer (the subscription paused, the
        model away): tried again after READ_AGAIN_MS, then hourly, while the ask is open. The person's rows not there now
        (context_rows `current`): no draft and no try spent, looked at again after FACTS_WAIT_MS. True when it drafted."""
        r = self.db.one("SELECT * FROM asks WHERE id=?", ask_id)
        o = self.read_open(ask_id)
        if r is None or o is None or r["state"] != "open" or not self._drafts(r):
            return False
        if not CALENDAR:
            self.want(r, o)
        ctx = self.context_rows(r, o, self._parse_of_open(r, o))
        if not ctx["current"]:                                     # wait for the signers; no try is spent
            waiting = WN.read(self.dir, ask_id) is not None        # for desk-export to pick its facts
            with self.person_lock(r["person"]):
                o = self.read_open(ask_id)
                if o is None:
                    return False
                sug = {**(o.get("suggestion") or {"n": 0, "tries": 0}),
                       "next_at": self.clock() + (WANT_LOOK_MS if waiting else FACTS_WAIT_MS)}
                late = ctx["late"] and sug.get("state") is None
                if late:                                           # the card says so; it still looks
                    sug.update(state="failed", why="facts_late", signed=None)
                o["suggestion"] = sug
                self._write_open(ask_id, o)
                if late and not self._writing(ask_id) and \
                        self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", ask_id):
                    self.draft_and_sign(ask_id)
            return False
        key, facts = self._context_key(ctx), self._facts_of(ctx)
        # any question, of any kind: only the facts his circles tick answer it (no template, no calendar). None of
        # them may be told to this person: no draft, and nothing goes to the model
        free = True if not CALENDAR else self.free_form(r, o)
        if free and not (self._covering(ctx, o, r) if CALENDAR else any(
                x["obj"].get("k") == "part" and x["obj"].get("id") in ctx["checked"] for x in ctx["rows"])):
            # a question only the parts his circles share could answer, and none of their facts touches it: the card
            # comes with no draft, and nothing goes to the model (the owner, 2026-12-21: "don't invent")
            with self.person_lock(r["person"]):
                o = self.read_open(ask_id)
                if o is None:
                    return False
                sug = dict(o.get("suggestion") or {"n": 0, "tries": 0})
                keep = sug.get("state") == "ready" and self._facts_still(r, o, sug, ctx)
                sug.update(key=key, facts=facts, next_at=None)
                if not keep:
                    sug.update(state="failed", why="no_facts", signed=None)
                o["suggestion"] = sug
                self._write_open(ask_id, o)
                if not self._writing(ask_id) and self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", ask_id):
                    self.draft_and_sign(ask_id)
            return False
        if channel_of(r) == "group":
            sig = {"kind": "peer", "asker": r["asker"], "frame": o["frame"], "group": o["group"],
                   "root_pub": o.get("root_pub")}
        else:
            sig = {"kind": "assertion", "asker": r["asker"], "assertion": o["assertion"], "cred_pub": o["cred_pub"]}
        got, why = None, None
        try:                                                       # up to a minute or so, so under no lock
            got = self.drafter(o["ask"], sig, ctx["rows"], ctx["manifest"], ctx["hisdays"], ctx["parse"])
        except NoReading as e:
            why = "final" if e.final else "later"
        except Exception:                                          # unreachable, or too slow
            why = "later"
        st = self.state()
        obj = None
        if got is not None:
            obj = DS.verify(got, st.components.get("desk-llm-proxy"), r["ask_sha256"], r["asker"],
                            (SND.release_state(st).owner or {}).get("lang") or "en")
            why = None if obj is not None else "final"
        with self.person_lock(r["person"]):
            o = self.read_open(ask_id)
            if o is None:
                return False
            had = o.get("suggestion") or {"n": 0, "tries": 0}
            sug = dict(had)
            # a ready draft is kept only while every fact it was written from may still be told (_facts_still)
            ready = had.get("state") == "ready" and self._facts_still(r, o, had, ctx)
            if obj is not None:
                sug.update(key=key, facts=facts, n=had.get("n", 0) + 1, tries=0, next_at=None)
                # a ready draft stays for one that failed, while every fact it was written from may still be told;
                # else the new draft (or none) replaces it, kept with the facts it was given as they passed the check
                # a free-form question the facts do not answer gets no draft, not a "holding" reply
                none = free and obj["kind"] == "holding"
                if none and not ready:
                    sug.update(state="failed", why="no_facts", signed=None)
                elif not (ready and not obj["kind"]):
                    sug.update(state="ready" if obj["kind"] else "failed", why=obj["why"], signed=got,
                               policy=ctx["policy"], given=dict(ctx["checked"]), ready_at=self.clock(),
                               quotes=self._quotes(ctx, obj))
            elif why == "later":
                tries = had.get("tries", 0) + 1
                sug.update(tries=tries, next_at=self.clock() + READ_AGAIN_MS[min(tries - 1, len(READ_AGAIN_MS) - 1)])
                if not ready:
                    sug.update(state="failed", why="paused", signed=None)
            else:                                                  # refused, used up, or not a draft: not again
                sug.update(key=key, facts=facts, next_at=None)  # for these facts
                if not ready:
                    sug.update(state="failed", why="changed" if had.get("state") == "ready" else "model", signed=None)
            o["suggestion"] = sug
            self._write_open(ask_id, o)
            if not self._writing(ask_id) and self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", ask_id):
                self.draft_and_sign(ask_id)
        return obj is not None

    def free_form(self, r, o: dict) -> bool:
        """A question no template answers from his calendar: no part of its reading asks about the owner's days or
        whereabouts (one about someone else, a request, a question of any other kind), or one with no reading. Only
        the facts of the parts his circles share can answer it (own_part_rows)."""
        parse = self._parse_of_open(r, o) or {}
        return not (parse.get("about") == "owner" and any(a.get("intent") in R.DAY_INTENTS + ("whereabouts",)
                                                          for a in parse.get("asks") or []))

    def _covering(self, ctx: dict, o: dict, r) -> bool:
        """Some fact of his own the person may be told (a part row or a quote, as checked for them now) shares a word
        with what the question is about: the topic spans its reading names (the reader marks what it is about, in
        any language; the words it is asked with are not among them). A reading that names none: the writer reads
        all the shared facts, and a "holding" reply from it is no draft either."""
        shared = [x["obj"].get("text") or "" for x in ctx["rows"]
                  if x["obj"].get("k") in ("part", "quote") and x["obj"].get("id") in ctx["checked"]]
        text = o["ask"]["text"] if isinstance(o.get("ask"), dict) else ""
        parse = self._parse_of_open(r, o) or {}
        spans = [sp for a in parse.get("asks") or [] for sp in a.get("topic") or []]
        if not shared or not spans:
            return bool(shared)
        # words of four letters or more: a span's articles and prepositions say nothing of what it is about
        words = {t.casefold() for t in _TOKEN.findall(" ".join(text[a:b] for a, b in spans)) if len(t) >= 4}
        return any(words & {t.casefold() for t in _TOKEN.findall(x)} for x in shared)

    @staticmethod
    def _quotes(ctx: dict, obj: dict) -> list:
        """The facts of his own a draft tells (its `used`), as the owner sees them under it: [{id, text}]."""
        by = {x["obj"]["id"]: x["obj"] for x in ctx["rows"] if x["obj"].get("k") in ("part", "quote")}
        return [{"id": i, "text": by[i]["text"]} for i in obj.get("used") or [] if i in by]

    def suggest_again(self) -> bool:
        """Draft the one open ask that is due, if any: one with no draft yet once its reading is done, one whose try
        is due again, or, looked for once a SUGGEST_LOOK_MS, one whose facts changed (the owner shared a part, the
        day signer signed new rows) while it has had fewer than DRAFTS_PER_ASK. A card whose draft came while the
        owner was writing on it, or whose ask was held since it was signed, is signed again once he is not writing.
        True when it asked the drafter."""
        if self.drafter is None:
            return False
        now, due = self.clock(), []
        look = now - self._suggest_looked >= SUGGEST_LOOK_MS
        if look:
            self._suggest_looked = now
            for ask in WN.asks(self.dir):                   # a want whose ask closed (drop_open removes it at once)
                if not self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", ask):
                    WN.drop(self.dir, ask)
        v = self.view()
        for r in self.db.q("SELECT * FROM asks WHERE state='open' AND owner_only=0 ORDER BY received_at, id"):
            o = self.read_open(r["id"])
            if o is None:
                continue
            drafts = self._drafts(r, v)            # held since its card was signed: it is signed again, saying no draft
            if drafts and not self._settled(r, o):
                continue
            sug = o.get("suggestion")
            if drafts and sug is None:
                due.append((0, r["received_at"], r["id"]))
            elif drafts and sug.get("next_at") is not None:
                if sug["next_at"] <= now:
                    due.append((sug["next_at"], r["received_at"], r["id"]))
            elif drafts and look and sug.get("n", 0) < DRAFTS_PER_ASK and self._new_facts(r, o, sug):
                due.append((now, r["received_at"], r["id"]))
            elif look or (sug or {}).get("state") != "ready":     # a ready one's facts: looked at once a minute
                lc = self.load_card(r["id"])
                if lc is not None and lc[0].get("suggestion") != self.suggestion_view(r, o, self.held_now(r), False) \
                        and not self._writing(r["id"]):
                    with self.person_lock(r["person"]):
                        if self.db.one("SELECT 1 FROM asks WHERE id=? AND state='open'", r["id"]):
                            self.draft_and_sign(r["id"])
        if due:
            self.suggest(min(due)[2])
        return bool(due)

    def _new_facts(self, r, o: dict, sug: dict) -> bool:
        """The facts for this ask say something new since its last draft (facts_changed), and the signers' word for
        the person is there now."""
        ctx = self.context_rows(r, o, self._parse_of_open(r, o))
        return ctx["current"] and facts_changed(sug.get("facts"), self._facts_of(ctx))

    def _read_since(self, r, card: dict) -> bool:
        """The card says that its question was not read (or not yet), and that is no longer so."""
        if card["ready_reason"] not in ("unread", "unreadable", "owner_only", "blocked") or r["owner_only"] \
                or card["parts"]:
            return False
        o = self.read_open(r["id"])
        return o is not None and self._unread(r, o) != card["ready_reason"]

    def _writing(self, ask_id: str) -> bool:
        return self.db.one("SELECT 1 FROM checks WHERE ask=? AND at>?", ask_id, self.clock() - WRITING_MS) is not None

    def _ends(self, card: dict) -> bool:
        """Its flag or his-days statement has ended or is about to: the card he sees would soon say what nothing
        vouches for."""
        return card.get("flag") is not None and card["flag"]["obj"]["not_after"] <= self.clock() + RENEW_MS or \
            card.get("hisdays") is not None and card["hisdays"]["obj"]["not_after"] <= self.clock() + RENEW_MS

    def _outlived(self, r, card: dict) -> bool:
        """It drafts an answer about days that have ended for the asker since. A part drafted from the his-days
        statement tells his dates: it has ended once the days asked about have (_part)."""
        his = {e["n"] for e in ((card.get("hisdays") or {}).get("obj") or {}).get("parts") or []}
        asks = (((card.get("parse") or {}).get("obj") or {}).get("parse") or {}).get("asks") or []
        return any(p["status"] == "draft" and self.over(
            (asks[p["n"]].get("range") if p["n"] < len(asks) else None) if p["n"] in his else p["range"], r["tz"])
            for p in card["parts"])

    def _later_flag(self, store, card: dict) -> bool:
        """Statements for the same days and question that hold longer are there, with the rows they are about."""
        if card.get("hisdays") is not None:
            h = store.hisdays(card["person"], card["ask"])
            if h is None or h["obj"]["not_after"] <= card["hisdays"]["obj"]["not_after"]:
                return False
            if card.get("flag") is None:
                return store.heads_ok() and store.day_manifest(card["person"]) is not None
        f = self.fresh_flag(card, store)
        return f is not None and f["obj"]["not_after"] > card["flag"]["obj"]["not_after"] and store.heads_ok() \
            and store.day_manifest(card["person"]) is not None

    @staticmethod
    def _waits(card: dict) -> bool:
        """No draft, and for want of rows, a calendar, his name or his days ("checking"): nothing he decides on the
        card itself. Rows of another precision than the circle may hear now (policy_precision) wait for the signer's
        next run too."""
        if card["body"] is not None or not card["parts"] or card["ready_reason"] not in ("stale", "no_draft",
                                                                                         "checking"):
            return False
        return all(p["status"] == "draft" or p["reason"] in (
            "stale", "no_calendar", "beyond_calendar", "policy_precision") for p in card["parts"])

    @staticmethod
    def _there(store, card: dict) -> bool:
        """The rows the card's parts wanted are there and fresh, and the his-days statement it waited for."""
        wants = [p for p in card["parts"] if p["status"] != "draft"]
        if any(p["reason"] == "stale" and SND.day_bound(p["intent"]) for p in wants) and card.get("hisdays") is None \
                and store.hisdays(card["person"], card["ask"]) is None:
            return False
        return not wants or (store.day_manifest(card["person"]) is not None and store.heads_ok() and all(
            p["range"] is None or store.days(card["person"], p["range"]) is not None for p in wants))

    def render_body(self, parse, adjust, policy, quotes_by_n, first_day, rows_used, rel, r, his=None) -> dict | None:
        """The body and preview the sender will render byte for byte, or None (no draft). `his`: the his-days
        statement's entries, {n: entry}, when the question tells days."""
        owner = rel.owner or {}
        if not owner.get("name") or not owner.get("lang"):
            return None
        try:
            parts = SND.resolve_parts(parse, adjust, policy, quotes_by_n, first_day, his)
            rows = {k: s["obj"] for k, s in rows_used.items()}
            lang = R.body_lang(parse["lang"], owner["lang"])
            text, preview = R.render(parts, rows, lang, rel.wording, owner["name"], r["tz"], owner["lang"],
                                     r["person"])
            if self.canonical is not None:
                langs = (owner["lang"], r["lang"], lang)
                if self.canonical.canonical(text, langs) != text:
                    return None
        except Exception:                                          # RenderError, Refusal, canonical refusals
            return None
        return {"kind": "template", "text": text, "lang": lang, "preview": preview, "preview_lang": owner["lang"]}

    def refusal_body(self, r) -> dict | None:
        rel = SND.release_state(self.state())
        owner = rel.owner or {}
        try:
            lang = R.body_lang(r["lang"], owner["lang"])
            text, preview = R.render_refusal(lang, rel.wording, owner["name"], owner["lang"])
        except Exception:
            return None
        return {"text": text, "preview": preview}

    def his_statement(self, store, r, o: dict, signed_parse):
        """The day signer's his-days statement for this question, only if it was made for this very question and
        reading, as every sender will check it (sender.hisdays_code); else None, and desk-core asks for it: the day
        signer answers at its next poll, and redraft_waiting drafts the card again."""
        if signed_parse is None:
            return None
        asked_at = o["assertion"]["ts"]
        s = store.hisdays(r["person"], r["id"])
        question = {"ask": r["id"], "ask_sha256": r["ask_sha256"], "asked_at": asked_at, "tz": r["tz"]}
        reading = {"kind": "proxy", "sha256": P.dhash(signed_parse["obj"])}
        intents = [a.get("intent") for a in signed_parse["obj"]["parse"]["asks"]]
        if s is not None and SND.hisdays_code(s["obj"], question, r["person"], reading, intents) == "ok":
            return s
        store.request_hisdays(r["person"], r["id"], asked_at, signed_parse)
        return None

    def _part(self, n, a, parse, v, rel, policy, person, held, dev, store, manifest, first_day, prior, o, rows_used,
              quotes_by_n, stale, tz, his=None) -> dict:
        intent = a.get("intent")
        part = {"n": n, "intent": intent, "range": None, "slot": a.get("slot"), "precision": "none",
                "status": "no_draft", "reason": "other", "rows": [], "quotes": []}

        def no(reason):
            part["reason"] = reason
            return part
        if held:
            return no(held)
        if dev != "confirmed":
            return no("unconfirmed")
        # a question about someone else, or of no template kind, has no template answer: the drafter writes one from
        # the parts his circles share (suggest), or the card comes with no draft. Never refused for being about others
        # one circle of ticked facts: no template answers for now, of any kind or about anyone (CALENDAR)
        if not CALENDAR or (parse or {}).get("about") != "owner" or intent not in R.LADDER or intent == "other":
            return no("other")
        allowed = policy["intents"].get(intent, "none")
        part["precision"] = allowed
        if allowed == "none":
            return no("policy_intent")
        if v.stopped:
            return no("hold")
        quotes = []
        if intent in F.QUOTE_INTENTS:
            qs = self._rank_quotes(store.quotes(person), a, o)
            if not qs:
                return no("no_match" if not stale else "stale")
            quotes = [q["obj"]["id"] for q in qs]
            quotes_by_n[str(n)] = quotes
        entry = None
        if his is not None and SND.day_bound(intent):
            if isinstance(his, str):
                return no(his)                 # no statement yet ("stale"), or none for a substituted reading
            entry = his[n]
            if entry["reason"] is not None:    # his night, two or another of his dates it can't tell, away, past:
                # the card names the day signer's reason (sender.HISDAYS_REASONS); a part with no dates, no_dates
                return no("no_dates" if entry["reason"] == "no_range" else entry["reason"])
        try:
            (res,) = SND.resolve_parts(parse, [{"n": n}], policy, quotes_by_n, first_day,
                                       his if isinstance(his, dict) else None)
        except SND.Refusal as e:
            return no({"past": "past", "no_range": "no_dates", "policy_intent": "policy_intent",
                       "no_template": "other"}.get(e.code, "other"))
        part["range"], part["quotes"] = res["range"], quotes
        if self.over(part["range"] if entry is None else a.get("range"), tz):
            # a hold or an unread question can outlast the day it was about. A part drafted from the statement tells
            # his dates: it is over once the asked days are where the asker is ("past", as the next statement says)
            return no("past")
        if intent in F.QUOTE_INTENTS:
            for q in qs:
                rows_used[q["obj"]["id"]] = q
            part["status"], part["reason"] = "draft", "quotable"
            return part
        if stale:
            return no("stale")
        days = store.days(person, res["range"])
        if days is None:
            # whose each calendar is, the day signer decides: rows it signed mean his calendar is read
            return no("beyond_calendar" if res["range"]["to"] > manifest["obj"]["to"] else "stale")
        if any(R.rank("availability", d["obj"].get("precision", "segments")) >
               R.rank("availability", max((policy["intents"].get(i, "none") for i in R.DAY_INTENTS),
                                          key=lambda p: R.rank("availability", p))) for d in days):
            return no("policy_precision")
        if not SND.hours_allowed(policy) and any(d["obj"].get("times") is not None or d["obj"].get("local") is not None
                                                 for d in days):
            return no("stale")         # signed under a wider rule: the senders would refuse it. The next rows are near
        for d in days:
            date, s = d["obj"]["date"], d["obj"]["state"]
            if date in prior and prior[date] != s:
                return no("told_changed")
        trips = [t for t in (store.trip(person, tid) for tid in manifest["obj"].get("trips") or [])]
        if any(t is None for t in trips):
            return no("stale")
        rows = ([] if intent == "whereabouts" else days) + trips
        part["rows"] = [x["obj"]["id"] for x in rows]
        for x in rows:
            rows_used[x["obj"]["id"]] = x
        if res["range"]["from"] <= first_day <= res["range"]["to"]:
            part["status"], part["reason"] = "draft", "today"
            return part
        part["status"], part["reason"] = "draft", "ok"
        return part

    @staticmethod
    def _values(rows: dict) -> dict:
        days, trips = {}, []
        for s in rows.values():
            o = s["obj"]
            if o.get("k") == "day":
                days[o["date"]] = o["state"]
            elif o.get("k") == "trip":
                trips.append({"from": o["from"], "to": o["to"], "country": o.get("country")})
        return {"days": days, "trips": trips}

    def _rank_quotes(self, quotes: list, part: dict, o: dict) -> list:
        """BM25 against the topic spans, and the parse's translations of the question (§6.3); the top three by score,
        ties by id; below the threshold, nothing. No word list: tokens are runs of letters and digits."""
        text = o["ask"]["text"]
        spans = part.get("topic") or []
        query = " ".join(text[a:b] for a, b in spans) if spans else ""
        tr = ((o.get("parse") or {}).get("obj") or {}).get("translations") or []
        query = " ".join([query] + [t.get("text", "") for t in tr if isinstance(t, dict)])
        qt = [t.casefold() for t in _TOKEN.findall(query)]
        if not qt or not quotes:
            return []
        docs = [[t.casefold() for t in _TOKEN.findall(q["obj"].get("text", ""))] for q in quotes]
        n = len(docs)
        avg = sum(len(d) for d in docs) / n or 1.0
        import math
        df = {t: sum(1 for d in docs if t in d) for t in set(qt)}
        scored = []
        for q, d in zip(quotes, docs):
            s = 0.0
            for t in set(qt):
                f = d.count(t)
                if f:
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(d) / avg))
            if s >= QUOTE_THRESHOLD:
                scored.append((-s, q["obj"]["id"], q))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [q for _, _, q in scored[:3]]

    @staticmethod
    def _ready_reason(parts, body, flag, first, dev, v, circles, stale, told=False, held=None, proof=True,
                      unread=None, his_waits=False, blocked=False) -> str:
        """§8.4 "Ready". The app works this out again from signed inputs; this is only the server's explanation."""
        if held in ("hold", "over_budget", "suspended"):
            return held                          # held asks are not parsed (a suspended one is), no parts say so
        if blocked:
            return "blocked"                     # on a list that blocks: only the polite no goes
        if not parts:
            if unread == "unread":
                return "unread"
            if unread == "unreadable":
                return "unreadable"
            return "owner_only"
        for p in parts:
            if p["reason"] in ("hold", "over_budget"):
                return p["reason"]
        if dev != "confirmed":
            return "unconfirmed"
        if stale:
            return "stale"
        if his_waits:
            return "checking"                    # the day signer has not stated his days for it yet
        if any(p["status"] != "draft" for p in parts) or body is None:
            return "no_draft"
        if flag is None and told:
            return "checking"                    # the day signer has not answered the flag request yet
        if flag is None or flag["obj"].get("flag"):
            return "blocking"
        if first:
            return "first_ask"
        if not proof:
            return "no_approval"                 # answered before, but never with a standard (template) answer
        if any(p["reason"] == "today" for p in parts):
            return "today"
        pols = [v.circles.get(c, {}).get("policy") or {} for c in circles or []]
        if any(p["intent"] in F.QUOTE_INTENTS for p in parts) and not (pols and all(x.get("quotes_auto") for x in pols)):
            return "quote"
        return "ready"

    @staticmethod
    def _widen(parts, v, person) -> dict | None:
        """The smallest widening that would have drafted a part held back by policy (§8.4)."""
        for p in parts:
            if p["reason"] not in POLICY_REASONS or p["intent"] not in F.PRECISIONS:
                continue
            order = F.PRECISIONS[p["intent"]]
            was = v.allowed(person, p["intent"])
            nxt = order[min(order.index(was) + 1, len(order) - 1)] if was in order else order[1]
            return {"person": person, "intent": p["intent"], "contour": None, "precision": nxt, "was": was,
                    "once_ok": True}
        return None

    def has_approval(self, person: str) -> bool:
        import core_decide as D                  # core_decide imports this module
        return D.load_approval(self, person) is not None

    def redraft(self, person: str | None = None) -> int:
        q = "SELECT id FROM asks WHERE state='open'" + (" AND person=?" if person else "")
        rows = self.db.q(q, *([person] if person else []))
        for x in rows:
            held = None
            if self.db.one("SELECT 1 FROM holds WHERE person=(SELECT person FROM asks WHERE id=?)", x["id"]):
                held = "hold"
            self.draft_and_sign(x["id"], held=held)
        return len(rows)

    # ---------------------------------------------------------------------------------------------- events

    def event(self, kind: str, dedupe: str, through_quiet: bool) -> None:
        if self.db.one("SELECT 1 FROM events WHERE dedupe=?", dedupe):
            return
        at = self.clock()
        deliver = at if through_quiet else self.after_quiet(at)
        self.db.x("INSERT INTO events(kind, dedupe, at, deliver_at, through_quiet) VALUES(?,?,?,?,?)", kind, dedupe,
                  at, deliver, int(through_quiet))
        with self._wake:
            self._wake.notify_all()

    def after_quiet(self, at: int) -> int:
        """Pushes wait out the owner's quiet hours (§8.1), in his home zone; security pushes go through."""
        q = self.view().settings.get("quiet") if self.has_genesis() else None
        if not isinstance(q, dict) or not q.get("from") or not q.get("to"):
            return at
        try:
            from zoneinfo import ZoneInfo
            z = ZoneInfo(self.home_tz() or "UTC")
        except Exception:
            z = dt.timezone.utc
        t = dt.datetime.fromtimestamp(at / 1000, z)
        fh, fm = map(int, q["from"].split(":"))
        th, tm = map(int, q["to"].split(":"))
        cur = t.hour * 60 + t.minute
        a, b = fh * 60 + fm, th * 60 + tm
        inside = (a <= cur < b) if a < b else (cur >= a or cur < b)
        if not inside:
            return at
        end = t.replace(hour=th, minute=tm, second=0, microsecond=0)
        if end <= t:
            end += dt.timedelta(days=1)
        return int(end.timestamp() * 1000)

    def events_after(self, cursor: int) -> list:
        now = self.clock()
        return [{"id": e["id"], "kind": e["kind"], "dedupe": e["dedupe"], "through_quiet": bool(e["through_quiet"])}
                for e in self.db.q("SELECT * FROM events WHERE id > ? AND deliver_at <= ? ORDER BY id", cursor, now)]
