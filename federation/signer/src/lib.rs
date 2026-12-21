// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer: the root key, with no network (docs/CIRCLES.md §10.4, §9.2).
//!
//! federation reaches it only over a Unix socket, one JSON request per line. It signs nothing on
//! federation's word: every signature needs an owner approval it verifies itself against the chains it
//! mounts read-only (keeping its own marks, so federation cannot hand it an old chain), except leaf
//! certificate renewals, which it limits to one per group per 7 days for groups an approval created.
//!
//! What it signs, each under its own label (federation/proto/src/labels.rs):
//!   * leaf certificates, for groups created by an approved invite, accept or welcome, or an approved rejoin;
//!   * co-signatures of outgoing `ask`, `proposal`, `proposal.reply` (an approved peer.ask) and `answer`
//!     (an owner decision for exactly that inbound ask, whose own co-signature it checks);
//!   * typed statements (rejoin, endpoint moved, welcome, keypackage request), each with an approval.
//!
//! Compromised, federation can ask for one leaf certificate per approved group per 7 days, which it already
//! has; it cannot make the root speak for the owner.

use ed25519_dalek::{Signer as _, SigningKey};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use suslik_fedproto::approval::{check_decision_shape, check_page_and_sender, Approval, DECIDE_OPS};
use suslik_fedproto::chains::{self, HELD_SUSPENDED};
use suslik_fedproto::crypto::{b64, ed25519_verify, h, root_fingerprint, unb64};
use suslik_fedproto::frame::{Frame, Kind};
use suslik_fedproto::identity::{cert_tbs, valid_endpoint, LEAF_MAX_SECS};
use suslik_fedproto::{dcbor, labels};

pub const APPROVAL_MAX_AGE_MS: i64 = 24 * 3600 * 1000;
pub const RENEW_EVERY_SECS: u64 = 7 * 24 * 3600;
pub const NONCE_KEEP_MS: i64 = 48 * 3600 * 1000;
pub const MAX_REQUEST: usize = 256 * 1024;

#[derive(Debug)]
pub struct Refusal(pub String);

fn no<T>(why: impl Into<String>) -> Result<T, Refusal> {
    Err(Refusal(why.into()))
}

pub struct Config {
    /// its own volume: the plain root key, its ledger, and its marks (never backed up)
    pub key_dir: PathBuf,
    /// DATA_DIR/circles, read-only
    pub circles_dir: PathBuf,
    pub endpoint: String,
    /// DATA_DIR/circles/keys/fed-signer, group-writable: the root key sealed to the owner's recovery key, which the
    /// backup takes (CIRCLES.md §10.7). None: no backup of the root (tests).
    pub sealed_dir: Option<PathBuf>,
}

#[derive(Default, serde::Serialize, serde::Deserialize)]
struct Ledger {
    /// group (b64) → the approval that created it and when each certificate was issued (unix s)
    groups: BTreeMap<String, GroupEntry>,
    /// approval nonces already used (key id + nonce) → env ts (ms); kept 48 h
    used: BTreeMap<String, i64>,
    /// a co-signed answer's nonce → the hash of exactly what was signed, and the env ts (ms); kept 48 h. The same
    /// decision for the very same frame gets the same co-signature again (its first reply may have been lost)
    #[serde(default)]
    cosigned: BTreeMap<String, (String, i64)>,
    /// approval id → the one group it created
    bound: BTreeMap<String, String>,
}

#[derive(Default, Clone, serde::Serialize, serde::Deserialize)]
struct GroupEntry {
    approval: String,
    issued: Vec<u64>,
    /// when an approved rejoin certified a fresh leaf: its one rejoin statement may follow within 10 minutes
    #[serde(default)]
    rejoin_at: Option<u64>,
}

pub struct Signer {
    cfg: Config,
    root: SigningKey,
    ledger: Ledger,
    clock: Clock,
}

/// Unix time in milliseconds: the system clock, unless a test sets its own (`Signer::with_clock`) to check each
/// window at its exact edge.
pub type Clock = Box<dyn Fn() -> i64 + Send>;

fn now_ms() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64
}

fn write_private(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    let tmp = path.with_extension("tmp");
    {
        let mut f = std::fs::OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(&tmp)?;
        f.write_all(bytes)?;
        f.sync_all()?;
    }
    std::fs::rename(&tmp, path)
}

impl Signer {
    /// Load the root key, making it on first start (federation switched on for the first time).
    pub fn open(cfg: Config) -> std::io::Result<Self> {
        if !valid_endpoint(&cfg.endpoint) {
            return Err(std::io::Error::other("FEDERATION_ENDPOINT is not https://…/federation/v1"));
        }
        std::fs::create_dir_all(&cfg.key_dir)?;
        let kp = cfg.key_dir.join("root.key");
        let root = match std::fs::read(&kp) {
            Ok(b) => SigningKey::from_bytes(&b.try_into().map_err(|_| std::io::Error::other("root.key is not 32 bytes"))?),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                let k = SigningKey::generate(&mut rand::rngs::OsRng);
                write_private(&kp, &k.to_bytes())?;
                k
            }
            Err(e) => return Err(e),
        };
        // read the chains once at start, so a missing mark (a restore) is noticed now: only a later heads.accept counts
        let _ = chains::load_marked(&cfg.circles_dir, Some(&cfg.key_dir.join("marks")), "fed-signer");
        let ledger = match std::fs::read(cfg.key_dir.join("ledger.json")) {
            Ok(b) => serde_json::from_slice(&b).map_err(std::io::Error::other)?,
            Err(_) => Ledger::default(),
        };
        Ok(Self { cfg, root, ledger, clock: Box::new(now_ms) })
    }

    /// The same signer, reading the time from `clock` (unix ms) instead of the system clock.
    pub fn with_clock(mut self, clock: impl Fn() -> i64 + Send + 'static) -> Self {
        self.clock = Box::new(clock);
        self
    }

    fn now_ms(&self) -> i64 {
        (self.clock)()
    }

    fn now_s(&self) -> u64 {
        (self.clock)().div_euclid(1000) as u64
    }

    /// Seal the root key to the newest effective recovery key in the approvers chain and write it where the backup
    /// reads it (`root.sealed`), when that key changed. The plain key never leaves this volume. Returns whether it
    /// wrote. Without marks (a restore not yet accepted) it does nothing: it never seals to chains it has not accepted.
    pub fn backup_root(&self, now_ms: i64) -> std::io::Result<bool> {
        let Some(dir) = &self.cfg.sealed_dir else { return Ok(false) };
        let Ok(st) = chains::load_marked(&self.cfg.circles_dir, Some(&self.cfg.key_dir.join("marks")), "fed-signer") else {
            return Ok(false);
        };
        if st.marks_missing() {
            return Ok(false);
        }
        let recovery = st.effective_recovery_pub(now_ms).to_owned();
        let tag = hex::encode(h(&[recovery.as_bytes()]));
        let path = dir.join("root.sealed");
        if let Ok(old) = std::fs::read(&path) {
            if serde_json::from_slice::<Value>(&old).ok().and_then(|v| v["recovery_sha256"].as_str().map(|s| s == tag)) == Some(true) {
                return Ok(false);
            }
        }
        let sealed = suslik_fedproto::seal::seal(&recovery, "root", &self.root.to_bytes()).map_err(std::io::Error::other)?;
        // the pre-signed revocation too, so the recovery code alone can still revoke this root (CIRCLES.md §8.4)
        let notice = serde_json::to_vec(&self.revocation_notice()?).map_err(std::io::Error::other)?;
        let revocation = suslik_fedproto::seal::seal(&recovery, "revocation", &notice).map_err(std::io::Error::other)?;
        let out = json!({"v": 1, "fp": self.fp(), "root": b64(&self.root_pub()), "recovery_sha256": tag, "sealed": sealed,
                         "revocation": revocation, "at": now_ms});
        std::fs::create_dir_all(dir)?;
        let tmp = path.with_extension("tmp");
        std::fs::write(&tmp, serde_json::to_vec(&out).map_err(std::io::Error::other)?)?;
        std::fs::set_permissions(&tmp, std::os::unix::fs::PermissionsExt::from_mode(0o640))?;
        std::fs::rename(&tmp, &path)?;
        Ok(true)
    }

    pub fn root_pub(&self) -> [u8; 32] {
        self.root.verifying_key().to_bytes()
    }

    pub fn fp(&self) -> String {
        root_fingerprint(&self.root_pub())
    }

    fn save(&self) -> Result<(), Refusal> {
        let b = serde_json::to_vec(&self.ledger).map_err(|e| Refusal(e.to_string()))?;
        write_private(&self.cfg.key_dir.join("ledger.json"), &b).map_err(|e| Refusal(format!("ledger: {e}")))
    }

    fn chains(&self) -> Result<chains::State, Refusal> {
        chains::load_marked(&self.cfg.circles_dir, Some(&self.cfg.key_dir.join("marks")), "fed-signer").map_err(|e| Refusal(e.to_string()))
    }


    /// Verify an approval for `op`, fresh and unused, and use it up; returns it with the chains it was checked against.
    fn approved(&mut self, wire: &Value, ops: &[&str]) -> Result<(Approval, chains::State), Refusal> {
        let (a, st) = self.verified(wire, ops)?;
        self.use_up(&a)?;
        Ok((a, st))
    }

    fn nonce_key(a: &Approval) -> String {
        format!("{}:{}", a.key(), a.nonce())
    }

    fn use_up(&mut self, a: &Approval) -> Result<(), Refusal> {
        if self.ledger.used.insert(Self::nonce_key(a), a.ts_ms()).is_some() {
            return no("approval already used");
        }
        Ok(())
    }

    /// Every check on an approval but whether it was used before.
    fn verified(&mut self, wire: &Value, ops: &[&str]) -> Result<(Approval, chains::State), Refusal> {
        let a = if wire.get("page").is_some() { Approval::parse_decision(wire) } else { Approval::parse(wire) }
            .map_err(|e| Refusal(e.to_string()))?;
        if !ops.contains(&a.op()) {
            return no(format!("approval is for {}, not {:?}", a.op(), ops));
        }
        let st = self.chains()?;
        st.verify_approval(&a).map_err(|e| Refusal(e.to_string()))?;
        if st.marks_missing() {
            return no("restored or first start: the owner's app must accept the current heads (heads.accept) first");
        }
        let age = self.now_ms() - a.ts_ms();
        if !(-5 * 60_000..=APPROVAL_MAX_AGE_MS).contains(&age) {
            return no("approval expired or from the future");
        }
        // the owner's own root must be the one he pinned
        if st.root_pin.as_deref() != Some(self.fp().as_str()) && a.op() != "root.pin" {
            return no("this root is not pinned by the owner (root.pin)");
        }
        let cutoff = self.now_ms() - NONCE_KEEP_MS;
        self.ledger.used.retain(|_, ts| *ts > cutoff);
        self.ledger.cosigned.retain(|_, (_, ts)| *ts > cutoff);
        Ok((a, st))
    }

    pub fn handle(&mut self, req: &Value) -> Result<Value, Refusal> {
        let op = req.get("op").and_then(Value::as_str).unwrap_or("");
        let out = match op {
            "identity" => Ok(json!({"root": b64(&self.root_pub()), "fp": self.fp(), "endpoint": self.cfg.endpoint})),
            "leaf_cert" => self.leaf_cert(req),
            "cosign" => self.cosign(req),
            "statement" => self.statement(req),
            "revocation" => self.revocation(req),
            _ => no("unknown op"),
        }?;
        self.save()?;
        Ok(out)
    }

    fn leaf_cert(&mut self, req: &Value) -> Result<Value, Refusal> {
        let group = req.get("group").and_then(Value::as_str).and_then(unb64).filter(|g| (16..=64).contains(&g.len()));
        let Some(group) = group else { return no("group") };
        let gk = b64(&group);
        let sig_key: [u8; 32] = match req.get("sig_key").and_then(Value::as_str).and_then(unb64).map(|k| k.try_into()) {
            Some(Ok(k)) => k,
            _ => return no("sig_key"),
        };
        let not_after = req.get("not_after").and_then(Value::as_u64).ok_or(Refusal("not_after".into()))?;
        let now = self.now_s();
        if not_after <= now || not_after > now + LEAF_MAX_SECS {
            return no("not_after must be within 30 days");
        }
        match req.get("approval") {
            Some(w) if !w.is_null() => {
                let (a, _) = self.approved(w, &["peer.invite", "peer.accept", "peer.welcome", "peer.rejoin"])?;
                let body = a.change(a.op()).map_err(|e| Refusal(e.to_string()))?.body().clone();
                // accept, welcome and rejoin name their group; an invite creates exactly one
                if a.op() != "peer.invite" && body.get("group").and_then(Value::as_str) != Some(gk.as_str()) {
                    return no("approval is for another group");
                }
                match self.ledger.bound.get(a.id()) {
                    Some(g) if *g != gk => return no("this approval already created another group"),
                    _ => {}
                }
                self.ledger.bound.insert(a.id().to_owned(), gk.clone());
                let e = self.ledger.groups.entry(gk.clone()).or_default();
                if a.op() != "peer.rejoin" && !e.issued.is_empty() && e.approval != a.id() {
                    return no("group already certified under another approval");
                }
                e.approval = a.id().to_owned();
                e.issued.push(now);
                e.rejoin_at = (a.op() == "peer.rejoin").then_some(now);
            }
            _ => {
                let Some(e) = self.ledger.groups.get_mut(&gk) else { return no("no approval for this group") };
                if e.issued.last().is_some_and(|t| now < t + RENEW_EVERY_SECS) {
                    return no("one renewal per group per 7 days");
                }
                e.issued.push(now);
            }
        }
        let rp = self.root_pub();
        let id = root_fingerprint(&rp);
        let cert = self.root.sign(&cert_tbs(&id, &rp, &group, &self.cfg.endpoint, &sig_key, not_after));
        Ok(json!({"cert": b64(&cert.to_bytes()), "id": id, "root": b64(&rp), "endpoint": self.cfg.endpoint,
                  "not_after": not_after}))
    }

    fn cosign(&mut self, req: &Value) -> Result<Value, Refusal> {
        let group = req.get("group").and_then(Value::as_str).and_then(unb64).ok_or(Refusal("group".into()))?;
        let mut fv = req.get("frame").cloned().ok_or(Refusal("frame".into()))?;
        // the frame is checked as it will be sent, with a placeholder co-signature
        fv.as_object_mut().ok_or(Refusal("frame".into()))?.insert("cosig".into(), json!(b64(&[0u8; 64])));
        let mut frame = Frame::from_value(&fv).map_err(|e| Refusal(e.to_string()))?;
        frame.cosig = None;
        let recipients: Vec<String> = req
            .get("recipients")
            .and_then(Value::as_array)
            .ok_or(Refusal("recipients".into()))?
            .iter()
            .filter_map(|r| r.as_str().map(str::to_owned))
            .collect();
        if recipients.is_empty() {
            return no("recipients");
        }
        let approval = req.get("approval").ok_or(Refusal("approval".into()))?;
        match frame.kind {
            Kind::Ask | Kind::Proposal | Kind::ProposalReply => {
                let (a, st) = self.approved(approval, &["peer.ask"])?;
                let b = a.change("peer.ask").map_err(|e| Refusal(e.to_string()))?.body().clone();
                let peer = b.get("peer").and_then(Value::as_str).ok_or(Refusal("approval names no peer".into()))?;
                if recipients != [peer.to_owned()] {
                    return no("recipients are not the peer the owner approved");
                }
                if st.peer_by_fp(peer).is_none() {
                    return no("peer is not bound, or was revoked");
                }
                if frame.to.as_deref().is_some_and(|t| t != peer) {
                    return no("to");
                }
                // the approval binds the exact body: its hash
                let body_hash = hex::encode(h(&[&dcbor::encode(&frame.body).map_err(|e| Refusal(e.to_string()))?]));
                if b.get("body_sha256").and_then(Value::as_str) != Some(body_hash.as_str())
                    || b.get("type").and_then(Value::as_str) != Some(frame.kind.as_str())
                {
                    return no("body is not what the owner approved");
                }
                if frame.kind == Kind::ProposalReply && b.get("re").and_then(Value::as_str) != frame.re.as_deref() {
                    return no("re");
                }
            }
            Kind::Answer => {
                let (a, st) = self.verified(approval, &DECIDE_OPS)?;
                // first, as the senders (sender.py _check): the owner's brake holds on the last signer too
                if st.stopped() {
                    return no("stopped: Stop all release is on");
                }
                // A repeat of a co-signed answer goes through every check below again. Only "already used" is lifted,
                // and only for exactly what was signed: Ed25519 then gives the very same co-signature.
                let signed = hex::encode(h(&[&frame.cosig_input(&group, &recipients)]));
                let again = match self.ledger.cosigned.get(&Self::nonce_key(&a)) {
                    Some((first, _)) if *first == signed => true,
                    Some(_) => return no("approval already used"),
                    None => false,
                };
                if !again {
                    self.use_up(&a)?;
                }
                if a.leaves.len() != 2 || a.leaf_of_type("decision.page").is_none() {
                    return no("an answer comes with exactly its decision's two leaves");
                }
                let leaf = &a.leaf_of_type("decision.sender").ok_or(Refusal("answer needs the decision's sender leaf".into()))?.leaf;
                let page = a.leaf_of_type("decision.page").unwrap();
                // as sender.py: the page's exact fields, both leaves on one ask, and that ask the one this answers
                if let Err(code) = check_page_and_sender(&a.env, &page.leaf, leaf, frame.re.as_deref().unwrap_or_default()) {
                    return no(format!("{code}: the decision's page and sender leaves are not this answer's"));
                }
                if leaf.get("do").and_then(Value::as_str) != Some("send") {
                    return no("the decision does not send");
                }
                // interim (phase 2's renderer not ported yet): owner-written bodies only, and so one card signed alone
                // (asks.decide1), which the one-use nonce above keeps to this one answer
                if leaf.get("kind").and_then(Value::as_str) != Some("owner") {
                    return no("only owner-written answers are co-signed until the template renderer is ported");
                }
                // body_sha256 = dhash(the outgoing body object), as frontdesk's dhash
                let body_hash = hex::encode(h(&[&dcbor::encode(&frame.body).map_err(|e| Refusal(e.to_string()))?]));
                if leaf.get("body_sha256").and_then(Value::as_str) != Some(body_hash.as_str()) {
                    return no("body is not the one the owner signed");
                }
                self.check_verdict(&st, leaf, req.get("verdict"), &body_hash)?;
                // the verdict's class is draft-check's, verified above
                let sender_index = a.leaf_of_type("decision.sender").map(|l| l.index).unwrap_or(u32::MAX);
                let class = req.get("verdict").and_then(|v| v.get("obj")).and_then(|o| o.get("class")).and_then(Value::as_str);
                if let Err(code) = check_decision_shape(a.op(), page.index, sender_index, leaf, class) {
                    return no(format!("the decision's envelope does not allow it ({code}): an owner-written body, a held \
                                       verdict's second step and a flagged card are signed on one card alone (asks.decide1)"));
                }
                // the inbound ask: its co-signature by the peer's root, bound to this answer by ask_sha256
                let inbound = req.get("inbound").ok_or(Refusal("inbound ask".into()))?;
                let peer_root: [u8; 32] = inbound
                    .get("root")
                    .and_then(Value::as_str)
                    .and_then(unb64)
                    .and_then(|r| r.try_into().ok())
                    .ok_or(Refusal("inbound root".into()))?;
                let peer_fp = root_fingerprint(&peer_root);
                if st.peer_by_fp(&peer_fp).is_none() {
                    return no("asker's Suslik is not bound, or was revoked");
                }
                let ask = Frame::from_value(inbound.get("frame").ok_or(Refusal("inbound frame".into()))?)
                    .map_err(|e| Refusal(e.to_string()))?;
                if ask.kind != Kind::Ask || frame.re.as_deref() != Some(ask.id.as_str()) {
                    return no("answer is not a reply to this ask");
                }
                if !ed25519_verify(&peer_root, &ask.cosig_input(&group, &[self.fp()]), ask.cosig.as_deref().unwrap_or_default()) {
                    return no("inbound ask's co-signature does not verify");
                }
                // a peer's ask is named by the hash of the co-signed frame itself: no other ask has it
                let ask_hash = hex::encode(h(&[&ask.encode()]));
                if leaf.get("ask_sha256").and_then(Value::as_str) != Some(ask_hash.as_str()) {
                    return no("decision is for another ask");
                }
                // the owner signed the recipient as desk-core's card names it (docs/CIRCLES.md §14.2): channel group, and
                // the asker and person the askers chain binds to that peer's root; `members`, when the decision
                // carries them, must be exactly that root
                let to = leaf.get("to").cloned().unwrap_or(Value::Null);
                let bound = st.peer_by_fp(&peer_fp).ok_or(Refusal("asker's Suslik is not bound, or was revoked".into()))?;
                let members = match to.get("members") {
                    None => Some(vec![peer_fp.clone()]),
                    Some(m) => m.as_array().map(|m| m.iter().filter_map(Value::as_str).map(str::to_owned).collect::<Vec<_>>()),
                };
                if to.get("channel").and_then(Value::as_str) != Some("group")
                    || to.get("asker").and_then(Value::as_str) != Some(bound.asker.as_str())
                    || to.get("person").and_then(Value::as_str) != Some(bound.person.as_str())
                    || members != Some(recipients.clone())
                    || recipients != [peer_fp]
                {
                    return no("recipient is not the asker of that ask");
                }
                // last, after every other reason (desk-core's order): a suspended asker holds new answers. A hold, not a
                // refusal of the decision: its nonce is given back, so the same signed decision goes once he lifts it (a
                // repeat's stays used: its frame was co-signed)
                if bound.suspended {
                    if !again {
                        self.ledger.used.remove(&Self::nonce_key(&a));
                    }
                    return no(format!("{HELD_SUSPENDED}: the asker's Suslik is suspended; the answer waits until the owner lifts it"));
                }
                self.ledger.cosigned.insert(Self::nonce_key(&a), (signed, a.ts_ms()));
            }
            _ => return no("this type is not co-signed"),
        }
        let sig = self.root.sign(&frame.cosig_input(&group, &recipients));
        Ok(json!({"cosig": b64(&sig.to_bytes())}))
    }

    /// draft-check's verdict (frontdesk/PROTOCOL.md §9): `{obj: {v, k: "verdict", body_sha256, class, detail, at},
    /// sig, by: "draft-check"}`, signed with the draft-check component key the chains enrol; the decision's sender leaf
    /// names it by hash (`check`), and a held verdict needs the owner's second confirmation (`second: true`).
    fn check_verdict(&self, st: &chains::State, leaf: &Value, verdict: Option<&Value>, body_hash: &str) -> Result<(), Refusal> {
        let v = verdict.ok_or(Refusal("no draft-check verdict".into()))?;
        let obj = v.get("obj").ok_or(Refusal("verdict".into()))?;
        let sig = v.get("sig").and_then(Value::as_str).and_then(unb64).ok_or(Refusal("verdict sig".into()))?;
        if v.get("by").and_then(Value::as_str) != Some("draft-check") || obj.get("k").and_then(Value::as_str) != Some("verdict") {
            return no("not a draft-check verdict");
        }
        let Some(pk) = st.components.get("draft-check").and_then(|p| unb64(p)) else { return no("draft-check is not enrolled") };
        let enc = dcbor::encode(obj).map_err(|e| Refusal(e.to_string()))?;
        let mut msg = b"suslik-draft-check-verdict-v1".to_vec();
        msg.extend_from_slice(&h(&[&enc]));
        if !suslik_fedproto::crypto::p256_verify(&pk, &msg, &sig) {
            return no("verdict signature");
        }
        if leaf.get("check").and_then(Value::as_str) != Some(hex::encode(h(&[&enc])).as_str()) {
            return no("the decision names another verdict");
        }
        if obj.get("body_sha256").and_then(Value::as_str) != Some(body_hash) {
            return no("verdict is for another body");
        }
        match obj.get("class").and_then(Value::as_str) {
            Some("proceed") => Ok(()),
            // and only on one card signed alone: check_decision_shape has held the op to asks.decide1 for it
            Some("held") if leaf.get("second") == Some(&json!(true)) => Ok(()),
            Some("held") => no("a held verdict needs the owner's second confirmation"),
            _ => no("draft-check could not check this body"),
        }
    }

    fn statement(&mut self, req: &Value) -> Result<Value, Refusal> {
        let kind = req.get("kind").and_then(Value::as_str).unwrap_or("");
        let label = labels::statement(kind).ok_or(Refusal("statement kind".into()))?;
        let op = match kind {
            "rejoin" => "peer.rejoin",
            "endpoint.moved" => "peer.endpoint",
            "welcome" | "keypackage.request" => "peer.add",
            _ => return no("not supported"),
        };
        let body = req.get("body").cloned().ok_or(Refusal("body".into()))?;
        let bo: &Map<String, Value> = body.as_object().ok_or(Refusal("body".into()))?;
        let approval = req.get("approval").filter(|a| !a.is_null());
        let ab = match approval {
            Some(w) => {
                let (a, _) = self.approved(w, &[op])?;
                a.change(op).map_err(|e| Refusal(e.to_string()))?.body().as_object().cloned().unwrap_or_default()
            }
            // the rejoin statement that goes with the leaf an approved rejoin just certified (once, within 10 minutes)
            None if kind == "rejoin" => {
                let now = self.now_s();
                let g = bo.get("group").and_then(Value::as_str).unwrap_or_default().to_owned();
                let e = self.ledger.groups.get_mut(&g).ok_or(Refusal("no approved rejoin for this group".into()))?;
                match e.rejoin_at.take() {
                    Some(t) if now <= t + 600 => Map::new(),
                    _ => return no("no approved rejoin for this group"),
                }
            }
            None => return no("approval"),
        };
        // every field the owner approved must be in the statement as he approved it
        for (k, v) in &ab {
            if bo.get(k) != Some(v) {
                return no(format!("statement's {k} is not what the owner approved"));
            }
        }
        let ts = bo.get("ts").and_then(Value::as_i64).ok_or(Refusal("ts".into()))?;
        if (self.now_ms() - ts).abs() > 10 * 60_000 || !bo.get("nonce").is_some_and(Value::is_string) {
            return no("statement needs a fresh ts and a nonce");
        }
        let mut full = bo.clone();
        full.insert("root".into(), json!(b64(&self.root_pub())));
        let full = Value::Object(full);
        let bytes = dcbor::encode(&full).map_err(|e| Refusal(e.to_string()))?;
        let sig = self.root.sign(&labels::with_label(label, &bytes));
        Ok(json!({"statement": full, "sig": b64(&sig.to_bytes())}))
    }
}

impl Signer {
    /// The pre-signed revocation (CIRCLES.md §10.7): "this root is revoked, no successor", signed once and kept, so
    /// every device holds the same one. The notice body peers take at `/federation/v1/notice`, as is.
    pub fn revocation_notice(&self) -> std::io::Result<Value> {
        let path = self.cfg.key_dir.join("revocation.json");
        if let Ok(b) = std::fs::read(&path) {
            return serde_json::from_slice(&b).map_err(std::io::Error::other);
        }
        let signed = json!({"v": 1, "kind": "revoked", "root": b64(&self.root_pub()), "fp": self.fp(), "ts": self.now_ms()});
        let bytes = dcbor::encode(&signed).map_err(std::io::Error::other)?;
        let sig = self.root.sign(&labels::with_label(labels::REVOCATION, &bytes));
        let notice = json!({"kind": "revoked", "signed": signed, "sig": b64(&sig.to_bytes())});
        write_private(&path, &serde_json::to_vec(&notice).map_err(std::io::Error::other)?)?;
        Ok(notice)
    }

    /// An approver device asks for its copy: `peer.revocation {agree_pub}`, signed by that device, names the
    /// key-agreement key it is wrapped to, so no relay can swap in its own key and read or fire it.
    fn revocation(&mut self, req: &Value) -> Result<Value, Refusal> {
        let w = req.get("approval").ok_or(Refusal("approval".into()))?;
        let (a, _) = self.approved(w, &["peer.revocation"])?;
        let body = a.change("peer.revocation").map_err(|e| Refusal(e.to_string()))?.body().clone();
        let agree = body.get("agree_pub").and_then(Value::as_str).ok_or(Refusal("agree_pub".into()))?;
        let notice = self.revocation_notice().map_err(|e| Refusal(e.to_string()))?;
        let pt = serde_json::to_vec(&notice).map_err(|e| Refusal(e.to_string()))?;
        let wrapped = suslik_fedproto::seal::wrap_p256(agree, suslik_fedproto::seal::REVOCATION_WRAP_INFO, &pt)
            .map_err(|e| Refusal(e.to_string()))?;
        Ok(json!({"wrapped": wrapped, "fp": self.fp()}))
    }
}

/// Serve one connection: one JSON request per line, one JSON answer per line.
pub fn serve_conn(signer: &std::sync::Mutex<Signer>, stream: std::os::unix::net::UnixStream) {
    use std::io::{BufRead, BufReader, Read, Write};
    let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(30)));
    let Ok(mut w) = stream.try_clone() else { return };
    let mut r = BufReader::new(stream.take(MAX_REQUEST as u64 * 64));
    loop {
        let mut line = String::new();
        match r.by_ref().take(MAX_REQUEST as u64).read_line(&mut line) {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }
        if !line.ends_with('\n') {
            let _ = writeln!(w, "{}", json!({"ok": false, "error": "request too large"}));
            return;
        }
        let answer = match serde_json::from_str::<Value>(&line) {
            Ok(req) => match signer.lock().map(|mut s| s.handle(&req)) {
                Ok(Ok(v)) => json!({"ok": true, "result": v}),
                Ok(Err(Refusal(why))) => json!({"ok": false, "error": why}),
                Err(_) => json!({"ok": false, "error": "signer state poisoned"}),
            },
            Err(_) => json!({"ok": false, "error": "not JSON"}),
        };
        if writeln!(w, "{answer}").is_err() {
            return;
        }
    }
}
