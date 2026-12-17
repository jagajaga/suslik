// SPDX-License-Identifier: AGPL-3.0-only
//! Two Susliks in one test process: each with its own chains (a desk-core stand-in), its own fed-signer and its
//! own two MLS files.
#![allow(dead_code)]

use federation::signer_client::Call;
use federation::Error;
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::Mutex;
use suslik_fedproto::chains::testchains::Writer;

pub struct LocalSigner(pub Mutex<fed_signer::Signer>);

impl Call for LocalSigner {
    fn call(&self, req: Value) -> Result<Value, Error> {
        self.0.lock().unwrap().handle(&req).map_err(|e| Error::Signer(e.0))
    }
}

pub struct Side {
    pub name: &'static str,
    pub dir: PathBuf,
    pub chains: Writer,
    pub signer: LocalSigner,
    pub fp: String,
    pub endpoint: String,
}

impl Side {
    pub fn new(name: &'static str) -> Self {
        let dc = suslik_fedproto::crypto::testkeys::approver(50);
        let dir = std::env::temp_dir().join(format!("fed-{name}-{}", rand::random::<u64>()));
        let endpoint = format!("https://fed.{name}.example/federation/v1");
        let mut chains = Writer::new_with_components(
            &dir.join("circles"),
            json!({"draft-check": suslik_fedproto::crypto::b64(&suslik_fedproto::crypto::testkeys::sec1(&dc))}),
        );
        let s = fed_signer::Signer::open(fed_signer::Config {
            key_dir: dir.join("signer"),
            circles_dir: dir.join("circles"),
            endpoint: endpoint.clone(),
            sealed_dir: None,
        })
        .unwrap();
        let fp = s.fp();
        chains.append("askers", "root.pin", &fp, json!({}));
        // first start: the readers find no marks, then the owner's app accepts the heads
        let _ = suslik_fedproto::chains::load(&dir.join("circles"), "federation");
        let _ = suslik_fedproto::chains::load_marked(&dir.join("circles"), Some(&dir.join("signer/marks")), "fed-signer");
        std::thread::sleep(std::time::Duration::from_millis(3));
        chains.accept_heads();
        Self { name, dir, chains, signer: LocalSigner(Mutex::new(s)), fp, endpoint }
    }

    pub fn db(&self) -> federation::store::Db {
        federation::store::Db::open(&self.dir.join("mls-durable"), &self.dir.join("mls-secrets")).unwrap()
    }

    /// The owner binds the other Suslik to a person (asker.peer in the askers chain).
    pub fn bind(&mut self, other_fp: &str, person: &str) {
        self.chains.append("askers", "asker.peer", &format!("as_{person}"), json!({"person": person, "root": other_fp}));
    }
}

// ---------------------------------------------------------------------------------------------------- the network

use axum::Router;
use federation::transport::{BoxFut, Reply, Request, Transport};
use std::collections::HashMap;
use std::sync::{Arc, RwLock};
use tower::ServiceExt;

/// One request as sent: (endpoint, path, bearer, body).
pub type Sent = (String, String, Option<String>, Option<Value>);

/// Every Suslik's public router, by endpoint: requests go straight in, as through desk-egress and public-edge.
#[derive(Default)]
pub struct Net {
    pub routers: RwLock<HashMap<String, Router>>,
    /// endpoints that are "down"
    pub down: RwLock<std::collections::HashSet<String>>,
    pub log: Mutex<Vec<(String, String, u16, usize)>>,
    /// every request as sent: (endpoint, path, bearer, body)
    pub sent: Mutex<Vec<Sent>>,
    /// how long each request takes on the wire, in milliseconds (0: no time at all)
    pub latency_ms: std::sync::atomic::AtomicU64,
    /// how many of the next replies the network loses after the receiver has handled the request
    pub lose_replies: std::sync::atomic::AtomicU64,
}

impl Transport for Net {
    fn send(&self, req: Request) -> BoxFut<'_, Result<Reply, Error>> {
        Box::pin(async move {
            if self.down.read().unwrap().contains(&req.endpoint) {
                return Err(Error::Net("down".into()));
            }
            self.sent.lock().unwrap().push((req.endpoint.clone(), req.path.clone(), req.bearer.clone(), req.body.clone()));
            let latency = self.latency_ms.load(std::sync::atomic::Ordering::SeqCst);
            if latency > 0 {
                tokio::time::sleep(std::time::Duration::from_millis(latency)).await;
            }
            let r = self.routers.read().unwrap().get(&req.endpoint).cloned().ok_or_else(|| Error::Net("no such host".into()))?;
            let base = req.endpoint.strip_prefix("https://").unwrap();
            let host_path = base.split_once('/').map(|(_, p)| format!("/{p}")).unwrap();
            let mut b = axum::http::Request::builder().method(req.method).uri(format!("{host_path}{}", req.path));
            if let Some(t) = &req.bearer {
                b = b.header("authorization", format!("Bearer {t}"));
            }
            for (k, v) in &req.headers {
                b = b.header(k, v);
            }
            let body = req.body.map(|v| v.to_string()).unwrap_or_default();
            let resp = r.oneshot(b.body(axum::body::Body::from(body)).unwrap()).await.unwrap();
            let status = resp.status().as_u16();
            let bytes = http_body_util::BodyExt::collect(resp.into_body()).await.unwrap().to_bytes();
            self.log.lock().unwrap().push((req.endpoint.clone(), req.path.clone(), status, bytes.len()));
            let lose = &self.lose_replies;
            // take one from the count, if any is left (a compare-exchange loop: fetch_update is deprecated)
            let mut n = lose.load(std::sync::atomic::Ordering::SeqCst);
            let lost = loop {
                if n == 0 {
                    break false;
                }
                match lose.compare_exchange(n, n - 1, std::sync::atomic::Ordering::SeqCst, std::sync::atomic::Ordering::SeqCst) {
                    Ok(_) => break true,
                    Err(now) => n = now,
                }
            };
            if lost {
                return Err(Error::Net("reply lost".into()));
            }
            let body = if bytes.iter().all(|c| c.is_ascii_whitespace()) { Value::Null } else { serde_json::from_slice(&bytes).unwrap() };
            Ok(Reply { status, body })
        })
    }
}

pub struct Node {
    pub side: Side,
    pub fed: Arc<federation::service::Fed>,
}

pub fn config(side: &Side) -> federation::service::Config {
    let mut c = federation::service::Config::new(&side.endpoint, side.dir.join("circles"), side.dir.join("tip/tip.json"));
    c.held_ms = (0, 0);
    c.slot_s = 0;
    c.slot_min_s = 0;
    c
}

pub fn node(net: &Arc<Net>, side: Side) -> Node {
    let db = side.db();
    let cfg = config(&side);
    let signer: Arc<dyn federation::mls::RootSigner> = Arc::new(LocalSigner(Mutex::new(
        fed_signer::Signer::open(fed_signer::Config { key_dir: side.dir.join("signer"), circles_dir: side.dir.join("circles"), endpoint: side.endpoint.clone(), sealed_dir: None }).unwrap(),
    )));
    let fed = federation::service::Fed::new(cfg, db, signer, net.clone()).unwrap();
    net.routers.write().unwrap().insert(side.endpoint.clone(), federation::api::public(fed.clone()));
    Node { side, fed }
}

impl Node {
    /// Restart this Suslik's federation on the files it has now (as after a reboot or a restore).
    pub fn restart(&mut self, net: &Arc<Net>) {
        let signer: Arc<dyn federation::mls::RootSigner> = Arc::new(LocalSigner(Mutex::new(
            fed_signer::Signer::open(fed_signer::Config { key_dir: self.side.dir.join("signer"), circles_dir: self.side.dir.join("circles"), endpoint: self.side.endpoint.clone(), sealed_dir: None }).unwrap(),
        )));
        self.fed = federation::service::Fed::new(config(&self.side), self.side.db(), signer, net.clone()).unwrap();
        net.routers.write().unwrap().insert(self.side.endpoint.clone(), federation::api::public(self.fed.clone()));
    }
}

/// A pairs with B: A's owner invites, B's owner accepts; each binds the other to a person.
pub async fn pair(a: &mut Node, b: &mut Node) -> Vec<u8> {
    let inv = a.side.chains.approval("changes", "peer.invite", "pr_b", json!({"person": "pr_b"}));
    let r = a.fed.invite(&inv).unwrap();
    let code = r["code"].as_str().unwrap().to_owned();
    let acc = b.side.chains.approval("changes", "peer.accept", "pr_a",
        json!({"group": r["payload"]["group"], "fp": r["payload"]["fp"], "person": "pr_a"}));
    let out = b.fed.accept(&acc, &code).await.unwrap();
    assert_eq!(out["peer"], json!(a.side.fp));
    let (afp, bfp) = (a.side.fp.clone(), b.side.fp.clone());
    a.side.bind(&bfp, "pr_b");
    b.side.bind(&afp, "pr_a");
    a.fed.flush().await;
    b.fed.flush().await;
    suslik_fedproto::crypto::unb64(r["payload"]["group"].as_str().unwrap()).unwrap()
}

pub fn ask_approval(n: &mut Node, peer: &str, body: &Value) -> Value {
    let sha = hex::encode(suslik_fedproto::crypto::h(&[&suslik_fedproto::dcbor::encode(body).unwrap()]));
    n.side.chains.approval("changes", "peer.ask", "pr_x", json!({"peer": peer, "type": "ask", "body_sha256": sha}))
}

/// The owner's decision for an owner-written answer, as desk-core's outbound item carries it, with draft-check's
/// verdict: the `decision` and `verdict` fields of a `send`.
pub fn answer_decision(n: &mut Node, ask_frame: &Value, answer_body: &Value, person: &str) -> (Value, Value) {
    use suslik_fedproto::crypto::{b64, h, testkeys};
    use suslik_fedproto::dcbor;
    let body_sha = hex::encode(h(&[&dcbor::encode(answer_body).unwrap()]));
    let ask_sha = hex::encode(h(&[&dcbor::encode(ask_frame).unwrap()]));
    let vobj = json!({"v": 1, "k": "verdict", "body_sha256": body_sha, "class": "proceed", "detail": "", "at": 1});
    let venc = dcbor::encode(&vobj).unwrap();
    let mut vmsg = b"suslik-draft-check-verdict-v1".to_vec();
    vmsg.extend_from_slice(&h(&[&venc]));
    let verdict = json!({"obj": vobj, "sig": b64(&testkeys::sign(&testkeys::approver(50), &vmsg)), "by": "draft-check"});
    // as desk-core's card names the recipient (feat/circles-core): the asker and person bound to the peer's root
    let to = json!({"channel": "group", "asker": format!("as_{person}"), "person": person});
    let page = json!({"t": "decision.page", "salt": b64(&[1; 16]), "ask": ask_frame["id"], "ask_sha256": ask_sha, "body_sha256": body_sha,
                      "to": to, "heads_approvers": n.side.chains.heads["approvers"]});
    let sender = json!({"t": "decision.sender", "salt": b64(&[2; 16]), "ask": ask_frame["id"], "ask_sha256": ask_sha, "do": "send",
                        "kind": "owner", "card_sha256": "00".repeat(32), "to": to, "body_sha256": body_sha,
                        "preview_sha256": body_sha, "page_leaf": hex::encode(suslik_fedproto::approval::leaf_hash(&page).unwrap()),
                        "body": answer_body, "check": hex::encode(h(&[&venc]))});
    // one card's decision (asks.decide1): page leaf 0, sender leaf 1
    let w = n.side.chains.sign_leaves("asks.decide1", &[page, sender]);
    // desk-core's outbound item also carries C, the envelope's commitment
    let c = hex::encode(suslik_fedproto::approval::commitment(w["env"].as_object().unwrap()).unwrap());
    (json!({"C": c, "env": w["env"], "sender": w["leaves"][1], "page": w["leaves"][0], "sig": w["sig"]}), verdict)
}

pub fn inbox(n: &Node) -> Vec<Value> {
    n.fed.receive(0).unwrap()["items"].as_array().unwrap().clone()
}

pub fn counter(n: &Node, name: &str) -> i64 {
    n.fed.status().unwrap()["counters"][name].as_i64().unwrap_or(0)
}

/// Send B's owner-approved ask to A and deliver it.
pub async fn ask(b: &mut Node, a: &Node, text: &str) -> Value {
    let body = json!({"text": text, "owner_only": false});
    let ap = ask_approval(b, &a.side.fp.clone(), &body);
    let r = b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).unwrap();
    b.fed.flush().await;
    r
}

/// Copy a directory tree (a backup, or a disk image).
pub fn copy_dir(from: &std::path::Path, to: &std::path::Path) {
    let _ = std::fs::remove_dir_all(to);
    std::fs::create_dir_all(to).unwrap();
    for e in std::fs::read_dir(from).unwrap() {
        let e = e.unwrap();
        let t = to.join(e.file_name());
        if e.file_type().unwrap().is_dir() { copy_dir(&e.path(), &t) } else { std::fs::copy(e.path(), t).unwrap(); }
    }
}

/// Make every group of this Suslik due for its periodic Update, and run it.
pub async fn force_update(n: &Node) {
    { let db = n.fed.db.lock().unwrap(); db.conn.execute("UPDATE groups SET last_update_at = 0", []).unwrap(); }
    n.fed.updates().await.unwrap();
    n.fed.flush().await;
}
