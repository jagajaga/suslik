// SPDX-License-Identifier: AGPL-3.0-only
//! A peer's credential (the Authentication Service's input): never a panic; accepted means canonical.
#![no_main]
use libfuzzer_sys::fuzz_target;
use suslik_fedproto::identity::Identity;

fuzz_target!(|data: &[u8]| {
    if let Ok(id) = Identity::decode(data) {
        assert_eq!(id.encode(), data);
    }
});
