// SPDX-License-Identifier: AGPL-3.0-only
//! Two Susliks end to end over the real HTTP surfaces (docs/CIRCLES.md §16.5 "Two stacks"), in one process:
//! pairing, safety numbers, an ask and its holding reply, an owner-written answer, and the adversarial cases.

mod common;
use common::*;
use federation::transport::Transport;
use serde_json::{json, Value};
use std::sync::Arc;

fn kinds(items: &[Value]) -> Vec<String> {
    items.iter().map(|i| i["frame"]["type"].as_str().unwrap().to_owned()).collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn pair_ask_hold_answer() {
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    let _gid = pair(&mut a, &mut b).await;

    // both see each other, unverified; each computes the same safety number
    let sa = a.fed.safety(&b.side.fp).unwrap();
    let sb = b.fed.safety(&a.side.fp).unwrap();
    assert_eq!(sa["groups"], sb["groups"]);
    assert_eq!(sa["verified"], json!(false));
    let v = a.side.chains.approval("changes", "peer.verify", "pr_b",
        json!({"peer": b.side.fp, "fp_self": a.side.fp, "fp_peer": b.side.fp, "version": 1}));
    a.fed.verify(&v).unwrap();
    assert_eq!(a.fed.safety(&b.side.fp).unwrap()["verified"], json!(true));
    // a verify naming another root is refused
    let bad = a.side.chains.approval("changes", "peer.verify", "pr_b",
        json!({"peer": b.side.fp, "fp_self": b.side.fp, "fp_peer": b.side.fp, "version": 1}));
    assert!(a.fed.verify(&bad).is_err());

    // Dana's owner asks Alex's Suslik
    let body = json!({"text": "Are you around in the second week of March?", "owner_only": false, "lang": "en"});
    let ap = ask_approval(&mut b, &a.side.fp.clone(), &body);
    let sent = b.fed.send(&json!({"peer": a.side.fp, "frame": {"type": "ask", "body": body}, "approval": ap})).unwrap();
    b.fed.flush().await;
    let got = inbox(&a);
    assert_eq!(kinds(&got), vec!["ask"]);
    assert_eq!(got[0]["peer"], json!(b.side.fp));
    assert_eq!(got[0]["frame"]["body"]["text"], body["text"]);
    assert_eq!(got[0]["frame"]["id"], sent["id"]);
    // the peer's root as its credential named it, for desk-core's co-signature check, and the arrival in ms
    let root = suslik_fedproto::crypto::unb64(got[0]["root"].as_str().unwrap()).unwrap();
    assert_eq!(suslik_fedproto::crypto::root_fingerprint(&root.try_into().unwrap()), b.side.fp);
    assert!(got[0]["received_at"].as_i64().unwrap() > 1_700_000_000_000);

    // federation's own holding reply, on its own clock
    a.fed.timers().unwrap();
    a.fed.flush().await;
    assert_eq!(kinds(&inbox(&b)), vec!["ask.held"]);

    // Alex's owner writes an answer; fed-signer co-signs it only for that ask
    let ans = json!({"text": "Yes, from the 10th."});
    let (d, verdict) = answer_decision(&mut a, &got[0]["frame"], &ans, "pr_b");
    a.fed.send(&json!({"peer": b.side.fp, "frame": {"type": "answer", "re": sent["id"], "body": ans}, "decision": d, "verdict": verdict})).unwrap();
    a.fed.flush().await;
    let back = inbox(&b);
    assert_eq!(kinds(&back), vec!["ask.held", "answer"]);
    assert_eq!(back[1]["frame"]["body"], ans);
    // answered: no close follows at ask_ttl
    a.fed.ack(i64::MAX).unwrap();

    // every public answer was padded to the same size
    for (_, path, _, len) in net.log.lock().unwrap().iter() {
        assert_eq!(*len % federation::api::PAD, 0, "{path} answered {len} bytes");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_repeated_answer_gets_the_first_reply_and_goes_once() {
    // desk-core hands an answer over again when the reply was lost or it restarted meanwhile (PROTOCOL.md §12)
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    pair(&mut a, &mut b).await;
    let sent = ask(&mut b, &a, "Are you around in March?").await;
    let got = inbox(&a);
    let ans = json!({"text": "Yes, from the 10th."});
    let (d, verdict) = answer_decision(&mut a, &got[0]["frame"], &ans, "pr_b");
    let frame_id = "5c".repeat(16);
    let req = json!({"peer": b.side.fp, "frame": {"type": "answer", "id": frame_id, "re": sent["id"], "body": ans}, "decision": d, "verdict": verdict});
    let first = a.fed.send(&req).unwrap();
    assert_eq!(first["id"], json!(frame_id));
    // a time of its own, so that a reply made up afresh would differ
    a.side.db().conn.execute("UPDATE handed_answers SET send_at = send_at - 100", []).unwrap();
    let first_at = first["send_at"].as_i64().unwrap() - 100;
    let again = a.fed.send(&req).unwrap();
    assert_eq!((&again["id"], &again["group"], &again["send_at"]), (&first["id"], &first["group"], &json!(first_at)));
    a.fed.flush().await;
    // the ask closed and is gone: still the first reply
    a.side.db().conn.execute("UPDATE open_asks SET close_at = 0", []).unwrap();
    a.fed.timers().unwrap();
    let open: i64 = a.side.db().conn.query_row("SELECT COUNT(*) FROM open_asks", [], |r| r.get(0)).unwrap();
    assert_eq!(open, 0);
    assert_eq!(a.fed.send(&req).unwrap()["send_at"], json!(first_at));
    a.fed.flush().await;
    assert_eq!(kinds(&inbox(&b)).iter().filter(|k| *k == "answer").count(), 1, "it left once");
    // the same frame id for other words, another ask or another Suslik is refused; so is a second answer to that ask
    for (at, v) in [("body", json!({"text": "No."})), ("re", json!("6d".repeat(16)))] {
        let mut other = req.clone();
        other["frame"][at] = v;
        assert!(matches!(a.fed.send(&other), Err(federation::Error::Refused(m)) if m.contains("another answer")), "{at}");
    }
    let mut other = req.clone();
    other["peer"] = json!("77".repeat(32));
    assert!(matches!(a.fed.send(&other), Err(federation::Error::Refused(m)) if m.contains("another answer")));
    let mut other = req.clone();
    other["frame"]["id"] = json!("7e".repeat(16));
    assert!(matches!(a.fed.send(&other), Err(federation::Error::Refused(_))));
    // kept as long as desk-core may repeat it, then gone
    a.side.db().conn.execute("UPDATE handed_answers SET at = at - 13 * 86400", []).unwrap();
    a.fed.timers().unwrap();
    assert!(a.fed.send(&req).is_ok());
    a.side.db().conn.execute("UPDATE handed_answers SET at = at - 2 * 86400", []).unwrap();
    a.fed.timers().unwrap();
    assert!(a.fed.send(&req).is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_invite_works_once_and_only_with_its_token() {
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    let mut c = node(&net, Side::new("chris"));
    let inv = a.side.chains.approval("changes", "peer.invite", "pr_b", json!({}));
    let r = a.fed.invite(&inv).unwrap();
    let code = r["code"].as_str().unwrap().to_owned();
    let p = r["payload"].clone();
    let acc = b.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": p["group"], "fp": p["fp"]}));
    b.fed.accept(&acc, &code).await.unwrap();
    // a second Suslik with the same (forwarded) invite gets nowhere
    let acc2 = c.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": p["group"], "fp": p["fp"]}));
    assert!(c.fed.accept(&acc2, &code).await.is_err());
    // an accept the owner signed for another invite is refused before anything is sent
    let inv2 = a.side.chains.approval("changes", "peer.invite", "pr_c", json!({}));
    let r2 = a.fed.invite(&inv2).unwrap();
    let wrong = c.side.chains.approval("changes", "peer.accept", "pr_a", json!({"group": p["group"], "fp": p["fp"]}));
    assert!(c.fed.accept(&wrong, r2["code"].as_str().unwrap()).await.is_err());
    // join without a token, or with a made-up one: the same 404 as any unknown path
    let none = net
        .send(federation::transport::Request { method: "POST", endpoint: a.side.endpoint.clone(), path: "/join".into(), bearer: None, headers: vec![],
                                               body: Some(json!({"token": "AAAAAAAAAAAAAAAAAAAAAA", "key_package": "AAAA"})) })
        .await
        .unwrap();
    let unknown = net
        .send(federation::transport::Request { method: "GET", endpoint: a.side.endpoint.clone(), path: "/nothing".into(), bearer: None, headers: vec![], body: None })
        .await
        .unwrap();
    assert_eq!((none.status, &none.body), (unknown.status, &unknown.body));
    assert_eq!(none.status, 404);
    let _ = &mut b;
}

/// fed-signer behind a line that can be cut: before it is asked (`Some(false)`), or after it signed (`Some(true)`).
struct Flaky {
    inner: LocalSigner,
    cut: Arc<std::sync::Mutex<Option<bool>>>,
}

impl federation::signer_client::Call for Flaky {
    fn call(&self, req: Value) -> Result<Value, federation::Error> {
        let cut = *self.cut.lock().unwrap();
        if cut == Some(false) {
            return Err(federation::Error::SignerUnreachable("connect: cut".into()));
        }
        let r = self.inner.call(req);
        if cut == Some(true) { Err(federation::Error::SignerUnreachable("read: cut".into())) } else { r }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_answer_co_signed_but_never_queued_goes_with_its_repeat() {
    // fed-signer signed and its answer was lost, then federation failed before its commit: the owner's decision is not
    // thrown away as "already used", and one frame leaves
    let net = Arc::new(Net::default());
    let mut a = node(&net, Side::new("alex"));
    let mut b = node(&net, Side::new("dana"));
    pair(&mut a, &mut b).await;
    let sent = ask(&mut b, &a, "Are you around in March?").await;
    let got = inbox(&a);
    let ans = json!({"text": "Yes, from the 10th."});
    let (d, verdict) = answer_decision(&mut a, &got[0]["frame"], &ans, "pr_b");
    let req = json!({"peer": b.side.fp, "frame": {"type": "answer", "id": "5c".repeat(16), "re": sent["id"], "body": ans}, "decision": d, "verdict": verdict});
    let cut = Arc::new(std::sync::Mutex::new(None));
    let key = fed_signer::Config { key_dir: a.side.dir.join("signer"), circles_dir: a.side.dir.join("circles"), endpoint: a.side.endpoint.clone(), sealed_dir: None };
    let flaky = Flaky { inner: LocalSigner(std::sync::Mutex::new(fed_signer::Signer::open(key).unwrap())), cut: cut.clone() };
    a.fed = federation::service::Fed::new(config(&a.side), a.side.db(), Arc::new(flaky), net.clone()).unwrap();
    net.routers.write().unwrap().insert(a.side.endpoint.clone(), federation::api::public(a.fed.clone()));
    let queued = |a: &Node| -> i64 { a.side.db().conn.query_row("SELECT COUNT(*) FROM pending_frames", [], |r| r.get(0)).unwrap() };
    // not reached at all; the minutes pass (the hand-off's own minute is kept, so every repeat is the same frame)
    *cut.lock().unwrap() = Some(false);
    assert!(matches!(a.fed.send(&req), Err(federation::Error::SignerUnreachable(_))));
    a.side.db().conn.execute("UPDATE handed_answers SET frame_at = frame_at - 5", []).unwrap();
    // signed, the answer lost
    *cut.lock().unwrap() = Some(true);
    assert!(matches!(a.fed.send(&req), Err(federation::Error::SignerUnreachable(_))));
    // signed again, and the queueing fails: a 500 before the commit
    *cut.lock().unwrap() = None;
    let fail = |on: bool| {
        let db = a.fed.db.lock().unwrap();
        db.conn.execute_batch(if on { "CREATE TEMP TRIGGER no_room BEFORE INSERT ON secrets.pending_frames BEGIN SELECT RAISE(ABORT, 'disk full'); END" }
                              else { "DROP TRIGGER temp.no_room" }).unwrap();
    };
    fail(true);
    assert!(matches!(a.fed.send(&req), Err(federation::Error::Store(_))));
    fail(false);
    assert_eq!(queued(&a), 0);
    // another frame id for the same decision is not a repeat
    let mut other = req.clone();
    other["frame"]["id"] = json!("6d".repeat(16));
    assert!(matches!(a.fed.send(&other), Err(federation::Error::Signer(m)) if m.contains("already used")));
    let first = a.fed.send(&req).unwrap();
    assert_eq!((&first["id"], queued(&a)), (&req["frame"]["id"], 1));
    // the frame's minute is the first hand-off's, five minutes ago by now
    let (frame, first_at): (Vec<u8>, i64) = a.side.db().conn
        .query_row("SELECT p.frame, h.frame_at FROM pending_frames p, handed_answers h WHERE h.send_at IS NOT NULL", [], |r| Ok((r.get(0)?, r.get(1)?))).unwrap();
    assert_eq!(suslik_fedproto::frame::Frame::decode(&frame).unwrap().at, first_at);
    assert!(first_at <= (federation::now_s() / 60) as i64 - 5);
    assert_eq!(a.fed.send(&req).unwrap(), first);
    a.fed.flush().await;
    assert_eq!(kinds(&inbox(&b)).iter().filter(|k| *k == "answer").count(), 1);
}
