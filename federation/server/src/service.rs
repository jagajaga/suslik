// SPDX-License-Identifier: AGPL-3.0-only
//! The federation service (docs/CIRCLES.md §10.1, §10.4–§10.10, §14.3): pairing, the hub as Delivery Service,
//! sending at delivery slots, receiving (held, closed on its own clock), Updates, restores.
//!
//! Locking: the Db mutex is never held across an await. Each step computes under the lock, in one transaction
//! across both MLS files, and then talks to the network.

use crate::mls::{self, RootSigner};
use crate::store::Db;
use crate::transport::{Reply, Request, Transport};
use crate::{now_ms, now_s, Error};
use rand::Rng;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use suslik_fedproto::approval::Approval;
use suslik_fedproto::chains;
use suslik_fedproto::crypto::{b64, ed25519_verify, root_fingerprint, unb64};
use suslik_fedproto::dcbor;
use suslik_fedproto::frame::{new_id, Frame, Kind};
use suslik_fedproto::identity::valid_endpoint;
use suslik_fedproto::labels;

#[derive(Clone, Debug)]
pub struct Config {
    pub endpoint: String,
    pub circles_dir: PathBuf,
    /// this reader's marks (never backed up); None: DATA_DIR/circles/marks/federation
    pub marks_dir: Option<PathBuf>,
    pub tip_path: PathBuf,
    pub ask_ttl_s: u64,
    /// holding reply: base and jitter (§7.1 step 2: 2 s plus up to 1 s)
    pub held_ms: (u64, u64),
    /// delivery slots (§7.3): every `slot_s`, random offset inside, never sooner than `slot_min_s` after the ask
    pub slot_s: u64,
    pub slot_min_s: u64,
    pub update_every_s: u64,
    pub update_after_msgs: i64,
    pub retry_for_s: u64,
    pub invite_ttl_s: u64,
}

impl Config {
    pub fn new(endpoint: &str, circles_dir: PathBuf, tip_path: PathBuf) -> Self {
        Self {
            endpoint: endpoint.into(),
            circles_dir,
            marks_dir: None,
            tip_path,
            ask_ttl_s: 7 * 86400,
            held_ms: (2000, 1000),
            slot_s: 1800,
            slot_min_s: 600,
            update_every_s: 7 * 86400,
            update_after_msgs: 1000,
            retry_for_s: 7 * 86400,
            invite_ttl_s: 86400,
        }
    }
}

pub struct Fed {
    pub cfg: Config,
    pub db: Mutex<Db>,
    pub signer: Arc<dyn RootSigner>,
    pub net: Arc<dyn Transport>,
    pub fp: String,
    pub root: [u8; 32],
    pub inbox: tokio::sync::Notify,
    /// /epoch nonces seen in the last 10 minutes
    oob_nonces: Mutex<std::collections::HashMap<String, u64>>,
    /// One flush at a time (the timer's and the one after a send or a join): two at once would both read a due row
    /// and send it twice, and the receiver's MLS refuses the second copy as a reused generation.
    flushing: tokio::sync::Mutex<()>,
}

fn sha_hex(b: &[u8]) -> String {
    hex::encode(Sha256::digest(b))
}

fn jitter(ms: u64) -> u64 {
    if ms == 0 { 0 } else { rand::thread_rng().gen_range(0..ms) }
}

pub fn b64v(v: &Value) -> Option<Vec<u8>> {
    v.as_str().and_then(unb64)
}

impl Fed {
    pub fn new(cfg: Config, db: Db, signer: Arc<dyn RootSigner>, net: Arc<dyn Transport>) -> Result<Arc<Self>, Error> {
        let (root, fp, endpoint) = signer.identity()?;
        if endpoint != cfg.endpoint {
            return Err(Error::Refused("fed-signer certifies another endpoint".into()));
        }
        let root: [u8; 32] = root.try_into().map_err(|_| Error::Signer("root".into()))?;
        if root_fingerprint(&root) != fp {
            return Err(Error::Signer("fingerprint".into()));
        }
        Ok(Arc::new(Self {
            cfg,
            db: Mutex::new(db),
            signer,
            net,
            fp,
            root,
            inbox: tokio::sync::Notify::new(),
            oob_nonces: Mutex::new(Default::default()),
            flushing: tokio::sync::Mutex::new(()),
        }))
    }

    fn with_db<T>(&self, f: impl FnOnce(&Db) -> Result<T, Error>) -> Result<T, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let out = db.atomic(f)?;
        self.write_tip(&db)?;
        Ok(out)
    }

    // ------------------------------------------------------------------ owner approvals

    /// An approval federation acts on: verified against the chains this reader replays itself, fresh, unused.
    pub fn approved(&self, db: &Db, wire: &Value, op: &str) -> Result<Value, Error> {
        let a = Approval::parse(wire).map_err(|e| Error::Refused(e.to_string()))?;
        let st = self.chains()?;
        st.verify_approval(&a).map_err(|e| Error::Refused(e.to_string()))?;
        let age = now_ms() - a.ts_ms();
        if !(-300_000..=86_400_000).contains(&age) {
            return Err(Error::Refused("approval expired".into()));
        }
        if st.root_pin.as_deref() != Some(self.fp.as_str()) {
            return Err(Error::Refused("this root is not pinned by the owner".into()));
        }
        let key = format!("{}:{}", a.key(), a.nonce());
        db.conn.execute("DELETE FROM approvals_used WHERE at < ?1", params![now_s() as i64 - 2 * 86400])?;
        if db.conn.execute("INSERT OR IGNORE INTO approvals_used (k, at) VALUES (?1, ?2)", params![key, now_s() as i64])? == 0 {
            return Err(Error::Refused("approval already used".into()));
        }
        Ok(a.change(op).map_err(|e| Error::Refused(e.to_string()))?.body().clone())
    }

    /// The chains, replayed by this reader. After a restore (or at a first start) its marks are missing, and it acts on
    /// nothing until the owner's app has accepted the current heads.
    fn chains(&self) -> Result<chains::State, Error> {
        let st = chains::load_marked(&self.cfg.circles_dir, self.cfg.marks_dir.as_deref(), "federation").map_err(|e| Error::Refused(e.to_string()))?;
        if st.marks_missing() {
            return Err(Error::Refused("restored or first start: the owner's app must accept the current heads first".into()));
        }
        Ok(st)
    }

    // ------------------------------------------------------------------ tip and restores

    fn write_tip(&self, db: &Db) -> Result<(), Error> {
        let mut s = db.conn.prepare("SELECT gid, tip FROM groups")?;
        let rows: Vec<(Vec<u8>, i64)> = s.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
        let m: serde_json::Map<String, Value> = rows.into_iter().map(|(g, t)| (b64(&g), json!(t))).collect();
        let tmp = self.cfg.tip_path.with_extension("tmp");
        if let Some(d) = self.cfg.tip_path.parent() {
            std::fs::create_dir_all(d).map_err(|e| Error::Store(e.to_string()))?;
        }
        std::fs::write(&tmp, Value::Object(m).to_string()).map_err(|e| Error::Store(e.to_string()))?;
        std::fs::rename(&tmp, &self.cfg.tip_path).map_err(|e| Error::Store(e.to_string()))
    }

    /// At every start (§10.10): a database behind the tip, a group with no tip or no secrets, means a restore, and
    /// every group is quarantined. Otherwise every active group sends again only after a fresh Update.
    pub fn start_check(&self) -> Result<usize, Error> {
        // read the chains once at start, so a missing mark is noticed now: only a later heads.accept counts
        let _ = chains::load_marked(&self.cfg.circles_dir, self.cfg.marks_dir.as_deref(), "federation");
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let tip: serde_json::Map<String, Value> = std::fs::read(&self.cfg.tip_path)
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default();
        let groups: Vec<(Vec<u8>, i64, String)> = {
            let mut s = db.conn.prepare("SELECT gid, tip, state FROM groups WHERE state IN ('active', 'receive_only')")?;
            let r = s.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<_, _>>()?;
            r
        };
        let mut restored = false;
        for (gid, t, _) in &groups {
            // the group's secrets and this side's own leaf key must both be there
            let has_secrets = mls::load_group(&db, gid).and_then(|g| mls::own_signer(&db, &g)).is_ok();
            let file_tip = tip.get(&b64(gid)).and_then(Value::as_i64);
            if !has_secrets || file_tip.is_none_or(|ft| *t < ft) {
                restored = true;
            }
        }
        let n = groups.len();
        db.atomic(|db| -> Result<(), Error> {
            if restored {
                db.conn.execute("UPDATE groups SET state = 'quarantined' WHERE state IN ('active', 'receive_only')", [])?;
                db.log("restore.detected", None, &format!("{n} groups quarantined"))?;
                db.conn.execute(
                    "INSERT OR REPLACE INTO cards (id, kind, created_at, payload) VALUES ('restore', 'restored', ?1, ?2)",
                    params![now_s() as i64, json!({"groups": n}).to_string()],
                )?;
            } else {
                db.conn.execute("UPDATE groups SET needs_update = 1 WHERE state = 'active'", [])?;
            }
            Ok(())
        })?;
        self.write_tip(&db)?;
        Ok(if restored { n } else { 0 })
    }

    // ------------------------------------------------------------------ pairing (§10.4)

    /// A's owner approved an invite: a one-member group, and the payload his app shows as a QR and a link.
    pub fn invite(&self, approval: &Value) -> Result<Value, Error> {
        let token: [u8; 16] = rand::random();
        let (gid, _) = self.with_db(|db| {
            let body = self.approved(db, approval, "peer.invite")?;
            let (gid, id) = mls::create_group(db, self.signer.as_ref(), approval)?;
            db.conn.execute(
                "INSERT INTO invites (token_hash, gid, expires) VALUES (?1, ?2, ?3)",
                params![sha_hex(&token), gid, (now_s() + self.cfg.invite_ttl_s) as i64],
            )?;
            if let Some(p) = body.get("person").and_then(Value::as_str) {
                db.conn.execute("UPDATE groups SET person = ?2 WHERE gid = ?1", params![gid, p])?;
            }
            db.log("invite", Some(&gid), "")?;
            Ok((gid, id))
        })?;
        let payload = json!({"v": 1, "endpoint": self.cfg.endpoint, "group": b64(&gid), "token": b64(&token),
                             "fp": self.fp, "suite": suslik_fedproto::SUITE});
        let code = b64(&dcbor::encode(&payload).map_err(|e| Error::Bad(e.to_string()))?);
        Ok(json!({"payload": payload, "code": code, "expires": now_s() + self.cfg.invite_ttl_s}))
    }

    pub fn parse_invite(code: &str) -> Result<Value, Error> {
        let b = unb64(code).ok_or_else(|| Error::Bad("invite".into()))?;
        let p = dcbor::decode(&b).map_err(|_| Error::Bad("invite".into()))?;
        let o = p.as_object().ok_or_else(|| Error::Bad("invite".into()))?;
        let ok = o.len() == 6
            && o.get("v") == Some(&json!(1))
            && o.get("endpoint").and_then(Value::as_str).is_some_and(valid_endpoint)
            && o.get("group").and_then(b64v_ref).is_some_and(|g| g.len() == 32)
            && o.get("token").and_then(b64v_ref).is_some_and(|t| t.len() == 16)
            && o.get("fp").and_then(Value::as_str).is_some_and(suslik_fedproto::crypto::is_fingerprint);
        if !ok {
            return Err(Error::Bad("invite".into()));
        }
        if o.get("suite") != Some(&json!(suslik_fedproto::SUITE)) {
            return Err(Error::Refused("this invite names another suite: update one of the apps".into()));
        }
        Ok(p)
    }

    /// B's owner accepted an invite he scanned: the approval names exactly that group and that root.
    pub async fn accept(self: &Arc<Self>, approval: &Value, code: &str) -> Result<Value, Error> {
        let p = Self::parse_invite(code)?;
        let gid = b64v(&p["group"]).unwrap();
        let hub_fp = p["fp"].as_str().unwrap().to_owned();
        if hub_fp == self.fp {
            return Err(Error::Refused("this is your own invite".into()));
        }
        let (kp, person) = self.with_db(|db| {
            let body = self.approved(db, approval, "peer.accept")?;
            if body.get("group") != Some(&p["group"]) || body.get("fp") != Some(&p["fp"]) {
                return Err(Error::Refused("the owner approved another invite".into()));
            }
            let blocked: Option<i64> = db.conn.query_row("SELECT blocked FROM peers WHERE fp = ?1", params![hub_fp], |r| r.get(0)).optional()?;
            if blocked == Some(1) {
                return Err(Error::Refused("that Suslik is blocked".into()));
            }
            let kp = mls::key_package(db, self.signer.as_ref(), &gid, Some(approval))?;
            Ok((kp, body.get("person").and_then(Value::as_str).map(str::to_owned)))
        })?;
        let r = self
            .net
            .send(Request {
                method: "POST",
                endpoint: p["endpoint"].as_str().unwrap().into(),
                path: "/join".into(),
                bearer: None,
                headers: vec![],
                body: Some(json!({"token": p["token"], "key_package": b64(&kp)})),
            })
            .await?;
        if r.status != 200 {
            return Err(Error::Refused("the other Suslik refused the pairing (used, expired or unknown invite)".into()));
        }
        let welcome = b64v(&r.body["welcome"]).ok_or_else(|| Error::Bad("welcome".into()))?;
        let token = b64v(&r.body["token"]).filter(|t| t.len() == 32).ok_or_else(|| Error::Bad("token".into()))?;
        self.with_db(|db| {
            mls::join(db, &welcome, &gid, &hub_fp, person.as_deref())?;
            let (root, endpoint): (Vec<u8>, String) =
                db.conn.query_row("SELECT root, endpoint FROM members WHERE gid = ?1 AND fp = ?2", params![gid, hub_fp], |r| Ok((r.get(0)?, r.get(1)?)))?;
            if endpoint != p["endpoint"].as_str().unwrap() {
                return Err(Error::Refused("the hub's credential names another endpoint than its invite".into()));
            }
            db.conn.execute(
                "INSERT INTO peers (fp, root, endpoint, paired_at) VALUES (?1, ?2, ?3, ?4) ON CONFLICT(fp) DO UPDATE SET endpoint = excluded.endpoint",
                params![hub_fp, root, endpoint, now_s() as i64],
            )?;
            db.conn.execute("INSERT OR REPLACE INTO peer_tokens (gid, fp, token) VALUES (?1, ?2, ?3)", params![gid, hub_fp, token.to_vec()])?;
            db.log("paired", Some(&gid), &hub_fp)?;
            self.issue_token(db, &gid)
        })?;
        self.flush().await;
        Ok(json!({"peer": hub_fp, "group": b64(&gid), "verified": false}))
    }

    /// The hub's side of pairing: a one-time token, then the Add (§10.4 step 4).
    pub fn join(&self, token: &[u8], kp: &[u8]) -> Result<Value, Error> {
        let mine: [u8; 32] = rand::random();
        let out = self.with_db(|db| {
            let row: Option<(Vec<u8>, i64, i64)> = db
                .conn
                .query_row("SELECT gid, expires, used FROM invites WHERE token_hash = ?1", params![sha_hex(token)], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
                .optional()?;
            let Some((gid, expires, used)) = row else { return Err(Error::NotFound("invite".into())) };
            if used != 0 || expires < now_s() as i64 {
                return Err(Error::NotFound("invite".into()));
            }
            let (kp, id) = mls::parse_key_package(db, kp, &gid)?;
            if id.fp() == self.fp {
                return Err(Error::Refused("own key package".into()));
            }
            let (_commit, welcome, _leaf) = mls::hub_add(db, &gid, kp, &id, "paired")?;
            db.conn.execute("UPDATE invites SET used = 1 WHERE token_hash = ?1", params![sha_hex(token)])?;
            db.conn.execute(
                "INSERT INTO peers (fp, root, endpoint, paired_at) VALUES (?1, ?2, ?3, ?4) ON CONFLICT(fp) DO UPDATE SET endpoint = excluded.endpoint",
                params![id.fp(), &id.root[..], id.endpoint, now_s() as i64],
            )?;
            let (epoch, _) = mls::epoch_auth(db, &gid)?;
            db.conn.execute("INSERT INTO my_tokens (gid, token_hash, epoch) VALUES (?1, ?2, ?3)", params![gid, sha_hex(&mine), epoch as i64])?;
            // the owner picks which person this Suslik belongs to (§10.4 "The person")
            db.conn.execute(
                "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'paired', ?2, ?3, ?4, ?5)",
                params![format!("paired-{}", id.fp()), gid, id.fp(), now_s() as i64, json!({"peer": id.fp()}).to_string()],
            )?;
            db.log("paired", Some(&gid), &id.fp())?;
            Ok(json!({"welcome": b64(&welcome), "token": b64(&mine)}))
        })?;
        Ok(out)
    }

    /// Issue this side's delivery token for `gid` and queue it to the other members (after each epoch change).
    fn issue_token(&self, db: &Db, gid: &[u8]) -> Result<(), Error> {
        let t: [u8; 32] = rand::random();
        let (epoch, _) = mls::epoch_auth(db, gid)?;
        db.conn.execute("INSERT INTO my_tokens (gid, token_hash, epoch) VALUES (?1, ?2, ?3)", params![gid, sha_hex(&t), epoch as i64])?;
        // tokens of the last three epochs stay valid, for messages in flight
        db.conn.execute("DELETE FROM my_tokens WHERE gid = ?1 AND epoch < ?2", params![gid, epoch as i64 - 3])?;
        let f = Frame { kind: Kind::DeliveryToken, id: new_id(), re: None, to: None, at: (now_s() / 60) as i64, body: json!({"token": b64(&t)}), cosig: None };
        self.queue_frame(db, gid, &f, 0)
    }

    // ------------------------------------------------------------------ verification (safety numbers)

    pub fn safety(&self, peer_fp: &str) -> Result<Value, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let (root, verified): (Vec<u8>, i64) = db
            .conn
            .query_row("SELECT root, verified FROM peers WHERE fp = ?1", params![peer_fp], |r| Ok((r.get(0)?, r.get(1)?)))
            .optional()?
            .ok_or_else(|| Error::NotFound("peer".into()))?;
        let peer_root: [u8; 32] = root.try_into().map_err(|_| Error::Store("root".into()))?;
        Ok(json!({"self": {"fp": self.fp, "root": b64(&self.root)}, "peer": {"fp": peer_fp, "root": b64(&peer_root)},
                  "version": 1, "verified": verified != 0,
                  // the apps compute the number themselves; this is only for checking them against the vectors
                  "groups": suslik_fedproto::safety::safety_number(&self.root, &peer_root)}))
    }

    /// `verify` carries both fingerprints, which must be this Suslik's and the peer leaf's actual root.
    pub fn verify(&self, approval: &Value) -> Result<Value, Error> {
        self.with_db(|db| {
            let b = self.approved(db, approval, "peer.verify")?;
            let peer = b.get("peer").and_then(Value::as_str).ok_or_else(|| Error::Bad("peer".into()))?;
            if b.get("fp_self").and_then(Value::as_str) != Some(self.fp.as_str()) || b.get("fp_peer").and_then(Value::as_str) != Some(peer) {
                return Err(Error::Refused("the fingerprints compared are not these roots".into()));
            }
            if b.get("version") != Some(&json!(1)) {
                return Err(Error::Refused("unknown safety-number version".into()));
            }
            let n = db.conn.execute("UPDATE peers SET verified = 1 WHERE fp = ?1 AND blocked = 0", params![peer])?;
            if n == 0 {
                return Err(Error::NotFound("peer".into()));
            }
            db.log("peer.verified", None, peer)?;
            Ok(json!({"peer": peer, "verified": true}))
        })
    }

    pub fn peers(&self) -> Result<Value, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare(
            "SELECT p.fp, p.endpoint, p.verified, p.blocked, p.paired_at, g.gid, g.role, g.state, g.person
             FROM peers p LEFT JOIN members m ON m.fp = p.fp AND m.how != 'self' LEFT JOIN groups g ON g.gid = m.gid ORDER BY p.paired_at",
        )?;
        let rows = s.query_map([], |r| {
            Ok(json!({"fp": r.get::<_, String>(0)?, "endpoint": r.get::<_, String>(1)?, "verified": r.get::<_, i64>(2)? != 0,
                      "blocked": r.get::<_, i64>(3)? != 0, "paired_at": r.get::<_, i64>(4)?,
                      "group": r.get::<_, Option<Vec<u8>>>(5)?.map(|g| b64(&g)), "hub": r.get::<_, Option<String>>(6)?.map(|x| x == "hub"),
                      "state": r.get::<_, Option<String>>(7)?, "person": r.get::<_, Option<String>>(8)?}))
        })?;
        Ok(json!({"self": {"fp": self.fp, "endpoint": self.cfg.endpoint}, "peers": rows.collect::<Result<Vec<_>, _>>()?}))
    }

    // ------------------------------------------------------------------ sending (§9.2, §7.3)

    /// The one-to-one group with a peer.
    fn pair_group(db: &Db, peer_fp: &str) -> Result<Vec<u8>, Error> {
        db.conn
            .query_row(
                "SELECT g.gid FROM groups g JOIN members m ON m.gid = g.gid WHERE m.fp = ?1 AND g.state != 'closed'
                 AND (SELECT COUNT(*) FROM members x WHERE x.gid = g.gid) = 2 ORDER BY g.created_at DESC LIMIT 1",
                params![peer_fp],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(|| Error::NotFound("no group with that Suslik".into()))
    }

    /// The next delivery slot: every `slot_s`, at a random offset inside it, never sooner than `slot_min_s`.
    pub fn next_slot(&self, now: u64) -> u64 {
        if self.cfg.slot_s == 0 {
            return now;
        }
        let earliest = now + self.cfg.slot_min_s;
        let mut start = earliest - earliest % self.cfg.slot_s;
        loop {
            let at = start + jitter(self.cfg.slot_s * 1000) / 1000;
            if at >= earliest {
                return at;
            }
            start += self.cfg.slot_s;
        }
    }

    /// desk-core hands over an owner-approved `ask`, `proposal`, `proposal.reply` or `answer`: fed-signer co-signs
    /// it (after its own checks), and it leaves at the next slot. An answer handed over again under its frame id gets
    /// the reply it got when it was queued, or is tried again as the very same frame: it is queued once.
    pub fn send(&self, req: &Value) -> Result<Value, Error> {
        let peer = req.get("peer").and_then(Value::as_str).ok_or_else(|| Error::Bad("peer".into()))?.to_owned();
        let mut fv = req.get("frame").cloned().ok_or_else(|| Error::Bad("frame".into()))?;
        if !fv.get("type").and_then(Value::as_str).and_then(Kind::parse).is_some_and(Kind::cosigned) {
            return Err(Error::Refused("desk-core sends only owner-approved messages".into()));
        }
        let o = fv.as_object_mut().ok_or_else(|| Error::Bad("frame".into()))?;
        o.insert("v".into(), json!(1));
        o.entry("id").or_insert_with(|| json!(new_id()));
        o.insert("at".into(), json!((now_s() / 60) as i64));
        o.insert("cosig".into(), json!(b64(&[0; 64])));
        let mut f = Frame::from_value(&fv).map_err(|e| Error::Bad(e.to_string()))?;
        f.cosig = None;
        if !f.kind.cosigned() {
            return Err(Error::Refused("desk-core sends only owner-approved messages".into()));
        }
        let now = req.get("now").and_then(Value::as_bool).unwrap_or(false);
        // an ask carries the owner's peer.ask approval; an answer the decision desk-core's outbound item carries
        let approval = req.get("approval").or_else(|| req.get("decision")).cloned().ok_or_else(|| Error::Bad("approval".into()))?;
        let verdict = req.get("verdict").cloned().unwrap_or(Value::Null);
        if f.kind == Kind::Answer {
            // its own transaction: kept when fed-signer's answer is lost, or this dies before the frame is queued
            f.at = self.with_db(|db| Self::handed_over(db, &peer, &f))?;
        }
        self.with_db(|db| {
            if f.kind == Kind::Answer {
                if let Some(first) = Self::queued_before(db, &f)? {
                    return Ok(first);
                }
            }
            // federation checks the owner's approval too; fed-signer checks it again, and more, before co-signing
            let op = if f.kind == Kind::Answer { "asks.decide" } else { "peer.ask" };
            if op == "peer.ask" {
                self.approved(db, &approval, op)?;
            } else {
                let a = Approval::parse_decision(&approval).map_err(|e| Error::Refused(e.to_string()))?;
                let st = self.chains()?;
                st.verify_approval(&a).map_err(|e| Error::Refused(e.to_string()))?;
            }
            let st = self.chains()?;
            if st.peer_by_fp(&peer).is_none() {
                return Err(Error::Refused("that Suslik is not bound to a person, or was revoked".into()));
            }
            let gid = Self::pair_group(db, &peer)?;
            let mut inbound = Value::Null;
            if f.kind == Kind::Answer {
                let re = f.re.clone().unwrap_or_default();
                let row: Option<(Vec<u8>, i64)> = db
                    .conn
                    .query_row("SELECT frame, answered FROM open_asks WHERE gid = ?1 AND id = ?2 AND peer_fp = ?3", params![gid, re, peer], |r| Ok((r.get(0)?, r.get(1)?)))
                    .optional()?;
                let Some((ask, answered)) = row else { return Err(Error::Refused("no open ask from that Suslik with that id".into())) };
                if answered != 0 {
                    return Err(Error::Refused("that ask was answered or closed".into()));
                }
                let root: Vec<u8> = db.conn.query_row("SELECT root FROM members WHERE gid = ?1 AND fp = ?2", params![gid, peer], |r| r.get(0))?;
                inbound = json!({"frame": dcbor::decode(&ask).map_err(|e| Error::Store(e.to_string()))?, "root": b64(&root)});
            }
            let cosig = self.signer.cosign(json!({"group": b64(&gid), "frame": f.to_value(), "recipients": [peer],
                                                  "approval": approval, "verdict": verdict, "inbound": inbound}))?;
            f.cosig = Some(cosig);
            let send_at = if now { now_s() } else { self.next_slot(now_s()) };
            self.queue_frame(db, &gid, &f, send_at)?;
            match f.kind {
                Kind::Answer => {
                    db.conn.execute("UPDATE open_asks SET answered = 1 WHERE gid = ?1 AND id = ?2", params![gid, f.re])?;
                    db.conn.execute(
                        "UPDATE handed_answers SET gid = ?2, send_at = ?3 WHERE id = ?1",
                        params![f.id, gid, send_at as i64],
                    )?;
                }
                Kind::Ask => {
                    db.conn.execute(
                        "INSERT INTO outgoing_asks (gid, id, peer_fp, sent_at, state) VALUES (?1, ?2, ?3, ?4, 'queued')",
                        params![gid, f.id, peer, send_at as i64],
                    )?;
                }
                _ => {}
            }
            db.log("send", Some(&gid), f.kind.as_str())?;
            Ok(json!({"id": f.id, "group": b64(&gid), "send_at": send_at}))
        })
    }

    /// Note an answer's hand-off before anything is signed; returns its frame's minute, the first one's for a repeat.
    /// The same frame id for another peer, ask or body is refused.
    fn handed_over(db: &Db, peer: &str, f: &Frame) -> Result<i64, Error> {
        let body_h = hex::encode(Sha256::digest(dcbor::encode(&f.body).map_err(|e| Error::Bad(e.to_string()))?));
        db.conn.execute(
            "INSERT OR IGNORE INTO handed_answers (id, peer_fp, re, body_h, frame_at, at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![f.id, peer, f.re, body_h, f.at, now_s() as i64],
        )?;
        db.conn
            .query_row(
                "SELECT frame_at FROM handed_answers WHERE id = ?1 AND peer_fp = ?2 AND re = ?3 AND body_h = ?4",
                params![f.id, peer, f.re, body_h],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(|| Error::Refused("that frame id was used for another answer".into()))
    }

    /// The reply an answer got when it was queued: the ask may have closed, or its asker gone, since.
    fn queued_before(db: &Db, f: &Frame) -> Result<Option<Value>, Error> {
        Ok(db
            .conn
            .query_row("SELECT gid, send_at FROM handed_answers WHERE id = ?1 AND send_at IS NOT NULL", params![f.id], |r| {
                Ok((r.get::<_, Vec<u8>>(0)?, r.get::<_, i64>(1)?))
            })
            .optional()?
            .map(|(gid, send_at)| json!({"id": f.id, "group": b64(&gid), "send_at": send_at})))
    }

    fn queue_frame(&self, db: &Db, gid: &[u8], f: &Frame, send_at: u64) -> Result<(), Error> {
        db.conn.execute("INSERT INTO pending_frames (gid, frame, send_at) VALUES (?1, ?2, ?3)", params![gid, f.encode(), send_at as i64])?;
        Ok(())
    }

    /// Seal due frames and queue the ciphertexts: to the hub, or as hub, to every other member.
    fn seal_due(&self, db: &Db) -> Result<(), Error> {
        let due: Vec<(i64, Vec<u8>, Vec<u8>)> = {
            let mut s = db.conn.prepare(
                "SELECT p.id, p.gid, p.frame FROM pending_frames p JOIN groups g ON g.gid = p.gid
                 WHERE p.send_at <= ?1 AND g.state = 'active' AND g.needs_update = 0 ORDER BY p.id",
            )?;
            let r = s.query_map(params![now_s() as i64], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<_, _>>()?;
            r
        };
        for (id, gid, fb) in due {
            let f = Frame::decode(&fb).map_err(|e| Error::Store(e.to_string()))?;
            let ct = mls::encrypt(db, &gid, &f)?;
            self.queue_to_members(db, &gid, "/deliver", &ct, None, f.kind.as_str())?;
            db.conn.execute("DELETE FROM pending_frames WHERE id = ?1", params![id])?;
            if f.kind == Kind::Ask {
                db.conn.execute("UPDATE outgoing_asks SET state = 'sent' WHERE gid = ?1 AND id = ?2", params![gid, f.id])?;
            }
        }
        Ok(())
    }

    /// Queue an MLS message for the group's other members: a follower sends to the hub, which relays; the hub sends
    /// to everyone (but `except`).
    fn queue_to_members(&self, db: &Db, gid: &[u8], path: &str, msg: &[u8], except: Option<&str>, kind: &str) -> Result<(), Error> {
        let (role, hub_fp): (String, String) = db.conn.query_row("SELECT role, hub_fp FROM groups WHERE gid = ?1", params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?;
        let dests: Vec<(String, String)> = {
            let mut s = db.conn.prepare("SELECT fp, endpoint FROM members WHERE gid = ?1 AND how != 'self'")?;
            let r = s.query_map(params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<Vec<_>, _>>()?;
            r
        };
        for (fp, ep) in dests {
            if Some(fp.as_str()) == except || (role != "hub" && fp != hub_fp && path == "/deliver") {
                continue;
            }
            let body = json!({"group": b64(gid), "message": b64(msg)});
            db.conn.execute(
                "INSERT INTO outbox (gid, dest, path, body, not_before, next_at, created_at, kind) VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?5, ?6)",
                params![gid, format!("{fp} {ep}"), path, body.to_string().into_bytes(), now_s() as i64, kind],
            )?;
        }
        Ok(())
    }

    /// Send what is due in the outbox; retry with backoff for 7 days, then give up and say so.
    pub async fn flush(self: &Arc<Self>) {
        let _one = self.flushing.lock().await;
        if let Err(e) = self.with_db(|db| self.seal_due(db)) {
            tracing::warn!("seal: {e}");
        }
        let due: Vec<OutboxRow> = match self.db.lock() {
            Ok(db) => {
                let r = db.conn.prepare(
                    "SELECT id, gid, dest, path, body, attempts, created_at FROM outbox WHERE next_at <= ?1 ORDER BY id LIMIT 64",
                ).and_then(|mut s| s.query_map(params![now_s() as i64], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?)))?.collect());
                r.unwrap_or_default()
            }
            Err(_) => return,
        };
        for (id, gid, dest, path, body, attempts, created) in due {
            let (fp, ep) = dest.split_once(' ').unwrap_or(("", ""));
            let token: Option<Vec<u8>> = gid.as_ref().and_then(|g| {
                self.db.lock().ok()?.conn.query_row("SELECT token FROM peer_tokens WHERE gid = ?1 AND fp = ?2", params![g, fp], |r| r.get(0)).optional().ok()?
            });
            let needs_token = path == "/deliver" || path == "/commit";
            let res = if needs_token && token.is_none() {
                Err(Error::Net("no delivery token yet".into()))
            } else {
                let body: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                self.net
                    .send(Request { method: "POST", endpoint: ep.into(), path: path.clone(), bearer: token.map(|t| b64(&t)), headers: vec![], body: Some(body) })
                    .await
            };
            let done = matches!(&res, Ok(Reply { status: 200 | 202, .. }));
            if let Ok(db) = self.db.lock() {
                if done {
                    let _ = db.conn.execute("DELETE FROM outbox WHERE id = ?1", params![id]);
                } else if now_s() as i64 - created > self.cfg.retry_for_s as i64 {
                    let _ = db.conn.execute("DELETE FROM outbox WHERE id = ?1", params![id]);
                    let _ = db.log("not_delivered", gid.as_deref(), fp);
                    let _ = db.count("outbox.not_delivered");
                } else {
                    let backoff = (30i64 << attempts.min(10)).min(6 * 3600);
                    let _ = db.conn.execute("UPDATE outbox SET attempts = attempts + 1, next_at = ?2 WHERE id = ?1", params![id, now_s() as i64 + backoff]);
                    let _ = db.count("outbox.retries");
                }
            }
        }
    }

    // ------------------------------------------------------------------ receiving (§9.2, §10.6)

    pub fn check_token(&self, gid: &[u8], token: &[u8]) -> Result<(), Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let ok: Option<i64> = db
            .conn
            .query_row("SELECT 1 FROM my_tokens WHERE gid = ?1 AND token_hash = ?2", params![gid, sha_hex(token)], |r| r.get(0))
            .optional()?;
        ok.map(|_| ()).ok_or_else(|| Error::NotFound("token".into()))
    }

    /// One inbound MLS message for a group (from `/deliver`). Idempotent: a byte-identical copy of a message this side
    /// already accepted (the sender's retry after a lost 202, or anyone replaying it with the token) gets the same
    /// 202 and is dropped, with no mismatch notice; only a message MLS cannot process tells the sender.
    pub fn deliver(&self, gid: &[u8], msg: &[u8]) -> Result<(), Error> {
        let (g2, _epoch, pm) = mls::header(msg)?;
        if g2 != gid {
            return Err(Error::Bad("group".into()));
        }
        let wire = sha_hex(msg);
        let res = self.with_db(|db| {
            let seen: Option<i64> =
                db.conn.query_row("SELECT 1 FROM seen_wire WHERE gid = ?1 AND h = ?2", params![gid, wire], |r| r.get(0)).optional()?;
            if seen.is_some() {
                db.count("deliver.duplicate")?;
                return Ok(());
            }
            let state: String = db.conn.query_row("SELECT state FROM groups WHERE gid = ?1", params![gid], |r| r.get(0))?;
            if !matches!(state.as_str(), "active" | "receive_only" | "quarantined") {
                return Err(Error::Refused(format!("group is {state}")));
            }
            let processed = mls::process(db, gid, pm)?;
            db.conn.execute("INSERT INTO seen_wire (gid, h, at) VALUES (?1, ?2, ?3)", params![gid, wire, now_s() as i64])?;
            let (role, n): (String, i64) = db.conn.query_row(
                "SELECT role, (SELECT COUNT(*) FROM members m WHERE m.gid = ?1) FROM groups WHERE gid = ?1",
                params![gid],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?;
            match processed {
                mls::Processed::App { sender, frame } => {
                    self.on_frame(db, gid, &sender.fp(), &sender.root, *frame)?;
                    if role == "hub" && n > 2 {
                        self.queue_to_members(db, gid, "/deliver", msg, Some(&sender.fp()), "relay")?;
                    }
                }
                mls::Processed::Commit { removed_self, .. } => {
                    if removed_self {
                        db.log("removed", Some(gid), "")?;
                        db.conn.execute(
                            "INSERT OR REPLACE INTO cards (id, kind, gid, created_at, payload) VALUES (?1, 'removed', ?2, ?3, '{}')",
                            params![format!("removed-{}", b64(gid)), gid, now_s() as i64],
                        )?;
                    } else {
                        self.issue_token(db, gid)?;
                    }
                }
                mls::Processed::Proposal => {
                    if role == "hub" {
                        if let Some(c) = mls::hub_commit_pending(db, gid)? {
                            self.queue_to_members(db, gid, "/deliver", &c, None, "commit")?;
                        }
                    }
                }
                mls::Processed::Unknown => {}
            }
            Ok(())
        });
        if let Err(e) = &res {
            if let Ok(db) = self.db.lock() {
                let _ = db.count("mls.failed");
                let _ = db.log("mls.failed", Some(gid), &e.to_string());
            }
            // a message from an epoch or generation this side has left: tell the sender, which may have been restored
            if matches!(e, Error::Mls(_)) {
                let _ = self.mismatch_notice(gid);
            }
        }
        self.inbox.notify_waiters();
        res
    }

    fn on_frame(&self, db: &Db, gid: &[u8], sender_fp: &str, sender_root: &[u8; 32], f: Frame) -> Result<(), Error> {
        // a frame id seen before: the same frame again is dropped; different content under that id is the sender
        // equivocating, dropped too, and the owner is told
        let fh = sha_hex(&f.encode());
        let prior: Option<String> =
            db.conn.query_row("SELECT h FROM seen_frames WHERE gid = ?1 AND id = ?2", params![gid, f.id], |r| r.get(0)).optional()?;
        if let Some(prior) = prior {
            if prior == fh {
                db.count("frames.replayed")?;
            } else {
                db.count("frames.equivocation")?;
                db.log("frames.equivocation", Some(gid), sender_fp)?;
                db.conn.execute(
                    "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'equivocation', ?2, ?3, ?4, '{}')",
                    params![format!("equivocation-{}", b64(gid)), gid, sender_fp, now_s() as i64],
                )?;
            }
            return Ok(());
        }
        db.conn.execute("INSERT INTO seen_frames (gid, id, h, at) VALUES (?1, ?2, ?3, ?4)", params![gid, f.id, fh, now_s() as i64])?;
        if f.to.as_deref().is_some_and(|t| t != self.fp) {
            return Ok(()); // a directed message for another member (circle groups)
        }
        if f.kind.cosigned() {
            // co-signed by the sender's own fed-signer, under the root its credential names, for this group
            let recipients = self.recipients_of(db, gid, sender_fp)?;
            let ok = f.cosig.as_deref().is_some_and(|c| ed25519_verify(sender_root, &f.cosig_input(gid, &recipients), c));
            if !ok {
                // dropped and counted (a probe signal, §7.6); the MLS message itself was valid and stays processed
                db.count("frames.bad_cosig")?;
                db.log("frame.bad_cosig", Some(gid), sender_fp)?;
                return Ok(());
            }
        }
        match f.kind {
            Kind::DeliveryToken => {
                let t = b64v(&f.body["token"]).unwrap();
                db.conn.execute("INSERT OR REPLACE INTO peer_tokens (gid, fp, token) VALUES (?1, ?2, ?3)", params![gid, sender_fp, t])?;
            }
            Kind::Ask => {
                let now = now_ms() as u64;
                let held = now + self.cfg.held_ms.0 + jitter(self.cfg.held_ms.1);
                let close = now_s() + self.cfg.ask_ttl_s + jitter(self.cfg.slot_s * 1000) / 1000;
                db.conn.execute(
                    "INSERT OR IGNORE INTO open_asks (gid, id, peer_fp, received_at, held_at, close_at, frame) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                    params![gid, f.id, sender_fp, now_s() as i64, held as i64, close as i64, f.encode()],
                )?;
                self.to_inbox(db, gid, sender_fp, &f)?;
            }
            Kind::Answer | Kind::AskHeld | Kind::AskClosed => {
                // only for an ask this Suslik sent to that peer
                let re = f.re.clone().unwrap_or_default();
                let known: Option<i64> = db
                    .conn
                    .query_row("SELECT 1 FROM outgoing_asks WHERE gid = ?1 AND id = ?2 AND peer_fp = ?3", params![gid, re, sender_fp], |r| r.get(0))
                    .optional()?;
                if known.is_none() {
                    db.count("frames.unsolicited")?;
                    return Ok(());
                }
                let state = match f.kind {
                    Kind::Answer => "answered",
                    Kind::AskClosed => "closed",
                    _ => "held",
                };
                db.conn.execute("UPDATE outgoing_asks SET state = ?3 WHERE gid = ?1 AND id = ?2", params![gid, re, state])?;
                self.to_inbox(db, gid, sender_fp, &f)?;
            }
            Kind::Proposal | Kind::ProposalReply => self.to_inbox(db, gid, sender_fp, &f)?,
            Kind::KeypackageRequest => {
                db.conn.execute(
                    "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'keypackage.request', ?2, ?3, ?4, '{}')",
                    params![format!("kpreq-{}", f.id), gid, sender_fp, now_s() as i64],
                )?;
            }
            Kind::EndpointMoved => {
                let st = json!({"endpoint": f.body["endpoint"], "group": b64(gid)});
                let sig = b64v(&f.body["statement"]).unwrap_or_default();
                let label = labels::statement("endpoint.moved").unwrap();
                let mut full = st.as_object().unwrap().clone();
                full.insert("root".into(), json!(b64(sender_root)));
                let ok = ed25519_verify(sender_root, &labels::with_label(label, &dcbor::encode(&Value::Object(full)).unwrap()), &sig);
                if ok {
                    db.conn.execute(
                        "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'endpoint.moved', ?2, ?3, ?4, ?5)",
                        params![format!("moved-{sender_fp}"), gid, sender_fp, now_s() as i64, json!({"endpoint": f.body["endpoint"]}).to_string()],
                    )?;
                }
            }
            Kind::Keypackage | Kind::Cover => {}
        }
        Ok(())
    }

    fn recipients_of(&self, db: &Db, gid: &[u8], sender_fp: &str) -> Result<Vec<String>, Error> {
        let mut s = db.conn.prepare("SELECT fp FROM members WHERE gid = ?1 AND fp != ?2 ORDER BY fp")?;
        let r = s.query_map(params![gid, sender_fp], |r| r.get(0))?.collect::<Result<Vec<String>, _>>()?;
        Ok(r)
    }

    fn to_inbox(&self, db: &Db, gid: &[u8], peer: &str, f: &Frame) -> Result<(), Error> {
        db.conn.execute(
            "INSERT INTO inbox (gid, peer_fp, frame, received_at) VALUES (?1, ?2, ?3, ?4)",
            params![gid, peer, f.encode(), now_s() as i64],
        )?;
        Ok(())
    }

    /// desk-core's `receive()`: inbound, authenticated, co-signature attached, already held. Each item names the
    /// peer's root key as its credential did (`root`, base64url Ed25519: desk-core checks the co-signature against
    /// it and the root it pinned) and when it arrived (`received_at`, ms).
    pub fn receive(&self, after: i64) -> Result<Value, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare(
            "SELECT i.seq, i.gid, i.peer_fp, i.frame, i.received_at, p.root FROM inbox i \
             LEFT JOIN peers p ON p.fp = i.peer_fp WHERE i.seq > ?1 ORDER BY i.seq LIMIT 100",
        )?;
        let items = s
            .query_map(params![after], |r| {
                let fb: Vec<u8> = r.get(3)?;
                let root: Option<Vec<u8>> = r.get(5)?;
                Ok(json!({"seq": r.get::<_, i64>(0)?, "group": b64(&r.get::<_, Vec<u8>>(1)?), "peer": r.get::<_, String>(2)?,
                          "frame": dcbor::decode(&fb).unwrap_or(Value::Null),
                          "received_at": r.get::<_, i64>(4)? * 1000, "root": root.as_deref().map(b64)}))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        let next = items.last().and_then(|i| i["seq"].as_i64()).unwrap_or(after);
        Ok(json!({"items": items, "next": next}))
    }

    /// desk-core has taken them (into its sealed audit): drop the plaintext here.
    pub fn ack(&self, upto: i64) -> Result<(), Error> {
        self.with_db(|db| {
            db.conn.execute("DELETE FROM inbox WHERE seq <= ?1", params![upto])?;
            Ok(())
        })
    }

    // ------------------------------------------------------------------ the hub (§10.6)

    /// A member's commit for the current epoch: the first valid one wins; a stale one gets what it missed.
    pub fn commit(&self, gid: &[u8], msg: &[u8], sender_token_ok: bool) -> Result<Result<(), Vec<String>>, Error> {
        if !sender_token_ok {
            return Err(Error::NotFound("token".into()));
        }
        let (g2, epoch, pm) = mls::header(msg)?;
        if g2 != gid {
            return Err(Error::Bad("group".into()));
        }
        self.with_db(|db| {
            let role: String = db.conn.query_row("SELECT role FROM groups WHERE gid = ?1", params![gid], |r| r.get(0))?;
            if role != "hub" {
                return Err(Error::NotFound("not the hub".into()));
            }
            let (cur, _) = mls::epoch_auth(db, gid)?;
            if epoch != cur {
                let mut s = db.conn.prepare("SELECT msg FROM hub_commits WHERE gid = ?1 AND epoch >= ?2 ORDER BY epoch")?;
                let missing = s.query_map(params![gid, epoch as i64], |r| r.get::<_, Vec<u8>>(0))?.collect::<Result<Vec<_>, _>>()?;
                return Ok(Err(missing.iter().map(|m| b64(m)).collect()));
            }
            let committer = match mls::process(db, gid, pm)? {
                mls::Processed::Commit { committer, .. } => committer,
                _ => return Err(Error::Bad("not a commit".into())),
            };
            db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch as i64, msg])?;
            // never back to the member that made it: it has that epoch already, could not process its own commit, and
            // would report a mismatch that quarantines the group here
            self.queue_to_members(db, gid, "/deliver", msg, Some(&committer), "commit-relay")?;
            self.issue_token(db, gid)?;
            Ok(Ok(()))
        })
    }

    pub fn commits_since(&self, gid: &[u8], since: i64) -> Result<Vec<String>, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare("SELECT msg FROM hub_commits WHERE gid = ?1 AND epoch >= ?2 ORDER BY epoch")?;
        let r = s.query_map(params![gid, since], |r| r.get::<_, Vec<u8>>(0))?.collect::<Result<Vec<_>, _>>()?;
        Ok(r.iter().map(|m| b64(m)).collect())
    }

    // ------------------------------------------------------------------ epochs and equivocation (§10.6)

    /// Answer a member's `/epoch`, signed with this side's leaf key.
    pub fn epoch(&self, gid: &[u8], req: &Value, sig: &[u8]) -> Result<Value, Error> {
        let ts = req.get("ts").and_then(Value::as_i64).unwrap_or(0);
        let nonce = req.get("nonce").and_then(Value::as_str).unwrap_or("").to_owned();
        if (now_ms() - ts).abs() > 300_000 || nonce.len() < 16 || req.get("group").and_then(Value::as_str) != Some(b64(gid).as_str()) {
            return Err(Error::NotFound("epoch".into()));
        }
        {
            let mut seen = self.oob_nonces.lock().map_err(|_| Error::Store("poisoned".into()))?;
            seen.retain(|_, t| *t + 600 > now_s());
            if seen.insert(nonce.clone(), now_s()).is_some() {
                return Err(Error::NotFound("epoch".into()));
            }
        }
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        mls::leaf_verify(&db, gid, req, sig).map_err(|_| Error::NotFound("epoch".into()))?;
        let (epoch, auth) = mls::epoch_auth(&db, gid)?;
        let (signed, s) = mls::leaf_sign(&db, gid, &json!({"group": b64(gid), "epoch": epoch, "epoch_auth": b64(&auth), "ts": ts, "nonce": nonce}))?;
        Ok(json!({"epoch": epoch, "epoch_auth": b64(&auth), "signed": signed, "leaf_sig": b64(&s)}))
    }

    /// Ask a member directly (never through the hub) for its epoch; verify its leaf signature.
    pub async fn ask_epoch(&self, gid: &[u8], endpoint: &str) -> Result<(u64, Vec<u8>, String), Error> {
        let nonce = b64(&rand::random::<[u8; 16]>());
        let (req, sig) = {
            let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
            mls::leaf_sign(&db, gid, &json!({"group": b64(gid), "ts": now_ms(), "nonce": nonce}))?
        };
        let r = self
            .net
            .send(Request {
                method: "GET",
                endpoint: endpoint.into(),
                path: format!("/epoch?group={}", b64(gid)),
                bearer: None,
                headers: vec![
                    ("x-suslik-request".into(), b64(&dcbor::encode(&req).map_err(|e| Error::Bad(e.to_string()))?)),
                    ("x-suslik-sig".into(), b64(&sig)),
                ],
                body: None,
            })
            .await?;
        if r.status != 200 {
            return Err(Error::Net(format!("epoch: {}", r.status)));
        }
        let signed = r.body["signed"].clone();
        let s = b64v(&r.body["leaf_sig"]).unwrap_or_default();
        if signed.get("nonce").and_then(Value::as_str) != Some(nonce.as_str()) {
            return Err(Error::Refused("epoch answer for another request".into()));
        }
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let fp = mls::leaf_verify(&db, gid, &signed, &s)?;
        let epoch = signed["epoch"].as_u64().unwrap_or(0);
        let auth = b64v(&signed["epoch_auth"]).unwrap_or_default();
        Ok((epoch, auth, fp))
    }

    /// Compare epochs with every other member directly. A mismatch at the same epoch is an alert and stops sending.
    pub async fn check_equivocation(self: &Arc<Self>) -> Result<(), Error> {
        let groups = self.groups_where("state = 'active'")?;
        for gid in groups {
            let peers: Vec<(String, String)> = {
                let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
                let mut s = db.conn.prepare("SELECT fp, endpoint FROM members WHERE gid = ?1 AND how != 'self'")?;
                let r = s.query_map(params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            for (fp, ep) in peers {
                let Ok((e, a, who)) = self.ask_epoch(&gid, &ep).await else { continue };
                let mine = { let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?; mls::epoch_auth(&db, &gid)? };
                if who == fp && e == mine.0 && a != mine.1 {
                    self.with_db(|db| {
                        db.conn.execute("UPDATE groups SET state = 'alert', alert = 'epoch_auth mismatch' WHERE gid = ?1", params![gid])?;
                        db.count("epoch_auth.mismatch")?;
                        db.conn.execute(
                            "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'epoch_mismatch', ?2, ?3, ?4, '{}')",
                            params![format!("equiv-{}", b64(&gid)), gid, fp, now_s() as i64],
                        )?;
                        Ok(())
                    })?;
                }
            }
        }
        Ok(())
    }

    fn groups_where(&self, cond: &str) -> Result<Vec<Vec<u8>>, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare(&format!("SELECT gid FROM groups WHERE {cond}"))?;
        let r = s.query_map([], |r| r.get(0))?.collect::<Result<Vec<Vec<u8>>, _>>()?;
        Ok(r)
    }

    // ------------------------------------------------------------------ Updates, the start check, timers

    /// Groups that must Update before sending (after a start), or are due a weekly or 1,000-message Update, or whose
    /// leaf certificate has a third of its life left.
    pub async fn updates(self: &Arc<Self>) -> Result<(), Error> {
        let due = self.groups_where(&format!(
            "state = 'active' AND (needs_update = 1 OR last_update_at < {} OR sent_since_update >= {} OR cert_not_after < {})",
            now_s() as i64 - self.cfg.update_every_s as i64,
            self.cfg.update_after_msgs,
            (now_s() + mls::LEAF_LIFETIME_SECS / 3) as i64
        ))?;
        for gid in due {
            if let Err(e) = self.update_group(&gid).await {
                tracing::info!("update {}: {e}", b64(&gid));
            }
        }
        Ok(())
    }

    async fn update_group(self: &Arc<Self>, gid: &[u8]) -> Result<(), Error> {
        let (role, needs, hub_fp, cert_na): (String, i64, String, i64) = {
            let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
            db.conn.query_row("SELECT role, needs_update, hub_fp, cert_not_after FROM groups WHERE gid = ?1", params![gid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?
        };
        let renew = cert_na < (now_s() + mls::LEAF_LIFETIME_SECS / 3) as i64;
        // after a start: compare with the hub (or, as hub, any member) first; behind means quarantine
        if needs == 1 {
            let others: Vec<(String, String)> = {
                let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
                let mut s = db.conn.prepare("SELECT fp, endpoint FROM members WHERE gid = ?1 AND how != 'self' ORDER BY (fp = ?2) DESC")?;
                let r = s.query_map(params![gid, hub_fp], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            let mut reached = false;
            for (_fp, ep) in &others {
                if let Ok((e, _a, _)) = self.ask_epoch(gid, ep).await {
                    reached = true;
                    let mine = { let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?; mls::epoch_auth(&db, gid)?.0 };
                    if e > mine {
                        self.quarantine(gid, "behind the group after a start")?;
                        return Ok(());
                    }
                    break;
                }
            }
            if !reached && !others.is_empty() {
                // nobody reachable: receive, but do not send, until one is
                return Ok(());
            }
        }
        let plaintext = needs == 1;
        if role == "hub" {
            self.with_db(|db| {
                let c = mls::self_update(db, self.signer.as_ref(), gid, renew, plaintext)?;
                let epoch = mls::merge_pending(db, gid)? as i64;
                db.conn.execute("INSERT OR REPLACE INTO hub_commits (gid, epoch, msg) VALUES (?1, ?2, ?3)", params![gid, epoch, c])?;
                self.queue_to_members(db, gid, "/deliver", &c, None, "commit")?;
                self.issue_token(db, gid)
            })?;
            self.flush().await;
            return Ok(());
        }
        let (commit, hub_ep, token) = self.with_db(|db| {
            let c = mls::self_update(db, self.signer.as_ref(), gid, renew, plaintext)?;
            let (ep,): (String,) = db.conn.query_row("SELECT endpoint FROM members WHERE gid = ?1 AND fp = ?2", params![gid, hub_fp], |r| Ok((r.get(0)?,)))?;
            let t: Option<Vec<u8>> = db.conn.query_row("SELECT token FROM peer_tokens WHERE gid = ?1 AND fp = ?2", params![gid, hub_fp], |r| r.get(0)).optional()?;
            Ok((c, ep, t))
        })?;
        let r = self
            .net
            .send(Request { method: "POST", endpoint: hub_ep, path: "/commit".into(), bearer: token.map(|t| b64(&t)), headers: vec![],
                            body: Some(json!({"group": b64(gid), "commit": b64(&commit)})) })
            .await;
        match r {
            Ok(Reply { status: 200, .. }) => {
                self.with_db(|db| {
                    mls::merge_pending(db, gid)?;
                    // a copy of it that comes back is a duplicate, not a mismatch
                    db.conn.execute("INSERT OR IGNORE INTO seen_wire (gid, h, at) VALUES (?1, ?2, ?3)", params![gid, sha_hex(&commit), now_s() as i64])?;
                    self.issue_token(db, gid)
                })?;
                self.flush().await;
            }
            Ok(Reply { status: 409, body }) => {
                // the hub took another commit first: apply what we missed, and try again next round
                let missing: Vec<Vec<u8>> = body["missing"].as_array().map(|a| a.iter().filter_map(b64v).collect()).unwrap_or_default();
                self.with_db(|db| mls::clear_pending(db, gid))?;
                for m in missing {
                    let _ = self.deliver(gid, &m);
                }
            }
            _ => {
                self.with_db(|db| mls::clear_pending(db, gid))?;
            }
        }
        Ok(())
    }

    pub fn quarantine(&self, gid: &[u8], why: &str) -> Result<(), Error> {
        self.with_db(|db| {
            db.conn.execute("UPDATE groups SET state = 'quarantined', alert = ?2 WHERE gid = ?1", params![gid, why])?;
            db.count("quarantines")?;
            db.log("quarantine", Some(gid), why)?;
            db.conn.execute(
                "INSERT OR REPLACE INTO cards (id, kind, gid, created_at, payload) VALUES (?1, 'quarantined', ?2, ?3, ?4)",
                params![format!("quarantine-{}", b64(gid)), gid, now_s() as i64, json!({"why": why}).to_string()],
            )?;
            Ok(())
        })
    }

    /// Holding replies at their fixed delay, closes at `ask_ttl` (plus jitter), on federation's own clock.
    pub fn timers(&self) -> Result<(), Error> {
        self.with_db(|db| {
            let held: Vec<(Vec<u8>, String)> = {
                let mut s = db.conn.prepare("SELECT gid, id FROM open_asks WHERE held_sent = 0 AND held_at <= ?1")?;
                let r = s.query_map(params![now_ms()], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            for (gid, id) in held {
                let f = Frame { kind: Kind::AskHeld, id: new_id(), re: Some(id.clone()), to: None, at: (now_s() / 60) as i64, body: json!({}), cosig: None };
                self.queue_frame(db, &gid, &f, 0)?;
                db.conn.execute("UPDATE open_asks SET held_sent = 1 WHERE gid = ?1 AND id = ?2", params![gid, id])?;
            }
            let closing: Vec<(Vec<u8>, String, i64)> = {
                let mut s = db.conn.prepare("SELECT gid, id, answered FROM open_asks WHERE close_at <= ?1")?;
                let r = s.query_map(params![now_s() as i64], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            for (gid, id, answered) in closing {
                if answered == 0 {
                    let f = Frame { kind: Kind::AskClosed, id: new_id(), re: Some(id.clone()), to: None, at: (now_s() / 60) as i64, body: json!({}), cosig: None };
                    self.queue_frame(db, &gid, &f, 0)?;
                }
                db.conn.execute("DELETE FROM open_asks WHERE gid = ?1 AND id = ?2", params![gid, id])?;
            }
            // plaintext and metadata retention
            let ttl = self.cfg.ask_ttl_s as i64;
            db.conn.execute("DELETE FROM inbox WHERE received_at < ?1", params![now_s() as i64 - ttl])?;
            db.conn.execute("DELETE FROM outgoing_asks WHERE sent_at < ?1", params![now_s() as i64 - 2 * ttl])?;
            // the seen-sets outlive any retry of what they hold: the sender retries for retry_for_s, asks live ask_ttl
            let keep = (self.cfg.retry_for_s + self.cfg.ask_ttl_s) as i64;
            db.conn.execute("DELETE FROM seen_wire WHERE at < ?1", params![now_s() as i64 - keep])?;
            db.conn.execute("DELETE FROM seen_frames WHERE at < ?1", params![now_s() as i64 - keep])?;
            // desk-core repeats a hand-off for as long as it keeps the answer (peers.py OPEN_KEEP_MS, the same 14 days)
            db.conn.execute("DELETE FROM handed_answers WHERE at < ?1", params![now_s() as i64 - keep])?;
            db.conn.execute("DELETE FROM meta_log WHERE at < ?1", params![now_s() as i64 - 30 * 86400])?;
            db.conn.execute("DELETE FROM invites WHERE expires < ?1", params![now_s() as i64 - 86400])?;
            Ok(())
        })
    }

    pub fn prune_epochs(&self) -> Result<(), Error> {
        for gid in self.groups_where("state = 'active'")? {
            self.with_db(|db| mls::prune_past_epochs(db, &gid))?;
        }
        Ok(())
    }

    // ------------------------------------------------------------------ membership and narrowing (§10.7)

    /// The owner removes a peer: as hub, a Remove commit; as follower, leave the group. The front desk drops the
    /// binding itself, also on the narrowing path, so the peer is ignored while the commit waits.
    pub async fn remove(self: &Arc<Self>, approval: &Value, block: bool) -> Result<Value, Error> {
        let n = self.with_db(|db| {
            let b = self.approved(db, approval, "peer.remove")?;
            let peer = b.get("peer").and_then(Value::as_str).ok_or_else(|| Error::Bad("peer".into()))?.to_owned();
            let block = block || b.get("block").and_then(Value::as_bool).unwrap_or(false);
            let groups: Vec<(Vec<u8>, String, u32)> = {
                let mut s = db.conn.prepare("SELECT g.gid, g.role, m.leaf FROM groups g JOIN members m ON m.gid = g.gid WHERE m.fp = ?1 AND g.state != 'closed'")?;
                let r = s.query_map(params![peer], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            for (gid, role, leaf) in &groups {
                if role == "hub" {
                    let c = mls::hub_remove(db, gid, &[*leaf])?;
                    self.queue_to_members(db, gid, "/deliver", &c, None, "commit")?;
                    // the removed member gets the commit too, so it knows
                    let ep: String = db.conn.query_row("SELECT endpoint FROM peers WHERE fp = ?1", params![peer], |r| r.get(0))?;
                    db.conn.execute(
                        "INSERT INTO outbox (gid, dest, path, body, not_before, next_at, created_at, kind) VALUES (?1, ?2, '/deliver', ?3, ?4, ?4, ?4, 'commit')",
                        params![gid, format!("{peer} {ep}"), json!({"group": b64(gid), "message": b64(&c)}).to_string().into_bytes(), now_s() as i64],
                    )?;
                } else {
                    let prop = mls::leave(db, gid)?;
                    self.queue_to_members(db, gid, "/deliver", &prop, None, "leave")?;
                }
                db.conn.execute("UPDATE groups SET state = 'closed' WHERE gid = ?1 AND role != 'hub'", params![gid])?;
                db.conn.execute("DELETE FROM pending_frames WHERE gid = ?1", params![gid])?;
            }
            db.conn.execute("UPDATE peers SET blocked = ?2, verified = 0 WHERE fp = ?1", params![peer, block as i64])?;
            db.log("peer.removed", None, &peer)?;
            Ok(groups.len())
        })?;
        self.flush().await;
        Ok(json!({"groups": n}))
    }

    // ------------------------------------------------------------------ rejoin after a restore (§10.7, §10.10)

    /// The restored side's owner approved a rejoin of one quarantined group: a fresh leaf, a root statement, and the
    /// request to the hub, which asks its own owner.
    pub async fn rejoin(self: &Arc<Self>, approval: &Value) -> Result<Value, Error> {
        let (gid, req, hub_ep) = self.with_db(|db| {
            let b = self.approved(db, approval, "peer.rejoin")?;
            let gid = b.get("group").and_then(b64v).ok_or_else(|| Error::Bad("group".into()))?;
            let (state, role, hub_fp): (String, String, String) =
                db.conn.query_row("SELECT state, role, hub_fp FROM groups WHERE gid = ?1", params![gid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
            if state != "quarantined" || role != "member" {
                return Err(Error::Refused("only a quarantined member rejoins; a hub regroups".into()));
            }
            let old_leaf: i64 = db.conn.query_row("SELECT leaf FROM members WHERE gid = ?1 AND how = 'self'", params![gid], |r| r.get(0))?;
            let hub_ep: String = db.conn.query_row("SELECT endpoint FROM members WHERE gid = ?1 AND fp = ?2", params![gid, hub_fp], |r| r.get(0))?;
            let kp = mls::key_package(db, self.signer.as_ref(), &gid, Some(approval))?;
            let body = json!({"group": b64(&gid), "old_leaf": old_leaf, "ts": now_ms(), "nonce": b64(&rand::random::<[u8; 16]>())});
            let (statement, sig) = self.signer.statement("rejoin", body, &Value::Null)?;
            db.conn.execute("INSERT OR REPLACE INTO rejoins_asked (gid, asked_at) VALUES (?1, ?2)", params![gid, now_ms()])?;
            db.log("rejoin.asked", Some(&gid), "")?;
            let req = json!({"group": b64(&gid), "statement": statement, "sig": b64(&sig), "key_package": b64(&kp)});
            Ok((gid, req, hub_ep))
        })?;
        let r = self.net.send(Request { method: "POST", endpoint: hub_ep, path: "/rejoin".into(), bearer: None, headers: vec![], body: Some(req) }).await?;
        if r.status != 202 {
            return Err(Error::Refused("the hub did not take the rejoin".into()));
        }
        Ok(json!({"group": b64(&gid), "state": "waiting for the other owner"}))
    }

    /// The hub's side: a typed statement from the member's own root, for the leaf it held; a card for the owner.
    pub fn on_rejoin(&self, v: &Value) -> Result<(), Error> {
        let st = v.get("statement").cloned().ok_or_else(|| Error::Bad("statement".into()))?;
        let sig = v.get("sig").and_then(b64v).ok_or_else(|| Error::Bad("sig".into()))?;
        let gid = st.get("group").and_then(b64v).ok_or_else(|| Error::Bad("group".into()))?;
        let old_leaf = st.get("old_leaf").and_then(Value::as_i64).ok_or_else(|| Error::Bad("old_leaf".into()))?;
        let kp = v.get("key_package").and_then(b64v).ok_or_else(|| Error::Bad("key_package".into()))?;
        if (now_ms() - st.get("ts").and_then(Value::as_i64).unwrap_or(0)).abs() > 600_000 {
            return Err(Error::Refused("stale".into()));
        }
        self.with_db(|db| {
            let role: String = db.conn.query_row("SELECT role FROM groups WHERE gid = ?1", params![gid], |r| r.get(0))?;
            if role != "hub" {
                return Err(Error::NotFound("group".into()));
            }
            let (fp, root): (String, Vec<u8>) =
                db.conn.query_row("SELECT fp, root FROM members WHERE gid = ?1 AND leaf = ?2 AND how != 'self'", params![gid, old_leaf], |r| Ok((r.get(0)?, r.get(1)?)))?;
            let label = labels::statement("rejoin").unwrap();
            if st.get("root").and_then(b64v).as_deref() != Some(&root[..])
                || !ed25519_verify(&root, &labels::with_label(label, &dcbor::encode(&st).map_err(|e| Error::Bad(e.to_string()))?), &sig)
            {
                return Err(Error::Refused("not a statement by that member's root".into()));
            }
            let (_kp, id) = mls::parse_key_package(db, &kp, &gid)?;
            if id.fp() != fp {
                return Err(Error::Refused("the fresh leaf is for another root".into()));
            }
            db.conn.execute(
                "INSERT OR REPLACE INTO cards (id, kind, gid, peer_fp, created_at, payload) VALUES (?1, 'rejoin', ?2, ?3, ?4, ?5)",
                params![format!("rejoin-{}", b64(&gid)), gid, fp, now_s() as i64,
                        json!({"old_leaf": old_leaf, "key_package": b64(&kp)}).to_string()],
            )?;
            db.log("rejoin.received", Some(&gid), &fp)?;
            Ok(())
        })
    }

    /// The hub's owner accepted ("Dana's Suslik was restored and asks to rejoin; check with Dana"): swap the old leaf
    /// for the fresh one in one commit, and send the Welcome with a statement from this root.
    pub async fn accept_rejoin(self: &Arc<Self>, approval: &Value) -> Result<Value, Error> {
        let (ep, body) = self.with_db(|db| {
            let b = self.approved(db, approval, "peer.add")?;
            let gid = b.get("group").and_then(b64v).ok_or_else(|| Error::Bad("group".into()))?;
            let peer = b.get("peer").and_then(Value::as_str).ok_or_else(|| Error::Bad("peer".into()))?.to_owned();
            let card: Option<(String, String)> = db
                .conn
                .query_row("SELECT peer_fp, payload FROM cards WHERE id = ?1 AND state = 'open'", params![format!("rejoin-{}", b64(&gid))], |r| Ok((r.get(0)?, r.get(1)?)))
                .optional()?;
            let Some((fp, payload)) = card else { return Err(Error::NotFound("no rejoin waiting for that group".into())) };
            if fp != peer {
                return Err(Error::Refused("the owner approved another Suslik".into()));
            }
            let p: Value = serde_json::from_str(&payload).map_err(|e| Error::Store(e.to_string()))?;
            let kp = b64v(&p["key_package"]).unwrap_or_default();
            let (kp, id) = mls::parse_key_package(db, &kp, &gid)?;
            let (commit, welcome, _leaf) = mls::hub_swap(db, &gid, p["old_leaf"].as_u64().unwrap_or(0) as u32, kp, &id)?;
            self.queue_to_members(db, &gid, "/deliver", &commit, Some(&fp), "commit")?;
            let tok: [u8; 32] = rand::random();
            let (epoch, _) = mls::epoch_auth(db, &gid)?;
            db.conn.execute("INSERT INTO my_tokens (gid, token_hash, epoch) VALUES (?1, ?2, ?3)", params![gid, sha_hex(&tok), epoch as i64])?;
            let (st, sig) = self.signer.statement(
                "welcome",
                json!({"group": b64(&gid), "peer": fp, "ts": now_ms(), "nonce": b64(&rand::random::<[u8; 16]>())}),
                approval,
            )?;
            db.conn.execute("UPDATE cards SET state = 'done' WHERE id = ?1", params![format!("rejoin-{}", b64(&gid))])?;
            db.count("rejoins")?;
            Ok((id.endpoint.clone(), json!({"group": b64(&gid), "welcome": b64(&welcome), "token": b64(&tok), "statement": st, "sig": b64(&sig)})))
        })?;
        let r = self.net.send(Request { method: "POST", endpoint: ep, path: "/welcome".into(), bearer: None, headers: vec![], body: Some(body) }).await?;
        self.flush().await;
        Ok(json!({"delivered": r.status == 202}))
    }

    /// A Welcome for a group this Suslik is quarantined in and its owner asked to rejoin (peer.rejoin), from that
    /// group's hub: the rejoin completes. Any other Welcome, a new group's included, is refused with no card (accepting
    /// one is phase 4b's `accept_welcome`): nobody can pull this Suslik into a group.
    pub fn on_welcome(&self, v: &Value) -> Result<(), Error> {
        let st = v.get("statement").cloned().ok_or_else(|| Error::Bad("statement".into()))?;
        let sig = v.get("sig").and_then(b64v).ok_or_else(|| Error::Bad("sig".into()))?;
        let gid = st.get("group").and_then(b64v).ok_or_else(|| Error::Bad("group".into()))?;
        let welcome = v.get("welcome").and_then(b64v).ok_or_else(|| Error::Bad("welcome".into()))?;
        let token = v.get("token").and_then(b64v).filter(|t| t.len() == 32).ok_or_else(|| Error::Bad("token".into()))?;
        if (now_ms() - st.get("ts").and_then(Value::as_i64).unwrap_or(0)).abs() > 600_000 || st.get("peer").and_then(Value::as_str) != Some(self.fp.as_str()) {
            return Err(Error::Refused("stale or for another Suslik".into()));
        }
        self.with_db(|db| {
            let row: Option<(String, String, String)> =
                db.conn.query_row("SELECT state, role, hub_fp FROM groups WHERE gid = ?1", params![gid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?))).optional()?;
            let Some((state, role, hub_fp)) = row else { return Err(Error::NotFound("group".into())) };
            if state != "quarantined" || role != "member" {
                return Err(Error::Refused("not waiting for a rejoin".into()));
            }
            let asked: Option<i64> = db.conn.query_row("SELECT asked_at FROM rejoins_asked WHERE gid = ?1", params![gid], |r| r.get(0)).optional()?;
            if asked.is_none() {
                return Err(Error::Refused("this Suslik's owner did not ask to rejoin that group".into()));
            }
            let root: Vec<u8> = db.conn.query_row("SELECT root FROM peers WHERE fp = ?1 AND blocked = 0", params![hub_fp], |r| r.get(0))?;
            let label = labels::statement("welcome").unwrap();
            if st.get("root").and_then(b64v).as_deref() != Some(&root[..])
                || !ed25519_verify(&root, &labels::with_label(label, &dcbor::encode(&st).map_err(|e| Error::Bad(e.to_string()))?), &sig)
            {
                return Err(Error::Refused("not a statement by the hub's root".into()));
            }
            let person: Option<String> = db.conn.query_row("SELECT person FROM groups WHERE gid = ?1", params![gid], |r| r.get(0))?;
            mls::delete_group(db, &gid)?;
            db.conn.execute("DELETE FROM groups WHERE gid = ?1", params![gid])?;
            db.conn.execute("DELETE FROM members WHERE gid = ?1", params![gid])?;
            mls::join(db, &welcome, &gid, &hub_fp, person.as_deref())?;
            db.conn.execute("INSERT OR REPLACE INTO peer_tokens (gid, fp, token) VALUES (?1, ?2, ?3)", params![gid, hub_fp, token])?;
            db.conn.execute("UPDATE cards SET state = 'done' WHERE id = ?1", params![format!("quarantine-{}", b64(&gid))])?;
            db.conn.execute("DELETE FROM rejoins_asked WHERE gid = ?1", params![gid])?;
            db.log("rejoined", Some(&gid), "")?;
            db.count("rejoins")?;
            self.issue_token(db, &gid)
        })
    }

    // ------------------------------------------------------------------ mismatch notices (§10.10 "Peers detect")

    /// A message this side cannot process: tell the group's other members, signed with this side's leaf key, the
    /// epoch it is at. A member behind it learns it was restored and rejoins.
    pub fn mismatch_notice(&self, gid: &[u8]) -> Result<(), Error> {
        self.with_db(|db| {
            let (epoch, _) = mls::epoch_auth(db, gid)?;
            let (body, sig) = mls::leaf_sign(db, gid, &json!({"kind": "epoch_mismatch", "group": b64(gid), "epoch": epoch, "ts": now_ms(),
                                                              "nonce": b64(&rand::random::<[u8; 16]>())}))?;
            let m: Vec<(String, String)> = {
                let mut s = db.conn.prepare("SELECT fp, endpoint FROM members WHERE gid = ?1 AND how != 'self'")?;
                let r = s.query_map(params![gid], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<Vec<_>, _>>()?;
                r
            };
            for (fp, ep) in m {
                db.conn.execute(
                    "INSERT INTO outbox (gid, dest, path, body, not_before, next_at, created_at, kind) VALUES (?1, ?2, '/notice', ?3, ?4, ?4, ?4, 'notice')",
                    params![gid, format!("{fp} {ep}"), json!({"signed": body, "sig": b64(&sig)}).to_string().into_bytes(), now_s() as i64],
                )?;
            }
            Ok(())
        })
    }

    pub fn on_notice(&self, v: &Value) -> Result<(), Error> {
        let signed = v.get("signed").cloned().ok_or_else(|| Error::Bad("signed".into()))?;
        let sig = v.get("sig").and_then(b64v).ok_or_else(|| Error::Bad("sig".into()))?;
        if v.get("kind").and_then(Value::as_str) == Some("revoked") {
            return self.on_revocation(&signed, &sig);
        }
        let gid = signed.get("group").and_then(b64v).ok_or_else(|| Error::Bad("group".into()))?;
        if signed.get("kind").and_then(Value::as_str) != Some("epoch_mismatch") || (now_ms() - signed.get("ts").and_then(Value::as_i64).unwrap_or(0)).abs() > 600_000 {
            return Err(Error::Refused("notice".into()));
        }
        let behind = {
            let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
            mls::leaf_verify(&db, &gid, &signed, &sig)?;
            let (mine, _) = mls::epoch_auth(&db, &gid)?;
            signed.get("epoch").and_then(Value::as_u64).unwrap_or(0) >= mine
        };
        if behind {
            self.quarantine(&gid, "a member could not process this side's messages")?;
        }
        Ok(())
    }

    /// A peer's pre-signed revocation (CIRCLES.md §10.7), from anyone: only the holder of that root could have signed
    /// it, so it needs no other check. Every group with that root closes, the peer is blocked, the owner gets a card.
    /// A successor is never taken from it: the owners pair again. An unknown root is the uniform 404.
    pub fn on_revocation(&self, signed: &Value, sig: &[u8]) -> Result<(), Error> {
        let o = signed.as_object().ok_or_else(|| Error::Bad("signed".into()))?;
        let root: [u8; 32] = o.get("root").and_then(b64v).and_then(|r| r.try_into().ok()).ok_or_else(|| Error::Bad("root".into()))?;
        let fp = root_fingerprint(&root);
        let shape = o.len() == 5 && o.get("v") == Some(&json!(1)) && o.get("kind") == Some(&json!("revoked"))
            && o.get("fp").and_then(Value::as_str) == Some(fp.as_str()) && o.get("ts").is_some_and(Value::is_i64);
        let bytes = dcbor::encode(signed).map_err(|e| Error::Bad(e.to_string()))?;
        let sig: [u8; 64] = sig.try_into().map_err(|_| Error::Bad("sig".into()))?;
        if !shape || !ed25519_verify(&root, &suslik_fedproto::labels::with_label(suslik_fedproto::labels::REVOCATION, &bytes), &sig) {
            return Err(Error::Refused("revocation".into()));
        }
        self.with_db(|db| {
            let known: Option<Vec<u8>> = db.conn.query_row("SELECT root FROM peers WHERE fp = ?1", params![fp], |r| r.get(0)).optional()?;
            if known.as_deref() != Some(&root[..]) {
                return Err(Error::NotFound("peer".into()));
            }
            let n = db.conn.execute(
                "UPDATE groups SET state = 'closed', alert = 'peer root revoked' WHERE state != 'closed'
                 AND gid IN (SELECT gid FROM members WHERE fp = ?1)",
                params![fp],
            )?;
            db.conn.execute("UPDATE peers SET blocked = 1 WHERE fp = ?1", params![fp])?;
            db.conn.execute("DELETE FROM pending_frames WHERE gid IN (SELECT gid FROM members WHERE fp = ?1)", params![fp])?;
            db.conn.execute(
                "INSERT OR IGNORE INTO cards (id, kind, peer_fp, created_at, payload) VALUES (?1, 'revoked', ?2, ?3, ?4)",
                params![format!("revoked-{fp}"), fp, now_s() as i64, json!({"peer": fp, "groups": n}).to_string()],
            )?;
            db.count("revocations")?;
            db.log("peer.revoked", None, &fp)?;
            Ok(())
        })
    }

    pub fn cards(&self) -> Result<Value, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare("SELECT id, kind, gid, peer_fp, created_at, payload FROM cards WHERE state = 'open' ORDER BY created_at")?;
        let r = s
            .query_map([], |r| {
                Ok(json!({"id": r.get::<_, String>(0)?, "kind": r.get::<_, String>(1)?, "group": r.get::<_, Option<Vec<u8>>>(2)?.map(|g| b64(&g)),
                          "peer": r.get::<_, Option<String>>(3)?, "at": r.get::<_, i64>(4)?,
                          "data": serde_json::from_str::<Value>(&r.get::<_, String>(5)?).unwrap_or(Value::Null)}))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(json!({"cards": r}))
    }

    pub fn dismiss_card(&self, id: &str) -> Result<(), Error> {
        self.with_db(|db| {
            db.conn.execute("UPDATE cards SET state = 'done' WHERE id = ?1", params![id])?;
            Ok(())
        })
    }

    pub fn status(&self) -> Result<Value, Error> {
        let db = self.db.lock().map_err(|_| Error::Store("poisoned".into()))?;
        let mut s = db.conn.prepare("SELECT state, COUNT(*) FROM groups GROUP BY state")?;
        let groups: serde_json::Map<String, Value> =
            s.query_map([], |r| Ok((r.get::<_, String>(0)?, json!(r.get::<_, i64>(1)?))))?.collect::<Result<_, _>>()?;
        let mut s = db.conn.prepare("SELECT name, n FROM counters")?;
        let counters: serde_json::Map<String, Value> =
            s.query_map([], |r| Ok((r.get::<_, String>(0)?, json!(r.get::<_, i64>(1)?))))?.collect::<Result<_, _>>()?;
        let outbox: i64 = db.conn.query_row("SELECT COUNT(*) FROM outbox", [], |r| r.get(0))?;
        Ok(json!({"fp": self.fp, "endpoint": self.cfg.endpoint, "suite": suslik_fedproto::SUITE_NAME, "groups": groups,
                  "counters": counters, "outbox": outbox}))
    }
}

/// One outbox row as `flush` reads it: id, group, destination ("fp endpoint"), path, body, attempts, created_at.
type OutboxRow = (i64, Option<Vec<u8>>, String, String, Vec<u8>, i64, i64);

fn b64v_ref(v: &Value) -> Option<Vec<u8>> {
    b64v(v)
}
