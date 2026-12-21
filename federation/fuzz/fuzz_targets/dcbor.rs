// SPDX-License-Identifier: AGPL-3.0-only
//! Deterministic CBOR: whatever decodes is the one encoding of its value, so it encodes back to the same bytes.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::dcbor;

fuzz_target!(|data: &[u8]| {
    if let Ok(v) = dcbor::decode(data) {
        let again = dcbor::encode(&v).expect("a decoded value is in the subset");
        assert_eq!(again, data, "a non-canonical encoding was accepted");
    }
});
