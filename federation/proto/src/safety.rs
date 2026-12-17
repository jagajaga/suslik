// SPDX-License-Identifier: AGPL-3.0-only
//! The safety number two owners compare (docs/CIRCLES.md §10.4). Each app computes it itself; this is the
//! reference the vectors in federation/vectors/safety.json come from, which Kotlin and Swift test against.
//!
//! SHA-512 iterated 5,200 times over "suslik-safety-v1" ‖ rootA ‖ rootB, roots sorted bytewise; the first
//! 30 bytes as six 5-byte big-endian integers, each mod 10^10, printed as two groups of five digits:
//! twelve groups in all.

use sha2::{Digest, Sha512};

pub const ITERATIONS: usize = 5200;

pub fn safety_number(root_a: &[u8; 32], root_b: &[u8; 32]) -> Vec<String> {
    let (lo, hi) = if root_a <= root_b { (root_a, root_b) } else { (root_b, root_a) };
    let mut input = b"suslik-safety-v1".to_vec();
    input.extend_from_slice(lo);
    input.extend_from_slice(hi);
    let mut d: Vec<u8> = input;
    for _ in 0..ITERATIONS {
        d = Sha512::digest(&d).to_vec();
    }
    let mut groups = Vec::with_capacity(12);
    for chunk in d[..30].chunks(5) {
        let mut n = 0u64;
        for b in chunk {
            n = (n << 8) | *b as u64;
        }
        let ten = format!("{:010}", n % 10_000_000_000);
        groups.push(ten[..5].to_owned());
        groups.push(ten[5..].to_owned());
    }
    groups
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn symmetric_and_shaped() {
        let a = [1u8; 32];
        let b = [2u8; 32];
        let n = safety_number(&a, &b);
        assert_eq!(n, safety_number(&b, &a));
        assert_eq!(n.len(), 12);
        assert!(n.iter().all(|g| g.len() == 5 && g.bytes().all(|c| c.is_ascii_digit())));
        assert_ne!(n, safety_number(&a, &[3u8; 32]));
    }

    #[test]
    fn matches_the_shared_vectors() {
        let v: serde_json::Value =
            serde_json::from_str(include_str!("../../vectors/safety.json")).expect("vectors/safety.json");
        let cases = v["cases"].as_array().unwrap();
        assert!(cases.len() >= 3);
        for c in cases {
            let a: [u8; 32] = hex::decode(c["root_a"].as_str().unwrap()).unwrap().try_into().unwrap();
            let b: [u8; 32] = hex::decode(c["root_b"].as_str().unwrap()).unwrap().try_into().unwrap();
            let want: Vec<String> =
                c["groups"].as_array().unwrap().iter().map(|g| g.as_str().unwrap().to_owned()).collect();
            assert_eq!(safety_number(&a, &b), want);
            assert_eq!(crate::crypto::root_fingerprint(&a), c["fp_a"].as_str().unwrap());
        }
    }
}
