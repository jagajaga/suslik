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
    let (d, verdict) = answer_decision(&mut a, &got[0]["frame"], &ans, &b.side.fp.clone());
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
