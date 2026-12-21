// SPDX-License-Identifier: AGPL-3.0-only
//! A padded frame from a peer: never a panic; a frame that is accepted encodes back to the bytes it was read from.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::frame::{self, Frame};

fuzz_target!(|data: &[u8]| {
    if let Ok(f) = frame::unpad(data) {
        let n = u32::from_be_bytes(data[..4].try_into().unwrap()) as usize;
        assert_eq!(f.encode(), &data[4..4 + n]);
    }
    if let Ok(f) = Frame::decode(data) {
        assert_eq!(f.encode(), data);
    }
});
