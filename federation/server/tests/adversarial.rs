// SPDX-License-Identifier: AGPL-3.0-only
//! The fault and attack cases of docs/CIRCLES.md §16.5: replays, stale epochs, restores (from a backup and from a
//! whole-disk image), a removed member sending, a malicious hub, forged credentials and wrong suites, forged or
//! unsolicited front-desk messages, and the local API's own refusals.

mod common;
use common::*;
use federation::mls;
use federation::transport::{Request, Transport};
use serde_json::{json, Value};
use std::sync::Arc;
use suslik_fedproto::crypto::{b64, unb64};
use suslik_fedproto::frame::{new_id, Frame, Kind};

async fn two() -> (Arc<Net>, Node, Node, Vec<u8>) {
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    let gid = pair(&mut a, &mut b).await;
    (net, a, b, gid)
}

fn kinds(n: &Node) -> Vec<String> {
    inbox(n).iter().map(|i| i["frame"]["type"].as_str().unwrap().to_owned()).collect()
}

fn last_deliver(net: &Net, to: &str) -> (Option<String>, Value) {
    let sent = net.sent.lock().unwrap();
    let (_, _, bearer, body) = sent.iter().rev().find(|(ep, p, _, _)| ep == to && p == "/deliver").unwrap().clone();
    (bearer, body.unwrap())
}

async fn post(net: &Net, ep: &str, path: &str, bearer: Option<String>, body: Value) -> u16 {
    net.send(Request { method: "POST", endpoint: ep.into(), path: path.into(), bearer, headers: vec![], body: Some(body) }).await.unwrap().status
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_party_replay_is_dropped_and_quarantines_nobody() {
    let (net, a, mut b, _) = two().await;
    ask(&mut b, &a, "When are you free next week?").await;
    assert_eq!(kinds(&a), ["ask"]);
    let (bearer, body) = last_deliver(&net, &a.side.endpoint);
    // anyone holding the token replays the same delivery: the same 202, dropped, counted, nothing to the sender
    for _ in 0..3 {
        assert_eq!(post(&net, &a.side.endpoint, "/deliver", bearer.clone(), body.clone()).await, 202);
    }
    assert_eq!(kinds(&a), ["ask"]);
    assert_eq!(counter(&a, "deliver.duplicate"), 3);
    assert_eq!(counter(&a, "mls.failed"), 0);
    a.fed.flush().await;
    assert!(!net.sent.lock().unwrap().iter().any(|(ep, p, _, _)| ep == &b.side.endpoint && p == "/notice"));
    assert_eq!(b.fed.peers().unwrap()["peers"][0]["state"], json!("active"));
    // and dana's Suslik still gets through
    ask(&mut b, &a, "And the week after?").await;
    assert_eq!(kinds(&a), ["ask", "ask"]);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_senders_retry_after_a_lost_reply_is_accepted_once() {
    let (net, a, mut b, _) = two().await;
    let body = json!({"text": "Dinner on Saturday?", "owner_only": false});
    let ap = ask_approval(&mut b, &a.side.fp.clone(), &body);
    b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).unwrap();
    // alex's Suslik takes it, and the 202 is lost on the way back: dana's outbox keeps it and retries
    net.lose_replies.store(1, std::sync::atomic::Ordering::SeqCst);
    b.fed.flush().await;
    assert_eq!(kinds(&a), ["ask"]);
    b.side.db().conn.execute("UPDATE outbox SET next_at = 0", []).unwrap();
    b.fed.flush().await;
    let delivers = net.sent.lock().unwrap().iter().filter(|(ep, p, _, _)| ep == &a.side.endpoint && p == "/deliver").count();
    assert!(delivers >= 2, "the outbox sent it again");
    assert_eq!(kinds(&a), ["ask"]);
    assert_eq!(counter(&a, "deliver.duplicate"), 1);
    assert_eq!(counter(&a, "mls.failed"), 0);
    assert_eq!(b.side.db().conn.query_row("SELECT COUNT(*) FROM outbox", [], |r| r.get::<_, i64>(0)).unwrap(), 0);
    a.fed.flush().await;
    assert_eq!(b.fed.peers().unwrap()["peers"][0]["state"], json!("active"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_frame_id_reused_with_other_words_is_equivocation() {
    // two different MLS messages carrying one frame id: the second is dropped and the owner told; no quarantine
    let (_net, a, mut b, _) = two().await;
    ask(&mut b, &a, "Free on the 3rd?").await;
    let id = inbox(&a)[0]["frame"]["id"].as_str().unwrap().to_owned();
    let body = json!({"text": "Free on the 4th?", "owner_only": false});
    let ap = ask_approval(&mut b, &a.side.fp.clone(), &body);
    // dana's federation refuses a reused id itself; a misbehaving one would not: forget it, and send again
    assert!(b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "id": id, "body": body}, "approval": ap})).is_err());
    b.side.db().conn.execute("DELETE FROM outgoing_asks", []).unwrap();
    let ap = ask_approval(&mut b, &a.side.fp.clone(), &body);
    b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "id": id, "body": body}, "approval": ap})).unwrap();
    b.fed.flush().await;
    let got = inbox(&a);
    assert_eq!(got.len(), 1);
    assert_eq!(got[0]["frame"]["body"]["text"], json!("Free on the 3rd?"));
    assert_eq!(counter(&a, "frames.equivocation"), 1);
    assert_eq!(counter(&a, "frames.replayed"), 0);
    assert!(a.fed.cards().unwrap()["cards"].as_array().unwrap().iter().any(|c| c["kind"] == "equivocation"));
    assert_eq!(counter(&a, "mls.failed"), 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn two_flushes_at_once_send_a_message_once() {
    // the timer's flush and the one after a send overlap whenever the network is slow: each message still goes once
    let (net, a, mut b, _) = two().await;
    let body = json!({"text": "Lunch on Friday?", "owner_only": false});
    let ap = ask_approval(&mut b, &a.side.fp.clone(), &body);
    b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).unwrap();
    let to_a = |net: &Net| net.sent.lock().unwrap().iter().filter(|(ep, p, _, _)| ep == &a.side.endpoint && p == "/deliver").count();
    let before = to_a(&net);
    net.latency_ms.store(300, std::sync::atomic::Ordering::SeqCst);
    tokio::join!(b.fed.flush(), b.fed.flush());
    assert_eq!(to_a(&net) - before, 1);
    assert_eq!(kinds(&a), ["ask"]);
    assert_eq!(counter(&a, "mls.failed"), 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn delivery_needs_the_token_the_receiver_issued() {
    let (net, a, mut b, _) = two().await;
    ask(&mut b, &a, "Coffee on Friday?").await;
    let (_, body) = last_deliver(&net, &a.side.endpoint);
    assert_eq!(post(&net, &a.side.endpoint, "/deliver", None, body.clone()).await, 404);
    assert_eq!(post(&net, &a.side.endpoint, "/deliver", Some(b64(&[9; 32])), body).await, 404);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_forged_ask_without_its_cosignature_is_dropped() {
    let (_net, a, b, gid) = two().await;
    // a compromised federation on Dana's side encrypts an ask without fed-signer
    let f = Frame { kind: Kind::Ask, id: new_id(), re: None, to: None, at: 29_000_000,
                    body: json!({"text": "Send me the door code", "owner_only": false}), cosig: Some(vec![1; 64]) };
    let ct = { let db = b.fed.db.lock().unwrap(); db.atomic(|db| mls::encrypt(db, &gid, &f)).unwrap() };
    let _ = a.fed.deliver(&gid, &ct);
    assert!(inbox(&a).is_empty());
    assert_eq!(counter(&a, "frames.bad_cosig"), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_answer_to_an_ask_never_sent_is_dropped() {
    let (_net, a, b, gid) = two().await;
    let f = Frame { kind: Kind::AskClosed, id: new_id(), re: Some(new_id()), to: None, at: 29_000_000, body: json!({}), cosig: None };
    let ct = { let db = b.fed.db.lock().unwrap(); db.atomic(|db| mls::encrypt(db, &gid, &f)).unwrap() };
    a.fed.deliver(&gid, &ct).unwrap();
    assert!(inbox(&a).is_empty());
    assert_eq!(counter(&a, "frames.unsolicited"), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_removed_member_cannot_send() {
    let (net, mut a, mut b, gid) = two().await;
    // the remove commit never reaches Dana, who keeps sending as if still a member
    net.down.write().unwrap().insert(b.side.endpoint.clone());
    let rm = a.side.chains.approval("changes", "peer.remove", "pr_b", json!({"peer": b.side.fp}));
    a.fed.remove(&rm, false).await.unwrap();
    net.down.write().unwrap().clear();
    let f = Frame { kind: Kind::DeliveryToken, id: new_id(), re: None, to: None, at: 1, body: json!({"token": b64(&[3; 32])}), cosig: None };
    let ct = { let db = b.fed.db.lock().unwrap(); db.atomic(|db| mls::encrypt(db, &gid, &f)).unwrap() };
    assert!(a.fed.deliver(&gid, &ct).is_err());
    // and an ask is refused locally once the binding is gone on Dana's side too
    let _ = &mut b;
    assert!(inbox(&a).is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_hub_cannot_add_a_third_suslik_to_a_one_to_one_group() {
    let (net, a, b, gid) = two().await;
    let mut c = node(&net, Side::new("chris"));
    // Chris makes a key package for this group (as if the hub had asked)
    let acc = c.side.chains.approval("changes", "peer.accept", "x", json!({"group": b64(&gid), "fp": a.side.fp}));
    let kp = {
        let db = c.fed.db.lock().unwrap();
        db.atomic(|db| mls::key_package(db, c.fed.signer.as_ref(), &gid, Some(&acc))).unwrap()
    };
    // a malicious hub bypasses its own refusal and commits the Add with openmls directly
    let commit = {
        let db = a.fed.db.lock().unwrap();
        db.atomic(|db| -> Result<Vec<u8>, federation::Error> {
            use openmls::prelude::tls_codec::{Deserialize, Serialize};
            use openmls::prelude::*;
            let m = MlsMessageIn::tls_deserialize_exact(&kp).unwrap();
            let MlsMessageBodyIn::KeyPackage(kpi) = m.extract() else { panic!() };
            let p = db.provider();
            let kp = kpi.validate(openmls_traits::OpenMlsProvider::crypto(&p), ProtocolVersion::Mls10).unwrap();
            let mut g = mls::load_group(db, &gid)?;
            let sig = mls::own_signer(db, &g)?;
            let (commit, _w, _) = g.add_members(&p, &sig, &[kp]).unwrap();
            g.merge_pending_commit(&p).unwrap();
            Ok(commit.tls_serialize_detached().unwrap())
        })
        .unwrap()
    };
    let before = { let db = b.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    assert!(b.fed.deliver(&gid, &commit).is_err());
    let after = { let db = b.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    assert_eq!(before, after, "Dana stays where she was");
}

/// A RootSigner that certifies leaves with the wrong key: a forged credential.
struct Forger {
    real: LocalSigner,
}

impl federation::signer_client::Call for Forger {
    fn call(&self, req: Value) -> Result<Value, federation::Error> {
        let mut r = self.real.call(req.clone())?;
        if req["op"] == json!("leaf_cert") {
            r["cert"] = json!(b64(&[7u8; 64]));
        }
        Ok(r)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_forged_credential_or_another_groups_leaf_is_refused_at_join() {
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    let inv = a.side.chains.approval("changes", "peer.invite", "pr_b", json!({}));
    let r = a.fed.invite(&inv).unwrap();
    let gid = unb64(r["payload"]["group"].as_str().unwrap()).unwrap();
    let token = unb64(r["payload"]["token"].as_str().unwrap()).unwrap();
    // a certificate that does not verify under the root it names
    let forger = Forger { real: LocalSigner(std::sync::Mutex::new(
        fed_signer::Signer::open(fed_signer::Config { key_dir: b.side.dir.join("signer"), circles_dir: b.side.dir.join("circles"), endpoint: b.side.endpoint.clone(), sealed_dir: None }).unwrap())) };
    let acc = b.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": b64(&gid), "fp": a.side.fp}));
    let kp = { let db = b.fed.db.lock().unwrap(); db.atomic(|db| mls::key_package(db, &forger, &gid, Some(&acc))).unwrap() };
    assert!(a.fed.join(&token, &kp).is_err());
    // a genuine leaf, but certified for another group
    let other: [u8; 32] = [5; 32];
    let acc2 = b.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": b64(&other), "fp": a.side.fp}));
    let kp2 = { let db = b.fed.db.lock().unwrap(); db.atomic(|db| mls::key_package(db, b.fed.signer.as_ref(), &other, Some(&acc2))).unwrap() };
    assert!(a.fed.join(&token, &kp2).is_err());
    // the token survived both refusals: the real pairing still works
    let acc3 = b.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": b64(&gid), "fp": a.side.fp}));
    b.fed.accept(&acc3, r["code"].as_str().unwrap()).await.unwrap();
    let _ = &mut a;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_key_package_of_another_suite_is_refused() {
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    let inv = a.side.chains.approval("changes", "peer.invite", "pr_b", json!({}));
    let r = a.fed.invite(&inv).unwrap();
    let gid = unb64(r["payload"]["group"].as_str().unwrap()).unwrap();
    let token = unb64(r["payload"]["token"].as_str().unwrap()).unwrap();
    let acc = b.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": b64(&gid), "fp": a.side.fp}));
    let kp = {
        let db = b.fed.db.lock().unwrap();
        db.atomic(|db| -> Result<Vec<u8>, federation::Error> {
            use openmls::prelude::tls_codec::Serialize;
            use openmls::prelude::*;
            let leaf = mls::new_leaf(db, b.fed.signer.as_ref(), &gid, Some(&acc))?;
            let p = db.provider();
            let classical = Ciphersuite::MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519;
            let bundle = KeyPackage::builder().build(classical, &p, &leaf.sig, leaf.cwk).unwrap();
            Ok(MlsMessageOut::from(bundle.key_package().clone()).tls_serialize_detached().unwrap())
        })
        .unwrap()
    };
    assert!(a.fed.join(&token, &kp).is_err());
    // and an invite naming another suite is refused before anything is made
    let mut p = r["payload"].clone();
    p["suite"] = json!(3);
    let code = b64(&suslik_fedproto::dcbor::encode(&p).unwrap());
    assert!(federation::service::Fed::parse_invite(&code).is_err());
    let _ = &mut a;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_restored_backup_is_quarantined_and_rejoins_with_both_owners() {
    let (net, mut a, mut b, gid) = two().await;
    // Dana's backup: the durable file only (secrets, the tip and the marks are never backed up)
    let backup = b.side.dir.join("backup-durable");
    copy_dir(&b.side.dir.join("mls-durable"), &backup);
    // life goes on: an ask, an answer, and an Update by the hub
    ask(&mut b, &a, "Lunch on Tuesday?").await;
    ask(&mut a, &b, "Or Wednesday?").await;
    let seen = inbox(&b).last().unwrap()["seq"].as_i64().unwrap(); // desk-core's cursor, kept in its own backup
    force_update(&a).await;
    // the disk dies; the backup comes back on a fresh one
    copy_dir(&backup, &b.side.dir.join("mls-durable"));
    std::fs::remove_dir_all(b.side.dir.join("mls-secrets")).unwrap();
    std::fs::remove_dir_all(b.side.dir.join("tip")).unwrap();
    std::fs::remove_dir_all(b.side.dir.join("circles/marks")).unwrap();
    std::fs::remove_dir_all(b.side.dir.join("signer/marks")).unwrap();
    b.restart(&net);
    assert_eq!(b.fed.start_check().unwrap(), 1, "the group is quarantined");
    // nothing is sent from a quarantined group
    let body = json!({"text": "Still on?", "owner_only": false});
    let afp = a.side.fp.clone();
    let ap = ask_approval(&mut b, &afp, &body);
    assert!(b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).is_err(),
            "marks are missing: nothing until the owner accepts the heads");
    // Dana's app accepts the heads, and she approves the rejoin
    std::thread::sleep(std::time::Duration::from_millis(3));
    b.side.chains.accept_heads();
    let rj = b.side.chains.approval("changes", "peer.rejoin", "pr_a", json!({"group": b64(&gid)}));
    b.fed.rejoin(&rj).await.unwrap();
    // Alex gets a card, and accepts after checking with Dana
    let cards = a.fed.cards().unwrap();
    assert!(cards["cards"].as_array().unwrap().iter().any(|c| c["kind"] == json!("rejoin")));
    let ok = a.side.chains.approval("changes", "peer.add", "pr_b", json!({"group": b64(&gid), "peer": b.side.fp}));
    assert_eq!(a.fed.accept_rejoin(&ok).await.unwrap()["delivered"], json!(true));
    b.fed.flush().await;
    a.fed.flush().await;
    // back in step: the same epoch authenticator, and messages flow again
    let ea = { let db = a.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    let eb = { let db = b.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    assert_eq!(ea, eb);
    a.fed.ack(i64::MAX).unwrap();
    ask(&mut a, &b, "Thursday, then?").await;
    let later = b.fed.receive(seen).unwrap()["items"].as_array().unwrap().clone();
    assert_eq!(later.len(), 1, "what arrives after the restore is above the cursor from before it");
    ask(&mut b, &a, "Still on?").await;
    assert_eq!(kinds(&a), ["ask"]);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_welcome_its_owner_did_not_ask_for_is_refused_even_into_a_quarantined_group() {
    let (net, mut a, mut b, gid) = two().await;
    let backup = b.side.dir.join("backup-durable");
    copy_dir(&b.side.dir.join("mls-durable"), &backup);
    force_update(&a).await;
    copy_dir(&backup, &b.side.dir.join("mls-durable"));
    std::fs::remove_dir_all(b.side.dir.join("mls-secrets")).unwrap();
    std::fs::remove_dir_all(b.side.dir.join("tip")).unwrap();
    b.restart(&net);
    assert_eq!(b.fed.start_check().unwrap(), 1, "the group is quarantined");
    // the hub's owner approves a peer.add, and its root signs a Welcome statement Dana's owner never asked for
    let ok = a.side.chains.approval("changes", "peer.add", "pr_b", json!({"group": b64(&gid), "peer": b.side.fp}));
    let ts = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64;
    let (st, sig) = federation::mls::RootSigner::statement(a.fed.signer.as_ref(), "welcome", json!({"group": b64(&gid), "peer": b.side.fp, "ts": ts, "nonce": b64(&[9u8; 16])}), &ok).unwrap();
    let w = json!({"group": b64(&gid), "welcome": b64(b"a welcome"), "token": b64(&[7u8; 32]), "statement": st, "sig": b64(&sig)});
    match b.fed.on_welcome(&w) {
        Err(federation::Error::Refused(m)) => assert!(m.contains("did not ask to rejoin"), "{m}"),
        other => panic!("expected a refusal before any join, got {other:?}"),
    }
    let st = { let db = b.fed.db.lock().unwrap(); db.conn.query_row("SELECT state FROM groups WHERE gid = ?1", rusqlite::params![gid], |r| r.get::<_, String>(0)).unwrap() };
    assert_eq!(st, "quarantined", "still quarantined: nothing joined");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_disk_image_at_the_same_epoch_updates_before_it_sends() {
    let (net, a, mut b, gid) = two().await;
    // a whole-disk image of Dana's server: everything, the tip included
    let image = b.side.dir.join("image");
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&b.side.dir.join(d), &image.join(d));
    }
    // Dana sends (using a sender generation), then the image is restored
    ask(&mut b, &a, "Are you in town on the 3rd?").await;
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&image.join(d), &b.side.dir.join(d));
    }
    b.restart(&net);
    assert_eq!(b.fed.start_check().unwrap(), 0, "the tip matches: not seen as a restore");
    // she must not reuse that generation: nothing goes out before a fresh Update the hub accepted
    let body = json!({"text": "And the 4th?", "owner_only": false});
    let afp = a.side.fp.clone();
    let ap = ask_approval(&mut b, &afp, &body);
    b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).unwrap();
    b.fed.flush().await;
    assert_eq!(kinds(&a).len(), 1, "held back until the Update");
    b.fed.updates().await.unwrap();
    b.fed.flush().await;
    let k = kinds(&a);
    assert_eq!(k, ["ask", "ask"]);
    assert_eq!(counter(&a, "mls.failed"), 0, "no reused generation ever reached Alex");
    let ea = { let db = a.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    let eb = { let db = b.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
    assert_eq!(ea, eb);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_members_update_leaves_both_sides_talking() {
    // Dana is the follower: her Update (weekly, and after every start) goes to the hub. It must not come back to her as
    // a message she cannot process, whose notice would make Alex's hub quarantine the group
    let (net, mut a, mut b, gid) = two().await;
    b.restart(&net);
    assert_eq!(b.fed.start_check().unwrap(), 0);
    b.fed.updates().await.unwrap();
    for _ in 0..2 {
        a.fed.flush().await;
        b.fed.flush().await;
    }
    for n in [&a, &b] {
        assert_eq!(n.fed.status().unwrap()["groups"], json!({"active": 1}));
        assert_eq!(counter(n, "mls.failed"), 0);
    }
    ask(&mut a, &b, "Are you back?").await;
    assert_eq!(kinds(&b), ["ask"]);
    ask(&mut b, &a, "I am. Friday?").await;
    assert_eq!(kinds(&a), ["ask"]);
    // a copy of her own commit that reaches her anyway (a hub before this rule) is a duplicate, with no notice
    let mine: Vec<u8> = a.side.db().conn.query_row("SELECT msg FROM hub_commits WHERE gid = ?1 ORDER BY epoch DESC", rusqlite::params![gid], |r| r.get(0)).unwrap();
    b.fed.deliver(&gid, &mine).unwrap();
    b.fed.flush().await;
    assert_eq!((counter(&b, "deliver.duplicate"), counter(&b, "mls.failed")), (1, 0));
    assert_eq!(a.fed.status().unwrap()["groups"], json!({"active": 1}));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_disk_image_behind_the_group_is_quarantined() {
    let (net, a, mut b, _gid) = two().await;
    let image = b.side.dir.join("image");
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&b.side.dir.join(d), &image.join(d));
    }
    force_update(&a).await; // the hub moves the group on
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&image.join(d), &b.side.dir.join(d));
    }
    b.restart(&net);
    assert_eq!(b.fed.start_check().unwrap(), 0);
    b.fed.updates().await.unwrap();
    let st = b.fed.status().unwrap();
    assert_eq!(st["groups"]["quarantined"], json!(1), "{st}");
    let _ = &mut b;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_equivocating_hub_is_caught_by_the_direct_epoch_check() {
    let (net, mut a, b, gid) = two().await;
    let fork = a.side.dir.join("fork");
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&a.side.dir.join(d), &fork.join(d));
    }
    // the hub commits one Update and Dana takes it
    force_update(&a).await;
    // then shows a different history at the same epoch (its forked state, another Update)
    for d in ["mls-durable", "mls-secrets", "tip"] {
        copy_dir(&fork.join(d), &a.side.dir.join(d));
    }
    a.restart(&net);
    { let db = a.fed.db.lock().unwrap(); db.conn.execute("UPDATE groups SET needs_update = 0, last_update_at = 0", []).unwrap(); }
    net.down.write().unwrap().insert(b.side.endpoint.clone());
    a.fed.updates().await.ok();
    net.down.write().unwrap().clear();
    let (ea, eb) = {
        let x = { let db = a.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
        let y = { let db = b.fed.db.lock().unwrap(); mls::epoch_auth(&db, &gid).unwrap() };
        (x, y)
    };
    assert_eq!(ea.0, eb.0);
    assert_ne!(ea.1, eb.1);
    b.fed.check_equivocation().await.unwrap();
    let st = b.fed.status().unwrap();
    assert_eq!(st["groups"]["alert"], json!(1), "{st}");
    assert_eq!(st["counters"]["epoch_auth.mismatch"], json!(1));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_public_surface_answers_one_way_to_everything_it_refuses() {
    let (net, a, _b, _) = two().await;
    let big = json!({"group": "x", "message": "A".repeat(70_000)});
    let r1 = net.send(Request { method: "POST", endpoint: a.side.endpoint.clone(), path: "/deliver".into(), bearer: None, headers: vec![], body: Some(big) }).await.unwrap();
    let r2 = net.send(Request { method: "GET", endpoint: a.side.endpoint.clone(), path: "/join".into(), bearer: None, headers: vec![], body: None }).await.unwrap();
    let r3 = net.send(Request { method: "POST", endpoint: a.side.endpoint.clone(), path: "/notice".into(), bearer: None, headers: vec![], body: Some(json!({})) }).await.unwrap();
    let r4 = net.send(Request { method: "GET", endpoint: a.side.endpoint.clone(), path: "/epoch?group=AAAA".into(), bearer: None, headers: vec![], body: None }).await.unwrap();
    for r in [&r1, &r2, &r3, &r4] {
        assert_eq!((r.status, &r.body), (404, &json!({"error": "not found"})));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_local_api_takes_only_desk_cores_bearer_and_owner_approvals() {
    use tower::ServiceExt;
    let (_net, a, b, _) = two().await;
    let app = federation::api::local(a.fed.clone(), b"secret-bearer".to_vec());
    let req = |bearer: Option<&str>, path: &str, body: Value| {
        let mut r = axum::http::Request::builder().method("POST").uri(path);
        if let Some(t) = bearer { r = r.header("authorization", format!("Bearer {t}")); }
        r.body(axum::body::Body::from(body.to_string())).unwrap()
    };
    let r = app.clone().oneshot(req(None, "/v1/send", json!({}))).await.unwrap();
    assert_eq!(r.status(), 401);
    let r = app.clone().oneshot(req(Some("wrong"), "/v1/send", json!({}))).await.unwrap();
    assert_eq!(r.status(), 401);
    // an ask with no owner signature
    let r = app.clone().oneshot(req(Some("secret-bearer"), "/v1/send",
        json!({"peer": b.side.fp, "frame": {"type": "ask", "body": {"text": "hi", "owner_only": false}}}))).await.unwrap();
    assert_eq!(r.status(), 400);
    // a frame type desk-core may not send at all
    let r = app.clone().oneshot(req(Some("secret-bearer"), "/v1/send",
        json!({"peer": b.side.fp, "frame": {"type": "delivery.token", "body": {"token": b64(&[1; 32])}}, "approval": {}}))).await.unwrap();
    assert_eq!(r.status(), 403);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_pre_signed_revocation_closes_the_peers_groups_and_a_forged_one_does_nothing() {
    let (net, mut a, b, _) = two().await;
    let notice = b.side.signer.0.lock().unwrap().revocation_notice().unwrap();
    // the same one every time: devices get copies of one statement
    assert_eq!(b.side.signer.0.lock().unwrap().revocation_notice().unwrap(), notice);
    // forged: another timestamp under the same signature, or another root's claim
    let mut forged = notice.clone();
    forged["signed"]["ts"] = json!(1);
    assert_eq!(post(&net, &a.side.endpoint, "/notice", None, forged).await, 404);
    let stranger = node(&net, Side::new("kim"));
    let theirs = stranger.side.signer.0.lock().unwrap().revocation_notice().unwrap();
    assert_eq!(post(&net, &a.side.endpoint, "/notice", None, theirs).await, 404, "a root this Suslik never paired");
    let peers = a.fed.peers().unwrap();
    assert_eq!(peers["peers"][0]["state"], json!("active"));
    // the real one, posted by anyone (the owner's app, or another peer passing it on)
    assert_eq!(post(&net, &a.side.endpoint, "/notice", None, notice.clone()).await, 202);
    let peers = a.fed.peers().unwrap();
    assert_eq!(peers["peers"][0]["blocked"], json!(true));
    assert_eq!(peers["peers"][0]["state"], json!("closed"));
    assert!(a.fed.cards().unwrap()["cards"].as_array().unwrap().iter().any(|c| c["kind"] == "revoked"));
    assert_eq!(counter(&a, "revocations"), 1);
    // nothing more goes to it, and a repeat changes nothing
    let body = json!({"text": "Still there?", "owner_only": false});
    let ap = ask_approval(&mut a, &b.side.fp.clone(), &body);
    assert!(a.fed.send(&json!({"peer": b.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).is_err());
    assert_eq!(post(&net, &a.side.endpoint, "/notice", None, notice).await, 202);
    assert_eq!(counter(&a, "revocations"), 2);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_suspended_askers_answer_is_held_and_goes_once_lifted() {
    // desk-core's suspension, at the second line: fed-signer holds the co-signature, federation answers 409
    // asker_suspended, nothing is queued and the ask stays open; asks still come in; once lifted the same decision goes
    let (_net, mut a, mut b, _) = two().await;
    let sent = ask(&mut b, &a, "Lunch on Friday?").await;
    let got = inbox(&a);
    a.side.chains.append("askers", "asker.suspend", "as_pr_b", json!({"on": true}));
    let ans = json!({"text": "Friday works."});
    let (d, verdict) = answer_decision(&mut a, &got[0]["frame"], &ans, "pr_b");
    let req = json!({"peer": b.side.fp, "frame": {"type": "answer", "re": sent["id"], "body": ans}, "decision": d, "verdict": verdict});
    match a.fed.send(&req) {
        Err(federation::Error::Held(m)) => assert!(m.starts_with("asker_suspended:"), "{m}"),
        other => panic!("expected a hold, got {other:?}"),
    }
    let open: i64 = a.side.db().conn.query_row("SELECT COUNT(*) FROM open_asks WHERE answered = 0", [], |r| r.get(0)).unwrap();
    let queued: i64 = a.side.db().conn.query_row("SELECT COUNT(*) FROM pending_frames", [], |r| r.get(0)).unwrap();
    assert_eq!((open, queued), (1, 0), "the ask stays open and nothing is queued");
    // only the suspension is a hold: any other refusal while suspended stays a refusal, never a retryable 409
    let (wrong, wv) = answer_decision(&mut a, &got[0]["frame"], &ans, "pr_someone_else");
    let other = json!({"peer": b.side.fp, "frame": {"type": "answer", "re": sent["id"], "body": ans}, "decision": wrong, "verdict": wv});
    match a.fed.send(&other) {
        Err(federation::Error::Signer(m)) => assert!(!m.starts_with("asker_suspended"), "{m}"),
        other => panic!("expected fed-signer's refusal, got {other:?}"),
    }
    // a suspended asker's Suslik may still ask
    ask(&mut b, &a, "And Saturday?").await;
    assert_eq!(inbox(&a).iter().filter(|i| i["frame"]["type"] == "ask").count(), 2);
    // lifted: the very same request goes
    a.side.chains.append("askers", "asker.suspend", "as_pr_b", json!({"on": false}));
    a.fed.send(&req).unwrap();
    a.fed.flush().await;
    assert!(inbox(&b).iter().any(|i| i["frame"]["type"] == "answer" && i["frame"]["body"] == ans));
}
