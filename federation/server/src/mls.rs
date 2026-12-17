// SPDX-License-Identifier: AGPL-3.0-only
//! MLS through openmls, with Suslik's rules on top (docs/CIRCLES.md §10.3–§10.7).
//!
//! * One suite: X-Wing (0x004D). KeyPackages and Welcomes of any other suite are refused.
//! * Every group starts with one member, its hub, which alone adds, removes and changes group context
//!   extensions; a member's own commit carries only its own update path; PreSharedKey, ReInit, ExternalInit,
//!   external senders and external commits are refused.
//! * Every leaf passes the Authentication Service (suslik_fedproto::identity): a root-certified credential for
//!   this group, and a root this Suslik paired with, or one the hub introduced.
//! * Successor credentials keep root, id and endpoint.
//!
//! Everything here is synchronous and runs inside one `Db::atomic` transaction, so a message and the state change
//! it causes commit together.

use crate::store::Db;
use crate::{now_s, Error};
use openmls::prelude::tls_codec::{Deserialize as _, Serialize as _};
use openmls::prelude::*;
use openmls_basic_credential::SignatureKeyPair;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use suslik_fedproto::crypto::{b64, root_fingerprint};
use suslik_fedproto::dcbor;
use suslik_fedproto::frame::{self, Frame};
use suslik_fedproto::identity::{Identity, LEAF_MAX_SECS};

/// Our group context extension, `suslik_group` (private-use range): the hub's leaf and the successor list.
pub const EXT_SUSLIK_GROUP: u16 = 0xF5A1;
pub const MAX_PAST_EPOCHS: usize = 3;
pub const KEY_PACKAGE_LIFETIME_SECS: u64 = 7 * 24 * 3600;
/// Leaf certificates are asked for this long (≤ 30 days), and renewed when a third is left.
pub const LEAF_LIFETIME_SECS: u64 = LEAF_MAX_SECS - 3600;

pub fn suite() -> Ciphersuite {
    Ciphersuite::MLS_256_XWING_CHACHA20POLY1305_SHA256_Ed25519
}

/// What federation asks of fed-signer. In production a Unix socket (signer_client); in tests fed-signer itself.
pub trait RootSigner: Send + Sync {
    fn identity(&self) -> Result<(Vec<u8>, String, String), Error>;
    fn leaf_cert(&self, group: &[u8], sig_key: &[u8; 32], not_after: u64, approval: Option<&Value>) -> Result<Identity, Error>;
    fn cosign(&self, req: Value) -> Result<Vec<u8>, Error>;
    fn statement(&self, kind: &str, body: Value, approval: &Value) -> Result<(Value, Vec<u8>), Error>;
    /// An approver device's copy of the pre-signed revocation, wrapped to the key-agreement key it signed for.
    fn revocation(&self, approval: &Value) -> Result<Value, Error>;
}

fn capabilities() -> Capabilities {
    Capabilities::new(
        None,
        Some(&[suite()]),
        Some(&[ExtensionType::Unknown(EXT_SUSLIK_GROUP)]),
        None,
        Some(&[CredentialType::Basic]),
    )
}

/// `pair`: a group made by pairing is one-to-one for its whole life. Its members refuse any Add, so a hub can
/// never turn a directed link into a group a third Suslik reads (circle groups, 4b, are created as such).
pub fn suslik_group_ext(hub_fp: &str, successors: &[String], pair: bool) -> Extension {
    let v = json!({"v": 1, "hub": hub_fp, "successors": successors, "pair": pair});
    Extension::Unknown(EXT_SUSLIK_GROUP, UnknownExtension(dcbor::encode(&v).expect("subset")))
}

/// Whether a group's context marks it one-to-one.
pub fn is_pair(ctx_ext: &Extensions<GroupContext>) -> bool {
    ctx_ext.iter().any(|e| match e {
        Extension::Unknown(t, UnknownExtension(b)) if *t == EXT_SUSLIK_GROUP => {
            dcbor::decode(b).ok().and_then(|v| v.get("pair").and_then(Value::as_bool)).unwrap_or(false)
        }
        _ => false,
    })
}

/// The hub fingerprint a group's context names.
pub fn hub_of(ctx_ext: &Extensions<GroupContext>) -> Option<String> {
    ctx_ext.iter().find_map(|e| match e {
        Extension::Unknown(t, UnknownExtension(b)) if *t == EXT_SUSLIK_GROUP => {
            dcbor::decode(b).ok()?.get("hub")?.as_str().map(str::to_owned)
        }
        _ => None,
    })
}

fn create_config() -> Result<MlsGroupCreateConfig, Error> {
    Ok(MlsGroupCreateConfig::builder()
        .ciphersuite(suite())
        .capabilities(capabilities())
        .max_past_epochs(MAX_PAST_EPOCHS)
        .use_ratchet_tree_extension(true)
        .wire_format_policy(MIXED_CIPHERTEXT_WIRE_FORMAT_POLICY)
        .build())
}

fn join_config() -> MlsGroupJoinConfig {
    MlsGroupJoinConfig::builder()
        .max_past_epochs(MAX_PAST_EPOCHS)
        .use_ratchet_tree_extension(true)
        .wire_format_policy(MIXED_CIPHERTEXT_WIRE_FORMAT_POLICY)
        .build()
}

pub struct Leaf {
    pub sig: SignatureKeyPair,
    pub cwk: CredentialWithKey,
    pub identity: Identity,
}

/// A fresh leaf signature key for `gid`, certified by the root (fed-signer checks the approval).
pub fn new_leaf(db: &Db, signer: &dyn RootSigner, gid: &[u8], approval: Option<&Value>) -> Result<Leaf, Error> {
    let p = db.provider();
    let sig = SignatureKeyPair::new(SignatureScheme::ED25519).map_err(|e| Error::Mls(format!("{e:?}")))?;
    sig.store(p.storage()).map_err(|e| Error::Mls(e.to_string()))?;
    let pk: [u8; 32] = sig.public().try_into().map_err(|_| Error::Mls("signature key".into()))?;
    let identity = signer.leaf_cert(gid, &pk, now_s() + LEAF_LIFETIME_SECS, approval)?;
    let cwk = CredentialWithKey { credential: BasicCredential::new(identity.encode()).into(), signature_key: sig.public().into() };
    Ok(Leaf { sig, cwk, identity })
}

pub fn identity_of(cred: &Credential) -> Result<Identity, Error> {
    let bc = BasicCredential::try_from(cred.clone()).map_err(|_| Error::As("not a basic credential".into()))?;
    Identity::decode(bc.identity()).map_err(|e| Error::As(e.to_string()))
}

/// The AS check of one leaf: a valid certificate for this group, under a root we may accept.
pub fn check_leaf(db: &Db, gid: &[u8], cred: &Credential, sig_key: &[u8], allow_unknown_root: bool) -> Result<Identity, Error> {
    let id = identity_of(cred)?;
    id.check(gid, sig_key, now_s()).map_err(|e| Error::As(e.to_string()))?;
    let blocked: Option<i64> =
        db.conn.query_row("SELECT blocked FROM peers WHERE fp = ?1", params![id.fp()], |r| r.get(0)).optional()?;
    match blocked {
        Some(1) => Err(Error::As("root is blocked".into())),
        Some(_) => Ok(id),
        None if allow_unknown_root => Ok(id),
        None => {
            // a member of this group already (introduced by the hub)?
            let member: Option<i64> =
                db.conn.query_row("SELECT 1 FROM members WHERE gid = ?1 AND fp = ?2", params![gid, id.fp()], |r| r.get(0)).optional()?;
            if member.is_some() { Ok(id) } else { Err(Error::As("root is neither paired nor introduced".into())) }
        }
    }
}

pub fn load_group(db: &Db, gid: &[u8]) -> Result<MlsGroup, Error> {
    MlsGroup::load(db.provider().storage(), &GroupId::from_slice(gid))
        .map_err(|e| Error::Mls(e.to_string()))?
        .ok_or_else(|| Error::NotFound("group".into()))
}

pub fn own_signer(db: &Db, g: &MlsGroup) -> Result<SignatureKeyPair, Error> {
    let leaf = g.own_leaf_node().ok_or_else(|| Error::Mls("no own leaf".into()))?;
    SignatureKeyPair::read(db.provider().storage(), leaf.signature_key().as_slice(), SignatureScheme::ED25519)
        .ok_or_else(|| Error::Mls("own signature key missing (restored without secrets?)".into()))
}

fn ser(m: &MlsMessageOut) -> Result<Vec<u8>, Error> {
    m.tls_serialize_detached().map_err(|e| Error::Mls(e.to_string()))
}

/// Create a one-member group with this Suslik as hub (pairing is "create my group, add you").
pub fn create_group(db: &Db, signer: &dyn RootSigner, approval: &Value) -> Result<(Vec<u8>, Identity), Error> {
    let gid: [u8; 32] = rand::random();
    let leaf = new_leaf(db, signer, &gid, Some(approval))?;
    let p = db.provider();
    let cfg = create_config()?;
    let ext = Extensions::from_vec(vec![
        Extension::RequiredCapabilities(RequiredCapabilitiesExtension::new(
            &[ExtensionType::Unknown(EXT_SUSLIK_GROUP)],
            &[],
            &[CredentialType::Basic],
        )),
        suslik_group_ext(&leaf.identity.fp(), &[], true),
    ])
    .map_err(|e| Error::Mls(e.to_string()))?;
    let _g = MlsGroup::builder()
        .with_group_id(GroupId::from_slice(&gid))
        .ciphersuite(suite())
        .with_capabilities(capabilities())
        .with_group_context_extensions(ext)
        .with_wire_format_policy(cfg.wire_format_policy())
        .max_past_epochs(MAX_PAST_EPOCHS)
        .use_ratchet_tree_extension(true)
        .build(&p, &leaf.sig, leaf.cwk.clone())
        .map_err(|e| Error::Mls(e.to_string()))?;
    db.conn.execute(
        "INSERT INTO groups (gid, role, state, hub_fp, created_at, cert_not_after, last_update_at) VALUES (?1, 'hub', 'active', ?2, ?3, ?4, ?3)",
        params![&gid[..], leaf.identity.fp(), now_s() as i64, leaf.identity.not_after as i64],
    )?;
    db.conn.execute(
        "INSERT INTO members (gid, leaf, fp, root, endpoint, how) VALUES (?1, 0, ?2, ?3, ?4, 'self')",
        params![&gid[..], leaf.identity.fp(), &leaf.identity.root[..], leaf.identity.endpoint],
    )?;
    Ok((gid.to_vec(), leaf.identity))
}

/// A KeyPackage for joining `gid` (made on demand, for one authenticated request; 7-day lifetime, used once).
pub fn key_package(db: &Db, signer: &dyn RootSigner, gid: &[u8], approval: Option<&Value>) -> Result<Vec<u8>, Error> {
    let leaf = new_leaf(db, signer, gid, approval)?;
    let p = db.provider();
    let bundle = KeyPackage::builder()
        .key_package_lifetime(Lifetime::new(KEY_PACKAGE_LIFETIME_SECS))
        .leaf_node_capabilities(capabilities())
        .build(suite(), &p, &leaf.sig, leaf.cwk)
        .map_err(|e| Error::Mls(e.to_string()))?;
    ser(&MlsMessageOut::from(bundle.key_package().clone()))
}

pub fn parse_key_package(db: &Db, bytes: &[u8], gid: &[u8]) -> Result<(KeyPackage, Identity), Error> {
    let m = MlsMessageIn::tls_deserialize_exact(bytes).map_err(|_| Error::Bad("key package".into()))?;
    let MlsMessageBodyIn::KeyPackage(kpi) = m.extract() else { return Err(Error::Bad("not a key package".into())) };
    let kp = kpi.validate(db.provider().crypto(), ProtocolVersion::Mls10).map_err(|e| Error::Bad(format!("key package: {e}")))?;
    if kp.ciphersuite() != suite() {
        return Err(Error::Bad("key package of another suite".into()));
    }
    let leaf = kp.leaf_node();
    let id = check_leaf(db, gid, leaf.credential(), leaf.signature_key().as_slice(), true)?;
    Ok((kp, id))
}

/// The hub adds a member: commit and merge, keep the commit for followers, return the Welcome.
pub fn hub_add(db: &Db, gid: &[u8], kp: KeyPackage, id: &Identity, how: &str) -> Result<(Vec<u8>, Vec<u8>, u32), Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    ensure_hub(db, gid)?;
    if is_pair(g.extensions()) && g.members().count() >= 2 {
        return Err(Error::Refused("a one-to-one group takes no third member".into()));
    }
    let sig = own_signer(db, &g)?;
    let epoch = g.epoch().as_u64();
    let (commit, welcome, _gi) = g.add_members(&p, &sig, &[kp]).map_err(|e| Error::Mls(e.to_string()))?;
    g.merge_pending_commit(&p).map_err(|e| Error::Mls(e.to_string()))?;
    let leaf = g.members().find(|m| identity_of(&m.credential).map(|i| i.fp() == id.fp()).unwrap_or(false)).map(|m| m.index.u32());
    let leaf = leaf.ok_or_else(|| Error::Mls("added member not found".into()))?;
    let commit = ser(&commit)?;
    db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch as i64, commit])?;
    db.conn.execute(
        "INSERT OR REPLACE INTO members (gid, leaf, fp, root, endpoint, how) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![gid, leaf, id.fp(), &id.root[..], id.endpoint, how],
    )?;
    bump_tip(db, gid)?;
    Ok((commit, ser(&welcome)?, leaf))
}

fn ensure_hub(db: &Db, gid: &[u8]) -> Result<(), Error> {
    let role: String = db.conn.query_row("SELECT role FROM groups WHERE gid = ?1", params![gid], |r| r.get(0))?;
    if role == "hub" { Ok(()) } else { Err(Error::Refused("only the hub changes membership".into())) }
}

pub fn bump_tip(db: &Db, gid: &[u8]) -> Result<(), Error> {
    db.conn.execute("UPDATE groups SET tip = tip + 1 WHERE gid = ?1", params![gid])?;
    Ok(())
}

/// Join by Welcome: every leaf passes the AS, the Welcome's sender is the hub, and the hub is the root this
/// Suslik's owner expects (from the invite he accepted, or a card he accepted).
pub fn join(db: &Db, welcome: &[u8], gid: &[u8], expected_hub_fp: &str, person: Option<&str>) -> Result<Identity, Error> {
    let p = db.provider();
    let m = MlsMessageIn::tls_deserialize_exact(welcome).map_err(|_| Error::Bad("welcome".into()))?;
    let MlsMessageBodyIn::Welcome(w) = m.extract() else { return Err(Error::Bad("not a welcome".into())) };
    if w.ciphersuite() != suite() {
        return Err(Error::Bad("welcome of another suite".into()));
    }
    let staged = StagedWelcome::new_from_welcome(&p, &join_config(), w, None).map_err(|e| Error::Mls(e.to_string()))?;
    if staged.group_context().group_id().as_slice() != gid {
        return Err(Error::Refused("welcome is for another group".into()));
    }
    // the GroupInfo signer must be the hub this owner paired with
    let sender = staged.welcome_sender().map_err(|e| Error::Mls(e.to_string()))?;
    let hub = check_leaf(db, gid, sender.credential(), sender.signature_key().as_slice(), true)?;
    if hub.fp() != expected_hub_fp || hub_of(staged.group_context().extensions()).as_deref() != Some(expected_hub_fp) {
        return Err(Error::Refused("welcome is not from the expected hub".into()));
    }
    let mut leaves = vec![];
    for mem in staged.members() {
        let id = check_leaf(db, gid, &mem.credential, mem.signature_key.as_slice(), true)?;
        leaves.push((mem.index.u32(), id));
    }
    let own = staged.own_leaf_index().u32();
    let g = staged.into_group(&p).map_err(|e| Error::Mls(e.to_string()))?;
    let own_id = identity_of(g.credential().map_err(|e| Error::Mls(e.to_string()))?)?;
    db.conn.execute(
        "INSERT OR REPLACE INTO groups (gid, role, state, hub_fp, person, created_at, cert_not_after, last_update_at) VALUES (?1, 'member', 'active', ?2, ?3, ?4, ?5, ?4)",
        params![gid, expected_hub_fp, person, now_s() as i64, own_id.not_after as i64],
    )?;
    for (leaf, id) in leaves {
        let how = if leaf == own { "self" } else if id.fp() == expected_hub_fp { "paired" } else { "introduced" };
        db.conn.execute(
            "INSERT OR REPLACE INTO members (gid, leaf, fp, root, endpoint, how) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![gid, leaf, id.fp(), &id.root[..], id.endpoint, how],
        )?;
    }
    bump_tip(db, gid)?;
    Ok(hub)
}

/// Seal one padded frame for the group. Nothing is ever sent under a past epoch: openmls encrypts under the
/// current one, and a group that is quarantined or waiting for an Update refuses here.
pub fn encrypt(db: &Db, gid: &[u8], f: &Frame) -> Result<Vec<u8>, Error> {
    let (state, needs_update): (String, i64) =
        db.conn.query_row("SELECT state, needs_update FROM groups WHERE gid = ?1", params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?;
    if state != "active" {
        return Err(Error::Refused(format!("group is {state}: it does not send")));
    }
    if needs_update != 0 {
        return Err(Error::Refused("group sends only after a fresh Update".into()));
    }
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let sig = own_signer(db, &g)?;
    let padded = frame::pad(f).map_err(|e| Error::Bad(e.to_string()))?;
    let m = g.create_message(&p, &sig, &padded).map_err(|e| Error::Mls(e.to_string()))?;
    db.conn.execute("UPDATE groups SET sent_since_update = sent_since_update + 1 WHERE gid = ?1", params![gid])?;
    bump_tip(db, gid)?;
    ser(&m)
}

pub enum Processed {
    /// boxed: both are far larger than the other variants
    App { sender: Box<Identity>, frame: Box<Frame> },
    /// a frame of a type this release does not know: dropped and counted
    Unknown,
    /// `committer`: the fingerprint of the member that made it
    Commit { epoch: u64, committer: String, removed_self: bool },
    Proposal,
}

/// The group id and epoch a message names, from its clear header (to find the group before processing).
pub fn header(bytes: &[u8]) -> Result<(Vec<u8>, u64, ProtocolMessage), Error> {
    let m = MlsMessageIn::tls_deserialize_exact(bytes).map_err(|_| Error::Bad("not an MLS message".into()))?;
    let pm = m.try_into_protocol_message().map_err(|_| Error::Bad("not a protocol message".into()))?;
    Ok((pm.group_id().as_slice().to_vec(), pm.epoch().as_u64(), pm))
}

/// Process one inbound protocol message under Suslik's rules; merges commits that pass.
pub fn process(db: &Db, gid: &[u8], pm: ProtocolMessage) -> Result<Processed, Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    if !g.is_active() {
        return Err(Error::Refused("group is no longer active".into()));
    }
    let hub_fp = hub_of(g.extensions()).ok_or_else(|| Error::Mls("group has no suslik_group".into()))?;
    let pm_msg = g.process_message(&p, pm).map_err(|e| Error::Mls(e.to_string()))?;
    let sender_leaf = match pm_msg.sender() {
        Sender::Member(i) => *i,
        _ => return Err(Error::Refused("external senders are refused".into())),
    };
    let sender = identity_of(pm_msg.credential())?;
    let sender_is_hub = sender.fp() == hub_fp;
    match pm_msg.into_content() {
        ProcessedMessageContent::ApplicationMessage(a) => {
            // MLS still decrypts a past epoch's message from a member removed since: this layer does not take it
            if !g.members().any(|m| identity_of(&m.credential).is_ok_and(|i| i.fp() == sender.fp())) {
                return Err(Error::Refused("the sender is no longer a member".into()));
            }
            let bytes = a.into_bytes();
            bump_tip(db, gid)?;
            match frame::unpad(&bytes) {
                Ok(f) => Ok(Processed::App { sender: Box::new(sender), frame: Box::new(f) }),
                Err(frame::FrameError::UnknownType) => {
                    db.count("frames.unknown")?;
                    Ok(Processed::Unknown)
                }
                Err(e) => Err(Error::Bad(format!("frame: {e}"))),
            }
        }
        ProcessedMessageContent::ProposalMessage(q) => {
            // the only proposal a member may make is its own Remove (leaving), sent to the hub
            match q.proposal() {
                Proposal::Remove(r) if r.removed() == sender_leaf => {
                    g.store_pending_proposal(p.storage(), *q).map_err(|e| Error::Mls(e.to_string()))?;
                    bump_tip(db, gid)?;
                    Ok(Processed::Proposal)
                }
                _ => Err(Error::Refused("only a member's own Remove may be proposed".into())),
            }
        }
        ProcessedMessageContent::StagedCommitMessage(sc) => {
            check_commit(db, gid, &g, &sc, sender_leaf, sender_is_hub, &hub_fp)?;
            let removed_self = sc.self_removed();
            g.merge_staged_commit(&p, *sc).map_err(|e| Error::Mls(e.to_string()))?;
            refresh_members(db, gid, &g)?;
            bump_tip(db, gid)?;
            if removed_self {
                db.conn.execute("UPDATE groups SET state = 'removed' WHERE gid = ?1", params![gid])?;
            }
            Ok(Processed::Commit { epoch: g.epoch().as_u64(), committer: sender.fp(), removed_self })
        }
        _ => Err(Error::Refused("external join proposals are refused".into())),
    }
}

/// §10.6: only the hub adds, removes or changes the group context; a member's commit carries only its own
/// update path; no PreSharedKey, ReInit or ExternalInit; every new or updated leaf passes the AS, and a successor
/// keeps root, id and endpoint.
fn check_commit(
    db: &Db,
    gid: &[u8],
    g: &MlsGroup,
    sc: &StagedCommit,
    committer: LeafNodeIndex,
    committer_is_hub: bool,
    hub_fp: &str,
) -> Result<(), Error> {
    for q in sc.queued_proposals() {
        match q.proposal() {
            Proposal::Add(_) | Proposal::GroupContextExtensions(_) if !committer_is_hub => {
                return Err(Error::Refused("only the hub adds or changes the group".into()))
            }
            Proposal::Remove(r) if !committer_is_hub && r.removed() != committer => {
                return Err(Error::Refused("only the hub removes others".into()))
            }
            Proposal::Update(_) if !committer_is_hub => {
                return Err(Error::Refused("a member's commit carries only its own path".into()))
            }
            Proposal::PreSharedKey(_) | Proposal::ReInit(_) | Proposal::ExternalInit(_) => {
                return Err(Error::Refused("PreSharedKey, ReInit and ExternalInit are refused".into()))
            }
            Proposal::Add(_) | Proposal::Remove(_) | Proposal::Update(_) | Proposal::GroupContextExtensions(_) => {}
            _ => return Err(Error::Refused("proposal type refused".into())),
        }
    }
    // a new hub only through the hub's own commit; the extension must still name a hub
    if hub_of(sc.group_context().extensions()).is_none() {
        return Err(Error::Refused("the group context lost suslik_group".into()));
    }
    if hub_of(sc.group_context().extensions()).as_deref() != Some(hub_fp) && !committer_is_hub {
        return Err(Error::Refused("only the hub hands over its role".into()));
    }
    // a one-to-one group stays one-to-one: once both are in, nobody is added, and the mark never comes off
    if is_pair(g.extensions()) {
        // a swap (a restored member's fresh leaf for its old one) keeps the count
        if sc.add_proposals().count() > sc.remove_proposals().count() && g.members().count() >= 2 {
            return Err(Error::Refused("a one-to-one group takes no third member".into()));
        }
        if !is_pair(sc.group_context().extensions()) {
            return Err(Error::Refused("a one-to-one group cannot become a circle group".into()));
        }
    }
    for add in sc.add_proposals() {
        let leaf = add.add_proposal().key_package().leaf_node();
        if add.add_proposal().key_package().ciphersuite() != suite() {
            return Err(Error::Refused("an Add of another suite".into()));
        }
        check_leaf(db, gid, leaf.credential(), leaf.signature_key().as_slice(), true)?;
    }
    let old_of = |idx: LeafNodeIndex| -> Result<Identity, Error> {
        let m = g.member_at(idx).ok_or_else(|| Error::Refused("no such member".into()))?;
        identity_of(&m.credential)
    };
    if let Some(leaf) = sc.update_path_leaf_node() {
        let new = check_leaf(db, gid, leaf.credential(), leaf.signature_key().as_slice(), true)?;
        new.check_successor(&old_of(committer)?).map_err(|e| Error::Refused(e.to_string()))?;
    }
    for u in sc.update_proposals() {
        let leaf = u.update_proposal().leaf_node();
        let Sender::Member(who) = u.sender() else { return Err(Error::Refused("external update".into())) };
        let new = check_leaf(db, gid, leaf.credential(), leaf.signature_key().as_slice(), true)?;
        new.check_successor(&old_of(*who)?).map_err(|e| Error::Refused(e.to_string()))?;
    }
    Ok(())
}

pub fn refresh_members(db: &Db, gid: &[u8], g: &MlsGroup) -> Result<(), Error> {
    let own = g.own_leaf_index();
    let prior: Vec<(String, String)> = {
        let mut s = db.conn.prepare("SELECT fp, how FROM members WHERE gid = ?1")?;
        let rows = s.query_map(params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?;
        rows.collect::<Result<_, _>>()?
    };
    db.conn.execute("DELETE FROM members WHERE gid = ?1", params![gid])?;
    for m in g.members() {
        let id = identity_of(&m.credential)?;
        let how = if m.index == own {
            "self".to_owned()
        } else {
            prior.iter().find(|(fp, _)| *fp == id.fp()).map(|(_, h)| h.clone()).unwrap_or_else(|| "introduced".into())
        };
        db.conn.execute(
            "INSERT INTO members (gid, leaf, fp, root, endpoint, how) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![gid, m.index.u32(), id.fp(), &id.root[..], id.endpoint, how],
        )?;
    }
    Ok(())
}

pub fn epoch_auth(db: &Db, gid: &[u8]) -> Result<(u64, Vec<u8>), Error> {
    let g = load_group(db, gid)?;
    Ok((g.epoch().as_u64(), g.epoch_authenticator().as_slice().to_vec()))
}

/// A commit with a fresh update path (and, when due, a renewed leaf certificate), left pending: the hub merges at
/// once; a member merges only after the hub accepted it.
pub fn self_update(db: &Db, signer: &dyn RootSigner, gid: &[u8], renew: bool, plaintext: bool) -> Result<Vec<u8>, Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let old = own_signer(db, &g)?;
    if plaintext {
        let cfg = MlsGroupJoinConfig::builder()
            .max_past_epochs(MAX_PAST_EPOCHS)
            .use_ratchet_tree_extension(true)
            .wire_format_policy(MIXED_PLAINTEXT_WIRE_FORMAT_POLICY)
            .build();
        g.set_configuration(p.storage(), &cfg).map_err(|e| Error::Mls(e.to_string()))?;
    }
    let bundle = if renew {
        let leaf = new_leaf(db, signer, gid, None)?;
        let r = g
            .self_update_with_new_signer(
                &p,
                &old,
                NewSignerBundle { signer: &leaf.sig, credential_with_key: leaf.cwk.clone() },
                LeafNodeParameters::default(),
            )
            .map_err(|e| Error::Mls(e.to_string()))?;
        db.conn.execute("UPDATE groups SET cert_not_after = ?2 WHERE gid = ?1", params![gid, leaf.identity.not_after as i64])?;
        r
    } else {
        g.self_update(&p, &old, LeafNodeParameters::default()).map_err(|e| Error::Mls(e.to_string()))?
    };
    if plaintext {
        g.set_configuration(p.storage(), &join_config()).map_err(|e| Error::Mls(e.to_string()))?;
    }
    bump_tip(db, gid)?;
    ser(bundle.commit())
}

pub fn merge_pending(db: &Db, gid: &[u8]) -> Result<u64, Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let epoch = g.epoch().as_u64();
    g.merge_pending_commit(&p).map_err(|e| Error::Mls(e.to_string()))?;
    refresh_members(db, gid, &g)?;
    db.conn.execute(
        "UPDATE groups SET needs_update = 0, sent_since_update = 0, last_update_at = ?2 WHERE gid = ?1",
        params![gid, now_s() as i64],
    )?;
    bump_tip(db, gid)?;
    Ok(epoch)
}

pub fn clear_pending(db: &Db, gid: &[u8]) -> Result<(), Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    g.clear_pending_commit(p.storage()).map_err(|e| Error::Mls(e.to_string()))?;
    Ok(())
}

/// The hub removes leaves (and commits any pending self-removes) and keeps the commit for followers.
pub fn hub_remove(db: &Db, gid: &[u8], leaves: &[u32]) -> Result<Vec<u8>, Error> {
    ensure_hub(db, gid)?;
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let sig = own_signer(db, &g)?;
    let epoch = g.epoch().as_u64();
    let idx: Vec<LeafNodeIndex> = leaves.iter().map(|l| LeafNodeIndex::new(*l)).collect();
    let (commit, _w, _gi) = g.remove_members(&p, &sig, &idx).map_err(|e| Error::Mls(e.to_string()))?;
    g.merge_pending_commit(&p).map_err(|e| Error::Mls(e.to_string()))?;
    refresh_members(db, gid, &g)?;
    let commit = ser(&commit)?;
    db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch as i64, commit])?;
    bump_tip(db, gid)?;
    Ok(commit)
}

/// The hub commits the members' pending self-removes.
pub fn hub_commit_pending(db: &Db, gid: &[u8]) -> Result<Option<Vec<u8>>, Error> {
    ensure_hub(db, gid)?;
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    if !g.has_pending_proposals() {
        return Ok(None);
    }
    let sig = own_signer(db, &g)?;
    let epoch = g.epoch().as_u64();
    let (commit, _w, _gi) = g.commit_to_pending_proposals(&p, &sig).map_err(|e| Error::Mls(e.to_string()))?;
    g.merge_pending_commit(&p).map_err(|e| Error::Mls(e.to_string()))?;
    refresh_members(db, gid, &g)?;
    let commit = ser(&commit)?;
    db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch as i64, commit])?;
    bump_tip(db, gid)?;
    Ok(Some(commit))
}

/// A member leaves: its own Remove proposal, for the hub to commit.
pub fn leave(db: &Db, gid: &[u8]) -> Result<Vec<u8>, Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let sig = own_signer(db, &g)?;
    let m = g.leave_group(&p, &sig).map_err(|e| Error::Mls(e.to_string()))?;
    ser(&m)
}

/// A message signed by this Suslik's current leaf key, for automatic traffic (epoch answers, mismatch notices):
/// never the root, under `suslik-out-of-band-v1`, which cannot collide with MLS's SignWithLabel.
pub fn leaf_sign(db: &Db, gid: &[u8], body: &Value) -> Result<(Value, Vec<u8>), Error> {
    use openmls_traits::signatures::Signer as _;
    let g = load_group(db, gid)?;
    let sig = own_signer(db, &g)?;
    let leaf_pk = b64(sig.public());
    let mut b = body.as_object().cloned().unwrap_or_default();
    b.insert("leaf_key".into(), json!(leaf_pk));
    let v = Value::Object(b);
    let msg = suslik_fedproto::labels::with_label(suslik_fedproto::labels::OUT_OF_BAND, &dcbor::encode(&v).map_err(|e| Error::Bad(e.to_string()))?);
    let s = sig.sign(&msg).map_err(|e| Error::Mls(format!("{e:?}")))?;
    Ok((v, s))
}

/// Check an out-of-band message against the leaf key of a current member of `gid`; returns the member's fp.
pub fn leaf_verify(db: &Db, gid: &[u8], v: &Value, sig: &[u8]) -> Result<String, Error> {
    let g = load_group(db, gid)?;
    let key = v.get("leaf_key").and_then(Value::as_str).and_then(suslik_fedproto::crypto::unb64).ok_or_else(|| Error::Bad("leaf_key".into()))?;
    let m = g.members().find(|m| m.signature_key == key).ok_or_else(|| Error::Refused("not a member's leaf key".into()))?;
    let msg = suslik_fedproto::labels::with_label(suslik_fedproto::labels::OUT_OF_BAND, &dcbor::encode(v).map_err(|e| Error::Bad(e.to_string()))?);
    if !suslik_fedproto::crypto::ed25519_verify(&key, &msg, sig) {
        return Err(Error::Refused("leaf signature".into()));
    }
    Ok(identity_of(&m.credential)?.fp())
}

pub fn fp_of_root(root: &[u8; 32]) -> String {
    root_fingerprint(root)
}

pub fn members(db: &Db, gid: &[u8]) -> Result<Vec<(u32, String, String, String)>, Error> {
    let mut s = db.conn.prepare("SELECT leaf, fp, endpoint, how FROM members WHERE gid = ?1 ORDER BY leaf")?;
    let rows = s.query_map(params![gid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?;
    Ok(rows.collect::<Result<_, _>>()?)
}

/// Past epochs' secrets are kept for decryption only, for at most 1 hour and 3 epochs (§10.6).
pub fn prune_past_epochs(db: &Db, gid: &[u8]) -> Result<(), Error> {
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    g.delete_past_epoch_secrets(&p, PastEpochDeletion::older_than_duration(std::time::Duration::from_secs(3600)).max_past_epochs(MAX_PAST_EPOCHS))
        .map_err(|e| Error::Mls(e.to_string()))
}

/// After a member's restore: the hub swaps its old leaf for a fresh KeyPackage in one commit (§10.10).
pub fn hub_swap(db: &Db, gid: &[u8], old_leaf: u32, kp: KeyPackage, id: &Identity) -> Result<(Vec<u8>, Vec<u8>, u32), Error> {
    ensure_hub(db, gid)?;
    let p = db.provider();
    let mut g = load_group(db, gid)?;
    let old = g.member_at(LeafNodeIndex::new(old_leaf)).ok_or_else(|| Error::NotFound("old leaf".into()))?;
    let old_id = identity_of(&old.credential)?;
    if old_id.root != id.root || old_id.endpoint != id.endpoint {
        return Err(Error::Refused("a rejoin keeps its root and endpoint".into()));
    }
    let sig = own_signer(db, &g)?;
    let epoch = g.epoch().as_u64();
    let WelcomeCommitMessages { commit, welcome, .. } =
        g.swap_members(&p, &sig, &[LeafNodeIndex::new(old_leaf)], &[kp]).map_err(|e| Error::Mls(e.to_string()))?;
    g.merge_pending_commit(&p).map_err(|e| Error::Mls(e.to_string()))?;
    refresh_members(db, gid, &g)?;
    let leaf = g.members().find(|m| identity_of(&m.credential).map(|i| i.fp() == id.fp()).unwrap_or(false)).map(|m| m.index.u32());
    let commit = ser(&commit)?;
    db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch as i64, commit])?;
    db.conn.execute("UPDATE members SET how = 'paired' WHERE gid = ?1 AND fp = ?2", params![gid, id.fp()])?;
    bump_tip(db, gid)?;
    Ok((commit, ser(&welcome)?, leaf.unwrap_or(old_leaf)))
}

/// Forget a group's MLS state (a closed group, or before rejoining by a fresh Welcome).
pub fn delete_group(db: &Db, gid: &[u8]) -> Result<(), Error> {
    if let Ok(mut g) = load_group(db, gid) {
        g.delete(db.provider().storage()).map_err(|e| Error::Mls(e.to_string()))?;
    }
    Ok(())
}
