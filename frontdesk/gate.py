# SPDX-License-Identifier: AGPL-3.0-only
"""desk-gate: the front desk's public process (docs/CIRCLES.md §7.1, §7.2, §7.3, §9.1, §14.2; PROTOCOL.md §12, §13).

It sits on `desk-public` (behind the edge, which serves the static asker page and forces the headers of §9.1 on every
/v1/* answer) and `desk-core`. It holds no names and no store of owner data: opaque ids, passkey public keys, asks and
answers in transit until `ask_ttl`, push subscriptions, and its own released-dates ledger.

What it does, and nothing else:
  - passkeys: register (consuming an invite token only once the passkey exists) and sign in, ES256 only, user verified,
    RP ID exactly the asker host; a `__Host-` session cookie;
  - asks: a per-ask passkey assertion over PROTOCOL.md §7's challenge; one holding reply for every authenticated ask,
    2 s plus up to 1 s of jitter after it arrived, whatever happens next; states on its own clock (sent, then waiting,
    then closed at ask_ttl plus a random offset within a slot) unless a verified answer is delivered first;
  - the queue to desk-core (at most QUEUE_CAP asks waiting while desk-core is down), and outbound items polled from it;
    an ask from a device the askers chain does not name yet is held until it does, and one that cannot reach the owner
    (refused by desk-core, or held too long) reads as failed, never as waiting;
  - before anything leaves: its own checks (the direct narrowing path, the recipient, the ask's hash, the approver
    signature at the current head) and then the senders' check (frontdesk/sender.py `check_outbound`); delivery at
    once, after the same checks run again; a signed receipt and a ledger row per delivered answer;
  - phase 3's automatic answers: the owner's switches as this reader verified them, the senders' `check_auto`, and
    delivery only at a digest's release moment, never at a slot, with the envelope the page verifies;
  - GET /v1/approvers for the page to verify answers; the confirmation nonce relay; opt-in, content-free Web Push
    through desk-egress to the push hosts a setting names; POST /v1/narrow, the owner's direct narrowing path.

Its logs carry a route, a status and a duration: never a body, a question, an answer, a name, a token or a query.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import os
import queue
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

import chains as CH
import compkey
import proto as P
import webauthn as W

try:                                    # fd-release's senders' checks (docs/CIRCLES.md §7.1 step 9)
    import sender as SENDER
except ImportError:                     # not there: nothing leaves (fail closed)
    SENDER = None

READER = "desk-gate"
GATE_CHAINS = ("approvers", "askers", "release")      # what it mounts; never `changes` (§4)
HOLD_S, JITTER_S = 2.0, 1.0             # the holding reply: 2 s plus up to 1 s, for every authenticated ask
SENT_FOR_S = 120                        # "sent" becomes "waiting" after this, on the gate's clock alone
SLOT_S = 1800                           # an ask closes at a random offset within this after its ask_ttl (§7.1)
MIN_AFTER_ASK_S = 600                   # an automatic answer never leaves sooner than 10 minutes after the ask
# The owner's own answers leave as soon as they are checked. Phase 3: automatic answers leave only at a digest's release
# moment (its time plus a fixed delay, §7.2). The digest times are a `changes` setting, which the gate never mounts (§4), so it takes the moment desk-core
# names (`slot_at`) only within these bounds: a whole minute, near the gate's own clock, and at most a few distinct
# moments in any 24 hours, so a faulty desk-core cannot turn automatic answers into per-ask timing.
RELEASE_LATE_S = 5 * 60                 # an automatic answer may reach the gate up to this long after its moment
RELEASE_AHEAD_S = 5 * 60                # ... or this long before it
MAX_MOMENTS_PER_DAY = 6                 # distinct release moments the gate takes in any 24 hours
VISIBLE_S = 7 * 86400                   # a delivered answer stays 7 days after delivery
INVITE_TTL_MS = 7 * 86400 * 1000        # an invite is valid 7 days unless its record says less
QUEUE_CAP = 1000                        # asks waiting for desk-core while it is down, held ones included
# An ask from a device the askers chain does not name yet is held here, not sent: desk-core takes asks only from devices
# the chain names (pending or confirmed), and would refuse it. It goes once the owner's app names the device
# (release_held). One asker may have this many held at once; past that her next ask is refused as busy, so one device
# nobody named cannot fill the queue that every asker shares. desk-core hears how many a device has held (a `held` item,
# the count alone, never a text), so the owner's app can say "The phone that opened Tomas's invite asked 1 question".
HELD_PER_ASKER = 20
# A held ask goes to desk-core no later than this before its assertion is too old for desk-core to take (ask_ttl, from
# the assertion's ts): past it, it has failed (it never reached the owner), and the page says so.
HELD_LATE_S = 3600
MAX_TEXT = 1000
MAX_BODY = 64 * 1024
CHALLENGE_TTL_S = 300
# Outstanding challenges, in two tables: the open one (passkey ceremonies, which anyone may start) drops its oldest when
# full, so a flood from strangers delays sign-ins at worst and never touches the signed-in one (asks, subscriptions),
# which only sessions fill, each within RATE_MAX.
OPEN_CHALLENGES, SIGNED_IN_CHALLENGES = 100_000, 100_000
OPEN_KINDS = frozenset({"register", "login"})
SESSION_S = 30 * 86400
COUNT_REPORT_S = 86400                  # a passkey's refused sign count reaches desk-core once a day at most
NONCE_AFTER_REGISTER_S = 7 * 86400
RATE_WINDOW_S, RATE_MAX = 600, 120      # one fixed limit per session, above every budget: it reveals no policy
COOKIE = "__Host-desk"
NARROW_OPS = frozenset({"asker.revoke", "approver.revoke", "auto_switch.set", "stop.all", "heads.min", "asks.undo"})
LANG_RE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8}){0,3}")
ID_RE = re.compile(r"[A-Za-z0-9_\-:.]{1,80}")
# PROTOCOL.md §12: the binding of an automatic answer, signed by desk-core and co-signed by the day signer (its
# fields: P.BIND_FIELDS)
BIND_SIGNER, AUTO_COSIGNER, BIND_KIND = "desk-core", "day-signer", "bind"

# The asker host (ASKER_PUBLIC_NAME): a bare DNS name of two labels or more, lowercase. No scheme, port, path or
# trailing dot: it is the passkeys' RP ID exactly, and the origin is https:// and it, nothing else.
LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def dns_name(raw: str) -> str | None:
    """A plain DNS name, lowercase, without its one trailing dot; None for anything else. IP literals in any spelling
    are refused because every top-level domain starts with a letter (stack/cxegress/proxy.py's host_name)."""
    host = raw.lower()
    if host.endswith("."):
        host = host[:-1]
    labels = host.split(".")
    if not host or len(host) > 253 or not all(LABEL_RE.fullmatch(x) for x in labels) or not labels[-1][0].isalpha():
        return None
    return host


def push_hosts_of(raw: str) -> list[str]:
    """DESK_PUSH_HOSTS: host names, or `*.` over one, separated by spaces (as desk-egress takes them on its command
    line). ValueError on a comma or on anything else, so desk-gate and desk-egress never read the setting apart."""
    if "," in raw:
        raise ValueError("DESK_PUSH_HOSTS separates its hosts with spaces, not commas")
    out = []
    for h in raw.split():
        wild = h.startswith("*.")
        name = dns_name(h[2:] if wild else h)
        if name is None:
            raise ValueError(f"DESK_PUSH_HOSTS: {h!r} is not a host name or *. over one")
        out.append("*." + name if wild else name)
    return out


HOST_RE = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")


def now_s() -> float:
    return time.time()


def log(msg: str) -> None:
    print(f"desk-gate: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------------------------------- settings

@dataclass
class Config:
    circles_dir: str = "/circles"
    queue_dir: str = "/circles/queue"
    key_dir: str = "/circles/keys/desk-gate"
    rp_id: str = ""                     # the asker host: the passkeys' RP ID, exactly
    origin: str = ""                    # https://<asker host>, exactly
    core_url: str = ""                  # desk-core on `desk-core`
    core_bearer: str = ""
    egress: str = ""                    # desk-egress host:port
    egress_bearer: str = ""
    push_hosts: list = field(default_factory=list)
    ask_ttl_s: int = 7 * 86400
    listen: str = "0.0.0.0:8790"

    @classmethod
    def from_env(cls, env=os.environ) -> "Config":
        def read(path: str) -> str:
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                return ""
        host = env.get("DESK_ASKER_HOST", "").strip()
        host = host if not asker_host_problem(env) else ""
        try:
            push_hosts = push_hosts_of(env.get("DESK_PUSH_HOSTS", ""))
        except ValueError:
            push_hosts = None                          # main() does not start on it (push_hosts_problem)
        return cls(circles_dir=env.get("CIRCLES_DIR", "/circles"),
                   queue_dir=env.get("DESK_QUEUE_DIR", "/circles/queue"),
                   key_dir=env.get("DESK_KEY_DIR", "/circles/keys/desk-gate"),
                   rp_id=host, origin=f"https://{host}" if host else "",
                   core_url=env.get("DESK_CORE_URL", ""), core_bearer=read(env.get("DESK_CORE_BEARER_FILE", "")),
                   egress=env.get("DESK_EGRESS", ""), egress_bearer=read(env.get("DESK_EGRESS_BEARER_FILE", "")),
                   push_hosts=push_hosts or [],
                   ask_ttl_s=int(float(env.get("DESK_ASK_TTL_DAYS", "7")) * 86400),
                   listen=env.get("DESK_GATE_LISTEN", "0.0.0.0:8790"))


ASK_ID_RE = re.compile(r"ak_[A-Z2-7]{16}")
CRED_RE = re.compile(r"[0-9a-f]{64}\Z")                 # a passkey's key hash, the only device name there is


def new_ask_id() -> str:
    """An ask's id as desk-core takes it (PROTOCOL.md §12): `ak_` and 80 random bits in base32, upper case."""
    return "ak_" + base64.b32encode(secrets.token_bytes(10)).decode("ascii")


def host_matches(host: str, patterns: list[str]) -> bool:
    """A push endpoint's host against the setting: exact, or exactly one label under a `*.` entry, as desk-egress
    allows it (connectors/engine/definition.py's host_allowed), so a notice the gate sends is one the egress passes."""
    host = host.lower().rstrip(".")
    for p in patterns:
        p = p.lower().rstrip(".")
        if p.startswith("*."):
            label, dot, rest = host.partition(".")
            if dot and label and rest == p[2:]:
                return True
        elif host == p:
            return True
    return False


# ---------------------------------------------------------------------------------------------------- its own key

def load_or_make_vapid(key_dir: str):
    """The key of the web push subscriptions. The key that signs its marks and receipts is compkey's, like any
    component's: the set-up pins that one."""
    path = os.path.join(key_dir, "vapid.pem")
    try:
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(f.read(), None)
    except FileNotFoundError:
        k = ec.generate_private_key(ec.SECP256R1())
        CH.write_atomic(path, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()), mode=0o600)
        return k


# ---------------------------------------------------------------------------------------------------- what it reads

def nonce_id(pf: dict | None) -> str | None:
    """Which owner-signed nonce a page form of `asker.nonce` carries, as GET /v1/session names it: the first 16 hex of
    its sha-256, never the nonce (the code is made from it), and null for none. A new nonce has a new id."""
    if not pf:
        return None
    return hashlib.sha256(pf["leaf"]["body"]["nonce"].encode()).hexdigest()[:16]


def page_form(env: dict, leaf: dict, index: int, path: list, sig: str) -> dict:
    """What a party that must not see the envelope gets (PROTOCOL.md §3): C instead of the envelope."""
    return {"C": P.commitment(env).hex(), "key": env["key"], "op": env["op"],
            "heads_approvers": env["heads"]["approvers"], "leaf": leaf, "index": index, "path": path, "sig": sig}


@dataclass
class View:
    """The chains as this reader verified them, folded into what the gate needs. Ids and keys only."""
    state: CH.State | None = None
    error: str = ""
    marks_ok: bool = False
    invites: dict = field(default_factory=dict)        # token_sha256 -> {asker, person, expires_ms, rec}
    persons: dict = field(default_factory=dict)        # asker -> person
    revoked_askers: set = field(default_factory=set)
    suspended_askers: set = field(default_factory=set)  # held, not revoked: signed in and asking, sent nothing (§7.2)
    invited_at: dict = field(default_factory=dict)      # asker -> the newest asker.invite's signed time (env.ts, ms)
    revoked_at: dict = field(default_factory=dict)      # asker -> the newest whole-asker revoke's signed time (ms)
    revoked_creds: set = field(default_factory=set)    # credential key hashes
    known_creds: dict = field(default_factory=dict)    # cred key hash -> asker (pending or confirmed)
    confirmed: set = field(default_factory=set)        # (asker, cred key hash) pairs the owner confirmed
    pending_askers: set = field(default_factory=set)   # askers with a registered device (their invite is used)
    words: list = field(default_factory=list)          # page forms of owner.name and wording.set
    lifts: list = field(default_factory=list)          # (seq, signer, leaf hash of the narrowing it names) per lift.stop
    nonces: dict = field(default_factory=dict)         # cred key hash -> (asker, page form of asker.nonce)
    shared: dict = field(default_factory=dict)         # cred key hash -> the askers that named it, when two or more
    sig: tuple = ()
    again_at: int | None = None                        # ms: look again then, though nothing signed has changed


def _drop_invites(v: View, asker: str) -> None:
    """Every invite of this asker so far: only her newest asker.invite's token opens anything, as in every reader."""
    for tok, inv in list(v.invites.items()):
        if inv["asker"] == asker:
            del v.invites[tok]


def fold(st: CH.State) -> View:
    v = View(state=st)
    creds_of: dict = {}                                 # asker -> the creds the chain has named for it
    named: dict = {}                                    # cred -> the askers the chain has named it for
    peers: set = set()                                  # askers whose newest invite or pin is an asker.peer
    for rec in st.records["askers"]:
        if rec.in_batch:
            continue                                    # signed in a batch of decisions: applied by no reader (§3)
        b, op = rec.body, rec.op
        # an asker.peer's obj is the asker (its body is {person, root}); every other op names her in its body, and
        # none is keyed by its obj
        asker = rec.leaf.get("obj") if op == "asker.peer" else b.get("asker")
        if not isinstance(asker, str):
            continue
        cred = b.get("cred_sha256")
        if op in ("asker.pending", "asker.nonce", "asker.confirm") and \
                not (isinstance(cred, str) and CRED_RE.match(cred)):
            continue                                    # malformed: it names no device a passkey can be, so no change
        if op == "asker.invite":
            if rec.leaf.get("obj") != asker:
                continue                                # malformed: the senders key an invite by its obj (§4)
            _drop_invites(v, asker)                     # a re-invite cuts off her earlier links (CIRCLES.md §7.1)
            tok = b.get("token_sha256")
            if isinstance(tok, str) and len(tok) == 64:
                exp = b.get("expires_at")
                exp = min(exp, rec.env["ts"] + INVITE_TTL_MS) if isinstance(exp, int) and not isinstance(exp, bool) \
                    else rec.env["ts"] + INVITE_TTL_MS
                v.invites[tok] = {"asker": asker, "person": b.get("person"), "expires_ms": exp, "rec": rec.hash}
            if isinstance(b.get("person"), str):
                v.persons[asker] = b["person"]
            v.revoked_askers.discard(asker)             # a re-invite after a revoke starts the person again
            peers.discard(asker)
            v.invited_at[asker] = max(v.invited_at.get(asker, 0), rec.env["ts"])
        elif op == "asker.peer":
            # a peer asker (federation), said again as a re-pin does: back like a re-invite, her devices of before
            # still revoked and her suspension kept. She never signs in here (no invite token)
            if isinstance(b.get("person"), str):
                v.persons[asker] = b["person"]
            _drop_invites(v, asker)                     # and no link of hers from before opens anything
            v.revoked_askers.discard(asker)
            peers.add(asker)
            continue
        if op in ("asker.pending", "asker.nonce", "asker.confirm"):
            named.setdefault(cred, set()).add(asker)
            if len(named[cred]) > 1:
                # one key named for two askers (registered again through another's link, §7.1): cut off for every
                # asker that names it, in either order, for good
                v.revoked_creds.add(cred)
                continue
        if op in ("asker.pending", "asker.confirm"):
            if isinstance(cred, str):
                creds_of.setdefault(asker, set()).add(cred)
                if asker in v.revoked_askers:
                    v.revoked_creds.add(cred)           # named while the asker is revoked: a re-invite never lifts it
                v.known_creds[cred] = asker
                # confirmed only after the owner sent this device its nonce: a confirm with none confirms nothing. A
                # device is confirmed for its asker, never as a bare key (another asker could register the same key)
                if op == "asker.confirm" and v.nonces.get(cred, (None,))[0] == asker:
                    v.confirmed.add((asker, cred))
            v.pending_askers.add(asker)
        elif op == "asker.nonce":
            if isinstance(cred, str) and isinstance(b.get("nonce"), str):
                v.nonces[cred] = (asker, page_form(rec.env, rec.leaf, rec.index, rec.path, rec.sig))
        elif op == "asker.revoke":
            # a peer has no devices: a revoke that names one revokes the whole peer, as every reader reads it
            if isinstance(cred, str) and CRED_RE.match(cred) and asker not in peers:
                v.revoked_creds.add(cred)
            else:
                # the whole asker: her devices so far stay cut off for good, a re-invite starts only new ones
                v.revoked_askers.add(asker)
                v.revoked_creds |= creds_of.get(asker, set())
                v.revoked_at[asker] = max(v.revoked_at.get(asker, 0), rec.env["ts"])
                # her newest link stays hers (every reader keeps it) and opens nothing while she is revoked: a
                # re-invite replaces it
        elif op == "asker.suspend":
            # a registry merge or split, a reset, a quiet thief: the asker is held, never shown it (§7.2). The page
            # keeps working and the asks read as any unanswered ask does; nothing goes out until it is lifted.
            # `on` must be a boolean: any other record changes nothing, either way
            if isinstance(b.get("on"), bool):
                (v.suspended_askers.add if b["on"] else v.suspended_askers.discard)(asker)
    v.shared = {c: a for c, a in named.items() if len(a) > 1}
    newest_name = None
    wording = {}
    for rec in st.records["release"]:
        if rec.in_batch:
            continue
        if rec.op == "owner.name":
            newest_name = rec
        elif rec.op == "wording.set":
            wording[rec.body.get("lang")] = rec
        elif rec.op == "lift.stop":
            # it names the stop's record (desk-core appended the narrowing) or, for one that only ever travelled
            # on the direct path, the narrowing's own leaf hash
            named = rec.body.get("stop")
            seq = st.positions["release"].get(named) if isinstance(named, str) else None
            if seq:
                named = P.leaf_hash(st.records["release"][seq - 1].leaf).hex()
            if isinstance(named, str):
                v.lifts.append((rec.seq, rec.env["key"], named))
    for rec in ([newest_name] if newest_name else []) + list(wording.values()):
        v.words.append(page_form(rec.env, rec.leaf, rec.index, rec.path, rec.sig))
    return v


@dataclass(frozen=True)
class Standing:
    """What the narrowings kept from the direct path come to on one reading of the chains (Gate.standing)."""
    lifted: frozenset = frozenset()        # leaf hashes of those a lift.stop in the chain took back
    held: bool = False                     # a device removed here signed on before the chain had its removal
    askers: frozenset = frozenset()        # whom what it signed since names: they come in again once the hold ends


def signed_on(removal: dict, st: CH.State) -> tuple[dict, set, list]:
    """What a device removed on the direct path signed after its removal: the positions the removal was signed at, the
    device's key with every key it let in since, and those keys' records after these positions.

    "After" is a place in the chain against the heads the *removing* device signed, never a time or a head of the
    removed one, which chooses both. A head this reader's chain does not have tells nothing: then all it ever signed
    came after. Only what a waiting revocation's target may still sign (chains.narrows) is left out."""
    heads = removal["heads"] or {}
    after = {c: st.positions[c].get(heads.get(c), -1) for c in GATE_CHAINS}
    keys, late = {removal["key"]}, []
    for c in GATE_CHAINS:                                       # approvers first: a key let in there signs elsewhere
        for rec in st.records[c][max(after[c], 0):]:
            if rec.env["key"] in keys and not (removal["waits"] and CH.narrows(c, rec.op, rec.body)):
                late.append(rec)
                if c == "approvers":
                    keys |= {a.key for a in st.approvers.values() if a.added[0] == rec.seq}
    return after, keys, late


def _dir_sig(circles_dir: str) -> tuple:
    out = []
    for sub in ("anchor", *(os.path.join("log", c) for c in GATE_CHAINS)):
        try:
            s = os.stat(os.path.join(circles_dir, sub))
            out.append((s.st_mtime_ns, s.st_ino, len(os.listdir(os.path.join(circles_dir, sub)))))
        except OSError:
            out.append(None)
    return tuple(out)


# ---------------------------------------------------------------------------------------------------- the store

SCHEMA = """
CREATE TABLE IF NOT EXISTS creds (cred_id TEXT PRIMARY KEY, cred TEXT NOT NULL, asker TEXT NOT NULL,
  pub TEXT NOT NULL, at REAL NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0, genesis TEXT);
CREATE TABLE IF NOT EXISTS count_reports (cred TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS invites_used (token_sha256 TEXT PRIMARY KEY, asker TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (id_sha256 TEXT PRIMARY KEY, asker TEXT NOT NULL, cred_id TEXT NOT NULL,
  expires REAL NOT NULL, hits TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS asks (id TEXT PRIMARY KEY, asker TEXT NOT NULL, cred TEXT NOT NULL,
  ask_sha256 TEXT NOT NULL, ask TEXT, assertion TEXT, received REAL NOT NULL, close_at REAL NOT NULL,
  queued INTEGER NOT NULL DEFAULT 1, deliver_at REAL, delivered INTEGER NOT NULL DEFAULT 0, answer TEXT,
  visible_until REAL, unnamed INTEGER NOT NULL DEFAULT 0, failed TEXT);
CREATE TABLE IF NOT EXISTS inbound (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, item TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (ask TEXT PRIMARY KEY, person TEXT NOT NULL, asker TEXT NOT NULL,
  dates TEXT NOT NULL, released_days INTEGER NOT NULL, at REAL NOT NULL, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS push (cred TEXT PRIMARY KEY, asker TEXT NOT NULL, sub TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS narrow (hash TEXT NOT NULL, op TEXT NOT NULL, body TEXT NOT NULL, page TEXT NOT NULL,
  at REAL NOT NULL, ts INTEGER, effective INTEGER, release TEXT, heads TEXT, genesis TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (genesis, hash));
CREATE TABLE IF NOT EXISTS taken (ask TEXT NOT NULL, c TEXT NOT NULL, PRIMARY KEY (ask, c));
CREATE TABLE IF NOT EXISTS nonces (cred TEXT PRIMARY KEY, asker TEXT NOT NULL, page TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS seen (k TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS moments (at INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pending (ask TEXT PRIMARY KEY, kind TEXT NOT NULL, item TEXT NOT NULL, ctx TEXT NOT NULL);
"""


# the narrowings that count under a genesis: its own, and any whose genesis is not known (''). Those kept before each
# was noted are sorted once the chains are read (Gate._place_narrowings): BEFORE is the mark of an earlier set-up's
OURS = "genesis IN ('', ?)"
BEFORE = "before"


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)
        # a store from before the narrowings kept their signed time: its rows keep ts NULL, which nothing lifts
        if "ts" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:
            self.db.execute("ALTER TABLE narrow ADD COLUMN ts INTEGER")
        # a store from before the approver rules: every approver revoke it kept took effect at once, as then
        if "effective" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:
            self.db.execute("ALTER TABLE narrow ADD COLUMN effective INTEGER")
        # a store from before the undos kept the release head they were signed at: theirs is unknown, so they count on
        if "release" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:
            self.db.execute("ALTER TABLE narrow ADD COLUMN release TEXT")
        # nor did it keep all the heads a removal was signed at: with none, all its target ever signed came after it
        if "heads" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:
            self.db.execute("ALTER TABLE narrow ADD COLUMN heads TEXT")
        # nor the genesis: which one is unknown here (a start-over may have come since), so they count on until the
        # chains tell (Gate._place_narrowings)
        if "genesis" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:
            cols = "hash, op, body, page, at, ts, effective, release, heads"
            self.db.executescript(
                "BEGIN IMMEDIATE; ALTER TABLE narrow RENAME TO narrow_before;" + SCHEMA
                + f"INSERT INTO narrow({cols}) SELECT {cols} FROM narrow_before; DROP TABLE narrow_before; COMMIT;")
        # a store from before the sign count: each credential's starts at 0, as a new one's does
        if "sign_count" not in {r[1] for r in self.db.execute("PRAGMA table_info(creds)")}:
            self.db.execute("ALTER TABLE creds ADD COLUMN sign_count INTEGER NOT NULL DEFAULT 0")
        # a store from before each credential kept its genesis: which one it registered under is unknown, so it reads
        # as another one's, cut off as after a reset (its asker registers a fresh passkey, as there)
        if "genesis" not in {r[1] for r in self.db.execute("PRAGMA table_info(creds)")}:
            self.db.execute("ALTER TABLE creds ADD COLUMN genesis TEXT")
        # a store from before asks were held for a device the chain does not name, or marked failed: each of its asks
        # went into the queue, and none is known to have failed
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(asks)")}
        if "unnamed" not in cols:
            self.db.execute("ALTER TABLE asks ADD COLUMN unnamed INTEGER NOT NULL DEFAULT 0")
        if "failed" not in cols:
            self.db.execute("ALTER TABLE asks ADD COLUMN failed TEXT")
        self.lock = threading.RLock()
        self._depth = 0                         # transactions nest: only the outermost begins and commits

    def q(self, sql: str, args=()) -> list:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    @contextlib.contextmanager
    def tx(self):
        """One transaction: every statement inside lands, or none does. One opened inside another joins it."""
        with self.lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self.db.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            finally:
                self._depth = 0
            self.db.execute("COMMIT")

    def kv(self, k: str, default: str = "") -> str:
        r = self.one("SELECT v FROM kv WHERE k=?", (k,))
        return r[0] if r else default

    def set_kv(self, k: str, v: str) -> None:
        self.q("INSERT OR REPLACE INTO kv(k, v) VALUES(?, ?)", (k, v))


# ---------------------------------------------------------------------------------------------------- the gate

class Refuse(Exception):
    """An outbound item that must not leave; `why` is a short fixed code for the log. `by` says whose check refused
    it (the gate's own, or the senders' check with its `code`), for the notice desk-core gets (PROTOCOL.md §12)."""

    def __init__(self, why: str, by: str = "gate", code: str | None = None):
        super().__init__(why)
        self.why, self.by, self.code = why, by, code


NOTICE_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
SUSPENDED_CODE = "asker_suspended"     # a hold, not a void: desk-core keeps the decision until the lift (PROTOCOL.md §12)


def notice_code(r: Refuse) -> str:
    """The refusal's code as desk-core gets it (PROTOCOL.md §12): the senders' own code, or `gate_` and the gate's
    reason as a slug, so a refusal of the gate's own is never read as one of the senders' freshness codes. A
    suspended asker's is asker_suspended, the one code desk-core holds the owner's decision on."""
    if r.by == "gate" and r.why == "suspended":
        return SUSPENDED_CODE
    code = r.code if r.by == "sender" else ("gate_" + re.sub(r"[^a-z0-9]+", "_", r.why.lower()).strip("_"))[:40]
    return code if isinstance(code, str) and NOTICE_CODE_RE.fullmatch(code) else "refused"


def _is_heads(m) -> bool:
    """A minimum-heads record's `heads`: a map of chains to record hashes."""
    return isinstance(m, dict) and set(m) <= set(P.CHAINS) and \
        all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in m.values())


def body_sha256(text: str) -> str:
    """What a decision binds a body by (PROTOCOL.md §10): dhash({"text": T}) over the canonical body."""
    return P.dhash({"text": text})


def released_dates(rows: list) -> list[str]:
    """The days an answer releases, from the signed rows it renders from (day rows and trips' ranges)."""
    import datetime
    out = set()
    for r in rows or []:
        obj = (r or {}).get("obj") or {}
        if obj.get("k") == "day" and isinstance(obj.get("date"), str):
            out.add(obj["date"])
        elif obj.get("k") == "trip" and isinstance(obj.get("from"), str) and isinstance(obj.get("to"), str):
            try:
                d, end = datetime.date.fromisoformat(obj["from"]), datetime.date.fromisoformat(obj["to"])
            except ValueError:
                continue
            n = 0
            while d <= end and n < 400:
                out.add(d.isoformat())
                d += datetime.timedelta(days=1)
                n += 1
    return sorted(out)


class Gate:
    def __init__(self, cfg: Config, clock=now_s, rand=None, sender=None, core=None, push=None):
        self.cfg = cfg
        self.clock = clock
        self.rand = rand or random.SystemRandom()
        self.sender = sender if sender is not None else (self.module_sender if SENDER else None)
        self.store = Store(os.path.join(cfg.queue_dir, "gate.db"))
        self.key = compkey.load_or_make(cfg.circles_dir, READER)
        self.vapid = load_or_make_vapid(cfg.key_dir)
        self._view = View(error="not read yet")
        self._view_lock = threading.Lock()
        self._standing: tuple = (None, 0, Standing())      # the last one, for its reading of the chains and its narrowings
        self._snd = threading.local()          # the senders' inputs at a fetch, and the ones a slot's re-check reuses
        self._slot_lock = threading.Lock()     # one slot check at a time: each answer is released or taken back once
        self._challenges: dict[str, dict] = {}          # signed-in: ask, push
        self._open_challenges: dict[str, dict] = {}     # anyone: register, login
        self._chal_lock = threading.Lock()
        self.core = core or CoreClient(cfg.core_url, cfg.core_bearer)
        self.push = push or Pusher(cfg, self.vapid)
        self.stop = threading.Event()

    # ── the chains ──
    def view(self) -> View:
        sig = _dir_sig(self.cfg.circles_dir)
        with self._view_lock:
            now_ms = int(self.clock() * 1000)
            if self._view.sig == sig and sig and (self._view.again_at is None or now_ms < self._view.again_at):
                return self._view
            try:
                st = CH.verify(self.cfg.circles_dir, chains=GATE_CHAINS)
                marks = CH.check_marks(self.cfg.circles_dir, READER, st, now_ms=now_ms, chains=GATE_CHAINS)
                v = fold(st)
                v.marks_ok = all(x == "ok" for x in marks.values())
                if v.marks_ok:
                    self._sign_mark(st)
                else:
                    v.again_at = CH.looks_again_at(self.cfg.circles_dir, READER, st, now_ms)
            except (CH.ChainError, P.ProtoError, OSError) as e:
                v = View(error=type(e).__name__)
                log(f"chains refused: {type(e).__name__}")
            v.sig = sig
            self._view = v
        if v.state is not None:
            self._after_fold(v)
        return v

    def _genesis(self, v: View) -> str:
        """The genesis whose narrowings count: the one read now, or the last one read while the chains cannot be. Each
        is kept with the genesis it was verified under, so after a reset none of the old set-up's holds anything (a
        `heads.min` names heads the new chains never have, and nobody could lift an old `stop.all`), and one of the new
        set-up's is never lost, whichever comes first, it or the gate's own reading."""
        return v.state.fingerprint if v.state is not None else self.store.kv("genesis") or ""

    def _after_fold(self, v: View) -> None:
        """What a newly read chain changes in the gate's own store. A new genesis (a reset) voids the nonces relayed
        under the old one, and every device registered there is cut off (cut_off): its sessions read as none. A device
        cut off loses its push subscription (CIRCLES.md §14.2 "Who may read what")."""
        fp = v.state.fingerprint
        if self.store.kv("genesis") != fp:
            with self.store.tx():
                self.store.q("DELETE FROM nonces")
                self.store.set_kv("genesis", fp)
        self._place_narrowings(v)
        self.drop_cut_off_push(v)

    def _place_narrowings(self, v: View) -> None:
        """Give the narrowings kept before each was noted with its genesis the set-up they belong to. One signed at a
        head these chains have is theirs. One signed at none of them that the gate already had when this set-up was
        made is an earlier one's, and is looked at again under another genesis. Any other stays unknown, and counts."""
        rows = self.store.q("SELECT hash, at, heads, genesis FROM narrow WHERE genesis IN ('', ?)", (BEFORE,))
        if not rows:
            return
        st = v.state
        ours = {st.fingerprint} | {r.hash for rs in st.records.values() for r in rs}
        try:                             # its signed time (the phone's clock) or its file's, whichever is earlier
            made = min(st.genesis["ts"] / 1000,
                       os.stat(os.path.join(self.cfg.circles_dir, "anchor", "genesis.cbor")).st_mtime)
        except OSError:                  # gone again since it was read: nothing is an earlier one's by its time
            made = 0.0
        for h, at, heads, was in rows:
            signed_at = set(json.loads(heads or "{}").values())
            to = st.fingerprint if signed_at & ours else BEFORE if signed_at and at < made else was
            if to != was:
                self.store.q("UPDATE OR REPLACE narrow SET genesis=? WHERE genesis=? AND hash=?", (to, was, h))

    def drop_cut_off_push(self, v: View) -> None:
        for cred, asker in self.store.q("SELECT cred, asker FROM push"):
            if self.cut_off(v, asker, cred):
                self.store.q("DELETE FROM push WHERE cred=? AND asker=?", (cred, asker))

    def _sign_mark(self, st: CH.State) -> None:
        mark = {"v": 1, "k": "mark", "reader": READER, "seqs": {c: st.seq(c) for c in GATE_CHAINS},
                "heads": {c: st.heads[c] for c in GATE_CHAINS}, "at": int(self.clock() * 1000)}
        signed = {"obj": mark, "sig": P.component_sign(self.key, READER, "mark", mark), "by": READER}
        CH.write_atomic(os.path.join(self.cfg.circles_dir, "marks", READER, "mark.cbor"), P.dcbor(signed))

    # ── challenges (in memory: a restart only voids ceremonies in flight) ──
    def challenge(self, kind: str, size: int = 16, **bind) -> dict:
        """A one-use nonce: 16 bytes for an ask's or a subscription's gate_nonce (PROTOCOL.md §7), 32 for a passkey
        ceremony, where it is the WebAuthn challenge itself."""
        nonce = P.b64u(os.urandom(size))
        ts = int(self.clock() * 1000)
        table = self._open_challenges if kind in OPEN_KINDS else self._challenges
        with self._chal_lock:
            now = self.clock()
            # oldest first (one TTL for all): the expired ones are at the front
            while table and next(iter(table.values()))["exp"] < now:
                del table[next(iter(table))]
            if table is self._open_challenges:
                while len(table) >= OPEN_CHALLENGES:
                    del table[next(iter(table))]
            elif len(table) >= SIGNED_IN_CHALLENGES:
                raise Refuse("busy")
            table[nonce] = {"kind": kind, "ts": ts, "exp": now + CHALLENGE_TTL_S, **bind}
        return {"nonce": nonce, "ts": ts}

    def take_challenge(self, nonce, kind: str) -> dict | None:
        if not isinstance(nonce, str):
            return None
        with self._chal_lock:
            c = (self._open_challenges if kind in OPEN_KINDS else self._challenges).pop(nonce, None)
        if c is None or c["kind"] != kind or c["exp"] < self.clock():
            return None
        return c

    # ── invites and passkeys ──
    def invite(self, token_b64u) -> dict | None:
        """The invite record a token opens, if it is still usable (not used, not expired, not revoked)."""
        try:
            tok = P.unb64u(token_b64u)
        except (P.ProtoError, TypeError):
            return None
        if len(tok) != 16:
            return None
        h = hashlib.sha256(tok).hexdigest()
        v = self.view()
        inv = v.invites.get(h)
        if inv is None or inv["asker"] in v.revoked_askers or inv["expires_ms"] < self.clock() * 1000 \
                or inv["asker"] in self.standing(v).askers:
            return None
        if self.store.one("SELECT 1 FROM invites_used WHERE token_sha256=?", (h,)):
            return None
        return {**inv, "token_sha256": h}

    def register(self, body: dict) -> tuple[str, str]:
        """A new passkey for an invite. Returns (session cookie value, asker id)."""
        v = self.view()
        inv = self.invite(body.get("invite")) if v.state is not None else None
        c = self.take_challenge(body.get("nonce"), "register")
        if inv is None or c is None or c.get("token_sha256") != (inv or {}).get("token_sha256"):
            raise Refuse("link")
        try:
            cred_id, sec1 = W.verify_registration(P.unb64u(body.get("attestationObject", "")),
                                                  P.unb64u(body.get("clientDataJSON", "")),
                                                  P.unb64u(body["nonce"]), self.cfg.origin, self.cfg.rp_id)
        except (W.WebAuthnError, P.ProtoError, TypeError, KeyError) as e:
            raise Refuse("passkey") from e
        cid, cred = P.b64u(cred_id), W.cred_sha256(sec1)
        if self.narrowed_out(inv["asker"], cred):
            raise Refuse("link")                       # revoked on the direct path: the invite is not used up
        if v.known_creds.get(cred, inv["asker"]) != inv["asker"]:
            raise Refuse("link")
        # one transaction, its checks inside it: the passkey, the invite used up and the item for desk-core land
        # together or not at all, and two registrations at once cannot both pass a check before either writes (the
        # #131 review's L7)
        with self.store.tx():
            # a key is one asker's: the same key under another asker's link (an intercepted one) is refused, whether
            # the gate holds it or the chain names it, so no key confirmed for one asker reads as another's device
            if self.store.one("SELECT 1 FROM creds WHERE cred=? AND asker!=?", (cred, inv["asker"])) or \
                    self.store.one("SELECT 1 FROM invites_used WHERE token_sha256=?", (inv["token_sha256"],)) or \
                    self.store.one("SELECT 1 FROM creds WHERE cred_id=?", (cid,)):
                raise Refuse("link")
            self.store.q("INSERT INTO creds(cred_id, cred, asker, pub, at, genesis) VALUES(?,?,?,?,?,?)",
                         (cid, cred, inv["asker"], P.b64u(sec1), self.clock(), v.state.fingerprint))
            # consumed only now that the passkey exists (§9.1 point 4)
            self.store.q("INSERT INTO invites_used(token_sha256, asker, at) VALUES(?,?,?)",
                         (inv["token_sha256"], inv["asker"], self.clock()))
            # `cred` is the credential id, the one every assertion names; desk-core hashes cred_pub itself
            self.enqueue("register", {"type": "register", "asker": inv["asker"], "cred": cid,
                                      "cred_pub": P.b64u(sec1), "invite": inv["rec"]})
        return self.new_session(inv["asker"], cid), inv["asker"]

    def login(self, body: dict) -> tuple[str, str]:
        c = self.take_challenge(body.get("nonce"), "login")
        row = self.store.one("SELECT asker, cred FROM creds WHERE cred_id=?", (body.get("id"),)) \
            if isinstance(body.get("id"), str) else None
        v = self.view()
        if c is None or row is None or v.state is None:
            raise Refuse("link")
        asker, cred = row
        if self.cut_off(v, asker, cred) or asker in self.standing(v).askers:
            raise Refuse("link")
        self.verify_passkey(body["id"], body, P.unb64u(body["nonce"]), "link")
        return self.new_session(asker, body["id"]), asker

    def verify_passkey(self, cred_id: str, a: dict, challenge: bytes, why: str) -> None:
        """The one check of a passkey assertion, at a sign-in and at each request's own: this credential's signature
        over `challenge` (frontdesk/webauthn.py), then its sign count (check_count). Any failure is `why`, the words of
        every other failure there."""
        pub, cred = self.store.one("SELECT pub, cred FROM creds WHERE cred_id=?", (cred_id,))
        try:
            count = W.verify_assertion(P.unb64u(pub), P.unb64u(a.get("authenticatorData", "")),
                                       P.unb64u(a.get("clientDataJSON", "")), P.unb64u(a.get("signature", "")),
                                       challenge, self.cfg.origin, self.cfg.rp_id)
        except (W.WebAuthnError, P.ProtoError, TypeError, KeyError) as e:
            raise Refuse(why) from e
        self.check_count(cred_id, cred, count, why)

    def check_count(self, cred_id: str, cred: str, count: int, why: str) -> None:
        """PROTOCOL.md §7, WebAuthn L3 §6.1.1 and §7.2: when either the highest count this credential has sent or the new
        one is non-zero, the new one must be greater, or it may be a copy of the key: refused, and desk-core told. A
        passkey that has always sent 0 (a synced one) passes every time. Called only once the assertion verified, and
        under the store's lock, so two assertions with one count never both pass and the count only goes up."""
        with self.store.lock:
            kept = self.store.one("SELECT sign_count FROM creds WHERE cred_id=?", (cred_id,))[0]
            if (kept or count) and count <= kept:
                self.report_count(cred)
                raise Refuse(why)
            self.store.q("UPDATE creds SET sign_count=? WHERE cred_id=?", (count, cred_id))

    def report_count(self, cred: str) -> None:
        """desk-core hears of a refused count as the key's hash and nothing else, once per COUNT_REPORT_S at most, so a
        copied key signing in a loop cannot fill the queue."""
        now = self.clock()
        last = self.store.one("SELECT at FROM count_reports WHERE cred=?", (cred,))
        if last and last[0] > now - COUNT_REPORT_S:
            return
        log("a passkey's sign count did not go up: refused, desk-core told")
        with self.store.tx():
            self.store.q("INSERT OR REPLACE INTO count_reports(cred, at) VALUES(?,?)", (cred, now))
            self.enqueue("cred_count", {"type": "cred_count", "cred_sha256": cred})

    def cut_off(self, v: View, asker: str, cred: str, registered: float | None = None) -> bool:
        """Whether this device may no longer act for this asker: the asker or the device revoked in the chain, on the
        direct path, a device the gate registered before a revoke of the whole asker that a re-invite since lifted
        (its signed time against the gate's registration time; the chain never named that device), or one registered
        under another genesis: after a reset ("Re-invite everyone", CIRCLES.md §8.2) every asker registers a fresh
        passkey (§7.1 step 10), and a device from before gets the same 404 as one from before a re-invite (§14.2)."""
        if asker in v.revoked_askers or cred in v.revoked_creds:
            return True
        row = self.store.one("SELECT at, genesis FROM creds WHERE cred=? AND asker=?", (cred, asker))
        if row is not None and row[1] != v.state.fingerprint:
            return True
        if registered is None:
            registered = row[0] if row else self.clock()
        if registered * 1000 <= v.revoked_at.get(asker, -1):
            return True
        return self.narrowed_out(asker, cred, registered)

    def new_session(self, asker: str, cred_id: str) -> str:
        tok = secrets.token_urlsafe(32)
        self.store.q("INSERT INTO sessions(id_sha256, asker, cred_id, expires) VALUES(?,?,?,?)",
                     (hashlib.sha256(tok.encode()).hexdigest(), asker, cred_id, self.clock() + SESSION_S))
        return tok

    def session(self, cookie_value: str | None) -> dict | None:
        if not cookie_value:
            return None
        h = hashlib.sha256(cookie_value.encode()).hexdigest()
        row = self.store.one("SELECT asker, cred_id, expires, hits FROM sessions WHERE id_sha256=?", (h,))
        if row is None or row[2] < self.clock():
            return None
        cred = self.store.one("SELECT cred FROM creds WHERE cred_id=?", (row[1],))
        v = self.view()
        if cred is None or v.state is None or self.cut_off(v, row[0], cred[0]) \
                or row[0] in self.standing(v).askers:
            return None
        return {"id": h, "asker": row[0], "cred_id": row[1], "cred": cred[0], "hits": json.loads(row[3])}

    def rate_ok(self, sess: dict) -> bool:
        now = self.clock()
        hits = [t for t in sess["hits"] if t > now - RATE_WINDOW_S]
        if len(hits) >= RATE_MAX:
            return False
        hits.append(now)
        self.store.q("UPDATE sessions SET hits=? WHERE id_sha256=?", (json.dumps(hits), sess["id"]))
        return True

    def check_assertion(self, sess: dict, a: dict, kind: str, obj_sha256: str) -> None:
        """A per-request passkey assertion over H(gate_nonce ‖ ts ‖ obj_sha256), from this session's own device."""
        if not isinstance(a, dict):
            raise Refuse("assertion")
        c = self.take_challenge(a.get("gate_nonce"), kind)
        if c is None or c.get("session") != sess["id"] or a.get("ts") != c["ts"] or a.get("cred") != sess["cred_id"]:
            raise Refuse("assertion")
        try:
            chal = P.webauthn_challenge(a["gate_nonce"], a["ts"], obj_sha256)
        except (P.ProtoError, TypeError, KeyError) as e:
            raise Refuse("assertion") from e
        self.verify_passkey(sess["cred_id"], a, chal, "assertion")

    # ── asks ──
    def ask(self, sess: dict, body: dict) -> dict:
        ask = body.get("ask")
        if not isinstance(ask, dict) or {*ask, "tz"} != P.ASK_KEYS:
            raise Refuse("ask")
        text = ask.get("text")
        if not isinstance(text, str) or not text.strip():
            raise Refuse("ask")
        if len(text) > MAX_TEXT:
            raise Refuse("too_long")
        if unicodedata.normalize("NFC", text) != text or not isinstance(ask.get("owner_only"), bool) \
                or not isinstance(ask.get("lang"), str) or not LANG_RE.fullmatch(ask["lang"]):
            raise Refuse("ask")
        if P.zone(ask.get("tz")) is None:                # none, or one that is not there: no day or hour is ever guessed
            raise Refuse("tz")
        h = P.ask_sha256(ask)
        self.check_assertion(sess, body.get("assertion"), "ask", h)
        # desk-core takes an ask only from a device the askers chain names (pending or confirmed). One it does not name
        # yet is held here, not queued, and goes once it does (release_held): never sent only to be refused and lost
        named = self.named(self.view(), sess["asker"], sess["cred"])
        if named:
            self.release_held()          # what this device asked before the chain named it goes first, in order
        with self.store.lock:
            waiting = self.store.one("SELECT (SELECT COUNT(*) FROM inbound WHERE kind='ask') + "
                                     "(SELECT COUNT(*) FROM asks WHERE unnamed=1)")[0]
            if waiting >= QUEUE_CAP:
                raise Refuse("busy")
            if not named and self.store.one("SELECT COUNT(*) FROM asks WHERE unnamed=1 AND asker=?",
                                            (sess["asker"],))[0] >= HELD_PER_ASKER:
                raise Refuse("busy")
            now = self.clock()
            ask_id = new_ask_id()
            close_at = now + self.cfg.ask_ttl_s + self.rand.uniform(0, SLOT_S)
            with self.store.tx():
                self.store.q("INSERT INTO asks(id, asker, cred, ask_sha256, ask, assertion, received, close_at, "
                             "unnamed) VALUES(?,?,?,?,?,?,?,?,?)",
                             (ask_id, sess["asker"], sess["cred"], h, json.dumps(ask), json.dumps(body["assertion"]),
                              now, close_at, int(not named)))
                if named:
                    self.enqueue("ask", self._ask_item(ask_id, sess["asker"], ask, body["assertion"], now))
                else:
                    self.enqueue_held(sess["asker"], sess["cred"])
        return {"state": "sent" if named else "held", "ask": ask_id}

    def enqueue_held(self, asker: str, cred: str) -> None:
        """desk-core's item with how many asks this device has held now: the count alone, never a text or a time. It
        follows, in the queue's order, every held ask's own item, so the last one desk-core takes is the count now."""
        n = self.store.one("SELECT COUNT(*) FROM asks WHERE unnamed=1 AND asker=? AND cred=?", (asker, cred))[0]
        self.enqueue("held", {"type": "held", "asker": asker, "cred_sha256": cred, "n": n})

    @staticmethod
    def _ask_item(ask_id: str, asker: str, ask: dict, assertion: dict, received: float) -> dict:
        return {"type": "ask", "ask_id": ask_id, "asker": asker, "ask": ask, "assertion": assertion,
                "received_at": int(received * 1000)}

    @staticmethod
    def named(v: View, asker: str, cred: str) -> bool:
        """Whether the askers chain names this device for this asker (asker.pending or asker.confirm), as desk-core
        needs before it takes an ask from it. Chains that cannot be read name nothing."""
        return v.state is not None and v.known_creds.get(cred) == asker

    def held_until(self, received: float) -> float:
        """When a held ask has failed: HELD_LATE_S before desk-core would refuse its assertion as too old (ask_ttl)."""
        return received + self.cfg.ask_ttl_s - HELD_LATE_S

    def release_held(self) -> int:
        """The held asks whose device the askers chain now names go into the queue to desk-core, oldest first, with
        their own received time: on the page they read as any ask sent then. One whose device is cut off stays held
        (a removal on the direct path may yet be cancelled). One still held at held_until has failed: it never reached
        the owner, so its text goes and the page says so. Returns how many went into the queue."""
        rows = self.store.q("SELECT id, asker, cred, ask, assertion, received FROM asks WHERE unnamed=1 "
                            "ORDER BY received")
        if not rows:
            return 0
        v, now, n = self.view(), self.clock(), 0
        changed = {}                     # the devices whose count of held asks this round changed, in order
        for ask_id, asker, cred, ask, assertion, received in rows:
            if self.named(v, asker, cred) and not self.cut_off(v, asker, cred) and now < self.held_until(received):
                with self.store.tx():
                    if self.store.one("SELECT unnamed FROM asks WHERE id=?", (ask_id,)) == (1,):
                        self.store.q("UPDATE asks SET unnamed=0 WHERE id=?", (ask_id,))
                        self.enqueue("ask", self._ask_item(ask_id, asker, json.loads(ask), json.loads(assertion),
                                                           received))
                        n += 1
                        changed[(asker, cred)] = True
            elif now >= self.held_until(received):
                self.fail(ask_id, "not_checked")
                changed[(asker, cred)] = True
        for asker, cred in changed:      # after the asks it sent: desk-core counts them as its own from then on
            with self.store.tx():
                self.enqueue_held(asker, cred)
        return n

    def fail(self, ask_id: str, why: str) -> None:
        """An ask that will never reach the owner: `refused` (desk-core refused it) or `not_checked` (held until too
        late, its device never named). Its text goes at once, and GET /v1/asks says `failed` with this reason."""
        self.store.q("UPDATE asks SET failed=?, unnamed=0, ask=NULL, assertion=NULL WHERE id=? AND delivered=0",
                     (why, ask_id))

    def asks(self, sess: dict) -> list[dict]:
        now = self.clock()
        out = []
        # an answer shows once its slot's re-check let it go (release_due, on the gate's own clock): until then, and
        # for good if that check refused it, the ask reads exactly like any ask not yet answered
        # a device the owner has not confirmed in the chain sees only the asks it sent itself
        mine = "" if (sess["asker"], sess.get("cred")) in self.view().confirmed else " AND cred=?"
        for (ask_id, h, received, close_at, deliver_at, delivered, answer, visible_until, held, unnamed,
             failed) in self.store.q(
                "SELECT id, ask_sha256, received, close_at, deliver_at, delivered, answer, visible_until, "
                "id IN (SELECT ask FROM pending), unnamed, failed FROM asks WHERE asker=?" + mine
                + " ORDER BY received",
                (sess["asker"],) + ((sess.get("cred"),) if mine else ())):
            item = {"id": ask_id, "ask_sha256": h, "received_at": int(received * 1000),
                    "no_answer_after": int((received + self.cfg.ask_ttl_s) * 1000)}
            if delivered and deliver_at <= now and not held:
                item.update(state="answered", answer=json.loads(answer), answered_at=int(deliver_at * 1000),
                            visible_until=int(visible_until * 1000))
            elif failed or (unnamed and now >= self.held_until(received)):
                # never pending: what never reached the owner says so, whether or not release_held has run since
                item.update(state="failed", why=failed or "not_checked")
            elif unnamed:
                item["state"] = "held"
            elif now >= close_at:
                item["state"] = "closed"
            elif now >= received + SENT_FOR_S:
                item["state"] = "waiting"
            else:
                item["state"] = "sent"
            out.append(item)
        return out

    # ── the queue to desk-core ──
    def enqueue(self, kind: str, item: dict) -> None:
        self.store.q("INSERT INTO inbound(kind, item) VALUES(?, ?)", (kind, json.dumps(item)))

    def push_inbound(self) -> int:
        """Send what waits for desk-core, oldest first; stops at the first failure (desk-core down, or answering 5xx).
        An item desk-core refuses outright (a 4xx: one it cannot take, ever) is dropped and logged, so it never holds
        up what waits behind it; an ask so refused has failed, and the page says so. The held asks whose device the
        chain now names join the queue first (release_held)."""
        self.release_held()
        sent = 0
        for seq, kind, item in self.store.q("SELECT seq, kind, item FROM inbound ORDER BY seq LIMIT 50"):
            took = self.core.inbound(json.loads(item))
            if took == "refused":
                log(f"inbound {kind} refused by desk-core: dropped")
            elif took is not True:
                break
            with self.store.tx():
                self.store.q("DELETE FROM inbound WHERE seq=?", (seq,))
                if kind == "ask":
                    self.store.q("UPDATE asks SET queued=0 WHERE id=?", (json.loads(item)["ask_id"],))
                    if took is not True:         # refused outright: it never reached the owner
                        self.fail(json.loads(item)["ask_id"], "refused")
            sent += took is True
        return sent

    def poll_outbound(self, wait_s: float = 25) -> int:
        """desk-core's long poll (PROTOCOL.md §12). Asking for what follows a cursor acknowledges every item up to it,
        and desk-core then deletes them, so the cursor moves past an item only in the transaction that stored it (an
        answer for its slot) or queued its refusal notice; any other item is one that can be applied twice. A crash
        before that commit fetches the item again; one after it never does. A failing database stops the round
        where it is, to fetch the rest again later."""
        if self.waits(self.view()):
            return 0                     # as at a slot: what cannot be checked now is neither sent nor refused
        cursor = self.store.kv("outbound_cursor", "")
        got = self.core.outbound(cursor, wait_s)
        if got is None:
            return 0
        items, new_cursor = got
        for entry in items:
            c = entry.get("cursor") if isinstance(entry, dict) else None
            self._snd.cursor = c if isinstance(c, int) and not isinstance(c, bool) and c >= 0 else None
            item = None
            try:
                try:
                    item = entry.get("item") if isinstance(entry, dict) and set(entry) == {"cursor", "item"} else None
                    if not isinstance(item, dict):
                        raise Refuse("unknown item")
                    self.handle_outbound(item)
                except Refuse as r:
                    if self.waits(self.view()):      # the chains went during the round: it is no refusal of this
                        return 0                     # item, which is fetched again with what follows it
                    log(f"outbound refused: {r.why}")
                    self.notify_refused(item, r)
                except sqlite3.Error:
                    raise
                except Exception as e:                   # one bad item never stops the queue, and desk-core hears of it
                    log(f"outbound item failed: {type(e).__name__}")
                    self.notify_refused(item, Refuse("failed"))
                self._ack_outbound()
            finally:
                self._snd.cursor = None
                self._forget_fetch()
        if isinstance(new_cursor, int) and not isinstance(new_cursor, bool) and new_cursor >= 0:
            self.store.set_kv("outbound_cursor", str(new_cursor))
        return len(items)

    def _forget_fetch(self) -> None:
        """An item the senders' check passed but the gate then refused (or failed to store) never leaves: take its
        record back out of the senders' ledger, or it would count against the person's budget all the same."""
        fetched, self._snd.fetched = getattr(self._snd, "fetched", None), None
        delta = (fetched or {}).get("delta")
        if delta:
            with self.store.tx():
                cur = self.store.kv("sender_ledger")
                if cur:
                    self.store.set_kv("sender_ledger", json.dumps(ledger_unapply(json.loads(cur), delta),
                                                                  sort_keys=True))

    def _ack_outbound(self) -> None:
        """Move the outbound cursor past the item being handled; inside that item's own transaction where it has one."""
        c = getattr(self._snd, "cursor", None)
        if c is not None:
            self.store.set_kv("outbound_cursor", str(c))

    def notify_refused(self, item, r: Refuse) -> None:
        """Tell desk-core that an answer it sent did not leave, and why, so it can send it again with fresh rows or
        put it back to the owner (PROTOCOL.md §12). Over the inbound queue, never to the asker: the ask stays as it
        was on the page, "asking the owner", exactly as for any ask not yet answered. A second copy of an answer already
        stored (desk-core queued it again for a notice it had heard before) is no refusal: that answer still goes."""
        ask = item.get("ask") if isinstance(item, dict) and item.get("type") in ("answer", "auto") else None
        if isinstance(ask, str) and 0 < len(ask) <= 64:
            c = P.item_commitment(item)
            with self.store.tx():
                if r.why != "answered" or c is None or self._stored(ask) != c:
                    self.enqueue("refused", {"type": "refused", "ask": ask, "C": c, "code": notice_code(r)})
                self._ack_outbound()

    def _stored(self, ask_id: str) -> str | None:
        """The commitment of the answer stored for an ask, or gone out for it."""
        row = self.store.one("SELECT answer FROM asks WHERE id=? AND delivered=1", (ask_id,))
        answer = json.loads(row[0]) if row and row[0] else {}
        return P.item_commitment({"type": "auto", "bind": answer["bind"]}) if answer.get("auto") else answer.get("C")

    def handle_outbound(self, item: dict) -> None:
        kind = (item or {}).get("type")
        if kind == "answer":
            self.accept_answer(item)
        elif kind == "auto":
            self.accept_auto(item)
        elif kind == "close":
            # the owner's Deny, Later or a hold: drop the question's text; the page still sees "waiting" until the
            # gate's own close, so a "no" looks the same as every other outcome (§7.2)
            self.store.q("UPDATE asks SET ask=NULL, assertion=NULL WHERE id=?", (item.get("ask"),))
        elif kind == "nonce":
            self.relay_nonce(item.get("signed"))
        elif kind == "narrow":
            self.narrow(item.get("signed"), forward=False)
        elif kind == "withdraw":
            self._withdraw(item)
        else:
            raise Refuse("unknown item")

    # ── the direct narrowing path (§8.2) ──
    def _verify_owner(self, signed, ops: frozenset | None = None, v: View | None = None) -> list[tuple[dict, dict]]:
        """An approver-signed envelope {env, leaves, sig}: each leaf checked against a key valid at this reader's
        current approvers head and not revoked on the narrowing path. Returns [(leaf item, page form)]. While no
        set-up can be read (a start-over puts the chains aside) it is "busy", which the app posts again."""
        v = v or self.view()
        if v.state is None:
            raise Refuse("busy")
        if not isinstance(signed, dict):
            raise Refuse("unsigned")
        env, leaves, sig = signed.get("env"), signed.get("leaves"), signed.get("sig")
        try:
            P.check_env(env)
        except P.ProtoError as e:
            raise Refuse("envelope") from e
        if env["op"] in P.DECIDE_OPS:                    # a change signed in a batch of decisions is no change (§3)
            raise Refuse("op")
        if not isinstance(leaves, list) or not leaves or len(leaves) > 16:
            raise Refuse("envelope")
        key = env["key"]
        # a suspended device (its revocation waiting, in the chain or on this path) still signs what only narrows
        narrowing = all(isinstance(it, dict) and isinstance(it.get("leaf"), dict)
                        and it["leaf"].get("op") in CH.SUSPENDED_MAY for it in leaves)
        if not v.state.key_valid(key, narrowing=narrowing) or key in self.narrow_revoked_keys() or \
                (key in self.narrow_suspended_keys() and not narrowing):
            raise Refuse("key")
        pub = v.state.approvers[key].pub
        out = []
        for it in leaves:
            if not isinstance(it, dict):
                raise Refuse("envelope")
            leaf = it.get("leaf")
            if not isinstance(leaf, dict) or leaf.get("t") != "change" or (ops and leaf.get("op") not in ops) \
                    or not isinstance(leaf.get("body"), dict):
                raise Refuse("op")
            if not P.verify_leaf(env, leaf, it.get("index"), it.get("path"), sig, pub):
                raise Refuse("signature")
            out.append((it, page_form(env, leaf, it["index"], it["path"], sig)))
        return out

    def narrow(self, signed, forward: bool = True) -> int:
        # the owner's signature first, nothing read for a post nobody signed; then the set-up it is kept under, and
        # the signature checked again under that very one (a start-over between the two reads is refused there)
        self._verify_owner(signed, NARROW_OPS)
        n, under = 0, self.view()
        for it, page in self._verify_owner(signed, NARROW_OPS, under):
            leaf = it["leaf"]
            if leaf["op"] == "auto_switch.set" and leaf["body"].get("on") is not False:
                raise Refuse("widens")                 # only "off" travels on the narrowing path
            if leaf["op"] == "heads.min" and not _is_heads(leaf["body"].get("heads")):
                raise Refuse("heads")                  # kept, it would be a floor nobody can read
            effective = None
            if leaf["op"] == "approver.revoke":
                # the approvers chain's rules, on this reader's clock (chains.approver_rule): refused as the chain
                # would refuse it; a recovery-key revocation that waits suspends its target here at once, and
                # revokes nothing until the chain says so
                try:
                    rule = CH.approver_rule(under.state, signed["env"]["key"], "approver.revoke", leaf["body"],
                                            signed["env"]["ts"], now_ms=int(self.clock() * 1000))
                except CH.ApproverRefused as e:
                    raise Refuse(e.code) from e
                if not rule["at_once"]:
                    effective = rule["effective_ms"]
            row = (P.leaf_hash(leaf).hex(), leaf["op"], json.dumps(leaf["body"]), json.dumps(page), self.clock(),
                   signed["env"]["ts"], effective, signed["env"]["heads"]["release"], json.dumps(signed["env"]["heads"]),
                   self._genesis(under))
            if leaf["op"] == "asks.undo" and isinstance(leaf["body"].get("ask"), str):
                self._undo(leaf["body"]["ask"], row)
            else:
                self._keep(row)
            n += 1
        if n:
            v = self.view()
            if v.state is not None:
                self.drop_cut_off_push(v)
        if forward and n:
            self.enqueue("narrow", {"type": "narrow", "signed": signed})
        return n

    def _keep(self, row: tuple) -> bool:
        """Keep a narrowing, once however often it is posted; whether it is new here."""
        with self.store.tx():
            new = self.store.one("SELECT 1 FROM narrow WHERE hash=? AND " + OURS, (row[0], row[-1])) is None
            if new:
                self.store.q("INSERT INTO narrow(hash, op, body, page, at, ts, effective, release, heads, genesis) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?)", row)
        return new

    def _undo(self, ask_id: str, kept: tuple) -> None:
        """Keep an undo, and take back what it stops. An answer that has not left (`pending`: no page shows it, also when its slot has come and its check has
        not) never does: it is taken back as a refusal at the slot would be (its answer, its ledger row and the
        senders' record of it), and desk-core is told, or neither. Under the slot's lock, so an answer is either
        released or taken back, and desk-core hears exactly one of the two. Nothing pending: the answer has gone (`sent`
        says so), or is still to be fetched and refused.

        An undo names the ask, not the answer, and a device whose logs are behind signs it at an old head. So when it
        first arrives it takes back the answer held here whatever that head says, unless the chain has this very undo
        and the answer was signed with it in sight (a late copy). What was taken back never leaves again: it is kept
        by its commitment, in the same transaction, so a crash in between leaves the undo to come again as new."""
        v = self.view()
        with self._slot_lock, self.store.tx():
            new = self._keep(kept)
            row = self.store.one("SELECT item, ctx FROM pending WHERE ask=?", (ask_id,))
            if row is None:
                return
            item = json.loads(row[0])
            if not self.undone(item, v) and not (new and kept[0] not in self._undos_in_chain(ask_id, v)):
                return
            c = P.item_commitment(item)
            self._take_back(ask_id, json.loads(row[1]))
            self.store.q("INSERT OR IGNORE INTO taken(ask, c) VALUES(?,?)", (ask_id, c))
            self.enqueue("undone", {"type": "undone", "ask": ask_id, "C": c})

    def _withdraw(self, item: dict) -> None:
        """desk-core's {type: "withdraw", ask, C}: the day signer has flagged a day that the stored answer `C` tells, and
        the owner signed it without that line. Taken back as an undo takes it back, and desk-core hears the refusal
        `gate_withdrawn`. One that has gone, or is not the answer named, stays as it is."""
        if set(item) != {"type", "ask", "C"} or not isinstance(item["ask"], str) or not isinstance(item["C"], str):
            raise Refuse("unknown item")
        with self._slot_lock, self.store.tx():
            row = self.store.one("SELECT item, ctx FROM pending WHERE ask=?", (item["ask"],))
            if row is None or P.item_commitment(json.loads(row[0])) != item["C"]:
                return
            self._take_back(item["ask"], json.loads(row[1]))
            self.enqueue("refused", {"type": "refused", "ask": item["ask"], "C": item["C"], "code": "gate_withdrawn"})

    @staticmethod
    def _undos_in_chain(ask_id: str, v: View) -> set:
        return {P.leaf_hash(r.leaf).hex() for r in v.state.records["release"]
                if r.op == "asks.undo" and not r.in_batch and r.body.get("ask") == ask_id}

    def undone(self, item: dict, v: View) -> bool:
        """Whether the owner took this item's ask back (PROTOCOL.md §4). An automatic answer, which no one signs per
        ask: for good. A decision: if it was taken back here once, or unless he signed it with the newest undo in
        sight, by its release head's place in the chain. An undo so far only on the direct path has no place yet, and
        stops every decision until the chain has it, or a newer undo of the ask than the release head it was signed
        at: then it is a second copy desk-core refused (two taps, two devices), and that newer one counts. A head the
        chain does not have tells nothing, and the copy counts on."""
        ask_id = item.get("ask")
        if self.store.one("SELECT 1 FROM taken WHERE ask=? AND c=?", (ask_id, P.item_commitment(item))) is not None:
            return True
        direct = [n for n in self.narrowings("asks.undo") if n["body"].get("ask") == ask_id]
        in_chain = self._undos_in_chain(ask_id, v)
        if not direct and not in_chain:
            return False
        newest, at = CH.undo_seq(v.state, ask_id), v.state.positions["release"]
        waiting = any(n["hash"] not in in_chain and at.get(n["release"], newest) >= newest for n in direct)
        env = (item.get("decision") or {}).get("env") if item.get("type") == "answer" else None
        return waiting or not isinstance(env, dict) or not CH.decided_after_undo(v.state, env, ask_id)

    def standing(self, v: View) -> Standing:
        """A device removed on the direct path undoes nothing while the chain does not have its removal (PROTOCOL.md
        §12). If it signed anything after it (signed_on), in any chain this reader mounts, everything waits: the one
        rule, whatever it signed. A lift.stop it signed then takes nothing back, its own removal least of all. Once
        the chain has the removal the chains' own rules apply, and nothing waits for it here. Read from the chains and
        the narrowings kept, never remembered, so a restart or another order of arrival changes nothing."""
        with self.store.lock:
            fp = (self._genesis(v),)
            kept = self.store.one("SELECT COUNT(*) FROM narrow WHERE op='approver.revoke' AND " + OURS, fp)[0]
            was = self._standing
            if was[0] is v and was[1] == kept:
                return was[2]
            rows = self.store.q("SELECT hash, body, page, effective, heads FROM narrow WHERE op='approver.revoke' "
                                "AND " + OURS, fp)
        st, open_ = v.state, {}                                  # open: kept here, and not in the chain yet
        for h, body, page, effective, heads in rows if st is not None else ():
            n = {"body": json.loads(body), "heads_approvers": json.loads(page).get("heads_approvers"),
                 "key": json.loads(body).get("key"), "waits": effective is not None,
                 "heads": json.loads(heads) if heads else None}
            a = st.approvers.get(n["key"])
            if a is None or a.revoked_at is not None or \
                    (n["waits"] and (st.suspended(n["key"]) or self._cancelled(n, st))):
                continue                                         # the chain has it, or took it back
            open_[h] = signed_on(n, st)
        lifted: set = set()
        for seq, signer, named in v.lifts:                       # in the chain's order: one taken back here frees the next
            if not any(h not in lifted and signer in keys and seq > after["release"]
                       for h, (after, keys, _) in open_.items()):
                lifted.add(named)
        still = [x for h, x in open_.items() if h not in lifted]
        late = [rec for _, _, recs in still for rec in recs]
        out = Standing(frozenset(lifted), bool(late) or any(min(after.values()) < 0 for after, _, _ in still),
                       frozenset(x for rec in late if rec.chain == "askers"
                                 for x in (rec.leaf["obj"], rec.body.get("asker")) if isinstance(x, str)))
        self._standing = (v, kept, out)
        return out

    def waits(self, v: View) -> bool:
        """Nothing goes out and nothing is refused: the chains cannot be told right now, or a removed device signed on
        (standing)."""
        return v.state is None or not v.marks_ok or self.standing(v).held

    def narrowings(self, op: str | None = None) -> list[dict]:
        v = self.view()
        lifted = self.standing(v).lifted
        rows = self.store.q("SELECT hash, op, body, page, ts, at, effective, release FROM narrow WHERE " + OURS
                            + (" AND op=?" if op else ""), (self._genesis(v), *((op,) if op else ())))
        return [{"hash": h, "op": o, "body": json.loads(b), "heads_approvers": json.loads(p).get("heads_approvers"),
                 "ts": ts, "at": at, "effective": e, "release": r}
                for h, o, b, p, ts, at, e, r in rows if h not in lifted]

    def narrow_revoked_keys(self) -> set:
        """Approver keys revoked at once on the narrowing path."""
        return {n["body"].get("key") for n in self.narrowings("approver.revoke") if n["effective"] is None}

    def narrow_suspended_keys(self) -> set:
        """Approver keys whose revocation on the narrowing path waits (a recovery-key revocation of a seasoned device,
        chains.approver_rule): suspended, so they sign nothing that leaves, until the chain revokes them, cancels the
        revocation, or a lift.stop lifts it. The cancel lifts every copy signed before it, by the approvers head each
        names: desk-core may refuse one the app had already posted here, which then signs another, so this path can
        hold one the chain never had. A revocation signed with the cancel in sight suspends again."""
        st = self.view().state
        return {n["body"].get("key") for n in self.narrowings("approver.revoke") if n["effective"] is not None
                and not self._cancelled(n, st)}

    @staticmethod
    def _cancelled(n: dict, st) -> bool:
        at = st.positions["approvers"].get(n["heads_approvers"]) if st is not None else None
        return at is not None and any(r["target"] == n["body"].get("key") and r["cancelled"] is not None
                                      and r["cancelled"] > at for r in st.pending_revocations)

    def narrowed_out(self, asker: str, cred: str, registered: float | None = None) -> bool:
        """A revoke on the direct path holds until the chain says otherwise. One of the whole asker ends when the owner
        signs a re-invite of that asker after it (as fold() lets the chain's own revoke go), and then only for a
        device registered after the revoke arrived (`registered`, on the gate's clock; a new one is registered now):
        the devices it cut off stay cut off. One of a device always holds."""
        invited = self.view().invited_at.get(asker)
        if registered is None:
            row = self.store.one("SELECT at FROM creds WHERE cred=? AND asker=?", (cred, asker))
            registered = row[0] if row else self.clock()
        for n in self.narrowings("asker.revoke"):
            if n["body"].get("asker") != asker or n["body"].get("cred_sha256") not in (None, cred):
                continue
            if n["body"].get("cred_sha256") is None and n["ts"] is not None and invited is not None \
                    and invited > n["ts"] and registered > n["at"]:
                continue
            return True
        return False

    # ── the confirmation nonce (§9.1 point 5) ──
    def relay_nonce(self, signed) -> None:
        for it, page in self._verify_owner(signed, frozenset({"asker.nonce"})):
            b = it["leaf"]["body"]
            if not isinstance(b.get("asker"), str) or not isinstance(b.get("cred_sha256"), str) \
                    or not isinstance(b.get("nonce"), str):
                raise Refuse("nonce")
            self.store.q("INSERT OR REPLACE INTO nonces(cred, asker, page, at) VALUES(?,?,?,?)",
                         (b["cred_sha256"], b["asker"], json.dumps(page), self.clock()))
            self.notify(b["asker"], cred=b["cred_sha256"])

    def nonce_for(self, sess: dict) -> dict | None:
        """The owner's signed nonce for this device: relayed (outbound, or posted by the app), or as the askers
        chain holds it, and null once the chain confirms the device (CIRCLES.md §14.2). The page checks the signature
        itself."""
        if (sess["asker"], sess["cred"]) in self.view().confirmed:
            return None
        row = self.store.one("SELECT page FROM nonces WHERE cred=? AND asker=?", (sess["cred"], sess["asker"]))
        if row:
            return json.loads(row[0])
        asker, page = self.view().nonces.get(sess["cred"], (None, None))
        return page if asker == sess["asker"] else None

    # ── answers: checked, then delivered at a slot ──
    def _open_ask(self, item: dict) -> tuple:
        """The ask an outbound item answers, still open and undelivered, and the chains as this reader verified them."""
        ask_id = item.get("ask")
        row = self.store.one("SELECT asker, cred, ask_sha256, received, close_at, delivered FROM asks WHERE id=?",
                             (ask_id,)) if isinstance(ask_id, str) else None
        if row is None:
            raise Refuse("unknown ask")
        asker, cred, ask_h, received, close_at, delivered = row
        if delivered:
            raise Refuse("answered")
        if self.clock() >= close_at:
            raise Refuse("closed")
        v = self.view()
        if self.waits(v):
            raise Refuse("chains")
        return ask_id, asker, cred, ask_h, received, v

    def _senders_check(self, item: dict, v: View, now: float, recheck: dict | None = None):
        """The senders' check. At a fetch, `module_sender` leaves its inputs and what it recorded in `self._snd.fetched`
        for `_deliver` to keep. At the slot (`recheck`, those kept inputs) it runs again on the chains as they are
        then and the slot's clock, but with the signer heads, asks and its own ledger as at the fetch, and the gate's
        ledger without this answer, so it is checked as it was then, never as a replay of itself."""
        if self.sender is None:
            raise Refuse("no sender check")
        ledger = [{"ask": a, "person": p, "dates": json.loads(d), "released_days": n, "at": t}
                  for a, p, d, n, t in self.store.q("SELECT ask, person, dates, released_days, at FROM ledger "
                                                    "WHERE ask IS NOT ?", (item.get("ask") if recheck is not None else None,))]
        self._snd.recheck, self._snd.fetched = recheck, None
        try:
            res = self.sender(item, v.state, ledger, int(now * 1000))
        except Exception as e:
            raise Refuse(f"sender: {type(e).__name__}", by="sender", code="error") from e
        finally:
            self._snd.recheck = None
        if not _passed(res):
            code = _field(res, "code")
            raise Refuse("sender refused", by="sender", code=code if isinstance(code, str) else "refused")
        return res

    def accept_answer(self, item: dict) -> None:
        ask_id, asker, cred, ask_h, _, v = self._open_ask(item)
        now = self.clock()
        page, text = self.check_gate_side(item, v, asker, cred, ask_h)
        res = self._senders_check(item, v, now)
        if _field(res, "auto") is True:
            raise Refuse("sender took a decision for an automatic answer")
        rendered = _field(res, "body")
        if text is None:
            text = rendered
        elif rendered is not None and rendered != text:
            raise Refuse("sender rendered another body")
        # what leaves is bound by the owner's signature, whoever rendered it
        if not isinstance(text, str) or body_sha256(text) != page["leaf"].get("body_sha256"):
            raise Refuse("body hash")
        # the owner chose to send at once: no delivery slot, the next release_due lets it go
        self._deliver(item, v, asker, now, now, {**page, "body": {"text": text}}, kind="answer")

    def accept_auto(self, item: dict) -> None:
        """Phase 3 (§7.2, §19): an answer no one signed per ask. It leaves only at a digest's release moment, after the
        gate's own narrowing checks and the senders' check of its whole envelope (frontdesk/sender.py `check_auto`),
        and the page gets that envelope to verify itself: the owner's switches, the signed parse, rows and flag."""
        ask_id, asker, cred, ask_h, received, v = self._open_ask(item)
        now = self.clock()
        self.check_narrowed(item, v, asker, cred)
        switches = self.auto_switches(item, v)
        moment = self.release_moment(item, received, now)
        self.check_heads_min(item, v)
        row = self.store.one("SELECT ask FROM asks WHERE id=?", (ask_id,))
        asked = json.loads(row[0]) if row and row[0] else {}
        meta = {"lang": asked.get("lang"), "tz": asked.get("tz")}
        self.check_bind(item, v, asker, cred, ask_h, received, meta)
        res = self._senders_check(item, v, now)
        if _field(res, "auto") is not True:
            raise Refuse("sender did not check an automatic answer")
        text = self._auto_text(item, res)
        answer = {"auto": True, "ask_sha256": ask_h, "body": {"text": text}, "switches": switches,
                  "parse": _signed_part(item.get("parse")), "flag": _signed_part(item.get("flag")),
                  # Suslik's written answer reaches the page as his own words do: the text, never a row it was
                  # written from (a day, a trip, a quote or a part of his the answer may not even use)
                  "rows": [] if item.get("draft") is not None else [_signed_part(r) for r in item.get("rows") or []],
                  "bind": _signed_part(item.get("bind")),
                  "cosig": {"sig": item["cosig"].get("sig"), "by": item["cosig"].get("by")}}
        if item.get("draft") is not None:       # Suslik's written answer: the page checks it is his for this ask
            answer["draft"] = _signed_part(item["draft"])
        self._deliver(item, v, asker, now, moment, answer, pin=int(moment * 1000), kind="auto", meta=meta)

    def _auto_text(self, item: dict, res) -> str:
        """The senders' rendering, which must be the text desk-core and the day signer bound (`body_sha256`)."""
        text = _field(res, "body")
        if not isinstance(text, str) or not text:
            raise Refuse("no body")
        if P.dhash({"text": text}) != item["bind"]["obj"]["body_sha256"]:
            raise Refuse("bind")
        return text

    def check_bind(self, item: dict, v: View, asker: str, cred: str, ask_h: str, received: float, meta: dict) -> None:
        """PROTOCOL.md §12: desk-core's `bind` and the day signer's `cosig` over one obj that names this ask, this
        asker and the text; the signed parse names the same asker, key and the ask's own lang and tz. desk-gate only
        relays them; it checks them so that an item the page would refuse never takes a slot."""
        b, c = item.get("bind"), item.get("cosig")
        if not isinstance(b, dict) or set(b) != {"obj", "sig", "by"} or b["by"] != BIND_SIGNER \
                or not isinstance(c, dict) or set(c) != {"sig", "by"} or c["by"] != AUTO_COSIGNER:
            raise Refuse("bind")
        o = b["obj"]
        if not isinstance(o, dict) or set(o) != P.BIND_FIELDS or o.get("v") != 1 or o.get("k") != "auto":
            raise Refuse("bind")
        for signer, sig in ((BIND_SIGNER, b["sig"]), (AUTO_COSIGNER, c["sig"])):
            pub = v.state.components.get(signer)
            if not pub or not isinstance(sig, str) or not P.component_verify(pub, signer, BIND_KIND, o, sig):
                raise Refuse("bind")
        to = o.get("to")
        slot = item.get("slot_at")
        if o.get("ask") != item.get("ask") or o.get("ask_sha256") != ask_h or not isinstance(to, dict) \
                or to.get("channel") != "link" or to.get("asker") != asker \
                or not isinstance(o.get("body_sha256"), str) or not isinstance(o.get("at"), int) \
                or isinstance(o.get("at"), bool) or not isinstance(slot, int) \
                or not int(received * 1000) <= o["at"] <= slot:
            raise Refuse("bind")
        parse = (item.get("parse") or {}).get("obj") if isinstance(item.get("parse"), dict) else None
        if not isinstance(parse, dict) or parse.get("asker") != asker or parse.get("cred_sha256") != cred \
                or parse.get("ask_lang") != meta.get("lang") or parse.get("ask_tz") != meta.get("tz"):
            raise Refuse("bind")

    def _deliver(self, item: dict, v: View, asker: str, now: float, deliver_at: float, answer: dict,
                 pin: int | None = None, kind: str = "answer", meta: dict | None = None) -> None:
        """Store the answer for its slot, with what its re-check there needs (release_due): the item, the senders'
        inputs and record at this fetch, and the ask's own lang and tz (its text is gone by then)."""
        ask_id = item["ask"]
        # an ask closes on the gate's clock unless a verified answer went first (§7.1 step 11): one whose slot or
        # moment falls at or after its close would show "answered" after the page already showed "closed"
        if deliver_at >= self.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]:
            raise Refuse("closed")
        ctx = dict(getattr(self._snd, "fetched", None) or {})
        self._snd.fetched = None
        if meta is not None:
            ctx["meta"] = meta
        dates = released_dates(item.get("rows"))
        receipt = {"v": 1, "k": "receipt", "ask": ask_id, "person": v.persons.get(asker, ""), "asker": asker,
                   "released_days": len(dates), "at": int(now * 1000)}
        signed_receipt = {"obj": receipt, "sig": P.component_sign(self.key, READER, "receipt", receipt), "by": READER}
        with self.store.tx():                   # the answer, its ledger row, its slot and the outbound cursor: together
            self._ack_outbound()
            if pin is not None:
                self.store.q("INSERT OR IGNORE INTO moments(at) VALUES(?)", (pin,))
            # one answer per ask: a second fetch of it that passed _open_ask at the same time stores nothing
            if not self.store.q("UPDATE asks SET delivered=1, deliver_at=?, answer=?, visible_until=?, ask=NULL, "
                                "assertion=NULL WHERE id=? AND delivered=0 RETURNING id",
                                (deliver_at, json.dumps(answer), deliver_at + VISIBLE_S, ask_id)):
                raise Refuse("answered")
            self.store.q("INSERT INTO ledger(ask, person, asker, dates, released_days, at, receipt) "
                         "VALUES(?,?,?,?,?,?,?)", (ask_id, receipt["person"], asker, json.dumps(dates), len(dates),
                                                    now, json.dumps(signed_receipt)))
            self.store.q("INSERT OR REPLACE INTO pending(ask, kind, item, ctx) VALUES(?,?,?,?)",
                         (ask_id, kind, json.dumps(item), json.dumps(ctx)))
            # the one time the owner is shown: this gate drew it, desk-core only repeats it
            self.enqueue("slot", {"type": "slot", "ask": ask_id, "C": P.item_commitment(item),
                                  "slot_at": int(deliver_at * 1000)})

    # ── the slot: everything checked again, on the chains as they are then ──
    def release_due(self) -> int:
        """Every stored answer whose slot (or release moment) has come is checked again before anyone sees it: the
        gate's own checks (stop.all, a revoked asker, device or approver key, a switch turned off, undo, heads.min)
        and the senders' check, against the chains now and the slot's clock, so slices past their `not_after` (home
        midnight) are stale. One that passes is released; one that does not is taken back as if it had never been
        fetched (its answer, its ledger row and the senders' record of it, in one transaction), and desk-core gets the
        refusal notice. To the asker it stays an ask not yet answered. Runs on the gate's clock and right after an
        outbound round that took items, never on a page's request, so no request takes longer for what happens at a
        slot."""
        with self._slot_lock:
            return self._release_due()

    def _release_due(self) -> int:
        now = self.clock()
        n = 0
        for ask_id, kind, item_s, ctx_s in self.store.q(
                "SELECT p.ask, p.kind, p.item, p.ctx FROM pending p JOIN asks a ON a.id = p.ask "
                "WHERE a.delivered=1 AND a.deliver_at<=? ORDER BY a.deliver_at", (now,)):
            item, ctx = json.loads(item_s), json.loads(ctx_s)
            v = self.view()
            if self.waits(v):
                break                    # the chains cannot be told right now: nothing goes out, nothing is refused
            try:
                self._recheck(kind, item, ctx, now, v)
            except Refuse as r:
                log(f"refused at the slot: {r.why} ({notice_code(r)})")
                with self.store.tx():            # taken back and desk-core told, or neither
                    self._take_back(ask_id, ctx)
                    self.notify_refused(item, r)
                continue
            with self.store.tx():                # released, and desk-core told it went (it then drops the question)
                self.store.q("DELETE FROM pending WHERE ask=?", (ask_id,))
                self.enqueue("sent", {"type": "sent", "ask": ask_id, "C": P.item_commitment(item)})
            n += 1
        return n

    def _recheck(self, kind: str, item: dict, ctx: dict, now: float, v: View) -> None:
        row = self.store.one("SELECT asker, cred, ask_sha256, close_at FROM asks WHERE id=?", (item.get("ask"),))
        if row is None:
            raise Refuse("unknown ask")
        asker, cred, ask_h, close_at = row
        if now >= close_at:                      # a slot run late: the page has shown "closed" since close_at
            raise Refuse("closed")
        if kind == "auto":
            self.check_narrowed(item, v, asker, cred)
            self.auto_switches(item, v)
            self.check_heads_min(item, v)
            received = self.store.one("SELECT received FROM asks WHERE id=?", (item.get("ask"),))[0]
            self.check_bind(item, v, asker, cred, ask_h, received, ctx.get("meta") or {})
            self._auto_text(item, self._senders_check(item, v, now, recheck=ctx))
            return
        self.check_gate_side(item, v, asker, cred, ask_h)
        self._senders_check(item, v, now, recheck=ctx)

    def _take_back(self, ask_id: str, ctx: dict) -> None:
        kept = (ctx.get("asks") or {}).get(ask_id) or {}    # the text and its signed time, for the decision sent again
        asked, ts = kept.get("ask"), kept.get("asked_at")
        with self.store.tx():
            self.store.q("UPDATE asks SET delivered=0, deliver_at=NULL, answer=NULL, visible_until=NULL, "
                         "ask=COALESCE(ask, ?), assertion=COALESCE(assertion, ?) WHERE id=?",
                         (json.dumps(asked) if asked else None, json.dumps({"ts": ts}) if ts else None, ask_id))
            self.store.q("DELETE FROM ledger WHERE ask=?", (ask_id,))
            self.store.q("DELETE FROM pending WHERE ask=?", (ask_id,))
            delta = ctx.get("delta")
            if delta and self.store.kv("sender_ledger"):
                self.store.set_kv("sender_ledger", json.dumps(ledger_unapply(
                    json.loads(self.store.kv("sender_ledger")), delta), sort_keys=True))

    def check_gate_side(self, item: dict, v: View, asker: str, cred: str, ask_h: str) -> dict:
        """The gate's own checks, before the senders' check: the direct narrowing path and the recipient."""
        self.check_narrowed(item, v, asker, cred)
        dec = item.get("decision")
        if not isinstance(dec, dict) or not isinstance(dec.get("page"), dict) or not isinstance(dec.get("sender"), dict):
            raise Refuse("no envelope")
        env, sig = dec.get("env"), dec.get("sig")
        try:
            P.check_env(env)
        except P.ProtoError as e:
            raise Refuse("envelope") from e
        if env["op"] not in P.DECIDE_OPS:                # a batch of cards, or one card with its change leaves
            raise Refuse("op")
        key = env["key"]
        if not v.state.key_valid(key) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():
            raise Refuse("key")                        # valid at the gate's *current* approvers head (§7.1 step 9)
        if env["heads"]["approvers"] not in v.state.positions["approvers"]:
            raise Refuse("head")
        pub = v.state.approvers[key].pub
        pl, sl = dec["page"].get("leaf"), dec["sender"].get("leaf")
        if not isinstance(pl, dict) or not isinstance(sl, dict) or pl.get("t") != "decision.page" \
                or sl.get("t") != "decision.sender":
            raise Refuse("leaves")
        for part in (dec["page"], dec["sender"]):
            if not P.verify_leaf(env, part["leaf"], part.get("index"), part.get("path"), sig, pub):
                raise Refuse("signature")
        if sl.get("page_leaf") != P.leaf_hash(pl).hex() or sl.get("ask") != item.get("ask"):
            raise Refuse("leaves")
        # the page leaf is exactly PROTOCOL §3's and names this ask by its id: an answer the owner signed for one ask
        # is never shown under a later ask of the same text (the #131 review's M3)
        if set(pl) != P.PAGE_KEYS or pl.get("ask") != item.get("ask"):
            raise Refuse("leaves")
        if pl.get("ask_sha256") != ask_h or sl.get("ask_sha256") != ask_h:
            raise Refuse("ask hash")
        to = pl.get("to") or {}
        if to.get("channel") != "link" or to.get("asker") != asker or to.get("person") != v.persons.get(asker) \
                or sl.get("to") != pl.get("to"):
            raise Refuse("recipient")
        if pl.get("heads_approvers") != env["heads"]["approvers"]:
            raise Refuse("leaves")
        # an owner body travels in its signed leaf. A template body is the senders' check's own rendering from the
        # signed rows (accept_answer); a copy desk-core may send beside it must be that same text
        if sl.get("body_sha256") != pl.get("body_sha256"):
            raise Refuse("body hash")
        text = (sl.get("body") or {}).get("text") if sl.get("kind") == "owner" else (item.get("body") or {}).get("text")
        self.check_heads_min(item, v)
        return page_form(env, pl, dec["page"]["index"], dec["page"]["path"], sig), text

    def check_narrowed(self, item: dict, v: View, asker: str, cred: str) -> None:
        """What the direct narrowing path and the askers chain stop: everything, this device or asker, this ask."""
        if any(n["body"].get("on") is not False for n in self.narrowings("stop.all")):
            raise Refuse("stop.all")
        if self.cut_off(v, asker, cred):
            raise Refuse("revoked")
        if asker in v.suspended_askers:
            raise Refuse("suspended")
        if self.undone(item, v):
            raise Refuse("undone")

    def auto_switches(self, item: dict, v: View) -> list[dict]:
        """The owner's `auto_switch.set` records the item names: each in this reader's release chain, on, the newest for
        its circle and intent, all for one circle, and not switched off on the direct path. Their page forms go to the
        page, which verifies them itself."""
        named = item.get("switches")
        if not isinstance(named, list) or not named or len(named) > 8 or not all(isinstance(h, str) for h in named):
            raise Refuse("auto_off")
        newest = {}
        for rec in v.state.records["release"]:
            if rec.op == "auto_switch.set" and not rec.in_batch:
                newest[(rec.body.get("circle"), rec.body.get("intent"))] = rec
        off = {(n["body"].get("circle"), n["body"].get("intent")) for n in self.narrowings("auto_switch.set")
               if n["body"].get("on") is False}
        out, circles = [], set()
        for h in dict.fromkeys(named):
            seq = v.state.positions["release"].get(h)
            rec = v.state.records["release"][seq - 1] if seq else None
            if rec is None or rec.op != "auto_switch.set" or rec.body.get("on") is not True:
                raise Refuse("auto_off")
            key = (rec.body.get("circle"), rec.body.get("intent"))
            if newest.get(key) is not rec or key in off:
                raise Refuse("auto_off")
            circles.add(key[0])
            out.append(page_form(rec.env, rec.leaf, rec.index, rec.path, rec.sig))
        if len(circles) != 1:
            raise Refuse("auto_off")
        return out

    def release_moment(self, item: dict, received: float, now: float) -> float:
        """The digest release moment desk-core names, taken only within the gate's bounds (see RELEASE_LATE_S)."""
        at = item.get("slot_at")
        if not isinstance(at, int) or isinstance(at, bool) or at % 60_000:
            raise Refuse("not a release moment")
        t = at / 1000
        if not now - RELEASE_LATE_S <= t <= now + RELEASE_AHEAD_S:
            raise Refuse("not a release moment")
        if t < received + MIN_AFTER_ASK_S:
            raise Refuse("too soon after the ask")
        recent = {m for (m,) in self.store.q("SELECT at FROM moments WHERE at > ?", (at - 86_400_000,))
                  if m < at + 86_400_000}
        if at not in recent and len(recent) >= MAX_MOMENTS_PER_DAY:
            raise Refuse("too many release moments")
        return t

    def check_heads_min(self, item: dict, v: View) -> None:
        """Slices computed from heads older than a minimum-heads record on the direct path are refused, and while the
        chain lacks a record such a one names, everything is (§8.2). The owner's own text and a refusal are computed
        from no slice: desk-core sends no manifest with them, and only the chain is asked. Any other answer needs one,
        so leaving it out gains nothing."""
        mins = [m for n in self.narrowings("heads.min") if _is_heads(m := n["body"].get("heads"))]
        wants = [(c, m[c]) for m in mins for c in GATE_CHAINS if c in m]
        if any(head not in v.state.positions[c] for c, head in wants):
            raise Refuse("heads.min ahead of the chain")
        objs = [(r or {}).get("obj") or {} for r in (item.get("rows") or [])]
        sender = ((item.get("decision") or {}).get("sender") or {}).get("leaf") or {}
        no_slice = item.get("type") == "answer" and sender.get("kind") in ("owner", "refusal")
        if item.get("manifest") is not None or not no_slice:
            objs.append(((item.get("manifest") or {}).get("obj")) or {})
        for obj in objs:
            heads = obj.get("heads") or {}
            pos = v.state.positions
            if any(pos[c].get(heads.get(c), -1) < pos[c][head] for c, head in wants):
                raise Refuse("heads.min")

    def module_sender(self, item: dict, st: CH.State, ledger_rows: list, now_ms: int):
        """frontdesk/sender.py's check_outbound with the state it wants: the fold of the chains this reader verified,
        the newest signed heads of the two signers (days-head/ and release-head/), this channel, and the asks as the
        gate received them. Its own ledger is kept beside the gate's, and records an outcome only when it passed."""
        recheck = getattr(self._snd, "recheck", None)
        if recheck is not None:                   # at the slot: the inputs as they were at the fetch
            return self._module_sender(item, st, now_ms, recheck)
        # the ledger is read, checked against and written back as one step: a take-back (the slot's, on the clock
        # thread, or an undo) waits for it, so its un-count is never overwritten by this fetch's earlier copy
        with self.store.lock:
            return self._module_sender(item, st, now_ms, None)

    def _module_sender(self, item: dict, st: CH.State, now_ms: int, recheck: dict | None):
        if recheck is not None:
            asks, heads, before = recheck.get("asks") or {}, recheck.get("heads") or {}, recheck.get("ledger") or ""
        else:
            asks = {}
            for ask_id, asker, cred, ask, assertion, received in self.store.q(
                    "SELECT id, asker, cred, ask, assertion, received FROM asks WHERE id=?", (item.get("ask"),)):
                asks[ask_id] = {"asker": asker, "cred": cred, "ask": json.loads(ask) if ask else None,
                                "asked_at": json.loads(assertion)["ts"] if assertion else None,
                                "received_at": int(received * 1000)}
            heads, before = self.signed_heads(), self.store.kv("sender_ledger", "")
        # only the chains this reader verified can be compared (it never mounts `changes`)
        state = SENDER.SenderState(rel=SENDER.release_state(st), heads=heads, channel="link", asks=asks,
                                   chains=GATE_CHAINS)
        ledger = SENDER.Ledger.from_json(before) if before else SENDER.Ledger()
        out = SENDER.check_outbound(item, state, ledger, now_ms)
        if getattr(out, "ok", False) is True and recheck is None:
            ledger.record(out, now_ms)
            after = ledger.to_json()
            self.store.set_kv("sender_ledger", after)
            self._snd.fetched = {"asks": asks, "heads": heads, "ledger": before,
                                 "delta": ledger_delta(json.loads(before) if before else {}, json.loads(after))}
        return out

    def signed_heads(self) -> dict:
        """{signer: {obj, sig, by}}: the newest head each of the day signer and desk-export has published (dCBOR or
        JSON files), by its export_seq. desk-gate keeps the newest it has seen, so a head file put back to an older
        one (a restore, a stale copy) never moves the senders' check back (the #131 review's L9). A head counts only
        signed by the component key the approver chain enrolled for its signer; the ones kept are checked again on
        each read (a rotated key drops them) and start over with a new genesis."""
        v = self.view()
        comps = v.state.components if v.state is not None else {}
        fp = v.state.fingerprint if v.state is not None else ""

        def good(doc, signer):
            return isinstance(doc, dict) and set(doc) == {"obj", "sig", "by"} and doc["by"] == signer and \
                isinstance(doc["obj"], dict) and isinstance(doc["obj"].get("export_seq"), int) and \
                not isinstance(doc["obj"]["export_seq"], bool) and isinstance(comps.get(signer), str) and \
                isinstance(doc["sig"], str) and _json_safe(doc) and \
                P.component_verify(comps[signer], signer, "head", doc["obj"], doc["sig"])
        try:
            kept = json.loads(self.store.kv("signed_heads", "{}"))
        except ValueError:
            kept = {}
        out = {s: d for s, d in (kept.get("heads") or {}).items() if kept.get("genesis") == fp and good(d, s)}
        for signer, sub in (("day-signer", "days-head"), ("desk-export", "release-head")):
            d = os.path.join(self.cfg.circles_dir, sub)
            try:
                names = sorted(n for n in os.listdir(d) if not n.startswith("."))
            except OSError:
                continue
            for n in names:
                try:
                    with open(os.path.join(d, n), "rb") as f:
                        raw = f.read(1 << 20)
                    doc = P.dcbor_decode(raw) if n.endswith(".cbor") else json.loads(raw)
                except (OSError, ValueError, P.ProtoError):
                    continue
                if good(doc, signer) and (signer not in out or
                                          doc["obj"]["export_seq"] > out[signer]["obj"]["export_seq"]):
                    out[signer] = doc
        if out != kept.get("heads") or kept.get("genesis") != fp:
            self.store.set_kv("signed_heads", json.dumps({"genesis": fp, "heads": out}))
        return out

    # ── the clock's work: deliveries' notices, closes, pruning ──
    def tick(self) -> None:
        self.release_due()
        self.view()                      # with nothing due too: its marks follow the chains, from the set-up on
        now = self.clock()
        for ask_id, asker, cred in self.store.q(
                "SELECT id, asker, cred FROM asks WHERE delivered=1 AND deliver_at<=? AND "
                "id NOT IN (SELECT k FROM seen) AND id NOT IN (SELECT ask FROM pending)", (now,)):
            self.store.q("INSERT OR IGNORE INTO seen(k, at) VALUES(?, ?)", (ask_id, now))
            self.notify_answer(asker, cred)
        # closed asks lose their text at once; their row stays until the page could have seen the close
        self.store.q("UPDATE asks SET ask=NULL, assertion=NULL WHERE delivered=0 AND close_at<=?", (now,))
        self.store.q("DELETE FROM asks WHERE (delivered=0 AND close_at<=?) OR (delivered=1 AND visible_until<=?)",
                     (now - VISIBLE_S, now))
        self.store.q("DELETE FROM seen WHERE at<=?", (now - 2 * VISIBLE_S,))
        self.store.q("DELETE FROM sessions WHERE expires<=?", (now,))
        self.store.q("DELETE FROM count_reports WHERE at<=?", (now - COUNT_REPORT_S,))
        self.store.q("DELETE FROM nonces WHERE at<=?", (now - NONCE_AFTER_REGISTER_S,))
        self.store.q("DELETE FROM ledger WHERE at<=?", (now - 400 * 86400,))
        self.store.q("DELETE FROM moments WHERE at<=?", (int((now - 2 * 86400) * 1000),))
        self.store.q("DELETE FROM pending WHERE ask NOT IN (SELECT id FROM asks)")

    def notify(self, asker: str, cred: str | None = None) -> None:
        rows = self.store.q("SELECT sub FROM push WHERE asker=?" + (" AND cred=?" if cred else ""),
                            (asker, cred) if cred else (asker,))
        for (sub,) in rows:
            self.push.send(json.loads(sub))

    def notify_answer(self, asker: str, ask_cred: str) -> None:
        """An answer's notice goes only to the devices that can read it (asks): the asker's confirmed devices, and the
        device that sent the ask, confirmed or not (the #131 review's L5)."""
        confirmed = self.view().confirmed
        for cred, sub in self.store.q("SELECT cred, sub FROM push WHERE asker=?", (asker,)):
            if cred == ask_cred or (asker, cred) in confirmed:
                self.push.send(json.loads(sub))

    # ── push subscriptions ──
    def subscribe(self, sess: dict, body: dict) -> None:
        if not self.cfg.push_hosts or not self.cfg.egress:
            raise Refuse("push off")
        sub = body.get("subscription")
        if not isinstance(sub, dict) or set(sub) != {"endpoint", "p256dh", "auth"} or \
                not all(isinstance(sub[k], str) and 0 < len(sub[k]) <= 2048 for k in sub):
            raise Refuse("subscription")
        u = urllib.parse.urlsplit(sub["endpoint"])
        if u.scheme != "https" or u.port not in (None, 443) or u.username or u.password or \
                not u.hostname or not host_matches(u.hostname, self.cfg.push_hosts):
            raise Refuse("push host")
        self.check_assertion(sess, body.get("assertion"), "push", P.dhash(sub))
        self.store.q("INSERT OR REPLACE INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                     (sess["cred"], sess["asker"], json.dumps(sub), self.clock()))

    # ── what the page verifies answers with ──
    def approvers_doc(self) -> dict:
        v = self.view()
        if v.state is None:
            raise Refuse("chains")
        # the committed forms only (PROTOCOL.md §4): what checks every signature and every link, and no time or
        # counter of the owner's (those stay in the files, as the openings of C)
        d = self.cfg.circles_dir
        genesis = P.dcbor(P.genesis_committed(v.state.genesis))
        records = []
        for rec in v.state.records["approvers"]:
            with open(CH.record_path(d, "approvers", rec.seq), "rb") as f:
                records.append(P.b64u(P.dcbor(CH.committed(P.dcbor_decode(f.read())))))
        # only what still holds: one a lift.stop in the chain took back is no longer served (the #131 review's L1)
        # nor one that waits (it suspends here, and the page would count it as a revocation for good)
        lifted = self.standing(v).lifted
        narrowed = [json.loads(p) for h, p in self.store.q(
            "SELECT hash, page FROM narrow WHERE op='approver.revoke' AND effective IS NULL AND " + OURS,
            (self._genesis(v),)) if h not in lifted]
        return {"genesis": P.b64u(genesis), "records": records, "words": v.words, "narrowed": narrowed,
                "vapid": P.pub_of(self.vapid) if self.cfg.push_hosts and self.cfg.egress else None}


def _json_safe(doc) -> bool:
    """Whether `doc` can be kept as JSON (a dCBOR file may carry bytes, which no head has)."""
    try:
        json.dumps(doc)
    except (TypeError, ValueError):
        return False
    return True


def _field(res, name: str):
    if isinstance(res, dict):
        return (res.get(name) or {}).get("text") if isinstance(res.get(name), dict) else res.get(name)
    if isinstance(res, tuple) and len(res) > 1 and isinstance(res[1], dict):
        return _field(res[1], name)
    v = getattr(res, name, None)
    return v.get("text") if isinstance(v, dict) else v


def _signed_part(o) -> dict | None:
    """A component-signed object as the page gets it: {obj, sig, by} and nothing else."""
    return {"obj": o.get("obj"), "sig": o.get("sig"), "by": o.get("by")} if isinstance(o, dict) else None


def ledger_delta(before: dict, after: dict) -> dict:
    """What one record added to the senders' ledger (frontdesk/sender.py `Ledger`, as JSON): list items appended,
    dict keys added, and counts raised, field by field."""
    out = {}
    for f, a in after.items():
        b = before.get(f)
        if isinstance(a, list):
            b = b if isinstance(b, list) else []
            added = a[len(b):] if a[:len(b)] == b else [x for x in a if x not in b]
            if added:
                out[f] = {"items": added}
        elif isinstance(a, dict):
            b = b if isinstance(b, dict) else {}
            keys = {k: x for k, x in a.items() if k not in b}
            more = {k: x - b[k] for k, x in a.items() if k in b and isinstance(x, int) and isinstance(b[k], int)
                    and not isinstance(x, bool) and x != b[k]}
            if keys or more:
                out[f] = {"keys": keys, "more": more}
    return out


def _count(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def ledger_unapply(cur: dict, delta: dict) -> dict:
    """The ledger without that one record, whatever was recorded since."""
    cur = json.loads(json.dumps(cur))
    for f, d in delta.items():
        if "items" in d and isinstance(cur.get(f), list):
            for x in d["items"]:
                if x in cur[f]:
                    cur[f].remove(x)
        elif isinstance(cur.get(f), dict):
            for k, x in d.get("keys", {}).items():
                # a count this record started may have been raised since by others: take back only its own share
                if _count(x) and _count(cur[f].get(k)) and cur[f][k] > x:
                    cur[f][k] -= x
                else:
                    cur[f].pop(k, None)
            for k, x in d.get("more", {}).items():
                if isinstance(cur[f].get(k), int):
                    cur[f][k] -= x
                    if cur[f][k] <= 0:
                        cur[f].pop(k)
    return cur


def _passed(res) -> bool:
    """The senders' check passes only on an explicit yes (frontdesk/sender.py; anything else refuses)."""
    if res is True:
        return True
    if isinstance(res, tuple) and res and res[0] is True:
        return True
    if isinstance(res, dict):
        return res.get("ok") is True
    return getattr(res, "ok", False) is True


# ---------------------------------------------------------------------------------------------------- desk-core

class CoreClient:
    """desk-core on `desk-core`, with the gate's bearer (PROTOCOL.md §12)."""

    def __init__(self, url: str, bearer: str):
        self.url, self.bearer = url.rstrip("/"), bearer

    def _call(self, method: str, path: str, body=None, timeout: float = 10):
        if not self.url:
            return None
        u = urllib.parse.urlsplit(self.url)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Authorization": f"Bearer {self.bearer}",
                                                           "Content-Type": "application/json"})
            r = conn.getresponse()
            raw = r.read(8 << 20)
            return r.status, raw
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def inbound(self, item: dict) -> bool | str:
        """True: taken. "refused": a 4xx desk-core will answer again for the same item (not 408 or 429), so it is
        dropped. False: down or failing, try again later."""
        r = self._call("POST", "/v1/inbound", item)
        if r is not None and 200 <= r[0] < 300:
            return True
        if r is not None and 400 <= r[0] < 500 and r[0] not in (408, 429):
            return "refused"
        return False

    def outbound(self, cursor: str, wait_s: float):
        r = self._call("GET", "/v1/outbound?" + urllib.parse.urlencode({"after": cursor, "wait": int(wait_s)}),
                       timeout=wait_s + 10)
        if r is None or r[0] != 200:
            return None
        try:
            doc = json.loads(r[1])
            return list(doc.get("items") or []), doc.get("cursor")
        except (ValueError, AttributeError):
            return None


# ---------------------------------------------------------------------------------------------------- Web Push

def _b64u_json(v) -> str:
    return P.b64u(json.dumps(v, separators=(",", ":")).encode())


NOTICE_THREADS, NOTICES_MAX = 4, 200


class Pusher:
    """One content-free Web Push notice (no payload: the service worker shows the page's own fixed words), with a
    VAPID token, through desk-egress's CONNECT with the gate's bearer, to the push hosts the setting names only.

    `send` only puts it in a queue, which threads of its own empty (workers): no answer, heartbeat or fetch waits for
    a push service. The queue is in memory and has a limit, so a notice may be lost, and none is sent twice."""

    def __init__(self, cfg: Config, vapid_key):
        self.cfg, self.key = cfg, vapid_key
        self.due = queue.Queue(NOTICES_MAX)

    def send(self, sub: dict) -> None:
        try:
            self.due.put_nowait(sub)
        except queue.Full:
            log("push notice dropped: too many are waiting")

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                sub = self.due.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.post(sub)
            except Exception as e:               # its name only: the message may hold the address
                log(f"push notice failed ({type(e).__name__})")

    def vapid(self, endpoint: str) -> str:
        u = urllib.parse.urlsplit(endpoint)
        claims = {"aud": f"https://{u.hostname}", "exp": int(time.time()) + 12 * 3600,
                  "sub": f"https://{self.cfg.rp_id}"}
        head = _b64u_json({"typ": "JWT", "alg": "ES256"}) + "." + _b64u_json(claims)
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        r, s = decode_dss_signature(self.key.sign(head.encode(), ec.ECDSA(hashes.SHA256())))
        return f"vapid t={head}.{P.b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={P.pub_of(self.key)}"

    def post(self, sub: dict) -> bool:
        if not self.cfg.egress or not self.cfg.push_hosts:
            return False
        u = urllib.parse.urlsplit(sub.get("endpoint", ""))
        if u.scheme != "https" or not u.hostname or not host_matches(u.hostname, self.cfg.push_hosts):
            return False
        host, _, port = self.cfg.egress.rpartition(":")
        cred = base64.b64encode(f"{READER}:{self.cfg.egress_bearer}".encode()).decode()
        conn = http.client.HTTPSConnection(host, int(port), timeout=15)
        try:
            conn.set_tunnel(u.hostname, 443, headers={"Proxy-Authorization": f"Basic {cred}"})
            path = u.path + (f"?{u.query}" if u.query else "")
            conn.request("POST", path or "/", body=b"", headers={"TTL": "86400", "Urgency": "normal",
                                                                 "Authorization": self.vapid(sub["endpoint"]),
                                                                 "Content-Length": "0"})
            r = conn.getresponse()
            r.read(4096)
            ok = 200 <= r.status < 300
            log(f"push notice {'sent' if ok else 'refused'} ({r.status})")
            return ok
        finally:
            conn.close()


# ---------------------------------------------------------------------------------------------------- HTTP

ERRORS = {"link": 404, "passkey": 400, "assertion": 400, "ask": 400, "tz": 400, "too_long": 413, "busy": 503, "rate": 429,
          "push off": 404, "subscription": 400, "push host": 400}


class Handler(BaseHTTPRequestHandler):
    gate: Gate = None                                   # set by serve()
    server_version = "desk-gate"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):                  # never the request line (it may carry a query)
        pass

    def _route(self) -> str:
        return urllib.parse.urlsplit(self.path).path

    def _send(self, status: int, doc, cookie: str | None = None, max_age: int = SESSION_S) -> None:
        raw = json.dumps(doc, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        if cookie is not None:
            self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Strict; "
                                           f"Max-Age={max_age}")
        self.end_headers()
        if self.command != "HEAD":                 # a body after HEAD's headers would be read as the next answer
            self.wfile.write(raw)

    def send_error(self, code, message=None, explain=None):
        """What the standard library would answer as an HTML page (a method it has no do_ for, a malformed request
        line or header): a method desk-gate does not serve is a path it does not serve, the same 404; anything else is
        a bare 400 (the review's L8: no HTML page). The connection closes after either, since what follows cannot be
        trusted to be in step."""
        self.close_connection = True
        if code == 501:
            self._send(404, {"error": "not_found"})
        else:
            self._send(400, {"error": "bad_request"})

    def _take_body(self) -> bytes | None:
        """The request's whole body, read off the connection whatever the method and the route, so the next request on
        it starts where this one ends (the #131 review's H2: an unread body, or a chunked one, was read as a request of
        its own, and through the edge another client got its answer). Chunked bodies and bodies over MAX_BODY are
        refused and the connection closed; a request without a body reads as an empty one."""
        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            return None
        raw = self.headers.get("Content-Length")
        try:
            n = int(raw) if raw is not None else 0
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY or (raw is not None and not raw.strip().isdigit()):
            self.close_connection = True
            return None
        data = self.rfile.read(n) if n else b""
        if len(data) != n:
            self.close_connection = True
            return None
        return data

    @staticmethod
    def _json(data: bytes | None) -> dict | None:
        if not data:
            return None
        try:
            doc = json.loads(data)
        except ValueError:
            return None
        return doc if isinstance(doc, dict) else None

    def _cookie(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, val = part.strip().partition("=")
            if k == COOKIE:
                return val
        return None

    def _not_found(self) -> None:
        self._send(404, {"error": "not_found"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")


    def _dispatch(self, method: str) -> None:
        t0 = time.monotonic()
        route = self._route()
        status = self._serve(method, route, t0)
        log(f"{method} {route} {status} {int((time.monotonic() - t0) * 1000)}ms")

    def _serve(self, method: str, route: str, t0: float) -> int:
        """ROUTES is the router: a path it does not name, and a session route without a live session (none, unknown,
        expired, or a device cut off), get the same 404 (CIRCLES.md §7.1 step 1), whatever the body. The body is read
        first all the same, so the connection stays in step."""
        g = self.gate
        data = self._take_body()
        body = self._json(data) if method == "POST" else None
        entry = ROUTES.get((method, route))
        # a POST or DELETE from another page (its browser names it in Origin) is a request to no path here (the
        # review's L6); the owner's app and desk-core's calls name none
        origin = self.headers.get("Origin")
        if not g.cfg.rp_id or entry is None or \
                (method in ("POST", "DELETE") and origin is not None and origin != g.cfg.origin):
            self._not_found()
            return 404
        access, name = entry
        sess = None
        if access == "session":
            sess = g.session(self._cookie())
            if sess is None:
                self._not_found()
                return 404
        if data is None:                                 # chunked, oversized or cut short: refused, connection closed
            self._send(400, {"error": "bad_request"})
            return 400
        if (method == "POST" and body is None) or (method == "DELETE" and data):
            self._send(400, {"error": "bad_request"})   # a DELETE has no body
            return 400
        try:
            return getattr(self, "_r_" + name)(sess, body, t0)
        except Refuse as r:
            code = ERRORS.get(r.why, 400)
            self._send(code, {"error": "link" if r.why == "link" else r.why if r.why in ERRORS else "refused"})
            return code

    # ── the routes without a session: the passkey ceremonies, and what the owner's signature authenticates ──
    def _r_register_options(self, sess, body, t0) -> int:
        g = self.gate
        inv = g.invite(body.get("invite")) if g.view().state is not None else None
        if inv is None:
            raise Refuse("link")
        c = g.challenge("register", size=32, token_sha256=inv["token_sha256"])
        self._send(200, {"nonce": c["nonce"], "rp_id": g.cfg.rp_id,
                         "user_id": P.b64u(hashlib.sha256(inv["asker"].encode()).digest()[:16])})
        return 200

    def _r_register(self, sess, body, t0) -> int:
        cookie, asker = self.gate.register(body)
        self._send(200, {"asker": asker}, cookie=cookie)
        return 200

    def _r_login_options(self, sess, body, t0) -> int:
        c = self.gate.challenge("login", size=32)
        self._send(200, {"nonce": c["nonce"], "rp_id": self.gate.cfg.rp_id})
        return 200

    def _r_login(self, sess, body, t0) -> int:
        cookie, asker = self.gate.login(body)
        self._send(200, {"asker": asker}, cookie=cookie)
        return 200

    def _r_narrow(self, sess, body, t0) -> int:
        # the owner's app posts here directly (§8.2): the signature is the authentication
        n = self.gate.narrow(body.get("signed") if "signed" in body else body)
        self._send(202, {"applied": n})
        return 202

    def _r_relay_nonce(self, sess, body, t0) -> int:
        self.gate.relay_nonce(body.get("signed") if "signed" in body else body)
        self._send(202, {})
        return 202

    # ── the routes of a signed-in asker ──
    def _r_approvers(self, sess, body, t0) -> int:
        # signed-in askers only: a stranger learns neither the owner's name nor anything of his chain, and gets the
        # same 404 as any unknown path (CIRCLES.md §7.1 step 1)
        try:
            self._send(200, self.gate.approvers_doc())
            return 200
        except (Refuse, OSError):
            self._send(503, {"error": "down"})
            return 503

    def _r_asks(self, sess, body, t0) -> int:
        self._send(200, {"asks": self.gate.asks(sess)})
        return 200

    def _r_nonce(self, sess, body, t0) -> int:
        self._send(200, {"nonce": self.gate.nonce_for(sess)})
        return 200

    def _r_session(self, sess, body, t0) -> int:
        v = self.gate.view()
        device = "confirmed" if (sess["asker"], sess["cred"]) in v.confirmed else \
            "pending" if v.known_creds.get(sess["cred"]) == sess["asker"] else "registered"
        # whether GET /v1/nonce has this device's code now, and which nonce it is: with `device`, every step of the
        # check in one cheap read the page repeats while it waits, so it learns of the code, of a new one in its place
        # (the owner's "Send a new number"), and of the confirmation without a reload
        pf = self.gate.nonce_for(sess)
        self._send(200, {"asker": sess["asker"], "cred": sess["cred"], "device": device,
                         "nonce": pf is not None, "nonce_id": nonce_id(pf)})
        return 200

    def _r_sign_out(self, sess, body, t0) -> int:
        """Sign out on this device (CIRCLES.md §14.2): this session ends, and nothing else does. The device stays
        registered, confirmed and subscribed, and its other sessions stay live. The cookie is expired with the
        attributes it was set with."""
        self.gate.store.q("DELETE FROM sessions WHERE id_sha256=?", (sess["id"],))
        self._send(200, {"ok": True}, cookie="", max_age=0)
        return 200

    def _r_challenge(self, sess, body, t0) -> int:
        g = self.gate
        if not g.rate_ok(sess):
            self._send(429, {"error": "rate"})
            return 429
        c = g.challenge("ask" if self._route() == "/v1/asks/options" else "push", session=sess["id"])
        self._send(200, {"gate_nonce": c["nonce"], "ts": c["ts"]})
        return 200

    def _r_ask(self, sess, body, t0) -> int:
        g = self.gate
        # one holding reply for every authenticated ask: the same delay whatever happens below (§7.1 step 2)
        deadline = t0 + HOLD_S + g.rand.uniform(0, JITTER_S)
        try:
            doc, code = g.ask(sess, body), 200
        except Refuse as r:
            doc, code = {"error": r.why if r.why in ERRORS else "refused"}, ERRORS.get(r.why, 400)
        wait = deadline - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._send(code, doc)
        return code

    def _r_push(self, sess, body, t0) -> int:
        self.gate.subscribe(sess, body)
        self._send(200, {})
        return 200


# Every route desk-gate answers (PROTOCOL.md §12), and nothing else: (method, path) -> (access, Handler._r_<name>).
# "open" routes take no session (the passkey ceremonies; /v1/narrow and POST /v1/nonce, which the owner's signature
# authenticates); "session" routes need a live one. tests/test_frontdesk_gate_access.py holds a row for each.
ROUTES = {
    ("POST", "/v1/webauthn/register/options"): ("open", "register_options"),
    ("POST", "/v1/webauthn/register"): ("open", "register"),
    ("POST", "/v1/webauthn/login/options"): ("open", "login_options"),
    ("POST", "/v1/webauthn/login"): ("open", "login"),
    ("POST", "/v1/narrow"): ("open", "narrow"),
    ("POST", "/v1/nonce"): ("open", "relay_nonce"),
    ("GET", "/v1/approvers"): ("session", "approvers"),
    ("GET", "/v1/asks"): ("session", "asks"),
    ("GET", "/v1/nonce"): ("session", "nonce"),
    ("GET", "/v1/session"): ("session", "session"),
    ("DELETE", "/v1/session"): ("session", "sign_out"),
    ("POST", "/v1/asks/options"): ("session", "challenge"),
    ("POST", "/v1/push/options"): ("session", "challenge"),
    ("POST", "/v1/asks"): ("session", "ask"),
    ("POST", "/v1/push"): ("session", "push"),
}


# ---------------------------------------------------------------------------------------------------- running

def workers(g: Gate) -> list[threading.Thread]:
    def inbound():
        while not g.stop.is_set():
            try:
                sent = g.push_inbound()
            except Exception as e:
                log(f"inbound failed ({type(e).__name__})")
                sent = 0
            g.stop.wait(0.5 if sent else 3)

    def outbound():
        while not g.stop.is_set():
            try:
                if g.poll_outbound() == 0:
                    g.stop.wait(2)
                else:
                    g.release_due()      # an answer the owner just sent leaves now, not at the next tick
            except Exception as e:
                log(f"outbound failed ({type(e).__name__})")
                g.stop.wait(5)

    def clock():
        while not g.stop.is_set():
            try:
                g.tick()
                CH.write_atomic(os.path.join(g.cfg.queue_dir, "heartbeat"), str(int(time.time())).encode())
            except Exception as e:
                log(f"tick failed ({type(e).__name__})")
            g.stop.wait(10)
    def notices():
        g.push.run(g.stop)
    return [threading.Thread(target=f, daemon=True, name=f.__name__)
            for f in (inbound, outbound, clock, *[notices] * NOTICE_THREADS)]


def serve(g: Gate) -> ThreadingHTTPServer:
    host, _, port = g.cfg.listen.rpartition(":")
    handler = type("GateHandler", (Handler,), {"gate": g})
    srv = type("GateServer", (ThreadingHTTPServer,), {"request_queue_size": 256})((host, int(port)), handler)
    srv.daemon_threads = True
    return srv


def healthy(queue_dir: str) -> int:
    try:
        return 0 if time.time() - os.stat(os.path.join(queue_dir, "heartbeat")).st_mtime < 60 else 1
    except OSError:
        return 1


def asker_host_problem(env=os.environ) -> str:
    """Why the asker host cannot be served, or "": none set, or not a bare host name."""
    host = env.get("DESK_ASKER_HOST", "").strip()
    if not host:
        return "no asker host set (ASKER_PUBLIC_NAME): desk-gate does not start without one"
    if not HOST_RE.match(host) or dns_name(host) != host:
        return ("the asker host (ASKER_PUBLIC_NAME) is not a bare host name (lowercase letters, digits, dots and "
                "hyphens, ending in a name, never an IP address; no scheme, port or path): desk-gate does not start")
    return ""


def push_hosts_problem(env=os.environ) -> str:
    try:
        push_hosts_of(env.get("DESK_PUSH_HOSTS", ""))
    except ValueError as e:
        return f"{e}: desk-gate does not start"
    return ""


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    problem = asker_host_problem() or push_hosts_problem()
    if problem:                                        # the healthcheck (--check) fails the same way
        log(problem)
        return 2
    cfg = Config.from_env()
    if argv[:1] == ["--check"]:
        return healthy(cfg.queue_dir)
    g = Gate(cfg)
    if SENDER is None:
        log("the senders' check (frontdesk/sender.py) is missing: no answer will leave")
    for t in workers(g):
        t.start()
    srv = serve(g)
    log(f"listening on {cfg.listen}")
    try:
        srv.serve_forever()
    finally:
        g.stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
