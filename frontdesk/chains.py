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


class ChainError(Exception):
    """A chain, a record or the genesis failed verification. Fail closed."""


@dataclass
class Approver:
    key: str
    pub: str
    kind: str                       # hardware | recovery
    added: tuple                    # (chain position in approvers: seq; 0 = genesis)
    revoked_at: int | None = None   # approvers seq of the revocation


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
    audit_pub: str = ""
    pending_rotations: list = field(default_factory=list)
    records: dict = field(default_factory=lambda: {c: [] for c in P.CHAINS})
    heads: dict = field(default_factory=dict)            # chain -> hex head (the genesis hash when empty)
    positions: dict = field(default_factory=dict)        # chain -> {head hex: seq}
    versions: dict = field(default_factory=dict)         # (chain, obj) -> version

    def seq(self, chain: str) -> int:
        return len(self.records[chain])

    def key_valid(self, key: str, at_approvers_seq: int | None = None) -> bool:
        """A key is valid at an approvers position if it was added at or before it and not revoked at or before it.
        With no position: valid now (the current head)."""
        a = self.approvers.get(key)
        if a is None:
            return False
        pos = self.seq("approvers") if at_approvers_seq is None else at_approvers_seq
        return a.added[0] <= pos and (a.revoked_at is None or a.revoked_at > pos)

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
        if set(a) != {"key", "pub", "kind"} or P.key_id(a["pub"]) != a["key"]:
            raise ChainError("an approver's key id does not match its key")
        P.load_pub(a["pub"])
    if not isinstance(g["components"], dict):
        raise ChainError("components is a map")
    for name, pub in g["components"].items():
        if name not in P.COMPONENTS:
            raise ChainError(f"unknown component {name}")
        P.load_pub(pub)
    for k in ("audit_pub", "recovery_pub"):
        if len(P.unb64u(g[k])) != 1216:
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
    if not isinstance(r, dict) or set(r) != RECORD_KEYS or r["v"] != P.VERSION or r["chain"] != chain \
            or r["seq"] != seq:
        raise ChainError(f"{chain} #{seq} has the wrong fields or position")
    leaf = r["leaf"]
    if not isinstance(leaf, dict) or leaf.get("t") != "change" or leaf.get("chain") != chain:
        raise ChainError(f"{chain} #{seq} is not a change for this chain")
    if set(leaf) != {"t", "salt", "chain", "op", "obj", "base_version", "body"} or not isinstance(leaf["op"], str) \
            or not isinstance(leaf["obj"], str) or not isinstance(leaf["base_version"], int) \
            or not isinstance(leaf["body"], dict):
        raise ChainError(f"{chain} #{seq}: a change leaf is {{t, salt, chain, op, obj, base_version, body}}")
    return r


def verify(circles_dir: str, chains=P.CHAINS, published=None) -> State:
    """Replay the chains from the genesis. `published(component)` gives a component's own published key (default:
    pub/<component>/key.pub); a component.add that differs from it is refused (§8.2)."""
    g, graw = load_genesis(circles_dir)
    gh = P.fingerprint(graw)
    st = State(genesis=g, fingerprint=gh, recovery_pub=g["recovery_pub"], audit_pub=g["audit_pub"])
    for a in g["approvers"]:
        st.approvers[a["key"]] = Approver(a["key"], a["pub"], a["kind"], (0,))
    st.components = dict(g["components"])
    pub_of = published or (lambda c: published_pub(circles_dir, c))
    ctr_env: dict = {}
    # the approvers chain first: every other record's key is checked against it
    order = ["approvers"] + [c for c in chains if c != "approvers"]
    for chain in order:
        st.heads[chain] = gh
        st.positions[chain] = {gh: 0}
        d = os.path.join(circles_dir, "log", chain)
        names = sorted(n for n in os.listdir(d) if n.endswith(".cbor")) if os.path.isdir(d) else []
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
            signer = st.approvers.get(env["key"])
            # valid where the signer stood, and not revoked anywhere this chain has already acknowledged
            if signer is None or not st.key_valid(env["key"], ap):
                raise ChainError(f"{chain} #{i} is not signed by a valid approver")
            if signer.revoked_at is not None and signer.revoked_at <= _acknowledged(st, chain):
                raise ChainError(f"{chain} #{i} is signed by a key revoked before it")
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
                _apply_approver(st, rec, pub_of)
            st.records[chain].append(rec)
            st.heads[chain] = rec.hash
            st.positions[chain][rec.hash] = i
    return st


def _acknowledged(st: State, chain: str) -> int:
    """The newest approvers position any earlier record of this chain was signed against."""
    best = 0
    for rec in st.records[chain]:
        best = max(best, st.positions["approvers"].get(rec.env["heads"]["approvers"], 0))
    return best


def _apply_approver(st: State, rec: Record, pub_of) -> None:
    op, b, i = rec.op, rec.body, rec.seq
    signer = st.approvers[rec.env["key"]]
    if op == "approver.add":
        if set(b) - {"key", "pub", "kind", "audit_wrap"} or b.get("kind") != "hardware" \
                or P.key_id(b.get("pub", "")) != b.get("key") or b["key"] in st.approvers:
            raise ChainError(f"approvers #{i}: a bad approver.add")
        st.approvers[b["key"]] = Approver(b["key"], b["pub"], "hardware", (i,))
    elif op == "approver.revoke":
        target = st.approvers.get(b.get("key"))
        if target is None or target.revoked_at is not None:
            raise ChainError(f"approvers #{i}: revokes an unknown key")
        if target.kind == "recovery":
            raise ChainError(f"approvers #{i}: the recovery approver is replaced only by recovery.rotate")
        if target.key == signer.key:
            pass                                               # a device may retire itself
        target.revoked_at = i
    elif op == "component.add":
        name, pub = b.get("name"), b.get("pub")
        if name not in P.COMPONENTS:
            raise ChainError(f"approvers #{i}: unknown component")
        P.load_pub(pub)
        if pub_of(name) != pub:
            raise ChainError(f"approvers #{i}: {name}'s key is not the one it published")
        st.components[name] = pub
    elif op == "recovery.rotate":
        if signer.kind != "recovery":
            raise ChainError(f"approvers #{i}: a rotation is signed with the old recovery key")
        new = b.get("new") or {}
        if P.key_id(new.get("pub", "")) != new.get("key") or new.get("key") in st.approvers:
            raise ChainError(f"approvers #{i}: a bad new recovery key")
        for k in ("recovery_pub", "audit_pub"):
            if len(P.unb64u(b.get(k, ""))) != 1216:
                raise ChainError(f"approvers #{i}: {k} is not an X-Wing key")
        st.pending_rotations.append({"seq": i, "effective_ms": rec.env["ts"] + RECOVERY_DELAY_MS,
                                     "recovery_pub": b["recovery_pub"], "audit_pub": b["audit_pub"],
                                     "old": signer.key, "new": new, "cancelled": False})
    elif op == "recovery.cancel":
        target = next((r for r in st.pending_rotations if r["seq"] == b.get("seq")), None)
        if target is None or signer.kind != "hardware":
            raise ChainError(f"approvers #{i}: a bad cancel")
        target["cancelled"] = True
    else:
        raise ChainError(f"approvers #{i}: {op} does not belong in this chain")


def settle_rotations(st: State, now_ms: int) -> None:
    """Rotations whose day has passed: the old recovery key is revoked and the new one takes its place."""
    for r in st.pending_rotations:
        if r["cancelled"] or r["effective_ms"] > now_ms or r.get("settled"):
            continue
        old = st.approvers.get(r["old"])
        if old and old.revoked_at is None:
            old.revoked_at = r["seq"]
        st.approvers[r["new"]["key"]] = Approver(r["new"]["key"], r["new"]["pub"], "recovery", (r["seq"],))
        st.recovery_pub, st.audit_pub = r["recovery_pub"], r["audit_pub"]
        r["settled"] = True


# ------------------------------------------------------------------------------------------------ marks

def check_marks(circles_dir: str, reader: str, st: State, write: bool = True, now_ms: int | None = None,
                chains=P.CHAINS) -> dict:
    """Refuse any chain behind this reader's mark; then move the mark up. Returns {chain: "ok" | "missing"}.

    A missing mark (after a restore) means nothing is released until an approver signs the current heads: the reader
    notes when it first found its marks missing (restored.json; a first start is treated the same: the app signs the
    heads once at first run), and accepts the chains only through a `heads.accept`
    in `release` signed after that moment whose heads are all in the chains (PROTOCOL.md §4). Until then every chain
    without a mark stays "missing" and no mark is written."""
    import time
    out = {}
    d = os.path.join(circles_dir, "marks", reader)
    restored = os.path.join(d, "restored.json")
    if any(not os.path.exists(os.path.join(d, f"{c}.json")) for c in chains):
        if not os.path.exists(restored):
            at = now_ms if now_ms is not None else int(time.time() * 1000)
            if write:
                write_atomic(restored, json.dumps({"at": at}).encode())
        else:
            with open(restored, encoding="utf-8") as f:
                at = int(json.load(f)["at"])
        accepted = _accepted_since(st, at, chains)
    else:
        accepted = True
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
            seq, head = int(m["seq"]), str(m["head"])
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
    """A heads.accept signed after the reader found its marks missing, naming heads every chain has."""
    for rec in reversed(st.records["release"]):
        if rec.in_batch:
            continue                                  # signed in a batch of decisions: no reader applies it
        if rec.op != "heads.accept" or rec.env["ts"] <= at_ms:
            continue
        heads = rec.body.get("heads") or {}
        return all(isinstance(heads.get(c), str) and heads[c] in st.positions[c] for c in chains)
    return False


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
