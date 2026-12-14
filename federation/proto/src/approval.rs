// SPDX-License-Identifier: AGPL-3.0-only
//! Owner approvals, exactly as frontdesk/PROTOCOL.md §3 signs them (reference: frontdesk/proto.py).
//!
//!   env  = {salt, id, op, ts, nonce, key, ctr, heads: {approvers, askers, release, changes}}
//!   C    = H(dCBOR(env with heads.approvers removed))
//!   msg  = label ‖ C ‖ bytes(heads.approvers) ‖ root
//!   root = Merkle root, depth 8: leaf = H(0x00 ‖ dCBOR(leaf)), inner = H(0x01 ‖ L ‖ R); bit i of index says
//!          the sibling at level i is on the left
//!   sig  = ECDSA P-256 / SHA-256 over msg, raw r‖s
//!
//! On the wire: {env, leaves: [{leaf, index, path}], sig}. federation and fed-signer are senders: they get the
//! envelope and only the leaves that concern them.

use crate::crypto::{h, p256_verify, unb64, unhex32};
use crate::dcbor;
use serde_json::{Map, Value};
use thiserror::Error;

pub const DEPTH: usize = 8;
pub const CHAINS: [&str; 4] = ["approvers", "askers", "release", "changes"];
pub const LEAF_TYPES: [&str; 3] = ["change", "decision.page", "decision.sender"];

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ApprovalError {
    #[error("malformed approval: {0}")]
    Malformed(&'static str),
    #[error("bad signature")]
    BadSignature,
    #[error("unknown or revoked approver key")]
    UnknownKey,
    #[error("approval is for another operation")]
    WrongOp,
    #[error("approval expired or from the future")]
    Stale,
    #[error("approval already used")]
    Replayed,
    #[error("approver head is not in the chain")]
    UnknownHead,
}

use ApprovalError::Malformed;

/// A batch of cards' decisions: decision leaves only (frontdesk/proto.py DECIDE_BATCH).
pub const DECIDE_BATCH: &str = "asks.decide";
/// One card's decision, alone under its envelope: page leaf 0, sender leaf 1 (frontdesk/proto.py DECIDE_ONE).
pub const DECIDE_ONE: &str = "asks.decide1";
pub const DECIDE_OPS: [&str; 2] = [DECIDE_BATCH, DECIDE_ONE];

pub fn label_for(op: &str) -> &'static [u8] {
    if DECIDE_OPS.contains(&op) {
        b"suslik-decide-v1"
    } else {
        b"suslik-change-v1"
    }
}

/// frontdesk/proto.py check_env.
pub fn check_env(env: &Map<String, Value>) -> Result<(), ApprovalError> {
    const KEYS: [&str; 8] = ["salt", "id", "op", "ts", "nonce", "key", "ctr", "heads"];
    if env.len() != KEYS.len() || !KEYS.iter().all(|k| env.contains_key(*k)) {
        return Err(Malformed("an envelope has exactly salt, id, op, ts, nonce, key, ctr, heads"));
    }
    let text = |k: &str| env.get(k).and_then(Value::as_str);
    if text("salt").and_then(unb64).map(|s| s.len()) != Some(16) {
        return Err(Malformed("salt is 128 bits"));
    }
    if !text("nonce").and_then(unb64).is_some_and(|n| n.len() >= 16) {
        return Err(Malformed("nonce is at least 128 bits"));
    }
    if !text("op").is_some_and(|s| !s.is_empty()) || !text("id").is_some_and(|s| !s.is_empty()) {
        return Err(Malformed("op and id are text"));
    }
    for k in ["ts", "ctr"] {
        if !env.get(k).and_then(Value::as_i64).is_some_and(|n| n >= 0) {
            return Err(Malformed("ts and ctr are non-negative integers"));
        }
    }
    if text("key").map(str::len) != Some(32) {
        return Err(Malformed("key is a key id"));
    }
    let heads = env.get("heads").and_then(Value::as_object).ok_or(Malformed("heads"))?;
    if heads.len() != 4 || !CHAINS.iter().all(|c| heads.get(*c).and_then(Value::as_str).and_then(unhex32).is_some()) {
        return Err(Malformed("heads names the four chains"));
    }
    Ok(())
}

/// C = H(dCBOR(env with heads.approvers left out)).
pub fn commitment(env: &Map<String, Value>) -> Result<[u8; 32], ApprovalError> {
    check_env(env)?;
    let mut c = env.clone();
    let mut heads = env["heads"].as_object().unwrap().clone();
    heads.remove("approvers");
    c.insert("heads".into(), Value::Object(heads));
    Ok(h(&[&dcbor::encode(&Value::Object(c)).map_err(|_| Malformed("env not in the subset"))?]))
}

pub fn leaf_hash(leaf: &Value) -> Result<[u8; 32], ApprovalError> {
    let o = leaf.as_object().ok_or(Malformed("leaf"))?;
    if !o.get("t").and_then(Value::as_str).is_some_and(|t| LEAF_TYPES.contains(&t)) {
        return Err(Malformed("not a typed leaf"));
    }
    if o.get("salt").and_then(Value::as_str).and_then(unb64).map(|s| s.len()) != Some(16) {
        return Err(Malformed("a leaf's salt is 128 bits"));
    }
    let enc = dcbor::encode(leaf).map_err(|_| Malformed("leaf not in the subset"))?;
    Ok(h(&[&[0u8], &enc]))
}

pub fn inner(l: &[u8; 32], r: &[u8; 32]) -> [u8; 32] {
    h(&[&[1u8], l, r])
}

pub fn merkle_root_from(leaf_h: [u8; 32], index: u32, path: &[[u8; 32]]) -> Result<[u8; 32], ApprovalError> {
    if path.len() != DEPTH || index >= (1 << DEPTH) {
        return Err(Malformed("a path has exactly 8 hashes"));
    }
    let mut cur = leaf_h;
    let mut i = index;
    for sib in path {
        cur = if i & 1 == 1 { inner(sib, &cur) } else { inner(&cur, sib) };
        i >>= 1;
    }
    Ok(cur)
}

/// What a decision may carry under its op, as frontdesk/sender.py `_check` and `_check_verdict` hold it; the error is
/// sender.py's refusal code. An owner-written body, and a held verdict's second step, are valid only on one card
/// signed alone (`asks.decide1`, page leaf 0, sender leaf 1); `failed`, or no class, is never sent.
pub fn check_decision_shape(op: &str, page_index: u32, sender_index: u32, sender: &Value, verdict_class: Option<&str>)
    -> Result<(), &'static str> {
    if !DECIDE_OPS.contains(&op) {
        return Err("wrong_op");
    }
    let single = op == DECIDE_ONE;
    if single && (page_index != 0 || sender_index != 1) {
        return Err("not_alone");
    }
    if sender.get("kind").and_then(Value::as_str) == Some("owner") && !single {
        return Err("not_alone");
    }
    if sender.get("flagged") == Some(&Value::Bool(true)) && !single {
        return Err("flagged");
    }
    match verdict_class {
        Some("proceed") => Ok(()),
        Some("held") if sender.get("second") == Some(&Value::Bool(true)) && single => Ok(()),
        _ => Err("held"),
    }
}

pub fn signed_message(env: &Map<String, Value>, root: &[u8; 32]) -> Result<Vec<u8>, ApprovalError> {
    let c = commitment(env)?;
    let op = env["op"].as_str().unwrap();
    let mut msg = label_for(op).to_vec();
    msg.extend_from_slice(&c);
    msg.extend_from_slice(&unhex32(env["heads"]["approvers"].as_str().unwrap()).unwrap());
    msg.extend_from_slice(root);
    Ok(msg)
}

#[derive(Debug, Clone)]
pub struct SignedLeaf {
    pub leaf: Value,
    pub index: u32,
    pub path: Vec<[u8; 32]>,
}

impl SignedLeaf {
    pub fn parse(v: &Value) -> Result<Self, ApprovalError> {
        let o = v.as_object().ok_or(Malformed("leaves"))?;
        if o.len() != 3 {
            return Err(Malformed("a leaf entry is {leaf, index, path}"));
        }
        let leaf = o.get("leaf").filter(|l| l.is_object()).cloned().ok_or(Malformed("leaf"))?;
        let index = o.get("index").and_then(Value::as_u64).filter(|i| *i < 1 << DEPTH).ok_or(Malformed("index"))? as u32;
        let path = o
            .get("path")
            .and_then(Value::as_array)
            .ok_or(Malformed("path"))?
            .iter()
            .map(|p| p.as_str().and_then(unhex32).ok_or(Malformed("path")))
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Self { leaf, index, path })
    }

    pub fn root(&self) -> Result<[u8; 32], ApprovalError> {
        merkle_root_from(leaf_hash(&self.leaf)?, self.index, &self.path)
    }

    pub fn t(&self) -> &str {
        self.leaf.get("t").and_then(Value::as_str).unwrap_or("")
    }
    pub fn field(&self, k: &str) -> Option<&Value> {
        self.leaf.get(k)
    }
    pub fn body(&self) -> &Value {
        static NULL: Value = Value::Null;
        self.leaf.get("body").unwrap_or(&NULL)
    }
}

/// An approval as federation and fed-signer receive it: `{env, leaves: [{leaf, index, path}], sig}`.
#[derive(Debug, Clone)]
pub struct Approval {
    pub env: Map<String, Value>,
    pub leaves: Vec<SignedLeaf>,
    pub sig: Vec<u8>,
}

impl Approval {
    pub fn parse(v: &Value) -> Result<Self, ApprovalError> {
        let o = v.as_object().ok_or(Malformed("not an object"))?;
        if o.len() != 3 || !["env", "leaves", "sig"].iter().all(|k| o.contains_key(*k)) {
            return Err(Malformed("an approval is {env, leaves, sig}"));
        }
        let env = o["env"].as_object().ok_or(Malformed("env"))?.clone();
        check_env(&env)?;
        let leaves = o["leaves"]
            .as_array()
            .filter(|l| !l.is_empty() && l.len() <= 1 << DEPTH)
            .ok_or(Malformed("leaves"))?
            .iter()
            .map(SignedLeaf::parse)
            .collect::<Result<Vec<_>, _>>()?;
        let sig = o["sig"].as_str().and_then(unb64).filter(|b| b.len() == 64).ok_or(Malformed("sig"))?;
        Ok(Self { env, leaves, sig })
    }

    /// A decision as desk-core's outbound item carries it (frontdesk/PROTOCOL.md §10):
    /// `{C, env, page: {leaf, index, path}, sender: {leaf, index, path}, sig}`.
    pub fn parse_decision(v: &Value) -> Result<Self, ApprovalError> {
        let o = v.as_object().ok_or(Malformed("decision"))?;
        if o.keys().any(|k| !["C", "env", "page", "sender", "sig"].contains(&k.as_str())) {
            return Err(Malformed("a decision is {C, env, page, sender, sig}"));
        }
        let a = Self::parse(&serde_json::json!({"env": o.get("env"), "sig": o.get("sig"),
                                                 "leaves": [o.get("sender"), o.get("page")]}))?;
        if let Some(c) = o.get("C") {
            if c.as_str() != Some(hex::encode(commitment(&a.env)?).as_str()) {
                return Err(Malformed("C is not the envelope's commitment"));
            }
        }
        if a.leaves[0].t() != "decision.sender" || a.leaves[1].t() != "decision.page" {
            return Err(Malformed("a decision's leaves are its sender and page leaves"));
        }
        Ok(a)
    }

    pub fn op(&self) -> &str {
        self.env["op"].as_str().unwrap()
    }
    pub fn key(&self) -> &str {
        self.env["key"].as_str().unwrap()
    }
    pub fn id(&self) -> &str {
        self.env["id"].as_str().unwrap()
    }
    pub fn nonce(&self) -> &str {
        self.env["nonce"].as_str().unwrap()
    }
    pub fn ts_ms(&self) -> i64 {
        self.env["ts"].as_i64().unwrap()
    }
    pub fn ctr(&self) -> i64 {
        self.env["ctr"].as_i64().unwrap()
    }
    pub fn head(&self, chain: &str) -> &str {
        self.env["heads"][chain].as_str().unwrap()
    }

    /// Every leaf must verify, with the same signature, against `sec1`.
    pub fn verify_with(&self, sec1: &[u8]) -> Result<(), ApprovalError> {
        for l in &self.leaves {
            let msg = signed_message(&self.env, &l.root()?)?;
            if !p256_verify(sec1, &msg, &self.sig) {
                return Err(ApprovalError::BadSignature);
            }
        }
        Ok(())
    }

    /// The one `change` leaf for `op` this approval carries (the envelope's op must be it too).
    pub fn change(&self, op: &str) -> Result<&SignedLeaf, ApprovalError> {
        if self.op() != op {
            return Err(ApprovalError::WrongOp);
        }
        let mut it = self.leaves.iter().filter(|l| l.t() == "change" && l.field("op").and_then(Value::as_str) == Some(op));
        match (it.next(), it.next()) {
            (Some(l), None) => Ok(l),
            _ => Err(ApprovalError::WrongOp),
        }
    }

    pub fn leaf_of_type(&self, t: &str) -> Option<&SignedLeaf> {
        self.leaves.iter().find(|l| l.t() == t)
    }
}

#[cfg(any(test, feature = "testkit"))]
pub mod testsign {
    //! Sign envelopes the way the apps do, for tests.
    use super::*;
    use crate::crypto::{b64, p256_key_id, testkeys};
    use serde_json::json;

    pub fn sign(k: &p256::ecdsa::SigningKey, env: &Map<String, Value>, leaves: &[Value]) -> Value {
        let mut hashes: Vec<[u8; 32]> = (0..256u32).map(|n| h(&[b"pad", &n.to_be_bytes(), &rand::random::<[u8; 8]>()])).collect();
        for (i, l) in leaves.iter().enumerate() {
            hashes[i] = leaf_hash(l).unwrap();
        }
        let mut levels = vec![hashes.clone()];
        while levels.last().unwrap().len() > 1 {
            let next: Vec<[u8; 32]> = levels.last().unwrap().chunks(2).map(|p| inner(&p[0], &p[1])).collect();
            levels.push(next);
        }
        let root = levels.last().unwrap()[0];
        let sig = testkeys::sign(k, &signed_message(env, &root).unwrap());
        let entries: Vec<Value> = leaves
            .iter()
            .enumerate()
            .map(|(i, l)| {
                let path: Vec<String> = (0..DEPTH).map(|lv| hex::encode(levels[lv][(i >> lv) ^ 1])).collect();
                json!({"leaf": l, "index": i, "path": path})
            })
            .collect();
        json!({"env": env, "leaves": entries, "sig": b64(&sig)})
    }

    pub fn env(k: &p256::ecdsa::SigningKey, op: &str, heads: [&str; 4], ts: i64, ctr: i64) -> Map<String, Value> {
        json!({"salt": b64(&rand::random::<[u8; 16]>()), "id": hex::encode(rand::random::<[u8; 10]>()), "op": op,
               "ts": ts, "nonce": b64(&rand::random::<[u8; 16]>()), "key": p256_key_id(&testkeys::sec1(k)), "ctr": ctr,
               "heads": {"approvers": heads[0], "askers": heads[1], "release": heads[2], "changes": heads[3]}})
        .as_object()
        .unwrap()
        .clone()
    }

    pub fn change(chain: &str, op: &str, obj: &str, base_version: i64, body: Value) -> Value {
        json!({"t": "change", "salt": b64(&rand::random::<[u8; 16]>()), "chain": chain, "op": op, "obj": obj,
               "base_version": base_version, "body": body})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::crypto::unhex;
    use serde_json::{json, Value};

    fn vectors() -> Value {
        serde_json::from_str(include_str!("../../../frontdesk/vectors/envelope.json")).unwrap()
    }

    fn patch(v: &mut Value, p: &Value) {
        for (k, x) in p.as_object().unwrap() {
            if x.is_object() && v.get(k).is_some_and(Value::is_object) {
                patch(v.get_mut(k).unwrap(), x);
            } else {
                v[k] = x.clone();
            }
        }
    }

    /// frontdesk/vectors/sender-checks.json's op cases, as check_decision_shape sees them: (op, page index, sender
    /// index, sender leaf, verdict class) → sender.py's code.
    #[test]
    fn one_card_alone_and_a_batch_hold_what_sender_py_holds() {
        let owner = json!({"kind": "owner"});
        let tpl = json!({"kind": "template"});
        let second = |k: &str| json!({"kind": k, "second": true});
        let cases: [(&str, u32, u32, Value, Option<&str>, Result<(), &str>); 13] = [
            ("asks.decide1", 0, 1, owner.clone(), Some("proceed"), Ok(())),       // an owner body with its verdict
            ("asks.decide", 0, 1, owner.clone(), Some("proceed"), Err("not_alone")), // an owner body in a batch's envelope
            ("asks.decide1", 0, 1, owner.clone(), Some("held"), Err("held")),     // held, without the second step
            ("asks.decide1", 0, 1, second("template"), Some("held"), Ok(())),    // a held added sentence, second step
            ("asks.decide", 2, 3, second("template"), Some("held"), Err("held")), // the same in a batch
            ("asks.decide", 2, 3, tpl.clone(), Some("proceed"), Ok(())),          // a batch's second card
            ("asks.decide1", 1, 0, owner.clone(), Some("proceed"), Err("not_alone")), // one card, leaves swapped
            ("asks.decide1", 0, 2, tpl.clone(), Some("proceed"), Err("not_alone")),   // one card, another leaf beside it
            ("asks.decide1", 0, 1, second("owner"), Some("failed"), Err("held")),  // failed is never sent
            ("asks.decide1", 0, 1, owner.clone(), None, Err("held")),
            ("asks.decide", 0, 1, json!({"kind": "template", "flagged": true}), Some("proceed"), Err("flagged")),
            ("asks.decide1", 0, 1, json!({"kind": "template", "flagged": true}), Some("proceed"), Ok(())),
            ("peer.ask", 0, 1, owner.clone(), Some("proceed"), Err("wrong_op")),
        ];
        for (op, pi, si, snd, class, want) in cases {
            assert_eq!(check_decision_shape(op, pi, si, &snd, class), want, "{op} {pi} {si} {snd} {class:?}");
        }
        assert_eq!(label_for(DECIDE_ONE), b"suslik-decide-v1");
        assert_eq!(label_for(DECIDE_BATCH), b"suslik-decide-v1");
    }

    #[test]
    fn phase_two_envelope_vectors() {
        for c in vectors()["cases"].as_array().unwrap() {
            let env = c["env"].as_object().unwrap().clone();
            assert_eq!(hex::encode(commitment(&env).unwrap()), c["C_hex"].as_str().unwrap(), "{}", c["name"]);
            assert_eq!(label_for(env["op"].as_str().unwrap()), c["label"].as_str().unwrap().as_bytes());
            let pubk = crate::crypto::unb64(c["pub"].as_str().unwrap()).unwrap();
            let wire = json!({"env": c["env"], "sig": c["sig"],
                "leaves": c["leaves"].as_array().unwrap().iter()
                    .map(|l| json!({"leaf": l["leaf"], "index": l["index"], "path": l["path"]})).collect::<Vec<_>>()});
            let a = Approval::parse(&wire).unwrap();
            for (l, want) in a.leaves.iter().zip(c["leaves"].as_array().unwrap()) {
                assert_eq!(hex::encode(leaf_hash(&l.leaf).unwrap()), want["leaf_hash"].as_str().unwrap());
                assert_eq!(hex::encode(l.root().unwrap()), c["root_hex"].as_str().unwrap());
                let msg = signed_message(&env, &l.root().unwrap()).unwrap();
                assert_eq!(msg, unhex(c["msg_hex"].as_str().unwrap()).unwrap());
            }
            a.verify_with(&pubk).unwrap();
            for t in c["tampered"].as_array().unwrap() {
                let mut w = wire.clone();
                if let Some(p) = t.get("env_patch") {
                    patch(&mut w["env"], p);
                }
                if let Some(p) = t.get("leaf0_patch") {
                    patch(&mut w["leaves"][0]["leaf"], p);
                }
                if let Some(i) = t.get("index0") {
                    w["leaves"][0]["index"] = i.clone();
                }
                for k in t.as_object().unwrap().keys() {
                    assert!(["why", "env_patch", "leaf0_patch", "index0"].contains(&k.as_str()), "new tamper kind {k}");
                }
                let ok = Approval::parse(&w).map(|a| a.verify_with(&pubk).is_ok()).unwrap_or(false);
                assert!(!ok, "tampered vector passed: {}", t["why"]);
            }
        }
    }

    #[test]
    fn change_picks_exactly_one_leaf() {
        let k = crate::crypto::testkeys::approver(1);
        let z = "00".repeat(32);
        let env = testsign::env(&k, "peer.invite", [&z, &z, &z, &z], 1, 1);
        let w = testsign::sign(&k, &env, &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({}))]);
        let a = Approval::parse(&w).unwrap();
        a.verify_with(&crate::crypto::testkeys::sec1(&k)).unwrap();
        a.change("peer.invite").unwrap();
        assert_eq!(a.change("peer.accept").unwrap_err(), ApprovalError::WrongOp);
        let mut w2 = w.clone();
        w2["leaves"][0]["leaf"]["obj"] = json!("pr_2");
        assert_eq!(Approval::parse(&w2).unwrap().verify_with(&crate::crypto::testkeys::sec1(&k)),
                   Err(ApprovalError::BadSignature));
    }
}
