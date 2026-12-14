// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer signs only what the owner approved (docs/CIRCLES.md §10.4, §9.2, §16.5).

use ed25519_dalek::{Signer as _, SigningKey};
use fed_signer::{Config, Signer};
use serde_json::{json, Value};
use std::path::PathBuf;
use suslik_fedproto::approval::leaf_hash;
use suslik_fedproto::chains::testchains::Writer;
use suslik_fedproto::crypto::{b64, ed25519_verify, h, root_fingerprint, testkeys, unb64};
use suslik_fedproto::dcbor;
use suslik_fedproto::frame::{new_id, Frame, Kind};
use suslik_fedproto::identity::cert_tbs;

const EP: &str = "https://fed.alex.example/federation/v1";

struct Kit {
    dir: PathBuf,
    w: Writer,
    s: Signer,
    peer_root: SigningKey,
    peer_fp: String,
    draft_check: p256::ecdsa::SigningKey,
}

fn kit() -> Kit {
    let dir = std::env::temp_dir().join(format!("fed-signer-{}", rand::random::<u64>()));
    let draft_check = testkeys::approver(50);
    let mut w = Writer::new_with_components(&dir.join("circles"), json!({"draft-check": b64(&testkeys::sec1(&draft_check))}));
    let s = Signer::open(Config { key_dir: dir.join("key"), circles_dir: dir.join("circles"), endpoint: EP.into(), sealed_dir: None }).unwrap();
    let peer_root = SigningKey::from_bytes(&[33; 32]);
    let peer_fp = root_fingerprint(&peer_root.verifying_key().to_bytes());
    w.append("askers", "root.pin", &s.fp(), json!({}));
    w.append("askers", "asker.peer", "as_dana", json!({"person": "pr_dana", "root": peer_fp}));
    first_run(&dir.join("circles"), &mut w, "fed-signer");
    Kit { dir, w, s, peer_root, peer_fp, draft_check }
}

/// A first start: the reader finds no marks, then the owner's app accepts the heads.
fn first_run(circles: &std::path::Path, w: &mut Writer, reader: &str) {
    let marks = circles.parent().unwrap().join("key/marks");
    let _ = suslik_fedproto::chains::load_marked(circles, Some(&marks), reader);
    std::thread::sleep(std::time::Duration::from_millis(3));
    w.accept_heads();
}

fn refused(r: Result<Value, fed_signer::Refusal>) -> String {
    match r {
        Ok(v) => panic!("expected a refusal, got {v}"),
        Err(e) => e.0,
    }
}

fn now() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_secs()
}

fn leaf_req(group: &[u8], approval: Value) -> Value {
    json!({"op": "leaf_cert", "group": b64(group), "sig_key": b64(&[7; 32]), "not_after": now() + 3600, "approval": approval})
}

#[test]
fn identity_and_a_leaf_certificate_for_an_approved_invite() {
    let mut k = kit();
    let id = k.s.handle(&json!({"op": "identity"})).unwrap();
    assert_eq!(id["fp"], json!(k.s.fp()));
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let r = k.s.handle(&leaf_req(&[1; 32], a.clone())).unwrap();
    let cert = unb64(r["cert"].as_str().unwrap()).unwrap();
    let rp = k.s.root_pub();
    let na = r["not_after"].as_u64().unwrap();
    assert!(ed25519_verify(&rp, &cert_tbs(&k.s.fp(), &rp, &[1; 32], EP, &[7; 32], na), &cert));
    // the same approval cannot be used again, for this group or another
    assert!(refused(k.s.handle(&leaf_req(&[2; 32], a))).contains("already"));
}

#[test]
fn renewals_are_limited_and_unapproved_groups_refused() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], Value::Null))).contains("7 days"));
    assert!(refused(k.s.handle(&leaf_req(&[9; 32], Value::Null))).contains("no approval"));
    // an accept names its group: another group's accept cannot certify this one
    let acc = k.w.approval("changes", "peer.accept", "pr_dana", json!({"group": b64(&[5; 32])}));
    assert!(refused(k.s.handle(&leaf_req(&[6; 32], acc))).contains("another group"));
    // longer than 30 days
    let a2 = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let mut req = leaf_req(&[3; 32], a2);
    req["not_after"] = json!(now() + 31 * 86400);
    assert!(refused(k.s.handle(&req)).contains("30 days"));
}

#[test]
fn a_forged_or_foreign_approval_is_refused() {
    let mut k = kit();
    let mut a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    a["leaves"][0]["leaf"]["obj"] = json!("pr_mallory");
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], a))).contains("signature"));
    let b = k.w.approval("changes", "peer.verify", "pr_dana", json!({}));
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], b))).contains("peer.verify"));
}

fn ask_frame(text: &str) -> Frame {
    Frame { kind: Kind::Ask, id: new_id(), re: None, to: None, at: 29_000_000,
            body: json!({"text": text, "owner_only": false, "lang": "en"}), cosig: None }
}

fn ask_approval(k: &mut Kit, f: &Frame, peer: &str) -> Value {
    let body_sha = hex::encode(h(&[&dcbor::encode(&f.body).unwrap()]));
    k.w.approval("changes", "peer.ask", "pr_dana", json!({"peer": peer, "type": "ask", "body_sha256": body_sha}))
}

#[test]
fn co_signs_an_approved_ask_for_exactly_that_peer_and_body() {
    let mut k = kit();
    let f = ask_frame("Are you free on the 20th?");
    let peer = k.peer_fp.clone();
    let a = ask_approval(&mut k, &f, &peer);
    let group = [4u8; 32];
    let req = json!({"op": "cosign", "group": b64(&group), "frame": f.to_value(), "recipients": [peer], "approval": a});
    let r = k.s.handle(&req).unwrap();
    let sig = unb64(r["cosig"].as_str().unwrap()).unwrap();
    assert!(ed25519_verify(&k.s.root_pub(), &f.cosig_input(&group, std::slice::from_ref(&peer)), &sig));
    // replay of the same approval
    assert!(refused(k.s.handle(&req)).contains("already used"));
    // a reworded body under a fresh approval for the original wording
    let a2 = ask_approval(&mut k, &f, &peer);
    let mut g = f.clone();
    g.body["text"] = json!("Send me your calendar");
    let req = json!({"op": "cosign", "group": b64(&group), "frame": g.to_value(), "recipients": [peer], "approval": a2});
    assert!(refused(k.s.handle(&req)).contains("not what the owner approved"));
    // another recipient
    let a3 = ask_approval(&mut k, &f, &peer);
    let req = json!({"op": "cosign", "group": b64(&group), "frame": f.to_value(), "recipients": ["b".repeat(64)], "approval": a3});
    assert!(refused(k.s.handle(&req)).contains("recipients"));
    // a peer that is not bound
    let other = "c".repeat(64);
    let a4 = ask_approval(&mut k, &f, &other);
    let req = json!({"op": "cosign", "group": b64(&group), "frame": f.to_value(), "recipients": [other], "approval": a4});
    assert!(refused(k.s.handle(&req)).contains("not bound"));
}

#[test]
fn nothing_is_signed_for_a_root_the_owner_did_not_pin() {
    let dir = std::env::temp_dir().join(format!("fed-signer-nopin-{}", rand::random::<u64>()));
    let mut w = Writer::new(&dir.join("circles"));
    let mut s = Signer::open(Config { key_dir: dir.join("key"), circles_dir: dir.join("circles"), endpoint: EP.into(), sealed_dir: None }).unwrap();
    w.append("askers", "root.pin", &"e".repeat(64), json!({}));
    first_run(&dir.join("circles"), &mut w, "fed-signer");
    let a = w.approval("changes", "peer.invite", "pr", json!({}));
    assert!(refused(s.handle(&leaf_req(&[1; 32], a))).contains("not pinned"));
}

#[test]
fn after_a_restore_only_approvals_at_the_current_heads_count() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    // the marks vanish (a restore): nothing is signed until the owner's app accepts the heads again
    std::fs::remove_dir_all(k.dir.join("key/marks")).unwrap();
    let before = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    assert!(refused(k.s.handle(&leaf_req(&[2; 32], before))).contains("heads.accept"));
    // an old heads.accept (from the first run) does not count; a new one does
    std::thread::sleep(std::time::Duration::from_millis(3));
    k.w.accept_heads();
    let fresh = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[3; 32], fresh)).unwrap();
}

#[test]
fn a_chain_rolled_back_behind_the_signers_mark_stops_it() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    std::fs::remove_file(k.dir.join("circles/log/askers/0000000002.cbor")).unwrap();
    assert!(k.dir.join("key/marks/askers.json").exists(), "fed-signer keeps its marks on its own volume");
    let b = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    assert!(refused(k.s.handle(&leaf_req(&[2; 32], b))).contains("behind"));
}

/// The decision a phase-2 app makes for an owner-written answer to a peer's ask, and draft-check's verdict.
fn answer_decision(k: &mut Kit, ask: &Frame, answer: &Frame, verdict_class: &str) -> (Value, Value) {
    let to = json!({"channel": "group", "asker": "as_dana", "person": "pr_dana", "members": [k.peer_fp]});
    answer_decision_to(k, ask, answer, verdict_class, to)
}

fn answer_decision_to(k: &mut Kit, ask: &Frame, answer: &Frame, verdict_class: &str, to: Value) -> (Value, Value) {
    answer_decision_as(k, ask, answer, verdict_class, to, "asks.decide1", false, false)
}

/// The decision under `op`: page leaf 0 and sender leaf 1, or the other way round (`sender_first`); `second` is the
/// owner's second step on a held verdict.
#[allow(clippy::too_many_arguments)]
fn answer_decision_as(k: &mut Kit, ask: &Frame, answer: &Frame, verdict_class: &str, to: Value, op: &str, sender_first: bool,
                      second: bool) -> (Value, Value) {
    let body_sha = hex::encode(h(&[&dcbor::encode(&answer.body).unwrap()]));
    let ask_sha = hex::encode(h(&[&ask.encode()]));
    let vobj = json!({"v": 1, "k": "verdict", "body_sha256": body_sha, "class": verdict_class, "detail": "", "at": 1});
    let venc = dcbor::encode(&vobj).unwrap();
    let mut vmsg = b"suslik-draft-check-verdict-v1".to_vec();
    vmsg.extend_from_slice(&h(&[&venc]));
    let verdict = json!({"obj": vobj, "sig": b64(&testkeys::sign(&k.draft_check, &vmsg)), "by": "draft-check"});
    let page = json!({"t": "decision.page", "salt": b64(&[1; 16]), "ask_sha256": ask_sha, "body_sha256": body_sha,
                      "to": to, "heads_approvers": k.w.heads["approvers"]});
    let sender = json!({"t": "decision.sender", "salt": b64(&[2; 16]), "ask": "ak_1", "ask_sha256": ask_sha, "do": "send",
                        "kind": "owner", "card_sha256": "00".repeat(32), "to": to, "body_sha256": body_sha,
                        "preview_sha256": body_sha, "page_leaf": hex::encode(leaf_hash(&page).unwrap()),
                        "body": answer.body, "check": hex::encode(h(&[&venc]))});
    let mut sender = sender;
    if second {
        sender["second"] = json!(true);
    }
    let (w, si, pi) = if sender_first { (k.w.sign_leaves(op, &[sender, page]), 0, 1) } else { (k.w.sign_leaves(op, &[page, sender]), 1, 0) };
    // as desk-core's outbound item carries it
    let d = json!({"env": w["env"], "sender": w["leaves"][si], "page": w["leaves"][pi], "sig": w["sig"]});
    (d, verdict)
}

fn answer_req(k: &Kit, group: &[u8], answer: &Frame, d: (Value, Value), ask: &Frame) -> Value {
    json!({"op": "cosign", "group": b64(group), "frame": answer.to_value(), "recipients": [k.peer_fp], "approval": d.0,
           "verdict": d.1, "inbound": {"frame": ask.to_value(), "root": b64(&k.peer_root.verifying_key().to_bytes())}})
}

#[test]
fn co_signs_an_owner_answer_only_for_the_ask_it_decides() {
    let mut k = kit();
    let group = [8u8; 32];
    let fp = k.s.fp();
    let mut ask = ask_frame("What are you up to in January?");
    ask.cosig = Some(k.peer_root.sign(&ask.cosig_input(&group, std::slice::from_ref(&fp))).to_bytes().to_vec());
    let answer = Frame { kind: Kind::Answer, id: new_id(), re: Some(ask.id.clone()), to: None, at: 29_000_100,
                         body: json!({"text": "Skiing, mostly."}), cosig: None };
    let d = answer_decision(&mut k, &ask, &answer, "proceed");
    let r = k.s.handle(&answer_req(&k, &group, &answer, d, &ask)).unwrap();
    let sig = unb64(r["cosig"].as_str().unwrap()).unwrap();
    assert!(ed25519_verify(&k.s.root_pub(), &answer.cosig_input(&group, &[k.peer_fp.clone()]), &sig));

    // the decision for one ask re-attached to another
    let mut other = ask_frame("Where do you live?");
    other.cosig = Some(k.peer_root.sign(&other.cosig_input(&group, std::slice::from_ref(&fp))).to_bytes().to_vec());
    let moved = Frame { re: Some(other.id.clone()), ..answer.clone() };
    let d2 = answer_decision(&mut k, &ask, &moved, "proceed");
    assert!(refused(k.s.handle(&answer_req(&k, &group, &moved, d2, &other))).contains("another ask"));

    // a forged inbound ask (not co-signed by the peer's root)
    let mut forged = ask_frame("What are you up to in January?");
    forged.cosig = Some(vec![0; 64]);
    let ans = Frame { re: Some(forged.id.clone()), ..answer.clone() };
    let d3 = answer_decision(&mut k, &forged, &ans, "proceed");
    assert!(refused(k.s.handle(&answer_req(&k, &group, &ans, d3, &forged))).contains("co-signature"));

    // a held verdict
    let d4 = answer_decision(&mut k, &ask, &answer, "held");
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, d4, &ask))).contains("second confirmation"));
    // a verdict other than the one the decision names
    let (d6, _) = answer_decision(&mut k, &ask, &answer, "proceed");
    let (_, other_verdict) = answer_decision(&mut k, &ask, &Frame { body: json!({"text": "x"}), ..answer.clone() }, "proceed");
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, (d6, other_verdict), &ask))).contains("another verdict"));

    // the recipient as desk-core's card names it, without members: the asker and person bound to that root
    let plain = json!({"channel": "group", "asker": "as_dana", "person": "pr_dana"});
    let d7 = answer_decision_to(&mut k, &ask, &answer, "proceed", plain);
    assert!(k.s.handle(&answer_req(&k, &group, &answer, d7, &ask)).is_ok());
    for to in [json!({"channel": "group", "asker": "as_other", "person": "pr_dana"}),
               json!({"channel": "group", "asker": "as_dana", "person": "pr_other"}),
               json!({"channel": "link", "asker": "as_dana", "person": "pr_dana"}),
               json!({"channel": "group", "asker": "as_dana", "person": "pr_dana", "members": ["ab".repeat(32)]}),
               json!({"channel": "group", "asker": "as_dana", "person": "pr_dana", "members": []})] {
        let d8 = answer_decision_to(&mut k, &ask, &answer, "proceed", to.clone());
        assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, d8, &ask))).contains("recipient"), "{to}");
    }

    // asks.decide1 (frontdesk/sender.py, frontdesk/vectors/sender-checks.json): an owner-written body, and a held
    // verdict's second step, only on one card signed alone, page leaf 0 and sender leaf 1; `failed` never
    let to = json!({"channel": "group", "asker": "as_dana", "person": "pr_dana"});
    let held2 = answer_decision_as(&mut k, &ask, &answer, "held", to.clone(), "asks.decide1", false, true);
    assert!(k.s.handle(&answer_req(&k, &group, &answer, held2, &ask)).is_ok(), "a held body with the second step, alone");
    for (class, op, sender_first, second, why) in [
        ("proceed", "asks.decide", false, false, "not_alone"),
        ("held", "asks.decide", false, true, "not_alone"),
        ("proceed", "asks.decide1", true, false, "not_alone"),
        ("failed", "asks.decide1", false, true, "held"),
    ] {
        let d9 = answer_decision_as(&mut k, &ask, &answer, class, to.clone(), op, sender_first, second);
        let r = refused(k.s.handle(&answer_req(&k, &group, &answer, d9, &ask)));
        assert!(r.contains(why) || (class == "failed" && r.contains("could not check")), "{class} {op} {sender_first}: {r}");
    }
    // the batch op's own refusal, whatever else is right
    let batch = answer_decision_as(&mut k, &ask, &answer, "proceed", to.clone(), "asks.decide", false, false);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, batch, &ask))).contains("asks.decide1"));

    // a body desk-core changed after the owner signed
    let d5 = answer_decision(&mut k, &ask, &answer, "proceed");
    let changed = Frame { body: json!({"text": "Skiing in the mountains, 3-17 Jan."}), ..answer.clone() };
    assert!(refused(k.s.handle(&answer_req(&k, &group, &changed, d5, &ask))).contains("not the one the owner signed"));
}

#[test]
fn statements_carry_what_the_owner_approved() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": b64(&[1; 32])}));
    let ts = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64;
    let ok = json!({"op": "statement", "kind": "rejoin", "approval": a,
                    "body": {"group": b64(&[1; 32]), "old_leaf": 1, "ts": ts, "nonce": "abc"}});
    let r = k.s.handle(&ok).unwrap();
    let st = &r["statement"];
    let sig = unb64(r["sig"].as_str().unwrap()).unwrap();
    let msg = suslik_fedproto::labels::with_label("suslik-statement-rejoin-v1", &dcbor::encode(st).unwrap());
    assert!(ed25519_verify(&k.s.root_pub(), &msg, &sig));
    let b = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": b64(&[1; 32])}));
    let other = json!({"op": "statement", "kind": "rejoin", "approval": b,
                       "body": {"group": b64(&[2; 32]), "old_leaf": 1, "ts": ts, "nonce": "abd"}});
    assert!(refused(k.s.handle(&other)).contains("group"));
    assert!(refused(k.s.handle(&json!({"op": "statement", "kind": "root.rotate", "body": {}, "approval": {}}))).contains("not supported"));
}

#[test]
fn the_root_is_sealed_to_the_recovery_key_once_the_chains_are_accepted() {
    let dir = std::env::temp_dir().join(format!("fed-signer-{}", rand::random::<u64>()));
    let mut w = Writer::new(&dir.join("circles"));
    let cfg = || Config { key_dir: dir.join("key"), circles_dir: dir.join("circles"), endpoint: EP.into(), sealed_dir: Some(dir.join("sealed")) };
    let s = Signer::open(cfg()).unwrap();
    // a first start: no marks yet, so nothing is sealed to chains nobody accepted
    assert!(!s.backup_root(1).unwrap());
    assert!(!dir.join("sealed/root.sealed").exists());
    w.append("askers", "root.pin", &s.fp(), json!({}));
    first_run(&dir.join("circles"), &mut w, "fed-signer");
    assert!(s.backup_root(1).unwrap());
    let out: Value = serde_json::from_slice(&std::fs::read(dir.join("sealed/root.sealed")).unwrap()).unwrap();
    assert_eq!(out["fp"], json!(s.fp()));
    let seed = suslik_fedproto::seal::open(&Writer::recovery_seed(), "root", out["sealed"].as_str().unwrap()).unwrap();
    let key = SigningKey::from_bytes(&seed.try_into().unwrap());
    assert_eq!(key.verifying_key().to_bytes(), s.root_pub(), "the recovery code restores this very root");
    // and the recovery code alone can still revoke it
    let rev = suslik_fedproto::seal::open(&Writer::recovery_seed(), "revocation", out["revocation"].as_str().unwrap()).unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&rev).unwrap(), s.revocation_notice().unwrap());
    // unchanged recovery key: not rewritten; a lost file is written again
    assert!(!s.backup_root(2).unwrap());
    std::fs::remove_file(dir.join("sealed/root.sealed")).unwrap();
    assert!(s.backup_root(3).unwrap());
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_device_gets_the_one_revocation_wrapped_to_the_key_it_signed_for() {
    let mut k = kit();
    let v: Value = serde_json::from_str(include_str!("../../vectors/revocation-wrap.json")).unwrap();
    let scalar: [u8; 32] = hex::decode(v["scalar_hex"].as_str().unwrap()).unwrap().try_into().unwrap();
    let a = k.w.approval("changes", "peer.revocation", "revocation:device", json!({"agree_pub": v["agree_pub"]}));
    let out = k.s.handle(&json!({"op": "revocation", "approval": a})).unwrap();
    let pt = suslik_fedproto::seal::open_p256(&scalar, suslik_fedproto::seal::REVOCATION_WRAP_INFO, out["wrapped"].as_str().unwrap()).unwrap();
    let notice: Value = serde_json::from_slice(&pt).unwrap();
    assert_eq!(notice, k.s.revocation_notice().unwrap());
    assert_eq!(notice["signed"]["kind"], json!("revoked"));
    let sig: [u8; 64] = unb64(notice["sig"].as_str().unwrap()).unwrap().try_into().unwrap();
    let msg = suslik_fedproto::labels::with_label(suslik_fedproto::labels::REVOCATION, &dcbor::encode(&notice["signed"]).unwrap());
    assert!(ed25519_verify(&k.s.root_pub(), &msg, &sig));
    // the same approval cannot be used twice, and nothing comes without one
    assert!(refused(k.s.handle(&json!({"op": "revocation", "approval": a}))).contains("already used"));
    let other = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    assert!(refused(k.s.handle(&json!({"op": "revocation", "approval": other}))).contains("peer.revocation"));
}
