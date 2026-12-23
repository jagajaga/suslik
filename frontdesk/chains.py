# SPDX-License-Identifier: AGPL-3.0-only
"""The four signed chains and the genesis (docs/CIRCLES.md §8.2; format in frontdesk/PROTOCOL.md).

Every reader verifies for itself, from anchor/genesis.cbor, and never trusts desk-core, which only writes the files:
  anchor/genesis.cbor                 the genesis bundle (approver, audit, recovery and component public keys)
  log/<chain>/<seq %010d>.cbor        one record per file: {v, chain, seq, prev, env, leaf, index, path, sig}; a
                                      chain's head hashes its committed form (committed()), never the envelope
  log/content/<hash>.cbor             salted free text a record points to by hash: {salt, text}
  marks/<reader>/<chain>.json         each reader's high-water mark {seq, head}; never backed up
  pub/<component>/key.pub             each component's own published key (base64url SEC1)

verify(circles_dir) replays every chain and returns a State: the approver keys and when each was added and revoked,
the components, the effective recovery and audit keys, and every verified record. Anything that does not verify
raises ChainError: a reader then releases nothing.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field

import proto as P

MAX_RECORDS = 1_000_000
RECOVERY_DELAY_MS = 24 * 3600 * 1000           # a recovery.rotate takes effect after a day unless cancelled (§8.2)
APPROVER_WAIT_MS = 72 * 3600 * 1000            # provisional devices; a recovery-key revocation of a seasoned device
APPROVER_SKEW_MS = 30 * 1000                   # a writer refuses an approvers change (or a heads.accept) signed
APPROVER_AHEAD_MS = 2 * 1000                   # longer before its clock, or later than this after it: no future ts
APPROVER_BACK_MS = 5 * 1000                    # an approvers record may be signed this much before the newest one
SUSPENDED_MAY = frozenset({"stop.all", "asker.revoke", "asker.suspend"})   # what a suspended device may still sign


def narrows(chain: str, op: str, body) -> bool:
    """A change a suspended device may still sign: stop.all, asker.revoke, or asker.suspend that suspends (`on` is
    exactly true; `on: false` lifts a suspension, a widening). Never an approvers change (docs: the circles design,
    §8.2; PROTOCOL.md §4)."""
    if chain == "approvers" or op not in SUSPENDED_MAY:
        return False
    return op != "asker.suspend" or (isinstance(body, dict) and body.get("on") is True)


class ChainError(Exception):
    """A chain, a record or the genesis failed verification. Fail closed."""


class ApproverRefused(ChainError):
    """approver_rule refuses an approvers-chain change; `code` is the reason a route answers with."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


@dataclass
class Approver:
    key: str
    pub: str
    kind: str                       # hardware | recovery
    added: tuple                    # (chain position in approvers: seq; 0 = genesis)
    agree_sha256: str = ""          # a device's key-agreement key, by hash (devices.py); the recovery approver has none
    via: str = ""                   # the recovery key that added it, or that added the device that did while provisional
    revoked_at: int | None = None   # approvers seq of the revocation
    added_ms: int = 0               # when it was enrolled: its approver.add's env.ts (the genesis's ts)
    provisional_until: int = 0      # added through recovery: until then it revokes no older approver, cancels nothing
    last_revoke_ms: int | None = None   # when it last revoked another approver


@dataclass
class Record:
    chain: str
    seq: int
    hash: str
    prev: str
    env: dict
    leaf: dict
    index: int
    path: list
    sig: str

    @property
    def op(self) -> str:
        return self.leaf["op"]

    @property
    def in_batch(self) -> bool:
        """Signed in a batch of decisions (`asks.decide`): it stays on the chain, and no reader applies it
        (PROTOCOL.md §2). One card's change leaves come under `asks.decide1`."""
        return self.env["op"] == P.DECIDE_BATCH

    @property
    def body(self) -> dict:
        return self.leaf.get("body") or {}


@dataclass
class State:
    genesis: dict
    fingerprint: str
    approvers: dict = field(default_factory=dict)        # key id -> Approver
    components: dict = field(default_factory=dict)       # name -> pub
    recovery_pub: str = ""
    audit_gens: list = field(default_factory=list)       # each audit key the chain set: {seq, pub, rotation | None}
    pending_rotations: list = field(default_factory=list)
    pending_revocations: list = field(default_factory=list)   # recovery-key revocations waiting APPROVER_WAIT_MS
    records: dict = field(default_factory=lambda: {c: [] for c in P.CHAINS})
    heads: dict = field(default_factory=dict)            # chain -> hex head (the genesis hash when empty)
    positions: dict = field(default_factory=dict)        # chain -> {head hex: seq}
    versions: dict = field(default_factory=dict)         # (chain, obj) -> version
    approvers_ts: int | None = None    # the newest env.ts on the approvers chain: when each of its records takes effect
    dir: str = ""                      # the circles directory it was read from: its content rows (policy.set3 lists)

    def approvers_at(self, ts: int) -> int:
        """When an approvers change signed at `ts` takes effect: the newest time the chain has seen, its own
        included. A record dated up to APPROVER_BACK_MS earlier never un-settles or re-orders anything."""
        return ts if self.approvers_ts is None else max(ts, self.approvers_ts)

    def seq(self, chain: str) -> int:
        return len(self.records[chain])

    def key_valid(self, key: str, at_approvers_seq: int | None = None, narrowing: bool = False) -> bool:
        """A key is valid at an approvers position if it was added at or before it, not revoked at or before it, and
        not suspended there (a pending recovery-key revocation), unless what it signs only narrows (narrows()).
        With no position: valid now (the current head)."""
        a = self.approvers.get(key)
        if a is None:
            return False
        pos = self.seq("approvers") if at_approvers_seq is None else at_approvers_seq
        return a.added[0] <= pos and (a.revoked_at is None or a.revoked_at > pos) \
            and (narrowing or not self.suspended(key, pos))

    def suspended(self, key: str, at_approvers_seq: int | None = None) -> bool:
        """A recovery-key revocation of this key is pending at that approvers position (and not cancelled there)."""
        pos = self.seq("approvers") if at_approvers_seq is None else at_approvers_seq
        return any(r["target"] == key and r["seq"] <= pos and (r["cancelled"] is None or r["cancelled"] > pos)
                   for r in self.pending_revocations)

    def removed_by(self, key: str, at_ms: int) -> bool:
        """A recovery-key revocation of this key, or a rotation away from it, not cancelled and due by `at_ms`: from
        its due time the key signs nothing on any chain, whatever approvers record comes after."""
        return any(r["old"] == key and r["cancelled"] is None and r["effective_ms"] <= at_ms
                   for r in self.pending_rotations) \
            or any(r["target"] == key and r["cancelled"] is None and r["effective_ms"] <= at_ms
                   for r in self.pending_revocations)

    def provisional(self, key: str, at_ms: int) -> bool:
        a = self.approvers.get(key)
        return a is not None and a.provisional_until > at_ms

    def approvers_seq_of(self, head: str) -> int:
        pos = self.positions["approvers"].get(head)
        if pos is None:
            raise ChainError("the envelope names an approvers head that is not in the chain")
        return pos

    def valid_keys(self) -> dict:
        return {k: a.pub for k, a in self.approvers.items() if self.key_valid(k)}

    def effective_recovery_pub(self, now_ms: int) -> str:
        """The newest recovery public key whose rotation has taken effect (the keyring escrows to it, fed-signer
        re-encrypts the root key to it); never one still pending."""
        pub = self.recovery_pub
        for r in self.pending_rotations:
            if not r["cancelled"] and r["effective_ms"] <= now_ms:
                pub = r["recovery_pub"]
        return pub

    def effective_audit_pub(self, now_ms: int) -> str:
        """The audit key everything is sealed to: the one set by the newest approvers record that has taken effect.
        The genesis's, a revocation's and a rotation's cancel's from its record on (a waiting revocation's too), a
        rotation's once its day has passed; a cancelled one's never, as its cancel's is newer. Newest by seq: a
        rotation that takes effect after a later revocation does not bring back a key the revoked device was given."""
        pub = ""
        for g in self.audit_gens:
            rot = g["rotation"]
            if rot is None or rot["effective_ms"] <= now_ms:
                pub = g["pub"]
        return pub

    def recovery_pubs(self, now_ms: int) -> list:
        """The recovery key in effect, then a pending rotation's."""
        return [self.effective_recovery_pub(now_ms)] + [r["recovery_pub"] for r in self.pending_rotations
                                                        if r["cancelled"] is None and r["effective_ms"] > now_ms]

    def wrap_recovery(self, op: str, body: dict, now_ms: int) -> list:
        """The recovery keys an approvers change wraps the audit keys for, exactly (PROTOCOL.md §14), in the state
        before it:
        - approver.revoke: a pending rotation's, else the one in effect. Once a rotation is pending the old code gets
          nothing new: it may be the leaked one;
        - recovery.rotate: the new one;
        - recovery.cancel of a rotation: the one in effect, which missed what was set while the rotation was pending."""
        if op == "recovery.rotate":
            return [body.get("recovery_pub")]
        pubs = self.recovery_pubs(now_ms)
        if op == "approver.revoke":
            return pubs[1:] or pubs
        return pubs[:1] if op == "recovery.cancel" and not self._cancels_revocation(body) else []

    def _cancels_revocation(self, body: dict) -> bool:
        return any(r["seq"] == body["seq"] for r in self.pending_revocations)

    def wrap_devices(self, op: str, body: dict, signer: str, now_ms: int) -> set:
        """The devices an approvers change carries a wrapped audit key for, exactly (PROTOCOL.md §14), in the state
        before it, settled at `now_ms`:
        - approver.add: the new device;
        - approver.revoke: every device still an approver, provisional ones too, but not the target nor a suspended
          one;
        - recovery.rotate: the same, but not a device the old recovery key (the signer) added;
        - recovery.cancel of a revocation: its target, which got no wrap while it was suspended. Of a rotation: as for
          a revocation, with no target."""
        if op == "approver.add":
            return {body["key"]}
        if op == "recovery.cancel" and self._cancels_revocation(body):
            return {r["target"] for r in self.pending_revocations if r["seq"] == body["seq"]}
        out = {k for k, a in self.approvers.items() if a.kind == "hardware" and a.revoked_at is None
               and not self.suspended(k) and not self.removed_by(k, now_ms)}
        if op == "approver.revoke":
            return out - {body["key"]}
        return out if op == "recovery.cancel" else {k for k in out if self.approvers[k].via != signer}


# ------------------------------------------------------------------------------------------------ files

def _read(path: str, limit: int = 1 << 20) -> bytes:
    with open(path, "rb") as f:
        b = f.read(limit + 1)
    if len(b) > limit:
        raise ChainError(f"{os.path.basename(path)} is too large")
    return b


def write_atomic(path: str, data: bytes, mode: int = 0o644) -> None:
    """Written beside, then renamed into place: a reader never sees half a file."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def undo_seq(st: "State", ask: str) -> int:
    """The position in `release` of the newest `asks.undo` of this ask, or 0 without one."""
    return max((r.seq for r in st.records["release"] if r.op == "asks.undo" and not r.in_batch
                and r.body.get("ask") == ask), default=0)


def decided_after_undo(st: "State", env: dict, ask: str) -> bool:
    """Whether this envelope was signed with every undo of `ask` in the chain already in sight: its release head is at
    or after the newest one. By position, not by `ts`: a decision that was taken back never saw its own undo, whatever
    the clocks of the owner's devices say."""
    at = st.positions["release"].get((env.get("heads") or {}).get("release"))
    return at is not None and at >= undo_seq(st, ask)


def record_path(circles_dir: str, chain: str, seq: int) -> str:
    return os.path.join(circles_dir, "log", chain, f"{seq:010d}.cbor")


def load_genesis(circles_dir: str) -> tuple[dict, bytes]:
    path = os.path.join(circles_dir, "anchor", "genesis.cbor")
    try:
        raw = _read(path)
    except FileNotFoundError as e:
        raise ChainError("no genesis: circles is not set up") from e
    try:
        g = P.dcbor_decode(raw)
    except P.ProtoError as e:
        raise ChainError(f"the genesis is not well formed: {e}") from e
    check_genesis(g)
    return g, raw


GENESIS_FORM = 2               # what check_genesis takes; a change to what a genesis must hold raises it (1: no agree_sha256)


def check_genesis(g: dict) -> None:
    if not isinstance(g, dict) or set(g) != P.GENESIS_KEYS or g.get("v") != P.VERSION:
        raise ChainError("the genesis has the wrong fields")
    apps = g["approvers"]
    if not isinstance(apps, list) or not apps:
        raise ChainError("the genesis names no approver")
    kinds = [a.get("kind") for a in apps if isinstance(a, dict)]
    if kinds.count("recovery") != 1 or kinds.count("hardware") < 1 or len(kinds) != len(apps):
        raise ChainError("the genesis has one recovery approver and at least one device")
    for a in apps:
        want = {"key", "pub", "kind"} | ({"agree_sha256"} if a["kind"] == "hardware" else set())
        if set(a) != want:
            raise ChainError("a device is {key, pub, kind, agree_sha256}, the recovery approver {key, pub, kind}")
        if P.key_id(a["pub"]) != a["key"]:
            raise ChainError("an approver's key id does not match its key")
        P.load_pub(a["pub"])
        if a["kind"] == "hardware" and not P.sha_ok(a["agree_sha256"]):
            raise ChainError("a device names its key-agreement key by its sha256")
    agree = [a["agree_sha256"] for a in apps if a["kind"] == "hardware"]
    if len(set(agree)) != len(agree):
        raise ChainError("two devices name one key-agreement key")
    if not isinstance(g["components"], dict):
        raise ChainError("components is a map")
    for name, pub in g["components"].items():
        if name not in P.COMPONENTS:
            raise ChainError(f"unknown component {name}")
        P.load_pub(pub)
    for k in ("audit_pub", "recovery_pub"):
        if not P.xwing_ok(g[k]):
            raise ChainError(f"{k} is not an X-Wing public key")
    if not isinstance(g["ts"], int) or not isinstance(g["salt"], str) or len(P.unb64u(g["salt"])) != 16:
        raise ChainError("the genesis commits its time with a 128-bit salt")


def published_pub(circles_dir: str, component: str) -> str:
    try:
        return _read(os.path.join(circles_dir, "pub", component, "key.pub"), 4096).decode("ascii").strip()
    except (FileNotFoundError, UnicodeDecodeError):
        return ""


def load_content(circles_dir: str, h: str) -> str | None:
    """A content row by its hash; None once deleted (a superseded or expired record keeps only its hash)."""
    P.unhex32(h)
    try:
        raw = _read(os.path.join(circles_dir, "log", "content", f"{h}.cbor"))
    except FileNotFoundError:
        return None
    row = P.dcbor_decode(raw)
    if P.hx(raw) != h or set(row) != {"salt", "text"}:
        raise ChainError("a content row does not match its hash")
    return row["text"]


def content_row(text: str) -> tuple[str, bytes]:
    """(hash, bytes) of a new salted content row: a deleted name or trip cannot be guessed back from its hash."""
    raw = P.dcbor({"salt": P.salt(), "text": text})
    return P.hx(raw), raw


# ------------------------------------------------------------------------------------------------ verification

RECORD_KEYS = {"v", "chain", "seq", "prev", "env", "leaf", "index", "path", "sig"}


def committed(r: dict) -> dict:
    """A record as everyone without its opening sees it, and what a head hashes (PROTOCOL.md §4): the envelope is
    replaced by C, its salted commitment, beside the signer's key, the op and the approvers head the signature needs
    in clear. When the owner signed, and how often (ts, ctr, nonce, id), stay inside C."""
    env = r["env"]
    return {"v": r["v"], "chain": r["chain"], "seq": r["seq"], "prev": r["prev"], "C": P.commitment(env).hex(),
            "key": env["key"], "op": env["op"], "heads_approvers": env["heads"]["approvers"], "leaf": r["leaf"],
            "index": r["index"], "path": r["path"], "sig": r["sig"]}


def record_hash(r: dict) -> str:
    """The head a record makes: sha256 of its committed form's dCBOR."""
    return P.hx(P.dcbor(committed(r)))


def _parse_record(raw: bytes, chain: str, seq: int) -> dict:
    try:
        r = P.dcbor_decode(raw)
    except P.ProtoError as e:
        raise ChainError(f"{chain} #{seq} is not well formed: {e}") from e
    if not isinstance(r, dict) or set(r) != RECORD_KEYS or not is_int(r["v"]) or r["v"] != P.VERSION \
            or r["chain"] != chain or not is_int(r["seq"]) or r["seq"] != seq or not is_int(r["index"]):
        raise ChainError(f"{chain} #{seq} has the wrong fields or position")
    leaf = r["leaf"]
    if not isinstance(leaf, dict) or leaf.get("t") != "change" or leaf.get("chain") != chain:
        raise ChainError(f"{chain} #{seq} is not a change for this chain")
    if set(leaf) != {"t", "salt", "chain", "op", "obj", "base_version", "body"} or not isinstance(leaf["op"], str) \
            or not isinstance(leaf["obj"], str) or not is_int(leaf["base_version"]) or leaf["base_version"] < 0 \
            or not isinstance(leaf["body"], dict):
        raise ChainError(f"{chain} #{seq}: a change leaf is {{t, salt, chain, op, obj, base_version, body}}")
    return r


def verify(circles_dir: str, chains=P.CHAINS, published=None) -> State:
    """Replay the chains from the genesis. `published(component)` gives a component's own published key (default:
    pub/<component>/key.pub); a component.add that differs from it is refused (§8.2)."""
    g, graw = load_genesis(circles_dir)
    gh = P.fingerprint(graw)
    st = State(genesis=g, fingerprint=gh, recovery_pub=g["recovery_pub"],
               audit_gens=[{"seq": 0, "pub": g["audit_pub"], "rotation": None}], dir=circles_dir)
    for a in g["approvers"]:
        st.approvers[a["key"]] = Approver(a["key"], a["pub"], a["kind"], (0,), a.get("agree_sha256", ""),
                                          added_ms=g["ts"])
    st.components = dict(g["components"])
    pub_of = published or (lambda c: published_pub(circles_dir, c))
    ctr_env: dict = {}
    # the approvers chain first: every other record's key is checked against it
    order = ["approvers"] + [c for c in chains if c != "approvers"]
    for chain in order:
        st.heads[chain] = gh
        st.positions[chain] = {gh: 0}
        d = os.path.join(circles_dir, "log", chain)
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".cbor"))
        except OSError as e:                            # stack-init makes all four: a chain nobody can see is no empty one
            raise ChainError(f"log/{chain} cannot be read") from e
        if len(names) > MAX_RECORDS:
            raise ChainError("too many records")
        for i, name in enumerate(names, start=1):
            if name != f"{i:010d}.cbor":
                raise ChainError(f"{chain}: a record is missing before {name}")
            raw = _read(os.path.join(d, name))
            r = _parse_record(raw, chain, i)
            if r["prev"] != st.heads[chain]:
                raise ChainError(f"{chain} #{i} does not follow the record before it")
            env = r["env"]
            try:
                P.check_env(env)
            except P.ProtoError as e:
                raise ChainError(f"{chain} #{i}: {e}") from e
            # the signer saw this chain at env.heads[chain]: it must be this record's predecessor or older
            if env["heads"][chain] not in st.positions[chain]:
                raise ChainError(f"{chain} #{i} was signed against a head this chain never had")
            ap = st.approvers_seq_of(env["heads"]["approvers"]) if chain != "approvers" else \
                st.positions["approvers"].get(env["heads"]["approvers"])
            if ap is None:
                raise ChainError(f"approvers #{i} was signed against a head this chain never had")
            at = env["ts"]
            if chain == "approvers":
                if st.approvers_ts is not None and env["ts"] < st.approvers_ts - APPROVER_BACK_MS:
                    raise ChainError(f"approvers #{i} is signed more than 5 seconds before the newest approvers "
                                     "record (env.ts goes back)")
                st.approvers_ts = at = st.approvers_at(env["ts"])
                _settle_by(st, at, i)                   # what had taken effect by the time this record was signed
            signer = st.approvers.get(env["key"])
            # valid where the signer stood, and not revoked anywhere this chain has already acknowledged; a suspended
            # signer only narrows
            narrowing = narrows(chain, r["leaf"].get("op"), r["leaf"].get("body"))
            if signer is None or not st.key_valid(env["key"], ap, narrowing):
                raise ChainError(f"{chain} #{i} is not signed by a valid approver")
            acked = _acknowledged(st, chain)
            if signer.revoked_at is not None and signer.revoked_at <= acked:
                raise ChainError(f"{chain} #{i} is signed by a key revoked before it")
            if not narrowing and st.suspended(env["key"], acked):
                raise ChainError(f"{chain} #{i} is signed by a key suspended before it")
            if st.removed_by(env["key"], at):           # a waited revocation or a rotation is in effect at its due
                raise ChainError(f"{chain} #{i} is signed after its key was removed")   # time, on every chain
            if not P.verify_leaf(env, r["leaf"], r["index"], r["path"], r["sig"], signer.pub):
                raise ChainError(f"{chain} #{i}: the signature does not verify")
            c = P.commitment(env).hex()
            seen = ctr_env.setdefault(env["key"], {})
            if seen.get(env["ctr"], c) != c:
                raise ChainError(f"{chain} #{i} reuses a counter")
            seen[env["ctr"]] = c
            leaf = r["leaf"]
            vk = (chain, leaf["obj"])
            if leaf["base_version"] != st.versions.get(vk, 0):
                raise ChainError(f"{chain} #{i} is stale (base_version)")
            st.versions[vk] = leaf["base_version"] + 1
            rec = Record(chain, i, record_hash(r), r["prev"], env, leaf, r["index"], r["path"], r["sig"])
            if chain == "approvers" and not rec.in_batch:
                try:
                    _apply_approver(st, rec, pub_of)
                except P.ProtoError as e:               # a key that is not base64url or not a point: refused
                    raise ChainError(f"approvers #{i}: {e}") from e
            st.records[chain].append(rec)
            st.heads[chain] = rec.hash
            st.positions[chain][rec.hash] = i
    return st


def is_int(x) -> bool:
    """A real integer: never a bool (in Python True == 1) nor a float. Every seq, position and version a record names
    is one, as every typed reader decodes it (PROTOCOL.md §4)."""
    return type(x) is int


def _acknowledged(st: State, chain: str) -> int:
    """The newest approvers position any earlier record of this chain was signed against."""
    best = 0
    for rec in st.records[chain]:
        best = max(best, st.positions["approvers"].get(rec.env["heads"]["approvers"], 0))
    return best


def _seasoned(a: Approver, at_ms: int) -> bool:
    """A hardware approver enrolled more than APPROVER_WAIT_MS before `at_ms`."""
    return a.kind == "hardware" and at_ms - a.added_ms > APPROVER_WAIT_MS


def _removed(st: State, key: str, at_ms: int) -> bool:
    """Revoked, or gone by `at_ms` through a rotation or a recovery-key revocation that had taken effect."""
    a = st.approvers.get(key)
    return a is None or a.revoked_at is not None or st.removed_by(key, at_ms)


def approver_rule(st: State, key: str, op: str, body: dict, ts: int, now_ms: int | None = None) -> dict:
    """The approvers chain's rules for one change signed by `key` at `ts` (docs/CIRCLES.md §8.2, "Revoking an
    approver" and "What the recovery key may revoke"; PROTOCOL.md §4). Every reader applies it on replay; desk-core
    calls it with its clock (`now_ms`) before it takes an approvers change, so a change signed later than
    APPROVER_AHEAD_MS after it, or longer than APPROVER_SKEW_MS before it, is refused there: the chain takes no future
    ts. Every time rule below reads the change's time as st.approvers_at(ts), the newest the chain has seen.
    vectors/approvers-fold.json pins every rule.

    Returns what the change does: {"at_once": bool, "effective_ms": int | None, "provisional_until": int,
    "cancels": "rotation" | "revocation" | None}. Raises ApproverRefused with a code:
    - `clock`, `bad_body`: signed more than 2 seconds after the writer's clock or more than 30 seconds before it, or
      a body that is not a map. With a clock the writer judges every time rule twice, at the change's time and at
      its own clock (`_judge`), and refuses with `clock` when the two outcomes differ: a change signed just before
      a due time or a 72-hour edge and sent after it is never taken as if the edge had not passed. A replay has no
      clock and judges at the change's time only (PROTOCOL.md §4, the replay limits);
    - `ts_order`: signed more than APPROVER_BACK_MS before the newest approvers record (env.ts never goes back
      further);
    - `not_recovery`: a rotation not signed by the recovery key;
    - `not_approver`, `suspended`: the signer is gone, or its own revocation is pending (it cancels nothing either);
    - `unknown_key`, `recovery_approver`, `pending`: the revocation names no live approver, the recovery approver
      (replaced only by rotation), or one whose revocation is already pending;
    - `provisional`: a device added through recovery, for APPROVER_WAIT_MS, revokes no older approver and cancels
      nothing;
    - `rotation_pending`: a rotation while another is pending; the first in the chain wins;
    - `bad_cancel`, `not_seasoned`: a cancel of nothing pending (or of what has taken effect, or a seq that is not
      an integer), a rotation's cancel not signed by a device, or a revocation's cancel by a device not enrolled
      more than APPROVER_WAIT_MS ago. A device never cancels its own revocation: it is
      suspended (`suspended`).
    A recovery-key revocation of a hardware approver enrolled more than APPROVER_WAIT_MS ago waits that long
    (`at_once` false); its target is suspended at once. It takes effect at once against one that revoked another
    approver within the last APPROVER_WAIT_MS."""
    def no(code, msg):
        raise ApproverRefused(code, msg)
    if now_ms is not None and ts > now_ms + APPROVER_AHEAD_MS:
        no("clock", "signed after the server's clock: check this device's time, then sign again")
    if now_ms is not None and ts < now_ms - APPROVER_SKEW_MS:
        no("clock", "signed more than 30 seconds before the server's clock: check this device's time, then sign again")
    if not isinstance(body, dict):
        no("bad_body", "a change body is a map")
    if st.approvers_ts is not None and ts < st.approvers_ts - APPROVER_BACK_MS:
        no("ts_order", "signed before the last approvers change: check this device's time, then sign again")
    at = st.approvers_at(ts)
    try:
        out, refused = _judge(st, key, op, body, at, at), None
    except ApproverRefused as e:
        out, refused = None, e
    if now_ms is not None:            # the writer: every time rule again at its own clock, and the same outcome
        try:
            again, code = _judge(st, key, op, body, st.approvers_at(now_ms), at), None
        except ApproverRefused as e:
            again, code = None, e.code
        if (refused.code if refused else None) != code or (out and again and _outcome(out) != _outcome(again)):
            no("clock", "the server's clock gives this change another outcome than the time it was signed: sign "
                        "again at the server's time")
    if refused:
        raise refused
    return out


def _outcome(out: dict) -> tuple:
    """What a change does, apart from the times it records: at once or waiting, provisional or not, what it cancels."""
    return out["at_once"], bool(out["provisional_until"]), out["cancels"]


def _judge(st: State, key: str, op: str, body: dict, t: int, signed: int) -> dict:
    """approver_rule's rules judged at the time `t`; the times the change records (a wait's due time, a provisional
    device's end) count from `signed`, its own time (State.approvers_at). A replay judges at `signed` only."""
    def no(code, msg):
        raise ApproverRefused(code, msg)
    s = st.approvers.get(key)
    if s is None or _removed(st, key, t):
        no("not_approver", "the signer is not an approver")
    if st.suspended(key):
        no("suspended", "a device whose revocation is pending signs no approvers change")
    out = {"at_once": True, "effective_ms": None, "provisional_until": 0, "cancels": None}
    if op == "approver.add":
        if s.kind == "recovery":
            out["provisional_until"] = signed + APPROVER_WAIT_MS
        elif s.provisional_until > t:
            out["provisional_until"] = s.provisional_until       # a provisional device's device stays provisional
        return out
    if op == "approver.revoke":
        k = body.get("key")
        x = st.approvers.get(k) if isinstance(k, str) else None      # an int, null or a list names no key
        if x is None or _removed(st, x.key, t):
            no("unknown_key", "revokes an unknown key")
        if x.kind == "recovery":
            no("recovery_approver", "the recovery approver is replaced only by recovery.rotate")
        # a device added through recovery revokes no older approver for 72 hours, whatever is pending: else the
        # recovery key revokes a device (it waits), adds its own, and that one revokes the device at once
        if s.provisional_until > t and x.added[0] < s.added[0]:
            no("provisional", "a device added through recovery revokes no older approver for 72 hours")
        if any(r["target"] == x.key and r["cancelled"] is None for r in st.pending_revocations):
            if s.kind == "recovery":
                no("pending", "its revocation is already pending")
            return out                                            # a device revokes it at once
        if s.kind == "recovery" and _seasoned(x, t) \
                and not (x.last_revoke_ms is not None and t - x.last_revoke_ms < APPROVER_WAIT_MS):
            out.update(at_once=False, effective_ms=signed + APPROVER_WAIT_MS)
        return out
    if op == "recovery.rotate":
        if s.kind != "recovery":
            no("not_recovery", "a rotation is signed with the old recovery key")
        if any(r["cancelled"] is None and r["effective_ms"] > t for r in st.pending_rotations):
            no("rotation_pending", "another rotation is pending: the first in the chain wins")
        return out
    if op == "recovery.cancel":
        if s.provisional_until > t:
            no("provisional", "a device added through recovery cancels nothing for 72 hours")
        seq = body.get("seq")
        if not is_int(seq):                       # {seq: true} is no seq 1, nor is "1"
            no("bad_cancel", "a cancel names a pending change by its seq, an integer")
        rot = next((r for r in st.pending_rotations if r["seq"] == seq), None)
        rev = next((r for r in st.pending_revocations if r["seq"] == seq), None)
        live = rot or rev
        if live is None or live["cancelled"] is not None or live["effective_ms"] <= t or live.get("overtaken"):
            no("bad_cancel", "nothing pending to cancel")
        if rot is not None:                       # a device, not provisional: never the recovery key, which would
            if s.kind != "hardware":              # veto every rotation away from a leaked code
                no("bad_cancel", "a rotation is cancelled by a device, never by the recovery key")
            out["cancels"] = "rotation"
            return out
        if not _seasoned(s, t):            # (its own target is suspended, so it never gets here: see above)
            no("not_seasoned", "a revocation is cancelled by a device enrolled more than 72 hours ago")
        out["cancels"] = "revocation"
        return out
    return out


def _apply_approver(st: State, rec: Record, pub_of) -> None:
    op, b, i = rec.op, rec.body, rec.seq
    signer = st.approvers[rec.env["key"]]
    try:
        rule = approver_rule(st, signer.key, op, b, rec.env["ts"]) \
            if op in ("approver.add", "approver.revoke", "recovery.rotate", "recovery.cancel") else None
    except ApproverRefused as e:
        raise ChainError(f"approvers #{i}: {e}") from e
    at = st.approvers_at(rec.env["ts"])                    # when it takes effect (verify has counted this record)
    if op == "approver.add":
        if set(b) != {"key", "pub", "kind", "agree_sha256", "wraps_sha256"} or b["kind"] != "hardware" \
                or not isinstance(b["key"], str) or not isinstance(b["pub"], str) \
                or P.key_id(b["pub"]) != b["key"] or b["key"] in st.approvers \
                or not P.sha_ok(b["agree_sha256"]) or not P.sha_ok(b["wraps_sha256"]):
            raise ChainError(f"approvers #{i}: a bad approver.add")
        try:
            P.load_pub(b["pub"])              # a chain that names no real key stops every reader that loads it, for good
        except P.ProtoError as e:
            raise ChainError(f"approvers #{i}: an approver.add whose pub is no P-256 point") from e
        if any(a.agree_sha256 == b["agree_sha256"] for a in st.approvers.values()):
            raise ChainError(f"approvers #{i}: another device named that key-agreement key")
        via = signer.key if signer.kind == "recovery" else signer.via if rule["provisional_until"] else ""
        st.approvers[b["key"]] = Approver(b["key"], b["pub"], "hardware", (i,), b["agree_sha256"], via, added_ms=at,
                                          provisional_until=rule["provisional_until"])
    elif op == "approver.revoke":
        if set(b) != {"key", "audit_pub", "wraps_sha256"} or not P.sha_ok(b["wraps_sha256"]):
            raise ChainError(f"approvers #{i}: a revocation is {{key, audit_pub, wraps_sha256}}")
        _new_audit_pub(st, i, b["audit_pub"], None)
        target = st.approvers[b["key"]]
        signer.last_revoke_ms = at
        if rule["at_once"]:
            target.revoked_at = i                              # a device may retire itself
            for r in st.pending_revocations:
                if r["target"] == target.key and r["cancelled"] is None:
                    r["settled"] = r["overtaken"] = True     # nothing of it is left to cancel: its target is gone
        else:
            st.pending_revocations.append({"seq": i, "target": target.key, "by": signer.key,
                                           "effective_ms": rule["effective_ms"], "cancelled": None})
    elif op == "component.add":
        name, pub = b.get("name"), b.get("pub")
        if not isinstance(name, str) or name not in P.COMPONENTS or not isinstance(pub, str):
            raise ChainError(f"approvers #{i}: unknown component")
        P.load_pub(pub)
        if pub_of(name) != pub:
            raise ChainError(f"approvers #{i}: {name}'s key is not the one it published")
        st.components[name] = pub
    elif op == "recovery.rotate":
        if set(b) != {"new", "recovery_pub", "audit_pub", "wraps_sha256", "blob_sha256"} \
                or not P.sha_ok(b["wraps_sha256"]) or not P.sha_ok(b["blob_sha256"]):
            raise ChainError(f"approvers #{i}: a rotation is {{new, recovery_pub, audit_pub, wraps_sha256, "
                             "blob_sha256}")
        new = b["new"]
        if not isinstance(new, dict) or set(new) != {"key", "pub"} or not isinstance(new["key"], str) \
                or not isinstance(new["pub"], str) or P.key_id(new["pub"]) != new["key"] or new["key"] in st.approvers:
            raise ChainError(f"approvers #{i}: a bad new recovery key")
        if not P.xwing_ok(b["recovery_pub"]):
            raise ChainError(f"approvers #{i}: recovery_pub is not an X-Wing key")
        rot = {"seq": i, "effective_ms": at + RECOVERY_DELAY_MS, "recovery_pub": b["recovery_pub"],
               "old": signer.key, "new": new, "cancelled": None}
        _new_audit_pub(st, i, b["audit_pub"], rot)
        st.pending_rotations.append(rot)
    elif op == "recovery.cancel":
        # a cancelled revocation gives its target the audit keys it missed while suspended; a cancelled rotation sets a
        # new audit key, so the cancelled recovery key opens nothing sealed afterwards
        rotation = rule["cancels"] == "rotation"
        want = {"seq", "audit_pub", "wraps_sha256"} if rotation else {"seq", "wraps_sha256"}
        if set(b) != want or not P.sha_ok(b["wraps_sha256"]):
            raise ChainError(f"approvers #{i}: this cancel is {{{', '.join(sorted(want))}}}")
        if rotation:
            _new_audit_pub(st, i, b["audit_pub"], None)
        pending = st.pending_rotations if rotation else st.pending_revocations
        next(r for r in pending if r["seq"] == b["seq"])["cancelled"] = i
    else:
        raise ChainError(f"approvers #{i}: {op} does not belong in this chain")


def _new_audit_pub(st: State, i: int, pub, rotation: dict | None) -> None:
    """A revocation, a rotation or a rotation's cancel sets a new audit key: an X-Wing key that was never an audit key of this chain, so
    none that a revoked device holds comes back."""
    if not P.xwing_ok(pub) or pub in [g["pub"] for g in st.audit_gens]:
        raise ChainError(f"approvers #{i}: audit_pub is not a new X-Wing key")
    st.audit_gens.append({"seq": i, "pub": pub, "rotation": rotation})


def _settle_by(st: State, now_ms: int, at_seq: int | None) -> None:
    """Rotations whose day, and recovery-key revocations whose 72 hours, had passed by `now_ms`: the old recovery key
    and each target are revoked at approvers position `at_seq` (None: at the record that began it), and the new
    recovery key takes its place."""
    for r in st.pending_rotations:
        if r["cancelled"] is not None or r["effective_ms"] > now_ms or r.get("settled"):
            continue
        old = st.approvers.get(r["old"])
        if old and old.revoked_at is None:
            old.revoked_at = r["seq"] if at_seq is None else at_seq
        st.approvers[r["new"]["key"]] = Approver(r["new"]["key"], r["new"]["pub"], "recovery", (r["seq"],),
                                                 added_ms=r["effective_ms"])
        st.recovery_pub = r["recovery_pub"]
        r["settled"] = True
    for r in st.pending_revocations:
        if r["cancelled"] is not None or r["effective_ms"] > now_ms or r.get("settled"):
            continue
        t = st.approvers.get(r["target"])
        if t and t.revoked_at is None:
            t.revoked_at = r["seq"] if at_seq is None else at_seq
        r["settled"] = True


def settle_rotations(st: State, now_ms: int) -> None:
    """After verify: rotations and recovery-key revocations whose wait has passed by `now_ms` take effect. The old
    recovery key and each target are revoked from the record that began them; the new recovery key takes its place.
    (On replay, verify settles what had passed by each approvers record's own time, at that record.)"""
    _settle_by(st, now_ms, None)


# ------------------------------------------------------------------------------------------------ marks

FIRST_MARKS_MS = 60 * 60 * 1000                 # a genesis this fresh at a reader's first look needs no heads.accept


def _never_marked(circles_dir: str, reader: str) -> bool:
    d = os.path.join(circles_dir, "marks", reader)
    return not any(os.path.exists(os.path.join(d, n)) for n in (*(f"{c}.json" for c in P.CHAINS), "mark.cbor"))


def looks_again_at(circles_dir: str, reader: str, st: State, now_ms: int) -> int | None:
    """The genesis' own time, while a reader that has written no mark yet is still before it by its own clock (the
    owner's device is a little fast): its first look comes then, and a reader must look at that time by itself, for
    nothing else will change. None: it needs no such look."""
    at = st.genesis["ts"]
    if now_ms >= at or not _never_marked(circles_dir, reader):
        return None
    try:
        with open(os.path.join(circles_dir, "marks", reader, "restored.json"), encoding="utf-8") as f:
            return None if json.load(f).get("genesis") == st.fingerprint else at
    except (OSError, ValueError, AttributeError):
        return at


def _look(circles_dir: str, reader: str, st: State, now_ms: int, write: bool) -> dict | None:
    """When this reader found its marks missing under this genesis, and whether it had never written any:
    marks/<reader>/restored.json {at, genesis, first}, kept until every mark is there. One about another genesis
    (a reset) counts as none. None: a first look before the genesis' own time (a phone's clock a little fast) is no
    look yet, so nothing is noted; looks_again_at says when it is one."""
    d = os.path.join(circles_dir, "marks", reader)
    path = os.path.join(d, "restored.json")
    try:
        with open(path, encoding="utf-8") as f:
            look = json.load(f)
        if not isinstance(look, dict) or not is_int(look.get("at")):
            raise ValueError
        if look.get("genesis") == st.fingerprint:
            return look
    except FileNotFoundError:
        pass
    except ValueError as e:
        raise ChainError(f"{reader}'s restored.json is unreadable") from e
    first = _never_marked(circles_dir, reader)
    if first and now_ms < st.genesis["ts"]:
        return None
    look = {"at": now_ms, "genesis": st.fingerprint, "first": first}
    if write:
        write_atomic(path, json.dumps(look).encode())
    return look


def _fresh_set_up(st: State, look: dict) -> bool:
    """A reader that never wrote a mark takes the chains of a genesis signed at most an hour before it first looked."""
    return look.get("first") is True and 0 <= look["at"] - st.genesis["ts"] <= FIRST_MARKS_MS


def check_marks(circles_dir: str, reader: str, st: State, write: bool = True, now_ms: int | None = None,
                chains=P.CHAINS) -> dict:
    """Refuse any chain behind this reader's mark; then move the mark up. Returns {chain: "ok" | "missing"}.

    A missing mark (after a restore) means nothing is released until an approver signs the current heads: the reader
    notes when it first found its marks missing (_look), and accepts the chains only through a `heads.accept` in
    `release` signed after that moment that names the chains' heads at its own position (_names_its_heads; PROTOCOL.md
    §4). Until then every chain without a mark stays "missing" and no mark is written. Only a fresh set-up needs no
    `heads.accept` (_fresh_set_up). A folder emptied within that hour looks the same to the reader: the rule's limit."""
    import time
    out = {}
    d = os.path.join(circles_dir, "marks", reader)
    restored = os.path.join(d, "restored.json")
    accepted = True
    if any(not os.path.exists(os.path.join(d, f"{c}.json")) for c in chains):
        look = _look(circles_dir, reader, st, int(time.time() * 1000) if now_ms is None else now_ms, write)
        accepted = look is not None and (_fresh_set_up(st, look) or _accepted_since(st, look["at"], chains))
    for chain in chains:
        path = os.path.join(d, f"{chain}.json")
        try:
            with open(path, encoding="utf-8") as f:
                m = json.load(f)
        except FileNotFoundError:
            out[chain] = "ok" if accepted else "missing"
            m = None
        except (OSError, ValueError) as e:
            raise ChainError(f"{reader}'s mark for {chain} is unreadable") from e
        if m is not None:
            if not isinstance(m, dict) or not is_int(m.get("seq")) or m["seq"] < 0 or not isinstance(m.get("head"), str):
                raise ChainError(f"{reader}'s mark for {chain} is unreadable")
            seq, head = m["seq"], m["head"]
            if st.seq(chain) < seq:
                raise ChainError(f"{chain} is behind {reader}'s mark")
            here = st.records[chain][seq - 1].hash if seq else st.fingerprint
            if here != head:
                raise ChainError(f"{chain} was rewritten below {reader}'s mark")
            out[chain] = "ok"
    if write and all(v == "ok" for v in out.values()):
        for chain in chains:
            write_atomic(os.path.join(d, f"{chain}.json"),
                         json.dumps({"seq": st.seq(chain), "head": st.heads[chain]}).encode())
        try:
            os.unlink(restored)
        except FileNotFoundError:
            pass
    return out


def _accepted_since(st: State, at_ms: int, chains=P.CHAINS) -> bool:
    """The newest heads.accept signed after the reader found its marks missing, if it names the chains' heads at its
    own position."""
    for rec in reversed(st.records["release"]):
        if rec.in_batch:
            continue                                  # signed in a batch of decisions: no reader applies it
        if rec.op != "heads.accept" or rec.env["ts"] <= at_ms:
            continue
        return _names_its_heads(st, rec, chains)
    return False


def _names_its_heads(st: State, rec: Record, chains=P.CHAINS) -> bool:
    """A heads.accept vouches only for the heads the chains had when it was written, never for older ones: on
    `release` the head it names is its own predecessor; on every other chain each record after the head it names was
    signed against a `release` head at or after the heads.accept, so it came after it. `seqs` names the same
    positions. desk-core takes it only naming the current heads (core_desk.verify_envelope)."""
    heads, seqs = rec.body.get("heads"), rec.body.get("seqs")
    if not isinstance(heads, dict) or not isinstance(seqs, dict):
        return False
    for c in chains:
        h = heads.get(c)
        if not isinstance(h, str) or h not in st.positions[c] or not is_int(seqs.get(c)) \
                or seqs[c] != st.positions[c][h]:
            return False
        if c == "release":
            if h != rec.prev:
                return False
            continue
        for later in st.records[c][st.positions[c][h]:]:
            seen = st.positions["release"].get(later.env["heads"]["release"])
            if seen is None or seen < rec.seq:
                return False
    return True


# ------------------------------------------------------------------------------------------------ writing (desk-core)

def append(circles_dir: str, signed: dict, st: State | None = None) -> list[Record]:
    """Append every change leaf of a signed envelope {env, leaves:[{leaf, index, path}], sig} to its chain, then
    re-verify. Only desk-core calls this (one writer). Returns the new records."""
    st = st or verify(circles_dir)
    out = []
    staged = []
    heads = dict(st.heads)
    seqs = {c: st.seq(c) for c in P.CHAINS}
    for item in signed["leaves"]:
        leaf = item["leaf"]
        if leaf.get("t") != "change":
            continue
        chain = leaf.get("chain")
        if chain not in P.CHAINS:
            raise ChainError("a change names no chain")
        seqs[chain] += 1
        rec = {"v": P.VERSION, "chain": chain, "seq": seqs[chain], "prev": heads[chain], "env": signed["env"],
               "leaf": leaf, "index": item["index"], "path": item["path"], "sig": signed["sig"]}
        raw = P.dcbor(rec)
        heads[chain] = record_hash(rec)
        staged.append((record_path(circles_dir, chain, seqs[chain]), raw))
    for path, raw in staged:
        if os.path.exists(path):
            raise ChainError("a record is already there")
    written = []
    try:
        for path, raw in staged:
            write_atomic(path, raw)
            written.append(path)
        st2 = verify(circles_dir)
    except Exception:
        for path in reversed(written):
            os.unlink(path)
        raise
    for path, _ in staged:
        chain = os.path.basename(os.path.dirname(path))
        seq = int(os.path.basename(path)[:10])
        out.append(st2.records[chain][seq - 1])
    return out
