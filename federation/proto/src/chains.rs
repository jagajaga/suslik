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
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use thiserror::Error;

pub const MAX_RECORDS: usize = 1_000_000;
pub const RECOVERY_DELAY_MS: i64 = 24 * 3600 * 1000;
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
    pub added: u64,
    pub revoked_at: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct Rotation {
    pub seq: u64,
    pub effective_ms: i64,
    pub recovery_pub: String,
    pub cancelled: bool,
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
    pub audit_pub: String,
    pub rotations: Vec<Rotation>,
    pub records: BTreeMap<String, Vec<Record>>,
    pub heads: BTreeMap<String, String>,
    /// chain → {head: seq}
    pub positions: BTreeMap<String, HashMap<String, u64>>,
    /// mark state per chain after check_marks: "ok" or "missing"
    pub marks: BTreeMap<String, &'static str>,
    pub root_pin: Option<String>,
    pub peers: BTreeMap<String, PeerBinding>,
}

impl State {
    pub fn seq(&self, chain: &str) -> u64 {
        self.records[chain].len() as u64
    }

    pub fn key_valid(&self, key: &str, at: Option<u64>) -> bool {
        let Some(a) = self.approvers.get(key) else { return false };
        let pos = at.unwrap_or_else(|| self.seq("approvers"));
        a.added <= pos && a.revoked_at.is_none_or(|r| r > pos)
    }

    pub fn valid_keys(&self) -> Vec<String> {
        self.approvers.keys().filter(|k| self.key_valid(k, None)).cloned().collect()
    }

    pub fn effective_recovery_pub(&self, now_ms: i64) -> &str {
        let mut p = self.recovery_pub.as_str();
        for r in &self.rotations {
            if !r.cancelled && r.effective_ms <= now_ms {
                p = &r.recovery_pub;
            }
        }
        p
    }

    /// The current heads are what the app last signed against: a restore (marks missing) needs a fresh signature
    /// over exactly them before anything is released.
    pub fn marks_missing(&self) -> bool {
        self.marks.values().any(|m| *m == "missing")
    }

    /// An approval federation or fed-signer acts on: signed by a key valid where the signer stood and still
    /// valid at this reader's head, against heads this reader has.
    pub fn verify_approval(&self, a: &Approval) -> Result<(), ApprovalError> {
        let ap = *self.positions["approvers"].get(a.head("approvers")).ok_or(ApprovalError::UnknownHead)?;
        for c in ["askers", "release", "changes"] {
            if !self.positions[c].contains_key(a.head(c)) {
                return Err(ApprovalError::UnknownHead);
            }
        }
        if !self.key_valid(a.key(), Some(ap)) || !self.key_valid(a.key(), None) {
            return Err(ApprovalError::UnknownKey);
        }
        a.verify_with(&self.approvers[a.key()].sec1)
    }

    /// After a restore: an approval made against exactly the current heads proves the owner saw them.
    pub fn at_current_heads(&self, a: &Approval) -> bool {
        CHAINS.iter().all(|c| a.head(c) == self.heads[*c])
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
    for a in apps {
        let ao = a.as_object().ok_or(ChainError::Bad("approver".into()))?;
        if ao.len() != 3 || !ao.contains_key("key") || !ao.contains_key("pub") {
            return bad("an approver is {key, pub, kind}");
        }
        let sec1 = check_pub(&ao["pub"])?;
        if ao["key"].as_str() != Some(p256_key_id(&sec1).as_str()) {
            return bad("an approver's key id does not match its key");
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
        || !leaf["base_version"].is_i64() || !leaf["body"].is_object()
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
        audit_pub: g["audit_pub"].as_str().unwrap().to_owned(),
        rotations: vec![],
        records: CHAINS.iter().map(|c| (c.to_string(), vec![])).collect(),
        heads: BTreeMap::new(),
        positions: BTreeMap::new(),
        marks: BTreeMap::new(),
        root_pin: None,
        peers: BTreeMap::new(),
    };
    for a in g["approvers"].as_array().unwrap() {
        let key = a["key"].as_str().unwrap().to_owned();
        let sec1 = unb64(a["pub"].as_str().unwrap()).unwrap();
        st.approvers.insert(key.clone(), Approver { key, sec1, kind: a["kind"].as_str().unwrap().to_owned(), added: 0, revoked_at: None });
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
            let key = env["key"].as_str().unwrap().to_owned();
            if !st.key_valid(&key, Some(ap)) {
                return bad(format!("{chain} #{i} is not signed by a valid approver"));
            }
            if let Some(rv) = st.approvers[&key].revoked_at {
                if rv <= acknowledged(&st, chain) {
                    return bad(format!("{chain} #{i} is signed by a key revoked before it"));
                }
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
    Ok(st)
}

fn acknowledged(st: &State, chain: &str) -> u64 {
    st.records[chain]
        .iter()
        .filter_map(|r| st.positions["approvers"].get(r.env["heads"]["approvers"].as_str().unwrap()).copied())
        .max()
        .unwrap_or(0)
}

fn apply_approver(st: &mut State, rec: &Record, circles_dir: &Path) -> Result<(), ChainError> {
    let (b, i) = (rec.body(), rec.seq);
    let signer_key = rec.env["key"].as_str().unwrap().to_owned();
    let signer_kind = st.approvers[&signer_key].kind.clone();
    match rec.op() {
        "approver.add" => {
            let bo = b.as_object().unwrap();
            if bo.keys().any(|k| !["key", "pub", "kind", "audit_wrap"].contains(&k.as_str())) || b["kind"] != json!("hardware") {
                return bad(format!("approvers #{i}: a bad approver.add"));
            }
            let sec1 = check_pub(&b["pub"])?;
            let key = b["key"].as_str().unwrap_or_default().to_owned();
            if p256_key_id(&sec1) != key || st.approvers.contains_key(&key) {
                return bad(format!("approvers #{i}: a bad approver.add"));
            }
            st.approvers.insert(key.clone(), Approver { key, sec1, kind: "hardware".into(), added: i, revoked_at: None });
        }
        "approver.revoke" => {
            let target = b["key"].as_str().and_then(|k| st.approvers.get_mut(k));
            match target {
                Some(t) if t.revoked_at.is_none() => {
                    if t.kind == "recovery" {
                        return bad(format!("approvers #{i}: the recovery approver is replaced only by recovery.rotate"));
                    }
                    t.revoked_at = Some(i);
                }
                _ => return bad(format!("approvers #{i}: revokes an unknown key")),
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
            if signer_kind != "recovery" {
                return bad(format!("approvers #{i}: a rotation is signed with the old recovery key"));
            }
            let new = &b["new"];
            let ok = new["pub"].as_str().and_then(unb64).map(|s| p256_key_id(&s)) == new["key"].as_str().map(str::to_owned)
                && !new["key"].as_str().is_some_and(|k| st.approvers.contains_key(k));
            if !ok || !xwing_len(&b["recovery_pub"]) || !xwing_len(&b["audit_pub"]) {
                return bad(format!("approvers #{i}: a bad rotation"));
            }
            st.rotations.push(Rotation {
                seq: i,
                effective_ms: rec.env["ts"].as_i64().unwrap() + RECOVERY_DELAY_MS,
                recovery_pub: b["recovery_pub"].as_str().unwrap().into(),
                cancelled: false,
            });
        }
        "recovery.cancel" => {
            let seq = b["seq"].as_u64();
            match st.rotations.iter_mut().find(|r| Some(r.seq) == seq) {
                Some(r) if signer_kind == "hardware" => r.cancelled = true,
                _ => return bad(format!("approvers #{i}: a bad cancel")),
            }
        }
        other => return bad(format!("approvers #{i}: {other} does not belong in this chain")),
    }
    Ok(())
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
    for r in st.records["release"].iter().rev().filter(|r| !r.in_batch()) {
        if r.op() != "heads.accept" || r.env["ts"].as_i64().unwrap_or(0) <= at_ms {
            continue;
        }
        let heads = &r.body()["heads"];
        return CHAINS.iter().all(|c| heads[*c].as_str().is_some_and(|h| st.positions[*c].contains_key(h)));
    }
    false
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
                    {"key": p256_key_id(&s1), "pub": b64(&s1), "kind": "hardware"},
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
            let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64;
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
            let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64;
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
    use super::testchains::Writer;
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
    #[test]
    fn the_askers_fold_vector_binds_each_peer_as_desk_core_folds_it() {
        use std::collections::BTreeSet;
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
                held += p.suspended as usize;
                revoked += p.revoked as usize;
                back_held += (last.op() == "asker.peer" && p.suspended) as usize;
            }
        }
        assert!(!peer_ids.is_empty() && held > 0 && revoked > 0 && back_held > 0, "the vector no longer covers a peer's suspension");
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
        let op = leaves[0]["op"].as_str().unwrap_or("x");
        let env = testsign::env(k, op, [&heads[0], &heads[1], &heads[2], &heads[3]], now_ms(), ctr);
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
        json!({"key": id, "pub": b64(&s), "kind": "hardware"})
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
        w.append("approvers", "approver.revoke", &id2, json!({"key": id2}));
        let st = verify(&d).unwrap();
        assert!(!st.key_valid(&id2, Some(0)), "not yet added");
        assert!(st.key_valid(&id2, Some(1)));
        assert!(!st.key_valid(&id2, Some(2)), "revoked at its own position");
        assert!(!st.key_valid(&id2, None));
        assert!(!st.key_valid("00".repeat(16).as_str(), None));
        assert!(st.key_valid(&k1, None));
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
        w.append("approvers", "approver.revoke", &id2, json!({"key": id2}));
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
        let rotate = json!({"new": {"key": nid, "pub": b64(&ns)}, "recovery_pub": r1, "audit_pub": b64(&[7u8; XWING_PUB_LEN])});
        w.approver = rec.clone();
        let a = w.append("approvers", "recovery.rotate", "recovery", rotate.clone());
        let ts = a["env"]["ts"].as_i64().unwrap();
        let st = verify(&d).unwrap();
        assert_eq!(st.effective_recovery_pub(ts + DAY_MS - 1), r0);
        assert_eq!(st.effective_recovery_pub(ts + DAY_MS), r1);
        // a device cancels it (rotation #1)
        w.approver = k1.clone();
        w.append("approvers", "recovery.cancel", "recovery", json!({"seq": 1}));
        let st = verify(&d).unwrap();
        assert!(st.rotations[0].cancelled);
        assert_eq!(st.effective_recovery_pub(ts + 2 * DAY_MS), r0);

        let rotated = |w: &mut Writer, body: Value| {
            let k = w.approver.clone();
            w.approver = testkeys::approver(9);
            w.append("approvers", "recovery.rotate", "recovery", body);
            w.approver = k;
        };
        refuses("a cancel signed with the recovery key", |w| {
            rotated(w, rotate.clone());
            w.approver = testkeys::approver(9);
            w.append("approvers", "recovery.cancel", "recovery", json!({"seq": 1}));
        });
        refuses("a cancel of no rotation", |w| {
            rotated(w, rotate.clone());
            w.append("approvers", "recovery.cancel", "recovery", json!({"seq": 2}));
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

    #[test]
    fn effective_recovery_pub_takes_the_newest_due_uncancelled_rotation() {
        let mut st = verify(&{
            let d = tmp();
            Writer::new(&d);
            d
        })
        .unwrap();
        let rot = |seq, effective_ms, p: &str, cancelled| Rotation { seq, effective_ms, recovery_pub: p.into(), cancelled };
        st.rotations = vec![rot(1, 100, "r1", false), rot(2, 200, "r2", true), rot(3, 300, "r3", false)];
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
        w.append("approvers", "approver.revoke", &id2, json!({"key": id2}));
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
            w.append("approvers", "approver.revoke", "k", json!({"key": id9}));
        });
        refuses("a key revoked twice", |w| {
            w.append("approvers", "approver.add", "k", add_body(&k2));
            w.append("approvers", "approver.revoke", "k", json!({"key": id2}));
            w.append("approvers", "approver.revoke", "k", json!({"key": id2}));
        });
        refuses("an unknown key revoked", |w| {
            w.append("approvers", "approver.revoke", "k", json!({"key": "1".repeat(32)}));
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
                {"key": p256_key_id(&s1), "pub": b64(&s1), "kind": "hardware"},
                {"key": p256_key_id(&s9), "pub": b64(&s9), "kind": "recovery"}],
            "audit_pub": b64(&[5u8; XWING_PUB_LEN]), "recovery_pub": b64(&[6u8; XWING_PUB_LEN]),
            "components": {"draft-check": b64(&sc)}, "blob_sha256": "00".repeat(32), "ts": 1, "salt": b64(&[3; 16]), "hmac": b64(&[0; 32])})
    }

    #[test]
    fn every_genesis_rule_refuses_on_its_own() {
        check_genesis(&genesis()).unwrap();
        let s2 = testkeys::sec1(&testkeys::approver(2));
        let mut two_devices = genesis();
        two_devices["approvers"].as_array_mut().unwrap().push(json!({"key": p256_key_id(&s2), "pub": b64(&s2), "kind": "hardware"}));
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
        bad.push(("two recovery approvers", app(&two_devices, 2, "kind", json!("recovery"))));
        bad.push(("an approver with a fourth field", app(&genesis(), 0, "note", json!("x"))));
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

    #[test]
    fn every_record_rule_refuses_on_its_own() {
        let k = testkeys::approver(1);
        let good = || testsign::change("changes", "peer.verify", "a", 0, json!({}));
        // the record around the leaf
        for (why, f) in [("v 2", ("v", json!(2))), ("another chain", ("chain", json!("askers"))), ("another seq", ("seq", json!(2))),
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
                         ("obj not text", ("obj", json!(5))), ("body not a map", ("body", json!([])))] {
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
