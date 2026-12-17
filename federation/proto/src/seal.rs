// SPDX-License-Identifier: AGPL-3.0-only
//! Sealing (frontdesk/PROTOCOL.md §6): HPKE (RFC 9180) base mode, KEM X-Wing (ML-KEM-768 + X25519, 0x647a),
//! HKDF-SHA256, AES-256-GCM; info = "suslik-seal-<purpose>-v1", empty aad; the sealed value is base64url(enc ‖ ct).
//! An X-Wing private key is its 32-byte seed; a public key is mlkem_pk (1184 bytes) ‖ x25519_pk (32 bytes).

use hpke_rs::libcrux::HpkeLibcrux;
use hpke_rs::{Hpke, HpkePrivateKey, HpkePublicKey, Mode};
use hpke_rs_crypto::types::{AeadAlgorithm, KdfAlgorithm, KemAlgorithm};

use crate::crypto::{b64, unb64};

pub const XWING_PUB_LEN: usize = 1184 + 32;
/// The purposes PROTOCOL.md §6 lists, and `root`: fed-signer's root key, sealed to the recovery key (CIRCLES.md §10.7).
pub const PURPOSES: &[&str] = &["audit", "digest", "verdict", "revocation", "history", "keyring", "root"];
const ENC_LEN: usize = 1088 + 32; // X-Wing: ML-KEM-768 ciphertext ‖ X25519 ephemeral key

#[derive(Debug, thiserror::Error, PartialEq)]
pub enum SealError {
    #[error("not an X-Wing public key")]
    Key,
    #[error("unknown purpose")]
    Purpose,
    #[error("sealing failed")]
    Seal,
    #[error("does not open")]
    Open,
}

fn hpke() -> Hpke<HpkeLibcrux> {
    Hpke::new(Mode::Base, KemAlgorithm::XWingDraft06, KdfAlgorithm::HkdfSha256, AeadAlgorithm::Aes256Gcm)
}

fn info(purpose: &str) -> Result<Vec<u8>, SealError> {
    if !PURPOSES.contains(&purpose) {
        return Err(SealError::Purpose);
    }
    Ok(format!("suslik-seal-{purpose}-v1").into_bytes())
}

/// Seal `plaintext` to an X-Wing public key (base64url, 1216 bytes).
pub fn seal(pub_b64u: &str, purpose: &str, plaintext: &[u8]) -> Result<String, SealError> {
    let pk = unb64(pub_b64u).filter(|k| k.len() == XWING_PUB_LEN).ok_or(SealError::Key)?;
    let info = info(purpose)?;
    let (enc, ct) = hpke().seal(&HpkePublicKey::new(pk), &info, b"", plaintext, None, None, None).map_err(|_| SealError::Seal)?;
    Ok(b64(&[enc, ct].concat()))
}

/// Open a sealed value with the recipient's 32-byte seed (the apps and the host do this; fed-signer only seals).
pub fn open(seed: &[u8; 32], purpose: &str, sealed_b64u: &str) -> Result<Vec<u8>, SealError> {
    // `>` and not `>=`: at exactly ENC_LEN the ciphertext is empty and could not carry the AEAD's 16-byte tag, so
    // HPKE's open refuses it with the same SealError::Open (a_sealed_value_too_short_… checks ENC_LEN itself).
    // `>=` here is an equivalent mutant: no input opens or fails differently.
    let raw = unb64(sealed_b64u).filter(|r| r.len() > ENC_LEN).ok_or(SealError::Open)?;
    let info = info(purpose)?;
    let (enc, ct) = raw.split_at(ENC_LEN);
    hpke().open(enc, &HpkePrivateKey::new(seed.to_vec()), &info, b"", ct, None, None, None).map_err(|_| SealError::Open)
}

/// The pre-signed revocation, wrapped to an approver device's P-256 key-agreement key (the audit wrap's suite,
/// PROTOCOL.md §14): HPKE base mode, DHKEM(P-256, HKDF-SHA256), HKDF-SHA256, AES-256-GCM, empty aad.
pub const REVOCATION_WRAP_INFO: &[u8] = b"suslik-revocation-wrap-v1";
const P256_ENC_LEN: usize = 65;

fn hpke_p256() -> Hpke<HpkeLibcrux> {
    Hpke::new(Mode::Base, KemAlgorithm::DhKemP256, KdfAlgorithm::HkdfSha256, AeadAlgorithm::Aes256Gcm)
}

/// Wrap to a SEC1 uncompressed P-256 public key (base64url, 65 bytes).
pub fn wrap_p256(agree_pub_b64u: &str, info: &[u8], plaintext: &[u8]) -> Result<String, SealError> {
    let pk = unb64(agree_pub_b64u).filter(|k| k.len() == 65 && k[0] == 4).ok_or(SealError::Key)?;
    p256::PublicKey::from_sec1_bytes(&pk).map_err(|_| SealError::Key)?;
    let (enc, ct) = hpke_p256().seal(&HpkePublicKey::new(pk), info, b"", plaintext, None, None, None).map_err(|_| SealError::Seal)?;
    Ok(b64(&[enc, ct].concat()))
}

/// Open with the 32-byte P-256 scalar (the apps do this; here for tests).
pub fn open_p256(scalar: &[u8; 32], info: &[u8], sealed_b64u: &str) -> Result<Vec<u8>, SealError> {
    // as in open: at exactly P256_ENC_LEN the empty ciphertext has no AES-GCM tag, so `>=` is an equivalent mutant
    let raw = unb64(sealed_b64u).filter(|r| r.len() > P256_ENC_LEN).ok_or(SealError::Open)?;
    let (enc, ct) = raw.split_at(P256_ENC_LEN);
    hpke_p256().open(enc, &HpkePrivateKey::new(scalar.to_vec()), info, b"", ct, None, None, None).map_err(|_| SealError::Open)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vector() -> serde_json::Value {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../frontdesk/vectors/seal.json");
        serde_json::from_str(&std::fs::read_to_string(p).expect("frontdesk/vectors/seal.json")).unwrap()
    }

    fn seed(v: &serde_json::Value) -> [u8; 32] {
        hex::decode(v["seed_hex"].as_str().unwrap()).unwrap().try_into().unwrap()
    }

    #[test]
    fn opens_the_protocol_vector() {
        let v = vector();
        let pt = open(&seed(&v), v["purpose"].as_str().unwrap(), v["sealed"].as_str().unwrap()).unwrap();
        assert_eq!(pt, v["plaintext"].as_str().unwrap().as_bytes());
    }

    #[test]
    fn seals_to_the_vector_key_and_opens_only_for_its_purpose() {
        let v = vector();
        let pub_ = v["pub"].as_str().unwrap();
        let s = seal(pub_, "root", b"a root key").unwrap();
        assert_eq!(open(&seed(&v), "root", &s).unwrap(), b"a root key");
        assert_eq!(open(&seed(&v), "audit", &s), Err(SealError::Open));
        assert_eq!(open(&[9; 32], "root", &s), Err(SealError::Open));
        assert_ne!(seal(pub_, "root", b"a root key").unwrap(), s, "fresh randomness each time");
    }

    fn wrap_vector() -> serde_json::Value {
        let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../vectors/revocation-wrap.json");
        serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
    }

    #[test]
    fn opens_the_python_made_revocation_wrap_and_wraps_to_its_key() {
        let v = wrap_vector();
        let k: [u8; 32] = hex::decode(v["scalar_hex"].as_str().unwrap()).unwrap().try_into().unwrap();
        let info = v["info"].as_str().unwrap().as_bytes();
        assert_eq!(info, REVOCATION_WRAP_INFO);
        assert_eq!(open_p256(&k, info, v["sealed"].as_str().unwrap()).unwrap(), v["plaintext"].as_str().unwrap().as_bytes());
        let w = wrap_p256(v["agree_pub"].as_str().unwrap(), info, b"revoked").unwrap();
        assert_eq!(open_p256(&k, info, &w).unwrap(), b"revoked");
        assert_eq!(open_p256(&k, b"suslik-audit-wrap-v1", &w), Err(SealError::Open));
        assert_eq!(wrap_p256(&b64(&[4; 65]), info, b"x"), Err(SealError::Key), "not a point on the curve");
    }

    #[test]
    fn a_sealed_value_too_short_to_carry_a_ciphertext_does_not_open() {
        let v = vector();
        for n in [0, ENC_LEN - 1, ENC_LEN, ENC_LEN + 1] {
            assert_eq!(open(&seed(&v), "root", &b64(&vec![7; n])), Err(SealError::Open), "{n} bytes");
        }
        let k = [5u8; 32];
        for n in [0, P256_ENC_LEN - 1, P256_ENC_LEN, P256_ENC_LEN + 1] {
            assert_eq!(open_p256(&k, REVOCATION_WRAP_INFO, &b64(&vec![4; n])), Err(SealError::Open), "{n} bytes");
        }
    }

    #[test]
    fn wrap_p256_wants_an_uncompressed_point() {
        let w = wrap_vector();
        let good = unb64(w["agree_pub"].as_str().unwrap()).unwrap();
        let p = p256::PublicKey::from_sec1_bytes(&good).unwrap();
        let compressed = p256::elliptic_curve::sec1::ToEncodedPoint::to_encoded_point(&p, true);
        for bad in [vec![], vec![4], compressed.as_bytes().to_vec(), good[1..].to_vec(), [&[5u8][..], &good[1..]].concat()] {
            assert_eq!(wrap_p256(&b64(&bad), REVOCATION_WRAP_INFO, b"x"), Err(SealError::Key), "{bad:?}");
        }
    }

    #[test]
    fn refuses_bad_keys_and_purposes() {
        assert_eq!(seal(&b64(&[1; 32]), "root", b"x"), Err(SealError::Key));
        assert_eq!(seal(vector()["pub"].as_str().unwrap(), "other", b"x"), Err(SealError::Purpose));
    }
}
