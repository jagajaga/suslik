// SPDX-License-Identifier: AGPL-3.0-only
//! The MLS credential and the Authentication Service rules (docs/CIRCLES.md §10.4).
//!
//! A leaf's `BasicCredential` identity is dCBOR of
//!   {v: 1, id: <root fp>, root: <b64 Ed25519 root>, group: <b64 group id>, endpoint: "https://…/federation/v1",
//!    sig_key: <b64 leaf Ed25519 key>, not_after: <unix s>, cert: <b64 root signature>}
//! and `cert` is the root's signature over "suslik-leaf-v1" ‖ dCBOR(the same map without `cert`).
//! Leaf keys are per group, valid at most 30 days.

use crate::crypto::{b64, ed25519_verify, root_fingerprint, unb64};
use crate::dcbor;
use crate::labels;
use serde_json::{json, Value};
use thiserror::Error;

pub const LEAF_MAX_SECS: u64 = 30 * 24 * 3600;
/// An expired leaf is unverified for this long, then the hub removes it.
pub const LEAF_GRACE_SECS: u64 = 7 * 24 * 3600;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum AsError {
    #[error("credential malformed: {0}")]
    Malformed(&'static str),
    #[error("id is not the fingerprint of root")]
    IdMismatch,
    #[error("leaf certificate does not verify under root")]
    BadCert,
    #[error("credential is for another group")]
    WrongGroup,
    #[error("credential names another signature key than the leaf's")]
    WrongSigKey,
    #[error("leaf certificate expired")]
    Expired,
    #[error("leaf certificate lives longer than 30 days")]
    TooLong,
    #[error("root is neither paired nor introduced")]
    UnknownRoot,
    #[error("a successor must keep root, id and endpoint")]
    BadSuccessor,
    #[error("endpoint is not an https federation endpoint")]
    BadEndpoint,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Identity {
    pub id: String,
    pub root: [u8; 32],
    pub group: Vec<u8>,
    pub endpoint: String,
    pub sig_key: [u8; 32],
    pub not_after: u64,
    pub cert: [u8; 64],
}

/// The bytes the root signs for a leaf certificate.
pub fn cert_tbs(id: &str, root: &[u8; 32], group: &[u8], endpoint: &str, sig_key: &[u8; 32], not_after: u64) -> Vec<u8> {
    let m = json!({"v": 1, "id": id, "root": b64(root), "group": b64(group), "endpoint": endpoint,
                   "sig_key": b64(sig_key), "not_after": not_after});
    labels::with_label(labels::LEAF, &dcbor::encode(&m).expect("subset"))
}

/// An endpoint is an https URL ending in /federation/v1, with no credentials, query or fragment.
pub fn valid_endpoint(e: &str) -> bool {
    let Some(rest) = e.strip_prefix("https://") else { return false };
    let Some(host) = rest.strip_suffix("/federation/v1") else { return false };
    !host.is_empty()
        && host.len() <= 253
        && host.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'.' || c == b'-' || c == b':')
        && !host.starts_with(['.', '-'])
}

impl Identity {
    pub fn encode(&self) -> Vec<u8> {
        let m = json!({"v": 1, "id": self.id, "root": b64(&self.root), "group": b64(&self.group),
                       "endpoint": self.endpoint, "sig_key": b64(&self.sig_key), "not_after": self.not_after,
                       "cert": b64(&self.cert)});
        dcbor::encode(&m).expect("subset")
    }

    pub fn decode(b: &[u8]) -> Result<Self, AsError> {
        let v = dcbor::decode(b).map_err(|_| AsError::Malformed("not dCBOR"))?;
        let o = v.as_object().ok_or(AsError::Malformed("not a map"))?;
        if o.len() != 8 || o.get("v").and_then(Value::as_i64) != Some(1) {
            return Err(AsError::Malformed("fields"));
        }
        let bytes = |k: &'static str| o.get(k).and_then(Value::as_str).and_then(unb64).ok_or(AsError::Malformed(k));
        let endpoint = o.get("endpoint").and_then(Value::as_str).ok_or(AsError::Malformed("endpoint"))?.to_owned();
        if !valid_endpoint(&endpoint) {
            return Err(AsError::BadEndpoint);
        }
        Ok(Self {
            id: o.get("id").and_then(Value::as_str).ok_or(AsError::Malformed("id"))?.to_owned(),
            root: bytes("root")?.try_into().map_err(|_| AsError::Malformed("root"))?,
            group: bytes("group")?,
            endpoint,
            sig_key: bytes("sig_key")?.try_into().map_err(|_| AsError::Malformed("sig_key"))?,
            not_after: o.get("not_after").and_then(Value::as_u64).ok_or(AsError::Malformed("not_after"))?,
            cert: bytes("cert")?.try_into().map_err(|_| AsError::Malformed("cert"))?,
        })
    }

    pub fn fp(&self) -> String {
        root_fingerprint(&self.root)
    }

    /// The rules every leaf must pass whatever the group's view of its root; `now` in unix seconds.
    /// `issued_at_most` is `now`: a certificate may not run more than 30 days past the moment it is checked.
    pub fn check(&self, group: &[u8], leaf_sig_key: &[u8], now: u64) -> Result<(), AsError> {
        if self.id != root_fingerprint(&self.root) {
            return Err(AsError::IdMismatch);
        }
        let tbs = cert_tbs(&self.id, &self.root, &self.group, &self.endpoint, &self.sig_key, self.not_after);
        if !ed25519_verify(&self.root, &tbs, &self.cert) {
            return Err(AsError::BadCert);
        }
        if self.group != group {
            return Err(AsError::WrongGroup);
        }
        if self.sig_key.as_slice() != leaf_sig_key {
            return Err(AsError::WrongSigKey);
        }
        if self.not_after <= now {
            return Err(AsError::Expired);
        }
        if self.not_after > now + LEAF_MAX_SECS {
            return Err(AsError::TooLong);
        }
        Ok(())
    }

    /// RFC 9420 §5.3.1's successor rule, tightened: same root, id and endpoint.
    pub fn check_successor(&self, old: &Identity) -> Result<(), AsError> {
        if self.root != old.root || self.id != old.id || self.endpoint != old.endpoint {
            return Err(AsError::BadSuccessor);
        }
        Ok(())
    }
}

#[cfg(any(test, feature = "testkit"))]
pub mod testid {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    pub fn root(seed: u8) -> SigningKey {
        SigningKey::from_bytes(&[seed; 32])
    }

    pub fn make(root: &SigningKey, group: &[u8], endpoint: &str, sig_key: [u8; 32], not_after: u64) -> Identity {
        let rp = root.verifying_key().to_bytes();
        let id = root_fingerprint(&rp);
        let cert = root.sign(&cert_tbs(&id, &rp, group, endpoint, &sig_key, not_after)).to_bytes();
        Identity { id, root: rp, group: group.to_vec(), endpoint: endpoint.into(), sig_key, not_after, cert }
    }
}

#[cfg(test)]
mod tests {
    use super::testid::*;
    use super::*;

    const EP: &str = "https://fed.alex.example/federation/v1";

    #[test]
    fn a_good_credential_passes_and_roundtrips() {
        let r = root(1);
        let i = make(&r, b"g1", EP, [7; 32], 1000 + 3600);
        assert_eq!(Identity::decode(&i.encode()).unwrap(), i);
        i.check(b"g1", &[7; 32], 1000).unwrap();
    }

    #[test]
    fn each_rule_refuses() {
        let r = root(1);
        let i = make(&r, b"g1", EP, [7; 32], 5000);
        assert_eq!(i.check(b"g2", &[7; 32], 1000), Err(AsError::WrongGroup));
        assert_eq!(i.check(b"g1", &[8; 32], 1000), Err(AsError::WrongSigKey));
        assert_eq!(i.check(b"g1", &[7; 32], 5000), Err(AsError::Expired));
        let long = make(&r, b"g1", EP, [7; 32], 1000 + LEAF_MAX_SECS + 1);
        assert_eq!(long.check(b"g1", &[7; 32], 1000), Err(AsError::TooLong));
        let mut wrong_id = i.clone();
        wrong_id.id = root_fingerprint(&[3; 32]);
        assert_eq!(wrong_id.check(b"g1", &[7; 32], 1000), Err(AsError::IdMismatch));
        // a certificate by another root over this root's fields
        let mut forged = make(&root(2), b"g1", EP, [7; 32], 5000);
        forged.root = i.root;
        forged.id = i.id.clone();
        assert_eq!(forged.check(b"g1", &[7; 32], 1000), Err(AsError::BadCert));
        // a certificate for another group, relabelled
        let mut moved = make(&r, b"g2", EP, [7; 32], 5000);
        moved.group = b"g1".to_vec();
        assert_eq!(moved.check(b"g1", &[7; 32], 1000), Err(AsError::BadCert));
    }

    #[test]
    fn successors_keep_root_id_and_endpoint() {
        let a = make(&root(1), b"g", EP, [7; 32], 5000);
        let b = make(&root(1), b"g", EP, [9; 32], 6000);
        b.check_successor(&a).unwrap();
        let moved = make(&root(1), b"g", "https://other.example/federation/v1", [9; 32], 6000);
        assert_eq!(moved.check_successor(&a), Err(AsError::BadSuccessor));
        let other = make(&root(2), b"g", EP, [9; 32], 6000);
        assert_eq!(other.check_successor(&a), Err(AsError::BadSuccessor));
    }

    #[test]
    fn a_leaf_lives_at_most_thirty_days_and_is_dropped_a_week_after() {
        const DAY: u64 = 24 * 3600;
        let r = root(1);
        make(&r, b"g1", EP, [7; 32], 1000 + 30 * DAY).check(b"g1", &[7; 32], 1000).unwrap();
        assert_eq!(make(&r, b"g1", EP, [7; 32], 1000 + 30 * DAY + 1).check(b"g1", &[7; 32], 1000), Err(AsError::TooLong));
        make(&r, b"g1", EP, [7; 32], 1001).check(b"g1", &[7; 32], 1000).unwrap();
        assert_eq!(LEAF_GRACE_SECS, 7 * DAY);
    }

    #[test]
    fn decode_takes_exactly_the_eight_fields_of_version_one() {
        let i = make(&root(1), b"g1", EP, [7; 32], 5000);
        assert_eq!(i.fp(), root_fingerprint(&root(1).verifying_key().to_bytes()));
        assert_eq!(i.fp(), i.id);
        let v = dcbor::decode(&i.encode()).unwrap();
        for (k, x) in [("v", json!(2)), ("extra", json!(1)), ("endpoint", json!("http://x/federation/v1")), ("id", json!(5)),
                       ("root", json!(b64(&[1; 31]))), ("sig_key", json!(b64(&[1; 33]))), ("cert", json!(b64(&[1; 63]))),
                       ("group", json!(5)), ("not_after", json!(-1))] {
            let mut w = v.clone();
            w[k] = x.clone();
            assert!(Identity::decode(&dcbor::encode(&w).unwrap()).is_err(), "{k}={x}");
        }
        let mut seven = v.clone();
        seven.as_object_mut().unwrap().remove("cert");
        assert!(Identity::decode(&dcbor::encode(&seven).unwrap()).is_err());
    }

    #[test]
    fn a_successor_keeps_its_id() {
        let a = make(&root(1), b"g", EP, [7; 32], 5000);
        let mut b = make(&root(1), b"g", EP, [9; 32], 6000);
        b.id = root_fingerprint(&[3; 32]);
        assert_eq!(b.check_successor(&a), Err(AsError::BadSuccessor));
    }

    #[test]
    fn endpoints() {
        assert!(valid_endpoint(EP));
        assert!(valid_endpoint("https://k3v9q2-a-1-2-3-4.sslip.io/federation/v1"));
        for bad in ["http://x/federation/v1", "https://x/federation/v2", "https://u@x/federation/v1",
                    "https://x/federation/v1?q", "https:///federation/v1", "https://x/a/federation/v1"] {
            assert!(!valid_endpoint(bad), "{bad}");
        }
    }
}
