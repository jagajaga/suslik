// SPDX-License-Identifier: AGPL-3.0-only
//! A genesis and a record as a reader parses them from the circles chains: strict JSON, then the genesis rules and
//! both committed forms. Never a panic; a genesis that passes always has a fingerprint, and neither committed form
//! keeps the time it commits to.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::{chains, strict_json};

fuzz_target!(|data: &[u8]| {
    let Ok(v) = strict_json::from_slice(data) else { return };
    let valid = chains::check_genesis(&v).is_ok();
    match chains::genesis_committed(&v) {
        Ok(c) => {
            assert!(c.get("ts").is_none() && c.get("salt").is_none() && c["C"].as_str().is_some_and(|s| s.len() == 64));
            if let Ok(fp) = chains::genesis_fingerprint(&v) {
                assert_eq!(chains::genesis_fingerprint(&v).ok(), Some(fp));
            }
        }
        Err(_) => assert!(!valid, "a genesis that passes has a committed form"),
    }
    if valid {
        assert!(chains::genesis_fingerprint(&v).is_ok(), "a genesis that passes has a fingerprint");
    }
    if let Ok(c) = chains::committed(&v) {
        assert!(c.get("env").is_none() && c["C"].as_str().is_some_and(|s| s.len() == 64));
        if let Ok(hd) = chains::record_hash(&v) {
            assert_eq!(chains::record_hash(&v).ok(), Some(hd));
        }
    }
});
