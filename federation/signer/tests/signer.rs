// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer signs only what the owner approved (docs/CIRCLES.md §10.4, §9.2, §16.5).

use ed25519_dalek::{Signer as _, SigningKey};
use fed_signer::{Config, Signer};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use suslik_fedproto::approval::{leaf_hash, testsign, CHAINS};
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
    /// when set, the signer reads the time from here (unix ms), also after `edit_ledger` restarts it
    clock: Option<Arc<AtomicI64>>,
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
    Kit { dir, w, s, peer_root, peer_fp, draft_check, clock: None }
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
    let (sender, page, verdict) = answer_leaves(k, ask, answer, verdict_class, to, |_, _, _| ());
    (decide(k, sender, page), verdict)
}

/// The decision under `op`: page leaf 0 and sender leaf 1, or the other way round (`sender_first`); `second` is the
/// owner's second step on a held verdict.
#[allow(clippy::too_many_arguments)]
fn answer_decision_as(k: &mut Kit, ask: &Frame, answer: &Frame, verdict_class: &str, to: Value, op: &str, sender_first: bool,
                      second: bool) -> (Value, Value) {
    let (sender, page, verdict) = answer_leaves(k, ask, answer, verdict_class, to, |_, s, _| {
        if second {
            s["second"] = json!(true);
        }
    });
    (decide_as(k, op, sender, page, sender_first), verdict)
}

/// The sender and page leaves and draft-check's verdict for an answer. `tweak` may change the page, the sender leaf
/// or the verdict object first; the sender's `page_leaf` and `check` then name them unless it set those itself.
fn answer_leaves(k: &Kit, ask: &Frame, answer: &Frame, verdict_class: &str, to: Value,
                 tweak: impl FnOnce(&mut Value, &mut Value, &mut Value)) -> (Value, Value, Value) {
    let body_sha = hex::encode(h(&[&dcbor::encode(&answer.body).unwrap()]));
    let ask_sha = hex::encode(h(&[&ask.encode()]));
    let mut vobj = json!({"v": 1, "k": "verdict", "body_sha256": body_sha, "class": verdict_class, "detail": "", "at": 1});
    let mut page = json!({"t": "decision.page", "salt": b64(&[1; 16]), "ask": ask.id, "ask_sha256": ask_sha, "body_sha256": body_sha,
                          "to": to, "heads_approvers": k.w.heads["approvers"]});
    let mut sender = json!({"t": "decision.sender", "salt": b64(&[2; 16]), "ask": ask.id, "ask_sha256": ask_sha, "do": "send",
                            "kind": "owner", "card_sha256": "00".repeat(32), "to": to, "body_sha256": body_sha,
                            "preview_sha256": body_sha, "body": answer.body});
    tweak(&mut page, &mut sender, &mut vobj);
    let venc = dcbor::encode(&vobj).unwrap();
    if sender.get("page_leaf").is_none() {
        sender["page_leaf"] = json!(hex::encode(leaf_hash(&page).unwrap()));
    }
    if sender.get("check").is_none() {
        sender["check"] = json!(hex::encode(h(&[&venc])));
    }
    let mut vmsg = b"suslik-draft-check-verdict-v1".to_vec();
    vmsg.extend_from_slice(&h(&[&venc]));
    let verdict = json!({"obj": vobj, "sig": b64(&testkeys::sign(&k.draft_check, &vmsg)), "by": "draft-check"});
    (sender, page, verdict)
}

/// One card's decision (asks.decide1, page leaf 0, sender leaf 1), as desk-core's outbound item carries it.
fn decide(k: &mut Kit, sender: Value, page: Value) -> Value {
    decide_as(k, "asks.decide1", sender, page, false)
}

fn decide_as(k: &mut Kit, op: &str, sender: Value, page: Value, sender_first: bool) -> Value {
    let (w, si, pi) = if sender_first { (k.w.sign_leaves(op, &[sender, page]), 0, 1) } else { (k.w.sign_leaves(op, &[page, sender]), 1, 0) };
    json!({"env": w["env"], "sender": w["leaves"][si], "page": w["leaves"][pi], "sig": w["sig"]})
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
    assert!(refused(k.s.handle(&answer_req(&k, &group, &moved, d2, &other))).starts_with("wrong_ask:"), "the leaves name the first ask");
    // its leaves renamed for the other ask, the first ask's hash still in them
    let oid = json!(other.id);
    let (s, p, v) = answer_leaves(&k, &ask, &moved, "proceed", members(&k), move |p: &mut Value, s: &mut Value, _| {
        p["ask"] = oid.clone();
        s["ask"] = oid;
    });
    let d3 = decide(&mut k, s, p);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &moved, (d3, v), &other))).contains("another ask"));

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

fn cfg(dir: &Path) -> Config {
    Config { key_dir: dir.join("key"), circles_dir: dir.join("circles"), endpoint: EP.into(), sealed_dir: None }
}

fn now_ms() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64
}

const HOUR_MS: i64 = 3600 * 1000;
const DAY_S: u64 = 24 * 3600;

/// An approval the owner's device signed at `ts` (ms) against the current heads; `id` replaces the envelope's id.
fn approval_at(k: &Kit, op: &str, body: Value, ts: i64, id: Option<&str>) -> Value {
    let hs = CHAINS.map(|c| k.w.heads[c].clone());
    let mut env = testsign::env(&k.w.approver, op, [&hs[0], &hs[1], &hs[2], &hs[3]], ts, 1);
    if let Some(id) = id {
        env.insert("id".into(), json!(id));
    }
    testsign::sign(&k.w.approver, &env, &[testsign::change("changes", op, "pr_dana", 0, body)])
}

/// Change fed-signer's ledger on its volume, then start it again.
fn edit_ledger(k: &mut Kit, f: impl FnOnce(&mut Value)) {
    let p = k.dir.join("key/ledger.json");
    let mut l: Value = match std::fs::read(&p) {
        Ok(b) => serde_json::from_slice(&b).unwrap(),
        Err(_) => json!({"groups": {}, "used": {}, "bound": {}}),
    };
    f(&mut l);
    std::fs::write(&p, serde_json::to_vec(&l).unwrap()).unwrap();
    restart(k);
}

/// Start fed-signer again on the same volume, on the kit's clock if it has one.
fn restart(k: &mut Kit) {
    let s = Signer::open(cfg(&k.dir)).unwrap();
    k.s = match &k.clock {
        Some(c) => {
            let c = c.clone();
            s.with_clock(move || c.load(Ordering::SeqCst))
        }
        None => s,
    };
}

/// A kit whose signer's clock stands still at the real time now (unix ms), until the test moves it.
fn clocked_kit() -> (Kit, Arc<AtomicI64>) {
    let mut k = kit();
    let c = Arc::new(AtomicI64::new(now_ms()));
    k.clock = Some(c.clone());
    restart(&mut k);
    (k, c)
}

fn nonce_key(a: &Value) -> String {
    format!("{}:{}", a["env"]["key"].as_str().unwrap(), a["env"]["nonce"].as_str().unwrap())
}

#[test]
fn an_approval_counts_from_five_minutes_ahead_to_a_day_old() {
    let mut k = kit();
    let t = now_ms();
    let inv = |k: &Kit, ts| approval_at(k, "peer.invite", json!({}), ts, None);
    k.s.handle(&leaf_req(&[1; 32], inv(&k, t - 23 * HOUR_MS))).unwrap();
    k.s.handle(&leaf_req(&[2; 32], inv(&k, t + 60_000))).unwrap();
    assert!(refused(k.s.handle(&leaf_req(&[3; 32], inv(&k, t - 25 * HOUR_MS)))).contains("expired"));
    assert!(refused(k.s.handle(&leaf_req(&[4; 32], inv(&k, t + 6 * 60_000)))).contains("future"));
}

#[test]
fn a_used_approval_stays_used_across_restarts_for_two_days() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a.clone())).unwrap();
    k.s = Signer::open(cfg(&k.dir)).unwrap();
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], a))).contains("already used"));
    // a nonce used 47 hours ago is still remembered; one used 49 hours ago is forgotten
    let b = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let c = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let t = now_ms();
    edit_ledger(&mut k, |l| {
        l["used"][nonce_key(&b)] = json!(t - 47 * HOUR_MS);
        l["used"][nonce_key(&c)] = json!(t - 49 * HOUR_MS);
    });
    assert!(refused(k.s.handle(&leaf_req(&[2; 32], b))).contains("already used"));
    k.s.handle(&leaf_req(&[3; 32], c)).unwrap();
}

#[test]
fn a_root_key_that_cannot_be_read_is_never_replaced() {
    let dir = std::env::temp_dir().join(format!("fed-signer-{}", rand::random::<u64>()));
    let first = Signer::open(cfg(&dir)).unwrap().fp();
    assert_eq!(Signer::open(cfg(&dir)).unwrap().fp(), first, "the same root on every start");
    std::fs::remove_file(dir.join("key/root.key")).unwrap();
    std::fs::create_dir_all(dir.join("key/root.key")).unwrap();
    assert!(Signer::open(cfg(&dir)).is_err());
    let made: Vec<_> = std::fs::read_dir(dir.join("key")).unwrap().map(|e| e.unwrap().file_name()).collect();
    assert!(made.iter().all(|n| n != "root.tmp"), "no fresh key was written: {made:?}");
}

#[test]
fn a_leaf_certificate_may_run_exactly_thirty_days() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let mut req = leaf_req(&[1; 32], a);
    req["not_after"] = json!(now() + 30 * DAY_S);
    k.s.handle(&req).unwrap();
}

#[test]
fn one_approval_certifies_one_group() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    let id = a["env"]["id"].as_str().unwrap().to_owned();
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    // another envelope the owner signed under the same approval id: the same group again, never another
    let same = approval_at(&k, "peer.invite", json!({}), now_ms(), Some(&id));
    k.s.handle(&leaf_req(&[1; 32], same)).unwrap();
    let other = approval_at(&k, "peer.invite", json!({}), now_ms(), Some(&id));
    assert!(refused(k.s.handle(&leaf_req(&[2; 32], other))).contains("another group"));
    // a group certified under one approval is not certified again under another, except by a rejoin
    let g1 = b64(&[1; 32]);
    let acc = k.w.approval("changes", "peer.accept", "pr_dana", json!({"group": g1}));
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], acc))).contains("already certified"));
    let rej = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": g1}));
    k.s.handle(&leaf_req(&[1; 32], rej)).unwrap();
}

#[test]
fn a_renewal_comes_seven_days_after_the_last_certificate() {
    let mut k = kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    let g = b64(&[1; 32]);
    let t = now();
    edit_ledger(&mut k, |l| l["groups"][&g]["issued"] = json!([t - 7 * DAY_S + 120]));
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], Value::Null))).contains("7 days"));
    edit_ledger(&mut k, |l| l["groups"][&g]["issued"] = json!([t - 7 * DAY_S - 5]));
    k.s.handle(&leaf_req(&[1; 32], Value::Null)).unwrap();
    assert!(refused(k.s.handle(&leaf_req(&[1; 32], Value::Null))).contains("7 days"));
}

fn statement_body(group: &str, nonce: &str) -> Value {
    json!({"group": group, "old_leaf": 1, "ts": now_ms(), "nonce": nonce})
}

#[test]
fn only_an_approved_rejoin_lets_one_rejoin_statement_follow_within_ten_minutes() {
    let mut k = kit();
    let g = b64(&[1; 32]);
    let rejoin = |g: &str, n: &str| json!({"op": "statement", "kind": "rejoin", "body": statement_body(g, n)});
    // a certificate from an invite is not a rejoin
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    assert!(refused(k.s.handle(&rejoin(&g, "n1"))).contains("no approved rejoin"));
    let r = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": g}));
    k.s.handle(&leaf_req(&[1; 32], r)).unwrap();
    // it does not let any other statement through without an approval
    let welcome = json!({"op": "statement", "kind": "welcome", "body": statement_body(&g, "n2")});
    assert!(refused(k.s.handle(&welcome)).contains("approval"));
    let out = k.s.handle(&rejoin(&g, "n3")).unwrap();
    let msg = suslik_fedproto::labels::with_label("suslik-statement-rejoin-v1", &dcbor::encode(&out["statement"]).unwrap());
    assert!(ed25519_verify(&k.s.root_pub(), &msg, &unb64(out["sig"].as_str().unwrap()).unwrap()));
    assert!(refused(k.s.handle(&rejoin(&g, "n4"))).contains("no approved rejoin"), "once");
    // and not after ten minutes
    let r = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": g}));
    k.s.handle(&leaf_req(&[1; 32], r)).unwrap();
    let t = now();
    edit_ledger(&mut k, |l| l["groups"][&g]["rejoin_at"] = json!(t - 700));
    assert!(refused(k.s.handle(&rejoin(&g, "n5"))).contains("no approved rejoin"));
    let r = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": g}));
    k.s.handle(&leaf_req(&[1; 32], r)).unwrap();
    edit_ledger(&mut k, |l| l["groups"][&g]["rejoin_at"] = json!(t - 500));
    k.s.handle(&rejoin(&g, "n6")).unwrap();
}

#[test]
fn every_statement_kind_is_signed_under_its_own_approval() {
    let mut k = kit();
    let ep2 = "https://fed2.alex.example/federation/v1";
    let g = b64(&[1; 32]);
    for (kind, op, approved, label) in [
        ("endpoint.moved", "peer.endpoint", json!({"endpoint": ep2}), "suslik-statement-endpoint-moved-v1"),
        ("welcome", "peer.add", json!({"group": g}), "suslik-statement-welcome-v1"),
        ("keypackage.request", "peer.add", json!({"group": g}), "suslik-statement-keypackage-request-v1"),
    ] {
        let a = k.w.approval("changes", op, "pr_dana", approved.clone());
        let mut body = approved.clone();
        body["ts"] = json!(now_ms());
        body["nonce"] = json!(kind);
        let out = k.s.handle(&json!({"op": "statement", "kind": kind, "approval": a, "body": body})).unwrap();
        let msg = suslik_fedproto::labels::with_label(label, &dcbor::encode(&out["statement"]).unwrap());
        assert!(ed25519_verify(&k.s.root_pub(), &msg, &unb64(out["sig"].as_str().unwrap()).unwrap()), "{kind}");
        // another op's approval does not do
        let wrong = k.w.approval("changes", "peer.rejoin", "pr_dana", approved);
        assert!(refused(k.s.handle(&json!({"op": "statement", "kind": kind, "approval": wrong, "body": body}))).contains("approval is for"));
    }
}

#[test]
fn a_statement_is_fresh_and_has_a_nonce() {
    let mut k = kit();
    let g = b64(&[1; 32]);
    let t = now_ms();
    for (ts, nonce, ok) in [(t - 5 * 60_000, Some("a"), true), (t + 5 * 60_000, Some("b"), true), (t - 11 * 60_000, Some("c"), false),
                            (t + 11 * 60_000, Some("d"), false), (t, None, false)] {
        let a = k.w.approval("changes", "peer.add", "pr_dana", json!({"group": g}));
        let mut body = json!({"group": g, "ts": ts});
        if let Some(n) = nonce {
            body["nonce"] = json!(n);
        }
        let r = k.s.handle(&json!({"op": "statement", "kind": "welcome", "approval": a, "body": body}));
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("fresh ts"), "{body}");
        }
    }
}

#[test]
fn an_ask_names_its_peer_and_a_reply_its_proposal() {
    let mut k = kit();
    let group = [4u8; 32];
    let peer = k.peer_fp.clone();
    let req = |f: &Frame, a: Value| json!({"op": "cosign", "group": b64(&group), "frame": f.to_value(), "recipients": [peer], "approval": a});
    let approve = |k: &mut Kit, f: &Frame, extra: Value| {
        let mut b = json!({"peer": k.peer_fp, "type": f.kind.as_str(), "body_sha256": hex::encode(h(&[&dcbor::encode(&f.body).unwrap()]))});
        for (x, v) in extra.as_object().unwrap() {
            b[x] = v.clone();
        }
        k.w.approval("changes", "peer.ask", "pr_dana", b)
    };
    // `to`, when set, is the approved peer
    let f = Frame { to: Some(peer.clone()), ..ask_frame("Lunch on Friday?") };
    let a = approve(&mut k, &f, json!({}));
    k.s.handle(&req(&f, a)).unwrap();
    let f = Frame { to: Some("ab".repeat(32)), ..ask_frame("Lunch on Friday?") };
    let a = approve(&mut k, &f, json!({}));
    assert_eq!(refused(k.s.handle(&req(&f, a))), "to");
    // an ask may follow up an earlier message without the approval naming it
    let f = Frame { re: Some(new_id()), ..ask_frame("And on Saturday?") };
    let a = approve(&mut k, &f, json!({}));
    k.s.handle(&req(&f, a)).unwrap();
    // a proposal reply answers exactly the proposal the owner approved it for
    let p = new_id();
    let reply = Frame { kind: Kind::ProposalReply, id: new_id(), re: Some(p.clone()), to: None, at: 29_000_000,
                        body: json!({"slots": [[29_000_100, 60]]}), cosig: None };
    let a = approve(&mut k, &reply, json!({"re": p}));
    k.s.handle(&req(&reply, a)).unwrap();
    let a = approve(&mut k, &reply, json!({"re": new_id()}));
    assert_eq!(refused(k.s.handle(&req(&reply, a))), "re");
}

/// An inbound ask, co-signed by the peer's root, and an owner-written answer to it.
fn ask_and_answer(k: &Kit, group: &[u8]) -> (Frame, Frame) {
    let mut ask = ask_frame("What are you up to in January?");
    ask.cosig = Some(k.peer_root.sign(&ask.cosig_input(group, &[k.s.fp()])).to_bytes().to_vec());
    let answer = Frame { kind: Kind::Answer, id: new_id(), re: Some(ask.id.clone()), to: None, at: 29_000_100,
                         body: json!({"text": "Skiing, mostly."}), cosig: None };
    (ask, answer)
}

fn members(k: &Kit) -> Value {
    json!({"channel": "group", "asker": "as_dana", "person": "pr_dana", "members": [k.peer_fp]})
}

#[test]
fn an_answer_needs_page_and_sender_leaves_that_agree() {
    let mut k = kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    let other_to = json!({"channel": "group", "asker": "as_dana", "person": "pr_dana"});
    type Tweak = Box<dyn FnOnce(&mut Value, &mut Value, &mut Value)>;
    let later = new_id();
    let cases: Vec<(&str, &str, Tweak)> = vec![
        ("page_leaf names another page", "page_leaf_mismatch", Box::new(|_, s: &mut Value, _| s["page_leaf"] = json!("00".repeat(32)))),
        ("the page's body differs", "page_leaf_mismatch", Box::new(|p: &mut Value, _, _| p["body_sha256"] = json!("11".repeat(32)))),
        ("the page's ask hash differs", "page_leaf_mismatch", Box::new(|p: &mut Value, _, _| p["ask_sha256"] = json!("22".repeat(32)))),
        ("the page's recipient differs", "page_leaf_mismatch", Box::new(move |p: &mut Value, _, _| p["to"] = other_to)),
        ("the page names another ask", "page_leaf_mismatch", Box::new(|p: &mut Value, _, _| p["ask"] = json!("ak_other"))),
        ("the page's approvers head is another", "page_leaf_mismatch", Box::new(|p: &mut Value, _, _| p["heads_approvers"] = json!("33".repeat(32)))),
        ("the page has no ask", "bad_leaf", Box::new(|p: &mut Value, _, _| { p.as_object_mut().unwrap().remove("ask"); })),
        ("the page has a field more", "bad_leaf", Box::new(|p: &mut Value, _, _| p["parts"] = json!(1))),
        // both leaves agree, on a later ask: the owner's answer may not be moved to it, even with the same words
        ("both leaves name a later ask", "wrong_ask", Box::new(move |p: &mut Value, s: &mut Value, _| {
            p["ask"] = json!(later);
            s["ask"] = json!(later);
        })),
    ];
    for (why, code, tweak) in cases {
        let (s, p, v) = answer_leaves(&k, &ask, &answer, "proceed", to.clone(), tweak);
        let d = decide(&mut k, s, p);
        let r = refused(k.s.handle(&answer_req(&k, &group, &answer, (d, v), &ask)));
        assert!(r.starts_with(&format!("{code}:")), "{why}: {r}");
    }
    // exactly the two leaves: a third rides along in a plain approval
    let (s, p, v) = answer_leaves(&k, &ask, &answer, "proceed", to.clone(), |_, _, _| ());
    let extra = json!({"t": "decision.sender", "salt": b64(&[3; 16])});
    let plain = k.w.sign_leaves("asks.decide1", &[p.clone(), s.clone(), extra]);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, (plain, v.clone()), &ask))).contains("exactly"));
    // the same two leaves as a plain approval are fine
    let plain = k.w.sign_leaves("asks.decide1", &[p, s]);
    k.s.handle(&answer_req(&k, &group, &answer, (plain, v), &ask)).unwrap();
}

#[test]
fn an_answer_replies_to_a_co_signed_ask_and_goes_only_to_its_asker() {
    let mut k = kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    // an answer whose `re` is not the inbound ask
    let stray = Frame { re: Some(new_id()), ..answer.clone() };
    let re = json!(stray.re);
    let (s, p, v) = answer_leaves(&k, &ask, &stray, "proceed", to.clone(), move |p: &mut Value, s: &mut Value, _| {
        p["ask"] = re.clone();
        s["ask"] = re;
    });
    let d = decide(&mut k, s, p);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &stray, (d, v), &ask))).contains("not a reply"));
    // an "answer" to a proposal
    let mut prop = Frame { kind: Kind::Proposal, body: json!({"slots": [[29_000_100, 60]]}), ..ask_frame("x") };
    prop.cosig = Some(k.peer_root.sign(&prop.cosig_input(&group, &[k.s.fp()])).to_bytes().to_vec());
    let to_prop = Frame { re: Some(prop.id.clone()), ..answer.clone() };
    let (s, p, v) = answer_leaves(&k, &prop, &to_prop, "proceed", to.clone(), |_, _, _| ());
    let d = decide(&mut k, s, p);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &to_prop, (d, v), &prop))).contains("not a reply"));
    // recipients and members agreeing on someone other than the asker
    let stranger = "ab".repeat(32);
    let to_stranger = json!({"channel": "group", "asker": "as_dana", "person": "pr_dana", "members": [stranger]});
    let d = answer_decision_to(&mut k, &ask, &answer, "proceed", to_stranger);
    let mut req = answer_req(&k, &group, &answer, d, &ask);
    req["recipients"] = json!([stranger]);
    assert!(refused(k.s.handle(&req)).contains("recipient"));
}

#[test]
fn draft_checks_verdict_is_its_own_and_a_held_one_needs_a_second_yes() {
    let mut k = kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    // held, and the owner confirmed a second time
    let (s, p, v) = answer_leaves(&k, &ask, &answer, "held", to.clone(), |_, s: &mut Value, _| s["second"] = json!(true));
    let d = decide(&mut k, s, p);
    k.s.handle(&answer_req(&k, &group, &answer, (d, v), &ask)).unwrap();
    // a verdict not by draft-check
    let (s, p, mut v) = answer_leaves(&k, &ask, &answer, "proceed", to.clone(), |_, _, _| ());
    v["by"] = json!("desk-core");
    let d = decide(&mut k, s, p);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, (d, v), &ask))).contains("not a draft-check verdict"));
    // a draft-check object that is not a verdict, signed and named
    let (s, p, v) = answer_leaves(&k, &ask, &answer, "proceed", to.clone(), |_, _, o: &mut Value| o["k"] = json!("note"));
    let d = decide(&mut k, s, p);
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, (d, v), &ask))).contains("not a draft-check verdict"));
}

#[test]
fn the_socket_answers_line_by_line_and_bounds_requests() {
    use std::io::{BufRead, BufReader, Write};
    let dir = std::env::temp_dir().join(format!("fed-signer-{}", rand::random::<u64>()));
    let s = std::sync::Mutex::new(Signer::open(cfg(&dir)).unwrap());
    let fp = s.lock().unwrap().fp();
    let (a, b) = std::os::unix::net::UnixStream::pair().unwrap();
    let t = std::thread::spawn(move || fed_signer::serve_conn(&s, a));
    let mut r = BufReader::new(b.try_clone().unwrap());
    let mut w = b;
    let mut ask = |w: &mut std::os::unix::net::UnixStream, line: &str| {
        w.write_all(line.as_bytes()).unwrap();
        let mut out = String::new();
        r.read_line(&mut out).unwrap();
        serde_json::from_str::<Value>(&out).unwrap()
    };
    let out = ask(&mut w, "{\"op\":\"identity\"}\n");
    assert_eq!((out["ok"].clone(), out["result"]["fp"].clone()), (json!(true), json!(fp)));
    assert_eq!(ask(&mut w, "not json\n")["error"], json!("not JSON"));
    assert_eq!(ask(&mut w, "{\"op\":\"x\"}\n")["error"], json!("unknown op"));
    // several large requests on one connection, together over 256 KiB
    for _ in 0..3 {
        let big = format!("{}\n", json!({"op": "identity", "pad": "x".repeat(100_000)}));
        assert_eq!(ask(&mut w, &big)["ok"], json!(true));
    }
    // one request over 256 KiB: refused, and the connection closes
    let mut huge = vec![b' '; fed_signer::MAX_REQUEST + 10];
    huge.push(b'\n');
    let _ = w.write_all(&huge);
    let mut out = String::new();
    r.read_line(&mut out).unwrap();
    assert_eq!(serde_json::from_str::<Value>(&out).unwrap()["error"], json!("request too large"));
    t.join().unwrap();
}

// Each window at its exact edge, on a clock the test holds still: the limit itself, 1 ms (or 1 s) inside and outside.

#[test]
fn an_approval_counts_from_exactly_five_minutes_ahead_to_exactly_a_day_old() {
    let (mut k, clock) = clocked_kit();
    let t = clock.load(Ordering::SeqCst);
    for (n, (ts, ok)) in [(t - 24 * HOUR_MS, true), (t - 24 * HOUR_MS + 1, true), (t - 24 * HOUR_MS - 1, false),
                          (t + 5 * 60_000, true), (t + 5 * 60_000 - 1, true), (t + 5 * 60_000 + 1, false)].into_iter().enumerate() {
        let a = approval_at(&k, "peer.invite", json!({}), ts, None);
        let r = k.s.handle(&leaf_req(&[n as u8 + 1; 32], a));
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("expired or from the future"), "ts {}", ts - t);
        }
    }
}

#[test]
fn a_used_nonce_is_kept_for_exactly_forty_eight_hours() {
    let (mut k, clock) = clocked_kit();
    let t = clock.load(Ordering::SeqCst);
    let keep = 48 * HOUR_MS;
    for (n, (age, remembered)) in [(keep - 1, true), (keep, false), (keep + 1, false)].into_iter().enumerate() {
        let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
        edit_ledger(&mut k, |l| l["used"][nonce_key(&a)] = json!(t - age));
        let r = k.s.handle(&leaf_req(&[n as u8 + 1; 32], a));
        if remembered {
            assert!(refused(r).contains("already used"), "used {age} ms ago");
        } else {
            r.unwrap();
        }
    }
}

#[test]
fn a_renewal_comes_exactly_seven_days_after_the_last_certificate() {
    let (mut k, clock) = clocked_kit();
    let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
    k.s.handle(&leaf_req(&[1; 32], a)).unwrap();
    let g = b64(&[1; 32]);
    let now = clock.load(Ordering::SeqCst) as u64 / 1000;
    for (since, ok) in [(7 * DAY_S - 1, false), (7 * DAY_S, true), (7 * DAY_S + 1, true)] {
        edit_ledger(&mut k, |l| l["groups"][&g]["issued"] = json!([now - since]));
        let r = k.s.handle(&leaf_req(&[1; 32], Value::Null));
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("7 days"), "{since} s after");
        }
    }
}

#[test]
fn a_leaf_certificate_ends_after_now_and_at_most_exactly_thirty_days_on() {
    let (mut k, clock) = clocked_kit();
    let now = clock.load(Ordering::SeqCst) as u64 / 1000;
    for (n, (not_after, ok)) in [(now, false), (now + 1, true), (now + 30 * DAY_S - 1, true), (now + 30 * DAY_S, true),
                                 (now + 30 * DAY_S + 1, false)].into_iter().enumerate() {
        let a = k.w.approval("changes", "peer.invite", "pr_dana", json!({}));
        let mut req = leaf_req(&[n as u8 + 1; 32], a);
        req["not_after"] = json!(not_after);
        let r = k.s.handle(&req);
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("30 days"), "not_after now+{}", not_after - now);
        }
    }
}

#[test]
fn a_rejoin_statement_follows_its_certificate_within_exactly_ten_minutes() {
    let (mut k, clock) = clocked_kit();
    let g = b64(&[1; 32]);
    let now = clock.load(Ordering::SeqCst) as u64 / 1000;
    for (n, (since, ok)) in [(599, true), (600, true), (601, false)].into_iter().enumerate() {
        let r = k.w.approval("changes", "peer.rejoin", "pr_dana", json!({"group": g}));
        k.s.handle(&leaf_req(&[1; 32], r)).unwrap();
        edit_ledger(&mut k, |l| l["groups"][&g]["rejoin_at"] = json!(now - since));
        let mut body = statement_body(&g, &format!("n{n}"));
        body["ts"] = json!(clock.load(Ordering::SeqCst));
        let r = k.s.handle(&json!({"op": "statement", "kind": "rejoin", "body": body}));
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("no approved rejoin"), "{since} s after");
        }
    }
}

#[test]
fn a_statement_is_within_exactly_ten_minutes_of_now() {
    let (mut k, clock) = clocked_kit();
    let g = b64(&[1; 32]);
    let t = clock.load(Ordering::SeqCst);
    let edge = 10 * 60_000;
    for (n, (ts, ok)) in [(t - edge, true), (t - edge + 1, true), (t - edge - 1, false),
                          (t + edge, true), (t + edge - 1, true), (t + edge + 1, false)].into_iter().enumerate() {
        let a = k.w.approval("changes", "peer.add", "pr_dana", json!({"group": g}));
        let body = json!({"group": g, "ts": ts, "nonce": format!("n{n}")});
        let r = k.s.handle(&json!({"op": "statement", "kind": "welcome", "approval": a, "body": body}));
        if ok {
            r.unwrap();
        } else {
            assert!(refused(r).contains("fresh ts"), "ts {}", ts - t);
        }
    }
}

/// desk-core's suspension, as the second line holds it: a hold on new answers, checked after every other reason, given
/// back (the same signed decision goes once lifted), outlasting a repeated asker.peer, never hiding a revoke.
#[test]
fn a_suspended_askers_answer_is_held_last_and_goes_once_lifted() {
    let mut k = kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    let suspend = |k: &mut Kit, on: bool| {
        k.w.append("askers", "asker.suspend", "as_dana", json!({"on": on}));
    };
    suspend(&mut k, true);
    // held, with its code, and the decision is not used up
    let d = answer_decision_to(&mut k, &ask, &answer, "proceed", to.clone());
    let r = refused(k.s.handle(&answer_req(&k, &group, &answer, d.clone(), &ask)));
    assert!(r.starts_with("asker_suspended:"), "{r}");
    // every other reason still shows while suspended: a held verdict without the second step, another recipient
    let d2 = answer_decision_to(&mut k, &ask, &answer, "held", to.clone());
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, d2, &ask))).contains("second confirmation"));
    let d3 = answer_decision_to(&mut k, &ask, &answer, "proceed", json!({"channel": "group", "asker": "as_other", "person": "pr_dana"}));
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, d3, &ask))).contains("recipient"));
    // a repeated asker.peer keeps the suspension
    k.w.append("askers", "asker.peer", "as_dana", json!({"person": "pr_dana", "root": k.peer_fp}));
    let d4 = answer_decision_to(&mut k, &ask, &answer, "proceed", to.clone());
    assert!(refused(k.s.handle(&answer_req(&k, &group, &answer, d4, &ask))).starts_with("asker_suspended:"));
    // lifted: the very decision that was held is co-signed now
    suspend(&mut k, false);
    let ok = k.s.handle(&answer_req(&k, &group, &answer, d, &ask)).unwrap();
    assert!(ed25519_verify(&k.s.root_pub(), &answer.cosig_input(&group, &[k.peer_fp.clone()]),
                           &unb64(ok["cosig"].as_str().unwrap()).unwrap()));
    // suspended and revoked: the revoke is the reason
    suspend(&mut k, true);
    k.w.append("askers", "asker.revoke", "as_dana", json!({}));
    let d5 = answer_decision_to(&mut k, &ask, &answer, "proceed", to.clone());
    let r5 = refused(k.s.handle(&answer_req(&k, &group, &answer, d5, &ask)));
    assert!(r5.contains("revoked") && !r5.contains("asker_suspended"), "{r5}");
}

/// A repeat of a co-signed answer (its reply was lost, or federation died before queueing it): the same decision for the
/// very same frame gets the same co-signature, through every check again; anything else stays used up.
#[test]
fn the_same_decision_for_the_very_same_frame_gets_the_same_co_signature_again() {
    let (mut k, clock) = clocked_kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    let d = answer_decision_to(&mut k, &ask, &answer, "proceed", to);
    let req = answer_req(&k, &group, &answer, d.clone(), &ask);
    let first = k.s.handle(&req).unwrap();
    assert_eq!(k.s.handle(&req).unwrap(), first);
    restart(&mut k);
    assert_eq!(k.s.handle(&req).unwrap(), first, "across a restart");
    // anything different in what would be signed: another id, another minute, another group
    let other_id = Frame { id: new_id(), ..answer.clone() };
    let other_at = Frame { at: answer.at + 1, ..answer.clone() };
    for (why, r) in [("id", answer_req(&k, &group, &other_id, d.clone(), &ask)), ("at", answer_req(&k, &group, &other_at, d.clone(), &ask)),
                     ("group", answer_req(&k, &[9; 32], &answer, d.clone(), &ask))] {
        assert!(refused(k.s.handle(&r)).contains("already used"), "{why}");
    }
    // a suspension in between holds the repeat, and gives nothing else out meanwhile or after
    k.w.append("askers", "asker.suspend", "as_dana", json!({"on": true}));
    assert!(refused(k.s.handle(&req)).starts_with("asker_suspended:"));
    assert!(refused(k.s.handle(&answer_req(&k, &group, &other_id, d.clone(), &ask))).contains("already used"));
    k.w.append("askers", "asker.suspend", "as_dana", json!({"on": false}));
    assert!(refused(k.s.handle(&answer_req(&k, &group, &other_id, d.clone(), &ask))).contains("already used"));
    assert_eq!(k.s.handle(&req).unwrap(), first);
    // a Stop all in between
    let stop = stop_all(&mut k);
    assert!(refused(k.s.handle(&req)).starts_with("stopped:"));
    k.w.append("release", "lift.stop", "stop", json!({"stop": stop}));
    assert_eq!(k.s.handle(&req).unwrap(), first);
    // its age
    let t = clock.load(Ordering::SeqCst);
    clock.store(t + 25 * HOUR_MS, Ordering::SeqCst);
    assert!(refused(k.s.handle(&req)).contains("expired"));
    clock.store(t, Ordering::SeqCst);
    // a revoke
    k.w.append("askers", "asker.revoke", "as_dana", json!({}));
    assert!(refused(k.s.handle(&req)).contains("revoked"));
}

/// Append a `stop.all`; returns the record's hash, which a `lift.stop` names.
fn stop_all(k: &mut Kit) -> String {
    k.w.append("release", "stop.all", "stop", json!({}));
    k.w.heads["release"].clone()
}

#[test]
fn stop_all_holds_every_new_answer_until_each_stop_is_lifted() {
    let mut k = kit();
    let group = [8u8; 32];
    let (ask, answer) = ask_and_answer(&k, &group);
    let to = members(&k);
    let (one, two) = (stop_all(&mut k), stop_all(&mut k));
    let d = answer_decision_to(&mut k, &ask, &answer, "proceed", to);
    let req = answer_req(&k, &group, &answer, d, &ask);
    assert!(refused(k.s.handle(&req)).starts_with("stopped:"));
    k.w.append("release", "lift.stop", "stop", json!({"stop": one}));
    assert!(refused(k.s.handle(&req)).starts_with("stopped:"), "one of two stops is lifted");
    k.w.append("release", "lift.stop", "stop", json!({"stop": two}));
    k.s.handle(&req).unwrap();
}
