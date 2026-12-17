// SPDX-License-Identifier: AGPL-3.0-only
//! Sealed values (PROTOCOL §6) and revocation wraps: opening garbage is an error, never a panic.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::seal;

fuzz_target!(|data: &[u8]| {
    if let Ok(s) = std::str::from_utf8(data) {
        let _ = seal::open(&[7u8; 32], "root", s);
        let _ = seal::open_p256(&[7u8; 32], seal::REVOCATION_WRAP_INFO, s);
        let _ = seal::wrap_p256(s, seal::REVOCATION_WRAP_INFO, b"x");
    }
});
