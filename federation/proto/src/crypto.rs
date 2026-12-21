// SPDX-License-Identifier: AGPL-3.0-only
//! Small primitives: SHA-256, base64url, hex fingerprints, P-256 approver keys (raw r||s), Ed25519 roots.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use p256::ecdsa::signature::Verifier;
use sha2::{Digest, Sha256};

pub fn h(parts: &[&[u8]]) -> [u8; 32] {
    let mut d = Sha256::new();
    for p in parts {
        d.update(p);
    }
    d.finalize().into()
}

pub fn b64(b: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(b)
}

/// base64url without padding, strictly: the canonical spelling only.
pub fn unb64(s: &str) -> Option<Vec<u8>> {
    let b = URL_SAFE_NO_PAD.decode(s).ok()?;
    (URL_SAFE_NO_PAD.encode(&b) == s).then_some(b)
}

/// Lowercase hex only.
pub fn unhex(s: &str) -> Option<Vec<u8>> {
    if s.bytes().any(|c| c.is_ascii_uppercase()) {
        return None;
    }
    hex::decode(s).ok()
}

pub fn unhex32(s: &str) -> Option<[u8; 32]> {
    unhex(s)?.try_into().ok()
}

/// A Suslik's id: the SHA-256 of its Ed25519 root public key, in lowercase hex (64 chars), as `root.pin`'s obj
/// (frontdesk/PROTOCOL.md: hashes are lowercase hex).
pub fn root_fingerprint(root_pub: &[u8; 32]) -> String {
    hex::encode(h(&[root_pub]))
}

/// The shape of a root fingerprint: 64 lowercase hex digits.
pub fn is_fingerprint(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

/// Approver and component keys: P-256, 65-byte SEC1 uncompressed; key id = hex(H(SEC1))[:32].
pub fn p256_key_id(sec1: &[u8]) -> String {
    hex::encode(h(&[sec1]))[..32].to_owned()
}

pub fn p256_verify(sec1: &[u8], msg: &[u8], sig_raw: &[u8]) -> bool {
    if sec1.len() != 65 || sec1[0] != 4 || sig_raw.len() != 64 {
        return false;
    }
    let Ok(vk) = p256::ecdsa::VerifyingKey::from_sec1_bytes(sec1) else { return false };
    let Ok(sig) = p256::ecdsa::Signature::from_slice(sig_raw) else { return false };
    vk.verify(msg, &sig).is_ok()
}

pub fn ed25519_verify(pubkey: &[u8], msg: &[u8], sig: &[u8]) -> bool {
    let Ok(pk) = <[u8; 32]>::try_from(pubkey) else { return false };
    let Ok(vk) = ed25519_dalek::VerifyingKey::from_bytes(&pk) else { return false };
    let Ok(sig) = <[u8; 64]>::try_from(sig) else { return false };
    vk.verify_strict(msg, &ed25519_dalek::Signature::from_bytes(&sig)).is_ok()
}

#[cfg(any(test, feature = "testkit"))]
pub mod testkeys {
    //! Deterministic P-256 keys for tests and vectors (never used outside tests).
    use p256::ecdsa::{signature::Signer, Signature, SigningKey};

    pub fn approver(seed: u8) -> SigningKey {
        let mut b = [0u8; 32];
        b[31] = seed.max(1);
        b[0] = 0x42;
        SigningKey::from_bytes(&b.into()).unwrap()
    }
    pub fn sec1(k: &SigningKey) -> Vec<u8> {
        k.verifying_key().to_encoded_point(false).as_bytes().to_vec()
    }
    pub fn sign(k: &SigningKey, msg: &[u8]) -> Vec<u8> {
        let s: Signature = k.sign(msg);
        s.to_bytes().to_vec()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn b64_is_strict() {
        assert_eq!(unb64("AQI").unwrap(), vec![1, 2]);
        assert!(unb64("AQI=").is_none());
        assert!(unb64("AQJ").is_none()); // non-canonical trailing bits
        assert!(unhex("AB").is_none());
    }

    #[test]
    fn p256_roundtrip_and_tamper() {
        let k = testkeys::approver(1);
        let pk = testkeys::sec1(&k);
        let sig = testkeys::sign(&k, b"m");
        assert!(p256_verify(&pk, b"m", &sig));
        assert!(!p256_verify(&pk, b"n", &sig));
        assert_eq!(p256_key_id(&pk).len(), 32);
    }

    #[test]
    fn fingerprint_shape() {
        let fp = root_fingerprint(&[7u8; 32]);
        assert!(is_fingerprint(&fp));
        assert!(!is_fingerprint(&fp.to_ascii_uppercase()) && !is_fingerprint(&fp[1..]));
    }
}
