// SPDX-License-Identifier: AGPL-3.0-only
//! An owner approval as fed-signer reads it from its socket: strict JSON, then the envelope. Never a panic.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::{approval::Approval, strict_json};

fuzz_target!(|data: &[u8]| {
    if let Ok(v) = strict_json::from_slice(data) {
        if let Ok(a) = Approval::parse(&v) {
            let _ = a.verify_with(&[4u8; 65]);
        }
    }
});
