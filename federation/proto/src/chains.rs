// SPDX-License-Identifier: AGPL-3.0-only
//! The genesis and the four owner-signed chains, replayed from the genesis by this reader itself
//! (docs/CIRCLES.md §8.2; a port of frontdesk/chains.py, checked against frontdesk/vectors/chain.json).
//!
//!   anchor/genesis.cbor               the genesis bundle
//!   log/<chain>/<seq %010d>.cbor      {v, chain, seq, prev, env, leaf, index, path, sig}
//!   marks/<reader>/<chain>.json       {seq, head}: this reader's high-water mark, never backed up
//!   pub/<component>/key.pub           each component's own published key
//!
//! desk-core writes the files and is never trusted: a compromised desk-core cannot add a key or a record that
//! federation or fed-signer would accept. Anything that does not verify is an error, and the reader releases
//! nothing.

use crate::approval::{check_env, commitment, signed_message, Approval, ApprovalError, SignedLeaf, CHAINS, DECIDE_BATCH};
use crate::crypto::{h, p256_key_id, p256_verify, unb64};
use crate::dcbor;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::{Path, PathBuf};
use thiserror::Error;

pub const MAX_RECORDS: usize = 1_000_000;
pub const RECOVERY_DELAY_MS: i64 = 24 * 3600 * 1000;
/// A device the recovery key adds is provisional this long, and the recovery key's revocation of a device enrolled
/// longer ago waits this long (frontdesk/chains.py APPROVER_WAIT_MS; docs/CIRCLES.md §8.2).
pub const APPROVER_WAIT_MS: i64 = 72 * 3600 * 1000;
/// A writer refuses an approvers change (or a heads.accept) signed longer than this before its own clock
/// (approver_rule's `now_ms`)...
pub const APPROVER_SKEW_MS: i64 = 30 * 1000;
/// ... or signed later than this after it: the approvers chain takes no future ts.
pub const APPROVER_AHEAD_MS: i64 = 2 * 1000;
/// An approvers record may be signed this much before the newest one on the chain (and takes effect at the newest).
pub const APPROVER_BACK_MS: i64 = 5 * 1000;
/// What a device whose recovery-key revocation is pending may still sign, outside the approvers chain: narrowings.
pub const SUSPENDED_MAY: [&str; 3] = ["stop.all", "asker.revoke", "asker.suspend"];

/// A change a suspended device may still sign (frontdesk/chains.py narrows): stop.all, asker.revoke, or an
/// asker.suspend that suspends (`on` exactly true; `on: false` lifts a suspension, a widening). Never an approvers
/// change (docs/CIRCLES.md §8.2; PROTOCOL.md §4).
pub fn narrows(chain: &str, op: &str, body: &Value) -> bool {
    if chain == "approvers" || !SUSPENDED_MAY.contains(&op) {
        return false;
    }
    op != "asker.suspend" || body["on"] == json!(true)
}
pub const COMPONENTS: [&str; 12] = [
    "desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check", "contour-label",
    "graph-tools", "calendar-horizon", "federation", "fed-signer", "keyring",
];
const XWING_PUB_LEN: usize = 1216;

#[derive(Debug, Error)]
pub enum ChainError {
    #[error("{0}")]
    Bad(String),
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
}

fn bad<T>(s: impl Into<String>) -> Result<T, ChainError> {
    Err(ChainError::Bad(s.into()))
}

#[derive(Debug, Clone)]
pub struct Approver {
    pub key: String,
    pub sec1: Vec<u8>,
    pub kind: String,
    /// a device's key-agreement key, by its sha256 (PROTOCOL.md §14); empty for a recovery key
    pub agree_sha256: String,
    /// the approvers position it was added at (0: the genesis)
    pub added: u64,
    pub revoked_at: Option<u64>,
    /// when it was enrolled: its approver.add's env.ts (the genesis's ts; a rotated-in recovery key's effective time)
    pub added_ms: i64,
    /// added through the recovery key (or by a device that was): until then it revokes no older approver and cancels
    /// nothing
    pub provisional_until: i64,
    /// when it last revoked another approver
    pub last_revoke_ms: Option<i64>,
}

/// A `recovery.rotate`: the new recovery key takes the old one's place RECOVERY_DELAY_MS after it, unless cancelled.
#[derive(Debug, Clone)]
pub struct Rotation {
    pub seq: u64,
    pub effective_ms: i64,
    pub recovery_pub: String,
    /// the recovery key that signed it, and the one that replaces it
    pub old: String,
    pub new_key: String,
    pub new_sec1: Vec<u8>,
    /// the approvers seq of the `recovery.cancel` that cancelled it
    pub cancelled: Option<u64>,
    pub settled: bool,
}

/// The recovery key's revocation of a device enrolled more than APPROVER_WAIT_MS ago: it waits that long, and its
/// target is suspended meanwhile.
#[derive(Debug, Clone)]
pub struct Revocation {
    pub seq: u64,
    pub target: String,
    pub by: String,
    pub effective_ms: i64,
    pub cancelled: Option<u64>,
    pub settled: bool,
    /// a device revoked the target at once meanwhile: the target is gone, and nothing of this is left to cancel
    pub overtaken: bool,
}

/// An audit key the chain set: the genesis's (seq 0), a revocation's, a rotation's or a rotation's cancel's.
#[derive(Debug, Clone)]
pub struct AuditGen {
    pub seq: u64,
    pub audit_pub: String,
    /// the approvers seq of the rotation it comes into force with; None: from its own record on
    pub rotation: Option<u64>,
}

/// What [approver_rule] says one approvers change does.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rule {
    pub at_once: bool,
    pub effective_ms: Option<i64>,
    pub provisional_until: i64,
    pub cancels: Option<&'static str>,
}

/// [approver_rule]'s refusal: `code` is what a route answers with (frontdesk/chains.py ApproverRefused).
#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("{msg}")]
pub struct ApproverRefused {
    pub code: &'static str,
    pub msg: String,
}

#[derive(Debug, Clone)]
pub struct Record {
    pub chain: String,
    pub seq: u64,
    pub hash: String,
    pub env: serde_json::Map<String, Value>,
    pub leaf: Value,
}

impl Record {
    pub fn op(&self) -> &str {
        self.leaf["op"].as_str().unwrap_or("")
    }
    pub fn obj(&self) -> &str {
        self.leaf["obj"].as_str().unwrap_or("")
    }
    pub fn body(&self) -> &Value {
        &self.leaf["body"]
    }
    /// Signed in a batch of decisions (`asks.decide`): it stays on its chain and no reader applies it, on any chain
    /// (PROTOCOL.md §2). One card's change leaves come under `asks.decide1`.
    pub fn in_batch(&self) -> bool {
        self.env["op"].as_str() == Some(DECIDE_BATCH)
    }
}

/// A peer bound at pairing (`asker.peer`, askers chain): obj = asker id, body {person, root: <root fp>}.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PeerBinding {
    pub asker: String,
    pub person: String,
    pub root_fp: String,
    pub revoked: bool,
    /// `asker.suspend {on: true}`: a hold on new answers, not a revoke. The binding stays and asks still come in; only
    /// `asker.suspend {on: false}` lifts it (a repeated `asker.peer` keeps it), as desk-core's fold
    /// (frontdesk/vectors/askers-fold.json).
    pub suspended: bool,
}

/// The refusal code of a co-signature held because the asker is suspended (desk-core's SUSPENDED): retryable once the
/// owner lifts it, never a failed answer.
pub const HELD_SUSPENDED: &str = "asker_suspended";

#[derive(Debug, Clone)]
pub struct State {
    pub fingerprint: String,
    pub approvers: BTreeMap<String, Approver>,
    pub components: BTreeMap<String, String>,
    pub recovery_pub: String,
    /// every audit key the chain set, in its order: none comes back
    pub audit_gens: Vec<AuditGen>,
    pub rotations: Vec<Rotation>,
    pub revocations: Vec<Revocation>,
    pub records: BTreeMap<String, Vec<Record>>,
    pub heads: BTreeMap<String, String>,
    /// chain → {head: seq}
    pub positions: BTreeMap<String, HashMap<String, u64>>,
    /// mark state per chain after check_marks: "ok" or "missing"
    pub marks: BTreeMap<String, &'static str>,
    /// the newest env.ts on the approvers chain: when each of its records takes effect ([State::approvers_at])
    pub approvers_ts: Option<i64>,
    pub root_pin: Option<String>,
    pub peers: BTreeMap<String, PeerBinding>,
    /// the hashes of the `stop.all` records no `lift.stop` has named yet
    pub stops: BTreeSet<String>,
}

impl State {
    pub fn seq(&self, chain: &str) -> u64 {
        self.records[chain].len() as u64
    }

    /// When an approvers change signed at `ts` takes effect: the newest time the chain has seen, its own included. A
    /// record dated up to APPROVER_BACK_MS earlier never un-settles or re-orders anything.
    pub fn approvers_at(&self, ts: i64) -> i64 {
        self.approvers_ts.map_or(ts, |n| n.max(ts))
    }

    /// Valid at an approvers position (None: the current head): added at or before it, not revoked at or before it,
    /// and not suspended there (a pending recovery-key revocation) unless what it signs only narrows (SUSPENDED_MAY).
    pub fn key_valid(&self, key: &str, at: Option<u64>, narrowing: bool) -> bool {
        let Some(a) = self.approvers.get(key) else { return false };
        let pos = at.unwrap_or_else(|| self.seq("approvers"));
        a.added <= pos && a.revoked_at.is_none_or(|r| r > pos) && (narrowing || !self.suspended(key, Some(pos)))
    }

    /// A recovery-key revocation of this key is pending at that approvers position, and not cancelled there.
    pub fn suspended(&self, key: &str, at: Option<u64>) -> bool {
        let pos = at.unwrap_or_else(|| self.seq("approvers"));
        self.revocations.iter().any(|r| r.target == key && r.seq <= pos && r.cancelled.is_none_or(|c| c > pos))
    }

    /// A recovery-key revocation of this key, or a rotation away from it, not cancelled and due by `at_ms`: from its
    /// due time the key signs nothing on any chain, whatever approvers record comes after.
    pub fn removed_by(&self, key: &str, at_ms: i64) -> bool {
        self.rotations.iter().any(|r| r.old == key && r.cancelled.is_none() && r.effective_ms <= at_ms)
            || self.revocations.iter().any(|r| r.target == key && r.cancelled.is_none() && r.effective_ms <= at_ms)
    }

    pub fn provisional(&self, key: &str, at_ms: i64) -> bool {
        self.approvers.get(key).is_some_and(|a| a.provisional_until > at_ms)
    }

    pub fn valid_keys(&self) -> Vec<String> {
        self.approvers.keys().filter(|k| self.key_valid(k, None, false)).cloned().collect()
    }

    pub fn effective_recovery_pub(&self, now_ms: i64) -> &str {
        let mut p = self.recovery_pub.as_str();
        for r in &self.rotations {
            if r.cancelled.is_none() && r.effective_ms <= now_ms {
                p = &r.recovery_pub;
            }
        }
        p
    }

    /// The audit key everything for the owner's devices is sealed to: the one set by the newest approvers record that
    /// has taken effect (frontdesk/chains.py effective_audit_pub). Newest by seq: a rotation that takes effect after a
    /// later revocation does not bring back a key the revoked device was given; a cancelled one's is never in force.
    pub fn effective_audit_pub(&self, now_ms: i64) -> &str {
        let due = |g: &&AuditGen| match g.rotation {
            None => true,
            Some(seq) => self.rotations.iter().any(|r| r.seq == seq && r.effective_ms <= now_ms),
        };
        self.audit_gens.iter().rev().find(due).map_or("", |g| g.audit_pub.as_str())
    }

    /// The current heads are what the app last signed against: a restore (marks missing) needs a fresh signature
    /// over exactly them before anything is released.
    pub fn marks_missing(&self) -> bool {
        self.marks.values().any(|m| *m == "missing")
    }

    /// The one check of an approval federation or fed-signer acts on: signed by a key valid where the signer stood
    /// and still valid at this reader's head, against heads this reader has. A key whose recovery-key revocation is
    /// pending (suspended) passes only for an approval that only narrows: every leaf a change that [narrows]. Nothing
    /// it signs leaves, and no decision of it is valid.
    pub fn verify_approval(&self, a: &Approval) -> Result<(), ApprovalError> {
        let ap = *self.positions["approvers"].get(a.head("approvers")).ok_or(ApprovalError::UnknownHead)?;
        for c in ["askers", "release", "changes"] {
            if !self.positions[c].contains_key(a.head(c)) {
                return Err(ApprovalError::UnknownHead);
            }
        }
        if !self.key_valid(a.key(), Some(ap), true) || !self.key_valid(a.key(), None, true) {
            return Err(ApprovalError::UnknownKey);
        }
        let narrowing = a.leaves.iter().all(|l| {
            l.t() == "change"
                && match (l.field("chain").and_then(Value::as_str), l.field("op").and_then(Value::as_str)) {
                    (Some(c), Some(o)) => narrows(c, o, l.field("body").unwrap_or(&Value::Null)),
                    _ => false,
                }
        });
        if !narrowing && (self.suspended(a.key(), None) || self.suspended(a.key(), Some(ap))) {
            return Err(ApprovalError::Suspended);
        }
        a.verify_with(&self.approvers[a.key()].sec1)
    }

    /// After a restore: an approval made against exactly the current heads proves the owner saw them.
    pub fn at_current_heads(&self, a: &Approval) -> bool {
        CHAINS.iter().all(|c| a.head(c) == self.heads[*c])
    }

    /// The owner's brake is on: no answer leaves.
    pub fn stopped(&self) -> bool {
        !self.stops.is_empty()
    }

    pub fn peer_by_fp(&self, fp: &str) -> Option<&PeerBinding> {
        self.peers.values().find(|p| p.root_fp == fp && !p.revoked)
    }
}

fn read_limited(p: &Path, limit: u64) -> Result<Vec<u8>, ChainError> {
    use std::io::Read;
    let mut b = vec![];
    std::fs::File::open(p)?.take(limit + 1).read_to_end(&mut b)?;
    if b.len() as u64 > limit {
        return bad(format!("{} is too large", p.display()));
    }
    Ok(b)
}

fn check_pub(p: &Value) -> Result<Vec<u8>, ChainError> {
    match p.as_str().and_then(unb64) {
        Some(b) if b.len() == 65 && b[0] == 4 && p256::PublicKey::from_sec1_bytes(&b).is_ok() => Ok(b),
        _ => bad("not a P-256 public key"),
    }
}

fn xwing_len(v: &Value) -> bool {
    v.as_str().and_then(unb64).is_some_and(|b| b.len() == XWING_PUB_LEN)
}

/// A sha256 as a record names one: exactly 64 lowercase hex digits (frontdesk/proto.py sha_ok).
fn sha_ok(v: &Value) -> bool {
    v.as_str().is_some_and(|s| s.len() == 64 && s.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')))
}

/// A map with exactly these fields.
fn exact(v: &Value, keys: &[&str]) -> bool {
    v.as_object().is_some_and(|o| o.len() == keys.len() && keys.iter().all(|k| o.contains_key(*k)))
}

pub fn check_genesis(g: &Value) -> Result<(), ChainError> {
    let o = g.as_object().ok_or(ChainError::Bad("genesis".into()))?;
    const KEYS: [&str; 9] = ["v", "approvers", "audit_pub", "recovery_pub", "components", "blob_sha256", "ts", "salt", "hmac"];
    if o.len() != KEYS.len() || !KEYS.iter().all(|k| o.contains_key(*k)) || o["v"] != json!(1) {
        return bad("the genesis has the wrong fields");
    }
    if !o["ts"].is_i64() || o["salt"].as_str().and_then(unb64).map(|b| b.len()) != Some(16) {
        return bad("the genesis commits its time with a 128-bit salt");
    }
    let apps = o["approvers"].as_array().filter(|a| !a.is_empty()).ok_or(ChainError::Bad("the genesis names no approver".into()))?;
    let kinds: Vec<&str> = apps.iter().filter_map(|a| a.get("kind").and_then(Value::as_str)).collect();
    if kinds.len() != apps.len() || kinds.iter().filter(|k| **k == "recovery").count() != 1 || !kinds.contains(&"hardware") {
        return bad("the genesis has one recovery approver and at least one device");
    }
    let mut agree = BTreeSet::new();
    for a in apps {
        let device = a["kind"] == json!("hardware");
        if !exact(a, if device { &["key", "pub", "kind", "agree_sha256"] } else { &["key", "pub", "kind"] }) {
            return bad("a device is {key, pub, kind, agree_sha256}, the recovery approver {key, pub, kind}");
        }
        let sec1 = check_pub(&a["pub"])?;
        if a["key"].as_str() != Some(p256_key_id(&sec1).as_str()) {
            return bad("an approver's key id does not match its key");
        }
        if device && !sha_ok(&a["agree_sha256"]) {
            return bad("a device names its key-agreement key by its sha256");
        }
        if device && !agree.insert(a["agree_sha256"].as_str()) {
            return bad("two devices name one key-agreement key");
        }
    }
    for (name, p) in o["components"].as_object().ok_or(ChainError::Bad("components is a map".into()))? {
        if !COMPONENTS.contains(&name.as_str()) {
            return bad(format!("unknown component {name}"));
        }
        check_pub(p)?;
    }
    if !xwing_len(&o["audit_pub"]) || !xwing_len(&o["recovery_pub"]) {
        return bad("audit_pub and recovery_pub are X-Wing public keys");
    }
    Ok(())
}

/// The genesis as a reader without its opening sees it: `ts` and `salt` replaced by
/// C = hex(H(dCBOR({salt, ts}))), so it does not say when circles was set up (PROTOCOL.md §4).
pub fn genesis_committed(g: &Value) -> Result<Value, ChainError> {
    let mut o = g.as_object().ok_or(ChainError::Bad("genesis".into()))?.clone();
    let opening = json!({"salt": o.remove("salt"), "ts": o.remove("ts")});
    o.insert("C".into(), json!(hex::encode(h(&[&enc(&opening)?]))));
    Ok(Value::Object(o))
}

/// What the apps show and an invite link pins, and every chain's first head: H(dCBOR(the committed genesis)), never
/// H of the file, which keeps the time as its opening.
pub fn genesis_fingerprint(g: &Value) -> Result<String, ChainError> {
    Ok(hex::encode(h(&[&enc(&genesis_committed(g)?)?])))
}

/// A record as a reader without its opening sees it, and what its hash covers (PROTOCOL.md §4): `env` replaced by
/// its commitment C beside the key, the op and the approvers head, so when the owner signed stays inside C.
pub fn committed(r: &Value) -> Result<Value, ChainError> {
    let env = r["env"].as_object().ok_or(ChainError::Bad("env".into()))?;
    let c = commitment(env).map_err(|e| ChainError::Bad(format!("env: {e}")))?;
    Ok(json!({"v": r["v"], "chain": r["chain"], "seq": r["seq"], "prev": r["prev"], "C": hex::encode(c), "key": env["key"],
              "op": env["op"], "heads_approvers": env["heads"]["approvers"], "leaf": r["leaf"], "index": r["index"],
              "path": r["path"], "sig": r["sig"]}))
}

/// The head a record makes: H(dCBOR(its committed form)).
pub fn record_hash(r: &Value) -> Result<String, ChainError> {
    Ok(hex::encode(h(&[&enc(&committed(r)?)?])))
}

fn enc(v: &Value) -> Result<Vec<u8>, ChainError> {
    dcbor::encode(v).map_err(|e| ChainError::Bad(format!("not in the dCBOR subset: {e}")))
}

pub fn published_pub(circles_dir: &Path, component: &str) -> String {
    read_limited(&circles_dir.join("pub").join(component).join("key.pub"), 4096)
        .ok()
        .and_then(|b| String::from_utf8(b).ok())
        .map(|s| s.trim().to_owned())
        .unwrap_or_default()
}

fn parse_record(raw: &[u8], chain: &str, seq: u64) -> Result<(Value, SignedLeaf), ChainError> {
    let r = dcbor::decode(raw).map_err(|e| ChainError::Bad(format!("{chain} #{seq} is not well formed: {e}")))?;
    let o = r.as_object().ok_or(ChainError::Bad(format!("{chain} #{seq}")))?;
    const KEYS: [&str; 9] = ["v", "chain", "seq", "prev", "env", "leaf", "index", "path", "sig"];
    if o.len() != KEYS.len() || !KEYS.iter().all(|k| o.contains_key(*k)) || o["v"] != json!(1)
        || o["chain"].as_str() != Some(chain) || o["seq"].as_u64() != Some(seq)
    {
        return bad(format!("{chain} #{seq} has the wrong fields or position"));
    }
    let leaf = o["leaf"].as_object().ok_or(ChainError::Bad(format!("{chain} #{seq} leaf")))?;
    const LEAF: [&str; 7] = ["t", "salt", "chain", "op", "obj", "base_version", "body"];
    if leaf.len() != LEAF.len() || !LEAF.iter().all(|k| leaf.contains_key(*k)) || leaf["t"] != json!("change")
        || leaf["chain"].as_str() != Some(chain) || !leaf["op"].is_string() || !leaf["obj"].is_string()
        || !leaf["base_version"].is_u64() || !leaf["body"].is_object()
    {
        return bad(format!("{chain} #{seq}: a change leaf is {{t, salt, chain, op, obj, base_version, body}}"));
    }
    let sl = SignedLeaf::parse(&json!({"leaf": o["leaf"], "index": o["index"], "path": o["path"]}))
        .map_err(|e| ChainError::Bad(format!("{chain} #{seq}: {e}")))?;
    Ok((r, sl))
}

/// Replay the chains from the genesis. `published(component)` gives a component's own published key
/// (default: pub/<component>/key.pub); a component.add that differs is refused.
pub fn verify(circles_dir: &Path) -> Result<State, ChainError> {
    verify_at_most(circles_dir, MAX_RECORDS)
}

/// [verify], refusing a chain of more than `max_records` records (MAX_RECORDS in production; tests pass a small one).
pub fn verify_at_most(circles_dir: &Path, max_records: usize) -> Result<State, ChainError> {
    let graw = read_limited(&circles_dir.join("anchor/genesis.cbor"), 1 << 20)
        .map_err(|_| ChainError::Bad("no genesis: circles is not set up".into()))?;
    let g = dcbor::decode(&graw).map_err(|e| ChainError::Bad(format!("the genesis is not well formed: {e}")))?;
    check_genesis(&g)?;
    let gh = genesis_fingerprint(&g)?;
    let mut st = State {
        fingerprint: gh.clone(),
        approvers: BTreeMap::new(),
        components: g["components"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.as_str().unwrap().to_owned())).collect(),
        recovery_pub: g["recovery_pub"].as_str().unwrap().to_owned(),
        audit_gens: vec![AuditGen { seq: 0, audit_pub: g["audit_pub"].as_str().unwrap().to_owned(), rotation: None }],
        rotations: vec![],
        revocations: vec![],
        records: CHAINS.iter().map(|c| (c.to_string(), vec![])).collect(),
        heads: BTreeMap::new(),
        positions: BTreeMap::new(),
        marks: BTreeMap::new(),
        approvers_ts: None,
        root_pin: None,
        peers: BTreeMap::new(),
        stops: BTreeSet::new(),
    };
    for a in g["approvers"].as_array().unwrap() {
        let key = a["key"].as_str().unwrap().to_owned();
        let sec1 = unb64(a["pub"].as_str().unwrap()).unwrap();
        st.approvers.insert(key.clone(), Approver { key, sec1, kind: a["kind"].as_str().unwrap().to_owned(),
                                                    agree_sha256: a["agree_sha256"].as_str().unwrap_or_default().to_owned(), added: 0,
                                                    revoked_at: None, added_ms: g["ts"].as_i64().unwrap(), provisional_until: 0, last_revoke_ms: None });
    }
    let mut ctr_env: HashMap<String, HashMap<i64, [u8; 32]>> = HashMap::new();
    let mut versions: HashMap<(String, String), i64> = HashMap::new();
    for chain in CHAINS {
        st.heads.insert(chain.into(), gh.clone());
        st.positions.insert(chain.into(), HashMap::from([(gh.clone(), 0)]));
        let d = circles_dir.join("log").join(chain);
        let mut names: Vec<String> = match std::fs::read_dir(&d) {
            Ok(rd) => rd.filter_map(|e| e.ok()).map(|e| e.file_name().to_string_lossy().into_owned()).filter(|n| n.ends_with(".cbor")).collect(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => vec![],
            Err(e) => return Err(e.into()),
        };
        names.sort();
        if names.len() > max_records {
            return bad("too many records");
        }
        for (n, name) in names.iter().enumerate() {
            let i = n as u64 + 1;
            if *name != format!("{i:010}.cbor") {
                return bad(format!("{chain}: a record is missing before {name}"));
            }
            let raw = read_limited(&d.join(name), 1 << 20)?;
            let (r, sl) = parse_record(&raw, chain, i)?;
            if r["prev"].as_str() != Some(st.heads[chain].as_str()) {
                return bad(format!("{chain} #{i} does not follow the record before it"));
            }
            let env = r["env"].as_object().ok_or(ChainError::Bad("env".into()))?.clone();
            check_env(&env).map_err(|e| ChainError::Bad(format!("{chain} #{i}: {e}")))?;
            let heads = &env["heads"];
            if !st.positions[chain].contains_key(heads[chain].as_str().unwrap()) {
                return bad(format!("{chain} #{i} was signed against a head this chain never had"));
            }
            let ap = *st.positions["approvers"]
                .get(heads["approvers"].as_str().unwrap())
                .ok_or(ChainError::Bad(format!("{chain} #{i} names an approvers head that is not in the chain")))?;
            // when it takes effect: its own ts, or on the approvers chain the newest the chain has seen
            let mut at = env["ts"].as_i64().unwrap();
            if chain == "approvers" {
                if st.approvers_ts.is_some_and(|n| at < n - APPROVER_BACK_MS) {
                    return bad(format!("approvers #{i} is signed more than 5 seconds before the newest approvers record (env.ts goes back)"));
                }
                at = st.approvers_at(at);
                st.approvers_ts = Some(at);
                settle_by(&mut st, at, Some(i)); // what had taken effect by the time this record was signed
            }
            let key = env["key"].as_str().unwrap().to_owned();
            // valid where the signer stood, and not revoked anywhere this chain has already acknowledged; a suspended
            // signer only narrows
            let narrowing = narrows(chain, sl.leaf["op"].as_str().unwrap_or(""), &sl.leaf["body"]);
            if !st.key_valid(&key, Some(ap), narrowing) {
                return bad(format!("{chain} #{i} is not signed by a valid approver"));
            }
            let acked = acknowledged(&st, chain);
            if st.approvers[&key].revoked_at.is_some_and(|rv| rv <= acked) {
                return bad(format!("{chain} #{i} is signed by a key revoked before it"));
            }
            if !narrowing && st.suspended(&key, Some(acked)) {
                return bad(format!("{chain} #{i} is signed by a key suspended before it"));
            }
            // a waited revocation or a rotation is in effect at its due time, on every chain
            if st.removed_by(&key, at) {
                return bad(format!("{chain} #{i} is signed after its key was removed"));
            }
            let root = sl.root().map_err(|e| ChainError::Bad(format!("{chain} #{i}: {e}")))?;
            let msg = signed_message(&env, &root).map_err(|e| ChainError::Bad(format!("{chain} #{i}: {e}")))?;
            let sig = r["sig"].as_str().and_then(unb64).unwrap_or_default();
            if !p256_verify(&st.approvers[&key].sec1, &msg, &sig) {
                return bad(format!("{chain} #{i}: the signature does not verify"));
            }
            let c = commitment(&env).map_err(|e| ChainError::Bad(e.to_string()))?;
            let seen = ctr_env.entry(key.clone()).or_default();
            let ctr = env["ctr"].as_i64().unwrap();
            if seen.get(&ctr).is_some_and(|x| *x != c) {
                return bad(format!("{chain} #{i} reuses a counter"));
            }
            seen.insert(ctr, c);
            let vk = (chain.to_owned(), sl.leaf["obj"].as_str().unwrap().to_owned());
            if sl.leaf["base_version"].as_i64() != Some(*versions.get(&vk).unwrap_or(&0)) {
                return bad(format!("{chain} #{i} is stale (base_version)"));
            }
            versions.insert(vk, sl.leaf["base_version"].as_i64().unwrap() + 1);
            let hash = record_hash(&r)?;
            let rec = Record { chain: chain.into(), seq: i, hash: hash.clone(), env, leaf: sl.leaf };
            if chain == "approvers" && !rec.in_batch() {
                apply_approver(&mut st, &rec, circles_dir)?;
            }
            st.records.get_mut(chain).unwrap().push(rec);
            st.heads.insert(chain.into(), hash.clone());
            st.positions.get_mut(chain).unwrap().insert(hash, i);
        }
    }
    derive_peers(&mut st);
    derive_stops(&mut st);
    Ok(st)
}

fn acknowledged(st: &State, chain: &str) -> u64 {
    st.records[chain]
        .iter()
        .filter_map(|r| st.positions["approvers"].get(r.env["heads"]["approvers"].as_str().unwrap()).copied())
        .max()
        .unwrap_or(0)
}

fn seasoned(a: &Approver, at_ms: i64) -> bool {
    a.kind == "hardware" && at_ms - a.added_ms > APPROVER_WAIT_MS
}

/// Revoked, or gone by `at_ms` through a rotation or a recovery-key revocation that had taken effect.
fn removed(st: &State, key: &str, at_ms: i64) -> bool {
    let Some(a) = st.approvers.get(key) else { return true };
    a.revoked_at.is_some() || st.removed_by(key, at_ms)
}

/// The approvers chain's rules for one change signed by `key` at `ts` (frontdesk/chains.py approver_rule, the one
/// both sides apply; PROTOCOL.md §4 "The 72-hour rules"; docs/CIRCLES.md §8.2). Every reader applies it on replay,
/// judging each record at its own env.ts; a writer passes its clock as `now_ms`. frontdesk/vectors/approvers-fold.json
/// pins every rule. A writer's clock bounds a change: no later than APPROVER_AHEAD_MS after `now_ms`, no earlier than
/// APPROVER_SKEW_MS before it (`clock`); and it judges every time rule twice, at the change's time and at its own
/// clock, refusing with `clock` when the outcomes differ (a change signed just before a due time or a 72-hour edge
/// and sent after it). A replay has no clock: it applies neither bound and judges at the change's time only. Every reader refuses one signed more
/// than APPROVER_BACK_MS before the newest approvers record (`ts_order`), and every time rule reads the change's time
/// as [State::approvers_at], the newest the chain has seen. Refusal codes: `clock`, `bad_body`, `ts_order`,
/// `not_approver`, `suspended`, `unknown_key`, `recovery_approver`, `pending`, `provisional`, `not_recovery`,
/// `rotation_pending`, `bad_cancel`, `not_seasoned`.
pub fn approver_rule(st: &State, key: &str, op: &str, body: &Value, ts: i64, now_ms: Option<i64>) -> Result<Rule, ApproverRefused> {
    let no = |code: &'static str, msg: &str| Err(ApproverRefused { code, msg: msg.to_owned() });
    if now_ms.is_some_and(|n| ts > n + APPROVER_AHEAD_MS) {
        return no("clock", "signed after the server's clock: check this device's time, then sign again");
    }
    if now_ms.is_some_and(|n| ts < n - APPROVER_SKEW_MS) {
        return no("clock", "signed more than 30 seconds before the server's clock: check this device's time, then sign again");
    }
    if !body.is_object() {
        return no("bad_body", "a change body is a map");
    }
    if st.approvers_ts.is_some_and(|n| ts < n - APPROVER_BACK_MS) {
        return no("ts_order", "signed before the last approvers change: check this device's time, then sign again");
    }
    let at = st.approvers_at(ts); // every time rule reads the change's time as the newest the chain has seen
    let judged = judge(st, key, op, body, at, at);
    if let Some(n) = now_ms {
        // the writer: every time rule again at its own clock, and the same outcome, or `clock`
        let again = judge(st, key, op, body, st.approvers_at(n), at);
        let same = match (&judged, &again) {
            (Ok(a), Ok(b)) => outcome(a) == outcome(b),
            (Err(a), Err(b)) => a.code == b.code,
            _ => false,
        };
        if !same {
            return no("clock", "the server's clock gives this change another outcome than the time it was signed: sign again at the server's time");
        }
    }
    judged
}

/// What a change does, apart from the times it records: at once or waiting, provisional or not, what it cancels.
fn outcome(r: &Rule) -> (bool, bool, Option<&'static str>) {
    (r.at_once, r.provisional_until != 0, r.cancels)
}

/// [approver_rule]'s rules judged at the time `t`; the times the change records (a wait's due time, a provisional
/// device's end) count from `signed`, its own time ([State::approvers_at]). A replay judges at `signed` only.
fn judge(st: &State, key: &str, op: &str, body: &Value, t: i64, signed: i64) -> Result<Rule, ApproverRefused> {
    let no = |code: &'static str, msg: &str| Err(ApproverRefused { code, msg: msg.to_owned() });
    let s = match st.approvers.get(key) {
        Some(s) if !removed(st, key, t) => s,
        _ => return no("not_approver", "the signer is not an approver"),
    };
    if st.suspended(key, None) {
        return no("suspended", "a device whose revocation is pending signs no approvers change");
    }
    let mut out = Rule { at_once: true, effective_ms: None, provisional_until: 0, cancels: None };
    match op {
        "approver.add" => {
            if s.kind == "recovery" {
                out.provisional_until = signed + APPROVER_WAIT_MS;
            } else if s.provisional_until > t {
                out.provisional_until = s.provisional_until; // a provisional device's device stays provisional
            }
        }
        "approver.revoke" => {
            let x = match body["key"].as_str().and_then(|k| st.approvers.get(k)) {
                Some(x) if !removed(st, &x.key, t) => x,
                _ => return no("unknown_key", "revokes an unknown key"),
            };
            if x.kind == "recovery" {
                return no("recovery_approver", "the recovery approver is replaced only by recovery.rotate");
            }
            // a device added through recovery revokes no older approver for 72 hours, whatever is pending: else the
            // recovery key revokes a device (it waits), adds its own, and that one revokes the device at once
            if s.provisional_until > t && x.added < s.added {
                return no("provisional", "a device added through recovery revokes no older approver for 72 hours");
            }
            if st.revocations.iter().any(|r| r.target == x.key && r.cancelled.is_none()) {
                if s.kind == "recovery" {
                    return no("pending", "its revocation is already pending");
                }
                return Ok(out); // a device revokes it at once
            }
            if s.kind == "recovery" && seasoned(x, t) && !x.last_revoke_ms.is_some_and(|l| t - l < APPROVER_WAIT_MS) {
                out.at_once = false;
                out.effective_ms = Some(signed + APPROVER_WAIT_MS);
            }
        }
        "recovery.rotate" => {
            if s.kind != "recovery" {
                return no("not_recovery", "a rotation is signed with the old recovery key");
            }
            if st.rotations.iter().any(|r| r.cancelled.is_none() && r.effective_ms > t) {
                return no("rotation_pending", "another rotation is pending: the first in the chain wins");
            }
        }
        "recovery.cancel" => {
            if s.provisional_until > t {
                return no("provisional", "a device added through recovery cancels nothing for 72 hours");
            }
            // a real integer: {seq: true} is no seq 1, nor is "1" (serde_json keeps a bool, a string and a float apart)
            let Some(seq) = body["seq"].as_u64() else {
                return no("bad_cancel", "a cancel names a pending change by its seq, an integer");
            };
            let rot = st.rotations.iter().find(|r| r.seq == seq);
            let rev = st.revocations.iter().find(|r| r.seq == seq && !r.overtaken);
            let live = rot.map(|r| (r.cancelled, r.effective_ms)).or(rev.map(|r| (r.cancelled, r.effective_ms)));
            match live {
                Some((None, eff)) if eff > t => {}
                _ => return no("bad_cancel", "nothing pending to cancel"),
            }
            if rot.is_some() {
                // a device, not provisional: never the recovery key, which would veto every rotation away from a
                // leaked code
                if s.kind != "hardware" {
                    return no("bad_cancel", "a rotation is cancelled by a device, never by the recovery key");
                }
                out.cancels = Some("rotation");
                return Ok(out);
            }
            if !seasoned(s, t) {
                return no("not_seasoned", "a revocation is cancelled by a device enrolled more than 72 hours ago");
            }
            out.cancels = Some("revocation");
        }
        _ => {}
    }
    Ok(out)
}

fn apply_approver(st: &mut State, rec: &Record, circles_dir: &Path) -> Result<(), ChainError> {
    let (b, i) = (rec.body(), rec.seq);
    let ts = rec.env["ts"].as_i64().unwrap();
    let at = st.approvers_at(ts); // when it takes effect (verify has counted this record)
    let signer_key = rec.env["key"].as_str().unwrap().to_owned();
    let rule = match rec.op() {
        op @ ("approver.add" | "approver.revoke" | "recovery.rotate" | "recovery.cancel") => {
            Some(approver_rule(st, &signer_key, op, b, ts, None).map_err(|e| ChainError::Bad(format!("approvers #{i}: {e}")))?)
        }
        _ => None,
    };
    match rec.op() {
        "approver.add" => {
            if !exact(b, &["key", "pub", "kind", "agree_sha256", "wraps_sha256"]) || b["kind"] != json!("hardware")
                || !sha_ok(&b["agree_sha256"]) || !sha_ok(&b["wraps_sha256"])
            {
                return bad(format!("approvers #{i}: a bad approver.add"));
            }
            let sec1 = check_pub(&b["pub"])?;
            let key = b["key"].as_str().unwrap_or_default().to_owned();
            if p256_key_id(&sec1) != key || st.approvers.contains_key(&key) {
                return bad(format!("approvers #{i}: a bad approver.add"));
            }
            let agree_sha256 = b["agree_sha256"].as_str().unwrap().to_owned();
            if st.approvers.values().any(|a| a.agree_sha256 == agree_sha256) {
                return bad(format!("approvers #{i}: another device named that key-agreement key"));
            }
            let provisional_until = rule.unwrap().provisional_until;
            st.approvers.insert(key.clone(), Approver { key, sec1, kind: "hardware".into(), agree_sha256, added: i, revoked_at: None,
                                                        added_ms: at, provisional_until, last_revoke_ms: None });
        }
        "approver.revoke" => {
            if !exact(b, &["key", "audit_pub", "wraps_sha256"]) || !sha_ok(&b["wraps_sha256"]) {
                return bad(format!("approvers #{i}: a revocation is {{key, audit_pub, wraps_sha256}}"));
            }
            new_audit_pub(st, i, &b["audit_pub"], None)?;
            let rule = rule.unwrap();
            let target = b["key"].as_str().unwrap().to_owned();
            st.approvers.get_mut(&signer_key).unwrap().last_revoke_ms = Some(at);
            if rule.at_once {
                st.approvers.get_mut(&target).unwrap().revoked_at = Some(i); // a device may retire itself
                for r in st.revocations.iter_mut().filter(|r| r.target == target && r.cancelled.is_none()) {
                    (r.settled, r.overtaken) = (true, true);
                }
            } else {
                st.revocations.push(Revocation { seq: i, target, by: signer_key, effective_ms: rule.effective_ms.unwrap(), cancelled: None,
                                                 settled: false, overtaken: false });
            }
        }
        "component.add" => {
            let name = b["name"].as_str().unwrap_or_default();
            if !COMPONENTS.contains(&name) {
                return bad(format!("approvers #{i}: unknown component"));
            }
            check_pub(&b["pub"])?;
            let p = b["pub"].as_str().unwrap();
            if published_pub(circles_dir, name) != p {
                return bad(format!("approvers #{i}: {name}'s key is not the one it published"));
            }
            st.components.insert(name.into(), p.into());
        }
        "recovery.rotate" => {
            if !exact(b, &["new", "recovery_pub", "audit_pub", "wraps_sha256", "blob_sha256"]) || !sha_ok(&b["wraps_sha256"])
                || !sha_ok(&b["blob_sha256"])
            {
                return bad(format!("approvers #{i}: a rotation is {{new, recovery_pub, audit_pub, wraps_sha256, blob_sha256}}"));
            }
            let new = &b["new"];
            let Some(new_sec1) = new["pub"].as_str().and_then(unb64).filter(|p| {
                exact(new, &["key", "pub"]) && new["key"].as_str().is_some_and(|k| k == p256_key_id(p) && !st.approvers.contains_key(k))
            }) else {
                return bad(format!("approvers #{i}: a bad new recovery key"));
            };
            if !xwing_len(&b["recovery_pub"]) {
                return bad(format!("approvers #{i}: recovery_pub is not an X-Wing key"));
            }
            new_audit_pub(st, i, &b["audit_pub"], Some(i))?;
            st.rotations.push(Rotation {
                seq: i,
                effective_ms: at + RECOVERY_DELAY_MS,
                recovery_pub: b["recovery_pub"].as_str().unwrap().into(),
                old: signer_key,
                new_key: new["key"].as_str().unwrap().into(),
                new_sec1,
                cancelled: None,
                settled: false,
            });
        }
        "recovery.cancel" => {
            // a cancelled revocation gives its target the audit keys it missed while suspended; a cancelled rotation sets
            // a new audit key, so the cancelled recovery key opens nothing sealed afterwards
            let rotation = rule.unwrap().cancels == Some("rotation");
            if !exact(b, if rotation { &["seq", "audit_pub", "wraps_sha256"] } else { &["seq", "wraps_sha256"] }) || !sha_ok(&b["wraps_sha256"]) {
                return bad(format!("approvers #{i}: a cancel is {{seq, wraps_sha256}}, a rotation's with audit_pub too"));
            }
            let seq = b["seq"].as_u64();
            if rotation {
                new_audit_pub(st, i, &b["audit_pub"], None)?;
                st.rotations.iter_mut().find(|r| Some(r.seq) == seq).unwrap().cancelled = Some(i);
            } else {
                st.revocations.iter_mut().find(|r| Some(r.seq) == seq).unwrap().cancelled = Some(i);
            }
        }
        other => return bad(format!("approvers #{i}: {other} does not belong in this chain")),
    }
    Ok(())
}

/// A revocation, a rotation or a rotation's cancel sets a new audit key: an X-Wing key that was never an audit key of
/// this chain, so none that a revoked device holds comes back.
fn new_audit_pub(st: &mut State, i: u64, p: &Value, rotation: Option<u64>) -> Result<(), ChainError> {
    match p.as_str() {
        Some(s) if xwing_len(p) && !st.audit_gens.iter().any(|g| g.audit_pub == s) => {
            st.audit_gens.push(AuditGen { seq: i, audit_pub: s.to_owned(), rotation });
            Ok(())
        }
        _ => bad(format!("approvers #{i}: audit_pub is not a new X-Wing key")),
    }
}

/// Rotations whose day, and recovery-key revocations whose 72 hours, had passed by `now_ms`: the old recovery key and
/// each target are revoked at approvers position `at_seq` (None: at the record that began it), and the new recovery
/// key takes its place.
fn settle_by(st: &mut State, now_ms: i64, at_seq: Option<u64>) {
    for k in 0..st.rotations.len() {
        let r = st.rotations[k].clone();
        if r.cancelled.is_some() || r.effective_ms > now_ms || r.settled {
            continue;
        }
        if let Some(old) = st.approvers.get_mut(&r.old) {
            if old.revoked_at.is_none() {
                old.revoked_at = Some(at_seq.unwrap_or(r.seq));
            }
        }
        st.approvers.insert(r.new_key.clone(), Approver { key: r.new_key.clone(), sec1: r.new_sec1.clone(), kind: "recovery".into(),
                                                          agree_sha256: String::new(), added: r.seq, revoked_at: None, added_ms: r.effective_ms, provisional_until: 0,
                                                          last_revoke_ms: None });
        st.recovery_pub = r.recovery_pub.clone();
        st.rotations[k].settled = true;
    }
    for k in 0..st.revocations.len() {
        let r = st.revocations[k].clone();
        if r.cancelled.is_some() || r.effective_ms > now_ms || r.settled {
            continue;
        }
        if let Some(t) = st.approvers.get_mut(&r.target) {
            if t.revoked_at.is_none() {
                t.revoked_at = Some(at_seq.unwrap_or(r.seq));
            }
        }
        st.revocations[k].settled = true;
    }
}

/// After verify: rotations and recovery-key revocations whose wait has passed by `now_ms` take effect, from the record
/// that began them (on replay, verify settles what had passed by each approvers record's own time, at that record).
pub fn settle_rotations(st: &mut State, now_ms: i64) {
    settle_by(st, now_ms, None);
}

/// Stop all release (PROTOCOL.md §4): each `stop.all` holds until a `lift.stop` names its hash, as the senders fold it
/// (frontdesk/sender.py release_state).
fn derive_stops(st: &mut State) {
    for r in st.records["release"].iter().filter(|r| !r.in_batch()) {
        match r.op() {
            "stop.all" => {
                st.stops.insert(r.hash.clone());
            }
            "lift.stop" => {
                st.stops.remove(r.body()["stop"].as_str().unwrap_or_default());
            }
            _ => {}
        }
    }
}

fn derive_peers(st: &mut State) {
    let recs = st.records["askers"].clone();
    // per asker id, whatever kind of asker: a suspension may come before the asker is a peer, and outlives a revoke
    let mut suspended: HashMap<String, bool> = HashMap::new();
    for r in recs.iter().filter(|r| !r.in_batch()) {
        match r.op() {
            "root.pin" => st.root_pin = Some(r.obj().to_owned()),
            "asker.peer" => {
                let b = r.body();
                if let (Some(person), Some(fp)) = (b["person"].as_str(), b["root"].as_str()) {
                    let held = suspended.get(r.obj()).copied().unwrap_or(false);
                    st.peers.insert(r.obj().into(), PeerBinding { asker: r.obj().into(), person: person.into(), root_fp: fp.into(),
                                                                  revoked: false, suspended: held });
                }
            }
            // any revoke of a peer's asker, a single device's too, unbinds the whole peer (fail-closed, as desk-core)
            "asker.revoke" => {
                if let Some(p) = st.peers.get_mut(r.obj()) {
                    p.revoked = true;
                }
            }
            // only a boolean `on` counts: without one the record changes nothing (PROTOCOL.md §4)
            "asker.suspend" => {
                if let Some(on) = r.body()["on"].as_bool() {
                    suspended.insert(r.obj().to_owned(), on);
                    if let Some(p) = st.peers.get_mut(r.obj()) {
                        p.suspended = on;
                    }
                }
            }
            _ => {}
        }
    }
}

/// Refuse any chain behind this reader's mark or rewritten below it, then move the mark up (frontdesk/chains.py
/// check_marks). A missing mark (a restore, or a first start) means nothing is released until the owner's app signs
/// a `heads.accept` in `release` after the moment this reader found its marks missing, naming heads every chain has;
/// until then the chains stay "missing" and no mark is written.
pub fn check_marks(circles_dir: &Path, reader: &str, st: &mut State, write: bool) -> Result<(), ChainError> {
    check_marks_in(&circles_dir.join("marks").join(reader), reader, st, write)
}

/// The same, with this reader's marks in a directory of its own (fed-signer keeps them on its own volume).
pub fn check_marks_in(d: &Path, reader: &str, st: &mut State, write: bool) -> Result<(), ChainError> {
    let d: PathBuf = d.to_path_buf();
    let restored = d.join("restored.json");
    let any_missing = CHAINS.iter().any(|c| !d.join(format!("{c}.json")).exists());
    let accepted = if any_missing {
        let at = match std::fs::read(&restored) {
            Ok(b) => serde_json::from_slice::<Value>(&b).ok().and_then(|v| v["at"].as_i64()).ok_or(ChainError::Bad("restored.json".into()))?,
            Err(_) => {
                let at = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64;
                if write {
                    std::fs::create_dir_all(&d)?;
                    write_atomic(&restored, json!({"at": at}).to_string().as_bytes())?;
                }
                at
            }
        };
        accepted_since(st, at)
    } else {
        true
    };
    for chain in CHAINS {
        let p = d.join(format!("{chain}.json"));
        match std::fs::read(&p) {
            Ok(b) => {
                let m: Value = serde_json::from_slice(&b).map_err(|_| ChainError::Bad(format!("{reader}'s mark for {chain} is unreadable")))?;
                let seq = m["seq"].as_u64().ok_or(ChainError::Bad("mark".into()))?;
                let head = m["head"].as_str().ok_or(ChainError::Bad("mark".into()))?;
                if st.seq(chain) < seq {
                    return bad(format!("{chain} is behind {reader}'s mark"));
                }
                let here = if seq == 0 { st.fingerprint.clone() } else { st.records[chain][seq as usize - 1].hash.clone() };
                if here != head {
                    return bad(format!("{chain} was rewritten below {reader}'s mark"));
                }
                st.marks.insert(chain.into(), "ok");
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                st.marks.insert(chain.into(), if accepted { "ok" } else { "missing" });
            }
            Err(e) => return Err(e.into()),
        }
    }
    if write && !st.marks_missing() {
        for chain in CHAINS {
            write_atomic(&d.join(format!("{chain}.json")), json!({"seq": st.seq(chain), "head": st.heads[chain]}).to_string().as_bytes())?;
        }
        let _ = std::fs::remove_file(&restored);
    }
    Ok(())
}

fn accepted_since(st: &State, at_ms: i64) -> bool {
    // the newest heads.accept signed after the reader found its marks missing, if it names the chains' heads at its
    // own position
    for r in st.records["release"].iter().rev().filter(|r| !r.in_batch()) {
        if r.op() != "heads.accept" || r.env["ts"].as_i64().unwrap_or(0) <= at_ms {
            continue;
        }
        return names_its_heads(st, r);
    }
    false
}

/// A heads.accept vouches only for the heads the chains had when it was written, never for older ones (frontdesk/
/// chains.py _names_its_heads): on `release` the head it names is its own predecessor; on every other chain each
/// record after the head it names was signed against a `release` head at or after the heads.accept, so it came after
/// it. `seqs` names the same positions.
fn names_its_heads(st: &State, rec: &Record) -> bool {
    let (heads, seqs) = (&rec.body()["heads"], &rec.body()["seqs"]);
    if !heads.is_object() || !seqs.is_object() {
        return false;
    }
    for c in CHAINS {
        let Some(&pos) = heads[c].as_str().and_then(|h| st.positions[c].get(h)) else { return false };
        if seqs[c].as_u64() != Some(pos) {
            return false;
        }
        if c == "release" {
            let prev = if rec.seq == 1 { &st.fingerprint } else { &st.records["release"][rec.seq as usize - 2].hash };
            if heads[c].as_str() != Some(prev.as_str()) {
                return false;
            }
            continue;
        }
        for later in &st.records[c][pos as usize..] {
            let seen = later.env["heads"]["release"].as_str().and_then(|h| st.positions["release"].get(h));
            if seen.is_none_or(|s| *s < rec.seq) {
                return false;
            }
        }
    }
    true
}

fn write_atomic(path: &Path, data: &[u8]) -> std::io::Result<()> {
    let tmp = path.with_file_name(format!(".tmp-{}", rand::random::<u64>()));
    std::fs::write(&tmp, data)?;
    std::fs::rename(&tmp, path)
}

/// verify + check_marks, as every reader does before acting.
pub fn load(circles_dir: &Path, reader: &str) -> Result<State, ChainError> {
    let mut st = verify(circles_dir)?;
    check_marks(circles_dir, reader, &mut st, true)?;
    Ok(st)
}

/// verify + check_marks with the marks in `marks_dir` (None: DATA_DIR/circles/marks/<reader>).
pub fn load_marked(circles_dir: &Path, marks_dir: Option<&Path>, reader: &str) -> Result<State, ChainError> {
    let mut st = verify(circles_dir)?;
    let now_ms = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis() as i64).unwrap_or(0);
    settle_rotations(&mut st, now_ms);
    match marks_dir {
        Some(m) => check_marks_in(m, reader, &mut st, true)?,
        None => check_marks(circles_dir, reader, &mut st, true)?,
    }
    Ok(st)
}

#[cfg(any(test, feature = "testkit"))]
pub mod testchains {
    //! Write a genesis and chains the way desk-core does, for tests.
    use super::*;
    use crate::approval::testsign;
    use crate::crypto::{b64, testkeys};
    use p256::ecdsa::SigningKey;

    pub struct Writer {
        pub dir: PathBuf,
        pub approver: SigningKey,
        pub heads: BTreeMap<String, String>,
        pub seqs: BTreeMap<String, u64>,
        versions: HashMap<(String, String), i64>,
        ctr: i64,
        /// the env.ts of what it signs next (None: the clock)
        pub at: Option<i64>,
    }

    /// An invented sha256 for a device's key-agreement key: one per device.
    pub fn agree_sha(key: &str) -> String {
        hex::encode(h(&[b"agree:", key.as_bytes()]))
    }

    impl Writer {
        /// The recovery key of the test genesis: frontdesk/vectors/seal.json's, a real X-Wing key whose seed is known,
        /// so a test can open what is sealed to it.
        pub fn recovery_pub() -> String {
            let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/seal.json")).unwrap();
            v["pub"].as_str().unwrap().to_owned()
        }

        pub fn recovery_seed() -> [u8; 32] {
            let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/seal.json")).unwrap();
            hex::decode(v["seed_hex"].as_str().unwrap()).unwrap().try_into().unwrap()
        }

        pub fn new(dir: &Path) -> Self {
            Self::new_with_components(dir, json!({}))
        }

        /// A genesis that also enrols components (name → base64url SEC1).
        pub fn new_with_components(dir: &Path, components: Value) -> Self {
            let k = testkeys::approver(1);
            let rec = testkeys::approver(9);
            let (s1, s9) = (testkeys::sec1(&k), testkeys::sec1(&rec));
            let g = json!({"v": 1, "approvers": [
                    {"key": p256_key_id(&s1), "pub": b64(&s1), "kind": "hardware", "agree_sha256": agree_sha(&p256_key_id(&s1))},
                    {"key": p256_key_id(&s9), "pub": b64(&s9), "kind": "recovery"}],
                "audit_pub": b64(&[5u8; XWING_PUB_LEN]), "recovery_pub": Self::recovery_pub(), "components": components,
                "blob_sha256": "00".repeat(32), "ts": 1, "salt": b64(&[3; 16]), "hmac": b64(&[0; 32])});
            let gb = dcbor::encode(&g).unwrap();
            std::fs::create_dir_all(dir.join("anchor")).unwrap();
            std::fs::write(dir.join("anchor/genesis.cbor"), &gb).unwrap();
            let gh = genesis_fingerprint(&g).unwrap();
            Self {
                dir: dir.to_owned(),
                approver: k,
                heads: CHAINS.iter().map(|c| (c.to_string(), gh.clone())).collect(),
                seqs: CHAINS.iter().map(|c| (c.to_string(), 0)).collect(),
                versions: HashMap::new(),
                ctr: 0,
                at: None,
            }
        }

        /// Another signer's writer over the same chains (its heads and seqs are the caller's to set).
        pub fn new_resume(dir: &Path) -> Self {
            Self {
                dir: dir.to_owned(),
                approver: testkeys::approver(1),
                heads: BTreeMap::new(),
                seqs: BTreeMap::new(),
                versions: HashMap::new(),
                ctr: 1000,
                at: None,
            }
        }

        fn heads(&self) -> [String; 4] {
            CHAINS.map(|c| self.heads[c].clone())
        }

        /// The owner's app accepts the current heads (first run, or after a restore): `heads.accept` in `release`.
        pub fn accept_heads(&mut self) -> Value {
            let heads: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(self.heads[*c]))).collect();
            let seqs: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(self.seqs[*c]))).collect();
            self.append("release", "heads.accept", "heads", json!({"heads": heads, "seqs": seqs}))
        }

        /// An envelope over arbitrary leaves (decisions), at the current heads.
        pub fn sign_leaves(&mut self, op: &str, leaves: &[Value]) -> Value {
            self.ctr += 1;
            let hs = self.heads();
            let now = self.at.unwrap_or_else(|| std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64);
            let env = testsign::env(&self.approver, op, [&hs[0], &hs[1], &hs[2], &hs[3]], now, self.ctr);
            testsign::sign(&self.approver, &env, leaves)
        }

        /// A signed approval at the current heads (what the app sends), not appended.
        pub fn approval(&mut self, chain: &str, op: &str, obj: &str, body: Value) -> Value {
            self.approval_under(op, chain, op, obj, body)
        }

        /// The same, signed under another envelope op (`asks.decide`: a change leaf inside a batch of decisions).
        pub fn approval_under(&mut self, env_op: &str, chain: &str, op: &str, obj: &str, body: Value) -> Value {
            self.ctr += 1;
            let hs = self.heads();
            let now = self.at.unwrap_or_else(|| std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64);
            let env = testsign::env(&self.approver, env_op, [&hs[0], &hs[1], &hs[2], &hs[3]], now, self.ctr);
            let bv = *self.versions.get(&(chain.into(), obj.into())).unwrap_or(&0);
            testsign::sign(&self.approver, &env, &[testsign::change(chain, op, obj, bv, body)])
        }

        /// Sign and append a change record; returns the wire approval.
        pub fn append(&mut self, chain: &str, op: &str, obj: &str, body: Value) -> Value {
            self.append_under(op, chain, op, obj, body)
        }

        /// Sign under another envelope op and append (a record signed in a batch of decisions stays on its chain).
        pub fn append_under(&mut self, env_op: &str, chain: &str, op: &str, obj: &str, body: Value) -> Value {
            let w = self.approval_under(env_op, chain, op, obj, body);
            let seq = self.seqs[chain] + 1;
            let l = &w["leaves"][0];
            let rec = json!({"v": 1, "chain": chain, "seq": seq, "prev": self.heads[chain], "env": w["env"],
                             "leaf": l["leaf"], "index": l["index"], "path": l["path"], "sig": w["sig"]});
            let bytes = dcbor::encode(&rec).unwrap();
            let d = self.dir.join("log").join(chain);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join(format!("{seq:010}.cbor")), &bytes).unwrap();
            self.heads.insert(chain.into(), record_hash(&rec).unwrap());
            self.seqs.insert(chain.into(), seq);
            *self.versions.entry((chain.into(), obj.into())).or_default() += 1;
            w
        }
    }
}

#[cfg(test)]
mod tests {
    use super::testchains::{Writer, agree_sha};
    use super::*;

    fn tmp() -> PathBuf {
        let d = std::env::temp_dir().join(format!("fedproto-chains-{}", rand::random::<u64>()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn phase_two_chain_vector() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/chain.json")).unwrap();
        let d = tmp();
        std::fs::create_dir_all(d.join("anchor")).unwrap();
        std::fs::write(d.join("anchor/genesis.cbor"), hex::decode(v["genesis_hex"].as_str().unwrap()).unwrap()).unwrap();
        let mut seqs: BTreeMap<String, u64> = BTreeMap::new();
        for r in v["records"].as_array().unwrap() {
            let raw = hex::decode(r["cbor_hex"].as_str().unwrap()).unwrap();
            let rv = dcbor::decode(&raw).unwrap();
            let chain = rv["chain"].as_str().unwrap().to_owned();
            let seq = seqs.entry(chain.clone()).or_default();
            *seq += 1;
            std::fs::create_dir_all(d.join("log").join(&chain)).unwrap();
            std::fs::write(d.join("log").join(&chain).join(format!("{:010}.cbor", seq)), raw).unwrap();
        }
        let st = verify(&d).unwrap();
        let g = dcbor::decode(&hex::decode(v["genesis_hex"].as_str().unwrap()).unwrap()).unwrap();
        assert_eq!(hex::encode(dcbor::encode(&genesis_committed(&g).unwrap()).unwrap()), v["genesis_committed_hex"].as_str().unwrap());
        assert_eq!(st.fingerprint, v["fingerprint"].as_str().unwrap());
        for (c, hd) in v["heads"].as_object().unwrap() {
            assert_eq!(st.heads[c], hd.as_str().unwrap(), "{c}");
        }
        let want: Vec<String> = v["valid_keys"].as_array().unwrap().iter().map(|k| k.as_str().unwrap().to_owned()).collect();
        let mut got = st.valid_keys();
        got.sort();
        let mut want_sorted = want.clone();
        want_sorted.sort();
        assert_eq!(got, want_sorted);
    }

    #[test]
    fn reads_peers_and_root_pin() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("askers", "root.pin", "fp-self", json!({}));
        w.append("askers", "asker.peer", "as_1", json!({"person": "pr_1", "root": "fp-dana"}));
        let st = verify(&d).unwrap();
        assert_eq!(st.root_pin.as_deref(), Some("fp-self"));
        assert_eq!(st.peer_by_fp("fp-dana").unwrap().person, "pr_1");
        w.append("askers", "asker.revoke", "as_1", json!({}));
        assert!(verify(&d).unwrap().peer_by_fp("fp-dana").is_none());
    }

    /// desk-core's askers fold, replayed record by record: every peer asker binds with the person, `revoked` and
    /// `suspended` the vector gives at that step, and no other asker binds.
    ///
    /// Not replayed: `token_sha256` (the invite token that opens a link asker) and each link asker's `creds`. This
    /// reader keeps no token and no device: it opens no link and federation binds only peers. What it can check, it
    /// does: a bound peer's `token_sha256` is null in the vector at every step.
    #[test]
    fn the_askers_fold_vector_binds_each_peer_as_desk_core_folds_it() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/askers-fold.json")).unwrap();
        let d = tmp();
        std::fs::create_dir_all(d.join("anchor")).unwrap();
        std::fs::create_dir_all(d.join("log/askers")).unwrap();
        std::fs::write(d.join("anchor/genesis.cbor"), hex::decode(v["genesis_hex"].as_str().unwrap()).unwrap()).unwrap();
        let mut peer_ids: BTreeSet<String> = BTreeSet::new();
        let (mut held, mut revoked, mut back_held) = (0, 0, 0);
        for (i, s) in v["steps"].as_array().unwrap().iter().enumerate() {
            let what = s["what"].as_str().unwrap();
            std::fs::write(d.join("log/askers").join(format!("{:010}.cbor", i + 1)), hex::decode(s["record_hex"].as_str().unwrap()).unwrap())
                .unwrap();
            let st = verify(&d).unwrap_or_else(|e| panic!("step {i} ({what}): {e}"));
            let last = st.records["askers"].last().unwrap();
            assert_eq!(last.op(), s["op"].as_str().unwrap(), "step {i}");
            if last.op() == "asker.peer" && s["askers"][last.obj()].is_object() {
                peer_ids.insert(last.obj().to_owned());
            }
            let bound: BTreeSet<String> = st.peers.keys().cloned().collect();
            assert_eq!(bound, peer_ids, "step {i} ({what}): the bound peers");
            for id in &peer_ids {
                let (p, a) = (&st.peers[id], &s["askers"][id]);
                assert_eq!(p.person, a["person"].as_str().unwrap(), "step {i} ({what}): {id}'s person");
                assert_eq!(p.revoked, a["revoked"].as_bool().unwrap(), "step {i} ({what}): {id} revoked");
                assert_eq!(p.suspended, a["suspended"].as_bool().unwrap(), "step {i} ({what}): {id} suspended");
                assert!(a["token_sha256"].is_null(), "step {i} ({what}): a peer {id} has an invite token");
                held += p.suspended as usize;
                revoked += p.revoked as usize;
                back_held += (last.op() == "asker.peer" && p.suspended) as usize;
            }
        }
        assert!(!peer_ids.is_empty() && held > 0 && revoked > 0 && back_held > 0, "the vector no longer covers a peer's suspension");
    }

    /// A writer's answer to one signed record, as frontdesk/release_vectors.py writer_verdict gives it: the replay so
    /// far, settled at the writer's clock, checks the signer through [State::verify_approval] (the one check
    /// federation and fed-signer act on), then an approvers change through [approver_rule] with the clock.
    fn writer_verdict(st: &State, raw: &[u8], now_ms: i64) -> String {
        let Ok(r) = dcbor::decode(raw) else { return "malformed".into() };
        let a = Approval::parse(&json!({"env": r["env"], "leaves": [{"leaf": r["leaf"], "index": r["index"], "path": r["path"]}],
                                         "sig": r["sig"]}))
            .unwrap();
        match st.verify_approval(&a) {
            Ok(()) => {}
            Err(ApprovalError::UnknownKey) => return "not_approver".into(),
            Err(ApprovalError::Suspended) => return "suspended".into(),
            Err(e) => panic!("the vector's records are well formed and signed: {e}"),
        }
        let leaf = &r["leaf"];
        if leaf["chain"] == json!("approvers") {
            let (key, op, ts) = (r["env"]["key"].as_str().unwrap(), leaf["op"].as_str().unwrap(), r["env"]["ts"].as_i64().unwrap());
            if let Err(e) = approver_rule(st, key, op, &leaf["body"], ts, Some(now_ms)) {
                return e.code.into();
            }
        }
        "accepted".into()
    }

    /// The approvers chain's settled state, as approvers-fold.json names it (release_vectors.py approvers_view).
    fn approvers_view(st: &State, now_ms: i64, names: &BTreeMap<String, String>) -> Value {
        let state = |k: &str, a: &Approver| {
            if a.revoked_at.is_some() {
                "revoked"
            } else if st.suspended(k, None) {
                "suspended"
            } else if st.provisional(k, now_ms) {
                "provisional"
            } else {
                "valid"
            }
        };
        let approvers: serde_json::Map<String, Value> = st
            .approvers
            .iter()
            .map(|(k, a)| {
                (names[k].clone(), json!({"kind": a.kind, "state": state(k, a), "added": a.added, "added_ms": a.added_ms,
                                          "revoked_at": a.revoked_at, "provisional_until": a.provisional_until,
                                          "last_revoke_ms": a.last_revoke_ms,
                                          "key_valid": {"decision": st.key_valid(k, None, false), "narrowing": st.key_valid(k, None, true)}}))
            })
            .collect();
        json!({
            "approvers": approvers,
            "pending_revocations": st.revocations.iter().map(|r| json!({"seq": r.seq, "target": names[&r.target], "by": names[&r.by],
                "effective_ms": r.effective_ms, "cancelled": r.cancelled, "settled": r.settled})).collect::<Vec<_>>(),
            "pending_rotations": st.rotations.iter().map(|r| json!({"seq": r.seq, "old": names[&r.old], "new": names[&r.new_key],
                "effective_ms": r.effective_ms, "cancelled": r.cancelled, "settled": r.settled})).collect::<Vec<_>>(),
            "recovery_pub": st.effective_recovery_pub(now_ms),
            "audit_sha256": sha_of(st.effective_audit_pub(now_ms)),
        })
    }

    fn sha_of(pub_b64: &str) -> String {
        hex::encode(h(&[&unb64(pub_b64).unwrap()]))
    }

    /// The 72-hour rules as every chain reader replays them (frontdesk/vectors/approvers-fold.json, made by
    /// frontdesk/release_vectors.py approvers_fold_vectors): per step, the writer's verdict at its clock, whether a
    /// replay (no clock) takes the record, and the whole settled state after it. A refused record never reaches the
    /// chain. Every refusal code the vector has is reached, so a rule dropped here fails a step.
    ///
    /// Not replayed: `wraps` and `revocation_recovery_pub`, whom a writer wraps the audit keys for. Only desk-core and
    /// the owner's devices hold the wraps; any other reader checks the shape of their hash (PROTOCOL.md §14).
    #[test]
    fn the_approvers_fold_vector_replays_every_verdict_and_settled_state() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/approvers-fold.json")).unwrap();
        let d = tmp();
        std::fs::create_dir_all(d.join("anchor")).unwrap();
        for c in CHAINS {
            std::fs::create_dir_all(d.join("log").join(c)).unwrap();
        }
        std::fs::write(d.join("anchor/genesis.cbor"), hex::decode(v["genesis_hex"].as_str().unwrap()).unwrap()).unwrap();
        for (component, p) in v["published"].as_object().unwrap() {
            // what each component published: a component.add enrols only that key
            std::fs::create_dir_all(d.join("pub").join(component)).unwrap();
            std::fs::write(d.join("pub").join(component).join("key.pub"), p.as_str().unwrap()).unwrap();
        }
        let names: BTreeMap<String, String> =
            v["names"].as_object().unwrap().iter().map(|(n, k)| (k.as_str().unwrap().to_owned(), n.clone())).collect();
        let mut seqs: BTreeMap<String, u64> = BTreeMap::new();
        let mut verdicts: BTreeSet<String> = BTreeSet::new();
        let (mut replay_refused, mut replay_only) = (0, 0);
        for (i, s) in v["steps"].as_array().unwrap().iter().enumerate() {
            let what = s["what"].as_str().unwrap();
            let chain = s["chain"].as_str().unwrap();
            let now = s["now_ms"].as_i64().unwrap();
            let raw = hex::decode(s["record_hex"].as_str().unwrap()).unwrap();
            let mut st = verify(&d).unwrap_or_else(|e| panic!("step {i} ({what}): the chain so far: {e}"));
            settle_rotations(&mut st, now);
            let mut verdict = writer_verdict(&st, &raw, now);
            let seq = seqs.get(chain).copied().unwrap_or(0) + 1;
            let path = d.join("log").join(chain).join(format!("{seq:010}.cbor"));
            std::fs::write(&path, &raw).unwrap();
            let on_replay = verify(&d).is_ok();
            if verdict == "accepted" && !on_replay {
                verdict = "refused".into(); // the writer appends it and its replay of the chain refuses it (a shape)
            }
            assert_eq!(verdict, s["verdict"].as_str().unwrap(), "step {i} ({what}): the writer's verdict");
            assert_eq!(on_replay, s["on_replay"].as_bool().unwrap(), "step {i} ({what}): the replay");
            if verdict == "accepted" {
                seqs.insert(chain.to_owned(), seq);
            } else {
                std::fs::remove_file(&path).unwrap(); // a writer refused it: it never reaches the chain
            }
            replay_refused += !on_replay as usize;
            replay_only += (on_replay && verdict != "accepted") as usize;
            let mut after = verify(&d).unwrap();
            settle_rotations(&mut after, now);
            let mut want = s["state"].clone();
            for writers in ["wraps", "revocation_recovery_pub"] {
                assert!(want.as_object_mut().unwrap().remove(writers).is_some(), "step {i}: the vector has no {writers}");
            }
            assert_eq!(approvers_view(&after, now, &names), want, "step {i} ({what}): the settled state");
            verdicts.insert(verdict);
        }
        let want: BTreeSet<String> = [
            "accepted", "bad_cancel", "suspended", "provisional", "unknown_key", "not_approver", "not_seasoned", "clock", "ts_order",
            "pending", "recovery_approver", "rotation_pending", "not_recovery", "malformed", "refused",
        ]
        .into_iter()
        .map(String::from)
        .collect();
        assert_eq!(verdicts, want, "the vector no longer reaches every refusal");
        assert!(replay_refused > 0 && replay_only > 0, "the vector no longer covers a replay refusal and a clock-only refusal");
    }

    /// frontdesk/vectors/devices.json: every kind of approvers change that carries wrapped audit keys, as the chain
    /// names them. Each record replays, the device it adds is known by the key-agreement key posted beside it, and the
    /// audit key in force is the vector's, at the step's time and a day later.
    #[test]
    fn the_devices_vector_replays_every_change_that_carries_wraps() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/devices.json")).unwrap();
        let d = tmp();
        std::fs::create_dir_all(d.join("anchor")).unwrap();
        std::fs::create_dir_all(d.join("log/approvers")).unwrap();
        std::fs::write(d.join("anchor/genesis.cbor"), hex::decode(v["genesis_hex"].as_str().unwrap()).unwrap()).unwrap();
        let st = verify(&d).unwrap();
        for (key, p) in v["genesis_agree_pubs"].as_object().unwrap() {
            assert_eq!(st.approvers[key].agree_sha256, sha_of(p.as_str().unwrap()));
        }
        let mut ops: BTreeSet<String> = BTreeSet::new();
        for (i, s) in v["steps"].as_array().unwrap().iter().enumerate() {
            let what = s["what"].as_str().unwrap();
            std::fs::write(d.join(format!("log/approvers/{:010}.cbor", i + 1)), hex::decode(s["record_hex"].as_str().unwrap()).unwrap()).unwrap();
            let st = verify(&d).unwrap_or_else(|e| panic!("step {i} ({what}): {e}"));
            let last = st.records["approvers"].last().unwrap();
            assert_eq!(last.op(), s["op"].as_str().unwrap(), "step {i}");
            assert_eq!(last.body()["wraps_sha256"], json!(hex::encode(h(&[&dcbor::encode(&s["wraps"]).unwrap()]))), "step {i} ({what})");
            if let Some(p) = s["agree_pub"].as_str() {
                assert_eq!(st.approvers[last.body()["key"].as_str().unwrap()].agree_sha256, sha_of(p), "step {i} ({what})");
            }
            let ts = s["ts"].as_i64().unwrap();
            for (at, want) in [(ts, "audit_pub_now"), (ts + DAY_MS, "audit_pub_a_day_later")] {
                assert_eq!(sha_of(st.effective_audit_pub(at)), s[want].as_str().unwrap(), "step {i} ({what}): {want}");
            }
            ops.insert(last.op().to_owned());
        }
        let want = ["approver.add", "approver.revoke", "recovery.cancel", "recovery.rotate"].map(String::from);
        assert_eq!(ops, BTreeSet::from(want), "the vector no longer has every kind of change that carries wraps");
    }

    #[test]
    fn a_suspension_holds_a_peer_until_lifted_and_outlasts_a_re_peer_and_a_revoke() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let peer = |w: &mut Writer| w.append("askers", "asker.peer", "as_1", json!({"person": "pr_1", "root": "fp-dana"}));
        let held = |d: &Path| verify(d).unwrap().peers["as_1"].suspended;
        w.append("askers", "asker.suspend", "as_1", json!({"on": true}));      // before it is a peer
        peer(&mut w);
        assert!(held(&d), "suspended before it was a peer");
        w.append("askers", "asker.suspend", "as_1", json!({"on": false}));
        assert!(!held(&d), "lifted");
        w.append("askers", "asker.suspend", "as_1", json!({"on": true}));
        assert!(held(&d));
        for bad in [json!({}), json!({"on": "false"}), json!({"on": 0})] {
            w.append("askers", "asker.suspend", "as_1", bad.clone());
            assert!(held(&d), "{bad} changes nothing");
        }
        peer(&mut w);
        assert!(held(&d), "a repeated asker.peer keeps the suspension");
        assert!(verify(&d).unwrap().peer_by_fp("fp-dana").is_some(), "suspended is still bound");
        w.append("askers", "asker.revoke", "as_1", json!({}));
        assert!(verify(&d).unwrap().peer_by_fp("fp-dana").is_none());
        peer(&mut w);
        let st = verify(&d).unwrap();
        assert!(st.peer_by_fp("fp-dana").is_some() && st.peers["as_1"].suspended, "back after the revoke, still suspended");
        w.append("askers", "asker.suspend", "as_2", json!({"on": true}));      // another asker's suspension
        assert!(verify(&d).unwrap().peers["as_1"].suspended);
        w.append("askers", "asker.suspend", "as_1", json!({"on": false}));
        assert!(!held(&d));
    }

    #[test]
    fn a_chain_may_hold_exactly_the_limit_and_not_one_record_more() {
        let d = tmp();
        let mut w = Writer::new(&d);
        for o in ["x", "y", "z"] {
            w.append("changes", "peer.verify", o, json!({}));
        }
        assert!(verify_at_most(&d, 3).is_ok(), "three records, a limit of three");
        let e = verify_at_most(&d, 2).err().map(|e| e.to_string()).unwrap_or_default();
        assert!(e.contains("too many records"), "three records, a limit of two: {e}");
        assert!(verify(&d).is_ok());
    }

    #[test]
    fn refuses_a_gap_and_a_forged_record() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("changes", "peer.verify", "x", json!({}));
        w.append("changes", "peer.verify", "y", json!({}));
        let p1 = d.join("log/changes/0000000001.cbor");
        let b1 = std::fs::read(&p1).unwrap();
        std::fs::remove_file(&p1).unwrap();
        assert!(verify(&d).is_err());
        let mut v = dcbor::decode(&b1).unwrap();
        v["leaf"]["obj"] = json!("z");
        std::fs::write(&p1, dcbor::encode(&v).unwrap()).unwrap();
        assert!(verify(&d).is_err());
    }

    #[test]
    fn refuses_a_rolled_back_chain() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("askers", "root.pin", "fp", json!({}));
        w.append("askers", "asker.peer", "as_1", json!({"person": "p", "root": "r"}));
        let st = load(&d, "fed-signer").unwrap();
        assert!(st.marks_missing(), "first read: no marks yet, nothing accepted");
        assert!(load(&d, "fed-signer").unwrap().marks_missing(), "still missing until the owner accepts the heads");
        std::thread::sleep(std::time::Duration::from_millis(5));
        w.accept_heads();
        assert!(!load(&d, "fed-signer").unwrap().marks_missing());
        assert!(d.join("marks/fed-signer/askers.json").exists());
        std::fs::remove_file(d.join("log/askers/0000000002.cbor")).unwrap();
        assert!(load(&d, "fed-signer").is_err());
        // a heads.accept from before the marks went missing does not count
        let d2 = tmp();
        let mut w2 = Writer::new(&d2);
        w2.accept_heads();
        std::thread::sleep(std::time::Duration::from_millis(5));
        assert!(load(&d2, "r").unwrap().marks_missing());
    }

    #[test]
    fn unknown_approvers_op_fails_closed() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("approvers", "approver.something_new", "k", json!({}));
        assert!(verify(&d).is_err());
    }

    #[test]
    fn approvals_need_a_current_key_and_known_heads() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let a = w.approval("changes", "peer.invite", "pr_1", json!({}));
        let st = verify(&d).unwrap();
        st.verify_approval(&Approval::parse(&a).unwrap()).unwrap();
        assert!(st.at_current_heads(&Approval::parse(&a).unwrap()));
        let mut bad_heads = a.clone();
        bad_heads["env"]["heads"]["changes"] = json!("11".repeat(32));
        assert!(st.verify_approval(&Approval::parse(&bad_heads).unwrap()).is_err());
    }

    use crate::approval::testsign;
    use crate::crypto::{b64, testkeys};
    use p256::ecdsa::SigningKey;

    const DAY_MS: i64 = 24 * 3600 * 1000;

    fn now_ms() -> i64 {
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64
    }

    fn heads_of(w: &Writer) -> [String; 4] {
        CHAINS.map(|c| w.heads[c].clone())
    }

    fn key_of(k: &SigningKey) -> (String, Vec<u8>) {
        let s = testkeys::sec1(k);
        (p256_key_id(&s), s)
    }

    /// One record per leaf, all under one envelope signed by `k` against `heads` with counter `ctr`; not written.
    fn records(w: &Writer, chain: &str, k: &SigningKey, heads: &[String; 4], ctr: i64, leaves: &[Value]) -> Vec<Value> {
        records_at(w, chain, k, heads, ctr, now_ms(), leaves)
    }

    /// [records], signed at `ts`.
    fn records_at(w: &Writer, chain: &str, k: &SigningKey, heads: &[String; 4], ctr: i64, ts: i64, leaves: &[Value]) -> Vec<Value> {
        let op = leaves[0]["op"].as_str().unwrap_or("x");
        let env = testsign::env(k, op, [&heads[0], &heads[1], &heads[2], &heads[3]], ts, ctr);
        let s = testsign::sign(k, &env, leaves);
        let seq = w.seqs[chain];
        (0..leaves.len())
            .map(|i| {
                let l = &s["leaves"][i];
                json!({"v": 1, "chain": chain, "seq": seq + 1 + i as u64, "prev": "", "env": s["env"], "leaf": l["leaf"],
                       "index": l["index"], "path": l["path"], "sig": s["sig"]})
            })
            .collect()
    }

    /// Append a record as desk-core would, chaining `prev` to the current head.
    fn write_record(w: &mut Writer, chain: &str, mut rec: Value) {
        rec["prev"] = json!(w.heads[chain]);
        let seq = w.seqs[chain] + 1;
        let bytes = dcbor::encode(&rec).unwrap();
        let d = w.dir.join("log").join(chain);
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join(format!("{seq:010}.cbor")), &bytes).unwrap();
        w.heads.insert(chain.into(), record_hash(&rec).unwrap());
        w.seqs.insert(chain.into(), seq);
    }

    fn put(w: &mut Writer, chain: &str, k: &SigningKey, heads: &[String; 4], ctr: i64, leaf: Value) {
        let r = records(w, chain, k, heads, ctr, &[leaf]).remove(0);
        write_record(w, chain, r);
    }

    fn refuses(why: &str, f: impl FnOnce(&mut Writer)) {
        let d = tmp();
        let mut w = Writer::new(&d);
        f(&mut w);
        assert!(verify(&d).is_err(), "{why}");
    }

    fn add_body(k: &SigningKey) -> Value {
        let (id, s) = key_of(k);
        add(&id, &s)
    }

    const WRAPS: &str = "ab";

    fn add(id: &str, sec1: &[u8]) -> Value {
        json!({"key": id, "pub": b64(sec1), "kind": "hardware", "agree_sha256": agree_sha(id), "wraps_sha256": WRAPS.repeat(32)})
    }

    /// An audit key no chain had before.
    fn new_audit() -> String {
        b64(&[rand::random::<[u8; 32]>().as_slice(), &[7u8; XWING_PUB_LEN - 32]].concat())
    }

    fn revoke(id: &str) -> Value {
        json!({"key": id, "audit_pub": new_audit(), "wraps_sha256": WRAPS.repeat(32)})
    }

    fn rotate_to(id: &str, sec1: &[u8]) -> Value {
        json!({"new": {"key": id, "pub": b64(sec1)}, "recovery_pub": b64(&[6u8; XWING_PUB_LEN]), "audit_pub": new_audit(),
               "wraps_sha256": WRAPS.repeat(32), "blob_sha256": "cd".repeat(32)})
    }

    /// recovery.cancel of a revocation; of a rotation it sets a new audit key too.
    fn cancel(seq: u64) -> Value {
        json!({"seq": seq, "wraps_sha256": WRAPS.repeat(32)})
    }

    fn cancel_rotation(seq: u64) -> Value {
        json!({"seq": seq, "audit_pub": new_audit(), "wraps_sha256": WRAPS.repeat(32)})
    }

    /// PROTOCOL.md §2: a change leaf signed inside a batch of decisions (`asks.decide`) stays on its chain and no
    /// reader applies it, on any chain: it binds, suspends, revokes, adds and accepts nothing.
    #[test]
    fn a_change_signed_in_a_batch_of_decisions_counts_for_nothing_on_any_chain() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let peer = json!({"person": "pr_1", "root": "fp-dana"});
        let _ = load(&d, "r").unwrap();                   // the marks go missing now: only a later heads.accept counts
        w.append_under(DECIDE_BATCH, "askers", "asker.peer", "as_1", peer.clone());
        assert!(verify(&d).unwrap().peers.is_empty(), "a batch-signed asker.peer binds nobody");
        w.append("askers", "asker.peer", "as_1", peer);
        w.append_under(DECIDE_BATCH, "askers", "asker.suspend", "as_1", json!({"on": true}));
        w.append_under(DECIDE_BATCH, "askers", "asker.revoke", "as_1", json!({}));
        let st = verify(&d).unwrap();
        assert!(!st.peers["as_1"].suspended && !st.peers["as_1"].revoked, "neither suspended nor revoked by a batch");
        assert_eq!(st.records["askers"].len(), 4, "they stay on the chain");
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        w.append_under(DECIDE_BATCH, "approvers", "approver.add", &id2, add_body(&k2));
        assert!(!verify(&d).unwrap().valid_keys().contains(&id2), "a batch-signed approver.add adds no key");
        std::thread::sleep(std::time::Duration::from_millis(5));
        let heads: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(w.heads[*c]))).collect();
        let seqs: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(w.seqs[*c]))).collect();
        w.append_under(DECIDE_BATCH, "release", "heads.accept", "heads", json!({"heads": heads, "seqs": seqs}));
        assert!(load(&d, "r").unwrap().marks_missing(), "a batch-signed heads.accept accepts nothing");
        w.accept_heads();
        assert!(!load(&d, "r").unwrap().marks_missing(), "its own envelope does");
    }

    #[test]
    fn a_key_counts_from_its_add_until_its_revocation() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let k1 = key_of(&w.approver).0;
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        w.append("approvers", "approver.add", &id2, add_body(&k2));
        let before = heads_of(&w);
        let by_k2 = |ctr| {
            let env = testsign::env(&k2, "peer.invite", [&before[0], &before[1], &before[2], &before[3]], now_ms(), ctr);
            Approval::parse(&testsign::sign(&k2, &env, &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({}))])).unwrap()
        };
        verify(&d).unwrap().verify_approval(&by_k2(1)).unwrap();
        w.append("approvers", "approver.revoke", &id2, revoke(&id2));
        let st = verify(&d).unwrap();
        assert!(!st.key_valid(&id2, Some(0), false), "not yet added");
        assert!(st.key_valid(&id2, Some(1), false));
        assert!(!st.key_valid(&id2, Some(2), false), "revoked at its own position");
        assert!(!st.key_valid(&id2, None, false));
        assert!(!st.key_valid("00".repeat(16).as_str(), None, false));
        assert!(st.key_valid(&k1, None, false));
        assert!(!st.valid_keys().contains(&id2) && st.valid_keys().contains(&k1));
        // signed while it was valid, presented after: refused
        assert_eq!(st.verify_approval(&by_k2(2)), Err(ApprovalError::UnknownKey));
    }

    #[test]
    fn a_revoked_key_signs_nothing_after_its_chain_saw_the_revocation() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        w.append("approvers", "approver.add", &id2, add_body(&k2));
        let old = heads_of(&w);
        put(&mut w, "changes", &k2, &old, 1, testsign::change("changes", "peer.verify", "a", 0, json!({})));
        w.append("approvers", "approver.revoke", &id2, revoke(&id2));
        // signed before the revocation and recorded with nothing after it: still counts
        verify(&d).unwrap();
        w.append("changes", "peer.verify", "b", json!({}));
        verify(&d).unwrap();
        // the changes chain has acknowledged the revocation: k2's late record against the old heads is refused
        put(&mut w, "changes", &k2, &old, 2, testsign::change("changes", "peer.verify", "c", 0, json!({})));
        assert!(verify(&d).is_err());
    }

    #[test]
    fn a_counter_is_one_envelope() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let k = w.approver.clone();
        let hs = heads_of(&w);
        // two leaves of one envelope, recorded one after the other, share its counter
        for r in records(&w, "changes", &k, &hs, 500, &[testsign::change("changes", "peer.verify", "a", 0, json!({})),
                                                       testsign::change("changes", "peer.verify", "b", 0, json!({}))]) {
            write_record(&mut w, "changes", r);
        }
        verify(&d).unwrap();
        let hs = heads_of(&w);
        put(&mut w, "changes", &k, &hs, 500, testsign::change("changes", "peer.verify", "c", 0, json!({})));
        assert!(verify(&d).is_err(), "another envelope reusing a counter");
    }

    #[test]
    fn at_current_heads_means_every_chain_unchanged() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let a = Approval::parse(&w.approval("changes", "peer.invite", "pr_1", json!({}))).unwrap();
        assert!(verify(&d).unwrap().at_current_heads(&a));
        w.append("release", "x.y", "o", json!({}));
        assert!(!verify(&d).unwrap().at_current_heads(&a));
    }

    #[test]
    fn the_recovery_key_rotates_a_day_after_and_a_device_can_cancel() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let (k1, rec) = (w.approver.clone(), testkeys::approver(9));
        let r0 = Writer::recovery_pub();
        assert_eq!(verify(&d).unwrap().effective_recovery_pub(i64::MAX), r0);
        let r1 = b64(&[6u8; XWING_PUB_LEN]);
        let (nid, ns) = key_of(&testkeys::approver(10));
        let rotate = rotate_to(&nid, &ns);
        w.approver = rec.clone();
        let a = w.append("approvers", "recovery.rotate", "recovery", rotate.clone());
        let ts = a["env"]["ts"].as_i64().unwrap();
        let st = verify(&d).unwrap();
        assert_eq!(st.effective_recovery_pub(ts + DAY_MS - 1), r0);
        assert_eq!(st.effective_recovery_pub(ts + DAY_MS), r1);
        // a device cancels it (rotation #1)
        w.approver = k1.clone();
        w.append("approvers", "recovery.cancel", "recovery", cancel_rotation(1));
        let st = verify(&d).unwrap();
        assert_eq!(st.rotations[0].cancelled, Some(2));
        assert_eq!(st.effective_recovery_pub(ts + 2 * DAY_MS), r0);

        let rotated = |w: &mut Writer, body: Value| {
            let k = w.approver.clone();
            w.approver = testkeys::approver(9);
            w.append("approvers", "recovery.rotate", "recovery", body);
            w.approver = k;
        };
        // never the recovery key: a leaked code would veto every rotation away from it
        refuses("the recovery key cancels its own rotation", |w| {
            rotated(w, rotate.clone());
            w.approver = testkeys::approver(9);
            w.append("approvers", "recovery.cancel", "recovery", cancel_rotation(1));
        });
        refuses("a second rotation while one is pending", |w| {
            rotated(w, rotate.clone());
            let (nid2, ns2) = key_of(&testkeys::approver(11));
            let mut again = rotate.clone();
            again["new"] = json!({"key": nid2, "pub": b64(&ns2)});
            rotated(w, again);
        });
        refuses("a cancel of no rotation", |w| {
            rotated(w, rotate.clone());
            w.append("approvers", "recovery.cancel", "recovery", cancel_rotation(2));
        });
        refuses("a rotation signed by a device", |w| {
            w.append("approvers", "recovery.rotate", "recovery", rotate.clone());
        });
        let (id1, s1) = key_of(&k1);
        for (why, patch) in [
            ("the new key is not its pub's", json!({"new": {"key": "0".repeat(32), "pub": b64(&ns)}})),
            ("the new key is already an approver", json!({"new": {"key": id1, "pub": b64(&s1)}})),
            ("a short recovery_pub", json!({"recovery_pub": b64(&[6u8; XWING_PUB_LEN - 1])})),
            ("a short audit_pub", json!({"audit_pub": b64(&[6u8; XWING_PUB_LEN - 1])})),
        ] {
            let mut body = rotate.clone();
            for (k, v) in patch.as_object().unwrap() {
                body[k] = v.clone();
            }
            refuses(why, |w| rotated(w, body));
        }
    }

    /// `body` without one of its fields, with one more, and with each value of `values`: all of them refused by `f`.
    fn refuses_other_bodies(what: &str, body: &Value, values: &[(&str, Value)], f: impl Fn(&mut Writer, Value)) {
        let d = tmp();
        f(&mut Writer::new(&d), body.clone());
        verify(&d).unwrap_or_else(|e| panic!("{what}, as it must be: {e}"));
        for k in body.as_object().unwrap().keys() {
            let mut b = body.clone();
            b.as_object_mut().unwrap().remove(k);
            refuses(&format!("{what} without {k}"), |w| f(w, b));
        }
        let mut more = body.clone();
        more["note"] = json!("x");
        refuses(&format!("{what} with another field"), |w| f(w, more));
        for (k, v) in values {
            let mut b = body.clone();
            b[*k] = v.clone();
            refuses(&format!("{what} with {k} {v:.80}"), |w| f(w, b));
        }
    }

    fn not_a_sha(k: &'static str) -> Vec<(&'static str, Value)> {
        vec![(k, json!("a".repeat(63))), (k, json!("a".repeat(65))), (k, json!("A".repeat(64))), (k, json!("g".repeat(64))), (k, json!(""))]
    }

    fn genesis_audit() -> Value {
        json!(b64(&[5u8; XWING_PUB_LEN]))
    }

    /// PROTOCOL.md §4: an approvers change has exactly its fields, names what it must by a sha256, and every audit key
    /// it sets is an X-Wing key this chain never had.
    #[test]
    fn every_approvers_change_has_exactly_its_body() {
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        let no_key = json!(b64(&[6u8; XWING_PUB_LEN - 1]));

        let values = [not_a_sha("agree_sha256"), not_a_sha("wraps_sha256")].concat();
        refuses_other_bodies("an approver.add", &add_body(&k2), &values, |w, b| {
            w.append("approvers", "approver.add", "k", b);
        });

        let audit = [("audit_pub", no_key.clone()), ("audit_pub", genesis_audit()), ("audit_pub", json!(5))];
        let values = [not_a_sha("wraps_sha256"), audit.to_vec()].concat();
        refuses_other_bodies("a revocation", &revoke(&id2), &values, |w, b| {
            w.append("approvers", "approver.add", "k", add_body(&k2));
            w.append("approvers", "approver.revoke", "k", b);
        });

        let (nid, ns) = key_of(&testkeys::approver(10));
        let new = [("new", json!({"key": nid, "pub": b64(&ns), "kind": "recovery"})), ("new", json!({"key": nid})), ("new", json!("x")),
                   ("new", json!({"key": p256_key_id(&[]), "pub": "not base64url"}))];
        let values = [not_a_sha("wraps_sha256"), not_a_sha("blob_sha256"), audit.to_vec(), new.to_vec()].concat();
        refuses_other_bodies("a rotation", &rotate_to(&nid, &ns), &values, |w, b| as_recovery(w, T, "recovery.rotate", "recovery", b));

        let values = [not_a_sha("wraps_sha256"), audit.to_vec()].concat();
        refuses_other_bodies("a rotation's cancel", &cancel_rotation(1), &values, |w, b| {
            as_recovery(w, T, "recovery.rotate", "recovery", rotate_to(&nid, &ns));
            w.append("approvers", "recovery.cancel", "recovery", b);
        });

        let mut with_audit = not_a_sha("wraps_sha256");
        with_audit.push(("audit_pub", json!(new_audit())));       // it sets none: the revocation's stays in force
        let (id1, _) = key_of(&testkeys::approver(1));
        refuses_other_bodies("a revocation's cancel", &cancel(2), &with_audit, |w, b| {
            w.at = Some(2);
            w.append("approvers", "approver.add", "k", add_body(&k2));
            as_recovery(w, T, "approver.revoke", "k", revoke(&id1));
            let k = std::mem::replace(&mut w.approver, k2.clone());
            w.append("approvers", "recovery.cancel", "recovery", b);
            w.approver = k;
        });
    }

    /// A key-agreement key belongs to one device of the chain for good, a revoked one's too.
    #[test]
    fn no_two_devices_name_one_key_agreement_key() {
        let (k2, k3) = (testkeys::approver(2), testkeys::approver(3));
        let (id1, id2) = (key_of(&testkeys::approver(1)).0, key_of(&k2).0);
        let same = |as_of: &str| {
            let mut b = add_body(&k3);
            b["agree_sha256"] = json!(agree_sha(as_of));
            b
        };
        refuses("the genesis device's", |w| {
            w.append("approvers", "approver.add", "k", same(&id1));
        });
        refuses("a revoked device's", |w| {
            w.append("approvers", "approver.add", "k", add_body(&k2));
            w.append("approvers", "approver.revoke", "k", revoke(&id2));
            w.append("approvers", "approver.add", "k", same(&id2));
        });
        refuses("an approver added twice, with another key-agreement key", |w| {
            let mut b = add_body(&testkeys::approver(1));
            b["agree_sha256"] = json!(agree_sha("another"));
            w.append("approvers", "approver.add", "k", b);
        });
    }

    /// No audit key comes back: not a revocation's, nor that of a rotation that was cancelled and so never in force.
    #[test]
    fn an_audit_key_is_set_once() {
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        let again = |audit: &Value| {
            let mut b = revoke(&key_of(&testkeys::approver(3)).0);
            b["audit_pub"] = audit.clone();
            b
        };
        let first = revoke(&id2);
        refuses("a revocation's", |w| {
            w.append("approvers", "approver.add", "k", add_body(&k2));
            w.append("approvers", "approver.add", "k", add_body(&testkeys::approver(3)));
            w.append("approvers", "approver.revoke", "k", first.clone());
            w.append("approvers", "approver.revoke", "k", again(&first["audit_pub"]));
        });
        let (nid, ns) = key_of(&testkeys::approver(10));
        let rotate = rotate_to(&nid, &ns);
        refuses("a cancelled rotation's", |w| {
            w.at = Some(T);
            w.append("approvers", "approver.add", "k", add_body(&testkeys::approver(3)));
            as_recovery(w, T, "recovery.rotate", "recovery", rotate.clone());
            w.append("approvers", "recovery.cancel", "recovery", cancel_rotation(2));
            w.append("approvers", "approver.revoke", "k", again(&rotate["audit_pub"]));
        });
    }

    // ---- the 72-hour rules (frontdesk/chains.py approver_rule; PROTOCOL.md §4): k1 is the genesis device, enrolled at
    // ts 1 and so long seasoned; k2 a second device added just after; the recovery key is approver(9)
    const T: i64 = 1_800_000_000_000;

    fn seasoned_pair(d: &Path) -> (Writer, SigningKey, String, SigningKey, String) {
        let mut w = Writer::new(d);
        let k1 = w.approver.clone();
        let (id1, _) = key_of(&k1);
        let k2 = testkeys::approver(2);
        let (id2, s2) = key_of(&k2);
        w.at = Some(2);
        w.append("approvers", "approver.add", &id2, add(&id2, &s2));
        (w, k1, id1, k2, id2)
    }

    fn as_recovery(w: &mut Writer, at: i64, op: &str, obj: &str, body: Value) {
        let k = std::mem::replace(&mut w.approver, testkeys::approver(9));
        w.at = Some(at);
        w.append("approvers", op, obj, body);
        w.approver = k;
    }

    #[test]
    fn the_recovery_keys_revocation_of_a_seasoned_device_suspends_it_and_waits_72_hours() {
        let d = tmp();
        let (mut w, k1, id1, _k2, _id2) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        let st = verify(&d).unwrap();
        assert!(st.suspended(&id1, None) && !st.key_valid(&id1, None, false) && st.key_valid(&id1, None, true));
        assert_eq!(st.revocations.len(), 1, "pending, not at once");
        // fed-signer co-signs nothing of it but a narrowing
        w.approver = k1;
        w.at = Some(T + 1);
        let widen = Approval::parse(&w.approval("changes", "peer.invite", "invite:x", json!({}))).unwrap();
        assert_eq!(st.verify_approval(&widen), Err(ApprovalError::Suspended));
        let narrow = Approval::parse(&w.approval("askers", "asker.revoke", "as_x", json!({}))).unwrap();
        st.verify_approval(&narrow).unwrap();
        // after the wait it is revoked: now, and on replay at the first approvers record signed after it
        let mut later = st.clone();
        settle_rotations(&mut later, T + APPROVER_WAIT_MS - 1);
        assert!(later.approvers[&id1].revoked_at.is_none());
        settle_rotations(&mut later, T + APPROVER_WAIT_MS);
        assert_eq!(later.approvers[&id1].revoked_at, Some(2));
        // on the chains it narrows and nothing else
        w.append("askers", "asker.revoke", "as_x", json!({}));
        verify(&d).unwrap();
        w.append("changes", "peer.verify", "x", json!({}));
        assert!(verify(&d).is_err(), "a suspended device signs no widening");
    }

    /// An approvers record may be signed up to 5 seconds before the newest one, and takes effect at the newest: its
    /// enrolment time and its waits count from there, so it never un-settles what has fallen due.
    #[test]
    fn an_approvers_record_up_to_5_seconds_back_takes_effect_at_the_newest_time() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let add = |w: &mut Writer, n: u8, at: i64| {
            let (id, s) = key_of(&testkeys::approver(n));
            w.at = Some(at);
            w.append("approvers", "approver.add", &id, add(&id, &s));
            id
        };
        add(&mut w, 2, T);
        let id3 = add(&mut w, 3, T - APPROVER_BACK_MS);
        let st = verify(&d).unwrap();
        assert_eq!(st.approvers_ts, Some(T));
        assert_eq!(st.approvers[&id3].added_ms, T, "enrolled at the newest time, not its own");
        assert_eq!(approver_rule(&st, &id3, "approver.add", &json!({}), T - APPROVER_BACK_MS - 1, None).map_err(|e| e.code),
                   Err("ts_order"));
        approver_rule(&st, &id3, "approver.add", &json!({}), T - APPROVER_BACK_MS, None).unwrap();
        refuses("an approver.add 5 seconds and 1 ms back", |w| {
            add(w, 2, T);
            add(w, 3, T - APPROVER_BACK_MS - 1);
        });
    }

    /// The approvers record signed a little before the newest takes effect at the newest time for every time it sets:
    /// a revoker's last revocation (the recovery key's "revoked another less than 72 hours before") and a rotation's day.
    #[test]
    fn a_backdated_approvers_record_sets_its_times_from_the_newest() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let (id1, _) = key_of(&w.approver);
        let (id2, s2) = key_of(&testkeys::approver(2));
        w.at = Some(T);
        w.append("approvers", "approver.add", &id2, add(&id2, &s2));
        w.at = Some(T - APPROVER_BACK_MS);
        w.append("approvers", "approver.revoke", &id2, revoke(&id2));
        assert_eq!(verify(&d).unwrap().approvers[&id1].last_revoke_ms, Some(T));
        // 72 hours less 1 ms after the newest time, not after its own: the recovery key's revocation is at once
        as_recovery(&mut w, T + APPROVER_WAIT_MS - 1, "approver.revoke", &id1, revoke(&id1));
        let st = verify(&d).unwrap();
        assert!(st.revocations.is_empty() && st.approvers[&id1].revoked_at.is_some(), "it revoked another within 72 hours");

        let d = tmp();
        let mut w = Writer::new(&d);
        w.at = Some(T);
        w.append("approvers", "approver.add", &id2, add(&id2, &s2));
        let (nid, ns) = key_of(&testkeys::approver(10));
        let rotate = rotate_to(&nid, &ns);
        as_recovery(&mut w, T - APPROVER_BACK_MS, "recovery.rotate", "recovery", rotate);
        assert_eq!(verify(&d).unwrap().rotations[0].effective_ms, T + RECOVERY_DELAY_MS, "a day after the newest time");
    }

    /// The old recovery key is gone once its rotation falls due, for a record signed up to 5 seconds before the newest
    /// one too: that record takes effect at the newest time, and the key signs nothing then (here a component.add,
    /// which no 72-hour rule judges, signed against the approvers head before the record that settled the rotation).
    #[test]
    fn a_rotated_out_recovery_key_signs_nothing_backdated_past_its_rotation() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let (_, sc) = key_of(&testkeys::approver(30));
        std::fs::create_dir_all(d.join("pub/draft-check")).unwrap();
        std::fs::write(d.join("pub/draft-check/key.pub"), b64(&sc)).unwrap();
        let (nid, ns) = key_of(&testkeys::approver(10));
        let rotate = rotate_to(&nid, &ns);
        as_recovery(&mut w, T, "recovery.rotate", "recovery", rotate);
        let before = heads_of(&w);
        let (id2, s2) = key_of(&testkeys::approver(2));
        w.at = Some(T + RECOVERY_DELAY_MS);
        w.append("approvers", "approver.add", &id2, add(&id2, &s2));
        verify(&d).unwrap();
        let leaf = testsign::change("approvers", "component.add", "draft-check", 0, json!({"name": "draft-check", "pub": b64(&sc)}));
        let r = records_at(&w, "approvers", &testkeys::approver(9), &before, 900, T + RECOVERY_DELAY_MS - 1, &[leaf]).remove(0);
        write_record(&mut w, "approvers", r);
        let e = verify(&d).err().map(|e| e.to_string()).unwrap_or_default();
        assert!(e.contains("signed after its key was removed"), "{e}");
    }

    /// A writer refuses with `clock` a change its clock refuses for another reason than the change's own time does: a
    /// provisional device's cancel signed while it was provisional, sent once the revocation had fallen due. A replay
    /// (no clock) gives the signed time's reason.
    #[test]
    fn the_writer_refuses_with_clock_when_the_two_times_refuse_for_different_reasons() {
        let d = tmp();
        let (mut w, _k1, id1, _k2, _) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        let (id3, s3) = key_of(&testkeys::approver(3));
        as_recovery(&mut w, T + 1, "approver.add", &id3, add(&id3, &s3));
        let st = verify(&d).unwrap();
        let cancel = json!({"seq": 2});
        let (ts, now) = (T + APPROVER_WAIT_MS, T + APPROVER_WAIT_MS + 2);
        let code = |now: Option<i64>| approver_rule(&st, &id3, "recovery.cancel", &cancel, ts, now).map_err(|e| e.code);
        assert_eq!(code(None), Err("provisional"), "at the signed time");
        assert_eq!(code(Some(ts)), Err("provisional"), "signed and sent at once: the same reason");
        assert_eq!(code(Some(now)), Err("clock"), "provisional when signed, the revocation due when sent");
    }

    /// A chain that has acknowledged a pending revocation (a record of it signed against an approvers head at or past
    /// it) takes nothing but a narrowing from its target, even signed against an older approvers head.
    #[test]
    fn a_suspension_a_chain_acknowledged_holds_against_an_older_approvers_head() {
        let d = tmp();
        let (mut w, k1, id1, k2, _id2) = seasoned_pair(&d);
        let before = heads_of(&w);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        w.approver = k2;
        w.at = Some(T + 1);
        w.append("release", "policy.set", "p", json!({}));
        verify(&d).unwrap();
        put(&mut w, "release", &k1, &before, 900, testsign::change("release", "policy.set", "q", 0, json!({})));
        let e = verify(&d).err().map(|e| e.to_string()).unwrap_or_default();
        assert!(e.contains("suspended before it"), "{e}");
    }

    /// Seasoned means enrolled MORE than 72 hours ago: at exactly 72 hours the recovery key's revocation is at once.
    #[test]
    fn a_device_enrolled_exactly_72_hours_ago_is_not_yet_seasoned() {
        for (after, pending) in [(APPROVER_WAIT_MS, false), (APPROVER_WAIT_MS + 1, true)] {
            let d = tmp();
            let mut w = Writer::new(&d);
            let (id2, s2) = key_of(&testkeys::approver(2));
            w.at = Some(T);
            w.append("approvers", "approver.add", &id2, add(&id2, &s2));
            as_recovery(&mut w, T + after, "approver.revoke", &id2, revoke(&id2));
            let st = verify(&d).unwrap();
            assert_eq!(st.revocations.len() == 1, pending, "{after} ms after its enrolment");
            assert_eq!(st.approvers[&id2].revoked_at.is_none(), pending, "{after} ms after its enrolment");
        }
    }

    /// A cancelled revocation is not pending: a second cancel of it, before its time, is refused too.
    #[test]
    fn a_revocation_is_cancelled_once() {
        let d = tmp();
        let (mut w, _k1, id1, k2, id2) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        w.approver = k2;
        w.at = Some(T + 1);
        w.append("approvers", "recovery.cancel", "recovery", cancel(2));
        let st = verify(&d).unwrap();
        assert_eq!(st.revocations[0].cancelled, Some(3));
        let again = approver_rule(&st, &id2, "recovery.cancel", &json!({"seq": 2}), T + 2, Some(T + 2));
        assert_eq!(again.map_err(|e| e.code), Err("bad_cancel"));
        w.at = Some(T + 2);
        w.append("approvers", "recovery.cancel", "recovery", cancel(2));
        assert!(verify(&d).is_err(), "a replay refuses the second cancel");
    }

    /// approver_rule itself refuses any approvers change from a device whose revocation is pending, whatever a
    /// caller checked before it (desk-core calls it directly).
    #[test]
    fn approver_rule_refuses_every_approvers_change_from_a_suspended_device() {
        let d = tmp();
        let (mut w, _k1, id1, _k2, id2) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        let st = verify(&d).unwrap();
        let (id3, s3) = key_of(&testkeys::approver(3));
        for (op, body) in [
            ("approver.add", add(&id3, &s3)),
            ("approver.revoke", json!({"key": id2})),
            ("recovery.cancel", json!({"seq": 2})),
        ] {
            assert_eq!(approver_rule(&st, &id1, op, &body, T + 1, None).map_err(|e| e.code), Err("suspended"), "{op}");
        }
    }

    /// The approvers chain's env.ts never goes back, for every op on it: a component.add (which no 72-hour rule
    /// judges) dated before the record it follows is refused on replay.
    #[test]
    fn an_approvers_record_dated_before_the_one_it_follows_is_refused() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let (_, s) = key_of(&testkeys::approver(30));
        let p = b64(&s);
        std::fs::create_dir_all(d.join("pub/draft-check")).unwrap();
        std::fs::write(d.join("pub/draft-check/key.pub"), format!("{p}\n")).unwrap();
        let (id2, s2) = key_of(&testkeys::approver(2));
        w.at = Some(T);
        w.append("approvers", "approver.add", &id2, add(&id2, &s2));
        w.at = Some(T);
        w.append("approvers", "component.add", "draft-check", json!({"name": "draft-check", "pub": p}));
        verify(&d).unwrap(); // the same time is not going back
        refuses("a component.add an hour before the record it follows", |w| {
            w.at = Some(T);
            w.append("approvers", "approver.add", &id2, add(&id2, &s2));
            std::fs::create_dir_all(w.dir.join("pub/draft-check")).unwrap();
            std::fs::write(w.dir.join("pub/draft-check/key.pub"), format!("{p}\n")).unwrap();
            w.at = Some(T - 3_600_000);
            w.append("approvers", "component.add", "draft-check", json!({"name": "draft-check", "pub": p}));
        });
    }

    #[test]
    fn replay_settles_a_revocation_at_the_first_approvers_record_after_its_wait() {
        let d = tmp();
        let (mut w, _k1, id1, k2, _id2) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        let k3 = testkeys::approver(3);
        let (id3, s3) = key_of(&k3);
        w.approver = k2;
        w.at = Some(T + APPROVER_WAIT_MS);
        w.append("approvers", "approver.add", &id3, add(&id3, &s3));
        let st = verify(&d).unwrap();
        assert_eq!(st.approvers[&id1].revoked_at, Some(3), "revoked at the record signed once the wait was over");
        assert!(!st.key_valid(&id1, None, true), "gone even for a narrowing");
    }

    #[test]
    fn a_seasoned_device_cancels_the_revocation_and_its_target_cannot() {
        let d = tmp();
        let (mut w, k1, id1, k2, _) = seasoned_pair(&d);
        as_recovery(&mut w, T, "approver.revoke", &id1, revoke(&id1));
        let mut own = clone_writer(&w, &d);
        own.approver = k1;
        own.at = Some(T + 1);
        own.append("approvers", "recovery.cancel", "cancel", cancel(2));
        assert!(verify(&d).is_err(), "the target is suspended: it cancels nothing, its own revocation included");
        std::fs::remove_file(d.join("log/approvers/0000000003.cbor")).unwrap();
        w.approver = k2;
        w.at = Some(T + 1);
        w.append("approvers", "recovery.cancel", "cancel", cancel(2));
        let st = verify(&d).unwrap();
        assert_eq!(st.revocations[0].cancelled, Some(3));
        assert!(!st.suspended(&id1, None) && st.key_valid(&id1, None, false));
        // and a cancel once the wait is over is refused
        let d2 = tmp();
        let (mut w2, _, id1b, k2b, _) = seasoned_pair(&d2);
        as_recovery(&mut w2, T, "approver.revoke", &id1b, revoke(&id1b));
        w2.approver = k2b;
        w2.at = Some(T + APPROVER_WAIT_MS);
        w2.append("approvers", "recovery.cancel", "cancel", cancel(2));
        assert!(verify(&d2).is_err(), "nothing pending to cancel");
    }

    fn clone_writer(w: &Writer, d: &Path) -> Writer {
        let mut c = Writer::new_resume(d);
        c.heads = w.heads.clone();
        c.seqs = w.seqs.clone();
        c
    }

    #[test]
    fn a_device_the_recovery_key_adds_is_provisional_and_cannot_launder_it() {
        let d = tmp();
        let (mut w, _k1, _id1, _k2, id2) = seasoned_pair(&d);
        let k3 = testkeys::approver(3);
        let (id3, s3) = key_of(&k3);
        as_recovery(&mut w, T, "approver.add", &id3, add(&id3, &s3));
        let st = verify(&d).unwrap();
        assert_eq!(st.approvers[&id3].provisional_until, T + APPROVER_WAIT_MS);
        // the device it adds stays provisional until the same moment
        let k4 = testkeys::approver(4);
        let (id4, s4) = key_of(&k4);
        w.approver = k3.clone();
        w.at = Some(T + 1);
        w.append("approvers", "approver.add", &id4, add(&id4, &s4));
        assert_eq!(verify(&d).unwrap().approvers[&id4].provisional_until, T + APPROVER_WAIT_MS);
        // until then it revokes no older approver
        w.at = Some(T + 2);
        w.append("approvers", "approver.revoke", &id2, revoke(&id2));
        assert!(verify(&d).is_err());
        assert_eq!(approver_rule(&st, &id3, "approver.revoke", &json!({"key": id2}), T + APPROVER_WAIT_MS - 1, None).unwrap_err().code,
                   "provisional");
        assert!(approver_rule(&st, &id3, "approver.revoke", &json!({"key": id2}), T + APPROVER_WAIT_MS, None).unwrap().at_once);
    }

    #[test]
    fn approver_rule_refuses_a_change_signed_far_from_the_writers_clock() {
        let d = tmp();
        let (_w, _k1, id1, _k2, _) = seasoned_pair(&d);
        let st = verify(&d).unwrap();
        let add = json!({});
        // no more than 10 minutes behind the writer's clock, and no more than 2 seconds ahead of it: no future ts
        assert_eq!(approver_rule(&st, &id1, "approver.add", &add, T, Some(T + APPROVER_SKEW_MS + 1)).unwrap_err().code, "clock");
        approver_rule(&st, &id1, "approver.add", &add, T, Some(T + APPROVER_SKEW_MS)).unwrap();
        assert_eq!(approver_rule(&st, &id1, "approver.add", &add, T + APPROVER_AHEAD_MS + 1, Some(T)).unwrap_err().code, "clock");
        approver_rule(&st, &id1, "approver.add", &add, T + APPROVER_AHEAD_MS, Some(T)).unwrap();
        // a replay has no clock: neither bound, however far off
        approver_rule(&st, &id1, "approver.add", &add, T + 86_400_000, None).unwrap();
        assert_eq!(approver_rule(&st, &id1, "approver.add", &json!([]), T, None).unwrap_err().code, "bad_body");
    }

    #[test]
    fn a_rotated_in_recovery_key_signs_on_replay_once_its_day_is_over() {
        let mk = |at: i64| {
            let d = tmp();
            let (mut w, ..) = seasoned_pair(&d);
            let (nid, ns) = key_of(&testkeys::approver(10));
            as_recovery(&mut w, T, "recovery.rotate", "recovery",
                        rotate_to(&nid, &ns));
            let k5 = testkeys::approver(5);
            let (id5, s5) = key_of(&k5);
            w.approver = testkeys::approver(10);
            w.at = Some(at);
            w.append("approvers", "approver.add", &id5, add(&id5, &s5));
            (d, nid)
        };
        let (early, _) = mk(T + RECOVERY_DELAY_MS - 1);
        assert!(verify(&early).is_err(), "not yet an approver");
        let (d, nid) = mk(T + RECOVERY_DELAY_MS);
        let st = verify(&d).unwrap();
        assert_eq!(st.approvers[&nid].kind, "recovery");
        assert_eq!(st.recovery_pub, b64(&[6u8; XWING_PUB_LEN]));
        assert!(st.approvers[&key_of(&testkeys::approver(9)).0].revoked_at.is_some(), "the old recovery key is gone");
    }

    #[test]
    fn effective_recovery_pub_takes_the_newest_due_uncancelled_rotation() {
        let mut st = verify(&{
            let d = tmp();
            Writer::new(&d);
            d
        })
        .unwrap();
        let rot = |seq, effective_ms, p: &str, cancelled| Rotation { seq, effective_ms, recovery_pub: p.into(),
                                                                     old: String::new(), new_key: String::new(), new_sec1: vec![], cancelled,
                                                                     settled: false };
        st.rotations = vec![rot(1, 100, "r1", None), rot(2, 200, "r2", Some(5)), rot(3, 300, "r3", None)];
        assert_eq!(st.effective_recovery_pub(99), st.recovery_pub);
        assert_eq!(st.effective_recovery_pub(100), "r1");
        assert_eq!(st.effective_recovery_pub(250), "r1", "a cancelled rotation never takes effect");
        assert_eq!(st.effective_recovery_pub(300), "r3");
    }

    #[test]
    fn the_approvers_chain_adds_and_revokes_devices_only() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let k2 = testkeys::approver(2);
        let (id2, _) = key_of(&k2);
        w.append("approvers", "approver.add", &id2, add_body(&k2));
        w.append("approvers", "approver.revoke", &id2, revoke(&id2));
        let st = verify(&d).unwrap();
        assert_eq!(st.approvers[&id2].revoked_at, Some(2));
        let (id9, _) = key_of(&testkeys::approver(9));
        refuses("an added recovery approver", |w| {
            let mut b = add_body(&k2);
            b["kind"] = json!("recovery");
            w.append("approvers", "approver.add", "k", b);
        });
        refuses("an approver.add with another field", |w| {
            let mut b = add_body(&k2);
            b["note"] = json!("x");
            w.append("approvers", "approver.add", "k", b);
        });
        refuses("a key id that is not its key's", |w| {
            let mut b = add_body(&k2);
            b["key"] = json!("0".repeat(32));
            w.append("approvers", "approver.add", "k", b);
        });
        refuses("an approver added twice", |w| {
            w.append("approvers", "approver.add", "k", add_body(&testkeys::approver(1)));
        });
        refuses("the recovery approver revoked", |w| {
            w.append("approvers", "approver.revoke", "k", revoke(&id9));
        });
        refuses("a key revoked twice", |w| {
            w.append("approvers", "approver.add", "k", add_body(&k2));
            w.append("approvers", "approver.revoke", "k", revoke(&id2));
            w.append("approvers", "approver.revoke", "k", revoke(&id2));
        });
        refuses("an unknown key revoked", |w| {
            w.append("approvers", "approver.revoke", "k", revoke(&"1".repeat(32)));
        });
    }

    #[test]
    fn a_component_is_enrolled_only_with_the_key_it_published() {
        let d = tmp();
        let mut w = Writer::new(&d);
        let (_, s) = key_of(&testkeys::approver(30));
        let p = b64(&s);
        std::fs::create_dir_all(d.join("pub/draft-check")).unwrap();
        std::fs::write(d.join("pub/draft-check/key.pub"), format!("{p}\n")).unwrap();
        assert_eq!(published_pub(&d, "draft-check"), p);
        assert_eq!(published_pub(&d, "keyring"), "");
        w.append("approvers", "component.add", "draft-check", json!({"name": "draft-check", "pub": p}));
        assert_eq!(verify(&d).unwrap().components["draft-check"], p);
        let (_, other) = key_of(&testkeys::approver(31));
        w.append("approvers", "component.add", "draft-check", json!({"name": "draft-check", "pub": b64(&other)}));
        assert!(verify(&d).is_err(), "not the key it published");
        refuses("an unknown component", |w| {
            w.append("approvers", "component.add", "x", json!({"name": "shell", "pub": p}));
        });
    }

    fn genesis() -> Value {
        let (s1, s9) = (testkeys::sec1(&testkeys::approver(1)), testkeys::sec1(&testkeys::approver(9)));
        let (_, sc) = key_of(&testkeys::approver(30));
        json!({"v": 1, "approvers": [
                {"key": p256_key_id(&s1), "pub": b64(&s1), "kind": "hardware", "agree_sha256": agree_sha(&p256_key_id(&s1))},
                {"key": p256_key_id(&s9), "pub": b64(&s9), "kind": "recovery"}],
            "audit_pub": b64(&[5u8; XWING_PUB_LEN]), "recovery_pub": b64(&[6u8; XWING_PUB_LEN]),
            "components": {"draft-check": b64(&sc)}, "blob_sha256": "00".repeat(32), "ts": 1, "salt": b64(&[3; 16]), "hmac": b64(&[0; 32])})
    }

    #[test]
    fn every_genesis_rule_refuses_on_its_own() {
        check_genesis(&genesis()).unwrap();
        let s2 = testkeys::sec1(&testkeys::approver(2));
        let mut two_devices = genesis();
        two_devices["approvers"].as_array_mut().unwrap().push(json!({"key": p256_key_id(&s2), "pub": b64(&s2), "kind": "hardware",
                                                                          "agree_sha256": agree_sha(&p256_key_id(&s2))}));
        check_genesis(&two_devices).unwrap();
        let app = |base: &Value, i: usize, k: &str, v: Value| {
            let mut g = base.clone();
            g["approvers"][i][k] = v;
            g
        };
        let mut bad: Vec<(&str, Value)> = vec![
            ("v 2", json!({"v": 2})),
            ("a tenth field", json!({"extra": 1})),
            ("a salt of 15 bytes", json!({"salt": b64(&[3; 15])})),
            ("a salt of 17 bytes", json!({"salt": b64(&[3; 17])})),
            ("a salt not in base64url", json!({"salt": "AwMDAwMDAwMDAwMDAwMDAw=="})),
            ("a time that is not an integer", json!({"ts": "1"})),
            ("no approvers", json!({"approvers": []})),
            ("no device", json!({"approvers": [genesis()["approvers"][1]]})),
            ("a short audit_pub", json!({"audit_pub": b64(&[5u8; XWING_PUB_LEN - 1])})),
            ("a recovery_pub of another length", json!({"recovery_pub": b64(&[5u8; XWING_PUB_LEN + 1])})),
            ("an unknown component", json!({"components": {"shell": b64(&s2)}})),
            ("a component key off the curve", json!({"components": {"keyring": b64(&[4u8; 65])}})),
            ("components not a map", json!({"components": []})),
        ]
        .into_iter()
        .map(|(why, p)| {
            let mut g = genesis();
            for (k, v) in p.as_object().unwrap() {
                g[k] = v.clone();
            }
            (why, g)
        })
        .collect();
        bad.push(("a kind that is not text", app(&two_devices, 2, "kind", json!(5))));
        let mut two_recovery = app(&two_devices, 2, "kind", json!("recovery"));
        two_recovery["approvers"][2].as_object_mut().unwrap().remove("agree_sha256");
        bad.push(("two recovery approvers", two_recovery));
        bad.push(("a device with a fifth field", app(&genesis(), 0, "note", json!("x"))));
        bad.push(("a recovery approver with a key-agreement key", app(&genesis(), 1, "agree_sha256", json!("a".repeat(64)))));
        for (_, v) in not_a_sha("agree_sha256") {
            bad.push(("a key-agreement key not named by a sha256", app(&genesis(), 0, "agree_sha256", v)));
        }
        let mut without = genesis();
        without["approvers"][0].as_object_mut().unwrap().remove("agree_sha256");
        bad.push(("a device without a key-agreement key", without));
        let first = two_devices["approvers"][0]["agree_sha256"].clone();
        bad.push(("two devices with one key-agreement key", app(&two_devices, 2, "agree_sha256", first)));
        for missing in ["key", "pub"] {
            let mut g = app(&genesis(), 0, "id", json!("x"));
            g["approvers"][0].as_object_mut().unwrap().remove(missing);
            bad.push((if missing == "key" { "an approver without a key id" } else { "an approver without a key" }, g));
        }
        bad.push(("a key id that is not its key's", app(&genesis(), 0, "key", json!("0".repeat(32)))));
        bad.push(("an approver key off the curve", app(&genesis(), 0, "pub", json!(b64(&[4u8; 65])))));
        for (why, g) in bad {
            assert!(check_genesis(&g).is_err(), "{why}");
        }
    }

    #[test]
    fn check_pub_takes_uncompressed_p256_points_only() {
        let k = testkeys::approver(3);
        let s = testkeys::sec1(&k);
        assert_eq!(check_pub(&json!(b64(&s))).unwrap(), s);
        let compressed = k.verifying_key().to_encoded_point(true).as_bytes().to_vec();
        assert!(check_pub(&json!(b64(&compressed))).is_err());
        assert!(check_pub(&json!(b64(&[4u8; 65]))).is_err());
        assert!(check_pub(&json!(b64(&s[..64]))).is_err());
        assert!(check_pub(&json!(5)).is_err());
        assert!(xwing_len(&json!(b64(&[0u8; XWING_PUB_LEN]))));
        assert!(!xwing_len(&json!(b64(&[0u8; XWING_PUB_LEN - 1]))) && !xwing_len(&json!(1)));
    }

    #[test]
    fn read_limited_reads_up_to_its_limit() {
        let d = tmp();
        for n in [7usize, 8, 9, 20] {
            std::fs::write(d.join(format!("f{n}")), vec![b'a'; n]).unwrap();
        }
        assert_eq!(read_limited(&d.join("f7"), 8).unwrap().len(), 7);
        assert_eq!(read_limited(&d.join("f8"), 8).unwrap(), vec![b'a'; 8]);
        assert!(read_limited(&d.join("f9"), 8).is_err());
        assert!(read_limited(&d.join("f20"), 8).is_err());
    }

    #[test]
    fn an_unreadable_log_directory_is_an_error_not_an_empty_chain() {
        let d = tmp();
        Writer::new(&d);
        std::fs::create_dir_all(d.join("log")).unwrap();
        std::fs::write(d.join("log/askers"), b"not a directory").unwrap();
        assert!(verify(&d).is_err());
    }

    /// What a suspended device may still sign: stop.all, asker.revoke, and an asker.suspend whose `on` is exactly
    /// true; nothing on the approvers chain, and never a lift (frontdesk/chains.py narrows).
    #[test]
    fn only_a_narrowing_outside_the_approvers_chain_narrows() {
        for (chain, op, body, want) in [
            ("release", "stop.all", json!({}), true),
            ("askers", "asker.revoke", json!({}), true),
            ("askers", "asker.suspend", json!({"on": true}), true),
            ("askers", "asker.suspend", json!({"on": false}), false),
            ("askers", "asker.suspend", json!({"on": 1}), false),
            ("askers", "asker.suspend", json!({"on": "true"}), false),
            ("askers", "asker.suspend", json!({}), false),
            ("approvers", "stop.all", json!({}), false),
            ("approvers", "asker.revoke", json!({}), false),
            ("release", "policy.set", json!({}), false),
        ] {
            assert_eq!(narrows(chain, op, &body), want, "{chain} {op} {body}");
        }
    }

    #[test]
    fn every_record_rule_refuses_on_its_own() {
        let k = testkeys::approver(1);
        let good = || testsign::change("changes", "peer.verify", "a", 0, json!({}));
        // the record around the leaf
        for (why, f) in [("v 2", ("v", json!(2))), ("another chain", ("chain", json!("askers"))), ("another seq", ("seq", json!(2))),
                         ("a seq that is true, not 1", ("seq", json!(true))), ("a seq that is the string \"1\"", ("seq", json!("1"))),
                         ("a tenth field", ("extra", json!(1)))] {
            refuses(why, |w| {
                let hs = heads_of(w);
                let mut r = records(w, "changes", &k, &hs, 900, &[good()]).remove(0);
                r[f.0] = f.1;
                write_record(w, "changes", r);
            });
        }
        // the leaf itself, signed as it is
        for (why, f) in [("an eighth field", ("note", json!("x"))), ("not a change", ("t", json!("decision.page"))),
                         ("another chain", ("chain", json!("askers"))), ("op not text", ("op", json!(5))),
                         ("obj not text", ("obj", json!(5))), ("body not a map", ("body", json!([]))),
                         ("a base_version below 0", ("base_version", json!(-1))), ("a base_version that is false", ("base_version", json!(false)))] {
            refuses(why, |w| {
                let hs = heads_of(w);
                let mut l = good();
                l[f.0] = f.1;
                put(w, "changes", &k, &hs, 900, l);
            });
        }
        // and a good one written the same way is accepted
        let d = tmp();
        let mut w = Writer::new(&d);
        let hs = heads_of(&w);
        put(&mut w, "changes", &k, &hs, 900, good());
        verify(&d).unwrap();
    }

    /// A heads.accept naming the current heads and seqs, but for the chains in `past` (chain: its head and seq then).
    fn accept_named(w: &mut Writer, ts: i64, past: &[(&str, (String, u64))]) {
        let mut heads: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(w.heads[*c]))).collect();
        let mut seqs: serde_json::Map<String, Value> = CHAINS.iter().map(|c| (c.to_string(), json!(w.seqs[*c]))).collect();
        for (c, (h, n)) in past {
            heads.insert(c.to_string(), json!(h));
            seqs.insert(c.to_string(), json!(n));
        }
        w.at = Some(ts);
        w.append("release", "heads.accept", "heads", json!({"heads": heads, "seqs": seqs}));
    }

    /// Marks missing since `t0`: whether a heads.accept releases every chain.
    fn accepted(d: &Path, t0: i64) -> bool {
        let m = d.join("marks/r");
        std::fs::create_dir_all(&m).unwrap();
        std::fs::write(m.join("restored.json"), json!({"at": t0}).to_string()).unwrap();
        let mut st = verify(d).unwrap();
        check_marks_in(&m, "r", &mut st, false).unwrap();
        CHAINS.iter().all(|c| st.marks[*c] == "ok")
    }

    fn now_of(w: &Writer, c: &str) -> (String, u64) {
        (w.heads[c].clone(), w.seqs[c])
    }

    /// A heads.accept vouches for the heads the chains had when it was written, never for older ones in them: on
    /// release its own predecessor; on every other chain a head after which every record was signed against a release
    /// head at or after the heads.accept; and `seqs` naming the same positions (frontdesk/chains.py
    /// _names_its_heads; tests/test_frontdesk_chains.py).
    #[test]
    fn a_heads_accept_vouches_only_for_the_heads_at_its_own_position() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("release", "policy.set", "tc_a", json!({}));
        w.append("changes", "settings.set", "settings:a", json!({}));
        let t0 = T;
        let past = now_of(&w, "release");
        w.append("release", "policy.set", "tc_b", json!({}));
        accept_named(&mut w, t0 + 1, &[("release", past)]); // release's head before a record it never saw
        assert!(!accepted(&d, t0));
        accept_named(&mut w, t0 + 2, &[]); // a fresh one at the current heads
        assert!(accepted(&d, t0));
        let past = now_of(&w, "changes");
        w.append("changes", "settings.set", "settings:b", json!({}));
        accept_named(&mut w, t0 + 3, &[("changes", past)]); // another chain's head before a record it never saw
        assert!(!accepted(&d, t0));
        let off = (w.heads["changes"].clone(), w.seqs["changes"] - 1);
        accept_named(&mut w, t0 + 4, &[("changes", off)]); // the right head, a seq off by one
        assert!(!accepted(&d, t0));
        accept_named(&mut w, t0 + 5, &[]);
        assert!(accepted(&d, t0));
        // a record signed after it (against the release head that holds it) leaves it standing
        let before = {
            let st = verify(&d).unwrap();
            st.records["release"][st.records["release"].len() - 2].hash.clone()
        };
        w.append("changes", "settings.set", "settings:c", json!({}));
        assert!(accepted(&d, t0));
        // one appended after it but signed before it (against the release head before it) was never seen: refused
        let k = w.approver.clone();
        let mut hs = heads_of(&w);
        hs[2] = before;
        put(&mut w, "changes", &k, &hs, 900, testsign::change("changes", "settings.set", "settings:d", 0, json!({})));
        assert!(!accepted(&d, t0));
        accept_named(&mut w, t0 + 6, &[]);
        assert!(accepted(&d, t0));
        // one signed against a release head the chain never had: refused
        let mut hs = heads_of(&w);
        hs[2] = "ee".repeat(32);
        put(&mut w, "changes", &k, &hs, 901, testsign::change("changes", "settings.set", "settings:e", 0, json!({})));
        assert!(!accepted(&d, t0));
        // an older heads.accept never stands in for the newest: the newest decides
        accept_named(&mut w, t0 + 7, &[]);
        assert!(accepted(&d, t0));
        let past = now_of(&w, "release");
        w.append("release", "policy.set", "tc_c", json!({}));
        accept_named(&mut w, t0 + 8, &[("release", past)]);
        assert!(!accepted(&d, t0), "the newest names a past head; an older good one does not count");
        // and none signed at or before the moment the marks went missing
        accept_named(&mut w, t0, &[]);
        assert!(!accepted(&d, t0));
    }

    /// Marks missing, a heads.accept at the current heads: once a chain is rolled back below them, it vouches for
    /// nothing, and only a fresh one at the rolled-back heads does.
    #[test]
    fn a_rolled_back_chain_needs_a_fresh_heads_accept() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("changes", "settings.set", "settings:a", json!({}));
        w.append("changes", "settings.set", "settings:b", json!({}));
        let t0 = T;
        accept_named(&mut w, t0 + 1, &[]);
        assert!(accepted(&d, t0));
        std::fs::remove_file(d.join("log/changes").join(format!("{:010}.cbor", w.seqs["changes"]))).unwrap();
        assert!(!accepted(&d, t0));
        let st = verify(&d).unwrap();
        w.heads.insert("changes".into(), st.heads["changes"].clone());
        w.seqs.insert("changes".into(), st.seq("changes"));
        accept_named(&mut w, t0 + 2, &[]);
        assert!(accepted(&d, t0));
        // a head no chain ever had vouches for nothing, even at seq 0 on a chain with no records
        assert_eq!(w.seqs["askers"], 0);
        accept_named(&mut w, t0 + 3, &[("askers", ("ee".repeat(32), 0))]);
        assert!(!accepted(&d, t0));
    }

    /// After a restore every reader resumes on the owner's one heads.accept, with no new signature, as long as the
    /// writer refuses a late change (signed before the heads.accept, or against an older release head: desk-core's
    /// 409 `heads`) and the app re-signs it against the current heads. Appended as signed, the late change would
    /// leave a reader that had not yet loaded waiting for another heads.accept.
    #[test]
    fn every_reader_resumes_after_a_restore_once_a_late_change_is_re_signed() {
        let pause = || std::thread::sleep(std::time::Duration::from_millis(5));
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("changes", "settings.set", "settings:a", json!({}));
        let late_heads = heads_of(&w); // what the app signed its late change against, before the restore
        // the restore: neither reader has a mark; each notes when it found them missing
        assert!(load(&d, "r1").unwrap().marks_missing() && load(&d, "r2").unwrap().marks_missing());
        pause();
        w.accept_heads();
        assert!(!load(&d, "r1").unwrap().marks_missing(), "r1 resumes on the heads.accept");
        // the late change as signed (against the release head before the heads.accept) would strand r2
        {
            let d2 = tmp();
            for sub in ["anchor", "log"] {
                copy_dir(&d.join(sub), &d2.join(sub));
            }
            copy_dir(&d.join("marks/r2"), &d2.join("marks/r2"));
            let mut w2 = Writer::new_resume(&d2);
            w2.heads = w.heads.clone();
            w2.seqs = w.seqs.clone();
            let k = w.approver.clone();
            put(&mut w2, "changes", &k, &late_heads, 900, testsign::change("changes", "settings.set", "settings:late", 0, json!({})));
            assert!(load(&d2, "r2").unwrap().marks_missing(), "appended as signed, it strands r2");
        }
        // the writer refuses it (409 `heads`); the app re-signs it against the current heads
        pause();
        w.append("changes", "settings.set", "settings:late", json!({}));
        assert!(!load(&d, "r2").unwrap().marks_missing(), "r2 resumes with no new heads.accept");
        assert!(!load(&d, "r1").unwrap().marks_missing(), "r1 stays resumed");
    }

    fn copy_dir(from: &Path, to: &Path) {
        std::fs::create_dir_all(to).unwrap();
        for e in std::fs::read_dir(from).unwrap() {
            let e = e.unwrap();
            if e.file_type().unwrap().is_dir() {
                copy_dir(&e.path(), &to.join(e.file_name()));
            } else {
                std::fs::copy(e.path(), to.join(e.file_name())).unwrap();
            }
        }
    }

    #[test]
    fn marks_hold_across_loads_and_catch_a_rewrite() {
        let d = tmp();
        let mut w = Writer::new(&d);
        w.append("askers", "root.pin", "fp", json!({}));
        assert!(load(&d, "r").unwrap().marks_missing());
        std::thread::sleep(std::time::Duration::from_millis(5));
        w.accept_heads();
        assert!(!load(&d, "r").unwrap().marks_missing());
        // the same heads again, then one more record: both still fine
        assert!(!load(&d, "r").unwrap().marks_missing());
        w.append("changes", "peer.verify", "x", json!({}));
        let st = load(&d, "r").unwrap();
        assert!(CHAINS.iter().all(|c| st.marks[*c] == "ok"));
        assert!(!load(&d, "r").unwrap().marks_missing());
        // a mark naming another head at its position: the chain was rewritten under it
        std::fs::write(d.join("marks/r/changes.json"), json!({"seq": 1, "head": "11".repeat(32)}).to_string()).unwrap();
        assert!(load(&d, "r").is_err());
        // a mark that cannot be read is an error, not a missing mark
        let mut st = verify(&d).unwrap();
        std::fs::remove_file(d.join("marks/r/changes.json")).unwrap();
        std::fs::create_dir_all(d.join("marks/r/changes.json")).unwrap();
        assert!(check_marks(&d, "r", &mut st, false).is_err());
    }
}
