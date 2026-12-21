// SPDX-License-Identifier: AGPL-3.0-only
//! The MLS core between two Susliks, without the network: pairing, a message each way, and the rules.

mod common;
use common::Side;
use federation::mls;
use serde_json::json;
use suslik_fedproto::crypto::b64;
use suslik_fedproto::frame::{new_id, Frame, Kind};

fn token_frame() -> Frame {
    Frame { kind: Kind::DeliveryToken, id: new_id(), re: None, to: None, at: 29_000_000,
            body: json!({"token": b64(&[7; 32])}), cosig: None }
}

#[test]
fn pair_and_exchange_under_x_wing() {
    let mut a = Side::new("alex");
    let mut b = Side::new("dana");
    let (da, db) = (a.db(), b.db());
    // A's owner approves an invite: a one-member group with A as hub
    let inv = a.chains.approval("changes", "peer.invite", "pr_dana", json!({}));
    let (gid, hub_id) = mls::create_group(&da, &a.signer, &inv).unwrap();
    assert_eq!(hub_id.fp(), a.fp);
    // B's owner accepts: a KeyPackage for that group
    let acc = b.chains.approval("changes", "peer.accept", "pr_alex", json!({"group": b64(&gid)}));
    let kp = mls::key_package(&db, &b.signer, &gid, Some(&acc)).unwrap();
    // A adds B (the pairing token admits an unknown root)
    let (kp, bid) = mls::parse_key_package(&da, &kp, &gid).unwrap();
    assert_eq!(bid.fp(), b.fp);
    let (_commit, welcome, leaf) = mls::hub_add(&da, &gid, kp, &bid, "paired").unwrap();
    assert_eq!(leaf, 1);
    // B joins, pinning A's root from the invite
    let hub = mls::join(&db, &welcome, &gid, &a.fp, Some("pr_alex")).unwrap();
    assert_eq!(hub.fp(), a.fp);
    assert_eq!(mls::epoch_auth(&da, &gid).unwrap(), mls::epoch_auth(&db, &gid).unwrap());

    // B → A and A → B
    let f = token_frame();
    let ct = mls::encrypt(&db, &gid, &f).unwrap();
    let (g2, _, pm) = mls::header(&ct).unwrap();
    assert_eq!(g2, gid);
    match mls::process(&da, &gid, pm).unwrap() {
        mls::Processed::App { sender, frame } => {
            assert_eq!(sender.fp(), b.fp);
            assert_eq!(*frame, f);
        }
        _ => panic!("expected an application message"),
    }
    let ct = mls::encrypt(&da, &gid, &f).unwrap();
    let (_, _, pm) = mls::header(&ct).unwrap();
    assert!(matches!(mls::process(&db, &gid, pm).unwrap(), mls::Processed::App { .. }));

    // a replayed message is not processed twice
    let (_, _, pm) = mls::header(&ct).unwrap();
    assert!(mls::process(&db, &gid, pm).is_err(), "replay must fail");

    // the wire uses X-Wing
    let g = mls::load_group(&da, &gid).unwrap();
    assert_eq!(u16::from(g.ciphersuite()), suslik_fedproto::SUITE);
    let _ = (&mut a, &mut b);
}
