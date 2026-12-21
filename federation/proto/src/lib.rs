// SPDX-License-Identifier: AGPL-3.0-only
//! Wire formats shared by federation and fed-signer (docs/CIRCLES.md §8.2, §9.2, §10).
#![forbid(unsafe_code)]

pub mod approval;
pub mod chains;
pub mod crypto;
pub mod dcbor;
pub mod frame;
pub mod identity;
pub mod labels;
pub mod safety;
pub mod seal;
pub mod strict_json;

/// The one suite of this release (§10.8): X-Wing (ML-KEM-768 + X25519), ChaCha20-Poly1305, SHA-256, Ed25519,
/// openmls' code point 0x004D. Any other suite is refused; moving suites is a regroup, never a negotiation.
pub const SUITE: u16 = 0x004D;
pub const SUITE_NAME: &str = "MLS_256_XWING_CHACHA20POLY1305_SHA256_Ed25519";
