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
    #[error("this device's revocation is pending: it only narrows")]
    Suspended,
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

/// A `decision.page` leaf's exact fields (PROTOCOL.md §3, frontdesk/proto.py `PAGE_KEYS`).
pub const PAGE_KEYS: [&str; 7] = ["t", "salt", "ask", "ask_sha256", "body_sha256", "to", "heads_approvers"];

/// One decision's page and sender leaves, as frontdesk/sender.py `check_decision` and its `wrong_ask` hold them; the
/// error is sender.py's refusal code. The page has exactly its fields, the sender names it by hash, both name the same
/// ask, ask hash, body hash and recipient, the page's approvers head is the envelope's, and the sender's ask is the
/// item's: so a relay cannot move an owner's answer to another ask, not even to a later identical one.
pub fn check_page_and_sender(env: &Map<String, Value>, page: &Value, sender: &Value, item_ask: &str) -> Result<(), &'static str> {
    let po = page.as_object().ok_or("bad_leaf")?;
    if po.get("t").and_then(Value::as_str) != Some("decision.page") || sender.get("t").and_then(Value::as_str) != Some("decision.sender") {
        return Err("bad_leaf");
    }
    if po.len() != PAGE_KEYS.len() || !PAGE_KEYS.iter().all(|k| po.contains_key(*k)) {
        return Err("bad_leaf");
    }
    let page_hash = hex::encode(leaf_hash(page).map_err(|_| "bad_leaf")?);
    if sender.get("page_leaf").and_then(Value::as_str) != Some(page_hash.as_str()) {
        return Err("page_leaf_mismatch");
    }
    if ["ask", "ask_sha256", "body_sha256", "to"].iter().any(|k| sender.get(*k) != Some(&po[*k])) {
        return Err("page_leaf_mismatch");
    }
    if Some(&po["heads_approvers"]) != env.get("heads").and_then(|hd| hd.get("approvers")) {
        return Err("page_leaf_mismatch");
    }
    if sender.get("ask").and_then(Value::as_str) != Some(item_ask) {
        return Err("wrong_ask");
    }
    Ok(())
}

/// What a decision may carry under its op, as frontdesk/sender.py `_check` and `_check_verdict` hold it; the error is
/// sender.py's refusal code. An owner-written body, and a held verdict's second step, are valid only on one card
/// signed alone (`asks.decide1`, page leaf 0, sender leaf 1); a `failed` verdict is never sent.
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
        // no verdict to judge (a template answer without an added sentence); fed-signer always has one
        None | Some("proceed") => Ok(()),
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

    /// frontdesk/vectors/sender-checks.json, read as it is: every decision there, as check_decision_shape sees it
    /// (op, page and sender index, sender leaf, draft-check's class). A case sender.py accepts passes; a case it
    /// refuses with a shape code (not_alone, held) is refused with that code; and check_decision_shape never refuses
    /// a case with any code other than sender.py's.
    #[test]
    fn decisions_are_held_to_sender_py_on_its_own_vectors() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/sender-checks.json")).unwrap();
        let (mut decisions, mut refused) = (0, 0);
        for c in v["cases"].as_array().unwrap() {
            let Some(d) = c["item"].get("decision") else { continue };
            decisions += 1;
            let class = c["item"].get("verdict").and_then(|v| v["obj"]["class"].as_str());
            let got = check_decision_shape(d["env"]["op"].as_str().unwrap(), d["page"]["index"].as_u64().unwrap() as u32,
                                           d["sender"]["index"].as_u64().unwrap() as u32, &d["sender"]["leaf"], class);
            let (name, code) = (c["name"].as_str().unwrap(), c["code"].as_str().unwrap());
            match got {
                Ok(()) => assert!(!["not_alone", "held"].contains(&code), "{name}: sender.py refuses it with {code}"),
                Err(e) => {
                    assert_eq!(e, code, "{name}");
                    refused += 1;
                }
            }
        }
        assert!(decisions >= 20 && refused >= 3, "{decisions} decisions, {refused} refused: the vectors lost their op cases");
    }

    /// The page and sender leaves against sender.py's own cases: every case it refuses as bad_leaf,
    /// page_leaf_mismatch or wrong_ask is refused with that code here, and every other decision passes this check.
    #[test]
    fn page_and_sender_leaves_are_held_to_sender_py_on_its_own_vectors() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/sender-checks.json")).unwrap();
        const OURS: [&str; 3] = ["bad_leaf", "page_leaf_mismatch", "wrong_ask"];
        let (mut decisions, mut refused) = (0, Vec::new());
        for c in v["cases"].as_array().unwrap() {
            let Some(d) = c["item"].get("decision") else { continue };
            decisions += 1;
            let (name, code) = (c["name"].as_str().unwrap(), c["code"].as_str().unwrap());
            let got = check_page_and_sender(d["env"].as_object().unwrap(), &d["page"]["leaf"], &d["sender"]["leaf"],
                                            c["item"]["ask"].as_str().unwrap());
            if OURS.contains(&code) {
                assert_eq!(got, Err(code), "{name}");
                refused.push(code);
            } else {
                assert_eq!(got, Ok(()), "{name}: sender.py refuses it with {code}, later");
            }
        }
        assert!(decisions >= 20 && refused.contains(&"page_leaf_mismatch") && refused.contains(&"wrong_ask"),
                "{decisions} decisions, refused {refused:?}: the vectors lost their ask cases");
    }

    /// What the vectors do not show: each of the page's fields missing or one too many, and each agreement on its own.
    #[test]
    fn a_page_leaf_has_exactly_its_fields_and_agrees_with_its_sender() {
        let env = json!({"heads": {"approvers": "aa"}}).as_object().unwrap().clone();
        let page = json!({"t": "decision.page", "salt": crate::crypto::b64(&[1; 16]), "ask": "ak_1", "ask_sha256": "a", "body_sha256": "b",
                          "to": {"channel": "group"}, "heads_approvers": "aa"});
        let sender_of = |p: &Value| json!({"t": "decision.sender", "ask": p["ask"], "ask_sha256": p["ask_sha256"],
                                            "body_sha256": p["body_sha256"], "to": p["to"],
                                            "page_leaf": leaf_hash(p).map(hex::encode).unwrap_or_default()});
        assert_eq!(check_page_and_sender(&env, &page, &sender_of(&page), "ak_1"), Ok(()));
        for k in PAGE_KEYS.iter().filter(|k| **k != "t") {
            let mut p = page.clone();
            p.as_object_mut().unwrap().remove(*k);
            assert_eq!(check_page_and_sender(&env, &p, &sender_of(&p), "ak_1"), Err("bad_leaf"), "without {k}");
        }
        let mut extra = page.clone();
        extra["parts"] = json!(1);
        assert_eq!(check_page_and_sender(&env, &extra, &sender_of(&extra), "ak_1"), Err("bad_leaf"), "a field more");
        for k in ["ask", "ask_sha256", "body_sha256", "to"] {
            let mut s = sender_of(&page);
            s[k] = json!("other");
            assert_eq!(check_page_and_sender(&env, &page, &s, "ak_1"), Err("page_leaf_mismatch"), "{k} differs");
        }
        let mut s = sender_of(&page);
        s["page_leaf"] = json!("00".repeat(32));
        assert_eq!(check_page_and_sender(&env, &page, &s, "ak_1"), Err("page_leaf_mismatch"), "another page leaf");
        let mut moved = page.clone();
        moved["heads_approvers"] = json!("bb");
        assert_eq!(check_page_and_sender(&env, &moved, &sender_of(&moved), "ak_1"), Err("page_leaf_mismatch"), "another approvers head");
        assert_eq!(check_page_and_sender(&env, &page, &sender_of(&page), "ak_2"), Err("wrong_ask"), "the item is another ask");
    }

    /// What the vectors do not show: a single card's leaves out of place, another leaf beside them, `failed`,
    /// a flagged card in a batch, and an op that is no decision.
    #[test]
    fn one_card_alone_and_a_batch_at_their_edges() {
        let owner = json!({"kind": "owner"});
        let tpl = json!({"kind": "template"});
        type Case<'a> = (&'a str, u32, u32, Value, Option<&'a str>, Result<(), &'a str>);
        let cases: [Case; 8] = [
            ("asks.decide1", 1, 0, owner.clone(), Some("proceed"), Err("not_alone")), // one card, leaves swapped
            ("asks.decide1", 0, 2, tpl.clone(), Some("proceed"), Err("not_alone")),   // one card, another leaf beside it
            ("asks.decide1", 0, 1, json!({"kind": "owner", "second": true}), Some("failed"), Err("held")), // never sent
            ("asks.decide1", 0, 1, owner.clone(), None, Ok(())),
            ("asks.decide", 2, 3, tpl.clone(), Some("proceed"), Ok(())),          // a batch's second card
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

    fn signed(op: &str, leaves: &[Value]) -> Value {
        let k = crate::crypto::testkeys::approver(1);
        let z = "00".repeat(32);
        testsign::sign(&k, &testsign::env(&k, op, [&z, &z, &z, &z], 1234, 7), leaves)
    }

    fn leaf(t: &str) -> Value {
        json!({"t": t, "salt": crate::crypto::b64(&rand::random::<[u8; 16]>())})
    }

    #[test]
    fn every_envelope_rule_refuses_on_its_own() {
        let w = signed("peer.invite", &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({}))]);
        Approval::parse(&w).unwrap();
        let b = crate::crypto::b64;
        let cases: Vec<(&str, Value)> = vec![
            ("a ninth field", json!({"extra": 1})),
            ("salt of 120 bits", json!({"salt": b(&[1; 15])})),
            ("nonce of 120 bits", json!({"nonce": b(&[1; 15])})),
            ("empty op", json!({"op": ""})),
            ("empty id", json!({"id": ""})),
            ("negative ts", json!({"ts": -1})),
            ("negative ctr", json!({"ctr": -1})),
            ("short key id", json!({"key": "a".repeat(31)})),
            ("a fifth head", json!({"heads": {"extra": "00".repeat(32)}})),
            ("a head that is not a hash", json!({"heads": {"askers": "00".repeat(31)}})),
        ];
        for (why, p) in cases {
            let mut bad = w.clone();
            patch(&mut bad["env"], &p);
            assert!(matches!(Approval::parse(&bad), Err(ApprovalError::Malformed(_))), "{why}");
            assert!(check_env(bad["env"].as_object().unwrap()).is_err(), "{why}");
        }
        let mut no_heads = w.clone();
        no_heads["env"]["heads"] = json!("none");
        assert!(Approval::parse(&no_heads).is_err());
    }

    #[test]
    fn an_approval_has_exactly_env_leaves_and_sig() {
        let w = signed("peer.invite", &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({}))]);
        let mut extra = w.clone();
        extra["more"] = json!(1);
        assert!(Approval::parse(&extra).is_err());
        let mut empty = w.clone();
        empty["leaves"] = json!([]);
        assert!(Approval::parse(&empty).is_err());
        let mut short_sig = w.clone();
        short_sig["sig"] = json!(crate::crypto::b64(&[1; 63]));
        assert!(Approval::parse(&short_sig).is_err());
    }

    #[test]
    fn accessors_read_the_envelope() {
        let w = signed("peer.invite", &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({"x": 1}))]);
        let a = Approval::parse(&w).unwrap();
        assert_eq!(a.id(), w["env"]["id"].as_str().unwrap());
        assert_eq!(a.nonce(), w["env"]["nonce"].as_str().unwrap());
        assert_eq!(a.key(), w["env"]["key"].as_str().unwrap());
        assert_eq!((a.ts_ms(), a.ctr()), (1234, 7));
        assert_eq!(a.change("peer.invite").unwrap().body(), &json!({"x": 1}));
        assert_eq!(a.leaves[0].field("obj"), Some(&json!("pr_1")));
    }

    #[test]
    fn a_leaf_entry_is_bounded() {
        let w = signed("peer.invite", &[testsign::change("changes", "peer.invite", "pr_1", 0, json!({}))]);
        let e = &w["leaves"][0];
        SignedLeaf::parse(e).unwrap();
        let mut last = e.clone();
        last["index"] = json!(255);
        assert_eq!(SignedLeaf::parse(&last).unwrap().index, 255);
        for (k, v) in [("index", json!(256)), ("index", json!(-1)), ("path", json!(["zz"])), ("leaf", json!("x"))] {
            let mut bad = e.clone();
            bad[k] = v.clone();
            assert!(SignedLeaf::parse(&bad).is_err(), "{k}={v}");
        }
        let mut four = e.clone();
        four["more"] = json!(1);
        assert!(SignedLeaf::parse(&four).is_err());
    }

    #[test]
    fn a_merkle_path_is_exactly_eight_hashes_below_256_leaves() {
        let l = [3u8; 32];
        let path = [[4u8; 32]; DEPTH];
        merkle_root_from(l, 255, &path).unwrap();
        assert!(merkle_root_from(l, 256, &path).is_err());
        assert!(merkle_root_from(l, 0, &path[..7]).is_err());
        assert!(merkle_root_from(l, 0, &[[4u8; 32]; 9]).is_err());
        // bit i of the index puts the sibling at level i on the left
        let mut want = l;
        for (lv, s) in path.iter().enumerate() {
            want = if (5 >> lv) & 1 == 1 { inner(s, &want) } else { inner(&want, s) };
        }
        assert_eq!(merkle_root_from(l, 5, &path).unwrap(), want);
        assert_ne!(merkle_root_from(l, 5, &path).unwrap(), merkle_root_from(l, 4, &path).unwrap());
    }

    #[test]
    fn change_takes_the_one_change_leaf_for_its_op() {
        let mine = testsign::change("changes", "peer.invite", "pr_1", 0, json!({}));
        let other = testsign::change("changes", "peer.accept", "pr_1", 0, json!({}));
        let a = Approval::parse(&signed("peer.invite", &[other.clone(), mine.clone()])).unwrap();
        assert_eq!(a.change("peer.invite").unwrap().leaf, mine);
        // a typed leaf that is not a change does not count, even naming the op
        let mut page = leaf("decision.page");
        page["op"] = json!("peer.invite");
        let a = Approval::parse(&signed("peer.invite", &[page, mine.clone()])).unwrap();
        assert_eq!(a.change("peer.invite").unwrap().leaf, mine);
        // two for the same op: refused
        let a = Approval::parse(&signed("peer.invite", &[mine.clone(), mine])).unwrap();
        assert_eq!(a.change("peer.invite").unwrap_err(), ApprovalError::WrongOp);
    }

    #[test]
    fn leaf_of_type_finds_that_type_only() {
        let (s, p) = (leaf("decision.sender"), leaf("decision.page"));
        let a = Approval::parse(&signed("asks.decide", &[s.clone(), p.clone()])).unwrap();
        assert_eq!(a.leaf_of_type("decision.page").unwrap().leaf, p);
        assert_eq!(a.leaf_of_type("decision.sender").unwrap().leaf, s);
        assert!(a.leaf_of_type("change").is_none());
    }

    fn decision(sender: Value, page: Value) -> Value {
        let w = signed("asks.decide", &[sender, page]);
        json!({"env": w["env"], "sender": w["leaves"][0], "page": w["leaves"][1], "sig": w["sig"]})
    }

    #[test]
    fn a_decision_is_its_sender_and_page_leaves_under_its_commitment() {
        let d = decision(leaf("decision.sender"), leaf("decision.page"));
        let a = Approval::parse_decision(&d).unwrap();
        assert_eq!(a.leaves[0].t(), "decision.sender");
        assert_eq!(a.leaves[1].t(), "decision.page");
        // C, when present, must be the envelope's commitment
        let mut with_c = d.clone();
        with_c["C"] = json!(hex::encode(commitment(d["env"].as_object().unwrap()).unwrap()));
        Approval::parse_decision(&with_c).unwrap();
        with_c["C"] = json!("00".repeat(32));
        assert!(Approval::parse_decision(&with_c).is_err());
        // nothing else rides along
        let mut extra = d.clone();
        extra["note"] = json!("x");
        assert!(Approval::parse_decision(&extra).is_err());
        // each leaf in its own place
        for (s, p) in [("decision.page", "decision.page"), ("decision.sender", "decision.sender"),
                       ("decision.page", "decision.sender"), ("change", "decision.page")] {
            let mut sl = leaf(s);
            if s == "change" {
                sl = testsign::change("changes", "asks.decide", "x", 0, json!({}));
            }
            assert!(Approval::parse_decision(&decision(sl, leaf(p))).is_err(), "{s} / {p}");
        }
    }
}
